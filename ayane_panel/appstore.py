"""应用商店后端：内置目录、输入校验、Docker/原生安装管理器与持久化。

模块组成
--------
- ``DOCKER_TEMPLATES`` / ``NATIVE_TEMPLATES``：内置应用目录（离线常量）。
- 纯函数：``apps_root``、``find_template``、``resolve_install_params``、
  ``build_docker_run_args``、``validate_custom_template``。
- ``AppManager``：异步安装任务（daemon 线程 + 日志）、状态探测、
  卸载/启停/日志，以及 ``data/apps.json`` 的原子持久化。

安全约定
--------
- 所有子进程均以 argv 列表调用（``shell=False``），参数只来自内置目录常量
  与通过白名单校验的端口 / 路径 / 环境变量。
- 日志绝不记录 ``-e KEY=VALUE`` 的值（可能含密码）。
- ``remove_data`` 只允许删除 ``<apps_root>/<id>`` 子树，拒绝 apps_root 之外
  或 apps_root 本身。
- 自定义模板校验见设计 §4.3；非法输入统一抛 :class:`InvalidArg`（400）。
- 重复安装 / 正在安装 → :class:`Exists`（``err.exists``，409）。
- 自定义模板已安装或正在安装时禁止删除 → :class:`InvalidArg`（400，
  ``err.invalid_arg``）。选择 400 而非 409 是因为这是「请求对当前状态无效」
  的业务规则错误，前端据 ``err.invalid_arg`` 提示先卸载。
"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .platforms.base import (
    InvalidArg,
    NeedsAdmin,
    NotFound,
    OpsError,
    PlatformError,
    Unsupported,
)


class Exists(PlatformError):
    """目标已存在 / 状态冲突（映射为 ``err.exists``，HTTP 409）。"""

    code = "err.exists"
    status = 409


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DEFAULT_DOCKER_BIN = "docker"
APT_GET = "apt-get"
#: apt-get 非交互环境；``NEEDRESTART_SUSPEND=1`` 暂停 needrestart（其桌面
#: notify 钩子在无可用桌面会话/DBus 时可能长时间挂起，导致 apt-get 卡死）。
APT_ENV: Dict[str, str] = {
    "DEBIAN_FRONTEND": "noninteractive",
    "NEEDRESTART_SUSPEND": "1",
}
SYSTEMCTL = "systemctl"
JOURNALCTL = "journalctl"

#: 日志尾部条数（与 ``platforms.docker_cli`` 一致）：默认 200，夹取 1..2000。
DEFAULT_LOG_TAIL = 200
MIN_LOG_TAIL = 1
MAX_LOG_TAIL = 2000

#: 单个安装任务保留的日志最大行数。
TASK_LOG_MAX_LINES = 200
#: 完成的任务保留时长（秒），供前端轮询。
TASK_TTL_SECONDS = 600.0

#: 命令超时（秒）。
PULL_TIMEOUT = 900.0
APT_UPDATE_TIMEOUT = 300.0
INSTALL_TIMEOUT = 900.0
RUN_TIMEOUT = 120.0
ACTION_TIMEOUT = 30.0
LOG_TIMEOUT = 20.0
PROBE_TIMEOUT = 10.0

#: 字段上限。
MAX_NAME_LEN = 64
MAX_CUSTOM_PORTS = 8
MAX_CUSTOM_VOLUMES = 8
MAX_CUSTOM_ENV = 32
MAX_ENV_VALUE_LEN = 4096
MAX_PATH_LEN = 4096
MAX_LOG_LINE_CHARS = 1000

TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}\Z")
IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,255}\Z")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}\Z")
WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
#: 原生记录中的 systemd 服务名 / apt 包名（拒绝空白、NUL、选项前缀 ``-`` 等）。
NATIVE_SERVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._+-]{0,63}\Z")
NATIVE_PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}(?::[A-Za-z0-9]+)?\Z")

DOCKER_ACTIONS: Tuple[str, ...] = ("start", "stop", "restart")

#: ``docker run`` 失败文案中表示「容器名已存在」的片段：此时不得清理容器。
_CONTAINER_CONFLICT_TOKENS: Tuple[str, ...] = ("already in use", "conflict")
#: 清理 / 卸载时视为「容器本就不存在」的片段。
_CONTAINER_MISSING_TOKENS: Tuple[str, ...] = ("no such container", "no such object")

# ---------------------------------------------------------------------------
# 内置目录：16 个 Docker 应用（设计 §4.1）
# ---------------------------------------------------------------------------

_PORT_LABELS: Dict[str, Dict[str, str]] = {
    "web": {"zh": "Web 访问端口", "en": "Web port", "ja": "Web ポート"},
    "http": {"zh": "HTTP 端口", "en": "HTTP port", "ja": "HTTP ポート"},
    "https": {"zh": "HTTPS 端口", "en": "HTTPS port", "ja": "HTTPS ポート"},
    "admin": {"zh": "管理面板端口", "en": "Admin panel port", "ja": "管理パネルポート"},
    "ssh": {"zh": "SSH 端口", "en": "SSH port", "ja": "SSH ポート"},
    "mysql": {"zh": "MySQL 端口", "en": "MySQL port", "ja": "MySQL ポート"},
    "postgres": {"zh": "PostgreSQL 端口", "en": "PostgreSQL port", "ja": "PostgreSQL ポート"},
    "redis": {"zh": "Redis 端口", "en": "Redis port", "ja": "Redis ポート"},
}


def _port(name: str, default: int, container: int) -> Dict[str, Any]:
    return {
        "name": name,
        "default": default,
        "container": container,
        "label": dict(_PORT_LABELS[name]),
    }


def _desc(zh: str, en: str, ja: str) -> Dict[str, str]:
    return {"zh": zh, "en": en, "ja": ja}


DOCKER_TEMPLATES: List[Dict[str, Any]] = [
    {
        "id": "uptime-kuma",
        "kind": "docker",
        "name": "Uptime Kuma",
        "category": "monitor",
        "desc": _desc(
            "自托管的网站与端口可用性监控工具，支持多种告警通知。",
            "Self-hosted uptime monitoring for websites and services with rich notifications.",
            "ウェブサイトやサービスの稼働監視をセルフホストできるツールです。",
        ),
        "image": "louislam/uptime-kuma:1",
        "ports": [_port("web", 3001, 3001)],
        "volumes": [{"name": "data", "container": "/app/data"}],
        "env": [],
        "web": {"port": "web", "path": "/"},
    },
    {
        "id": "nginx-proxy-manager",
        "kind": "docker",
        "name": "Nginx Proxy Manager",
        "category": "network",
        "desc": _desc(
            "带可视化界面的 Nginx 反向代理与免费 SSL 证书管理工具。",
            "Nginx reverse proxy with a web UI and easy Let's Encrypt SSL certificates.",
            "Web UI で簡単に使える Nginx リバースプロキシと SSL 証明書管理ツールです。",
        ),
        "image": "jc21/nginx-proxy-manager:latest",
        "ports": [_port("http", 80, 80), _port("https", 443, 443), _port("admin", 8081, 8181)],
        "volumes": [
            {"name": "data", "container": "/data"},
            {"name": "letsencrypt", "container": "/etc/letsencrypt"},
        ],
        "env": [],
        "web": {"port": "admin", "path": "/"},
    },
    {
        "id": "homepage",
        "kind": "docker",
        "name": "Homepage",
        "category": "tools",
        "desc": _desc(
            "现代化的自托管浏览器起始页与应用导航面板。",
            "A modern, self-hosted homepage and application dashboard.",
            "モダンなセルフホスト型のホームページ兼アプリケーションダッシュボードです。",
        ),
        "image": "ghcr.io/gethomepage/homepage:latest",
        "ports": [_port("web", 3000, 3000)],
        "volumes": [{"name": "config", "container": "/app/config"}],
        "env": [],
        "web": {"port": "web", "path": "/"},
    },
    {
        "id": "it-tools",
        "kind": "docker",
        "name": "IT-Tools",
        "category": "tools",
        "desc": _desc(
            "面向开发者的在线工具箱，聚合编码、转换、哈希等常用小工具。",
            "Handy developer utilities in one place: encoders, converters, hashes and more.",
            "開発者向けの便利ツールをまとめたオンラインツールボックスです。",
        ),
        "image": "ghcr.io/corentinth/it-tools:latest",
        "ports": [_port("web", 8080, 80)],
        "volumes": [],
        "env": [],
        "web": {"port": "web", "path": "/"},
    },
    {
        "id": "memos",
        "kind": "docker",
        "name": "Memos",
        "category": "tools",
        "desc": _desc(
            "轻量级自托管笔记与碎片化记录工具。",
            "A lightweight, self-hosted memo and note-taking service.",
            "軽量なセルフホスト型のメモ・ノート管理ツールです。",
        ),
        "image": "neosmemo/memos:stable",
        "ports": [_port("web", 5230, 5230)],
        "volumes": [{"name": "data", "container": "/var/opt/memos"}],
        "env": [],
        "web": {"port": "web", "path": "/"},
    },
    {
        "id": "vaultwarden",
        "kind": "docker",
        "name": "Vaultwarden",
        "category": "security",
        "desc": _desc(
            "兼容 Bitwarden 客户端的轻量级密码管理器服务端。",
            "Lightweight Bitwarden-compatible server for managing passwords securely.",
            "Bitwarden クライアント互換の軽量パスワード管理サーバーです。",
        ),
        "image": "vaultwarden/server:latest",
        "ports": [_port("web", 8080, 80)],
        "volumes": [{"name": "data", "container": "/data"}],
        "env": [],
        "web": {"port": "web", "path": "/"},
    },
    {
        "id": "alist",
        "kind": "docker",
        "name": "AList",
        "category": "storage",
        "desc": _desc(
            "支持多种存储后端的网盘与文件列表程序。",
            "File listing and cloud storage gateway supporting many storage backends.",
            "複数のストレージに対応したファイル一覧・クラウドストレージゲートウェイです。",
        ),
        "image": "xhofe/alist:latest",
        "ports": [_port("web", 5244, 5244)],
        "volumes": [{"name": "data", "container": "/opt/alist/data"}],
        "env": [],
        "web": {"port": "web", "path": "/"},
    },
    {
        "id": "syncthing",
        "kind": "docker",
        "name": "Syncthing",
        "category": "storage",
        "desc": _desc(
            "开源的点对点文件持续同步工具。",
            "Open-source continuous peer-to-peer file synchronization.",
            "オープンソースの P2P ファイル同期ツールです。",
        ),
        "image": "syncthing/syncthing:latest",
        "ports": [_port("web", 8384, 8384)],
        "volumes": [{"name": "data", "container": "/var/syncthing"}],
        "env": [],
        "web": {"port": "web", "path": "/"},
    },
    {
        "id": "gitea",
        "kind": "docker",
        "name": "Gitea",
        "category": "dev",
        "desc": _desc(
            "轻量级自托管 Git 代码托管与协作平台。",
            "A lightweight self-hosted Git service for code hosting and collaboration.",
            "軽量なセルフホスト型の Git コードホスティングサービスです。",
        ),
        "image": "gitea/gitea:latest",
        "ports": [_port("web", 3000, 3000), _port("ssh", 222, 22)],
        "volumes": [{"name": "data", "container": "/data"}],
        "env": [],
        "web": {"port": "web", "path": "/"},
    },
    {
        "id": "jellyfin",
        "kind": "docker",
        "name": "Jellyfin",
        "category": "media",
        "desc": _desc(
            "免费开源的媒体服务器，播放电影、剧集与音乐。",
            "Free and open-source media server for movies, shows and music.",
            "映画や音楽を再生できる無料のオープンソースメディアサーバーです。",
        ),
        "image": "jellyfin/jellyfin:latest",
        "ports": [_port("web", 8096, 8096)],
        "volumes": [
            {"name": "config", "container": "/config"},
            {"name": "media", "container": "/media"},
        ],
        "env": [],
        "web": {"port": "web", "path": "/"},
    },
    {
        "id": "mysql",
        "kind": "docker",
        "name": "MySQL",
        "category": "database",
        "desc": _desc(
            "流行的开源关系型数据库 MySQL 8.4。",
            "The popular open-source relational database MySQL 8.4.",
            "人気のオープンソース関係データベース MySQL 8.4 です。",
        ),
        "image": "mysql:8.4",
        "ports": [_port("mysql", 3306, 3306)],
        "volumes": [{"name": "data", "container": "/var/lib/mysql"}],
        "env": [
            {
                "key": "MYSQL_ROOT_PASSWORD",
                "default": "",
                "required": True,
                "secret": True,
                "label": {
                    "zh": "root 密码",
                    "en": "Root password",
                    "ja": "root パスワード",
                },
            }
        ],
    },
    {
        "id": "postgres",
        "kind": "docker",
        "name": "PostgreSQL",
        "category": "database",
        "desc": _desc(
            "功能强大的开源对象关系型数据库 PostgreSQL 16。",
            "Powerful open-source object-relational database PostgreSQL 16.",
            "高機能なオープンソースのオブジェクト関係データベース PostgreSQL 16 です。",
        ),
        "image": "postgres:16-alpine",
        "ports": [_port("postgres", 5432, 5432)],
        "volumes": [{"name": "data", "container": "/var/lib/postgresql/data"}],
        "env": [
            {
                "key": "POSTGRES_PASSWORD",
                "default": "",
                "required": True,
                "secret": True,
                "label": {
                    "zh": "数据库密码",
                    "en": "Database password",
                    "ja": "データベースパスワード",
                },
            },
            {
                "key": "POSTGRES_USER",
                "default": "postgres",
                "label": {"zh": "用户名", "en": "Username", "ja": "ユーザー名"},
            },
            {
                "key": "POSTGRES_DB",
                "default": "postgres",
                "label": {"zh": "数据库名", "en": "Database name", "ja": "データベース名"},
            },
        ],
    },
    {
        "id": "redis",
        "kind": "docker",
        "name": "Redis",
        "category": "database",
        "desc": _desc(
            "高性能的内存键值存储与缓存服务 Redis 7。",
            "High-performance in-memory key-value store and cache, Redis 7.",
            "高性能なインメモリのキーバリューストアとキャッシュ Redis 7 です。",
        ),
        "image": "redis:7-alpine",
        "ports": [_port("redis", 6379, 6379)],
        "volumes": [{"name": "data", "container": "/data"}],
        "env": [],
    },
    {
        "id": "nginx",
        "kind": "docker",
        "name": "Nginx",
        "category": "web",
        "desc": _desc(
            "高性能的 HTTP 与反向代理 Web 服务器。",
            "High-performance HTTP server and reverse proxy.",
            "高性能な HTTP サーバーおよびリバースプロキシです。",
        ),
        "image": "nginx:alpine",
        "ports": [_port("http", 80, 80)],
        "volumes": [{"name": "html", "container": "/usr/share/nginx/html"}],
        "env": [],
        "web": {"port": "http", "path": "/"},
    },
    {
        "id": "caddy",
        "kind": "docker",
        "name": "Caddy",
        "category": "web",
        "desc": _desc(
            "自动 HTTPS 的现代 Web 服务器，此处以静态文件服务器运行。",
            "Modern web server with automatic HTTPS; runs here as a static file server.",
            "自動 HTTPS 対応のモダンな Web サーバーで、ここでは静的ファイルサーバーとして動作します。",
        ),
        "image": "caddy:latest",
        "command": ["caddy", "file-server", "--root", "/srv", "--listen", ":80"],
        "ports": [_port("http", 80, 80)],
        "volumes": [{"name": "site", "container": "/srv"}],
        "env": [],
        "web": {"port": "http", "path": "/"},
    },
    {
        "id": "drawio",
        "kind": "docker",
        "name": "draw.io",
        "category": "tools",
        "desc": _desc(
            "开源的在线流程图与架构图绘制工具。",
            "Open-source online diagramming tool for flowcharts and architecture diagrams.",
            "フローチャートや構成図を描けるオープンソースの作図ツールです。",
        ),
        "image": "jgraph/drawio:latest",
        "ports": [_port("web", 8080, 8080)],
        "volumes": [],
        "env": [],
        "web": {"port": "web", "path": "/"},
    },
]

# ---------------------------------------------------------------------------
# 内置目录：7 个 Linux 原生应用（设计 §4.2）
# ---------------------------------------------------------------------------

NATIVE_TEMPLATES: List[Dict[str, Any]] = [
    {
        "id": "native-nginx",
        "kind": "native",
        "name": "Nginx",
        "category": "web",
        "desc": _desc(
            "通过 apt 安装的系统级 Nginx 服务。",
            "System Nginx service installed via apt and systemd.",
            "apt でインストールするシステムの Nginx サービスです。",
        ),
        "packages": ["nginx"],
        "service": "nginx",
        "ports": [{"port": 80}],
        "web": {"port": 80, "path": "/"},
    },
    {
        "id": "native-redis",
        "kind": "native",
        "name": "Redis",
        "category": "database",
        "desc": _desc(
            "通过 apt 安装的系统级 Redis 服务。",
            "System Redis service installed via apt and systemd.",
            "apt でインストールするシステムの Redis サービスです。",
        ),
        "packages": ["redis-server"],
        "service": "redis-server",
        "ports": [{"port": 6379}],
    },
    {
        "id": "native-mysql",
        "kind": "native",
        "name": "MySQL",
        "category": "database",
        "desc": _desc(
            "通过 apt 安装的系统级 MySQL 数据库服务。",
            "System MySQL database service installed via apt and systemd.",
            "apt でインストールするシステムの MySQL データベースサービスです。",
        ),
        "packages": ["mysql-server"],
        "service": "mysql",
        "ports": [{"port": 3306}],
    },
    {
        "id": "native-mariadb",
        "kind": "native",
        "name": "MariaDB",
        "category": "database",
        "desc": _desc(
            "通过 apt 安装的系统级 MariaDB 数据库服务。",
            "System MariaDB database service installed via apt and systemd.",
            "apt でインストールするシステムの MariaDB データベースサービスです。",
        ),
        "packages": ["mariadb-server"],
        "service": "mariadb",
        "ports": [{"port": 3306}],
    },
    {
        "id": "native-postgresql",
        "kind": "native",
        "name": "PostgreSQL",
        "category": "database",
        "desc": _desc(
            "通过 apt 安装的系统级 PostgreSQL 数据库服务。",
            "System PostgreSQL database service installed via apt and systemd.",
            "apt でインストールするシステムの PostgreSQL データベースサービスです。",
        ),
        "packages": ["postgresql"],
        "service": "postgresql",
        "ports": [{"port": 5432}],
    },
    {
        "id": "native-memcached",
        "kind": "native",
        "name": "Memcached",
        "category": "database",
        "desc": _desc(
            "通过 apt 安装的分布式内存缓存服务 Memcached。",
            "Distributed in-memory cache service Memcached installed via apt.",
            "apt でインストールする分散メモリキャッシュサービス Memcached です。",
        ),
        "packages": ["memcached"],
        "service": "memcached",
        "ports": [{"port": 11211}],
    },
    {
        "id": "native-fail2ban",
        "kind": "native",
        "name": "Fail2Ban",
        "category": "security",
        "desc": _desc(
            "通过 apt 安装的入侵防护服务，自动封禁异常登录来源。",
            "Intrusion prevention service installed via apt that bans abusive login sources.",
            "不正なログイン元を自動的に遮断する侵入防止サービスです。",
        ),
        "packages": ["fail2ban"],
        "service": "fail2ban",
        "ports": [],
    },
]


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def apps_root(data_dir: Any) -> str:
    """应用数据根目录：``<data_dir>/apps``。"""
    return os.path.join(str(data_dir), "apps")


def container_name_for(tpl_id: str) -> str:
    """应用容器名：``ayane-app-<id>``。"""
    return f"ayane-app-{tpl_id}"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _validate_template_id(tpl_id: Any, what: str = "template id") -> str:
    if not isinstance(tpl_id, str) or not TEMPLATE_ID_RE.match(tpl_id):
        raise InvalidArg(f"invalid {what}: {tpl_id!r}")
    return tpl_id


def _validate_image(image: Any) -> str:
    if not isinstance(image, str) or not IMAGE_RE.match(image):
        raise InvalidArg(f"invalid image: {image!r}")
    return image


def _validate_port(value: Any, what: str = "port") -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidArg(f"invalid {what}: {value!r}")
    if not (1 <= value <= 65535):
        raise InvalidArg(f"{what} out of range (1-65535): {value}")
    return int(value)


def _validate_env_key(key: Any) -> str:
    if not isinstance(key, str) or not ENV_KEY_RE.match(key):
        raise InvalidArg(f"invalid environment variable key: {key!r}")
    return key


def _validate_env_value(value: Any, what: str = "environment variable value") -> str:
    if not isinstance(value, str):
        raise InvalidArg(f"invalid {what}: must be a string")
    if len(value) > MAX_ENV_VALUE_LEN:
        raise InvalidArg(f"{what} is too long (max {MAX_ENV_VALUE_LEN})")
    if "\x00" in value or "\n" in value or "\r" in value:
        raise InvalidArg(f"{what} contains forbidden control characters")
    return value


def _validate_container_path(value: Any) -> str:
    if not isinstance(value, str):
        raise InvalidArg("volume container path must be a string")
    if len(value) > MAX_PATH_LEN:
        raise InvalidArg("volume container path is too long")
    if "\x00" in value or "\n" in value or "\r" in value:
        raise InvalidArg("volume container path contains forbidden control characters")
    if not value.startswith("/"):
        raise InvalidArg(f"volume container path must be absolute (start with /): {value!r}")
    if value.strip("/") == "":
        raise InvalidArg("volume container path must not be the root directory")
    if ":" in value:
        raise InvalidArg("volume container path must not contain ':'")
    return value


def _is_windows_abs(path: str) -> bool:
    return bool(WIN_DRIVE_RE.match(path))


def _validate_host_path(value: Any, root: Optional[str] = None, what: str = "host path") -> str:
    """校验卷宿主路径：POSIX 绝对（``/``）或 Windows 盘符绝对（``X:\\``/``X:/``）。

    拒绝：非字符串、空、含 NUL/换行/回车、相对路径、POSIX 根 ``/``、盘符根
    ``X:\\``/``X:/``、以及（提供 ``root`` 时）等于 ``apps_root`` 本身。
    """
    if not isinstance(value, str):
        raise InvalidArg(f"invalid {what}: must be a string")
    if len(value) > MAX_PATH_LEN:
        raise InvalidArg(f"{what} is too long")
    if "\x00" in value or "\n" in value or "\r" in value:
        raise InvalidArg(f"{what} contains forbidden control characters")
    if value.strip() == "":
        raise InvalidArg(f"{what} must not be empty")
    is_posix = value.startswith("/")
    is_win = _is_windows_abs(value)
    if not (is_posix or is_win):
        raise InvalidArg(f"{what} must be an absolute path: {value!r}")
    if is_posix and value.strip("/") == "":
        raise InvalidArg(f"{what} must not be the filesystem root")
    if is_win and value[2:].strip("\\/") == "":
        raise InvalidArg(f"{what} must not be a drive root")
    # 除 Windows 盘符的 ``X:`` 外不允许出现 ``:``，避免 ``-v host:container`` 歧义
    if is_posix and ":" in value:
        raise InvalidArg(f"{what} must not contain ':'")
    if is_win and ":" in value[2:]:
        raise InvalidArg(f"{what} must not contain ':' after the drive letter")
    if root is not None:
        try:
            same = os.path.normcase(os.path.normpath(value)) == os.path.normcase(
                os.path.normpath(root)
            )
        except (OSError, ValueError):
            same = False
        if same:
            raise InvalidArg(f"{what} must not be the apps root itself")
    return value


def _validate_native_service(service: Any) -> str:
    """校验 systemd 服务名（防选项注入 / 非法字符）。"""
    if not isinstance(service, str) or not NATIVE_SERVICE_RE.match(service):
        raise InvalidArg(f"invalid native service name: {service!r}")
    return service


def _validate_native_targets(service: Any, packages: Any) -> Tuple[str, List[str]]:
    """校验持久化记录 / 模板中的 systemd 服务名与 apt 包名（防选项注入）。"""
    svc = _validate_native_service(service)
    if not isinstance(packages, (list, tuple)) or not packages:
        raise InvalidArg("native packages must be a non-empty list")
    out: List[str] = []
    for pkg in packages:
        if not isinstance(pkg, str) or not NATIVE_PACKAGE_RE.match(pkg):
            raise InvalidArg(f"invalid native package name: {pkg!r}")
        out.append(pkg)
    return svc, out


def _resolve_web(
    template: Dict[str, Any], resolved_ports: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """把模板 ``web`` 解析为宿主可访问的 ``{port:int, path:str}``（无法解析 → None）。"""
    web = template.get("web")
    if not isinstance(web, dict):
        return None
    raw_path = web.get("path")
    path = raw_path if isinstance(raw_path, str) and raw_path.startswith("/") else "/"
    if template.get("kind") == "native":
        port = web.get("port")
        if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
            return None
        return {"port": port, "path": path}
    ref = web.get("port")
    tpl_ports = template.get("ports") if isinstance(template.get("ports"), list) else []
    if isinstance(ref, str):
        for idx, port in enumerate(tpl_ports):
            if (
                isinstance(port, dict)
                and port.get("name") == ref
                and idx < len(resolved_ports)
            ):
                host = resolved_ports[idx].get("host")
                if isinstance(host, int) and not isinstance(host, bool):
                    return {"port": host, "path": path}
    elif isinstance(ref, int) and not isinstance(ref, bool):
        for port in resolved_ports:
            if port.get("container") == ref:
                host = port.get("host")
                if isinstance(host, int) and not isinstance(host, bool):
                    return {"port": host, "path": path}
    return None


# ---------------------------------------------------------------------------
# 纯函数：模板查找与参数校验
# ---------------------------------------------------------------------------


def find_template(tpl_id: str, custom_templates: List[dict]) -> Optional[dict]:
    """按 id 在内置 Docker / 原生 / 自定义模板中查找；未找到返回 None。"""
    if not isinstance(tpl_id, str) or not tpl_id:
        return None
    for tpl in DOCKER_TEMPLATES:
        if tpl["id"] == tpl_id:
            return tpl
    for tpl in NATIVE_TEMPLATES:
        if tpl["id"] == tpl_id:
            return tpl
    if isinstance(custom_templates, list):
        for tpl in custom_templates:
            if isinstance(tpl, dict) and tpl.get("id") == tpl_id:
                return tpl
    return None


def _enrich_docker_template(tpl: Dict[str, Any], root: str) -> Dict[str, Any]:
    out = copy.deepcopy(tpl)
    vols = out.get("volumes")
    if isinstance(vols, list):
        for vol in vols:
            if not isinstance(vol, dict):
                continue
            default_host = vol.get("host") or os.path.join(root, out["id"], vol.get("name", ""))
            vol["default_host"] = default_host
    envs = out.get("env")
    if isinstance(envs, list):
        for env in envs:
            if isinstance(env, dict):
                env.setdefault("default", "")
    return out


def resolve_install_params(template: dict, params: Any, root: str) -> Dict[str, Any]:
    """把安装请求参数解析为最终端口 / 卷 / 环境变量（非法抛 :class:`InvalidArg`）。

    返回 ``{"ports":[{"host","container"}], "volumes":[{"host","container"}], "env":{k:v}}``。
    对 Docker 模板（含自定义模板）：默认使用模板默认值；``params.ports`` /
    ``params.volumes`` / ``params.env`` 仅能覆盖模板中已声明的名称/键。
    """
    if not isinstance(template, dict) or template.get("kind") != "docker":
        raise InvalidArg("template must be a docker template")
    tpl_id = _validate_template_id(template.get("id"), "template id")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise InvalidArg("params must be an object")

    # -- 端口 --------------------------------------------------------------
    raw_ports = params.get("ports")
    if raw_ports is None:
        raw_ports = {}
    if not isinstance(raw_ports, dict):
        raise InvalidArg("params.ports must be an object")
    tpl_ports = template.get("ports")
    if not isinstance(tpl_ports, list):
        raise InvalidArg("template ports must be a list")
    port_names: List[str] = []
    for port in tpl_ports:
        if not isinstance(port, dict) or not isinstance(port.get("name"), str):
            raise InvalidArg("template has an invalid port definition")
        port_names.append(port["name"])
    for key in raw_ports:
        if not isinstance(key, str) or key not in port_names:
            raise InvalidArg(f"unknown port name: {key!r}")
    ports_out: List[Dict[str, int]] = []
    seen_hosts: set = set()
    for port in tpl_ports:
        name = port["name"]
        if name in raw_ports:
            host = _validate_port(raw_ports[name], f"ports.{name}")
        else:
            host = _validate_port(port.get("default"), f"ports.{name}")
        container = _validate_port(port.get("container"), f"ports.{name}.container")
        if host in seen_hosts:
            raise InvalidArg(f"duplicate host port: {host}")
        seen_hosts.add(host)
        ports_out.append({"host": host, "container": container})

    # -- 卷 ----------------------------------------------------------------
    raw_vols = params.get("volumes")
    if raw_vols is None:
        raw_vols = {}
    if not isinstance(raw_vols, dict):
        raise InvalidArg("params.volumes must be an object")
    tpl_vols = template.get("volumes")
    if tpl_vols is None:
        tpl_vols = []
    if not isinstance(tpl_vols, list):
        raise InvalidArg("template volumes must be a list")
    vol_names: List[str] = []
    for vol in tpl_vols:
        if not isinstance(vol, dict) or not isinstance(vol.get("name"), str):
            raise InvalidArg("template has an invalid volume definition")
        vol_names.append(vol["name"])
    for key in raw_vols:
        if not isinstance(key, str) or key not in vol_names:
            raise InvalidArg(f"unknown volume name: {key!r}")
    vols_out: List[Dict[str, str]] = []
    for vol in tpl_vols:
        name = vol["name"]
        container = _validate_container_path(vol.get("container"))
        if name in raw_vols:
            host = _validate_host_path(raw_vols[name], root, f"volumes.{name}")
        else:
            default_host = vol.get("host") or os.path.join(root, tpl_id, name)
            host = _validate_host_path(default_host, root, f"volumes.{name}")
        vols_out.append({"host": host, "container": container})

    # -- 环境变量 ----------------------------------------------------------
    raw_env = params.get("env")
    if raw_env is None:
        raw_env = {}
    if not isinstance(raw_env, dict):
        raise InvalidArg("params.env must be an object")
    tpl_env = template.get("env")
    if tpl_env is None:
        tpl_env = []
    if not isinstance(tpl_env, list):
        raise InvalidArg("template env must be a list")
    env_keys: List[str] = []
    for env in tpl_env:
        if not isinstance(env, dict) or not isinstance(env.get("key"), str):
            raise InvalidArg("template has an invalid env definition")
        env_keys.append(env["key"])
    for key in raw_env:
        if not isinstance(key, str) or key not in env_keys:
            raise InvalidArg(f"unknown env key: {key!r}")
    env_out: Dict[str, str] = {}
    for env in tpl_env:
        key = _validate_env_key(env["key"])
        if key in raw_env:
            value = _validate_env_value(raw_env[key], f"env.{key}")
        else:
            value = _validate_env_value(env.get("default", ""), f"env.{key}")
        if env.get("required") and value == "":
            raise InvalidArg(f"env {key} is required")
        env_out[key] = value

    return {"ports": ports_out, "volumes": vols_out, "env": env_out}


def build_docker_run_args(
    docker_bin: str, template: dict, resolved: dict
) -> List[str]:
    """构造 ``docker run`` argv（顺序固定，重复校验所有参数防注入）。

    结果：``[bin, "run", "-d", "--name", "ayane-app-<id>", "--label",
    "ayane.app.managed=1", "--label", "ayane.app.id=<id>", "--restart",
    "unless-stopped", (-p h:c)..., (-v h:c)..., (-e K=V)..., image, *command]``。
    """
    if not isinstance(template, dict):
        raise InvalidArg("template must be an object")
    tpl_id = _validate_template_id(template.get("id"), "template id")
    image = _validate_image(template.get("image"))
    raw_bin = docker_bin if isinstance(docker_bin, str) else ""
    binary = raw_bin.strip() or DEFAULT_DOCKER_BIN
    if "\x00" in binary or "\n" in binary or "\r" in binary:
        raise InvalidArg("invalid docker binary")
    if not isinstance(resolved, dict):
        raise InvalidArg("resolved params must be an object")

    args: List[str] = [
        binary,
        "run",
        "-d",
        "--name",
        container_name_for(tpl_id),
        "--label",
        "ayane.app.managed=1",
        "--label",
        f"ayane.app.id={tpl_id}",
        "--restart",
        "unless-stopped",
    ]

    raw_ports = resolved.get("ports")
    if raw_ports is None:
        raw_ports = []
    if not isinstance(raw_ports, list):
        raise InvalidArg("resolved ports must be a list")
    seen_hosts: set = set()
    for port in raw_ports:
        if not isinstance(port, dict):
            raise InvalidArg("invalid resolved port entry")
        host = _validate_port(port.get("host"), "port host")
        container = _validate_port(port.get("container"), "port container")
        if host in seen_hosts:
            raise InvalidArg(f"duplicate host port: {host}")
        seen_hosts.add(host)
        args.extend(["-p", f"{host}:{container}"])

    raw_vols = resolved.get("volumes")
    if raw_vols is None:
        raw_vols = []
    if not isinstance(raw_vols, list):
        raise InvalidArg("resolved volumes must be a list")
    for vol in raw_vols:
        if not isinstance(vol, dict):
            raise InvalidArg("invalid resolved volume entry")
        host = _validate_host_path(vol.get("host"), None, "volume host path")
        container = _validate_container_path(vol.get("container"))
        args.extend(["-v", f"{host}:{container}"])

    raw_env = resolved.get("env")
    if raw_env is None:
        raw_env = {}
    if not isinstance(raw_env, dict):
        raise InvalidArg("resolved env must be an object")
    for key, value in raw_env.items():
        env_key = _validate_env_key(key)
        env_value = _validate_env_value(value, f"env.{env_key}")
        args.extend(["-e", f"{env_key}={env_value}"])

    args.append(image)

    command = template.get("command")
    if command is not None:
        if not isinstance(command, list) or not command:
            raise InvalidArg("template command must be a non-empty list")
        for part in command:
            if (
                not isinstance(part, str)
                or not part
                or "\x00" in part
                or "\n" in part
                or "\r" in part
            ):
                raise InvalidArg(f"invalid command argument: {part!r}")
            args.append(part)
    return args


def _normalize_custom_port_entry(entry: Any, index: int) -> Dict[str, int]:
    if isinstance(entry, dict):
        host = entry.get("host")
        container = entry.get("container")
    elif isinstance(entry, (list, tuple)) and len(entry) == 2:
        host, container = entry[0], entry[1]
    else:
        raise InvalidArg(f"ports[{index}] must be {{host, container}} or [host, container]")
    return {
        "host": _validate_port(host, f"ports[{index}].host"),
        "container": _validate_port(container, f"ports[{index}].container"),
    }


def validate_custom_template(data: Any) -> Dict[str, Any]:
    """校验自定义 Docker 应用表单（设计 §4.3），返回归一化数据。

    输入：``{name, image, ports:[[h,c]|{host,container}], volumes:[{host?,container}],
    env:{K:V}}``。输出：``{"name","image","ports":[{"host","container"}],
    "volumes":[{"host":str(可空),"container"}],"env":{k:v}}``；非法抛
    :class:`InvalidArg`。
    """
    if not isinstance(data, dict):
        raise InvalidArg("custom template must be an object")

    # 名称：去首尾空白后 1..64，无控制字符
    raw_name = data.get("name")
    if not isinstance(raw_name, str):
        raise InvalidArg("name is required and must be a string")
    if "\x00" in raw_name or "\n" in raw_name or "\r" in raw_name:
        raise InvalidArg("name contains forbidden control characters")
    name = raw_name.strip()
    if not name:
        raise InvalidArg("name must not be empty")
    if len(name) > MAX_NAME_LEN:
        raise InvalidArg(f"name is too long (max {MAX_NAME_LEN})")
    if any(ord(ch) < 32 for ch in name):
        raise InvalidArg("name contains forbidden control characters")

    # 镜像
    image = _validate_image(data.get("image"))

    # 端口映射
    raw_ports = data.get("ports")
    if raw_ports is None:
        raw_ports = []
    if not isinstance(raw_ports, list):
        raise InvalidArg("ports must be a list")
    if len(raw_ports) > MAX_CUSTOM_PORTS:
        raise InvalidArg(f"too many port mappings (max {MAX_CUSTOM_PORTS})")
    ports: List[Dict[str, int]] = []
    seen_hosts: set = set()
    for index, entry in enumerate(raw_ports):
        port = _normalize_custom_port_entry(entry, index)
        if port["host"] in seen_hosts:
            raise InvalidArg(f"duplicate host port: {port['host']}")
        seen_hosts.add(port["host"])
        ports.append(port)

    # 卷
    raw_vols = data.get("volumes")
    if raw_vols is None:
        raw_vols = []
    if not isinstance(raw_vols, list):
        raise InvalidArg("volumes must be a list")
    if len(raw_vols) > MAX_CUSTOM_VOLUMES:
        raise InvalidArg(f"too many volumes (max {MAX_CUSTOM_VOLUMES})")
    volumes: List[Dict[str, str]] = []
    for index, entry in enumerate(raw_vols):
        if not isinstance(entry, dict):
            raise InvalidArg(f"volumes[{index}] must be an object")
        container = _validate_container_path(entry.get("container"))
        raw_host = entry.get("host")
        if raw_host is None or raw_host == "":
            host = ""
        else:
            if not isinstance(raw_host, str):
                raise InvalidArg(f"volumes[{index}].host must be a string")
            host = _validate_host_path(raw_host, None, f"volumes[{index}].host")
        volumes.append({"host": host, "container": container})

    # 环境变量
    raw_env = data.get("env")
    if raw_env is None:
        raw_env = {}
    if not isinstance(raw_env, dict):
        raise InvalidArg("env must be an object")
    if len(raw_env) > MAX_CUSTOM_ENV:
        raise InvalidArg(f"too many env variables (max {MAX_CUSTOM_ENV})")
    env: Dict[str, str] = {}
    for key, value in raw_env.items():
        env_key = _validate_env_key(key)
        env[env_key] = _validate_env_value(value, f"env.{env_key}")

    return {
        "name": name,
        "image": image,
        "ports": ports,
        "volumes": volumes,
        "env": env,
    }


# ---------------------------------------------------------------------------
# AppManager
# ---------------------------------------------------------------------------


class AppManager:
    """应用商店管理器：目录、异步安装任务、状态探测与持久化。

    ``data/apps.json`` 结构：``{"installed": {id: record}, "custom": [template]}``；
    读写由 ``threading.RLock`` 保护，落盘采用「临时文件 + ``os.replace``」原子写，
    文件损坏 / 缺键 / 类型错误时容错为空状态。
    """

    def __init__(self, data_dir: Any, backend: Any, config: Optional[dict] = None) -> None:
        self.data_dir = Path(str(data_dir)).expanduser()
        # apps_root 在目录与卷默认路径中必须是绝对路径（spec §4.1）：相对
        # data_dir 时以当前工作目录解析；``apps_root`` 纯函数保持原样。
        self.root: str = os.path.abspath(apps_root(self.data_dir))
        cfg = config if isinstance(config, dict) else {}
        docker_bin = cfg.get("docker_bin")
        self.docker_bin: str = str(docker_bin).strip() if docker_bin else DEFAULT_DOCKER_BIN
        if not self.docker_bin:
            self.docker_bin = DEFAULT_DOCKER_BIN
        self.data_file: Path = self.data_dir / "apps.json"
        self.backend = backend
        self._lock = threading.RLock()
        self._installed: Dict[str, Dict[str, Any]] = {}
        self._custom: List[Dict[str, Any]] = []
        self._tasks: Dict[str, Dict[str, Any]] = {}
        self._threads: Dict[str, threading.Thread] = {}
        self._load()

    # -- 持久化 -----------------------------------------------------------

    def _load(self) -> None:
        """从 ``apps.json`` 读取状态；损坏 / 缺键 / 类型错误时回退为空。"""
        installed: Dict[str, Dict[str, Any]] = {}
        custom: List[Dict[str, Any]] = []
        raw: Any = None
        try:
            with open(str(self.data_file), "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError, TypeError):
            raw = None
        if isinstance(raw, dict):
            raw_installed = raw.get("installed")
            if isinstance(raw_installed, dict):
                for key, rec in raw_installed.items():
                    if isinstance(key, str) and isinstance(rec, dict):
                        item = dict(rec)
                        item.setdefault("id", key)
                        installed[key] = item
            raw_custom = raw.get("custom")
            if isinstance(raw_custom, list):
                for entry in raw_custom:
                    if (
                        isinstance(entry, dict)
                        and isinstance(entry.get("id"), str)
                        and isinstance(entry.get("image"), str)
                    ):
                        custom.append(dict(entry))
        with self._lock:
            self._installed = installed
            self._custom = custom

    def _persist_locked(self) -> None:
        """原子写 ``apps.json``（调用方须持有 ``self._lock``）。"""
        payload = {"installed": self._installed, "custom": self._custom}
        tmp = self.data_file.with_name(
            self.data_file.name + f".tmp.{os.getpid()}.{threading.get_ident()}"
        )
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            with open(str(tmp), "w", encoding="utf-8", newline="\n") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            os.replace(str(tmp), str(self.data_file))
        except OSError as exc:
            try:
                os.unlink(str(tmp))
            except OSError:
                pass
            raise OpsError(f"failed to save app state: {exc}") from exc

    def _persist(self) -> None:
        with self._lock:
            self._persist_locked()

    # -- 子进程执行 -------------------------------------------------------

    def _docker(self) -> str:
        return self.docker_bin or DEFAULT_DOCKER_BIN

    def _run(
        self,
        argv: List[str],
        timeout: float = ACTION_TIMEOUT,
        env: Optional[Dict[str, str]] = None,
        check: bool = True,
    ) -> Tuple[int, str]:
        """执行命令（argv 列表，``shell=False``）；``check=True`` 且非零退出抛 OpsError。

        返回 ``(returncode, combined_output)``；输出按 UTF-8 ``errors="replace"``
        解码，stdout/stderr 合并。``FileNotFoundError`` → :class:`Unsupported`。
        """
        run_env: Optional[Dict[str, str]] = None
        if env:
            run_env = dict(os.environ)
            run_env.update(env)
        try:
            proc = subprocess.run(
                list(argv),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                env=run_env,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise OpsError(
                f"command timed out after {timeout:g}s: {argv[0] if argv else ''}"
            ) from exc
        except FileNotFoundError as exc:
            raise Unsupported(f"command not found: {argv[0] if argv else ''}") from exc
        except OSError as exc:
            raise OpsError(f"failed to run command: {exc}") from exc
        out = (proc.stdout or b"").decode("utf-8", errors="replace")
        rc = int(proc.returncode or 0)
        if rc != 0 and check:
            text = out.strip()
            if len(text) > 500:
                text = text[:500] + "..."
            raise OpsError(text or f"command failed (exit {rc})")
        return rc, out

    def _probe(
        self, argv: List[str], timeout: float = PROBE_TIMEOUT
    ) -> Tuple[Optional[int], str]:
        """状态探测命令：不因非零退出抛错；执行失败返回 ``(None, "")``。"""
        try:
            return self._run(argv, timeout=timeout, check=False)
        except Exception:  # noqa: BLE001 - 探测失败降级为 unknown
            return None, ""

    # -- 后端能力探测 -----------------------------------------------------

    def _docker_status(self) -> Dict[str, Any]:
        default = {"installed": False, "version": "", "running": False}
        fn = getattr(self.backend, "docker_status", None)
        if not callable(fn):
            return default
        try:
            raw = fn()
        except Exception:  # noqa: BLE001 - 状态探测永不抛错
            return default
        if not isinstance(raw, dict):
            return default
        return {
            "installed": bool(raw.get("installed", False)),
            "version": str(raw.get("version") or ""),
            "running": bool(raw.get("running", False)),
        }

    def _container_states(self) -> Optional[Dict[str, str]]:
        """一次 ``docker ps -a`` 的容器名 → state 映射；不可用时返回 None。"""
        fn = getattr(self.backend, "docker_containers", None)
        if not callable(fn):
            return None
        try:
            raw = fn()
        except Exception:  # noqa: BLE001 - docker 不可用 → unknown
            return None
        if not isinstance(raw, list):
            return None
        states: Dict[str, str] = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name:
                continue
            state = str(item.get("state") or "").strip().lower()
            states[name.lstrip("/")] = state
        return states

    def _native_availability(self) -> Tuple[bool, Optional[str]]:
        """原生应用可用性：返回 ``(available, reason)``。"""
        if getattr(self.backend, "os_name", "") != "linux":
            return False, "unsupported"
        try:
            if not shutil.which(APT_GET) or not shutil.which(SYSTEMCTL):
                return False, "not_installed"
        except Exception:  # noqa: BLE001
            return False, "not_installed"
        is_admin = getattr(self.backend, "is_admin", None)
        admin = False
        if callable(is_admin):
            try:
                admin = bool(is_admin())
            except Exception:  # noqa: BLE001
                admin = False
        if not admin:
            return False, "needs_admin"
        return True, None

    def _require_native_available(self) -> None:
        available, reason = self._native_availability()
        if available:
            return
        if reason == "needs_admin":
            raise NeedsAdmin("native apps require root privileges")
        raise Unsupported(f"native apps are not available on this system ({reason})")

    # -- 目录与已安装列表 -------------------------------------------------

    def catalog(self) -> Dict[str, Any]:
        """应用目录（内置 Docker/原生 + 自定义，含富化字段与能力状态）。"""
        with self._lock:
            self._prune_tasks_locked()
            custom_src = copy.deepcopy(self._custom)
        docker = [_enrich_docker_template(tpl, self.root) for tpl in DOCKER_TEMPLATES]
        native = copy.deepcopy(NATIVE_TEMPLATES)
        custom: List[Dict[str, Any]] = []
        for tpl in custom_src:
            if isinstance(tpl, dict) and isinstance(tpl.get("volumes"), list):
                for index, vol in enumerate(tpl["volumes"]):
                    if not isinstance(vol, dict):
                        continue
                    host = vol.get("host")
                    name = vol.get("name") or f"vol{index}"
                    vol["default_host"] = host or os.path.join(self.root, tpl.get("id", ""), name)
            custom.append(tpl)
        available, reason = self._native_availability()
        return {
            "docker": docker,
            "native": native,
            "custom": custom,
            "apps_root": self.root,
            "docker_status": self._docker_status(),
            "native_available": available,
            "native_reason": reason,
        }

    def _native_service_state(self, service: Any) -> str:
        if getattr(self.backend, "os_name", "") != "linux":
            return "unknown"
        if not isinstance(service, str) or not service:
            return "unknown"
        try:
            if not shutil.which(SYSTEMCTL):
                return "unknown"
        except Exception:  # noqa: BLE001
            return "unknown"
        rc, out = self._probe([SYSTEMCTL, "is-active", service])
        if rc is None:
            return "unknown"
        first = ""
        for line in out.splitlines():
            if line.strip():
                first = line.strip().lower()
                break
        return "running" if rc == 0 and first == "active" else "stopped"

    def installed(self) -> Dict[str, Any]:
        """已安装应用列表（实时探测 Docker 容器 / systemd 服务状态）。"""
        with self._lock:
            records = [
                copy.deepcopy(rec)
                for rec in self._installed.values()
                if isinstance(rec, dict) and not rec.get("removed")
            ]
            custom_src = copy.deepcopy(self._custom)
        need_docker = any((rec.get("kind") or "docker") == "docker" for rec in records)
        states = self._container_states() if need_docker else None
        apps: List[Dict[str, Any]] = []
        for rec in records:
            tpl_id = rec.get("id") or rec.get("template_id") or ""
            kind = rec.get("kind") or "docker"
            if kind == "docker":
                container = rec.get("container") or container_name_for(str(tpl_id))
                if states is None:
                    state = "unknown"
                else:
                    raw_state = states.get(str(container).lstrip("/"))
                    state = "running" if raw_state == "running" else "stopped"
            else:
                container = None
                service = rec.get("service") or ""
                state = self._native_service_state(service)
            tpl = find_template(str(tpl_id), custom_src)
            item: Dict[str, Any] = {
                "id": tpl_id,
                "template_id": rec.get("template_id") or tpl_id,
                "kind": kind,
                "name": rec.get("name") or (tpl or {}).get("name") or str(tpl_id),
                "state": state,
                "installed_at": rec.get("installed_at") or "",
                "ports": rec.get("ports") if isinstance(rec.get("ports"), list) else [],
                "web": rec.get("web") if isinstance(rec.get("web"), dict) else None,
                "template": copy.deepcopy(tpl) if isinstance(tpl, dict) else None,
            }
            if kind == "docker":
                item["container"] = container
            else:
                item["service"] = rec.get("service") or ""
                item["packages"] = (
                    list(rec.get("packages")) if isinstance(rec.get("packages"), list) else []
                )
            apps.append(item)
        return {"apps": apps}

    # -- 任务管理 ---------------------------------------------------------

    def _prune_tasks_locked(self) -> None:
        now = time.monotonic()
        for tpl_id, task in list(self._tasks.items()):
            finished = task.get("_finished_at")
            if (
                task.get("state") != "installing"
                and isinstance(finished, (int, float))
                and now - float(finished) > TASK_TTL_SECONDS
            ):
                self._tasks.pop(tpl_id, None)
                thread = self._threads.get(tpl_id)
                if thread is None or not thread.is_alive():
                    self._threads.pop(tpl_id, None)

    def _task_snapshot_locked(self, task: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": task.get("id"),
            "state": task.get("state"),
            "log": list(task.get("log") or []),
            "error": task.get("error"),
        }

    def task(self, tpl_id: str) -> Dict[str, Any]:
        """查询安装任务状态：``{"id","state","log","error"}``；未知 → NotFound。"""
        if not isinstance(tpl_id, str) or not tpl_id:
            raise NotFound(f"unknown task: {tpl_id!r}")
        with self._lock:
            self._prune_tasks_locked()
            task = self._tasks.get(tpl_id)
            if task is None:
                raise NotFound(f"unknown task: {tpl_id}")
            return self._task_snapshot_locked(task)

    def wait_task(self, tpl_id: str, timeout: float = 10.0) -> Dict[str, Any]:
        """等待任务线程结束并返回任务快照（测试/内部辅助；超时返回当前状态）。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            with self._lock:
                self._prune_tasks_locked()
                thread = self._threads.get(tpl_id)
                task = self._tasks.get(tpl_id)
            if thread is not None and thread.is_alive():
                thread.join(timeout=max(0.01, deadline - time.monotonic()))
                if time.monotonic() >= deadline:
                    break
                continue
            if task is not None and task.get("state") != "installing":
                break
            if task is None:
                raise NotFound(f"unknown task: {tpl_id}")
            if time.monotonic() >= deadline:
                break
            time.sleep(0.005)
        return self.task(tpl_id)

    def _add_log(self, task: Optional[Dict[str, Any]], text: Any) -> None:
        if task is None or text is None:
            return
        raw = str(text)
        if not raw:
            return
        lines: List[str] = []
        for line in raw.splitlines():
            line = line.rstrip("\r")
            if not line:
                continue
            if len(line) > MAX_LOG_LINE_CHARS:
                line = line[:MAX_LOG_LINE_CHARS] + "..."
            lines.append(line)
        if not lines:
            return
        with self._lock:
            log = task.setdefault("log", [])
            log.extend(lines)
            overflow = len(log) - TASK_LOG_MAX_LINES
            if overflow > 0:
                del log[:overflow]

    # -- 安装 -------------------------------------------------------------

    def install(
        self,
        tpl_id: str,
        params: Any = None,
        on_finish: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """发起异步安装并返回 ``{"task_id": tpl_id}``。

        前置校验（模板存在、未安装、未在安装、参数合法、环境可用、容器名未占用）
        同步抛出；实际安装由 daemon 线程执行，日志与状态通过 :meth:`task` 查询。
        ``on_finish(tpl_id, task_snapshot)`` 在线程结束时调用（best-effort），
        供 API 层在任务失败时追加 ``ok=false`` 审计。

        慢探测（``backend.docker_status()`` / 容器列表）在锁外执行，避免阻塞
        ``catalog()`` / ``task()`` / ``installed()``。
        """
        if not isinstance(tpl_id, str) or not tpl_id:
            raise NotFound(f"unknown app: {tpl_id!r}")
        with self._lock:
            self._prune_tasks_locked()
            template_src = find_template(tpl_id, self._custom)
            if template_src is None:
                raise NotFound(f"unknown app: {tpl_id}")
            template = copy.deepcopy(template_src)
            existing = self._installed.get(tpl_id)
            if isinstance(existing, dict) and not existing.get("removed"):
                raise Exists(f"app is already installed: {tpl_id}")
            running_task = self._tasks.get(tpl_id)
            if running_task is not None and running_task.get("state") == "installing":
                raise Exists(f"app installation is already in progress: {tpl_id}")

        kind = template.get("kind")
        resolved: Optional[Dict[str, Any]] = None
        if kind == "docker":
            if params is not None and not isinstance(params, dict):
                raise InvalidArg("params must be an object")
            resolved = resolve_install_params(template, params, self.root)
            # 慢探测放在锁外
            status = self._docker_status()
            if not status["installed"]:
                raise Unsupported("docker is not installed")
            if not status["running"]:
                raise OpsError("docker daemon is not running")
            # 已存在同名容器（例如 apps.json 丢失/损坏后的残留）时快速失败，
            # 绝不覆盖或清理不是本次安装创建的容器。
            states = self._container_states()
            if states is not None and container_name_for(tpl_id) in states:
                raise Exists(
                    f"container already exists: {container_name_for(tpl_id)}"
                )
        elif kind == "native":
            if params is not None and not isinstance(params, dict):
                raise InvalidArg("params must be an object")
            if isinstance(params, dict) and params:
                raise InvalidArg("params are not supported for native apps")
            self._require_native_available()
        else:
            raise InvalidArg(f"unsupported app kind: {kind!r}")

        with self._lock:
            # 预留任务前重新确认（防止探测期间状态变化 / 并发安装）
            self._prune_tasks_locked()
            template_src = find_template(tpl_id, self._custom)
            if template_src is None:
                raise NotFound(f"unknown app: {tpl_id}")
            template = copy.deepcopy(template_src)
            existing = self._installed.get(tpl_id)
            if isinstance(existing, dict) and not existing.get("removed"):
                raise Exists(f"app is already installed: {tpl_id}")
            running_task = self._tasks.get(tpl_id)
            if running_task is not None and running_task.get("state") == "installing":
                raise Exists(f"app installation is already in progress: {tpl_id}")
            task: Dict[str, Any] = {
                "id": tpl_id,
                "state": "installing",
                "log": [],
                "error": None,
            }
            self._tasks[tpl_id] = task
            thread = threading.Thread(
                target=self._run_install,
                args=(tpl_id, template, resolved, on_finish),
                name=f"ayane-app-install-{tpl_id}",
                daemon=True,
            )
            self._threads[tpl_id] = thread
            thread.start()
        return {"task_id": tpl_id}

    def _store_installed(self, tpl_id: str, record: Dict[str, Any]) -> None:
        with self._lock:
            self._installed[tpl_id] = record
            try:
                self._persist_locked()
            except Exception:
                self._installed.pop(tpl_id, None)
                raise

    def _build_docker_record(
        self, tpl_id: str, template: Dict[str, Any], resolved: Dict[str, Any]
    ) -> Dict[str, Any]:
        return {
            "id": tpl_id,
            "kind": "docker",
            "template_id": tpl_id,
            "name": template.get("name") or tpl_id,
            "installed_at": _utc_now_iso(),
            "container": container_name_for(tpl_id),
            "ports": [
                {"host": int(p["host"]), "container": int(p["container"])}
                for p in resolved["ports"]
            ],
            "web": _resolve_web(template, resolved["ports"]),
            "volumes": [
                {"host": str(v["host"]), "container": str(v["container"])}
                for v in resolved["volumes"]
            ],
            "packages": [],
            "removed": False,
            "image": template.get("image") or "",
            "custom": bool(template.get("custom", False)),
        }

    def _build_native_record(self, tpl_id: str, template: Dict[str, Any]) -> Dict[str, Any]:
        ports: List[Dict[str, int]] = []
        for port in template.get("ports") or []:
            if isinstance(port, dict) and isinstance(port.get("port"), int) and not isinstance(port.get("port"), bool):
                ports.append({"host": int(port["port"]), "container": int(port["port"])})
        return {
            "id": tpl_id,
            "kind": "native",
            "template_id": tpl_id,
            "name": template.get("name") or tpl_id,
            "installed_at": _utc_now_iso(),
            "service": template.get("service") or "",
            "packages": list(template.get("packages") or []),
            "ports": ports,
            "web": _resolve_web(template, ports),
            "volumes": [],
            "removed": False,
            "custom": False,
        }

    def _install_docker(
        self, tpl_id: str, template: Dict[str, Any], resolved: Dict[str, Any]
    ) -> None:
        task = self._tasks.get(tpl_id)
        docker_bin = self._docker()
        image = template["image"]
        container_name = container_name_for(tpl_id)
        # 1) pull（不包含任何用户秘密）
        self._add_log(task, f"$ {docker_bin} pull {image}")
        try:
            _rc, out = self._run([docker_bin, "pull", image], timeout=PULL_TIMEOUT)
            self._add_log(task, out)
        except Exception as exc:
            self._add_log(task, str(exc))
            raise
        # 2) run（日志只记录镜像与容器名，绝不记录 -e 值）
        run_args = build_docker_run_args(docker_bin, template, resolved)
        self._add_log(task, f"$ {docker_bin} run --name {container_name} {image}")
        try:
            _rc, out = self._run(run_args, timeout=RUN_TIMEOUT)
        except Exception as exc:
            # 容器名冲突：容器是先前存在的，绝不是本次创建，绝不清理它。
            text = str(exc).lower()
            if not any(tok in text for tok in _CONTAINER_CONFLICT_TOKENS):
                # 其它 run 失败可能已留下 Created 状态的半成品容器：清理（容忍
                # 「No such container」，避免无意义的 cleanup failed 日志）。
                self._cleanup_container(task, docker_bin, container_name)
            raise
        self._add_log(task, out)
        cid = ""
        for line in out.splitlines():
            if line.strip():
                cid = line.strip()
                break
        if cid:
            self._add_log(task, f"container id: {cid}")
        # 3) 写入记录；失败时清理本次已创建的容器
        try:
            record = self._build_docker_record(tpl_id, template, resolved)
            self._store_installed(tpl_id, record)
        except Exception:
            self._cleanup_container(task, docker_bin, container_name)
            raise

    def _cleanup_container(
        self, task: Optional[Dict[str, Any]], docker_bin: str, container_name: str
    ) -> None:
        """best-effort ``docker rm -f``；容器本就不存在时不记噪声日志。"""
        try:
            self._run([docker_bin, "rm", "-f", container_name], timeout=ACTION_TIMEOUT)
        except OpsError as exc:
            text = str(exc).lower()
            if any(tok in text for tok in _CONTAINER_MISSING_TOKENS):
                return
            self._add_log(task, f"cleanup failed: {exc}")
        except Exception as exc:  # noqa: BLE001 - 清理失败不掩盖原始错误
            self._add_log(task, f"cleanup failed: {exc}")

    def _install_native(self, tpl_id: str, template: Dict[str, Any]) -> None:
        task = self._tasks.get(tpl_id)
        packages = [p for p in (template.get("packages") or []) if isinstance(p, str) and p]
        service = template.get("service")
        if not packages or not isinstance(service, str) or not service:
            raise InvalidArg("native template is incomplete")
        _validate_native_targets(service, packages)
        # 1) apt-get update（失败忽略）
        self._add_log(task, f"$ {APT_GET} update -qq")
        try:
            _rc, out = self._run([APT_GET, "update", "-qq"], timeout=APT_UPDATE_TIMEOUT)
            self._add_log(task, out)
        except Exception as exc:  # noqa: BLE001 - update 失败不影响安装尝试
            self._add_log(task, f"apt-get update failed (ignored): {exc}")
        # 2) apt-get install
        self._add_log(
            task,
            f"$ {APT_GET} install -y --no-install-recommends {' '.join(packages)}",
        )
        _rc, out = self._run(
            [APT_GET, "install", "-y", "--no-install-recommends", *packages],
            timeout=INSTALL_TIMEOUT,
            env=APT_ENV,
        )
        self._add_log(task, out)
        # 3) systemctl enable --now
        self._add_log(task, f"$ {SYSTEMCTL} enable --now {service}")
        _rc, out = self._run(
            [SYSTEMCTL, "enable", "--now", service], timeout=ACTION_TIMEOUT
        )
        self._add_log(task, out)
        # 4) 写入记录
        record = self._build_native_record(tpl_id, template)
        self._store_installed(tpl_id, record)

    def _run_install(
        self,
        tpl_id: str,
        template: Dict[str, Any],
        resolved: Optional[Dict[str, Any]],
        on_finish: Optional[Callable[[str, Dict[str, Any]], None]],
    ) -> None:
        snapshot: Optional[Dict[str, Any]] = None
        try:
            if template.get("kind") == "docker":
                self._install_docker(tpl_id, template, resolved or {})
            else:
                self._install_native(tpl_id, template)
            with self._lock:
                task = self._tasks.get(tpl_id)
                if task is not None:
                    task["state"] = "done"
                    task["error"] = None
        except Exception as exc:  # noqa: BLE001 - 任何失败都记录到任务
            with self._lock:
                task = self._tasks.get(tpl_id)
                if task is not None:
                    task["state"] = "error"
                    task["error"] = str(exc) or type(exc).__name__
        finally:
            with self._lock:
                task = self._tasks.get(tpl_id)
                if task is not None:
                    task["_finished_at"] = time.monotonic()
                    snapshot = self._task_snapshot_locked(task)
            if callable(on_finish) and snapshot is not None:
                try:
                    on_finish(tpl_id, snapshot)
                except Exception:  # noqa: BLE001 - 回调失败不影响任务状态
                    pass

    # -- 卸载 / 动作 / 日志 ------------------------------------------------

    def _remove_app_dir(self, tpl_id: str) -> None:
        """只删除 ``<apps_root>/<id>`` 子树；拒绝 apps_root 本身或之外路径。"""
        root_real = os.path.realpath(self.root)
        target_path = os.path.join(self.root, tpl_id)
        target_real = os.path.realpath(target_path)
        try:
            common = os.path.commonpath([root_real, target_real])
        except ValueError as exc:
            raise InvalidArg("refusing to remove a path outside the apps root") from exc
        if (
            os.path.normcase(common) != os.path.normcase(root_real)
            or os.path.normcase(target_real) == os.path.normcase(root_real)
        ):
            raise InvalidArg("refusing to remove a path outside the apps root")
        if os.path.islink(target_path):
            raise InvalidArg("refusing to remove a symlinked app directory")
        try:
            if os.path.isdir(target_real):
                shutil.rmtree(target_real)
            elif os.path.exists(target_real):
                os.remove(target_real)
        except OSError as exc:
            raise OpsError(f"failed to remove app data directory: {exc}") from exc

    def uninstall(
        self, tpl_id: str, remove_data: bool = False, purge: bool = False
    ) -> None:
        """卸载应用。

        Docker：``docker rm -f <container>``；``remove_data=True`` 时只删除
        ``<apps_root>/<id>`` 子树（外部卷宿主路径不会被删除）。
        Native：``systemctl disable --now <service>``（忽略失败）→
        ``apt-get remove -y [--purge] <packages...>`` → 删除记录。
        """
        if not isinstance(remove_data, bool):
            raise InvalidArg("remove_data must be a boolean")
        if not isinstance(purge, bool):
            raise InvalidArg("purge must be a boolean")
        if not isinstance(tpl_id, str) or not tpl_id:
            raise NotFound(f"app is not installed: {tpl_id!r}")
        with self._lock:
            record = self._installed.get(tpl_id)
            if not isinstance(record, dict) or record.get("removed"):
                raise NotFound(f"app is not installed: {tpl_id}")
            running_task = self._tasks.get(tpl_id)
            if running_task is not None and running_task.get("state") == "installing":
                raise Exists(f"app installation is in progress: {tpl_id}")
            record = copy.deepcopy(record)
        kind = record.get("kind") or "docker"

        if kind == "docker":
            container = record.get("container") or container_name_for(tpl_id)
            if not isinstance(container, str) or not CONTAINER_NAME_RE.match(container):
                raise InvalidArg(f"invalid container name in installed record: {container!r}")
            try:
                self._run(
                    [self._docker(), "rm", "-f", container], timeout=ACTION_TIMEOUT
                )
            except OpsError as exc:
                text = str(exc).lower()
                if not any(tok in text for tok in _CONTAINER_MISSING_TOKENS):
                    raise
            if remove_data:
                self._remove_app_dir(tpl_id)
        elif kind == "native":
            self._require_native_available()
            service, packages = _validate_native_targets(
                record.get("service"), record.get("packages")
            )
            try:
                self._run(
                    [SYSTEMCTL, "disable", "--now", service], timeout=ACTION_TIMEOUT
                )
            except Exception:  # noqa: BLE001 - 停用失败不阻断卸载
                pass
            argv = [APT_GET, "remove", "-y"]
            if purge:
                argv.append("--purge")
            argv.extend(packages)
            self._run(
                argv,
                timeout=INSTALL_TIMEOUT,
                env=APT_ENV,
            )
        else:
            raise InvalidArg(f"unsupported app kind: {kind!r}")

        with self._lock:
            self._installed.pop(tpl_id, None)
            self._persist_locked()

    def _installed_record(self, tpl_id: Any) -> Dict[str, Any]:
        if not isinstance(tpl_id, str) or not tpl_id:
            raise NotFound(f"app is not installed: {tpl_id!r}")
        with self._lock:
            record = self._installed.get(tpl_id)
            if not isinstance(record, dict) or record.get("removed"):
                raise NotFound(f"app is not installed: {tpl_id}")
            running_task = self._tasks.get(tpl_id)
            if running_task is not None and running_task.get("state") == "installing":
                raise Exists(f"app installation is in progress: {tpl_id}")
            return copy.deepcopy(record)

    def action(self, tpl_id: Any, action: str) -> None:
        """启动 / 停止 / 重启已安装应用（action ∈ start|stop|restart）。"""
        if not isinstance(action, str) or action not in DOCKER_ACTIONS:
            raise InvalidArg(
                f"action must be one of: {', '.join(DOCKER_ACTIONS)}"
            )
        record = self._installed_record(tpl_id)
        kind = record.get("kind") or "docker"
        if kind == "docker":
            container = record.get("container") or container_name_for(str(tpl_id))
            if not isinstance(container, str) or not CONTAINER_NAME_RE.match(container):
                raise InvalidArg(f"invalid container name in installed record: {container!r}")
            self._run([self._docker(), action, container], timeout=ACTION_TIMEOUT)
        elif kind == "native":
            self._require_native_available()
            service = _validate_native_service(record.get("service"))
            self._run([SYSTEMCTL, action, service], timeout=ACTION_TIMEOUT)
        else:
            raise InvalidArg(f"unsupported app kind: {kind!r}")

    def logs(self, tpl_id: Any, tail: Any = DEFAULT_LOG_TAIL) -> Dict[str, Any]:
        """读取应用日志尾部：``{"id": tpl_id, "lines": [str]}``。"""
        record = self._installed_record(tpl_id)
        kind = record.get("kind") or "docker"
        n = _clamp_tail(tail)
        if kind == "docker":
            container = record.get("container") or container_name_for(str(tpl_id))
            if not isinstance(container, str) or not CONTAINER_NAME_RE.match(container):
                raise InvalidArg(f"invalid container name in installed record: {container!r}")
            _rc, out = self._run(
                [self._docker(), "logs", "--tail", str(n), container],
                timeout=LOG_TIMEOUT,
            )
        elif kind == "native":
            service = _validate_native_service(record.get("service"))
            _rc, out = self._run(
                [
                    JOURNALCTL,
                    "-u",
                    service,
                    "-n",
                    str(n),
                    "--no-pager",
                    "-o",
                    "short-iso",
                ],
                timeout=LOG_TIMEOUT,
            )
        else:
            raise InvalidArg(f"unsupported app kind: {kind!r}")
        lines = [line for line in out.splitlines()]
        return {"id": tpl_id, "lines": lines}

    # -- 自定义模板 -------------------------------------------------------

    def create_custom(self, data: Any) -> Dict[str, Any]:
        """校验并保存自定义 Docker 模板（id 自动 ``custom-<8hex>``）。"""
        validated = validate_custom_template(data)
        # 卷宿主路径同样不能等于 apps_root 本身（与安装时校验保持一致）
        for index, vol in enumerate(validated["volumes"]):
            if vol["host"]:
                _validate_host_path(vol["host"], self.root, f"volumes[{index}].host")
        with self._lock:
            existing_ids = {c.get("id") for c in self._custom if isinstance(c, dict)}
            existing_ids.update(self._installed.keys())
            new_id = ""
            for _ in range(16):
                candidate = "custom-" + secrets.token_hex(4)
                if candidate not in existing_ids:
                    new_id = candidate
                    break
            if not new_id:
                raise OpsError("failed to allocate a custom template id")
            name = validated["name"]
            ports = []
            for index, port in enumerate(validated["ports"]):
                ports.append(
                    {
                        "name": f"port{index}",
                        "default": port["host"],
                        "container": port["container"],
                        "label": _desc(
                            f"端口 {index + 1}",
                            f"Port {index + 1}",
                            f"ポート {index + 1}",
                        ),
                    }
                )
            volumes = []
            for index, vol in enumerate(validated["volumes"]):
                entry: Dict[str, Any] = {
                    "name": f"vol{index}",
                    "container": vol["container"],
                }
                if vol["host"]:
                    entry["host"] = vol["host"]
                volumes.append(entry)
            env = []
            for key, value in validated["env"].items():
                env.append(
                    {
                        "key": key,
                        "default": value,
                        "label": _desc(key, key, key),
                    }
                )
            template: Dict[str, Any] = {
                "id": new_id,
                "kind": "docker",
                "name": name,
                "category": "custom",
                "custom": True,
                "desc": _desc(name, name, name),
                "image": validated["image"],
                "ports": ports,
                "volumes": volumes,
                "env": env,
            }
            if ports:
                template["web"] = {"port": ports[0]["name"], "path": "/"}
            self._custom.append(template)
            try:
                self._persist_locked()
            except Exception:
                self._custom.pop()
                raise
            return copy.deepcopy(template)

    def delete_custom(self, tpl_id: str) -> None:
        """删除自定义模板；不存在 → NotFound；已安装/安装中 → InvalidArg（400）。"""
        if not isinstance(tpl_id, str) or not tpl_id:
            raise InvalidArg("invalid custom template id")
        with self._lock:
            self._prune_tasks_locked()
            index = None
            for i, tpl in enumerate(self._custom):
                if isinstance(tpl, dict) and tpl.get("id") == tpl_id:
                    index = i
                    break
            if index is None:
                raise NotFound(f"unknown custom template: {tpl_id}")
            record = self._installed.get(tpl_id)
            if isinstance(record, dict) and not record.get("removed"):
                raise InvalidArg(
                    "cannot delete a custom template while the app is installed; uninstall it first"
                )
            running_task = self._tasks.get(tpl_id)
            if running_task is not None and running_task.get("state") == "installing":
                raise InvalidArg(
                    "cannot delete a custom template while it is being installed"
                )
            removed = self._custom.pop(index)
            try:
                self._persist_locked()
            except Exception:
                self._custom.insert(index, removed)
                raise


def _clamp_tail(tail: Any) -> int:
    """日志条数夹取到 1..2000；非法值回退默认 200。"""
    if isinstance(tail, bool):
        return DEFAULT_LOG_TAIL
    try:
        value = int(tail)
    except (TypeError, ValueError):
        return DEFAULT_LOG_TAIL
    return max(MIN_LOG_TAIL, min(MAX_LOG_TAIL, value))


__all__ = [
    "AppManager",
    "DEFAULT_DOCKER_BIN",
    "DEFAULT_LOG_TAIL",
    "DOCKER_TEMPLATES",
    "Exists",
    "MAX_CUSTOM_ENV",
    "MAX_CUSTOM_PORTS",
    "MAX_CUSTOM_VOLUMES",
    "MAX_ENV_VALUE_LEN",
    "MAX_LOG_TAIL",
    "MIN_LOG_TAIL",
    "NATIVE_TEMPLATES",
    "TASK_LOG_MAX_LINES",
    "TASK_TTL_SECONDS",
    "apps_root",
    "build_docker_run_args",
    "container_name_for",
    "find_template",
    "resolve_install_params",
    "validate_custom_template",
]
