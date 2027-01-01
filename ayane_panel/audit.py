"""Ayane Panel 审计日志：追加写 ``data/audit.jsonl``，尾部倒序读取。

- 每条记录包含字段：``ts``（UTC ISO 8601）、``user``、``ip``、``action``、
  ``target``、``ok``、``detail``；
- UTF-8 原文写入（``ensure_ascii=False``），每行一个 JSON 对象；
- 进程内用 ``threading.Lock`` 串行化写入；
- ``tail`` 只读取文件末尾最多 2MB，新 → 旧返回，坏行/非对象行跳过。
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

AUDIT_FILENAME = "audit.jsonl"
TAIL_MAX_BYTES = 2 * 1024 * 1024


def _utc_now_iso() -> str:
    """当前 UTC 时间，ISO 8601（``+00:00``，毫秒精度）。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _as_text(value: Any) -> str:
    return "" if value is None else str(value)


class AuditLog:
    """线程安全的 JSONL 审计日志。"""

    def __init__(self, data_dir: Union[str, Path]) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / AUDIT_FILENAME
        self._lock = threading.Lock()

    def log(
        self,
        action: str,
        target: str = "",
        ok: bool = True,
        detail: str = "",
        user: str = "",
        ip: str = "",
    ) -> None:
        """追加一条审计记录到 ``audit.jsonl``。"""
        entry = {
            "ts": _utc_now_iso(),
            "user": _as_text(user),
            "ip": _as_text(ip),
            "action": _as_text(action),
            "target": _as_text(target),
            "ok": bool(ok),
            "detail": _as_text(detail),
        }
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            with open(self.path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
                fh.flush()

    def _read_tail_lines(self) -> List[bytes]:
        """读取文件末尾最多 2MB 的完整行；文件不存在或不可读时返回空列表。"""
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size <= 0:
            return []
        start = max(0, size - TAIL_MAX_BYTES)
        try:
            with open(self.path, "rb") as fh:
                if start:
                    fh.seek(start)
                data = fh.read()
        except OSError:
            return []
        if start and data:
            newline = data.find(b"\n")
            if newline == -1:
                # 2MB 内没有一行完整内容（单行超长）：整段丢弃。
                return []
            data = data[newline + 1 :]
        return data.splitlines()

    def tail(self, limit: int = 200, until: Optional[int] = None) -> List[Dict[str, Any]]:
        """返回最新的审计记录（新 → 旧）。

        ``limit`` 为最多返回条数；``until`` 为跳过的最新条目数（分页偏移，
        例如 ``tail(limit=50, until=50)`` 返回第二页）。坏行与非对象行被跳过。
        """
        try:
            max_items = int(limit)
        except (TypeError, ValueError):
            max_items = 200
        if max_items <= 0:
            return []
        offset = 0
        if until is not None:
            try:
                offset = max(0, int(until))
            except (TypeError, ValueError):
                offset = 0

        with self._lock:
            lines = self._read_tail_lines()

        results: List[Dict[str, Any]] = []
        skipped = 0
        for raw_line in reversed(lines):
            if not raw_line.strip():
                continue
            try:
                entry = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(entry, dict) or "ts" not in entry or "action" not in entry:
                continue
            if skipped < offset:
                skipped += 1
                continue
            results.append(entry)
            if len(results) >= max_items:
                break
        return results
