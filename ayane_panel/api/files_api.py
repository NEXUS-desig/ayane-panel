"""文件管理 API：目录浏览/搜索/读写/新建/删除/重命名/chmod/分片上传/
Range 下载/目录 zip 流。

路由（全部需登录；POST 另需 CSRF）：
- ``GET  /api/files/roots`` → ``{"roots": ["C:\\\\", ...] | ["/"]}``
- ``GET  /api/files/list?path=&show_hidden=1`` → ``{"path", "parent", "entries"}``
  （``path`` 省略/空 → 家目录；``show_hidden`` 默认 true，``0/false/no/off`` 隐藏点文件；
  entry: ``{name, path, is_dir, size, mtime, mode}``，目录在前按名不区分大小写排序）
- ``GET  /api/files/search?path=&q=&limit=100`` → ``{"results": [...], "query": q}``
  （``q`` 必填非空，否则 400 ``err.invalid_arg``；``limit`` 夹取 1–1000；
   result 为 entry + ``rel``）
- ``GET  /api/files/read?path=`` → ``{"content", "truncated", "size"}``
  （二进制含 NUL → 400 ``err.not_text``）
- ``POST /api/files/save {path, content}`` → ``{}``；审计 ``file.save``
- ``POST /api/files/mkdir {path}`` → ``{}``；审计 ``file.mkdir``
- ``POST /api/files/newfile {path}`` → ``{}``；审计 ``file.newfile``
- ``POST /api/files/delete {paths}`` → ``{"deleted": n}``；审计 ``file.delete``
- ``POST /api/files/rename {src, dst}`` → ``{}``；审计 ``file.rename``
- ``POST /api/files/chmod {path, mode}`` → ``{}``；审计 ``file.chmod``
  （Windows → 501 ``err.unsupported``）
- ``POST /api/files/upload/init {dir, name, size, overwrite?}`` → ``{"id", "offset", "part"}``；
  ``overwrite`` 严格解析（仅布尔值或字符串 ``"1"/"0"/"true"/"false"``，其余 400）；
  审计 ``file.upload.init``（成功/失败均记录）
- ``POST /api/files/upload/chunk?id=&offset=``（原始请求体，任意 Content-Type，
  单次 ≤ 32MB）→ ``{"offset", "done"}``；**任何失败**（400/404/409/403/500，
  含字节已追加后 ``os.replace`` 失败）都尽力审计 ``file.upload.chunk`` ok=false；
  成功的中间分片不写审计（降低正常上传噪声），写满（``done=true``）时审计
  ``file.upload``（target 为最终文件完整路径；409 ``err.offset_conflict`` 时
  ``data={"offset": n}``，调用方据此续传）
- ``POST /api/files/upload/cancel {id}`` → ``{}``；审计 ``file.upload.cancel``
- ``GET  /api/files/download?path=`` → 文件流（``application/octet-stream``，
  支持 ``Range``：206/416，``Content-Disposition`` 带 ASCII 回退与 ``filename*=UTF-8''``）
- ``GET  /api/files/download-dir?path=`` → zip 流（``application/zip``，
  ``Content-Disposition`` 带 ``<目录名>.zip``，不落盘、不 gzip）

所有写操作失败时记录 ``ok=false``（尽力写入审计，审计失败不掩盖真实结果），
然后原样抛出错误由 HTTP 层渲染统一错误信封。
"""

from __future__ import annotations

import os
import re
import urllib.parse
from typing import Any, Callable, Optional, Union

from .. import files
from ..errors import ApiError
from ..files import UploadManager
from ..httpd import Ctx, Response, Router

MAX_CHUNK_BYTES = 32 * 1024 * 1024  # 单次分片上限 32 MB
DEFAULT_SEARCH_LIMIT = files.DEFAULT_SEARCH_LIMIT
MIN_SEARCH_LIMIT = 1
MAX_SEARCH_LIMIT = 1000
UPLOAD_APP_ATTR = "upload_manager"


# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------


def _audit(
    ctx: Ctx, action: str, target: str = "", ok: bool = True, detail: str = ""
) -> None:
    """尽力写入审计（审计失败不掩盖真实结果/错误）。"""
    audit = getattr(ctx.app, "audit", None)
    if audit is None:
        return
    try:
        audit.log(
            action,
            target=target,
            ok=ok,
            detail=detail,
            user=ctx.user or "",
            ip=ctx.ip,
        )
    except Exception:  # noqa: BLE001 - 审计失败不应影响请求处理
        pass


