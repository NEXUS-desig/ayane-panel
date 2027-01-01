"""跨平台文件管理核心：列表/搜索/读写/新建/删除/重命名/chmod/分片上传/
Range 下载/目录 zip 流。

仅使用标准库（``os``/``pathlib``/``shutil``/``tempfile``/``zipfile``/``hashlib``/
``threading``/``queue``），不直接依赖 ``sys.platform``；平台差异仅在确有必要时
用 ``os.name`` 判断（如 Windows 上 ``chmod`` 抛 ``err.unsupported``、盘符根列表）。

约定
----
- 所有函数对参数做类型校验，遇到非法参数抛 ``ApiError("err.invalid_arg", 400)``；
  文件系统错误按类型映射为目录中的错误码（``err.not_found`` / ``err.not_dir`` /
  ``err.is_dir`` / ``err.exists`` / ``err.permission_denied`` / ``err.op_failed``），
  由 HTTP 层直接渲染为统一错误信封。
- 路径均经 ``os.path.abspath`` 规范化后返回；``realpath`` 仅用于上传临时文件 id
  的计算与注册表存储，避免符号链接导致的目录漂移。
- 上传临时文件命名 ``.ayane-upload-<id>.part``，在列表/搜索/zip 中永远隐藏。
- 删除/重命名拒绝根路径（POSIX ``/``、Windows 盘符根 ``C:\\``、UNC 共享根）。

接口摘要
--------
- ``roots() -> list[str]``
- ``list_dir(path=None, show_hidden=True) -> {path, parent, entries}``
- ``search(root=None, query="", limit=100) -> list[entry + rel]``
- ``read_text(path, max_bytes=2_000_000) -> {content, truncated, size}``
- ``save_text(path, content) -> {}``（原子写入）
- ``mkdir(path) / new_file(path) / rename(src, dst) / chmod(path, mode_str) -> {}``
- ``delete_paths(paths) -> {"deleted": n}``
- ``UploadManager(data_dir)``：``init`` / ``chunk`` / ``cancel`` / ``get``
- ``download_range(path, range_header=None) -> (status, headers, iterator, length)``
- ``zip_stream(dirpath) -> Iterator[bytes]``（生成器，不落盘）
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import stat
import tempfile
import threading
import time
import zipfile
from collections import deque
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .errors import ApiError

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

UPLOAD_PART_PREFIX = ".ayane-upload-"
UPLOAD_PART_SUFFIX = ".part"
UPLOAD_REGISTRY_NAME = "uploads.json"
MAX_UPLOAD_SIZE = 64 * 1024 * 1024 * 1024  # 64 GB
MAX_SEARCH_DEPTH = 8
DEFAULT_SEARCH_LIMIT = 100
DEFAULT_READ_MAX_BYTES = 2_000_000
DOWNLOAD_CHUNK_BYTES = 64 * 1024
ZIP_QUEUE_CHUNKS = 8

_FILE_ATTRIBUTE_HIDDEN = 0x2
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_MODE_RE = re.compile(r"^[0-7]{3,4}$")
_RANGE_NUM_RE = re.compile(r"^[0-9]+$")
_SAVE_TMP_PREFIX = ".ayane-save-"
_ZIP_SENTINEL = object()


# ---------------------------------------------------------------------------
# 错误映射与通用校验
# ---------------------------------------------------------------------------


def _map_os_error(exc: BaseException) -> ApiError:
    """把文件系统异常映射为统一 ``ApiError``（已是 ``ApiError`` 时原样返回）。"""
    if isinstance(exc, ApiError):
        return exc
    if isinstance(exc, PermissionError):
        return ApiError("err.permission_denied", 403, str(exc))
    if isinstance(exc, FileNotFoundError):
        return ApiError("err.not_found", 404, str(exc))
    if isinstance(exc, IsADirectoryError):
        return ApiError("err.is_dir", 400, str(exc))
    if isinstance(exc, NotADirectoryError):
        return ApiError("err.not_dir", 400, str(exc))
    if isinstance(exc, FileExistsError):
        return ApiError("err.exists", 409, str(exc))
    if isinstance(exc, OSError):
        return ApiError("err.op_failed", 500, str(exc))
    message = str(exc) or type(exc).__name__
    return ApiError("err.internal", 500, message)


def _require_path(value: Any, label: str = "path") -> str:
    """校验路径参数为非空字符串且不含 NUL。"""
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ApiError("err.invalid_arg", 400, f"{label} must be a non-empty string")
    return value


def _is_upload_part(name: str) -> bool:
    """是否为上传临时分片文件（``.ayane-upload-*.part``）。"""
    return (
        isinstance(name, str)
        and name.startswith(UPLOAD_PART_PREFIX)
        and name.endswith(UPLOAD_PART_SUFFIX)
    )


def _part_basename(uid: str) -> str:
    return f"{UPLOAD_PART_PREFIX}{uid}{UPLOAD_PART_SUFFIX}"


def _is_hidden(name: str, st: os.stat_result) -> bool:
    """隐藏文件判定：点文件，或 Windows 隐藏属性。"""
    if name.startswith("."):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs and (attrs & _FILE_ATTRIBUTE_HIDDEN))


def _is_reparse_or_symlink(entry_or_path: Any) -> bool:
    """条目/路径是否为符号链接或 Windows 重解析点（junction 等）。

    判定顺序（任一命中即视为链接，供搜索下钻与 zip 遍历跳过以防环/越界）：

    1. ``DirEntry.is_symlink()``（全平台，Python 3.9+）；
    2. ``DirEntry.is_junction()``（仅 Python 3.12+；旧版本无此方法）；
    3. ``os.lstat(path).st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT (0x400)``
       —— Windows 上 junction/挂载点等重解析点都带该属性，Python 3.9–3.11
       没有 ``is_junction`` 时由此回退兜底（POSIX ``stat_result`` 无该属性 → 0）。

    参数可为 ``os.DirEntry`` 或路径字符串。``lstat`` 失败时保守视为链接。
    """
    if isinstance(entry_or_path, str):
        path: Optional[str] = entry_or_path
        de: Any = None
    else:
        de = entry_or_path
        raw_path = getattr(de, "path", None)
        path = raw_path if isinstance(raw_path, str) else None

    if de is not None:
        is_symlink = getattr(de, "is_symlink", None)
        if callable(is_symlink):
            try:
                if is_symlink():
                    return True
            except OSError:
                return True
        is_junction = getattr(de, "is_junction", None)
        if callable(is_junction):
            try:
                if is_junction():
                    return True
            except OSError:
                return True
    if not path:
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs and (attrs & _FILE_ATTRIBUTE_REPARSE_POINT))


def _format_mode(st_mode: int) -> str:
    """POSIX 返回 ``stat.filemode``（如 ``drwxr-xr-x``）；Windows 返回空串。"""
    if os.name == "nt":
        return ""
    return stat.filemode(st_mode)


def _stat_path(path_abs: str, original: str = "") -> os.stat_result:
    """``os.stat`` 并把异常映射为 ``ApiError``。"""
    try:
        return os.stat(path_abs)
    except PermissionError as exc:
        raise ApiError("err.permission_denied", 403, str(exc)) from exc
    except FileNotFoundError as exc:
        raise ApiError(
            "err.not_found", 404, f"path does not exist: {original or path_abs}"
        ) from exc
    except OSError as exc:
        raise _map_os_error(exc) from exc


def is_root_path(path: Any) -> bool:
    """判断路径是否为根（``/``、``C:\\``、裸盘符 ``C:``、UNC 共享根等）。"""
    if not isinstance(path, str) or not path:
        return False
    if path in ("/", "\\"):
        return True
    try:
        drive, rest = os.path.splitdrive(path)
    except (TypeError, ValueError):
        drive, rest = "", path
    if drive and rest in ("", "/", "\\"):
        return True
    try:
        norm = os.path.normpath(path)
        abspath = os.path.abspath(norm)
    except (OSError, ValueError):
        return False
    if norm in ("/", "\\"):
        return True
    if os.path.dirname(norm) == norm and os.path.dirname(abspath) == abspath:
        return True
    if os.path.dirname(abspath) == abspath:
        return True
    try:
        parts = Path(abspath).parts
    except (ValueError, OSError):
        return False
    return len(parts) <= 1


# ---------------------------------------------------------------------------
# 根目录 / 默认目录 / 目录项
# ---------------------------------------------------------------------------


def roots() -> List[str]:
    """可浏览的根：Windows 返回存在的盘符 ``C:\\``；POSIX 返回 ``["/"]``。"""
    if os.name == "nt":
        found = [
            f"{letter}:\\"
            for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            if os.path.exists(f"{letter}:\\")
        ]
        return found or ["C:\\"]
    return ["/"]


def default_dir() -> str:
    """默认目录：用户家目录（不存在时退回第一个根）。"""
    try:
        home = str(Path.home())
    except (RuntimeError, KeyError):
        home = ""
    if home and os.path.isdir(home):
        return os.path.abspath(home)
    all_roots = roots()
    return all_roots[0] if all_roots else os.path.abspath(os.sep)


def _entry_dict(
    dir_abs: str, name: str, st: os.stat_result, rel: Optional[str] = None
) -> Dict[str, Any]:
    is_dir = stat.S_ISDIR(st.st_mode)
    entry: Dict[str, Any] = {
        "name": name,
        "path": os.path.join(dir_abs, name),
        "is_dir": bool(is_dir),
        "size": 0 if is_dir else int(st.st_size),
        "mtime": float(st.st_mtime),
        "mode": _format_mode(st.st_mode),
    }
    if rel is not None:
        entry["rel"] = rel
    return entry


# ---------------------------------------------------------------------------
# 列表 / 搜索
# ---------------------------------------------------------------------------


def list_dir(path: Any = None, show_hidden: bool = True) -> Dict[str, Any]:
    """列出目录内容。

    ``path`` 为 ``None``/空串时列出家目录。条目目录在前、文件在后，各自按名称
    不区分大小写升序。``show_hidden=False`` 时跳过点文件与 Windows 隐藏属性项；
    上传临时文件 ``.ayane-upload-*.part`` 无论何时都不显示。
    ``parent`` 在根目录为 ``None``。
    """
    if path is None or path == "":
        path = default_dir()
    original = _require_path(path, "path")
    ap = os.path.abspath(original)
    st = _stat_path(ap, original)
    if not stat.S_ISDIR(st.st_mode):
        raise ApiError("err.not_dir", 400, f"not a directory: {original}")

    entries: List[Dict[str, Any]] = []
    try:
        with os.scandir(ap) as it:
            for de in it:
                name = de.name
                if _is_upload_part(name):
                    continue
                try:
                    est = de.stat(follow_symlinks=True)
                except OSError:
                    try:
                        est = de.stat(follow_symlinks=False)
                    except OSError:
                        continue
                if not show_hidden and _is_hidden(name, est):
                    continue
                entries.append(_entry_dict(ap, name, est))
    except PermissionError as exc:
        raise ApiError("err.permission_denied", 403, str(exc)) from exc
    except OSError as exc:
        raise _map_os_error(exc) from exc

    entries.sort(key=lambda e: (not e["is_dir"], e["name"].casefold(), e["name"]))
    parent: Optional[str] = None if is_root_path(ap) else os.path.dirname(ap)
    return {"path": ap, "parent": parent, "entries": entries}


def search(root: Any = None, query: Any = "", limit: Any = DEFAULT_SEARCH_LIMIT) -> List[Dict[str, Any]]:
    """在 ``root`` 下按名称做不区分大小写的子串搜索（BFS，最多 8 层）。

    - 跳过无权限/不可读目录；跳过上传临时文件；不跟随符号链接目录（防环）。
    - 结果条目与 ``list_dir`` 形状相同，另加 ``rel``（相对 ``root``，``/`` 分隔）。
    - 深度：``root`` 直接子项深度 1，最多列出深度 8 的条目；深度 8 的目录不再下钻。
    - ``limit<=0`` 返回空列表。
    """
    if root is None or root == "":
        root = default_dir()
    root_original = _require_path(root, "path")
    if not isinstance(query, str) or not query.strip():
        raise ApiError("err.invalid_arg", 400, "query is required")
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ApiError("err.invalid_arg", 400, "limit must be an integer")
    if limit <= 0:
        return []
    if limit > 1000:
        limit = 1000
    needle = query.casefold()

    root_abs = os.path.abspath(root_original)
    st = _stat_path(root_abs, root_original)
    if not stat.S_ISDIR(st.st_mode):
        raise ApiError("err.not_dir", 400, f"not a directory: {root_original}")

    results: List[Dict[str, Any]] = []
    pending = deque([(root_abs, 0)])
    while pending and len(results) < limit:
        dir_abs, depth = pending.popleft()
        try:
            with os.scandir(dir_abs) as it:
                items = list(it)
        except OSError:
            continue
        items.sort(key=lambda de: (de.name.casefold(), de.name))
        for de in items:
            if len(results) >= limit:
                break
            name = de.name
            if _is_upload_part(name):
                continue
            try:
                est = de.stat(follow_symlinks=True)
            except OSError:
                try:
                    est = de.stat(follow_symlinks=False)
                except OSError:
                    continue
            if needle in name.casefold():
                full = os.path.join(dir_abs, name)
                rel = os.path.relpath(full, root_abs).replace(os.sep, "/")
                results.append(_entry_dict(dir_abs, name, est, rel=rel))
            if (
                stat.S_ISDIR(est.st_mode)
                and depth + 1 < MAX_SEARCH_DEPTH
                and not _is_reparse_or_symlink(de)
            ):
                pending.append((os.path.join(dir_abs, name), depth + 1))
    return results


# ---------------------------------------------------------------------------
# 文本读写
# ---------------------------------------------------------------------------


def read_text(path: Any, max_bytes: int = DEFAULT_READ_MAX_BYTES) -> Dict[str, Any]:
    """读取文本文件（最多采样 ``max_bytes`` 字节）。

    采样数据含 NUL 字节视为二进制，抛 ``ApiError("err.not_text", 400)``。
    解码使用 UTF-8 + ``errors="replace"``。返回 ``{content, truncated, size}``。
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
        raise ApiError("err.invalid_arg", 400, "max_bytes must be a non-negative integer")
    original = _require_path(path, "path")
    ap = os.path.abspath(original)
    st = _stat_path(ap, original)
    if stat.S_ISDIR(st.st_mode):
        raise ApiError("err.is_dir", 400, f"path is a directory: {original}")
    try:
        with open(ap, "rb") as fh:
            raw = fh.read(max_bytes + 1)
    except PermissionError as exc:
        raise ApiError("err.permission_denied", 403, str(exc)) from exc
    except OSError as exc:
        raise _map_os_error(exc) from exc
    truncated = len(raw) > max_bytes
    sample = raw[:max_bytes]
    if b"\x00" in sample:
        raise ApiError("err.not_text", 400, "file appears to be binary (contains NUL bytes)")
    content = sample.decode("utf-8", errors="replace")
    return {"content": content, "truncated": bool(truncated), "size": int(st.st_size)}


