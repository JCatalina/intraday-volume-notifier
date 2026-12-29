"""
超轻量 Google Cloud Firestore REST 同步客户端（零 grpc / 零 google-cloud-firestore 重依赖）。

设计目标：
- 双模式自动切换：
  - 未配置 IVN_FIRESTORE_DATABASE：完全不启用，零开销纯 SQLite 运行（适合自有 1C/512MB VPS / Docker）。
  - 配置 IVN_FIRESTORE_DATABASE：冷启动从 Firestore 恢复全部配置与近期状态到本地 SQLite；
    每次写入实时透传至 Firestore REST API，读取仍走本地 SQLite（极低延迟 + 极省免费读配额）。
- 认证方式：直接通过 Cloud Run 内置 Metadata Server 获取短期 OAuth2 Access Token 并自动续期，无需密钥文件。
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from app.calendar_cn import now_cn
from app.config import settings

logger = logging.getLogger(__name__)

_METADATA_BASE = "http://metadata.google.internal/computeMetadata/v1"
_METADATA_HEADERS = {"Metadata-Flavor": "Google"}

COLL_META = "ivn_meta"
COLL_WATCHLIST = "ivn_watchlist"
COLL_SETTINGS = "ivn_settings"
COLL_CHANNELS = "ivn_channels"
COLL_COOLDOWNS = "ivn_cooldowns"
COLL_EVENTS = "ivn_events"


def cooldown_doc_id(dedup_key: str) -> str:
    return hashlib.sha1(str(dedup_key).encode("utf-8")).hexdigest()[:24]


class FirestoreSyncError(RuntimeError):
    """Firestore REST 请求失败（用于区分“文档不存在 404”与真实网络/权限故障）。"""


class FirestoreSyncClient:
    """面向 Cloud Run Starter Tier 免费版优化的轻量 Firestore HTTPS REST 客户端。"""

    def __init__(
        self,
        database_id: str,
        project_id: str = "",
        *,
        token_provider: Optional[Callable[[], Tuple[str, float]]] = None,
        session: Optional[requests.Session] = None,
        timeout: Tuple[float, float] = (3.0, 8.0),
    ) -> None:
        self.database_id = str(database_id or "").strip()
        self.project_id = str(project_id or "").strip()
        self._custom_token_provider = token_provider
        self._timeout = timeout
        self._lock = threading.RLock()
        self._token: str = ""
        self._token_expires_at: float = 0.0
        self._session = session or self._build_session()

        self.hydrated: bool = False
        self.last_sync_at: Optional[str] = None
        self.last_error: Optional[str] = None
        self.sync_ok_count: int = 0
        self.sync_err_count: int = 0

    @staticmethod
    def _build_session() -> requests.Session:
        sess = requests.Session()
        sess.trust_env = False
        return sess

    @classmethod
    def from_env(cls) -> Optional["FirestoreSyncClient"]:
        db_id = settings.firestore_database_id
        if not db_id:
            return None
        return cls(database_id=db_id, project_id=settings.firestore_project_id)

    def _ensure_project_id(self) -> str:
        with self._lock:
            if self.project_id:
                return self.project_id
        resp = self._session.get(
            f"{_METADATA_BASE}/project/project-id",
            headers=_METADATA_HEADERS,
            timeout=self._timeout,
        )
        if resp.status_code != 200 or not resp.text.strip():
            raise FirestoreSyncError(f"无法从 Metadata Server 获取项目 ID: HTTP {resp.status_code}")
        pid = resp.text.strip()
        with self._lock:
            self.project_id = pid
        return pid

    def _get_token(self) -> str:
        now = time.time()
        with self._lock:
            if self._token and now < self._token_expires_at:
                return self._token

        if self._custom_token_provider is not None:
            tok, exp = self._custom_token_provider()
        else:
            resp = self._session.get(
                f"{_METADATA_BASE}/instance/service-accounts/default/token",
                headers=_METADATA_HEADERS,
                timeout=self._timeout,
            )
            if resp.status_code != 200:
                raise FirestoreSyncError(f"获取 Cloud Run 访问令牌失败: HTTP {resp.status_code}")
            body = resp.json()
            tok = str(body.get("access_token") or "")
            ttl = float(body.get("expires_in") or 3600)
            exp = time.time() + max(60.0, ttl - 300.0)
        if not tok:
            raise FirestoreSyncError("访问令牌为空")
        with self._lock:
            self._token = tok
            self._token_expires_at = exp
        return tok

    def _base_url(self) -> str:
        pid = self._ensure_project_id()
        return f"https://firestore.googleapis.com/v1/projects/{pid}/databases/{self.database_id}/documents"

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self._get_token()}",
            "Content-Type": "application/json; charset=utf-8",
        }

    def _mark_ok(self) -> None:
        with self._lock:
            self.sync_ok_count += 1
            self.last_sync_at = now_cn().strftime("%Y-%m-%d %H:%M:%S")
            self.last_error = None

    def _mark_err(self, err: str) -> None:
        with self._lock:
            self.sync_err_count += 1
            self.last_error = str(err)[:200]

    @staticmethod
    def _decode_doc(doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        fields = doc.get("fields") or {}
        raw = (fields.get("json_data") or {}).get("stringValue")
        if raw is None:
            return None
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None

    @staticmethod
    def _encode_doc(data: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "fields": {
                "json_data": {"stringValue": json.dumps(data, ensure_ascii=False)},
                "updated_at": {"stringValue": now_cn().strftime("%Y-%m-%d %H:%M:%S")},
            }
        }

    def get_doc(self, collection: str, doc_id: str) -> Optional[Dict[str, Any]]:
        """读取单条文档；404 返回 None，其余异常抛 FirestoreSyncError。"""
        url = f"{self._base_url()}/{collection}/{doc_id}"
        try:
            resp = self._session.get(url, headers=self._headers(), timeout=self._timeout)
            if resp.status_code == 404:
                return None
            if resp.status_code != 200:
                raise FirestoreSyncError(f"GET {collection}/{doc_id} HTTP {resp.status_code}: {resp.text[:160]}")
            self._mark_ok()
            return self._decode_doc(resp.json())
        except FirestoreSyncError:
            self._mark_err(f"GET {collection}/{doc_id} failed")
            raise
        except Exception as exc:
            self._mark_err(str(exc))
            raise FirestoreSyncError(str(exc)) from exc

    def list_docs(self, collection: str, page_size: int = 200) -> List[Tuple[str, Dict[str, Any]]]:
        """分页列出集合内全部有效文档，返回 [(doc_id, dict_data), ...]。"""
        base = f"{self._base_url()}/{collection}"
        out: List[Tuple[str, Dict[str, Any]]] = []
        page_token: Optional[str] = None
        while True:
            params: Dict[str, Any] = {"pageSize": max(1, min(300, int(page_size)))}
            if page_token:
                params["pageToken"] = page_token
            try:
                resp = self._session.get(base, params=params, headers=self._headers(), timeout=self._timeout)
                if resp.status_code == 404:
                    return out
                if resp.status_code != 200:
                    raise FirestoreSyncError(f"LIST {collection} HTTP {resp.status_code}: {resp.text[:160]}")
                body = resp.json()
                for doc in body.get("documents") or []:
                    name = str(doc.get("name") or "")
                    doc_id = name.rsplit("/", 1)[-1] if "/" in name else ""
                    decoded = self._decode_doc(doc)
                    if doc_id and decoded is not None:
                        out.append((doc_id, decoded))
                page_token = body.get("nextPageToken")
                if not page_token:
                    break
            except FirestoreSyncError:
                self._mark_err(f"LIST {collection} failed")
                raise
            except Exception as exc:
                self._mark_err(str(exc))
                raise FirestoreSyncError(str(exc)) from exc
        self._mark_ok()
        return out

    def set_doc(self, collection: str, doc_id: str, data: Dict[str, Any], retries: int = 1) -> bool:
        """幂等写入（覆盖）单条文档，失败记录 last_error 但不中断主服务。"""
        body = self._encode_doc(data)
        last_err = ""
        for attempt in range(max(1, int(retries) + 1)):
            try:
                url = f"{self._base_url()}/{collection}/{doc_id}"
                resp = self._session.patch(url, json=body, headers=self._headers(), timeout=self._timeout)
                if 200 <= resp.status_code < 300:
                    self._mark_ok()
                    return True
                last_err = f"PATCH {collection}/{doc_id} HTTP {resp.status_code}: {resp.text[:140]}"
            except Exception as exc:
                last_err = f"PATCH {collection}/{doc_id} EXC: {exc}"
            if attempt < retries:
                time.sleep(0.2)
        self._mark_err(last_err)
        logger.warning("Firestore set_doc failed: %s", last_err)
        return False

    def delete_doc(self, collection: str, doc_id: str, retries: int = 1) -> bool:
        """删除单条文档（404 视为成功）。"""
        last_err = ""
        for attempt in range(max(1, int(retries) + 1)):
            try:
                url = f"{self._base_url()}/{collection}/{doc_id}"
                resp = self._session.delete(url, headers=self._headers(), timeout=self._timeout)
                if resp.status_code in (200, 204, 404):
                    self._mark_ok()
                    return True
                last_err = f"DELETE {collection}/{doc_id} HTTP {resp.status_code}: {resp.text[:140]}"
            except Exception as exc:
                last_err = f"DELETE {collection}/{doc_id} EXC: {exc}"
            if attempt < retries:
                time.sleep(0.2)
        self._mark_err(last_err)
        logger.warning("Firestore delete_doc failed: %s", last_err)
        return False

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "enabled": True,
                "project_id": self.project_id or None,
                "database_id": self.database_id,
                "hydrated": self.hydrated,
                "last_sync_at": self.last_sync_at,
                "last_error": self.last_error,
                "sync_ok_count": self.sync_ok_count,
                "sync_err_count": self.sync_err_count,
            }
