#!/usr/bin/env python3
"""Ayane Panel 命令行入口。

用法:
    python panel.py [--host HOST] [--port PORT] [--config PATH] [--data-dir DIR]
    python panel.py --set-password [USER] [--password PASSWORD] [--config PATH]

不带 ``--set-password`` 时启动 HTTP 服务：
    load_config（首次启动生成随机管理员密码并打印一次）→ build_app →
    serve（``--host`` / ``--port`` 仅覆盖本次运行，不写回 config.json）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional, Sequence

from ayane_panel import VERSION
from ayane_panel.config import (
    ConfigError,
    TRANSIENT_PASSWORD_KEY,
    load_config,
    set_password_cli,
)
from ayane_panel.httpd import build_app, serve

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"

__all__ = ["DEFAULT_CONFIG_PATH", "build_parser", "main", "set_password_cli"]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="panel.py",
        description=f"Ayane Panel {VERSION} — 跨平台（Linux / Windows）运维管理面板",
    )
    parser.add_argument(
        "--version", action="version", version=f"Ayane Panel {VERSION}"
    )
    parser.add_argument("--host", default=None, help="监听地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=None, help="监听端口（默认 8098）")
    parser.add_argument(
        "--config",
        default=None,
        metavar="PATH",
        help=f"配置文件路径（默认 {DEFAULT_CONFIG_PATH}）",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        metavar="DIR",
        help="数据目录（默认使用配置中的 data_dir）",
    )
    parser.add_argument(
        "--set-password",
        nargs="?",
        const="",
        default=None,
        metavar="USER",
        help="设置登录密码（交互输入两次）；可选指定用户名",
    )
    parser.add_argument(
        "--password",
        default=None,
        metavar="PASSWORD",
        help="与 --set-password 一起使用，非交互方式提供新密码",
    )
    return parser


def resolve_config_path(args: argparse.Namespace) -> Path:
    if args.config:
        return Path(args.config).expanduser()
    return DEFAULT_CONFIG_PATH


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.password is not None and args.set_password is None:
        parser.error("--password 只能与 --set-password 一起使用")

    config_path = resolve_config_path(args)

    if args.set_password is not None:
        username = args.set_password or None
        try:
            set_password_cli(
                config_path, username=username, password=args.password
            )
        except (ConfigError, ValueError) as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 1
        except (KeyboardInterrupt, EOFError):
            print("\n已取消，未修改密码。", file=sys.stderr)
            return 1
        return 0

    # ---- 启动 HTTP 服务 ---------------------------------------------------

    try:
        cfg = load_config(config_path)
    except ConfigError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    # 首次启动：load_config 已打印一次完整提示，这里再给出一行简短提醒。
    generated = cfg.get(TRANSIENT_PASSWORD_KEY)
    if generated:
        print(
            f"[Ayane Panel] 首次启动管理员密码：{cfg.get('username', 'admin')} / "
            f"{generated}（仅显示这一次，请立即保存）",
            flush=True,
        )

    try:
        port = int(args.port if args.port is not None else cfg.get("port", 8098))
    except (TypeError, ValueError):
        print(f"错误: 配置中的端口无效: {cfg.get('port')!r}", file=sys.stderr)
        return 1
    if not 0 <= port <= 65535:
        print(f"错误: 端口超出范围 (0-65535): {port}", file=sys.stderr)
        return 1
    host = args.host if args.host is not None else str(cfg.get("host") or "0.0.0.0")

    try:
        # --host/--port/--data-dir 仅覆盖本次运行，不改写 config.json。
        app = build_app(config_path, config=cfg, data_dir=args.data_dir)
    except (ConfigError, OSError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    try:
        serve(app, host=host, port=port)
    except OSError as exc:
        print(f"错误: 无法监听 {host}:{port}: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
