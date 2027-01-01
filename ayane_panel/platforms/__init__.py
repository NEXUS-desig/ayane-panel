"""平台适配层：统一 ``Backend`` 契约、异常、纯函数解析器与平台实现。"""

from __future__ import annotations

from .base import (
    Backend,
    CAPABILITY_MODULES,
    InvalidArg,
    NeedsAdmin,
    NotFound,
    OpsError,
    PlatformError,
    Unsupported,
)
from .detect import get_backend

__all__ = [
    "Backend",
    "CAPABILITY_MODULES",
    "InvalidArg",
    "NeedsAdmin",
    "NotFound",
    "OpsError",
    "PlatformError",
    "Unsupported",
    "get_backend",
]