def save_text(path: Any, content: Any) -> Dict[str, Any]:
    """以 UTF-8 原子写入文本（同目录临时文件 + ``os.replace``）。"""
    if not isinstance(content, str):
        raise ApiError("err.invalid_arg", 400, "content must be a string")
    original = _require_path(path, "path")
    ap = os.path.abspath(original)
    if os.path.isdir(ap):
        raise ApiError("err.is_dir", 400, f"path is a directory: {original}")
    parent = os.path.dirname(ap)
    try:
        pst = os.stat(parent)
    except PermissionError as exc:
        raise ApiError("err.permission_denied", 403, str(exc)) from exc
    except FileNotFoundError as exc:
        raise ApiError(
            "err.not_found", 404, f"parent directory does not exist: {parent}"
        ) from exc
    except OSError as exc:
        raise _map_os_error(exc) from exc
    if not stat.S_ISDIR(pst.st_mode):
        raise ApiError("err.not_dir", 400, f"parent path is not a directory: {parent}")
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ApiError("err.invalid_arg", 400, "content is not valid UTF-8 text") from exc

    tmp_path: Optional[str] = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            prefix=_SAVE_TMP_PREFIX, suffix=".tmp", dir=parent
        )
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, ap)
        tmp_path = None
    except OSError as exc:
        raise _map_os_error(exc) from exc
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return {}


