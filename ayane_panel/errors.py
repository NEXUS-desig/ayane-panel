"""Ayane Panel 错误类型、错误码 → HTTP 状态码映射与平台异常映射辅助。

API 错误信封统一为 ``{"ok": false, "code": "err.xxx", "message": "..."}``
（``data`` 仅在需要附加结构化信息时出现）。前端按 ``code`` 翻译，
``message`` 为英文备用说明。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

# 全局错误码目录 → HTTP 状态码（Task 10 前端 i18n 按此目录翻译）。
# 除目录条目外，仅额外保留：err.password_wrong（区分旧密码错误，400）与
# err.not_text（Task 6 文件读取遇到二进制内容，400）。未知错误码默认 400。
STATUS_BY_CODE: Dict[str, int] = {
    # 400
    "err.bad_request": 400,
    "err.invalid_arg": 400,
    "err.not_dir": 400,
    "err.is_dir": 400,
    "err.password_wrong": 400,
    "err.not_text": 400,
    # 401
    "err.unauthorized": 401,
    "err.login_failed": 401,
    # 403
    "err.forbidden": 403,
    "err.csrf": 403,
    "err.needs_admin": 403,
    "err.permission_denied": 403,
    # 404
    "err.not_found": 404,
    # 409
    "err.exists": 409,
    "err.offset_conflict": 409,
    # 429
    "err.rate_limited": 429,
    # 500
    "err.internal": 500,
    "err.op_failed": 500,
    # 501
    "err.unsupported": 501,
}

DEFAULT_STATUS = 400


def status_for_code(code: str) -> int:
    """返回错误码对应的 HTTP 状态码（未知码 → 400）。"""
    return STATUS_BY_CODE.get(code, DEFAULT_STATUS)


class ApiError(Exception):
    """可映射为 JSON 错误信封的异常。

    ``status`` 省略（``None``）时按 ``STATUS_BY_CODE`` 推导；显式传入则优先。
    """

    def __init__(
        self,
        code: str,
        status: Optional[int] = None,
        message: str = "",
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not isinstance(code, str) or not code:
            code = "err.internal"
        self.code = code
        self.status = int(status) if status is not None else status_for_code(code)
        self.message = "" if message is None else str(message)
        self.data = data
        super().__init__(self.message or self.code)

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "ok": False,
            "code": self.code,
            "message": self.message,
        }
        if self.data is not None:
            payload["data"] = self.data
        return payload


class InvalidArg(ApiError):
    """参数/请求内容不合法（HTTP 400）。

    便于后续任务与平台层复用；默认错误码 ``err.invalid_arg``，
    可在构造时通过 ``code`` 指定更具体的错误码（如 ``err.not_text``）。
    """

    def __init__(
        self,
        message: str = "",
        code: str = "err.invalid_arg",
        data: Optional[Dict[str, Any]] = None,
        status: Optional[int] = None,
    ) -> None:
        super().__init__(code, status, message, data)


# 平台层（Task 4+）异常类名 → (错误码, HTTP 状态码)。
# 约定：平台异常若自带 ``code`` 属性（str），优先使用它；可同时提供
# ``status``（int）与 ``data``（dict）。``OffsetConflict`` 的
# ``expected_offset`` 会被映射为 ``data={"offset": n}``。
PLATFORM_EXCEPTION_MAP: Dict[str, tuple] = {
    "InvalidArg": ("err.invalid_arg", 400),
    "NeedsAdmin": ("err.needs_admin", 403),
    "Unsupported": ("err.unsupported", 501),
    "NotFound": ("err.not_found", 404),
    "OpsError": ("err.op_failed", 500),
    "OffsetConflict": ("err.offset_conflict", 409),
    "Exists": ("err.exists", 409),
}


def platform_error_mapper(exc: BaseException) -> Optional[ApiError]:
    """把平台/文件层异常映射为 ``ApiError``；无法识别时返回 ``None``。

    设计为不导入 ``ayane_panel.platforms``（Task 3 尚不存在该包），
    通过鸭子类型（``code``/``status``/``data`` 属性与类名）识别。
    后续任务可在 ``build_app`` 里设置 ``app.error_mapper = platform_error_mapper``。
    """
    if isinstance(exc, ApiError):
        return exc

    # 1) 异常自带 code 属性（如 InvalidArg(code="err.not_text")）
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        status = getattr(exc, "status", None)
        if isinstance(status, bool) or not isinstance(status, int):
            status = None
        data = getattr(exc, "data", None)
        if not isinstance(data, dict):
            data = None
        return ApiError(code, status, str(exc), data)

    # 2) 按类名映射（沿 MRO 查找，兼容平台异常的窄子类）
    name = ""
    spec = None
    for cls in type(exc).__mro__:
        spec = PLATFORM_EXCEPTION_MAP.get(cls.__name__)
        if spec is not None:
            name = cls.__name__
            break
    if spec is not None:
        code, status = spec
        data = getattr(exc, "data", None)
        if not isinstance(data, dict):
            data = None
        if data is None and name == "OffsetConflict":
            offset = getattr(exc, "offset", None)
            if offset is None:
                offset = getattr(exc, "expected_offset", None)
            if offset is not None:
                data = {"offset": offset}
        return ApiError(code, status, str(exc), data)

    # 3) 标准库权限异常
    if isinstance(exc, PermissionError):
        return ApiError("err.permission_denied", 403, str(exc))

    return None


__all__ = [
    "ApiError",
    "DEFAULT_STATUS",
    "InvalidArg",
    "PLATFORM_EXCEPTION_MAP",
    "STATUS_BY_CODE",
    "platform_error_mapper",
    "status_for_code",
]