def _audit_write(
    ctx: Ctx,
    action: str,
    target: str,
    fn: Callable[[], Any],
    detail: Union[str, Callable[[Any], str]] = "",
) -> Any:
    """执行写操作 ``fn``，成功/失败都尽力写审计，然后返回结果或原样抛出异常。"""
    try:
        result = fn()
    except Exception as exc:
        _audit(ctx, action, target=target, ok=False, detail=str(exc))
        raise
    if callable(detail):
        try:
            detail_text = str(detail(result))
        except Exception:  # noqa: BLE001
            detail_text = ""
    else:
        detail_text = str(detail)
    _audit(ctx, action, target=target, ok=True, detail=detail_text)
    return result


def _target(value: Any) -> str:
    """审计 target 的安全字符串化。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _require_query_str(ctx: Ctx, name: str) -> str:
    value = ctx.query.get(name)
    if not isinstance(value, str) or not value:
        raise ApiError("err.invalid_arg", 400, f"{name} is required")
    return value


def _parse_bool(raw: Any, default: bool = True) -> bool:
    if raw is None or raw == "":
        return default
    text = str(raw).strip().lower()
    if text in ("0", "false", "no", "off"):
        return False
    if text in ("1", "true", "yes", "on"):
        return True
    return default


def _parse_overwrite(raw: Any) -> bool:
    """严格解析上传 ``overwrite`` 开关：``None``/缺省 → False。

    仅接受真正的布尔值，或字符串 ``"1"/"0"/"true"/"false"``（大小写不敏感）；
    其它任何值（如整数、``"yes"``、``"invalid"``）→ ``err.invalid_arg``。
    这是破坏性开关（会覆盖同名文件），不能依赖 Python 真值判断
    （否则字符串 ``"false"`` 会被当成 True）。
    """
    if raw is None:
        return False
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in ("1", "true"):
            return True
        if text in ("0", "false"):
            return False
    raise ApiError(
        "err.invalid_arg", 400, "overwrite must be a boolean (true/false/1/0)"
    )


def _parse_limit(raw: Any, default: int, minimum: int, maximum: int) -> int:
    if raw is None or raw == "":
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def _manager(ctx: Ctx) -> UploadManager:
    """取当前 app 的上传管理器（``register`` 时创建并挂在 app 上）。"""
    mgr = getattr(ctx.app, UPLOAD_APP_ATTR, None)
    if mgr is None:
        mgr = UploadManager(ctx.app.data_dir)
        try:
            setattr(ctx.app, UPLOAD_APP_ATTR, mgr)
        except Exception:  # noqa: BLE001
            pass
    return mgr


def content_disposition(filename: str) -> str:
    """构造 ``attachment`` 的 Content-Disposition（ASCII 回退 + RFC 5987 UTF-8）。"""
    fallback = filename.encode("ascii", "ignore").decode("ascii")
    fallback = re.sub(r'[\\"\r\n\x00-\x1f]', "_", fallback).strip()
    if not fallback or fallback in (".", ".."):
        fallback = "download"
    encoded = urllib.parse.quote(filename, safe="")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


def zip_filename(path: str) -> str:
    """目录下载的 zip 文件名：``<目录名>.zip``；根目录用盘符/``root``。"""
    norm = os.path.normpath(path)
    base = os.path.basename(norm)
    if not base:
        drive, _rest = os.path.splitdrive(norm)
        base = drive.rstrip(":\\/") or "root"
    return base + ".zip"


# ---------------------------------------------------------------------------
# 只读接口
# ---------------------------------------------------------------------------


def list_roots(ctx: Ctx) -> Response:
    del ctx
    return Response.ok({"roots": files.roots()})


def list_files(ctx: Ctx) -> Response:
    raw_path = ctx.query.get("path")
    path: Optional[str] = raw_path if raw_path else None
    show_hidden = _parse_bool(ctx.query.get("show_hidden"), default=True)
    return Response.ok(files.list_dir(path, show_hidden=show_hidden))


def search_files(ctx: Ctx) -> Response:
    raw_path = ctx.query.get("path")
    root: Optional[str] = raw_path if raw_path else None
    query = ctx.query.get("q")
    if not isinstance(query, str) or not query.strip():
        raise ApiError("err.invalid_arg", 400, "q is required")
    query = query.strip()
    limit = _parse_limit(
        ctx.query.get("limit"), DEFAULT_SEARCH_LIMIT, MIN_SEARCH_LIMIT, MAX_SEARCH_LIMIT
    )
    results = files.search(root, query, limit=limit)
    return Response.ok({"results": results, "query": query})


def read_file(ctx: Ctx) -> Response:
    path = _require_query_str(ctx, "path")
    return Response.ok(files.read_text(path))


# ---------------------------------------------------------------------------
# 写接口（全部审计）
# ---------------------------------------------------------------------------


def save_file(ctx: Ctx) -> Response:
    data = ctx.json
    raw_path = data.get("path")
    content = data.get("content")
    target = _target(raw_path)
    _audit_write(
        ctx,
        "file.save",
        target,
        lambda: files.save_text(raw_path, content),
        detail=lambda _res: f"{len(content.encode('utf-8'))} bytes"
        if isinstance(content, str)
        else "",
    )
    return Response.ok({})


def mkdir_dir(ctx: Ctx) -> Response:
    data = ctx.json
    raw_path = data.get("path")
    _audit_write(ctx, "file.mkdir", _target(raw_path), lambda: files.mkdir(raw_path))
    return Response.ok({})


def newfile_file(ctx: Ctx) -> Response:
    data = ctx.json
    raw_path = data.get("path")
    _audit_write(
        ctx, "file.newfile", _target(raw_path), lambda: files.new_file(raw_path)
    )
    return Response.ok({})


def delete_files(ctx: Ctx) -> Response:
    data = ctx.json
    raw_paths = data.get("paths")
    if isinstance(raw_paths, (list, tuple)):
        target = "; ".join(_target(p) for p in raw_paths)[:500]
    else:
        target = _target(raw_paths)
    result = _audit_write(
        ctx,
        "file.delete",
        target,
        lambda: files.delete_paths(raw_paths),
        detail=lambda res: f"deleted={res.get('deleted', 0)}",
    )
    return Response.ok(result)


def rename_file(ctx: Ctx) -> Response:
    data = ctx.json
    src = data.get("src")
    dst = data.get("dst")
    target = f"{_target(src)} -> {_target(dst)}" if isinstance(src, str) else _target(src)
    _audit_write(ctx, "file.rename", target, lambda: files.rename(src, dst))
    return Response.ok({})


def chmod_file(ctx: Ctx) -> Response:
    data = ctx.json
    raw_path = data.get("path")
    mode = data.get("mode")
    detail = mode if isinstance(mode, str) else ""
    _audit_write(
        ctx,
        "file.chmod",
        _target(raw_path),
        lambda: files.chmod(raw_path, mode),
        detail=detail,
    )
    return Response.ok({})


# ---------------------------------------------------------------------------
# 分片上传
# ---------------------------------------------------------------------------


def upload_init(ctx: Ctx) -> Response:
    data = ctx.json
    dir_raw = data.get("dir")
    name_raw = data.get("name")
    size_raw = data.get("size")
    if isinstance(dir_raw, str) and isinstance(name_raw, str):
        target = os.path.join(dir_raw, name_raw)
    elif dir_raw is None and name_raw is None:
        target = ""
    else:
        target = f"{_target(dir_raw)}/{_target(name_raw)}"
    try:
        overwrite = _parse_overwrite(data.get("overwrite"))
    except Exception as exc:
        _audit(ctx, "file.upload.init", target=target, ok=False, detail=str(exc))
        raise
    mgr = _manager(ctx)
    result = _audit_write(
        ctx,
        "file.upload.init",
        target,
        lambda: mgr.init(dir_raw, name_raw, size_raw, overwrite=overwrite),
        detail=lambda res: f"size={_target(size_raw)} overwrite={overwrite} "
        f"offset={res.get('offset', 0)}",
    )
    return Response.ok(result)


def _audit_chunk_failure(ctx: Ctx, target: str, exc: BaseException) -> None:
    """分片失败一律 best-effort 审计 ``file.upload.chunk``（ok=False）。"""
    if isinstance(exc, ApiError):
        detail = f"{exc.code}: {exc.message}" if exc.message else exc.code
    else:
        detail = str(exc) or type(exc).__name__
    _audit(ctx, "file.upload.chunk", target=target, ok=False, detail=detail)


def upload_chunk(ctx: Ctx) -> Response:
    """追加分片：任何失败都写 ``file.upload.chunk`` ok=False 审计。

    成功但未完成的中间分片不写审计（降低正常上传噪声）；全部完成时写
    ``file.upload``（target=最终文件路径）。``mgr.chunk`` 可能在已向 ``.part``
    追加字节后于 ``os.replace`` 处失败（500/403），此类失败同样被审计。
    """
    raw_id = ctx.query.get("id")
    uid = raw_id.strip() if isinstance(raw_id, str) else ""
    target = uid
    try:
        if not uid:
            raise ApiError("err.invalid_arg", 400, "id is required")
        raw_offset = ctx.query.get("offset")
        offset_text = "" if raw_offset is None else str(raw_offset).strip()
        if not offset_text or not re.match(r"^[0-9]+$", offset_text):
            raise ApiError(
                "err.invalid_arg", 400, "offset must be a non-negative integer"
            )
        offset = int(offset_text)
        body = ctx.req.body
        if len(body) > MAX_CHUNK_BYTES:
            raise ApiError(
                "err.invalid_arg",
                400,
                f"chunk too large: {len(body)} bytes (max {MAX_CHUNK_BYTES})",
            )
        mgr = _manager(ctx)
        entry = mgr.get(uid)
        if entry is not None:
            target = os.path.join(entry["dir"], entry["name"])
        result = mgr.chunk(uid, offset, body)
    except Exception as exc:
        _audit_chunk_failure(ctx, target, exc)
        raise
    if result.get("done"):
        _audit(
            ctx,
            "file.upload",
            target=target,
            ok=True,
            detail=f"size={result.get('offset', 0)}",
        )
    return Response.ok(result)


def upload_cancel(ctx: Ctx) -> Response:
    data = ctx.json
    raw_id = data.get("id")
    target = _target(raw_id)
    if not isinstance(raw_id, str) or not raw_id:
        _audit(ctx, "file.upload.cancel", target=target, ok=False, detail="invalid id")
        raise ApiError("err.invalid_arg", 400, "id is required")
    mgr = _manager(ctx)
    _audit_write(ctx, "file.upload.cancel", target, lambda: mgr.cancel(raw_id))
    return Response.ok({})


# ---------------------------------------------------------------------------
# 下载
# ---------------------------------------------------------------------------


def download_file(ctx: Ctx) -> Response:
    path = _require_query_str(ctx, "path")
    range_header = ctx.req.headers.get("range")
    status, headers, iterator, _length = files.download_range(path, range_header)
    if status == 416:
        return Response(status=416, body=b"", headers=headers, content_type=None)
    filename = os.path.basename(os.path.normpath(path)) or "download"
    headers["Content-Disposition"] = content_disposition(filename)
    return Response(
        status=status,
        body=iterator,
        headers=headers,
        content_type="application/octet-stream",
    )


def download_dir(ctx: Ctx) -> Response:
    path = _require_query_str(ctx, "path")
    stream = files.zip_stream(path)  # 参数校验立即执行（缺失/非目录抛 ApiError）
    headers = {"Content-Disposition": content_disposition(zip_filename(path))}
    return Response(
        status=200,
        body=stream,
        headers=headers,
        content_type="application/zip",
    )


# ---------------------------------------------------------------------------
# 路由注册
# ---------------------------------------------------------------------------


def register(router: Router, app: Any) -> None:
    """注册文件 API；为当前 app 创建唯一 ``UploadManager(app.data_dir)``。"""
    setattr(app, UPLOAD_APP_ATTR, UploadManager(app.data_dir))
    router.add("GET", "/api/files/roots", list_roots)
    router.add("GET", "/api/files/list", list_files)
    router.add("GET", "/api/files/search", search_files)
    router.add("GET", "/api/files/read", read_file)
    router.add("POST", "/api/files/save", save_file)
    router.add("POST", "/api/files/mkdir", mkdir_dir)
    router.add("POST", "/api/files/newfile", newfile_file)
    router.add("POST", "/api/files/delete", delete_files)
    router.add("POST", "/api/files/rename", rename_file)
    router.add("POST", "/api/files/chmod", chmod_file)
    router.add("POST", "/api/files/upload/init", upload_init)
    router.add("POST", "/api/files/upload/chunk", upload_chunk)
    router.add("POST", "/api/files/upload/cancel", upload_cancel)
    router.add("GET", "/api/files/download", download_file)
    router.add("GET", "/api/files/download-dir", download_dir)


__all__ = [
    "DEFAULT_SEARCH_LIMIT",
    "MAX_CHUNK_BYTES",
    "MAX_SEARCH_LIMIT",
    "MIN_SEARCH_LIMIT",
    "UPLOAD_APP_ATTR",
    "_parse_overwrite",
    "chmod_file",
    "content_disposition",
    "delete_files",
    "download_dir",
    "download_file",
    "list_files",
    "list_roots",
    "mkdir_dir",
    "newfile_file",
    "read_file",
    "register",
    "rename_file",
    "save_file",
    "search_files",
    "upload_cancel",
    "upload_chunk",
    "upload_init",
    "zip_filename",
]
