"""时间迁移子系统的运行时服务单例。

路由层每次请求通过 :func:`get_service` 取服务；测试可用
:func:`configure_temporal` 把数据库指向 tmp_path 后重建单例。
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

from app.temporal.assessment import TemporalService
from app.temporal.db import default_db_path

_lock = threading.Lock()
_service: TemporalService | None = None
_db_path: str | None = None


def resolve_db_path() -> str:
    return os.environ.get("TEMPORAL_DB_PATH", str(default_db_path()))


def configure_temporal(db_path: str | Path | None) -> TemporalService:
    """显式配置（测试/脚本宿主）：重建单例。"""
    global _service, _db_path
    with _lock:
        _db_path = str(db_path) if db_path is not None else resolve_db_path()
        _service = TemporalService(_db_path)
        return _service


def get_service() -> TemporalService:
    global _service
    if _service is None:
        with _lock:
            if _service is None:
                _db_path = resolve_db_path()
                _service = TemporalService(_db_path)
    return _service


def reset_service() -> None:
    global _service, _db_path
    with _lock:
        _service = None
        _db_path = None