# ---------------------------------------------------------------------------
# 新建 / 删除 / 重命名 / chmod
# ---------------------------------------------------------------------------


def mkdir(path: Any) -> Dict[str, Any]:
    """创建目录（含父目录）；目标已存在为目录时幂等，为文件时抛 ``err.exists``。"""
    original = _require_path(path, "path")
    ap = os.path.abspath(original)
    if os.path.exists(ap):
        if os.path.isdir(ap):
            return {}
        raise ApiError(
            "err.exists", 409, f"path already exists and is not a directory: {original}"
        )
    # 最近的已存在祖先若是文件 → err.not_dir（Windows 的 makedirs 会报 FileNotFoundError）
    probe = os.path.dirname(ap)
    while probe:
        if os.path.exists(probe):
            if not os.path.isdir(probe):
                raise ApiError(
                    "err.not_dir", 400, f"parent path is not a directory: {probe}"
                )
            break
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    try:
        os.makedirs(ap, exist_ok=True)
    except FileExistsError as exc:
        raise ApiError("err.exists", 409, f"path already exists: {original}") from exc
    except OSError as exc:
        raise _map_os_error(exc) from exc
    return {}


def new_file(path: Any) -> Dict[str, Any]:
    """创建空文件；已存在（文件或目录）抛 ``err.exists``，父目录缺失抛 ``err.not_found``。"""
    original = _require_path(path, "path")
    ap = os.path.abspath(original)
    parent = os.path.dirname(ap)
    try:
        pst = os.stat(parent)
    except PermissionError as exc:
        raise ApiError("err.permission_denied", 403, str(exc)) from exc
    except FileNotFoundError as exc:
        raise ApiError(
            "err.not_found", 404, f"parent directory does not exist: {parent}"
        ) from exc
    except OSError as exc:
        raise _map_os_error(exc) from exc
    if not stat.S_ISDIR(pst.st_mode):
        raise ApiError("err.not_dir", 400, f"parent path is not a directory: {parent}")
    if os.path.lexists(ap):
        raise ApiError("err.exists", 409, f"path already exists: {original}")
    try:
        fd = os.open(ap, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        os.close(fd)
    except FileExistsError as exc:
        raise ApiError("err.exists", 409, f"path already exists: {original}") from exc
    except OSError as exc:
        raise _map_os_error(exc) from exc
    return {}


def delete_paths(paths: Any) -> Dict[str, Any]:
    """删除文件/目录（目录递归；符号链接只删除链接本身）。

    - 先整体校验参数与根路径；任意一项为根（``/``、``C:\\`` 等）即拒绝且不删任何文件。
    - 不存在的路径跳过；返回 ``{"deleted": n}``（实际删除项数）。
    """
    if not isinstance(paths, (list, tuple)) or not paths:
        raise ApiError("err.invalid_arg", 400, "paths must be a non-empty list")
    normalized: List[str] = []
    for item in paths:
        original = _require_path(item, "paths[]")
        ap = os.path.abspath(original)
        if is_root_path(original) or is_root_path(ap):
            raise ApiError("err.invalid_arg", 400, "refusing to delete a root path")
        normalized.append(ap)

    deleted = 0
    for ap in normalized:
        try:
            if os.path.islink(ap):
                os.unlink(ap)
                deleted += 1
                continue
            st = os.stat(ap)
        except FileNotFoundError:
            continue
        except PermissionError as exc:
            raise ApiError("err.permission_denied", 403, str(exc)) from exc
        except OSError as exc:
            raise _map_os_error(exc) from exc
        try:
            if stat.S_ISDIR(st.st_mode):
                shutil.rmtree(ap)
            else:
                os.unlink(ap)
            deleted += 1
        except FileNotFoundError:
            continue
        except PermissionError as exc:
            raise ApiError("err.permission_denied", 403, str(exc)) from exc
        except OSError as exc:
            raise _map_os_error(exc) from exc
    return {"deleted": deleted}


def rename(src: Any, dst: Any) -> Dict[str, Any]:
    """重命名/移动（同一文件系统内 ``os.rename``）；拒绝根路径与已存在的目标。"""
    src_original = _require_path(src, "src")
    dst_original = _require_path(dst, "dst")
    src_abs = os.path.abspath(src_original)
    dst_abs = os.path.abspath(dst_original)
    if (
        is_root_path(src_original)
        or is_root_path(src_abs)
        or is_root_path(dst_original)
        or is_root_path(dst_abs)
    ):
        raise ApiError("err.invalid_arg", 400, "refusing to rename a root path")
    try:
        os.lstat(src_abs)
    except PermissionError as exc:
        raise ApiError("err.permission_denied", 403, str(exc)) from exc
    except FileNotFoundError as exc:
        raise ApiError("err.not_found", 404, f"source does not exist: {src_original}") from exc
    except OSError as exc:
        raise _map_os_error(exc) from exc
    if os.path.lexists(dst_abs):
        raise ApiError("err.exists", 409, f"destination already exists: {dst_original}")
    try:
        os.rename(src_abs, dst_abs)
    except FileExistsError as exc:
        raise ApiError("err.exists", 409, f"destination already exists: {dst_original}") from exc
    except FileNotFoundError as exc:
        raise ApiError("err.not_found", 404, f"source does not exist: {src_original}") from exc
    except OSError as exc:
        raise _map_os_error(exc) from exc
    return {}


def chmod(path: Any, mode_str: Any) -> Dict[str, Any]:
    """修改权限：``mode_str`` 为 3–4 位八进制字符串（如 ``755``/``0644``）。

    仅 POSIX 支持；Windows 上（合法 ``mode_str``）抛 ``err.unsupported``（501）。
    """
    original = _require_path(path, "path")
    if not isinstance(mode_str, str) or not _MODE_RE.match(mode_str):
        raise ApiError("err.invalid_arg", 400, "mode must be 3 or 4 octal digits")
    if os.name == "nt":
        raise ApiError("err.unsupported", 501, "chmod is not supported on Windows")
    ap = os.path.abspath(original)
    mode = int(mode_str, 8)
    try:
        os.chmod(ap, mode)
    except PermissionError as exc:
        raise ApiError("err.permission_denied", 403, str(exc)) from exc
    except FileNotFoundError as exc:
        raise ApiError("err.not_found", 404, f"path does not exist: {original}") from exc
    except OSError as exc:
        raise _map_os_error(exc) from exc
    return {}


# ---------------------------------------------------------------------------
# 分片上传
# ---------------------------------------------------------------------------


def _validate_upload_name(name: Any) -> str:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ApiError("err.invalid_arg", 400, "name must be a non-empty string")
    if "/" in name or "\\" in name:
        raise ApiError("err.invalid_arg", 400, "name must not contain path separators")
    if name in (".", "..") or ".." in name:
        raise ApiError("err.invalid_arg", 400, "name must not contain '..'")
    if name.startswith(UPLOAD_PART_PREFIX):
        raise ApiError("err.invalid_arg", 400, "reserved upload file name")
    return name


def _validate_upload_size(size: Any) -> int:
    if isinstance(size, bool) or not isinstance(size, int):
        raise ApiError("err.invalid_arg", 400, "size must be a non-negative integer")
    if size < 0 or size > MAX_UPLOAD_SIZE:
        raise ApiError(
            "err.invalid_arg",
            400,
            f"size must be between 0 and {MAX_UPLOAD_SIZE} bytes",
        )
    return size


class UploadManager:
    """分片断点续传上传管理器（注册表持久化到 ``<data_dir>/uploads.json``）。

    临时分片文件为 ``<dir>/.ayane-upload-<id>.part``；
    ``id = sha1(f"{realpath(dir)}\\0{name}\\0{size}")[:20]``，因此同一目标文件
    重复 ``init`` 会得到相同 id，并按已有 ``.part`` 大小返回当前 ``offset`` 续传。

    完成时把 ``.part`` 以 ``os.replace`` 原子替换到目标文件。``overwrite=False``
    的存在性检查发生在 ``init`` 时；完成时不再二次检查（若期间目标被其他人创建，
    仍会覆盖——这是已文档化的取舍，避免在注册表中持久化 overwrite 标志）。
    注册表写入为尽力而为：完成/取消/清理时写注册表失败不阻断主流程（残留条目
    会在下次加载/操作时因 ``.part`` 不存在被自动清理）。
    """

    def __init__(self, data_dir: Any) -> None:
        self.data_dir = Path(data_dir)
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self.registry_path = self.data_dir / UPLOAD_REGISTRY_NAME
        self._lock = threading.Lock()
        self._uploads: Dict[str, Dict[str, Any]] = self._load()

    # -- 注册表持久化 ---------------------------------------------------

    def _load(self) -> Dict[str, Dict[str, Any]]:
        """读取注册表并校验/清理字段；part 文件消失的条目被丢弃。"""
        try:
            raw = self.registry_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError, UnicodeDecodeError):
            return {}
        if not isinstance(data, dict):
            return {}
        loaded: Dict[str, Dict[str, Any]] = {}
        for uid, entry in data.items():
            if not isinstance(uid, str) or not uid or not isinstance(entry, dict):
                continue
            dir_ = entry.get("dir")
            name = entry.get("name")
            size = entry.get("size")
            created = entry.get("created")
            if not isinstance(dir_, str) or not dir_ or not isinstance(name, str) or not name:
                continue
            if isinstance(size, bool) or not isinstance(size, int) or size < 0:
                continue
            if isinstance(created, bool) or not isinstance(created, (int, float)):
                created = 0.0
            part_path = os.path.join(dir_, _part_basename(uid))
            if not os.path.exists(part_path):
                continue
            loaded[uid] = {
                "dir": dir_,
                "name": name,
                "size": int(size),
                "created": float(created),
            }
        return loaded

    def _save_locked(self) -> None:
        """原子写注册表（调用方必须持有 ``self._lock``）。"""
        payload = json.dumps(
            self._uploads, ensure_ascii=False, indent=2, sort_keys=True
        )
        tmp_path = self.registry_path.with_name(self.registry_path.name + ".tmp")
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(str(tmp_path), str(self.registry_path))

    def _prune_locked(self) -> None:
        """丢弃 part 文件已消失的条目（调用方必须持有 ``self._lock``）。"""
        removed = False
        for uid, entry in list(self._uploads.items()):
            part_path = os.path.join(entry["dir"], _part_basename(uid))
            if not os.path.exists(part_path):
                self._uploads.pop(uid, None)
                removed = True
        if removed:
            try:
                self._save_locked()
            except OSError:
                pass

    def _part_path(self, uid: str, dir_: str) -> str:
        return os.path.join(dir_, _part_basename(uid))

    def _create_part(self, part_path: str) -> None:
        with open(part_path, "wb"):
            pass

    # -- 操作 -----------------------------------------------------------

    def init(
        self, dir_path: Any, name: Any, size: Any, overwrite: bool = False
    ) -> Dict[str, Any]:
        """初始化/续传一次上传，返回 ``{"id", "offset", "part"}``。

        - 目录必须存在且为目录；目标文件已存在且 ``overwrite=False``（或目标是
          目录）→ ``err.exists``（409）。``overwrite`` 必须是真正的布尔值
          （``bool`` / ``int`` 混用一律 ``err.invalid_arg``；HTTP 层先把
          ``"true"/"false"/"1"/"0"`` 字符串严格解析为布尔）。
        - 若临时分片已存在，返回其当前大小作为 ``offset`` 供续传；否则创建空分片
          并登记注册表，返回 ``offset=0``。
        """
        if not isinstance(dir_path, str) or not dir_path or "\x00" in dir_path:
            raise ApiError("err.invalid_arg", 400, "dir must be a non-empty string")
        _validate_upload_name(name)
        _validate_upload_size(size)
        if not isinstance(overwrite, bool):
            # 破坏性开关：拒绝真值强转（如 "false" → True）
            raise ApiError("err.invalid_arg", 400, "overwrite must be a boolean")

        dir_abs = os.path.abspath(dir_path)
        dst = _stat_path(dir_abs, dir_path)
        if not stat.S_ISDIR(dst.st_mode):
            raise ApiError("err.not_dir", 400, f"not a directory: {dir_path}")
        real_dir = os.path.realpath(dir_abs)
        uid = hashlib.sha1(
            f"{real_dir}\0{name}\0{size}".encode("utf-8")
        ).hexdigest()[:20]
        part_name = _part_basename(uid)
        final_path = os.path.join(real_dir, name)
        part_path = os.path.join(real_dir, part_name)

        with self._lock:
            self._prune_locked()
            if os.path.exists(final_path):
                if os.path.isdir(final_path) or not overwrite:
                    raise ApiError(
                        "err.exists", 409, f"target already exists: {name}"
                    )
            entry = self._uploads.get(uid)
            try:
                if os.path.exists(part_path):
                    offset = int(os.path.getsize(part_path))
                    if offset > size:
                        # 损坏/超长的旧分片：丢弃重来
                        os.unlink(part_path)
                        self._create_part(part_path)
                        offset = 0
                else:
                    offset = 0
                    self._create_part(part_path)
            except OSError as exc:
                raise _map_os_error(exc) from exc
            if entry is None:
                self._uploads[uid] = {
                    "dir": real_dir,
                    "name": name,
                    "size": int(size),
                    "created": time.time(),
                }
            else:
                entry.update({"dir": real_dir, "name": name, "size": int(size)})
            try:
                self._save_locked()
            except OSError as exc:
                raise _map_os_error(exc) from exc
        return {"id": uid, "offset": offset, "part": part_name}

    def chunk(self, uid: Any, offset: Any, data: Any) -> Dict[str, Any]:
        """追加一个分片，返回 ``{"offset": new_size, "done": bool}``。

        - 未知 id 或 part 文件丢失 → ``err.not_found``；
        - ``offset`` 与当前 part 大小不符 → ``err.offset_conflict``，
          ``data={"offset": current_size}``；
        - 超过声明的 ``size`` → ``err.invalid_arg``；
        - 写满后 ``os.replace(part, final)`` 并移除注册表条目。
        """
        if not isinstance(uid, str) or not uid:
            raise ApiError("err.invalid_arg", 400, "id must be a non-empty string")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ApiError("err.invalid_arg", 400, "offset must be a non-negative integer")
        if isinstance(data, (bytearray, memoryview)):
            data = bytes(data)
        if not isinstance(data, bytes):
            raise ApiError("err.invalid_arg", 400, "data must be bytes")

        with self._lock:
            entry = self._uploads.get(uid)
            if entry is None:
                raise ApiError("err.not_found", 404, "upload not found")
            part_path = self._part_path(uid, entry["dir"])
            try:
                current = int(os.path.getsize(part_path))
            except FileNotFoundError as exc:
                self._uploads.pop(uid, None)
                try:
                    self._save_locked()
                except OSError:
                    pass
                raise ApiError("err.not_found", 404, "upload not found (part missing)") from exc
            except OSError as exc:
                raise _map_os_error(exc) from exc

            if offset != current:
                raise ApiError(
                    "err.offset_conflict",
                    409,
                    f"offset mismatch: expected {current}",
                    data={"offset": current},
                )
            size = int(entry["size"])
            if current + len(data) > size:
                raise ApiError(
                    "err.invalid_arg", 400, "chunk exceeds declared upload size"
                )
            try:
                with open(part_path, "ab") as fh:
                    if data:
                        fh.write(data)
                    fh.flush()
            except OSError as exc:
                raise _map_os_error(exc) from exc

            new_size = current + len(data)
            done = new_size == size
            if done:
                final_path = os.path.join(entry["dir"], entry["name"])
                try:
                    os.replace(part_path, final_path)
                except OSError as exc:
                    raise _map_os_error(exc) from exc
                self._uploads.pop(uid, None)
                try:
                    self._save_locked()
                except OSError:
                    pass
        return {"offset": new_size, "done": bool(done)}

    def cancel(self, uid: Any) -> Dict[str, Any]:
        """取消上传：删除 part 文件与注册表条目（幂等，未知 id 静默返回 ``{}``）。"""
        if not isinstance(uid, str):
            raise ApiError("err.invalid_arg", 400, "id must be a string")
        with self._lock:
            entry = self._uploads.pop(uid, None)
            if entry is not None:
                part_path = self._part_path(uid, entry["dir"])
                try:
                    os.unlink(part_path)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    self._uploads[uid] = entry
                    raise _map_os_error(exc) from exc
                try:
                    self._save_locked()
                except OSError:
                    pass
        return {}

    def get(self, uid: Any) -> Optional[Dict[str, Any]]:
        """查询上传条目：返回 ``{id, dir, name, size, created, offset, part}`` 或 ``None``。"""
        if not isinstance(uid, str) or not uid:
            return None
        with self._lock:
            self._prune_locked()
            entry = self._uploads.get(uid)
            if entry is None:
                return None
            part_path = self._part_path(uid, entry["dir"])
            try:
                offset = int(os.path.getsize(part_path))
            except OSError:
                return None
            result = dict(entry)
            result["id"] = uid
            result["offset"] = offset
            result["part"] = _part_basename(uid)
            return result


