"""Ayane Panel 配置读写与密码哈希（仅标准库）。

字段定义见 docs/superpowers/specs/2027-01-01-cross-platform-panel-design.md §5.2：
- 首次启动无 config.json：生成 16 位随机密码、只在控制台打印一次，磁盘只保存
  PBKDF2-HMAC-SHA256 哈希；
- 缺失字段用 ``DEFAULTS`` 补齐；``password_hash`` 为空或占位值时拒绝启动；
- POSIX 下配置文件权限 600（Windows 跳过 chmod）；
- ``_generated_password`` 为内存中的临时键，写盘前剔除。
"""

from __future__ import annotations

import getpass
import hashlib
import hmac
import json
import os
import secrets
import string
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional, Union

PathLike = Union[str, os.PathLike]

PBKDF2_ALGORITHM = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 200_000
PBKDF2_SALT_BYTES = 16
PBKDF2_DKLEN = 32
PASSWORD_LENGTH = 16
MIN_PASSWORD_LENGTH = 8
PASSWORD_ALPHABET = string.ascii_letters + string.digits

DEFAULTS: Dict[str, Any] = {
    "host": "0.0.0.0",
    "port": 8098,
    "username": "admin",
    "password_hash": "",
    "session_hours": 12,
    "refresh_seconds": 2,
    "default_lang": "zh",
    "default_theme": "auto",
    "allow_basic_auth": False,
    "docker_bin": "",
    "audit_log": True,
    "data_dir": "data",
    "terminal_shell": "",
}

# 仅在内存中存在的临时键（首次生成的明文密码），绝不写入磁盘。
TRANSIENT_PASSWORD_KEY = "_generated_password"

# config.example.json 或手工模板中的占位值，不能作为真实密码哈希使用。
_PLACEHOLDER_HASHES = frozenset(
    {
        "",
        "change-me",
        "change_me",
        "changeme",
        "change-me-please",
        "replace-me",
        "placeholder",
        "none",
        "null",
        "todo",
    }
)


class ConfigError(Exception):
    """config.json 无法读取、格式错误或 password_hash 无效。"""


# ---------------------------------------------------------------------------
# 密码哈希
# ---------------------------------------------------------------------------


