"""
顶层启动入口（兼容本地开发、Docker、Cloud Run 与 1C/512MB 云主机）。
监听端口优先读取平台注入的 PORT 环境变量（默认 8080）。
"""
from __future__ import annotations

import os
import sys

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
VENDOR_DIR = os.path.join(ROOT_DIR, "vendor")
if os.path.isdir(VENDOR_DIR) and VENDOR_DIR not in sys.path:
    sys.path.insert(0, VENDOR_DIR)

if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# 兼容缺少 libsqlite3.so.0 的精简 Serverless Python 运行时
try:
    import sqlite3  # noqa: F401
except ImportError:
    import pysqlite3 as _pysqlite3  # type: ignore
    sys.modules["sqlite3"] = _pysqlite3


if __name__ == "__main__":
    import uvicorn

    from app.config import settings
    from app.server import app

    uvicorn.run(app, host=settings.host, port=settings.port, reload=False, log_level="info")