# ---------------------------------------------------------------------------
# Range 下载
# ---------------------------------------------------------------------------


def _parse_range_header(value: Any) -> Any:
    """解析单段 Range 头。

    返回 ``None``（无 Range）、``"invalid"``（格式非法/多段）或 ``(start, end)``
    元组（``None`` 表示缺省端：``bytes=-N`` 时 start 为 ``None``；
    ``bytes=N-`` 时 end 为 ``None``）。
    """
    if not isinstance(value, str):
        return None
    spec = value.strip()
    if not spec:
        return None
    if not spec.lower().startswith("bytes="):
        return "invalid"
    spec = spec[len("bytes=") :].strip()
    if not spec or "," in spec:
        return "invalid"
    start_s, sep, end_s = spec.partition("-")
    if not sep:
        return "invalid"
    start_s = start_s.strip()
    end_s = end_s.strip()
    if not start_s and not end_s:
        return "invalid"
    if start_s and not _RANGE_NUM_RE.match(start_s):
        return "invalid"
    if end_s and not _RANGE_NUM_RE.match(end_s):
        return "invalid"
    return (int(start_s) if start_s else None, int(end_s) if end_s else None)


def _iter_file_range(path_abs: str, start: int, length: int) -> Iterator[bytes]:
    """按 64KB 分块读取 ``[start, start+length)``；结束时关闭文件。"""
    try:
        fh = open(path_abs, "rb")
    except OSError:
        return
    try:
        if start:
            fh.seek(start)
        remaining = length
        while remaining > 0:
            chunk = fh.read(min(DOWNLOAD_CHUNK_BYTES, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk
    finally:
        try:
            fh.close()
        except OSError:
            pass


def download_range(
    path: Any, range_header: Any = None
) -> Tuple[int, Dict[str, str], Iterator[bytes], int]:
    """计算下载响应：返回 ``(status, headers, iterator, content_length)``。

    - 无/空 Range → 200，``Content-Length: total``，``Accept-Ranges: bytes``；
    - ``bytes=a-b`` / ``bytes=a-`` / ``bytes=-n`` → 206 + ``Content-Range``；
      ``end`` 超过总长夹取到 ``total-1``；
    - 越界 / 后缀 0 / 格式非法 / 多段 / 空文件带 Range → 416 +
      ``Content-Range: bytes */total`` + ``Content-Length: 0``。
    """
    original = _require_path(path, "path")
    ap = os.path.abspath(original)
    st = _stat_path(ap, original)
    if stat.S_ISDIR(st.st_mode):
        raise ApiError("err.is_dir", 400, f"path is a directory: {original}")
    total = int(st.st_size)
    # 在发送响应头之前确认文件可读，保证权限/缺失错误能走统一错误信封
    try:
        with open(ap, "rb"):
            pass
    except PermissionError as exc:
        raise ApiError("err.permission_denied", 403, str(exc)) from exc
    except FileNotFoundError as exc:
        raise ApiError("err.not_found", 404, f"path does not exist: {original}") from exc
    except OSError as exc:
        raise _map_os_error(exc) from exc

    spec = _parse_range_header(range_header)
    if spec is None:
        headers = {"Accept-Ranges": "bytes", "Content-Length": str(total)}
        return 200, headers, _iter_file_range(ap, 0, total), total

    unsatisfiable = spec == "invalid" or total == 0
    start = 0
    end = 0
    if isinstance(spec, tuple) and not unsatisfiable:
        first, last = spec
        if first is None:
            # bytes=-N（最后 N 字节）
            if last is None or last == 0:
                unsatisfiable = True
            else:
                start = max(0, total - last)
                end = total - 1
        elif last is None:
            # bytes=N-
            start = first
            end = total - 1
            if start >= total:
                unsatisfiable = True
        else:
            # bytes=N-M
            if first > last or first >= total:
                unsatisfiable = True
            else:
                start = first
                end = min(last, total - 1)

    if unsatisfiable:
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes */{total}",
            "Content-Length": "0",
        }
        return 416, headers, iter(()), 0

    length = end - start + 1
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Range": f"bytes {start}-{end}/{total}",
        "Content-Length": str(length),
    }
    return 206, headers, _iter_file_range(ap, start, length), length


