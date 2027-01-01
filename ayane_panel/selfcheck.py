"""面板自检与一键修复（设置页「自检与修复」）。

`run_selfcheck(app)` 返回一组检查结果：
    ``{id, ok, fixable, detail}``
`repair(app)` 修复可自动处理的问题（配置缺字段补默认、数据目录/会话密钥/审计文件缺失、
损坏的 uploads.json / apps.json 备份后重置），返回修复动作与修复后的检查结果。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import VERSION
from .config import DEFAULTS, save_config
from .httpd import SESSION_SECRET_FILENAME, load_or_create_secret

MIN_FREE_BYTES = 100 * 1024 * 1024
PASSWORD_HASH_RE = re.compile(r"^pbkdf2_sha256\$[0-9a-f]{16,64}\$[0-9a-f]{32,128}\Z")


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _free_bytes(path: Path) -> Optional[int]:
    p = Path(path)
    try:
        while not p.exists() and p != p.parent:
            p = p.parent
        return shutil.disk_usage(str(p)).free
    except OSError:
        return None


def _check_config(app: Any) -> Dict[str, Any]:
    path = Path(app.config_path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        return {
            "id": "config_keys",
            "ok": False,
            "fixable": False,
            "detail": "config.json unreadable or invalid JSON: %s" % exc,
        }
    if not isinstance(raw, dict):
        return {
            "id": "config_keys",
            "ok": False,
            "fixable": False,
            "detail": "config.json root is not a JSON object",
        }
    missing = [k for k in DEFAULTS if k not in raw]
    if missing:
        return {
            "id": "config_keys",
            "ok": False,
            "fixable": True,
            "detail": "missing keys: " + ", ".join(missing),
        }
    return {"id": "config_keys", "ok": True, "fixable": False, "detail": "ok"}


def _check_password(app: Any) -> Dict[str, Any]:
    h = str(app.config.get("password_hash") or "")
    ok = bool(PASSWORD_HASH_RE.match(h))
    return {
        "id": "password_hash",
        "ok": ok,
        "fixable": False,
        "detail": "ok"
        if ok
        else "password_hash is missing or malformed (set one with: python3 panel.py --set-password)",
    }


def _check_data_dir(app: Any) -> Dict[str, Any]:
    d = Path(app.data_dir)
    if not d.is_dir():
        return {"id": "data_dir", "ok": False, "fixable": True, "detail": "missing: %s" % d}
    if not os.access(str(d), os.W_OK):
        return {"id": "data_dir", "ok": False, "fixable": False, "detail": "not writable: %s" % d}
    return {"id": "data_dir", "ok": True, "fixable": False, "detail": "ok"}


def _check_session_secret(app: Any) -> Dict[str, Any]:
    p = Path(app.data_dir) / SESSION_SECRET_FILENAME
    try:
        if p.is_file() and p.stat().st_size >= 16:
            return {"id": "session_secret", "ok": True, "fixable": False, "detail": "ok"}
    except OSError:
        pass
    return {
        "id": "session_secret",
        "ok": False,
        "fixable": True,
        "detail": "missing or too short (will be regenerated; current logins are reset)",
    }


def _check_json_registry(app: Any, filename: str, check_id: str) -> Dict[str, Any]:
    p = Path(app.data_dir) / filename
    if not p.exists():
        return {"id": check_id, "ok": True, "fixable": False, "detail": "not created yet"}
    try:
        json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {
            "id": check_id,
            "ok": False,
            "fixable": True,
            "detail": "invalid JSON (will be reset, corrupt copy kept): %s" % exc,
        }
    return {"id": check_id, "ok": True, "fixable": False, "detail": "ok"}


def _check_audit(app: Any) -> Dict[str, Any]:
    p = Path(app.data_dir) / "audit.jsonl"
    if not p.exists():
        return {"id": "audit_log", "ok": False, "fixable": True, "detail": "missing (will be created)"}
    if not os.access(str(p), os.W_OK):
        return {"id": "audit_log", "ok": False, "fixable": False, "detail": "not writable: %s" % p}
    return {"id": "audit_log", "ok": True, "fixable": False, "detail": "ok"}


def _check_disk(app: Any) -> Dict[str, Any]:
    free = _free_bytes(Path(app.data_dir))
    if free is None:
        return {"id": "disk_space", "ok": False, "fixable": False, "detail": "cannot determine free disk space"}
    if free < MIN_FREE_BYTES:
        return {
            "id": "disk_space",
            "ok": False,
            "fixable": False,
            "detail": "low disk space: %.1f MB free (< %d MB)" % (free / 1048576.0, MIN_FREE_BYTES // 1048576),
        }
    return {"id": "disk_space", "ok": True, "fixable": False, "detail": "%.1f GB free" % (free / 1073741824.0)}


def run_selfcheck(app: Any) -> Dict[str, Any]:
    items = [
        _check_config(app),
        _check_password(app),
        _check_data_dir(app),
        _check_session_secret(app),
        _check_json_registry(app, "uploads.json", "uploads_registry"),
        _check_json_registry(app, "apps.json", "apps_registry"),
        _check_audit(app),
        _check_disk(app),
    ]
    return {
        "ok": all(i["ok"] for i in items),
        "version": VERSION,
        "checked_at": _iso_now(),
        "items": items,
    }


def _backup_corrupt(p: Path) -> Optional[str]:
    try:
        ts = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        dst = p.with_name(p.name + ".corrupt-" + ts)
        os.replace(str(p), str(dst))
        return dst.name
    except OSError:
        return None


def repair(app: Any) -> Dict[str, Any]:
    """修复可自动修复的问题；返回 ``{fixed, items, ok, version}``。"""
    fixed: List[Dict[str, Any]] = []
    data_dir = Path(app.data_dir)

    # 1) data directory
    try:
        created = False
        if not data_dir.is_dir():
            data_dir.mkdir(parents=True, exist_ok=True)
            created = True
        if created:
            fixed.append({"id": "data_dir", "ok": True, "action": "created"})
    except OSError as exc:
        fixed.append({"id": "data_dir", "ok": False, "action": "failed", "detail": str(exc)[:200]})

    # 2) config.json missing default keys (never touches existing values / password)
    try:
        with app.config_lock:
            path = Path(app.config_path)
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                missing = [k for k in DEFAULTS if k not in raw]
                if missing:
                    for k in missing:
                        raw[k] = DEFAULTS[k]
                    save_config(path, raw)
                    for k in missing:
                        app.config[k] = DEFAULTS[k]
                    fixed.append(
                        {"id": "config_keys", "ok": True, "action": "added defaults: " + ", ".join(missing)}
                    )
    except Exception as exc:  # noqa: BLE001
        fixed.append({"id": "config_keys", "ok": False, "action": "failed", "detail": str(exc)[:200]})

    # 3) session secret
    try:
        sp = data_dir / SESSION_SECRET_FILENAME
        need = True
        try:
            need = not (sp.is_file() and sp.stat().st_size >= 16)
        except OSError:
            need = True
        if need:
            try:
                sp.unlink()
            except OSError:
                pass
            load_or_create_secret(data_dir)
            fixed.append({"id": "session_secret", "ok": True, "action": "regenerated"})
    except Exception as exc:  # noqa: BLE001
        fixed.append({"id": "session_secret", "ok": False, "action": "failed", "detail": str(exc)[:200]})

    # 4) corrupt JSON registries
    registries = (
        ("uploads.json", "uploads_registry", {}),
        ("apps.json", "apps_registry", {"installed": {}, "custom": []}),
    )
    for filename, rid, reset_obj in registries:
        p = data_dir / filename
        if not p.exists():
            continue
        try:
            json.loads(p.read_text(encoding="utf-8"))
            continue
        except Exception:  # noqa: BLE001 - 损坏 → 备份后重置
            pass
        try:
            backup = _backup_corrupt(p)
            p.write_text(json.dumps(reset_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            fixed.append({"id": rid, "ok": True, "action": "reset (backup: %s)" % (backup or "none")})
        except OSError as exc:
            fixed.append({"id": rid, "ok": False, "action": "failed", "detail": str(exc)[:200]})

    # 5) audit log file
    try:
        ap = data_dir / "audit.jsonl"
        if not ap.exists():
            ap.touch()
            fixed.append({"id": "audit_log", "ok": True, "action": "created"})
    except OSError as exc:
        fixed.append({"id": "audit_log", "ok": False, "action": "failed", "detail": str(exc)[:200]})

    post = run_selfcheck(app)
    return {"fixed": fixed, "items": post["items"], "ok": post["ok"], "version": VERSION}
