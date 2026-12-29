"""
应用配置与轻量运行时辅助（专为 1 vCPU / 512 MiB 环境设计）。
所有密钥均从环境变量或本地 SQLite 读取，绝不硬编码任何凭证。
"""
from __future__ import annotations

import ctypes
import gc
import os
from pathlib import Path
from typing import Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT_DIR / "web"
DEFAULT_DATA_DIR = Path(os.environ.get("IVN_DATA_DIR") or (ROOT_DIR / "data"))
DEFAULT_DB_PATH = DEFAULT_DATA_DIR / "notifier.db"

_TRUTHY = ("1", "true", "yes", "on")
_LIBC = None
_LIBC_TRIED = False


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in _TRUTHY


def env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return max(lo, min(hi, int(str(raw).strip())))
    except ValueError:
        return default


def env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return max(lo, min(hi, float(str(raw).strip())))
    except ValueError:
        return default


class Settings:
    """运行期动态配置视图（便于单元测试通过 patch.dict(os.environ) 覆盖）。"""

    @property
    def host(self) -> str:
        return (os.environ.get("APP_HOST") or "0.0.0.0").strip() or "0.0.0.0"

    @property
    def port(self) -> int:
        raw = os.environ.get("PORT") or os.environ.get("APP_PORT") or "8080"
        try:
            return int(raw)
        except ValueError:
            return 8080

    @property
    def db_path(self) -> Path:
        raw = (os.environ.get("IVN_DB_PATH") or "").strip()
        if raw:
            return Path(raw)
        data_dir = (os.environ.get("IVN_DATA_DIR") or "").strip()
        if data_dir:
            return Path(data_dir) / "notifier.db"
        return DEFAULT_DB_PATH

    @property
    def poll_interval_sec(self) -> int:
        return env_int("IVN_POLL_INTERVAL_SEC", 25, 10, 300)

    @property
    def offhours_interval_sec(self) -> int:
        return env_int("IVN_OFFHOURS_INTERVAL_SEC", 600, 60, 3600)

    @property
    def event_retention_days(self) -> int:
        return env_int("IVN_EVENT_RETENTION_DAYS", 30, 1, 180)

    @property
    def max_events_stored(self) -> int:
        return env_int("IVN_MAX_EVENTS_STORED", 2000, 100, 20000)

    @property
    def auto_monitor_enabled(self) -> bool:
        return not env_bool("IVN_DISABLE_MONITOR", False)

    @property
    def api_token(self) -> str:
        """可选访问口令；为空时允许单机免密访问，非空时校验 X-API-Token / Bearer / Cookie。"""
        return (os.environ.get("IVN_API_TOKEN") or "").strip()

    @property
    def http_proxy(self) -> str:
        return (os.environ.get("IVN_HTTP_PROXY") or "").strip()

    @property
    def trust_env_proxy(self) -> bool:
        return env_bool("IVN_TRUST_ENV", False)

    @property
    def firestore_database_id(self) -> str:
        """可选 Firestore 数据库 ID；留空时纯本地 SQLite 运行，非空时启用 Firestore+SQLite 双模式。"""
        return (os.environ.get("IVN_FIRESTORE_DATABASE") or "").strip()

    @property
    def firestore_project_id(self) -> str:
        for key in ("IVN_FIRESTORE_PROJECT", "GOOGLE_CLOUD_PROJECT", "GCP_PROJECT"):
            val = (os.environ.get(key) or "").strip()
            if val:
                return val
        return ""

    @property
    def firestore_enabled(self) -> bool:
        return bool(self.firestore_database_id)


settings = Settings()


def mask_secret(value: str, visible_tail: int = 4) -> str:
    """对 Webhook URL / Token 脱敏展示，避免明文凭证泄露到接口或日志。"""
    s = str(value or "").strip()
    if not s:
        return ""
    if len(s) <= visible_tail + 4:
        return "*" * len(s)
    if s.startswith(("http://", "https://")):
        # 保留协议与域名，遮蔽路径后半段与查询参数
        scheme_end = s.find("://") + 3
        slash = s.find("/", scheme_end)
        if slash == -1:
            return s
        prefix = s[: slash + 1]
        tail = s[-visible_tail:]
        return f"{prefix}****{tail}"
    return f"{s[:2]}****{s[-visible_tail:]}"


def get_rss_mb() -> Optional[float]:
    """读取当前进程 VmRSS（MiB）；非 Linux 环境返回 None。"""
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return round(float(parts[1]) / 1024.0, 1)
    except OSError:
        return None
    return None


def release_memory(trim_glibc: bool = True) -> Optional[float]:
    """主动触发 Python GC 并调用 glibc malloc_trim(0) 归还空闲堆页。"""
    global _LIBC, _LIBC_TRIED
    gc.collect()
    if trim_glibc:
        if not _LIBC_TRIED:
            _LIBC_TRIED = True
            try:
                lib = ctypes.CDLL("libc.so.6")
                if hasattr(lib, "malloc_trim"):
                    lib.malloc_trim.argtypes = [ctypes.c_size_t]
                    lib.malloc_trim.restype = ctypes.c_int
                    _LIBC = lib
            except Exception:
                _LIBC = None
        if _LIBC is not None:
            try:
                _LIBC.malloc_trim(0)
            except Exception:
                pass
    return get_rss_mb()