# ---------------------------------------------------------------------------
# 目录 zip 流
# ---------------------------------------------------------------------------


class _ZipAborted(Exception):
    """消费者已关闭生成器，后台线程中止写入。"""


class _StreamSink:
    """供 ``zipfile.ZipFile`` 写入的不可 seek 流：把字节块放入有界队列。"""

    def __init__(self, q: "queue.Queue[Any]", stop: threading.Event) -> None:
        self._q = q
        self._stop = stop
        self._pos = 0

    def write(self, b: Any) -> int:
        if not isinstance(b, (bytes, bytearray, memoryview)):
            raise TypeError("bytes-like object required")
        data = bytes(b)
        if not data:
            return 0
        while True:
            if self._stop.is_set():
                raise _ZipAborted()
            try:
                self._q.put(data, timeout=0.1)
                self._pos += len(data)
                return len(data)
            except queue.Full:
                continue

    def flush(self) -> None:
        return None

    def tell(self) -> int:
        return self._pos


def _iter_zip_entries(root_abs: str) -> Iterator[Tuple[str, str, bool]]:
    """深度优先遍历目录，产出 ``(arcname, fullpath, is_dir)``。

    跳过符号链接与上传临时文件；包含空目录（``arcname`` 以 ``/`` 结尾）；
    arcname 相对 ``root_abs`` 且统一用 ``/`` 分隔；不可读子目录静默跳过。
    """

    def walk(fs_dir: str, arc_prefix: str) -> Iterator[Tuple[str, str, bool]]:
        try:
            with os.scandir(fs_dir) as it:
                items = sorted(list(it), key=lambda de: (de.name.casefold(), de.name))
        except OSError:
            return
        for de in items:
            name = de.name
            if _is_upload_part(name):
                continue
            try:
                if _is_reparse_or_symlink(de):
                    continue
                is_dir = de.is_dir(follow_symlinks=False)
                is_file = False if is_dir else de.is_file(follow_symlinks=False)
            except OSError:
                continue
            if not is_dir and not is_file:
                continue
            arc = name if not arc_prefix else arc_prefix + "/" + name
            full = os.path.join(fs_dir, name)
            if is_dir:
                yield arc + "/", full, True
                yield from walk(full, arc)
            else:
                yield arc, full, False

    yield from walk(root_abs, "")


