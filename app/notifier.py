"""
多通道外部通知分发器（零重依赖，纯 requests）：
支持：
- feishu (飞书自定义机器人，可选签名 secret)
- dingtalk (钉钉自定义机器人，可选加签 secret)
- wecom (企业微信群机器人)
- serverchan (Server酱 Turbo SendKey)
- bark (iOS Bark URL 推送)
- telegram (Telegram Bot Token + chat_id)
- webhook (通用 JSON Webhook，可选 HMAC-SHA256 签名头 X-Signature-SHA256)
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import socket
import time
import urllib.parse
from typing import Any, Dict, List, Tuple

from app.http_client import http_client
from app.storage import Storage

logger = logging.getLogger(__name__)

SEVERITY_RANK = {"info": 1, "warn": 2, "critical": 3}
SEVERITY_LABEL = {"info": "常规", "warn": "关注", "critical": "强异动"}
DIRECTION_BADGE = {"up": "▲ 放量拉升", "down": "▼ 放量下杀", "neutral": "◆ 放量异动"}


def should_send_for_severity(event_severity: str, min_severity: str) -> bool:
    return SEVERITY_RANK.get(event_severity, 1) >= SEVERITY_RANK.get(min_severity, 2)


def format_markdown_body(event: Dict[str, Any]) -> str:
    sev = SEVERITY_LABEL.get(event.get("severity", "warn"), "关注")
    dir_txt = DIRECTION_BADGE.get(event.get("direction", "neutral"), "◆ 放量异动")
    lines = [
        f"**{event.get('title', '分时量能异动')}**",
        f"- 级别：{sev} ｜ 方向：{dir_txt}",
        f"- 时间：{event.get('trade_date', '')} {event.get('event_time', '')}",
    ]
    if event.get("price") is not None:
        chg = event.get("change_pct")
        chg_s = f" ({chg:+.2f}%)" if chg is not None else ""
        lines.append(f"- 价格：{event['price']}{chg_s}")
    if event.get("vol_ratio") is not None:
        lines.append(f"- 量比：{event['vol_ratio']}x")
    if event.get("amount_wan") is not None:
        lines.append(f"- 成交额：{event['amount_wan']:.0f} 万元")
    if event.get("summary"):
        lines.append(f"- 详情：{event['summary']}")
    lines.append("- 说明：客观分时量能监测信号，非方向预测或收益承诺")
    return "\n".join(lines)


def build_channel_request(channel: Dict[str, Any], event: Dict[str, Any], ts: int | None = None) -> Tuple[str, Dict[str, Any], Dict[str, str]]:
    """
    纯函数：为不同通道构造 (url, json_payload, headers)，方便离线单测验证格式与签名。
    """
    ctype = str(channel.get("channel_type") or "").lower()
    target = str(channel.get("target") or "").strip()
    secret = str(channel.get("secret") or "").strip()
    extra = channel.get("extra") if isinstance(channel.get("extra"), dict) else {}
    title = str(event.get("title") or "分时量能异动通知")
    md = format_markdown_body(event)
    now_ts = int(time.time() if ts is None else ts)
    headers: Dict[str, str] = {}

    if ctype == "feishu":
        payload: Dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": title},
                    "template": "red" if event.get("direction") == "up" else ("green" if event.get("direction") == "down" else "orange"),
                },
                "elements": [{"tag": "markdown", "content": md}],
            },
        }
        if secret:
            string_to_sign = f"{now_ts}\n{secret}"
            hmac_code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
            payload["timestamp"] = str(now_ts)
            payload["sign"] = base64.b64encode(hmac_code).decode("utf-8")
        return target, payload, headers

    if ctype == "dingtalk":
        url = target
        if secret:
            ms_ts = str(now_ts * 1000)
            to_sign = f"{ms_ts}\n{secret}".encode("utf-8")
            sign = urllib.parse.quote_plus(
                base64.b64encode(hmac.new(secret.encode("utf-8"), to_sign, digestmod=hashlib.sha256).digest())
            )
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}timestamp={ms_ts}&sign={sign}"
        payload = {"msgtype": "markdown", "markdown": {"title": title, "text": md}}
        return url, payload, headers

    if ctype == "wecom":
        return target, {"msgtype": "markdown", "markdown": {"content": md}}, headers

    if ctype == "serverchan":
        url = target if target.startswith(("http://", "https://")) else f"https://sctapi.ftqq.com/{target}.send"
        return url, {"title": title[:32], "desp": md}, headers

    if ctype == "bark":
        url = target.rstrip("/")
        payload = {
            "title": title,
            "body": event.get("summary") or md,
            "group": "分时通知系统",
            "level": "timeSensitive" if event.get("severity") == "critical" else "active",
        }
        return url, payload, headers

    if ctype == "telegram":
        # target 支持直接传 Bot Token（配合 extra.chat_id）或完整 sendMessage URL
        url = target if target.startswith(("http://", "https://")) else f"https://api.telegram.org/bot{target}/sendMessage"
        chat_id = str(extra.get("chat_id") or secret).strip()
        return url, {"chat_id": chat_id, "text": f"{title}\n\n{event.get('summary') or ''}", "disable_web_page_preview": True}, headers

    # 通用 JSON Webhook
    payload = {"event": event, "title": title, "markdown": md, "timestamp": now_ts}
    if secret:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        headers["X-Signature-SHA256"] = sig
    return target, payload, headers


_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
}


def _allow_http_webhook() -> bool:
    return os.environ.get("IVN_ALLOW_HTTP_WEBHOOK", "").strip().lower() in ("1", "true", "yes", "on")


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str.strip("[]"))
    except ValueError:
        return False
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_url(url: str, *, allow_http: bool | None = None, resolve_dns: bool = False) -> None:
    """SSRF 防护：默认仅放行 HTTPS，拦截本地回环、私网、链路本地与云元数据地址。"""
    parsed = urllib.parse.urlparse(str(url or "").strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    allow_plain = _allow_http_webhook() if allow_http is None else bool(allow_http)

    if scheme == "http" and not allow_plain:
        raise ValueError("出于安全要求，通知目标地址仅支持 HTTPS 协议（如需本地调试可设置 IVN_ALLOW_HTTP_WEBHOOK=true）")
    if scheme not in ("http", "https") or not host:
        raise ValueError("通知目标地址必须为有效的 HTTPS URL")

    if host in _BLOCKED_HOSTNAMES or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError(f"禁止将内网或云元数据地址作为通知目标：{host}")

    # 直接拦截字面量私网 / 回环 / 169.254.169.254 / IPv6 链路本地等地址
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
        if _is_forbidden_ip(str(ip)):
            raise ValueError(f"禁止将私网、回环或云元数据 IP 作为通知目标：{host}")
    except ValueError as exc:
        if "禁止将" in str(exc):
            raise

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if scheme == "https" else 80), type=socket.SOCK_STREAM)
        except socket.gaierror:
            return
        for info in infos:
            sockaddr = info[4]
            if sockaddr and _is_forbidden_ip(str(sockaddr[0])):
                raise ValueError(f"目标域名 {host} 解析到受限内网地址，已拦截")


def validate_channel_target(channel_type: str, target: str, secret: str = "", extra: Dict[str, Any] | None = None) -> None:
    """
    严格校验通知通道类型与目标地址/格式是否匹配，防止选错机器人类型（如钉钉 URL 配成飞书）。
    不合法时抛出 ValueError（中文清晰提示）。
    """
    ctype = str(channel_type or "").strip().lower()
    tgt = str(target or "").strip()
    sec = str(secret or "").strip()
    ext = extra if isinstance(extra, dict) else {}
    if not tgt:
        raise ValueError("通知目标地址 / Token 不能为空")

    parsed = urllib.parse.urlparse(tgt)
    host = (parsed.hostname or "").lower()
    is_http = parsed.scheme in ("http", "https") and bool(host)

    # 识别已知机器人域名，拦截明显张冠李戴
    known_owner: str | None = None
    if host.endswith(("feishu.cn", "larksuite.com")):
        known_owner = "feishu"
    elif host.endswith("dingtalk.com"):
        known_owner = "dingtalk"
    elif host.endswith("qyapi.weixin.qq.com"):
        known_owner = "wecom"
    elif host.endswith("ftqq.com"):
        known_owner = "serverchan"
    elif host.endswith("api.telegram.org"):
        known_owner = "telegram"

    label_map = {
        "feishu": "飞书机器人",
        "dingtalk": "钉钉机器人",
        "wecom": "企业微信",
        "serverchan": "Server酱",
        "bark": "Bark",
        "telegram": "Telegram",
        "webhook": "通用 Webhook",
    }

    if ctype == "feishu":
        if not is_http or not host.endswith(("feishu.cn", "larksuite.com")):
            hint = f"（检测到这是 {label_map.get(known_owner, host or '未知地址')} 地址）" if known_owner and known_owner != "feishu" else ""
            raise ValueError(f"飞书机器人地址必须为 open.feishu.cn / larksuite.com 的 HTTPS Webhook{hint}")
        validate_public_url(tgt)
        return

    if ctype == "dingtalk":
        if not is_http or not host.endswith("dingtalk.com"):
            hint = f"（检测到这是 {label_map.get(known_owner, host or '未知地址')} 地址）" if known_owner and known_owner != "dingtalk" else ""
            raise ValueError(f"钉钉机器人地址必须为 oapi.dingtalk.com 的 HTTPS Webhook{hint}")
        validate_public_url(tgt)
        return

    if ctype == "wecom":
        if not is_http or not host.endswith("qyapi.weixin.qq.com"):
            hint = f"（检测到这是 {label_map.get(known_owner, host or '未知地址')} 地址）" if known_owner and known_owner != "wecom" else ""
            raise ValueError(f"企业微信地址必须为 qyapi.weixin.qq.com 的 HTTPS Webhook{hint}")
        validate_public_url(tgt)
        return

    if ctype == "serverchan":
        if is_http:
            if not host.endswith("ftqq.com"):
                hint = f"（检测到这是 {label_map.get(known_owner, host)} 地址）" if known_owner else ""
                raise ValueError(f"Server酱地址必须为 SendKey（SCT...）或 sctapi.ftqq.com 链接{hint}")
            validate_public_url(tgt)
        elif not tgt.startswith(("SCT", "SCU")) or len(tgt) < 8:
            raise ValueError("Server酱请填写正确的 SendKey（通常以 SCT 开头）或完整推送 URL")
        return

    if ctype == "bark":
        if not is_http:
            raise ValueError("Bark 地址必须为有效的 HTTPS 推送 URL（如 https://api.day.app/<Key>）")
        if known_owner in ("feishu", "dingtalk", "wecom", "serverchan", "telegram"):
            raise ValueError(f"当前选择了 Bark，但地址属于 {label_map[known_owner]}，请切换正确的通道类型")
        validate_public_url(tgt)
        return

    if ctype == "telegram":
        if is_http:
            if not host.endswith("api.telegram.org"):
                raise ValueError("Telegram URL 必须为 https://api.telegram.org/bot<TOKEN>/sendMessage")
            validate_public_url(tgt)
        elif ":" not in tgt or len(tgt) < 15:
            raise ValueError("Telegram 请填写有效的 BotToken（格式如 123456:ABC...）或完整 sendMessage URL")
        chat_id = str(ext.get("chat_id") or sec).strip()
        if not chat_id:
            raise ValueError("Telegram 通道必须在「签名 Secret / ChatID」栏填写目标 chat_id")
        return

    # 通用 webhook
    if not is_http:
        raise ValueError("通用 Webhook 必须为有效的 HTTPS URL")
    if known_owner in ("feishu", "dingtalk", "wecom", "serverchan", "telegram"):
        raise ValueError(f"检测到这是 {label_map[known_owner]} 地址，请直接选择「{label_map[known_owner]}」类型以匹配正确消息格式")
    validate_public_url(tgt)


def validate_channel_response(channel_type: str, status_code: int, text: str) -> Tuple[bool, str]:
    """
    严格校验各平台业务返回码（飞书/钉钉/企微/Server酱/Bark/Telegram 业务失败也会返回 HTTP 200）。
    """
    snippet = (text or "").strip().replace("\n", " ")[:140]
    if not (200 <= status_code < 300):
        return False, f"HTTP {status_code}: {snippet or '请求失败'}"

    ctype = str(channel_type or "").strip().lower()
    if ctype == "webhook":
        return True, f"OK ({status_code})"

    try:
        data = json.loads(text or "")
    except Exception:
        return False, f"响应非有效 JSON（HTTP {status_code}）: {snippet[:80]}"

    if not isinstance(data, dict):
        return False, f"响应格式异常（HTTP {status_code}）: {snippet[:80]}"

    if ctype == "feishu":
        if data.get("code") == 0 or data.get("StatusCode") == 0:
            return True, "OK (飞书已受理)"
        code = data.get("code", data.get("StatusCode", "unknown"))
        msg = data.get("msg") or data.get("StatusMessage") or snippet[:80]
        return False, f"飞书返回失败 (code={code}): {msg}"

    if ctype in ("dingtalk", "wecom"):
        label = "钉钉" if ctype == "dingtalk" else "企业微信"
        if data.get("errcode") == 0:
            return True, f"OK ({label}已受理)"
        errcode = data.get("errcode", "unknown")
        errmsg = data.get("errmsg") or snippet[:80]
        return False, f"{label}返回失败 (errcode={errcode}): {errmsg}"

    if ctype == "serverchan":
        if data.get("code") == 0:
            return True, "OK (Server酱已受理)"
        return False, f"Server酱返回失败 (code={data.get('code')}): {data.get('message') or snippet[:80]}"

    if ctype == "bark":
        if data.get("code") == 200:
            return True, "OK (Bark 已受理)"
        return False, f"Bark 返回失败 (code={data.get('code')}): {data.get('message') or snippet[:80]}"

    if ctype == "telegram":
        if data.get("ok") is True:
            return True, "OK (Telegram 已受理)"
        return False, f"Telegram 返回失败: {data.get('description') or snippet[:80]}"

    return True, f"OK ({status_code})"


class NotificationDispatcher:
    """将异动事件分发到全部启用且满足严重度门槛的外部通道，单通道故障严格隔离。"""

    def __init__(self, storage: Storage) -> None:
        self.storage = storage

    def send_single(self, channel: Dict[str, Any], event: Dict[str, Any]) -> Tuple[bool, str]:
        ch_id = channel.get("id")
        ctype = str(channel.get("channel_type") or "").lower()
        try:
            validate_channel_target(
                ctype,
                str(channel.get("target") or ""),
                str(channel.get("secret") or ""),
                channel.get("extra") if isinstance(channel.get("extra"), dict) else None,
            )
            url, payload, headers = build_channel_request(channel, event)
            validate_public_url(url, resolve_dns=True)
            resp = http_client.post_json(url, payload, headers=headers, timeout=(3.5, 8.0))
            ok, msg = validate_channel_response(ctype, resp.status_code, resp.text or "")
            if ch_id:
                self.storage.record_channel_delivery(int(ch_id), msg)
            return ok, msg
        except ValueError as exc:
            err = f"配置校验失败: {str(exc)[:120]}"
            if ch_id:
                self.storage.record_channel_delivery(int(ch_id), err)
            return False, err
        except Exception as exc:
            err = f"发送异常: {str(exc)[:120]}"
            logger.warning("Notify channel %s failed: %s", channel.get("name"), err)
            if ch_id:
                self.storage.record_channel_delivery(int(ch_id), err)
            return False, err

    def dispatch_detailed(self, event: Dict[str, Any]) -> Tuple[List[str], int]:
        """分发到全部匹配的启用通道，返回 (成功通道名列表, 尝试发送通道数)。"""
        channels = self.storage.list_channels(mask_secrets=False, enabled_only=True)
        sent_names: List[str] = []
        attempted = 0
        ev_sev = str(event.get("severity") or "warn")
        for ch in channels:
            if not should_send_for_severity(ev_sev, str(ch.get("min_severity") or "warn")):
                continue
            attempted += 1
            ok, _msg = self.send_single(ch, event)
            if ok:
                sent_names.append(str(ch.get("name") or ch.get("channel_type")))
        return sent_names, attempted

    def dispatch(self, event: Dict[str, Any]) -> List[str]:
        sent_names, _attempted = self.dispatch_detailed(event)
        return sent_names