def hash_password(password: str) -> str:
    """把明文密码编码为 ``pbkdf2_sha256$<salt_hex>$<hash_hex>``。"""
    if not isinstance(password, str):
        raise TypeError("password must be str")
    salt = os.urandom(PBKDF2_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
        dklen=PBKDF2_DKLEN,
    )
    return f"{PBKDF2_ALGORITHM}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """校验明文密码是否匹配存储的 PBKDF2 哈希；任何格式异常都返回 False。"""
    if not isinstance(password, str) or not isinstance(stored, str):
        return False
    parts = stored.split("$")
    if len(parts) != 3:
        return False
    algorithm, salt_hex, digest_hex = parts
    if algorithm != PBKDF2_ALGORITHM:
        return False
    try:
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except ValueError:
        return False
    if len(salt) != PBKDF2_SALT_BYTES or len(expected) != PBKDF2_DKLEN:
        return False
    actual = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
        dklen=PBKDF2_DKLEN,
    )
    return hmac.compare_digest(actual, expected)


def generate_password(length: int = PASSWORD_LENGTH) -> str:
    """生成随机强密码（大小写字母 + 数字，默认 16 位）。"""
    if length <= 0:
        raise ValueError("password length must be positive")
    return "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(length))


# ---------------------------------------------------------------------------
# 配置文件读写
# ---------------------------------------------------------------------------


def _read_config_file(path: Path) -> Dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件 {path}: {exc}") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ConfigError(f"配置文件不是有效 JSON ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件顶层必须是 JSON 对象 ({path})")
    return data


def _merge_defaults(raw: Dict[str, Any]) -> Dict[str, Any]:
    cfg = dict(DEFAULTS)
    cfg.update(raw)
    cfg.pop(TRANSIENT_PASSWORD_KEY, None)
    return cfg


def _require_valid_hash(value: Any, path: Path) -> str:
    if not isinstance(value, str) or value.strip().lower() in _PLACEHOLDER_HASHES:
        raise ConfigError(
            f"配置 {path} 中的 password_hash 为空或仍是占位值；"
            "请运行 python panel.py --set-password 设置密码"
        )
    return value


def _print_generated_password(path: Path, username: str, password: str) -> None:
    lines = [
        "=" * 64,
        "Ayane Panel 首次启动：已生成随机管理员密码（仅显示这一次，请立即保存）",
        f"  配置文件: {path}",
        f"  用户名:   {username}",
        f"  密码:     {password}",
        "后续可用 python panel.py --set-password 修改密码。",
        "=" * 64,
    ]
    print("\n".join(lines), flush=True)


def load_config(path: PathLike) -> Dict[str, Any]:
    """读取配置；文件不存在时生成随机密码创建配置。

    - 首次创建：在标准输出打印一次明文密码，返回的 dict 额外带
      ``_generated_password`` 临时键（不会写入磁盘）。
    - 已存在：补齐 ``DEFAULTS`` 缺失字段；``password_hash`` 无效抛 ``ConfigError``。
    """
    p = Path(path)
    if not p.exists():
        password = generate_password()
        cfg = dict(DEFAULTS)
        cfg["password_hash"] = hash_password(password)
        save_config(p, cfg)
        _print_generated_password(p, cfg["username"], password)
        cfg[TRANSIENT_PASSWORD_KEY] = password
        return cfg

    cfg = _merge_defaults(_read_config_file(p))
    _require_valid_hash(cfg.get("password_hash"), p)
    return cfg


def save_config(path: PathLike, cfg: Dict[str, Any]) -> None:
    """原子写入配置（UTF-8、缩进 2、剔除临时键），POSIX 下权限 600。"""
    p = Path(path)
    data = {k: v for k, v in cfg.items() if k != TRANSIENT_PASSWORD_KEY}
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"

    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigError(f"无法创建配置目录 {p.parent}: {exc}") from exc

    tmp_name: Optional[str] = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=p.name + ".", suffix=".tmp", dir=str(p.parent)
        )
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name != "nt":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, p)
        tmp_name = None
        if os.name != "nt":
            os.chmod(p, 0o600)
    except OSError as exc:
        raise ConfigError(f"无法写入配置文件 {p}: {exc}") from exc
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 命令行改密
# ---------------------------------------------------------------------------


def _validate_new_password(password: str) -> str:
    if not isinstance(password, str):
        raise ValueError("密码必须是字符串")
    if not password.strip():
        raise ValueError("密码不能为空")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"密码长度至少 {MIN_PASSWORD_LENGTH} 位")
    return password


def _prompt_new_password() -> str:
    first = getpass.getpass(f"请输入新密码（至少 {MIN_PASSWORD_LENGTH} 位）: ")
    second = getpass.getpass("请再次输入新密码: ")
    if first != second:
        raise ValueError("两次输入的密码不一致，未修改任何配置")
    return first


def set_password_cli(
    path: PathLike,
    username: Optional[str] = None,
    password: Optional[str] = None,
) -> None:
    """命令行设置登录密码（不存在配置时新建；不要求旧密码哈希有效）。

    ``password`` 为 None 时通过 getpass 交互输入两次；否则直接使用给定密码。
    """
    p = Path(path)
    if username is not None:
        username = username.strip()
        if not username:
            raise ValueError("用户名不能为空")

    if p.exists():
        cfg = _merge_defaults(_read_config_file(p))
    else:
        cfg = dict(DEFAULTS)

    if password is None:
        password = _prompt_new_password()
    password = _validate_new_password(password)

    if username is not None:
        cfg["username"] = username
    cfg["password_hash"] = hash_password(password)
    cfg.pop(TRANSIENT_PASSWORD_KEY, None)
    save_config(p, cfg)
    print(f"已更新 Ayane Panel 登录密码（用户名: {cfg['username']}，配置文件: {p}）")