def _zip_worker(
    root_abs: str,
    q: "queue.Queue[Any]",
    stop: threading.Event,
    errors: List[BaseException],
) -> None:
    try:
        sink = _StreamSink(q, stop)
        with zipfile.ZipFile(
            sink, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True
        ) as zf:
            for arc, full, is_dir in _iter_zip_entries(root_abs):
                if stop.is_set():
                    raise _ZipAborted()
                if is_dir:
                    info = zipfile.ZipInfo(arc)
                    info.external_attr = (0o40755 << 16) | 0x10
                    info.compress_type = zipfile.ZIP_STORED
                    zf.writestr(info, b"")
                else:
                    zf.write(full, arc)
    except _ZipAborted:
        pass
    except Exception as exc:  # noqa: BLE001 - 不可 seek 流无法回滚，交给生成器抛出
        errors.append(_map_os_error(exc))
    finally:
        # 放哨兵唤醒消费者；若消费者已离开（队列满且 stop 置位），先腾出一个位置
        while True:
            try:
                q.put(_ZIP_SENTINEL, timeout=0.1)
                break
            except queue.Full:
                if stop.is_set():
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass


def _zip_generator(root_abs: str) -> Iterator[bytes]:
    """后台线程打包目录，前台生成器从队列读出字节块（不落盘）。"""
    q: "queue.Queue[Any]" = queue.Queue(maxsize=ZIP_QUEUE_CHUNKS)
    stop = threading.Event()
    errors: List[BaseException] = []
    thread = threading.Thread(
        target=_zip_worker,
        args=(root_abs, q, stop, errors),
        name="ayane-zip",
        daemon=True,
    )
    thread.start()
    try:
        while True:
            try:
                item = q.get(timeout=0.1)
            except queue.Empty:
                if thread.is_alive():
                    continue
                if errors:
                    raise errors[0]
                break
            if item is _ZIP_SENTINEL:
                break
            yield item
        if errors:
            raise errors[0]
    finally:
        stop.set()
        try:
            while True:
                q.get_nowait()
        except queue.Empty:
            pass
        thread.join(timeout=2)


def zip_stream(dirpath: Any) -> Iterator[bytes]:
    """返回把目录打包为 zip 的字节块生成器（不落盘）。

    参数校验（存在/是目录）在调用时立即执行并抛 ``ApiError``，便于 HTTP 层在发送
    响应头之前返回 JSON 错误；实际打包在首次迭代时启动后台线程。
    """
    original = _require_path(dirpath, "path")
    ap = os.path.abspath(original)
    st = _stat_path(ap, original)
    if not stat.S_ISDIR(st.st_mode):
        raise ApiError("err.not_dir", 400, f"not a directory: {original}")
    return _zip_generator(ap)


__all__ = [
    "DEFAULT_READ_MAX_BYTES",
    "DEFAULT_SEARCH_LIMIT",
    "DOWNLOAD_CHUNK_BYTES",
    "MAX_SEARCH_DEPTH",
    "MAX_UPLOAD_SIZE",
    "UPLOAD_PART_PREFIX",
    "UPLOAD_PART_SUFFIX",
    "UPLOAD_REGISTRY_NAME",
    "ZIP_QUEUE_CHUNKS",
    "UploadManager",
    "chmod",
    "default_dir",
    "delete_paths",
    "download_range",
    "is_root_path",
    "_is_reparse_or_symlink",
    "list_dir",
    "mkdir",
    "new_file",
    "read_text",
    "rename",
    "roots",
    "save_text",
    "search",
    "zip_stream",
]
