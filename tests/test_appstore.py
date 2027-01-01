"""应用商店后端测试：目录常量、校验纯函数、AppManager 与 /api/apps/* 路由。

所有外部命令（docker / apt-get / systemctl / journalctl）均通过 mock 的
``AppManager._run`` 或 mock 的 backend 方法模拟，绝不真实安装、卸载、启停
任何软件或容器。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from ayane_panel import appstore
from ayane_panel.appstore import (
    AppManager,
    DOCKER_TEMPLATES,
    Exists,
    NATIVE_TEMPLATES,
    apps_root,
    build_docker_run_args,
    find_template,
    resolve_install_params,
    validate_custom_template,
)
from ayane_panel.platforms.base import (
    InvalidArg,
    NeedsAdmin,
    NotFound,
    OpsError,
    Unsupported,
)


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


class FakeBackend:
    """可配置的假平台后端（不触碰真实系统）。"""

    def __init__(
        self,
        os_name: str = "linux",
        admin: bool = True,
        docker: object = None,
        containers: object = None,
    ) -> None:
        self.os_name = os_name
        self._admin = admin
        self._docker = (
            {"installed": True, "version": "27.0.1", "running": True}
            if docker is None
            else docker
        )
        self._containers = containers
        self.docker_bin = ""

    def is_admin(self) -> bool:
        return self._admin

    def docker_status(self):  # type: ignore[no-untyped-def]
        if isinstance(self._docker, BaseException):
            raise self._docker
        return dict(self._docker)  # type: ignore[arg-type]

    def docker_containers(self):  # type: ignore[no-untyped-def]
        if isinstance(self._containers, BaseException):
            raise self._containers
        if self._containers is None:
            return []
        return [dict(item) for item in self._containers]  # type: ignore[union-attr]


@contextlib.contextmanager
def fake_which(available=("apt-get", "systemctl", "journalctl")):
    """模拟 ``shutil.which``：仅 ``available`` 中的命令存在。"""

    def _which(name):
        return f"/usr/bin/{name}" if name in available else None

    with mock.patch.object(appstore.shutil, "which", side_effect=_which):
        yield


class AppStoreTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ayane-appstore-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.data_dir = self.tmp / "data"
        self.data_dir.mkdir()
        self.root = apps_root(self.data_dir)
        self._managers: list[AppManager] = []
        self.addCleanup(self._join_managers)

    def _join_managers(self) -> None:
        for manager in self._managers:
            for th in list(getattr(manager, "_threads", {}).values()):
                try:
                    if th.is_alive():
                        th.join(timeout=5)
                except Exception:  # noqa: BLE001
                    pass

    def make_manager(self, backend=None, config=None, data_dir=None):
        backend = backend if backend is not None else FakeBackend()
        manager = AppManager(data_dir or self.data_dir, backend, config)
        self._managers.append(manager)
        return manager

    # -- 常用 mock 运行器 ---------------------------------------------------

    @staticmethod
    def make_run(calls, *, pull=None, run=None, extra=None):
        """生成仿真 ``_run``：返回 (rc, out)，记录每次 argv 与 kwargs。

        ``pull``/``run`` 可为异常实例（抛出）或输出字符串。
        """

        def _run(argv, timeout=None, env=None, check=True):
            calls.append((list(argv), env))
            verb = argv[1] if len(argv) > 1 else ""
            if verb == "pull":
                outcome = pull
            elif verb == "run":
                outcome = run
            else:
                outcome = None
            if extra is not None:
                handled, result = extra(list(argv), env)
                if handled:
                    return result
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome is not None:
                return (0, outcome)
            return (0, "")

        return _run

    @staticmethod
    def install_docker_mocked(manager, tpl_id, params=None):
        """用 mock 的 ``_run`` 完成一次 Docker 安装并等待任务结束。"""
        calls: list = []
        runner = AppStoreTestBase.make_run(calls, pull="pulled\n", run="cid123\n")
        with mock.patch.object(manager, "_run", side_effect=runner):
            result = manager.install(tpl_id, params)
            task = manager.wait_task(tpl_id, timeout=5)
        return result, task, calls


# ---------------------------------------------------------------------------
# 目录完整性
# ---------------------------------------------------------------------------


class CatalogIntegrityTests(AppStoreTestBase):
    def test_catalog_integrity(self):
        self.assertEqual(len(DOCKER_TEMPLATES), 16)
        self.assertEqual(len(NATIVE_TEMPLATES), 7)
        ids = [t["id"] for t in DOCKER_TEMPLATES + NATIVE_TEMPLATES]
        self.assertEqual(len(ids), len(set(ids)))
        expected_docker = {
            "uptime-kuma",
            "nginx-proxy-manager",
            "homepage",
            "it-tools",
            "memos",
            "vaultwarden",
            "alist",
            "syncthing",
            "gitea",
            "jellyfin",
            "mysql",
            "postgres",
            "redis",
            "nginx",
            "caddy",
            "drawio",
        }
        expected_native = {
            "native-nginx",
            "native-redis",
            "native-mysql",
            "native-mariadb",
            "native-postgresql",
            "native-memcached",
            "native-fail2ban",
        }
        self.assertEqual({t["id"] for t in DOCKER_TEMPLATES}, expected_docker)
        self.assertEqual({t["id"] for t in NATIVE_TEMPLATES}, expected_native)
        categories = {
            "monitor",
            "network",
            "tools",
            "security",
            "storage",
            "dev",
            "media",
            "database",
            "web",
        }
        id_re = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}\Z")
        for tpl in DOCKER_TEMPLATES:
            with self.subTest(tpl=tpl["id"]):
                self.assertEqual(tpl["kind"], "docker")
                self.assertIn(tpl["category"], categories)
                self.assertRegex(tpl["id"], id_re)
                self.assertTrue(isinstance(tpl["name"], str) and tpl["name"])
                self.assertIsInstance(tpl["image"], str)
                # desc 三语齐全且非空
                self.assertEqual(set(tpl["desc"].keys()), {"zh", "en", "ja"})
                for lang in ("zh", "en", "ja"):
                    self.assertIsInstance(tpl["desc"][lang], str)
                    self.assertGreater(len(tpl["desc"][lang].strip()), 1)
                # ports 非空、名称唯一、范围合法、label 三语
                self.assertTrue(tpl["ports"])
                names = [p["name"] for p in tpl["ports"]]
                self.assertEqual(len(names), len(set(names)), names)
                for port in tpl["ports"]:
                    self.assertIsInstance(port["name"], str)
                    self.assertIsInstance(port["default"], int)
                    self.assertIsInstance(port["container"], int)
                    self.assertTrue(1 <= port["default"] <= 65535)
                    self.assertTrue(1 <= port["container"] <= 65535)
                    self.assertEqual(set(port["label"].keys()), {"zh", "en", "ja"})
                for vol in tpl["volumes"]:
                    self.assertTrue(isinstance(vol["name"], str) and vol["name"])
                    self.assertTrue(vol["container"].startswith("/"))
                for env in tpl["env"]:
                    self.assertRegex(env["key"], r"^[A-Za-z_][A-Za-z0-9_]*\Z")
                    self.assertIn("default", env)
                    self.assertEqual(set(env["label"].keys()), {"zh", "en", "ja"})
                if "web" in tpl:
                    self.assertIn(tpl["web"]["port"], names)
                    self.assertTrue(tpl["web"]["path"].startswith("/"))
                if "command" in tpl:
                    self.assertIsInstance(tpl["command"], list)
                    self.assertTrue(all(isinstance(c, str) and c for c in tpl["command"]))
        for tpl in NATIVE_TEMPLATES:
            with self.subTest(tpl=tpl["id"]):
                self.assertEqual(tpl["kind"], "native")
                self.assertIn(tpl["category"], categories)
                self.assertRegex(tpl["id"], id_re)
                self.assertEqual(set(tpl["desc"].keys()), {"zh", "en", "ja"})
                for lang in ("zh", "en", "ja"):
                    self.assertGreater(len(tpl["desc"][lang].strip()), 1)
                self.assertTrue(isinstance(tpl["packages"], list) and tpl["packages"])
                self.assertTrue(all(isinstance(p, str) and p for p in tpl["packages"]))
                self.assertIsInstance(tpl["service"], str)
                self.assertTrue(tpl["service"])
                self.assertIsInstance(tpl["ports"], list)
                for port in tpl["ports"]:
                    self.assertEqual(set(port.keys()), {"port"})
                    self.assertTrue(1 <= port["port"] <= 65535)
                if "web" in tpl:
                    self.assertTrue(1 <= tpl["web"]["port"] <= 65535)
                    self.assertTrue(tpl["web"]["path"].startswith("/"))

    def test_catalog_spec_details(self):
        by_id = {t["id"]: t for t in DOCKER_TEMPLATES}
        expected = {
            "uptime-kuma": ("louislam/uptime-kuma:1", "monitor", [(3001, 3001)], ["/app/data"]),
            "nginx-proxy-manager": (
                "jc21/nginx-proxy-manager:latest",
                "network",
                [(80, 80), (443, 443), (8081, 8181)],
                ["/data", "/etc/letsencrypt"],
            ),
            "homepage": ("ghcr.io/gethomepage/homepage:latest", "tools", [(3000, 3000)], ["/app/config"]),
            "it-tools": ("ghcr.io/corentinth/it-tools:latest", "tools", [(8080, 80)], []),
            "memos": ("neosmemo/memos:stable", "tools", [(5230, 5230)], ["/var/opt/memos"]),
            "vaultwarden": ("vaultwarden/server:latest", "security", [(8080, 80)], ["/data"]),
            "alist": ("xhofe/alist:latest", "storage", [(5244, 5244)], ["/opt/alist/data"]),
            "syncthing": ("syncthing/syncthing:latest", "storage", [(8384, 8384)], ["/var/syncthing"]),
            "gitea": ("gitea/gitea:latest", "dev", [(3000, 3000), (222, 22)], ["/data"]),
            "jellyfin": ("jellyfin/jellyfin:latest", "media", [(8096, 8096)], ["/config", "/media"]),
            "mysql": ("mysql:8.4", "database", [(3306, 3306)], ["/var/lib/mysql"]),
            "postgres": (
                "postgres:16-alpine",
                "database",
                [(5432, 5432)],
                ["/var/lib/postgresql/data"],
            ),
            "redis": ("redis:7-alpine", "database", [(6379, 6379)], ["/data"]),
            "nginx": ("nginx:alpine", "web", [(80, 80)], ["/usr/share/nginx/html"]),
            "caddy": ("caddy:latest", "web", [(80, 80)], ["/srv"]),
            "drawio": ("jgraph/drawio:latest", "tools", [(8080, 8080)], []),
        }
        self.assertEqual(set(by_id.keys()), set(expected.keys()))
        for tpl_id, (image, category, ports, volumes) in expected.items():
            tpl = by_id[tpl_id]
            self.assertEqual(tpl["image"], image, tpl_id)
            self.assertEqual(tpl["category"], category, tpl_id)
            self.assertEqual(
                [(p["default"], p["container"]) for p in tpl["ports"]], ports, tpl_id
            )
            self.assertEqual([v["container"] for v in tpl["volumes"]], volumes, tpl_id)
        # 环境变量细节
        mysql_env = by_id["mysql"]["env"]
        self.assertEqual(
            [(e["key"], e["default"], e.get("required"), e.get("secret")) for e in mysql_env],
            [("MYSQL_ROOT_PASSWORD", "", True, True)],
        )
        pg_env = by_id["postgres"]["env"]
        self.assertEqual(
            [(e["key"], e["default"], bool(e.get("required"))) for e in pg_env],
            [
                ("POSTGRES_PASSWORD", "", True),
                ("POSTGRES_USER", "postgres", False),
                ("POSTGRES_DB", "postgres", False),
            ],
        )
        # caddy 命令
        self.assertEqual(
            by_id["caddy"]["command"],
            ["caddy", "file-server", "--root", "/srv", "--listen", ":80"],
        )
        # 无 web 的模板
        for tpl_id in ("mysql", "postgres", "redis"):
            self.assertNotIn("web", by_id[tpl_id])

        native = {t["id"]: t for t in NATIVE_TEMPLATES}
        expected_native = {
            "native-nginx": ("web", ["nginx"], "nginx", [80]),
            "native-redis": ("database", ["redis-server"], "redis-server", [6379]),
            "native-mysql": ("database", ["mysql-server"], "mysql", [3306]),
            "native-mariadb": ("database", ["mariadb-server"], "mariadb", [3306]),
            "native-postgresql": ("database", ["postgresql"], "postgresql", [5432]),
            "native-memcached": ("database", ["memcached"], "memcached", [11211]),
            "native-fail2ban": ("security", ["fail2ban"], "fail2ban", []),
        }
        for tpl_id, (category, packages, service, ports) in expected_native.items():
            tpl = native[tpl_id]
            self.assertEqual(tpl["category"], category, tpl_id)
            self.assertEqual(tpl["packages"], packages, tpl_id)
            self.assertEqual(tpl["service"], service, tpl_id)
            self.assertEqual([p["port"] for p in tpl["ports"]], ports, tpl_id)
        self.assertEqual(native["native-nginx"]["web"], {"port": 80, "path": "/"})
        for tpl_id in ("native-redis", "native-mysql", "native-mariadb", "native-postgresql", "native-memcached", "native-fail2ban"):
            self.assertNotIn("web", native[tpl_id])

    def test_find_template(self):
        custom = [{"id": "custom-12345678", "kind": "docker", "name": "X"}]
        self.assertIs(find_template("uptime-kuma", custom), DOCKER_TEMPLATES[0])
        self.assertEqual(find_template("native-nginx", custom)["id"], "native-nginx")
        self.assertEqual(find_template("custom-12345678", custom)["name"], "X")
        self.assertIsNone(find_template("nope", custom))
        for bad in (None, 123, "", "UPPER", "uptime-kuma "):
            self.assertIsNone(find_template(bad, custom), repr(bad))


# ---------------------------------------------------------------------------
# 纯函数：resolve_install_params
# ---------------------------------------------------------------------------


class ResolveParamsTests(AppStoreTestBase):
    def test_resolve_params_defaults_and_overrides(self):
        root = self.root
        kuma = find_template("uptime-kuma", [])
        res = resolve_install_params(kuma, None, root)
        self.assertEqual(res["ports"], [{"host": 3001, "container": 3001}])
        self.assertEqual(
            res["volumes"],
            [{"host": os.path.join(root, "uptime-kuma", "data"), "container": "/app/data"}],
        )
        self.assertEqual(res["env"], {})
        self.assertEqual(set(res.keys()), {"ports", "volumes", "env"})

        # 覆盖端口 / 卷 / 环境变量
        res = resolve_install_params(
            kuma,
            {
                "ports": {"web": 13001},
                "volumes": {"data": "/srv/kuma"},
                "env": {},
            },
            root,
        )
        self.assertEqual(res["ports"], [{"host": 13001, "container": 3001}])
        self.assertEqual(res["volumes"], [{"host": "/srv/kuma", "container": "/app/data"}])

        # 多端口：只覆盖一个，其余保持默认
        gitea = find_template("gitea", [])
        res = resolve_install_params(gitea, {"ports": {"ssh": 2222}}, root)
        self.assertEqual(
            res["ports"],
            [
                {"host": 3000, "container": 3000},
                {"host": 2222, "container": 22},
            ],
        )
        self.assertEqual(
            res["volumes"],
            [{"host": os.path.join(root, "gitea", "data"), "container": "/data"}],
        )

        # 无 env 模板不接受 env 覆盖；有 env 模板的必填与默认值
        mysql = find_template("mysql", [])
        with self.assertRaises(InvalidArg):
            resolve_install_params(mysql, None, root)
        with self.assertRaises(InvalidArg):
            resolve_install_params(mysql, {"env": {}}, root)
        with self.assertRaises(InvalidArg):
            resolve_install_params(mysql, {"env": {"MYSQL_ROOT_PASSWORD": ""}}, root)
        with self.assertRaises(InvalidArg):
            resolve_install_params(mysql, {"env": {"MYSQL_ROOT_PASSWORD": 123}}, root)
        with self.assertRaises(InvalidArg):
            resolve_install_params(mysql, {"env": {"OTHER": "x"}}, root)
        res = resolve_install_params(mysql, {"env": {"MYSQL_ROOT_PASSWORD": "s3cret"}}, root)
        self.assertEqual(res["env"], {"MYSQL_ROOT_PASSWORD": "s3cret"})

        pg = find_template("postgres", [])
        res = resolve_install_params(
            pg,
            {
                "env": {
                    "POSTGRES_PASSWORD": "pw",
                    "POSTGRES_DB": "mydb",
                }
            },
            root,
        )
        self.assertEqual(
            res["env"],
            {
                "POSTGRES_PASSWORD": "pw",
                "POSTGRES_USER": "postgres",
                "POSTGRES_DB": "mydb",
            },
        )

        # caddy：command 保留在模板中，解析参数不影响它
        caddy = find_template("caddy", [])
        self.assertEqual(
            caddy["command"],
            ["caddy", "file-server", "--root", "/srv", "--listen", ":80"],
        )
        res = resolve_install_params(caddy, None, root)
        self.assertEqual(res["ports"], [{"host": 80, "container": 80}])
        self.assertEqual(
            res["volumes"],
            [{"host": os.path.join(root, "caddy", "site"), "container": "/srv"}],
        )

        # 自定义模板（create_custom 产出的模板结构）：
        manager = self.make_manager()
        tpl = manager.create_custom(
            {
                "name": "My App",
                "image": "nginx:alpine",
                "ports": [{"host": 18080, "container": 80}],
                "volumes": [
                    {"container": "/data"},
                    {"host": "/srv/explicit", "container": "/x"},
                ],
                "env": {"FOO": "bar"},
            }
        )
        res = resolve_install_params(tpl, None, root)
        self.assertEqual(res["ports"], [{"host": 18080, "container": 80}])
        self.assertEqual(
            res["volumes"],
            [
                {"host": os.path.join(root, tpl["id"], "vol0"), "container": "/data"},
                {"host": "/srv/explicit", "container": "/x"},
            ],
        )
        self.assertEqual(res["env"], {"FOO": "bar"})

    def test_resolve_params_rejects_bad_input(self):
        root = self.root
        kuma = find_template("uptime-kuma", [])
        mysql = find_template("mysql", [])
        # params 非 dict
        for bad in ([], "x", 5, True):
            with self.assertRaises(InvalidArg, msg=repr(bad)):
                resolve_install_params(kuma, bad, root)
        # 端口非法 / 未知 / 重复
        for bad_port in (0, 65536, -1, "abc", "3001", True, False, 3001.0, None, [], {}):
            with self.assertRaises(InvalidArg, msg=repr(bad_port)):
                resolve_install_params(kuma, {"ports": {"web": bad_port}}, root)
        for params in (
            {"ports": {"bogus": 3001}},
            {"ports": {"web": 3001, "other": 3002}},
            {"ports": [3001]},
            {"ports": "x"},
            {"ports": {"ssh": 3000}},  # 未知
        ):
            with self.assertRaises(InvalidArg, msg=repr(params)):
                resolve_install_params(kuma, params, root)
        # 重复宿主端口（gitea web 默认 3000 与 ssh 覆盖为 3000）
        gitea = find_template("gitea", [])
        with self.assertRaises(InvalidArg):
            resolve_install_params(gitea, {"ports": {"ssh": 3000}}, root)
        with self.assertRaises(InvalidArg):
            resolve_install_params(gitea, {"ports": {"web": 222}}, root)
        # 卷宿主路径非法：相对路径、根、盘符根、apps_root 本身、NUL/换行、未知卷
        for bad_host in (
            "relative/path",
            "data",
            "/",
            "//",
            "\\",
            "C:\\",
            "C:/",
            "c:\\",
            "/srv/a:b",
            "C:\\x:y",
            "D:/x:y",
            "/tmp/x\x00y",
            "/tmp/x\ny",
            "/tmp/x\ry",
            "",
            "   ",
            123,
            None,
            [1],
        ):
            with self.assertRaises(InvalidArg, msg=repr(bad_host)):
                resolve_install_params(kuma, {"volumes": {"data": bad_host}}, root)
        for bad_vol in (
            {"volumes": {"nope": "/srv/x"}},
            {"volumes": [["/srv/x", "/app/data"]]},
            {"volumes": "x"},
            {"volumes": {"data": root}},
            {"volumes": {"data": root + "/"}},
        ):
            with self.assertRaises(InvalidArg, msg=repr(bad_vol)):
                resolve_install_params(kuma, bad_vol, root)
        # 环境变量非法：未知 key、超长、NUL、换行、非字符串
        with self.assertRaises(InvalidArg):
            resolve_install_params(mysql, {"env": {"MYSQL_ROOT_PASSWORD": "x" * 4097}}, root)
        with self.assertRaises(InvalidArg):
            resolve_install_params(mysql, {"env": {"MYSQL_ROOT_PASSWORD": "a\x00b"}}, root)
        with self.assertRaises(InvalidArg):
            resolve_install_params(mysql, {"env": {"MYSQL_ROOT_PASSWORD": "a\nb"}}, root)
        with self.assertRaises(InvalidArg):
            resolve_install_params(mysql, {"env": {"MYSQL_ROOT_PASSWORD": "a\rb"}}, root)
        with self.assertRaises(InvalidArg):
            resolve_install_params(mysql, {"env": {"MYSQL_ROOT_PASSWORD": ["x"]}}, root)
        with self.assertRaises(InvalidArg):
            resolve_install_params(mysql, {"env": {1: "x"}}, root)
        # 非 docker 模板
        native = find_template("native-nginx", [])
        with self.assertRaises(InvalidArg):
            resolve_install_params(native, None, root)
        with self.assertRaises(InvalidArg):
            resolve_install_params({"kind": "docker"}, None, root)


# ---------------------------------------------------------------------------
# 纯函数：build_docker_run_args / validate_custom_template
# ---------------------------------------------------------------------------


class BuildDockerRunArgsTests(AppStoreTestBase):
    def test_build_docker_run_args(self):
        root = self.root
        mysql = find_template("mysql", [])
        res = resolve_install_params(
            mysql,
            {
                "ports": {"mysql": 13306},
                "volumes": {"data": "/var/lib/mysql-data"},
                "env": {"MYSQL_ROOT_PASSWORD": "pw"},
            },
            root,
        )
        args = build_docker_run_args("/usr/bin/docker", mysql, res)
        self.assertEqual(
            args,
            [
                "/usr/bin/docker",
                "run",
                "-d",
                "--name",
                "ayane-app-mysql",
                "--label",
                "ayane.app.managed=1",
                "--label",
                "ayane.app.id=mysql",
                "--restart",
                "unless-stopped",
                "-p",
                "13306:3306",
                "-v",
                "/var/lib/mysql-data:/var/lib/mysql",
                "-e",
                "MYSQL_ROOT_PASSWORD=pw",
                "mysql:8.4",
            ],
        )
        # 默认 docker_bin 与 uptime-kuma 的卷默认路径
        kuma = find_template("uptime-kuma", [])
        res = resolve_install_params(kuma, None, root)
        args = build_docker_run_args("", kuma, res)
        self.assertEqual(args[0], "docker")
        self.assertEqual(
            args,
            [
                "docker",
                "run",
                "-d",
                "--name",
                "ayane-app-uptime-kuma",
                "--label",
                "ayane.app.managed=1",
                "--label",
                "ayane.app.id=uptime-kuma",
                "--restart",
                "unless-stopped",
                "-p",
                "3001:3001",
                "-v",
                os.path.join(root, "uptime-kuma", "data") + ":/app/data",
                "louislam/uptime-kuma:1",
            ],
        )
        # 多端口多卷 + command（caddy）
        caddy = find_template("caddy", [])
        res = resolve_install_params(caddy, None, root)
        args = build_docker_run_args("docker", caddy, res)
        self.assertEqual(
            args[:13],
            [
                "docker",
                "run",
                "-d",
                "--name",
                "ayane-app-caddy",
                "--label",
                "ayane.app.managed=1",
                "--label",
                "ayane.app.id=caddy",
                "--restart",
                "unless-stopped",
                "-p",
                "80:80",
            ],
        )
        self.assertEqual(
            args[13:],
            [
                "-v",
                os.path.join(root, "caddy", "site") + ":/srv",
                "caddy:latest",
                "caddy",
                "file-server",
                "--root",
                "/srv",
                "--listen",
                ":80",
            ],
        )
        # 多 env 顺序（按模板 env 顺序）
        pg = find_template("postgres", [])
        res = resolve_install_params(pg, {"env": {"POSTGRES_PASSWORD": "pw"}}, root)
        args = build_docker_run_args("docker", pg, res)
        env_args = [args[i + 1] for i in range(len(args)) if args[i] == "-e"]
        self.assertEqual(
            env_args,
            ["POSTGRES_PASSWORD=pw", "POSTGRES_USER=postgres", "POSTGRES_DB=postgres"],
        )
        self.assertEqual(args[-1], "postgres:16-alpine")

    def test_build_docker_run_args_rejects_injection(self):
        root = self.root
        kuma = find_template("uptime-kuma", [])
        good = resolve_install_params(kuma, None, root)
        # 非法模板 id / image
        bad_tpl = dict(kuma, id="bad id")
        with self.assertRaises(InvalidArg):
            build_docker_run_args("docker", bad_tpl, good)
        for bad_image in ("nginx;rm -rf /", "ngi nx", "-bad", "", "a" * 300):
            with self.assertRaises(InvalidArg, msg=bad_image):
                build_docker_run_args("docker", dict(kuma, image=bad_image), good)
        # 未校验的 resolved 数据也不得进入 argv
        with self.assertRaises(InvalidArg):
            build_docker_run_args(
                "docker", kuma, {"ports": [{"host": 0, "container": 80}], "volumes": [], "env": {}}
            )
        with self.assertRaises(InvalidArg):
            build_docker_run_args(
                "docker",
                kuma,
                {"ports": [], "volumes": [{"host": "relative", "container": "/data"}], "env": {}},
            )
        with self.assertRaises(InvalidArg):
            build_docker_run_args(
                "docker",
                kuma,
                {"ports": [], "volumes": [{"host": "/srv", "container": "data"}], "env": {}},
            )
        with self.assertRaises(InvalidArg):
            build_docker_run_args(
                "docker",
                kuma,
                {"ports": [], "volumes": [], "env": {"BAD KEY": "x"}},
            )
        with self.assertRaises(InvalidArg):
            build_docker_run_args(
                "docker",
                kuma,
                {"ports": [], "volumes": [], "env": {"FOO": "a\nb"}},
            )
        with self.assertRaises(InvalidArg):
            build_docker_run_args(
                "docker",
                dict(kuma, command="rm -rf /"),
                good,
            )
        with self.assertRaises(InvalidArg):
            build_docker_run_args(
                "docker",
                dict(kuma, command=["sh", "-c", "x\x00"]),
                good,
            )


class ValidateCustomTemplateTests(unittest.TestCase):
    def test_validate_custom_template(self):
        data = {
            "name": "  My App  ",
            "image": "nginx:alpine",
            "ports": [{"host": 8080, "container": 80}, [8443, 443]],
            "volumes": [
                {"container": "/data"},
                {"host": "/srv/x", "container": "/x"},
                {"host": "", "container": "/y"},
                {"host": "C:\\Data\\App", "container": "/win"},
            ],
            "env": {"FOO": "bar", "A_B": "", "_X1": "v=1"},
        }
        out = validate_custom_template(data)
        self.assertEqual(out["name"], "My App")
        self.assertEqual(out["image"], "nginx:alpine")
        self.assertEqual(
            out["ports"],
            [
                {"host": 8080, "container": 80},
                {"host": 8443, "container": 443},
            ],
        )
        self.assertEqual(
            out["volumes"],
            [
                {"host": "", "container": "/data"},
                {"host": "/srv/x", "container": "/x"},
                {"host": "", "container": "/y"},
                {"host": "C:\\Data\\App", "container": "/win"},
            ],
        )
        self.assertEqual(out["env"], {"FOO": "bar", "A_B": "", "_X1": "v=1"})
        self.assertEqual(set(out.keys()), {"name", "image", "ports", "volumes", "env"})

        # 可选字段缺省
        minimal = validate_custom_template({"name": "X", "image": "redis:7"})
        self.assertEqual(minimal["ports"], [])
        self.assertEqual(minimal["volumes"], [])
        self.assertEqual(minimal["env"], {})
        # image 允许的字符集（registry 端口 / digest）
        for good_image in (
            "ghcr.io/foo/bar:v1",
            "registry.local:5000/ns/app:1.2.3",
            "nginx@sha256:" + "a" * 64,
            "a",
        ):
            self.assertEqual(
                validate_custom_template({"name": "X", "image": good_image})["image"],
                good_image,
            )

    def test_validate_custom_template_rejects_bad_input(self):
        good = {"name": "App", "image": "nginx:alpine"}
        # 非对象
        for bad in (None, [], "x", 5):
            with self.assertRaises(InvalidArg, msg=repr(bad)):
                validate_custom_template(bad)
        # 名称
        for bad_name in (
            None,
            "",
            "   ",
            "x" * 65,
            "a\nb",
            "a\x00b",
            "a\rb",
            123,
            ["x"],
        ):
            with self.assertRaises(InvalidArg, msg=repr(bad_name)):
                validate_custom_template(dict(good, name=bad_name))
        self.assertEqual(validate_custom_template(dict(good, name="x" * 64))["name"], "x" * 64)
        # 镜像
        for bad_image in (
            None,
            "",
            "nginx;rm -rf /",
            "ngi nx:latest",
            "-bad",
            ".bad",
            "nginx:latest\n",
            "nginx:latest;id",
            "a" * 257,
            "bad/image?x=1",
            123,
        ):
            with self.assertRaises(InvalidArg, msg=repr(bad_image)):
                validate_custom_template(dict(good, image=bad_image))
        # 端口
        for bad_ports in (
            "x",
            {"host": 1, "container": 2},
            5,
            [{"host": 0, "container": 80}],
            [{"host": 65536, "container": 80}],
            [{"host": -1, "container": 80}],
            [{"host": 80, "container": 0}],
            [{"host": "80", "container": 80}],
            [{"host": True, "container": 80}],
            [{"host": 80, "container": True}],
            [{"host": 80.0, "container": 80}],
            [{"host": 80, "container": 80.0}],
            [{"host": 80}],
            [{"container": 80}],
            [[80]],
            [[80, 81, 82]],
            [["80", 80]],
            [None],
            [{"host": 8080, "container": 80}, {"host": 8080, "container": 81}],  # 重复宿主端口
            [[8080, 80], [8080, 80]],
        ):
            with self.assertRaises(InvalidArg, msg=repr(bad_ports)):
                validate_custom_template(dict(good, ports=bad_ports))
        too_many = [{"host": 8000 + i, "container": 80} for i in range(9)]
        with self.assertRaises(InvalidArg):
            validate_custom_template(dict(good, ports=too_many))
        ok_eight = [{"host": 8000 + i, "container": 80 + i} for i in range(8)]
        self.assertEqual(len(validate_custom_template(dict(good, ports=ok_eight))["ports"]), 8)
        # 卷
        for bad_vols in (
            "x",
            {"host": "/a", "container": "/b"},
            [{"container": "relative"}],
            [{"container": ""}],
            [{"container": "/"}],
            [{"host": "/a"}],
            [{"host": "/a", "container": "/b:c"}],
            [{"host": "/a", "container": "/b\x00c"}],
            [{"host": "/a", "container": "/b\nc"}],
            [{"host": "relative/path", "container": "/b"}],
            [{"host": "/", "container": "/b"}],
            [{"host": "C:\\", "container": "/b"}],
            [{"host": "C:/", "container": "/b"}],
            [{"host": "/a:b", "container": "/b"}],
            [{"host": "C:\\a:b", "container": "/b"}],
            [{"host": "/a\x00b", "container": "/b"}],
            [{"host": "/a\nb", "container": "/b"}],
            [{"host": 123, "container": "/b"}],
            [[ "/a", "/b" ]],
            [None],
        ):
            with self.assertRaises(InvalidArg, msg=repr(bad_vols)):
                validate_custom_template(dict(good, volumes=bad_vols))
        too_many_vols = [{"container": f"/v{i}"} for i in range(9)]
        with self.assertRaises(InvalidArg):
            validate_custom_template(dict(good, volumes=too_many_vols))
        ok_eight_vols = [{"container": f"/v{i}"} for i in range(8)]
        self.assertEqual(
            len(validate_custom_template(dict(good, volumes=ok_eight_vols))["volumes"]), 8
        )
        # 环境变量
        for bad_env in (
            "x",
            [["A", "B"]],
            {"1A": "x"},
            {"A-B": "x"},
            {"A B": "x"},
            {"": "x"},
            {"A": 123},
            {"A": None},
            {"A": True},
            {"A": "x\x00y"},
            {"A": "x\ny"},
            {"A": "x\ry"},
            {"A": "x" * 4097},
            {"A\nB": "x"},
        ):
            with self.assertRaises(InvalidArg, msg=repr(bad_env)):
                validate_custom_template(dict(good, env=bad_env))
        too_many_env = {f"K{i}": "v" for i in range(33)}
        with self.assertRaises(InvalidArg):
            validate_custom_template(dict(good, env=too_many_env))
        ok_env = {f"K{i}": "v" for i in range(32)}
        self.assertEqual(len(validate_custom_template(dict(good, env=ok_env))["env"]), 32)
        # 组合：顶层带多余字段被忽略但不报错（仅取白名单字段）
        out = validate_custom_template(dict(good, extra="ignored", ports=None, volumes=None, env=None))
        self.assertEqual(out["ports"], [])
        self.assertEqual(out["volumes"], [])
        self.assertEqual(out["env"], {})


# ---------------------------------------------------------------------------
# 持久化与自定义模板
# ---------------------------------------------------------------------------


class PersistenceTests(AppStoreTestBase):
    def test_apps_root_and_persist_roundtrip(self):
        self.assertEqual(self.root, os.path.join(str(self.data_dir), "apps"))
        manager = self.make_manager()
        self.assertEqual(manager.root, self.root)
        self.assertEqual(manager.data_file, self.data_dir / "apps.json")
        self.assertEqual(manager.docker_bin, "docker")
        manager2 = self.make_manager(config={"docker_bin": "/usr/local/bin/docker"})
        self.assertEqual(manager2.docker_bin, "/usr/local/bin/docker")

        # create_custom 生成 custom-<8hex> 并写文件
        tpl = manager.create_custom(
            {
                "name": "Demo",
                "image": "nginx:alpine",
                "ports": [{"host": 18080, "container": 80}],
                "volumes": [{"container": "/data"}],
                "env": {"FOO": "bar"},
            }
        )
        self.assertRegex(tpl["id"], r"^custom-[0-9a-f]{8}$")
        self.assertEqual(tpl["kind"], "docker")
        self.assertEqual(tpl["category"], "custom")
        self.assertTrue(tpl["custom"])
        self.assertEqual(tpl["desc"], {"zh": "Demo", "en": "Demo", "ja": "Demo"})
        self.assertEqual(tpl["image"], "nginx:alpine")
        self.assertEqual(tpl["web"], {"port": "port0", "path": "/"})
        self.assertTrue(manager.data_file.exists())
        raw = json.loads(manager.data_file.read_text(encoding="utf-8"))
        self.assertEqual(raw["installed"], {})
        self.assertEqual([c["id"] for c in raw["custom"]], [tpl["id"]])
        self.assertEqual(list(self.data_dir.glob("apps.json.tmp*")), [])

        # 新管理器可读回
        fresh = self.make_manager()
        self.assertEqual([c["id"] for c in fresh.catalog()["custom"]], [tpl["id"]])

        # 自定义模板目录富化：default_host
        catalog = fresh.catalog()
        custom = catalog["custom"][0]
        self.assertEqual(
            custom["volumes"][0]["default_host"],
            os.path.join(self.root, tpl["id"], "vol0"),
        )

        # delete_custom：未安装可删
        fresh.delete_custom(tpl["id"])
        self.assertEqual(fresh.catalog()["custom"], [])
        self.assertEqual(json.loads(fresh.data_file.read_text(encoding="utf-8"))["custom"], [])

        # 未知 / 非字符串 id
        with self.assertRaises(NotFound):
            fresh.delete_custom("custom-deadbeef")
        for bad in (None, 123, ""):
            with self.assertRaises((NotFound, InvalidArg), msg=repr(bad)):
                fresh.delete_custom(bad)

        # 已安装的自定义模板不能删除 → InvalidArg（err.invalid_arg，400）
        tpl2 = fresh.create_custom({"name": "Keep", "image": "redis:7"})
        fresh._installed[tpl2["id"]] = {
            "id": tpl2["id"],
            "kind": "docker",
            "template_id": tpl2["id"],
            "name": "Keep",
            "installed_at": "2027-01-01T00:00:00Z",
            "container": f"ayane-app-{tpl2['id']}",
            "ports": [],
            "web": None,
            "volumes": [],
            "packages": [],
            "removed": False,
        }
        fresh._persist()
        with self.assertRaises(InvalidArg) as ctx:
            fresh.delete_custom(tpl2["id"])
        self.assertEqual(getattr(ctx.exception, "code", ""), "err.invalid_arg")
        self.assertEqual([c["id"] for c in fresh.catalog()["custom"]], [tpl2["id"]])

    def test_relative_data_dir_gives_absolute_root(self):
        rel = os.path.join("ayane-rel-data", "data")
        backend = FakeBackend(
            os_name="windows",
            admin=True,
            docker={"installed": True, "version": "27", "running": True},
        )
        manager = AppManager(rel, backend)
        self._managers.append(manager)
        expected_root = os.path.abspath(apps_root(rel))
        self.assertTrue(os.path.isabs(manager.root))
        self.assertEqual(manager.root, expected_root)
        catalog = manager.catalog()
        self.assertTrue(os.path.isabs(catalog["apps_root"]))
        self.assertEqual(catalog["apps_root"], expected_root)
        kuma = next(t for t in catalog["docker"] if t["id"] == "uptime-kuma")
        default_host = kuma["volumes"][0]["default_host"]
        self.assertTrue(os.path.isabs(default_host))
        self.assertEqual(default_host, os.path.join(expected_root, "uptime-kuma", "data"))
        # 默认卷宿主路径通过校验，不会被 _validate_host_path 拒绝
        resolved = resolve_install_params(kuma, None, catalog["apps_root"])
        self.assertEqual(resolved["volumes"][0]["host"], default_host)
        # 未持久化任何文件
        self.assertFalse(os.path.exists(manager.data_file))

    def test_custom_create_rejects_apps_root_as_volume_host(self):
        manager = self.make_manager()
        for bad_host in (manager.root, manager.root + os.sep, manager.root + "/"):
            with self.assertRaises(InvalidArg, msg=repr(bad_host)):
                manager.create_custom(
                    {
                        "name": "Bad",
                        "image": "nginx:alpine",
                        "volumes": [{"host": bad_host, "container": "/data"}],
                    }
                )
        self.assertEqual(manager.catalog()["custom"], [])

    def test_persist_corrupt_and_tolerant_load(self):
        manager = self.make_manager()
        manager.create_custom({"name": "A", "image": "nginx:alpine"})
        # 损坏 JSON → 容错为空，不抛错
        manager.data_file.write_text("{not valid json", encoding="utf-8")
        broken = self.make_manager()
        self.assertEqual(broken.catalog()["custom"], [])
        self.assertEqual(broken.installed()["apps"], [])
        # 缺键
        manager.data_file.write_text("{}", encoding="utf-8")
        empty = self.make_manager()
        self.assertEqual(empty.catalog()["custom"], [])
        self.assertEqual(empty.installed()["apps"], [])
        # 类型错误 / 脏数据
        manager.data_file.write_text(
            json.dumps(
                {
                    "installed": [],
                    "custom": {"bad": 1},
                }
            ),
            encoding="utf-8",
        )
        bad = self.make_manager()
        self.assertEqual(bad.catalog()["custom"], [])
        self.assertEqual(bad.installed()["apps"], [])
        manager.data_file.write_text(
            json.dumps(
                {
                    "installed": {
                        "a": "not-a-dict",
                        "b": {"id": "b", "kind": "docker", "name": "B"},
                        "c": {"id": "c", "kind": "docker", "name": "C", "removed": True},
                    },
                    "custom": [
                        "x",
                        {"id": "custom-11112222", "kind": "docker", "name": "C", "image": "x:1"},
                        {"name": "no-id"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        mixed = self.make_manager()
        self.assertEqual(
            [c["id"] for c in mixed.catalog()["custom"]], ["custom-11112222"]
        )
        # removed=True 的记录被过滤
        self.assertEqual([a["id"] for a in mixed.installed()["apps"]], ["b"])

    def test_catalog_shape_and_enrichment(self):
        backend = FakeBackend(
            os_name="windows",
            admin=True,
            docker={"installed": True, "version": "27.1.0", "running": True},
        )
        manager = self.make_manager(backend)
        catalog = manager.catalog()
        self.assertEqual(
            set(catalog.keys()),
            {
                "docker",
                "native",
                "custom",
                "apps_root",
                "docker_status",
                "native_available",
                "native_reason",
            },
        )
        self.assertEqual(catalog["apps_root"], self.root)
        self.assertEqual(
            catalog["docker_status"],
            {"installed": True, "version": "27.1.0", "running": True},
        )
        self.assertFalse(catalog["native_available"])
        self.assertEqual(catalog["native_reason"], "unsupported")
        self.assertEqual(len(catalog["docker"]), 16)
        self.assertEqual(len(catalog["native"]), 7)
        self.assertEqual(catalog["custom"], [])
        kuma = next(t for t in catalog["docker"] if t["id"] == "uptime-kuma")
        self.assertEqual(
            kuma["volumes"],
            [
                {
                    "name": "data",
                    "container": "/app/data",
                    "default_host": os.path.join(self.root, "uptime-kuma", "data"),
                }
            ],
        )
        # 目录返回副本：修改不影响常量
        kuma["image"] = "mutated"
        self.assertEqual(find_template("uptime-kuma", [])["image"], "louislam/uptime-kuma:1")
        # 后端异常/缺失 docker_status → 降级
        weird = self.make_manager(object())
        self.assertEqual(
            weird.catalog()["docker_status"],
            {"installed": False, "version": "", "running": False},
        )
        raising = self.make_manager(FakeBackend(docker=OpsError("boom")))
        self.assertEqual(
            raising.catalog()["docker_status"],
            {"installed": False, "version": "", "running": False},
        )


# ---------------------------------------------------------------------------
# Docker 安装（mock _run / backend）
# ---------------------------------------------------------------------------


class DockerInstallTests(AppStoreTestBase):
    def test_docker_install_success_mocked(self):
        backend = FakeBackend(containers=[])
        manager = self.make_manager(backend)
        params = {"ports": {"web": 13001}, "volumes": {"data": "/srv/kuma"}}
        result, task, calls = self.install_docker_mocked(manager, "uptime-kuma", params)
        self.assertEqual(result, {"task_id": "uptime-kuma"})
        self.assertEqual(task["state"], "done", task)
        self.assertIsNone(task["error"])
        self.assertEqual(set(task.keys()), {"id", "state", "log", "error"})
        self.assertEqual(task["id"], "uptime-kuma")
        self.assertIsInstance(task["log"], list)
        self.assertTrue(any("pull" in line for line in task["log"]), task["log"])
        self.assertTrue(len(task["log"]) <= 200)

        # 两次 _run：pull → run，argv 精确
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], ["docker", "pull", "louislam/uptime-kuma:1"])
        kuma = find_template("uptime-kuma", [])
        expected_run = build_docker_run_args(
            "docker", kuma, resolve_install_params(kuma, params, self.root)
        )
        self.assertEqual(
            calls[1][0],
            [
                "docker",
                "run",
                "-d",
                "--name",
                "ayane-app-uptime-kuma",
                "--label",
                "ayane.app.managed=1",
                "--label",
                "ayane.app.id=uptime-kuma",
                "--restart",
                "unless-stopped",
                "-p",
                "13001:3001",
                "-v",
                "/srv/kuma:/app/data",
                "louislam/uptime-kuma:1",
            ],
        )
        self.assertEqual(calls[1][0], expected_run)

        # installed() 探测状态 → running（安装完成后容器才存在）
        backend._containers = [{"name": "ayane-app-uptime-kuma", "state": "running"}]
        inst = manager.installed()
        self.assertEqual(list(inst.keys()), ["apps"])
        apps = inst["apps"]
        self.assertEqual(len(apps), 1)
        app = apps[0]
        for key in (
            "id",
            "template_id",
            "kind",
            "name",
            "state",
            "installed_at",
            "ports",
            "web",
            "container",
            "template",
        ):
            self.assertIn(key, app)
        self.assertEqual(app["id"], "uptime-kuma")
        self.assertEqual(app["template_id"], "uptime-kuma")
        self.assertEqual(app["kind"], "docker")
        self.assertEqual(app["name"], "Uptime Kuma")
        self.assertEqual(app["state"], "running")
        self.assertEqual(app["container"], "ayane-app-uptime-kuma")
        self.assertEqual(app["ports"], [{"host": 13001, "container": 3001}])
        self.assertEqual(app["web"], {"port": 13001, "path": "/"})
        self.assertIsInstance(app["installed_at"], str)
        self.assertTrue(re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", app["installed_at"]))
        self.assertEqual(app["template"]["id"], "uptime-kuma")

        # apps.json 已写
        raw = json.loads(manager.data_file.read_text(encoding="utf-8"))
        self.assertIn("uptime-kuma", raw["installed"])
        rec = raw["installed"]["uptime-kuma"]
        self.assertEqual(rec["kind"], "docker")
        self.assertEqual(rec["container"], "ayane-app-uptime-kuma")
        self.assertEqual(rec["ports"], [{"host": 13001, "container": 3001}])
        self.assertEqual(
            rec["volumes"], [{"host": "/srv/kuma", "container": "/app/data"}]
        )
        self.assertEqual(rec["web"], {"port": 13001, "path": "/"})

        # 状态映射：exited → stopped；容器缺失 → stopped；docker_containers 抛错 → unknown
        backend._containers = [{"name": "ayane-app-uptime-kuma", "state": "exited"}]
        self.assertEqual(manager.installed()["apps"][0]["state"], "stopped")
        backend._containers = [{"name": "other", "state": "running"}]
        self.assertEqual(manager.installed()["apps"][0]["state"], "stopped")
        backend._containers = [{"name": "/ayane-app-uptime-kuma", "state": "running"}]
        self.assertEqual(manager.installed()["apps"][0]["state"], "running")
        backend._containers = Unsupported("docker missing")
        self.assertEqual(manager.installed()["apps"][0]["state"], "unknown")

        # 新管理器读取持久化记录
        fresh_backend = FakeBackend(
            containers=[{"name": "ayane-app-uptime-kuma", "state": "running"}]
        )
        fresh = self.make_manager(fresh_backend)
        self.assertEqual(fresh.installed()["apps"][0]["id"], "uptime-kuma")

    def test_docker_install_pull_failure(self):
        backend = FakeBackend(containers=[])
        manager = self.make_manager(backend)
        calls: list = []
        runner = self.make_run(calls, pull=OpsError("pull failed: manifest unknown"))
        with mock.patch.object(manager, "_run", side_effect=runner):
            manager.install("it-tools")
            task = manager.wait_task("it-tools", timeout=5)
        self.assertEqual(task["state"], "error")
        self.assertIn("pull failed", task["error"])
        self.assertTrue(any("manifest unknown" in line for line in task["log"]), task["log"])
        # 未执行 run / rm，未写 installed
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0][:2], ["docker", "pull"])
        self.assertEqual(manager.installed()["apps"], [])
        self.assertFalse(manager.data_file.exists())

        # 失败后允许重新安装（不被残留任务/记录阻塞）
        calls2: list = []
        success = self.make_run(calls2, pull="ok", run="cid999\n")
        with mock.patch.object(manager, "_run", side_effect=success):
            manager.install("it-tools")
            task2 = manager.wait_task("it-tools", timeout=5)
        self.assertEqual(task2["state"], "done", task2)
        self.assertEqual(len(manager.installed()["apps"]), 1)

    def test_docker_install_run_failure_cleans_up(self):
        backend = FakeBackend(containers=[])
        manager = self.make_manager(backend)
        calls: list = []
        runner = self.make_run(calls, pull="pulled", run=OpsError("port is already allocated"))
        with mock.patch.object(manager, "_run", side_effect=runner):
            manager.install("nginx", {"ports": {"http": 18080}})
            task = manager.wait_task("nginx", timeout=5)
        self.assertEqual(task["state"], "error")
        self.assertIn("port is already allocated", task["error"])
        verbs = [c[0][1] for c in calls]
        self.assertEqual(verbs, ["pull", "run", "rm"])
        self.assertEqual(calls[2][0], ["docker", "rm", "-f", "ayane-app-nginx"])
        self.assertEqual(manager.installed()["apps"], [])
        # 清理失败不应掩盖原始错误
        calls2: list = []

        def fail_extra(argv, env):
            if len(argv) > 1 and argv[1] == "rm":
                raise OpsError("rm failed")
            return False, None

        runner2 = self.make_run(
            calls2, pull="pulled", run=OpsError("run boom"), extra=fail_extra
        )
        with mock.patch.object(manager, "_run", side_effect=runner2):
            manager.install("nginx")
            task2 = manager.wait_task("nginx", timeout=5)
        self.assertEqual(task2["state"], "error")
        self.assertIn("run boom", task2["error"])
        self.assertTrue(any("cleanup failed" in line for line in task2["log"]), task2["log"])
        self.assertEqual(manager.installed()["apps"], [])

    def test_docker_install_existing_container_conflict(self):
        # 同名容器已存在（如 apps.json 丢失后的残留）→ 快速失败 Exists，不 pull/run/rm
        backend = FakeBackend(
            containers=[{"name": "ayane-app-redis", "state": "exited"}]
        )
        manager = self.make_manager(backend)
        with mock.patch.object(manager, "_run") as run:
            with self.assertRaises(Exists) as ctx:
                manager.install("redis")
            run.assert_not_called()
        self.assertEqual(getattr(ctx.exception, "code", ""), "err.exists")
        self.assertEqual(manager._tasks, {})
        self.assertEqual(manager.installed()["apps"], [])
        # 冲突消失后允许安装
        backend._containers = [{"name": "other", "state": "running"}]
        _, task, _calls = self.install_docker_mocked(manager, "redis")
        self.assertEqual(task["state"], "done", task)

    def test_docker_run_name_conflict_does_not_cleanup_preexisting(self):
        # docker run 因容器名冲突失败：容器是先前存在的，绝不执行 rm -f
        manager = self.make_manager(FakeBackend(containers=[]))
        calls: list = []
        runner = self.make_run(
            calls,
            pull="pulled",
            run=OpsError(
                'Conflict. The container name "/ayane-app-nginx" is already in use by container "abc"'
            ),
        )
        with mock.patch.object(manager, "_run", side_effect=runner):
            manager.install("nginx")
            task = manager.wait_task("nginx", timeout=5)
        self.assertEqual(task["state"], "error")
        self.assertIn("already in use", task["error"])
        self.assertEqual([c[0][1] for c in calls], ["pull", "run"])
        self.assertFalse(any("cleanup failed" in line for line in task["log"]), task["log"])
        self.assertEqual(manager.installed()["apps"], [])

    def test_docker_run_failure_cleanup_tolerates_missing_container(self):
        # run 失败后清理时容器本就不存在（No such container）：不记 cleanup failed 噪声
        manager = self.make_manager(FakeBackend(containers=[]))
        calls: list = []

        def extra(argv, env):
            if len(argv) > 1 and argv[1] == "rm":
                raise OpsError("Error: No such container: ayane-app-nginx")
            return False, None

        runner = self.make_run(
            calls, pull="pulled", run=OpsError("port is already allocated"), extra=extra
        )
        with mock.patch.object(manager, "_run", side_effect=runner):
            manager.install("nginx", {"ports": {"http": 18080}})
            task = manager.wait_task("nginx", timeout=5)
        self.assertEqual(task["state"], "error")
        self.assertEqual([c[0][1] for c in calls], ["pull", "run", "rm"])
        self.assertFalse(any("cleanup failed" in line for line in task["log"]), task["log"])
        self.assertEqual(manager.installed()["apps"], [])

    def test_docker_install_duplicate_conflict(self):
        backend = FakeBackend(containers=[])
        manager = self.make_manager(backend)
        self.install_docker_mocked(manager, "redis")
        with self.assertRaises(Exists) as ctx:
            manager.install("redis")
        self.assertEqual(getattr(ctx.exception, "code", ""), "err.exists")
        self.assertEqual(int(getattr(ctx.exception, "status", 409)), 409)

        # 未知模板
        with self.assertRaises(NotFound):
            manager.install("does-not-exist")
        with self.assertRaises(NotFound):
            manager.install(None)  # type: ignore[arg-type]

        # 并发：安装进行中再次安装 → err.exists
        gate = threading.Event()
        started = threading.Event()

        def blocking_run(argv, timeout=None, env=None, check=True):
            if len(argv) > 1 and argv[1] == "pull":
                started.set()
                gate.wait(5)
                return (0, "pulled")
            return (0, "cid000")

        with mock.patch.object(manager, "_run", side_effect=blocking_run):
            manager.install("memos")
            self.assertTrue(started.wait(2))
            with self.assertRaises(Exists):
                manager.install("memos")
            gate.set()
            task = manager.wait_task("memos", timeout=5)
        self.assertEqual(task["state"], "done", task)
        self.assertEqual(len(manager.installed()["apps"]), 2)

    def test_docker_install_preconditions(self):
        # Docker 未安装 → Unsupported
        not_installed = FakeBackend(
            docker={"installed": False, "version": "", "running": False}
        )
        manager = self.make_manager(not_installed)
        with mock.patch.object(manager, "_run") as run:
            with self.assertRaises(Unsupported):
                manager.install("redis")
            run.assert_not_called()
        # 已安装但守护进程未运行 → OpsError
        stopped = FakeBackend(
            docker={"installed": True, "version": "27.0.1", "running": False}
        )
        manager2 = self.make_manager(stopped)
        with mock.patch.object(manager2, "_run") as run:
            with self.assertRaises(OpsError):
                manager2.install("redis")
            run.assert_not_called()
        # 参数非法在启动线程前同步抛出
        ok = self.make_manager(FakeBackend())
        with mock.patch.object(ok, "_run") as run:
            with self.assertRaises(InvalidArg):
                ok.install("uptime-kuma", {"ports": {"web": 0}})
            run.assert_not_called()
            self.assertEqual(ok._tasks, {})

    def test_custom_install_uses_fixed_params(self):
        backend = FakeBackend(containers=[])
        manager = self.make_manager(backend)
        tpl = manager.create_custom(
            {
                "name": "Custom Web",
                "image": "nginx:alpine",
                "ports": [{"host": 18081, "container": 80}],
                "volumes": [{"container": "/data"}],
                "env": {"FOO": "bar"},
            }
        )
        _, task, calls = self.install_docker_mocked(manager, tpl["id"])
        self.assertEqual(task["state"], "done", task)
        backend._containers = [{"name": f"ayane-app-{tpl['id']}", "state": "running"}]
        run_argv = calls[1][0]
        self.assertEqual(run_argv[:5], ["docker", "run", "-d", "--name", f"ayane-app-{tpl['id']}"])
        self.assertIn("-e", run_argv)
        self.assertIn("FOO=bar", run_argv)
        self.assertIn("18081:80", run_argv)
        self.assertIn(
            os.path.join(self.root, tpl["id"], "vol0") + ":/data", run_argv
        )
        app = manager.installed()["apps"][0]
        self.assertEqual(app["kind"], "docker")
        self.assertEqual(app["state"], "running")
        self.assertEqual(app["ports"], [{"host": 18081, "container": 80}])
        self.assertEqual(app["web"], {"port": 18081, "path": "/"})
        self.assertTrue(app["template"]["custom"])

    def test_task_tracking_and_retention(self):
        manager = self.make_manager(FakeBackend(containers=[]))
        with self.assertRaises(NotFound):
            manager.task("no-such-task")
        with self.assertRaises(NotFound):
            manager.task(None)  # type: ignore[arg-type]

        # 日志最多保留 200 行
        huge = "\n".join(f"line {i}" for i in range(500))
        calls: list = []
        runner = self.make_run(calls, pull=huge, run="cid1")
        with mock.patch.object(manager, "_run", side_effect=runner):
            manager.install("it-tools")
            task = manager.wait_task("it-tools", timeout=5)
        self.assertEqual(task["state"], "done")
        self.assertLessEqual(len(task["log"]), 200)
        self.assertEqual(len(task["log"]), 200)
        self.assertIn("line 499", task["log"])
        self.assertNotIn("line 0", task["log"])

        # 完成的任务保留约 10 分钟：超过 TTL 后被清理
        manager._tasks["it-tools"]["_finished_at"] = time.monotonic() - 601
        with self.assertRaises(NotFound):
            manager.task("it-tools")
        self.assertNotIn("it-tools", manager._tasks)


# ---------------------------------------------------------------------------
# Docker 卸载 / 动作 / 日志
# ---------------------------------------------------------------------------


class DockerOperationsTests(AppStoreTestBase):
    def test_uninstall_remove_data_scoped(self):
        backend = FakeBackend(containers=[])
        manager = self.make_manager(backend)
        self.install_docker_mocked(manager, "uptime-kuma")

        # 准备数据目录
        app_dir = Path(self.root) / "uptime-kuma"
        data_file = app_dir / "data" / "file.txt"
        data_file.parent.mkdir(parents=True, exist_ok=True)
        data_file.write_text("x", encoding="utf-8")
        other_dir = Path(self.root) / "other"
        other_dir.mkdir(parents=True, exist_ok=True)
        (other_dir / "keep.txt").write_text("k", encoding="utf-8")
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("k", encoding="utf-8")

        # remove_data=False：保留数据目录，调用 docker rm -f
        calls: list = []
        runner = self.make_run(calls, extra=lambda argv, env: (True, (0, "")))
        with mock.patch.object(manager, "_run", side_effect=runner):
            manager.uninstall("uptime-kuma", remove_data=False)
        self.assertEqual(calls, [(["docker", "rm", "-f", "ayane-app-uptime-kuma"], None)])
        self.assertTrue(app_dir.exists())
        self.assertEqual(manager.installed()["apps"], [])
        self.assertEqual(
            json.loads(manager.data_file.read_text(encoding="utf-8"))["installed"], {}
        )

        # remove_data=True：只删除 <apps_root>/<id> 子树
        self.install_docker_mocked(manager, "uptime-kuma")
        calls2: list = []
        runner2 = self.make_run(calls2, extra=lambda argv, env: (True, (0, "")))
        with mock.patch.object(manager, "_run", side_effect=runner2):
            manager.uninstall("uptime-kuma", remove_data=True)
        self.assertFalse(app_dir.exists())
        self.assertTrue(other_dir.exists())
        self.assertTrue(outside.exists())
        self.assertTrue((outside / "keep.txt").exists())
        self.assertTrue(Path(self.root).exists())

        # 外部卷路径（不在 <root>/<id> 下）即使用 remove_data=True 也不删除
        self.install_docker_mocked(manager, "uptime-kuma", {"volumes": {"data": str(outside)}})
        with mock.patch.object(manager, "_run", side_effect=self.make_run([], extra=lambda a, e: (True, (0, "")))):
            manager.uninstall("uptime-kuma", remove_data=True)
        self.assertTrue(outside.exists())
        self.assertTrue((outside / "keep.txt").exists())

        # 未知 id → NotFound；未安装（重复卸载）→ NotFound
        with mock.patch.object(manager, "_run") as run:
            with self.assertRaises(NotFound):
                manager.uninstall("uptime-kuma")
            run.assert_not_called()
        # 参数类型
        self.install_docker_mocked(manager, "redis")
        with self.assertRaises(InvalidArg):
            manager.uninstall("redis", remove_data="yes")  # type: ignore[arg-type]
        with self.assertRaises(InvalidArg):
            manager.uninstall("redis", purge=1)  # type: ignore[arg-type]

    def test_uninstall_tolerates_missing_container(self):
        manager = self.make_manager(FakeBackend(containers=[]))
        self.install_docker_mocked(manager, "redis")

        def missing(argv, timeout=None, env=None, check=True):
            raise OpsError("Error: No such container: ayane-app-redis")

        with mock.patch.object(manager, "_run", side_effect=missing):
            manager.uninstall("redis")
        self.assertEqual(manager.installed()["apps"], [])
        # 其它错误仍抛出
        self.install_docker_mocked(manager, "redis")

        def fail(argv, timeout=None, env=None, check=True):
            raise OpsError("permission denied")

        with mock.patch.object(manager, "_run", side_effect=fail):
            with self.assertRaises(OpsError):
                manager.uninstall("redis")
        self.assertEqual(len(manager.installed()["apps"]), 1)

    def test_uninstall_remove_data_refuses_symlink(self):
        manager = self.make_manager(FakeBackend(containers=[]))
        self.install_docker_mocked(manager, "redis")
        outside = self.tmp / "outside-linked"
        outside.mkdir()
        keep = outside / "keep.txt"
        keep.write_text("k", encoding="utf-8")
        link = Path(self.root) / "redis"
        try:
            os.symlink(str(outside), str(link), target_is_directory=True)
        except (OSError, NotImplementedError) as exc:  # pragma: no cover - 权限受限平台
            self.skipTest(f"symlink not supported: {exc}")
        calls: list = []
        with mock.patch.object(
            manager, "_run", side_effect=self.make_run(calls, extra=lambda a, e: (True, (0, "")))
        ):
            with self.assertRaises(InvalidArg):
                manager.uninstall("redis", remove_data=True)
        self.assertTrue(link.is_symlink())
        self.assertTrue(keep.exists())
        # 记录保留（卸载未完成）
        self.assertEqual([a["id"] for a in manager.installed()["apps"]], ["redis"])

    def test_docker_action_and_logs_mocked(self):
        backend = FakeBackend(containers=[])
        manager = self.make_manager(backend)
        self.install_docker_mocked(manager, "uptime-kuma")
        backend._containers = [{"name": "ayane-app-uptime-kuma", "state": "running"}]
        calls: list = []
        runner = self.make_run(calls, extra=lambda argv, env: (True, (0, "")))
        with mock.patch.object(manager, "_run", side_effect=runner):
            for action in ("start", "stop", "restart"):
                manager.action("uptime-kuma", action)
        self.assertEqual(
            [c[0] for c in calls],
            [
                ["docker", "start", "ayane-app-uptime-kuma"],
                ["docker", "stop", "ayane-app-uptime-kuma"],
                ["docker", "restart", "ayane-app-uptime-kuma"],
            ],
        )
        # 非法 action
        with mock.patch.object(manager, "_run") as run:
            for bad in ("rm", "bogus", "START", "", None, 1):
                with self.assertRaises(InvalidArg, msg=repr(bad)):
                    manager.action("uptime-kuma", bad)
            run.assert_not_called()
        # 未知/未安装 id
        with self.assertRaises(NotFound):
            manager.action("nope", "start")

        # 日志
        calls2: list = []
        runner2 = self.make_run(
            calls2, extra=lambda argv, env: (True, (0, "line1\nline2\nline3\n"))
        )
        with mock.patch.object(manager, "_run", side_effect=runner2):
            res = manager.logs("uptime-kuma", tail=50)
        self.assertEqual(res, {"id": "uptime-kuma", "lines": ["line1", "line2", "line3"]})
        self.assertEqual(
            calls2[0][0],
            ["docker", "logs", "--tail", "50", "ayane-app-uptime-kuma"],
        )
        # 默认 tail / 夹取
        for raw_tail, expected in ((None, "200"), (0, "1"), (-5, "1"), (5000, "2000"), ("abc", "200"), (True, "200")):
            calls3: list = []
            r3 = self.make_run(calls3, extra=lambda argv, env: (True, (0, "")))
            with mock.patch.object(manager, "_run", side_effect=r3):
                res = manager.logs("uptime-kuma", tail=raw_tail)
            self.assertEqual(res["lines"], [])
            self.assertEqual(calls3[0][0][:4], ["docker", "logs", "--tail", expected], raw_tail)
        with self.assertRaises(NotFound):
            manager.logs("nope")


# ---------------------------------------------------------------------------
# Linux 原生应用（mock apt/systemctl）
# ---------------------------------------------------------------------------


class NativeAppTests(AppStoreTestBase):
    def test_native_platform_gating(self):
        # Windows → unsupported
        windows = self.make_manager(FakeBackend(os_name="windows", admin=True))
        catalog = windows.catalog()
        self.assertFalse(catalog["native_available"])
        self.assertEqual(catalog["native_reason"], "unsupported")
        with mock.patch.object(windows, "_run") as run:
            with self.assertRaises(Unsupported):
                windows.install("native-nginx")
            run.assert_not_called()

        # Linux 非 root → needs_admin
        with fake_which():
            nonroot = self.make_manager(FakeBackend(os_name="linux", admin=False))
            catalog = nonroot.catalog()
            self.assertFalse(catalog["native_available"])
            self.assertEqual(catalog["native_reason"], "needs_admin")
            with mock.patch.object(nonroot, "_run") as run:
                with self.assertRaises(NeedsAdmin):
                    nonroot.install("native-nginx")
                run.assert_not_called()

        # Linux 缺 apt-get → not_installed
        with fake_which(available=("systemctl", "journalctl")):
            no_apt = self.make_manager(FakeBackend(os_name="linux", admin=True))
            catalog = no_apt.catalog()
            self.assertFalse(catalog["native_available"])
            self.assertEqual(catalog["native_reason"], "not_installed")
            with self.assertRaises(Unsupported):
                no_apt.install("native-nginx")

        # Linux 缺 systemctl → not_installed
        with fake_which(available=("apt-get",)):
            no_systemctl = self.make_manager(FakeBackend(os_name="linux", admin=True))
            catalog = no_systemctl.catalog()
            self.assertFalse(catalog["native_available"])
            self.assertEqual(catalog["native_reason"], "not_installed")

        # Linux root + apt-get + systemctl → available
        with fake_which():
            ok = self.make_manager(FakeBackend(os_name="linux", admin=True))
            catalog = ok.catalog()
            self.assertTrue(catalog["native_available"])
            self.assertIsNone(catalog["native_reason"])
            # Docker 应用不受 native 影响
            self.assertTrue(catalog["docker_status"]["installed"])

    def test_native_install_uninstall_mocked(self):
        backend = FakeBackend(os_name="linux", admin=True)
        with fake_which():
            manager = self.make_manager(backend)
            calls: list = []
            state = {"active": "active\n"}

            def runner(argv, timeout=None, env=None, check=True):
                calls.append((list(argv), env))
                if argv[0] == "apt-get" and argv[1] == "update":
                    raise OpsError("update failed (ignored)")
                if argv[0] == "apt-get" and argv[1] == "install":
                    return (0, "Setting up memcached (1.6.24)\n")
                if argv[0] == "systemctl" and argv[1] == "is-active":
                    return (0 if state["active"] == "active\n" else 3, state["active"])
                if argv[0] == "systemctl":
                    return (0, "")
                if argv[0] == "apt-get" and argv[1] == "remove":
                    return (0, "Removing memcached\n")
                if argv[0] == "journalctl":
                    return (0, "log line 1\nlog line 2\n")
                return (0, "")

            with mock.patch.object(manager, "_run", side_effect=runner):
                # 安装
                self.assertEqual(manager.install("native-memcached"), {"task_id": "native-memcached"})
                task = manager.wait_task("native-memcached", timeout=5)
                self.assertEqual(task["state"], "done", task)
                self.assertIsNone(task["error"])
                install_call = [c for c in calls if c[0][:2] == ["apt-get", "install"]][0]
                self.assertEqual(
                    install_call[0],
                    ["apt-get", "install", "-y", "--no-install-recommends", "memcached"],
                )
                self.assertEqual(install_call[1], {"DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_SUSPEND": "1"})
                enable_call = [c for c in calls if c[0][:3] == ["systemctl", "enable", "--now"]][0]
                self.assertEqual(enable_call[0], ["systemctl", "enable", "--now", "memcached"])
                update_calls = [c for c in calls if c[0][:2] == ["apt-get", "update"]]
                self.assertEqual(update_calls[0][0], ["apt-get", "update", "-qq"])
                # update 失败被忽略，日志有记录
                self.assertTrue(
                    any("apt-get update failed" in line for line in task["log"]), task["log"]
                )
                self.assertTrue(any("Setting up memcached" in line for line in task["log"]))

                # 记录写入 + 状态探测 active → running
                app = manager.installed()["apps"][0]
                self.assertEqual(app["id"], "native-memcached")
                self.assertEqual(app["kind"], "native")
                self.assertEqual(app["name"], "Memcached")
                self.assertEqual(app["state"], "running")
                self.assertEqual(app["service"], "memcached")
                self.assertEqual(app["packages"], ["memcached"])
                self.assertEqual(app["ports"], [{"host": 11211, "container": 11211}])
                self.assertIsNone(app["web"])
                self.assertNotIn("container", app)
                raw = json.loads(manager.data_file.read_text(encoding="utf-8"))
                self.assertIn("native-memcached", raw["installed"])
                self.assertEqual(raw["installed"]["native-memcached"]["service"], "memcached")

                # 状态探测 inactive → stopped
                state["active"] = "inactive\n"
                self.assertEqual(manager.installed()["apps"][0]["state"], "stopped")
                probe = [c for c in calls if c[0][:2] == ["systemctl", "is-active"]][-1]
                self.assertEqual(probe[0], ["systemctl", "is-active", "memcached"])
                state["active"] = "active\n"

                # 动作
                for action in ("start", "stop", "restart"):
                    manager.action("native-memcached", action)
                action_calls = [
                    c[0] for c in calls
                    if c[0][0] == "systemctl" and c[0][1] in ("start", "stop", "restart")
                    and c[0][-1] == "memcached"
                ]
                self.assertEqual(
                    action_calls,
                    [
                        ["systemctl", "start", "memcached"],
                        ["systemctl", "stop", "memcached"],
                        ["systemctl", "restart", "memcached"],
                    ],
                )
                with self.assertRaises(InvalidArg):
                    manager.action("native-memcached", "rm")

                # 日志
                res = manager.logs("native-memcached", 100)
                self.assertEqual(res, {"id": "native-memcached", "lines": ["log line 1", "log line 2"]})
                log_call = [c for c in calls if c[0][0] == "journalctl"][-1]
                self.assertEqual(
                    log_call[0],
                    ["journalctl", "-u", "memcached", "-n", "100", "--no-pager", "-o", "short-iso"],
                )

                # 卸载（不 purge）
                manager.uninstall("native-memcached")
                disable = [c[0] for c in calls if c[0][:2] == ["systemctl", "disable"]][-1]
                self.assertEqual(disable, ["systemctl", "disable", "--now", "memcached"])
                remove_call = [c for c in calls if c[0][:2] == ["apt-get", "remove"]][-1]
                self.assertEqual(remove_call[0], ["apt-get", "remove", "-y", "memcached"])
                self.assertEqual(remove_call[1], {"DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_SUSPEND": "1"})
                self.assertEqual(manager.installed()["apps"], [])

                # 重装 + purge 卸载
                manager.install("native-memcached")
                self.assertEqual(manager.wait_task("native-memcached", timeout=5)["state"], "done")
                manager.uninstall("native-memcached", purge=True)
                remove_call = [c for c in calls if c[0][:2] == ["apt-get", "remove"]][-1]
                self.assertEqual(remove_call[0], ["apt-get", "remove", "-y", "--purge", "memcached"])
                self.assertEqual(manager.installed()["apps"], [])

                # nginx 带 web 记录
                manager.install("native-nginx")
                self.assertEqual(manager.wait_task("native-nginx", timeout=5)["state"], "done")
                nginx_app = manager.installed()["apps"][0]
                self.assertEqual(nginx_app["web"], {"port": 80, "path": "/"})
                self.assertEqual(nginx_app["ports"], [{"host": 80, "container": 80}])
                # journalctl 失败/disable 失败不应阻断 uninstall
                def runner_fail_disable(argv, timeout=None, env=None, check=True):
                    calls.append((list(argv), env))
                    if argv[0] == "systemctl":
                        raise OpsError("disable failed")
                    return (0, "")
                with mock.patch.object(manager, "_run", side_effect=runner_fail_disable):
                    manager.uninstall("native-nginx")
                self.assertEqual(manager.installed()["apps"], [])

    def test_native_record_targets_and_params_validated(self):
        backend = FakeBackend(os_name="linux", admin=True)
        with fake_which():
            manager = self.make_manager(backend)
            base = {
                "id": "native-memcached",
                "kind": "native",
                "template_id": "native-memcached",
                "name": "Memcached",
                "installed_at": "2027-01-01T00:00:00Z",
                "service": "memcached",
                "packages": ["memcached"],
                "ports": [],
                "web": None,
                "volumes": [],
                "removed": False,
            }
            # 服务名 / 包名被篡改（选项注入）→ 拒绝且不调用任何命令
            for svc, pkgs, svc_bad in (
                ("-rf", ["memcached"], True),
                ("memcached --now", ["memcached"], True),
                ("bad/svc", ["memcached"], True),
                ("memcached\n", ["memcached"], True),
                ("memcached", ["--purge"], False),
                ("memcached", ["-y"], False),
                ("memcached", ["a b"], False),
                ("memcached", [], False),
            ):
                manager._installed["native-memcached"] = dict(
                    base, service=svc, packages=pkgs
                )
                with mock.patch.object(manager, "_run", return_value=(0, "")) as run:
                    if svc_bad:
                        with self.assertRaises(InvalidArg, msg=(svc, pkgs)):
                            manager.action("native-memcached", "start")
                        with self.assertRaises(InvalidArg, msg=(svc, pkgs)):
                            manager.logs("native-memcached")
                        run.assert_not_called()
                    with self.assertRaises(InvalidArg, msg=(svc, pkgs)):
                        manager.uninstall("native-memcached")
            # 重新验证：非法服务名时 action/logs/uninstall 均不调用 _run
            manager._installed["native-memcached"] = dict(base, service="-rf")
            with mock.patch.object(manager, "_run") as run:
                for call in (
                    lambda: manager.action("native-memcached", "start"),
                    lambda: manager.logs("native-memcached"),
                    lambda: manager.uninstall("native-memcached"),
                ):
                    with self.assertRaises(InvalidArg):
                        call()
                run.assert_not_called()
            # 非法包名时 uninstall 在发出任何命令前失败（systemctl disable 也不调用）
            manager._installed["native-memcached"] = dict(base, packages=["--purge"])
            with mock.patch.object(manager, "_run") as run:
                with self.assertRaises(InvalidArg):
                    manager.uninstall("native-memcached")
                run.assert_not_called()
            # native 不接受非空 params
            with mock.patch.object(manager, "_run") as run:
                with self.assertRaises(InvalidArg):
                    manager.install("native-fail2ban", {"ports": {"a": 1}})
                run.assert_not_called()
            # 空 dict params 可接受
            manager._installed.clear()

            def runner(argv, timeout=None, env=None, check=True):
                if argv[0] == "systemctl" and argv[1] == "is-active":
                    return (0, "active\n")
                return (0, "")

            with mock.patch.object(manager, "_run", side_effect=runner):
                manager.install("native-fail2ban", {})
                task = manager.wait_task("native-fail2ban", timeout=5)
            self.assertEqual(task["state"], "done", task)

    def test_native_install_failure_no_record(self):
        backend = FakeBackend(os_name="linux", admin=True)
        with fake_which():
            manager = self.make_manager(backend)
            calls: list = []

            def runner(argv, timeout=None, env=None, check=True):
                calls.append(list(argv))
                if argv[:2] == ["apt-get", "update"]:
                    return (0, "")
                if argv[:2] == ["apt-get", "install"]:
                    raise OpsError("E: Unable to locate package nope")
                return (0, "")

            with mock.patch.object(manager, "_run", side_effect=runner):
                manager.install("native-fail2ban")
                task = manager.wait_task("native-fail2ban", timeout=5)
            self.assertEqual(task["state"], "error")
            self.assertIn("Unable to locate package", task["error"])
            # 未执行 systemctl enable，未写记录
            self.assertFalse(any(a[:2] == ["systemctl", "enable"] for a in calls))
            self.assertEqual(manager.installed()["apps"], [])
            self.assertFalse(manager.data_file.exists())

            # 非 root 下 action / uninstall 已安装记录 → NeedsAdmin
            manager2 = self.make_manager(
                FakeBackend(os_name="linux", admin=False)
            )
            manager2._installed["native-memcached"] = {
                "id": "native-memcached",
                "kind": "native",
                "template_id": "native-memcached",
                "name": "Memcached",
                "installed_at": "2027-01-01T00:00:00Z",
                "service": "memcached",
                "packages": ["memcached"],
                "ports": [{"host": 11211, "container": 11211}],
                "web": None,
                "volumes": [],
                "removed": False,
            }
            with mock.patch.object(manager2, "_run") as run:
                with self.assertRaises(NeedsAdmin):
                    manager2.action("native-memcached", "start")
                with self.assertRaises(NeedsAdmin):
                    manager2.uninstall("native-memcached")
                run.assert_not_called()


# ---------------------------------------------------------------------------
# HTTP API（/api/apps/*）
# ---------------------------------------------------------------------------

from tests.test_httpd import HttpTestCase  # noqa: E402


class AppsApiBase(HttpTestCase):
    def setUp(self):
        super().setUp()
        with contextlib.suppress(Exception):
            self.app.sampler.set_interval(30)
        self.manager = self.app.apps_manager
        self.manager_backend = self.app.backend
        self.addCleanup(self._join_manager_threads)

    def _join_manager_threads(self):
        for th in list(getattr(self.manager, "_threads", {}).values()):
            try:
                if th.is_alive():
                    th.join(timeout=5)
            except Exception:  # noqa: BLE001
                pass

    def auth(self):
        cookie, csrf, _ = self.login()
        return cookie, csrf

    def get_json(self, path, cookie):
        return self.request("GET", path, cookie=cookie)

    def post_json(self, path, body, cookie, csrf):
        return self.request("POST", path, json_body=body, cookie=cookie, csrf=csrf)

    def last_audit(self):
        entries = self.app.audit.tail(limit=1)
        self.assertTrue(entries, "audit log is empty")
        return entries[0]

    def patch_docker(self, installed=True, running=True, version="27.1.0", containers=None):
        """patch 后端 docker 状态/容器列表，避免任何真实 docker CLI 调用。"""
        status = {"installed": installed, "version": version, "running": running}
        patches = [
            mock.patch.object(self.app.backend, "docker_status", return_value=status),
            mock.patch.object(
                self.app.backend,
                "docker_containers",
                return_value=list(containers or []),
            ),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)


class AppsApiAuthTests(AppsApiBase):
    ROUTES = (
        ("GET", "/api/apps/catalog", None),
        ("GET", "/api/apps/installed", None),
        ("POST", "/api/apps/install", {"id": "it-tools"}),
        ("GET", "/api/apps/task?id=it-tools", None),
        ("POST", "/api/apps/uninstall", {"id": "it-tools"}),
        ("POST", "/api/apps/action", {"id": "it-tools", "action": "start"}),
        ("GET", "/api/apps/logs?id=it-tools", None),
        ("POST", "/api/apps/custom", {"name": "X", "image": "nginx:alpine"}),
        ("POST", "/api/apps/custom/delete", {"id": "custom-deadbeef"}),
    )

    def test_apps_api_requires_auth(self):
        for method, path, body in self.ROUTES:
            resp = self.request(method, path, json_body=body)
            self.assertEqual(resp.status, 401, (method, path, resp.text))
            payload = resp.json()
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["code"], "err.unauthorized")

    def test_apps_api_csrf_required(self):
        cookie, _csrf, _ = self.login()
        for method, path, body in self.ROUTES:
            if method != "POST":
                continue
            resp = self.request("POST", path, json_body=body, cookie=cookie)
            self.assertEqual(resp.status, 403, (path, resp.text))
            self.assertEqual(resp.json()["code"], "err.csrf")
            resp = self.request(
                "POST", path, json_body=body, cookie=cookie, csrf="wrong-token"
            )
            self.assertEqual(resp.status, 403, (path, resp.text))
            self.assertEqual(resp.json()["code"], "err.csrf")
        # 未创建自定义模板、未产生安装任务/记录
        self.assertEqual(
            [e for e in self.app.audit.tail(limit=50) if e["action"].startswith("app.")],
            [],
        )
        self.assertEqual(self.manager._custom, [])
        self.assertEqual(self.manager._tasks, {})


class AppsApiReadTests(AppsApiBase):
    def test_catalog_and_installed_routes(self):
        cookie, _csrf = self.auth()
        with mock.patch.object(
            self.app.backend,
            "docker_status",
            return_value={"installed": True, "version": "27.1.0", "running": True},
        ), mock.patch.object(self.app.backend, "docker_containers") as containers:
            resp = self.get_json("/api/apps/catalog", cookie)
            self.assertEqual(resp.status, 200, resp.text)
            payload = resp.json()
            self.assertTrue(payload["ok"])
            data = payload["data"]
            self.assertEqual(
                set(data.keys()),
                {
                    "docker",
                    "native",
                    "custom",
                    "apps_root",
                    "docker_status",
                    "native_available",
                    "native_reason",
                },
            )
            self.assertEqual(len(data["docker"]), 16)
            self.assertEqual(len(data["native"]), 7)
            self.assertEqual(data["custom"], [])
            self.assertEqual(
                data["apps_root"], os.path.join(str(self.app.data_dir), "apps")
            )
            self.assertEqual(
                data["docker_status"],
                {"installed": True, "version": "27.1.0", "running": True},
            )
            self.assertIsInstance(data["native_available"], bool)
            if data["native_available"]:
                self.assertIsNone(data["native_reason"])
            else:
                self.assertIn(
                    data["native_reason"],
                    ("unsupported", "not_installed", "needs_admin"),
                )
            kuma = next(t for t in data["docker"] if t["id"] == "uptime-kuma")
            self.assertEqual(
                kuma["volumes"][0]["default_host"],
                os.path.join(data["apps_root"], "uptime-kuma", "data"),
            )
            self.assertEqual(kuma["desc"]["en"][:5], "Self-")
            # 空已安装列表不触发 docker ps
            resp2 = self.get_json("/api/apps/installed", cookie)
            self.assertEqual(resp2.status, 200, resp2.text)
            self.assertEqual(resp2.json(), {"ok": True, "data": {"apps": []}})
            containers.assert_not_called()
        # 后端 docker_status 异常时 catalog 仍 200（降级为默认状态）
        with mock.patch.object(
            self.app.backend, "docker_status", side_effect=RuntimeError("boom")
        ):
            resp = self.get_json("/api/apps/catalog", cookie)
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(
            resp.json()["data"]["docker_status"],
            {"installed": False, "version": "", "running": False},
        )


class AppsApiInstallTests(AppsApiBase):
    def test_install_accept_audits(self):
        cookie, csrf = self.auth()
        with mock.patch.object(
            self.manager, "install", return_value={"task_id": "it-tools"}
        ) as inst:
            resp = self.post_json(
                "/api/apps/install",
                {"id": "it-tools", "params": {"ports": {"web": 18080}}},
                cookie,
                csrf,
            )
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json(), {"ok": True, "data": {"task_id": "it-tools"}})
        self.assertEqual(inst.call_args.args, ("it-tools", {"ports": {"web": 18080}}))
        self.assertIn("on_finish", inst.call_args.kwargs)
        self.assertTrue(callable(inst.call_args.kwargs["on_finish"]))
        entry = self.last_audit()
        self.assertEqual(
            (entry["action"], entry["target"], entry["ok"]), ("app.install", "it-tools", True)
        )
        self.assertEqual(entry["user"], "admin")

    def test_install_invalid_id_audits_failure(self):
        cookie, csrf = self.auth()
        with mock.patch.object(self.manager, "install") as inst:
            for body in ({}, {"id": ""}, {"id": "   "}, {"id": 123}, {"id": None}):
                resp = self.post_json("/api/apps/install", body, cookie, csrf)
                self.assertEqual(resp.status, 400, (body, resp.text))
                self.assertEqual(resp.json()["code"], "err.invalid_arg")
                entry = self.last_audit()
                self.assertEqual(entry["action"], "app.install")
                self.assertFalse(entry["ok"])
            inst.assert_not_called()
        # 管理器 NotFound → 404；审计 target 同样截断（≤300）
        with mock.patch.object(
            self.manager, "install", side_effect=NotFound("unknown app")
        ) as inst2:
            resp = self.post_json(
                "/api/apps/install", {"id": "x" * 400}, cookie, csrf
            )
        self.assertEqual(resp.status, 404, resp.text)
        self.assertEqual(resp.json()["code"], "err.not_found")
        inst2.assert_called_once()
        entry = self.last_audit()
        self.assertEqual(entry["action"], "app.install")
        self.assertFalse(entry["ok"])
        self.assertLessEqual(len(entry["target"]), 300)
        # 非对象 JSON → 400 bad_request（由 ctx.json 抛出）
        resp = self.request(
            "POST", "/api/apps/install", body="[]", cookie=cookie, csrf=csrf,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp.status, 400, resp.text)
        self.assertEqual(resp.json()["code"], "err.bad_request")

    def test_install_async_failure_audits_ok_false(self):
        cookie, csrf = self.auth()
        self.patch_docker(installed=True, running=True)
        with mock.patch.object(
            self.manager, "_run", side_effect=OpsError("pull failed: no space left")
        ):
            resp = self.post_json("/api/apps/install", {"id": "it-tools"}, cookie, csrf)
            self.assertEqual(resp.status, 200, resp.text)
            self.assertEqual(resp.json()["data"], {"task_id": "it-tools"})
            task = self.manager.wait_task("it-tools", timeout=5)
        self.assertEqual(task["state"], "error")
        # 审计：受理 ok=true，任务失败追加 ok=false（按 ok 值选取，避免顺序假设）
        entries = [
            e for e in self.app.audit.tail(limit=10) if e["action"] == "app.install"
        ]
        self.assertEqual(len(entries), 2, entries)
        accepted = next(e for e in entries if e["ok"])
        failure = next(e for e in entries if not e["ok"])
        self.assertEqual(
            (accepted["action"], accepted["target"], accepted["ok"]),
            ("app.install", "it-tools", True),
        )
        self.assertEqual(
            (failure["action"], failure["target"], failure["ok"]),
            ("app.install", "it-tools", False),
        )
        self.assertIn("pull failed", failure["detail"])
        self.assertLessEqual(len(failure["detail"]), 320)
        # 任务接口可见错误与日志；未写 installed
        resp = self.get_json("/api/apps/task?id=it-tools", cookie)
        self.assertEqual(resp.status, 200, resp.text)
        data = resp.json()["data"]
        self.assertEqual(set(data.keys()), {"id", "state", "log", "error"})
        self.assertEqual(data["state"], "error")
        self.assertIn("pull failed", data["error"])
        self.assertTrue(isinstance(data["log"], list) and data["log"])
        with mock.patch.object(self.app.backend, "docker_containers") as containers:
            resp = self.get_json("/api/apps/installed", cookie)
            self.assertEqual(resp.json()["data"], {"apps": []})
            containers.assert_not_called()

    def test_install_duplicate_conflict_and_unsupported(self):
        cookie, csrf = self.auth()
        self.patch_docker(installed=True, running=True)
        calls: list = []

        def runner(argv, timeout=None, env=None, check=True):
            calls.append(list(argv))
            if argv[:2] == ["docker", "pull"]:
                return (0, "pulled\n")
            if argv[:2] == ["docker", "run"]:
                return (0, "cid123\n")
            return (0, "")

        with mock.patch.object(self.manager, "_run", side_effect=runner):
            resp = self.post_json(
                "/api/apps/install", {"id": "it-tools"}, cookie, csrf
            )
            self.assertEqual(resp.status, 200, resp.text)
            self.assertEqual(self.manager.wait_task("it-tools", timeout=5)["state"], "done")
            # 重复安装 → 409 err.exists + 失败审计
            resp = self.post_json(
                "/api/apps/install", {"id": "it-tools"}, cookie, csrf
            )
        self.assertEqual(resp.status, 409, resp.text)
        payload = resp.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "err.exists")
        entry = self.last_audit()
        self.assertEqual(
            (entry["action"], entry["target"], entry["ok"]), ("app.install", "it-tools", False)
        )
        # 已安装列表（通过 API）显示 running
        with mock.patch.object(
            self.app.backend,
            "docker_containers",
            return_value=[{"name": "ayane-app-it-tools", "state": "running"}],
        ):
            resp = self.get_json("/api/apps/installed", cookie)
        self.assertEqual(resp.status, 200, resp.text)
        apps = resp.json()["data"]["apps"]
        self.assertEqual(len(apps), 1)
        self.assertEqual(apps[0]["id"], "it-tools")
        self.assertEqual(apps[0]["state"], "running")
        self.assertEqual(apps[0]["web"], {"port": 8080, "path": "/"})
        self.assertEqual(apps[0]["container"], "ayane-app-it-tools")

        # 参数非法 → 400，不产生任务
        resp = self.post_json(
            "/api/apps/install",
            {"id": "uptime-kuma", "params": {"ports": {"web": 0}}},
            cookie,
            csrf,
        )
        self.assertEqual(resp.status, 400, resp.text)
        self.assertEqual(resp.json()["code"], "err.invalid_arg")
        self.assertNotIn("uptime-kuma", self.manager._tasks)

        # Docker 未安装 → 501 err.unsupported
        with mock.patch.object(
            self.app.backend,
            "docker_status",
            return_value={"installed": False, "version": "", "running": False},
        ):
            resp = self.post_json(
                "/api/apps/install", {"id": "redis"}, cookie, csrf
            )
        self.assertEqual(resp.status, 501, resp.text)
        self.assertEqual(resp.json()["code"], "err.unsupported")
        self.assertFalse(self.last_audit()["ok"])
        self.assertEqual(self.last_audit()["action"], "app.install")


class AppsApiUninstallTests(AppsApiBase):
    def test_uninstall_audit_and_validation(self):
        cookie, csrf = self.auth()
        with mock.patch.object(self.manager, "uninstall") as un:
            resp = self.post_json(
                "/api/apps/uninstall",
                {"id": "uptime-kuma", "remove_data": True},
                cookie,
                csrf,
            )
            self.assertEqual(resp.status, 200, resp.text)
            self.assertEqual(resp.json(), {"ok": True, "data": {}})
            un.assert_called_once_with("uptime-kuma", remove_data=True, purge=False)
            entry = self.last_audit()
            self.assertEqual(
                (entry["action"], entry["target"], entry["ok"]),
                ("app.uninstall", "uptime-kuma", True),
            )
            # purge
            resp = self.post_json(
                "/api/apps/uninstall",
                {"id": "native-memcached", "purge": True},
                cookie,
                csrf,
            )
            self.assertEqual(resp.status, 200, resp.text)
            un.assert_called_with("native-memcached", remove_data=False, purge=True)
            # 非法请求 → 400 + 失败审计
            un.reset_mock()
            for body in (
                {},
                {"id": ""},
                {"id": 123},
                {"id": "x", "remove_data": "yes"},
                {"id": "x", "remove_data": 1},
                {"id": "x", "purge": "no"},
                {"id": "x", "purge": 1},
            ):
                resp = self.post_json("/api/apps/uninstall", body, cookie, csrf)
                self.assertEqual(resp.status, 400, (body, resp.text))
                self.assertEqual(resp.json()["code"], "err.invalid_arg")
                entry = self.last_audit()
                self.assertEqual(entry["action"], "app.uninstall")
                self.assertFalse(entry["ok"])
            un.assert_not_called()
            # 管理器 NotFound → 404
            un.side_effect = NotFound("app is not installed: uptime-kuma")
            resp = self.post_json(
                "/api/apps/uninstall", {"id": "uptime-kuma"}, cookie, csrf
            )
        self.assertEqual(resp.status, 404, resp.text)
        self.assertEqual(resp.json()["code"], "err.not_found")
        entry = self.last_audit()
        self.assertEqual(
            (entry["action"], entry["target"], entry["ok"]),
            ("app.uninstall", "uptime-kuma", False),
        )
        # 真实管理器：未知 id → 404
        with mock.patch.object(self.manager, "_run") as run:
            resp = self.post_json(
                "/api/apps/uninstall", {"id": "does-not-exist"}, cookie, csrf
            )
            run.assert_not_called()
        self.assertEqual(resp.status, 404, resp.text)
        self.assertEqual(resp.json()["code"], "err.not_found")
        self.assertFalse(self.last_audit()["ok"])

    def test_uninstall_real_manager_roundtrip(self):
        cookie, csrf = self.auth()
        self.patch_docker(installed=True, running=True)
        calls: list = []

        def runner(argv, timeout=None, env=None, check=True):
            calls.append(list(argv))
            if argv[:2] == ["docker", "pull"]:
                return (0, "pulled\n")
            if argv[:2] == ["docker", "run"]:
                return (0, "cid1\n")
            return (0, "")

        with mock.patch.object(self.manager, "_run", side_effect=runner):
            resp = self.post_json("/api/apps/install", {"id": "redis"}, cookie, csrf)
            self.assertEqual(resp.status, 200, resp.text)
            self.assertEqual(self.manager.wait_task("redis", timeout=5)["state"], "done")
            resp = self.post_json(
                "/api/apps/uninstall", {"id": "redis", "remove_data": True}, cookie, csrf
            )
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(calls[-1], ["docker", "rm", "-f", "ayane-app-redis"])
        entry = self.last_audit()
        self.assertEqual(
            (entry["action"], entry["target"], entry["ok"]), ("app.uninstall", "redis", True)
        )
        with mock.patch.object(self.app.backend, "docker_containers") as containers:
            resp = self.get_json("/api/apps/installed", cookie)
            self.assertEqual(resp.json()["data"], {"apps": []})
            containers.assert_not_called()


class AppsApiActionTests(AppsApiBase):
    def test_action_audit_validation_and_errors(self):
        cookie, csrf = self.auth()
        with mock.patch.object(self.manager, "action") as act:
            resp = self.post_json(
                "/api/apps/action",
                {"id": "uptime-kuma", "action": "restart"},
                cookie,
                csrf,
            )
            self.assertEqual(resp.status, 200, resp.text)
            self.assertEqual(resp.json(), {"ok": True, "data": {}})
            act.assert_called_once_with("uptime-kuma", "restart")
            entry = self.last_audit()
            self.assertEqual(
                (entry["action"], entry["target"], entry["ok"], entry["detail"]),
                ("app.action", "uptime-kuma", True, "restart"),
            )
            # 非法动作 / 缺失 id → 400，不调用管理器
            act.reset_mock()
            for body in (
                {"id": "uptime-kuma", "action": "rm"},
                {"id": "uptime-kuma", "action": ""},
                {"id": "uptime-kuma", "action": "START"},
                {"id": "uptime-kuma", "action": None},
                {"id": "uptime-kuma"},
                {"action": "start"},
                {"id": "", "action": "start"},
                {"id": 5, "action": "start"},
            ):
                resp = self.post_json("/api/apps/action", body, cookie, csrf)
                self.assertEqual(resp.status, 400, (body, resp.text))
                self.assertEqual(resp.json()["code"], "err.invalid_arg")
                entry = self.last_audit()
                self.assertEqual(entry["action"], "app.action")
                self.assertFalse(entry["ok"])
            act.assert_not_called()
        # 管理器异常映射：InvalidArg 400 / NotFound 404 / Unsupported 501 / NeedsAdmin 403
        for exc, status, code in (
            (InvalidArg("bad"), 400, "err.invalid_arg"),
            (NotFound("missing"), 404, "err.not_found"),
            (Unsupported("nope"), 501, "err.unsupported"),
            (NeedsAdmin("root"), 403, "err.needs_admin"),
            (OpsError("failed"), 500, "err.op_failed"),
        ):
            with mock.patch.object(self.manager, "action", side_effect=exc):
                resp = self.post_json(
                    "/api/apps/action",
                    {"id": "uptime-kuma", "action": "start"},
                    cookie,
                    csrf,
                )
            self.assertEqual(resp.status, status, (exc, resp.text))
            self.assertEqual(resp.json()["code"], code)
            entry = self.last_audit()
            self.assertEqual(
                (entry["action"], entry["target"], entry["ok"], entry["detail"]),
                ("app.action", "uptime-kuma", False, "start"),
            )
        # 真实管理器：未安装 id → 404
        with mock.patch.object(self.manager, "_run") as run:
            resp = self.post_json(
                "/api/apps/action",
                {"id": "uptime-kuma", "action": "start"},
                cookie,
                csrf,
            )
            run.assert_not_called()
        self.assertEqual(resp.status, 404, resp.text)
        self.assertEqual(resp.json()["code"], "err.not_found")
        self.assertFalse(self.last_audit()["ok"])


class AppsApiTaskLogsTests(AppsApiBase):
    def test_task_and_logs_routes(self):
        cookie, _csrf = self.auth()
        # task 参数 / 未知任务
        resp = self.get_json("/api/apps/task", cookie)
        self.assertEqual(resp.status, 400, resp.text)
        self.assertEqual(resp.json()["code"], "err.invalid_arg")
        resp = self.get_json("/api/apps/task?id=nope", cookie)
        self.assertEqual(resp.status, 404, resp.text)
        self.assertEqual(resp.json()["code"], "err.not_found")
        resp = self.get_json("/api/apps/logs", cookie)
        self.assertEqual(resp.status, 400, resp.text)
        resp = self.get_json("/api/apps/logs?id=nope", cookie)
        self.assertEqual(resp.status, 404, resp.text)
        self.assertEqual(resp.json()["code"], "err.not_found")

        # 真实管理器：安装 → 轮询 task → logs
        cookie, csrf, _ = self.login()
        self.patch_docker(installed=True, running=True)
        calls: list = []

        def runner(argv, timeout=None, env=None, check=True):
            calls.append(list(argv))
            if argv[:2] == ["docker", "pull"]:
                return (0, "pulled\n")
            if argv[:2] == ["docker", "run"]:
                return (0, "cid123\n")
            if argv[:2] == ["docker", "logs"]:
                return (0, "line one\nline two\n")
            return (0, "")

        with mock.patch.object(self.manager, "_run", side_effect=runner):
            resp = self.post_json("/api/apps/install", {"id": "it-tools"}, cookie, csrf)
            self.assertEqual(resp.status, 200, resp.text)
            self.assertEqual(self.manager.wait_task("it-tools", timeout=5)["state"], "done")
            resp = self.get_json("/api/apps/task?id=it-tools", cookie)
            self.assertEqual(resp.status, 200, resp.text)
            data = resp.json()["data"]
            self.assertEqual(
                set(data.keys()), {"id", "state", "log", "error"}
            )
            self.assertEqual(data["id"], "it-tools")
            self.assertEqual(data["state"], "done")
            self.assertIsNone(data["error"])
            self.assertTrue(any("pull" in line for line in data["log"]))

            # 默认 tail=200
            resp = self.get_json("/api/apps/logs?id=it-tools", cookie)
            self.assertEqual(resp.status, 200, resp.text)
            self.assertEqual(
                resp.json()["data"],
                {"id": "it-tools", "lines": ["line one", "line two"]},
            )
            self.assertEqual(
                calls[-1], ["docker", "logs", "--tail", "200", "ayane-app-it-tools"]
            )
            # tail 参数
            for query, expected in (
                ("tail=50", "50"),
                ("tail=99999", "2000"),
                ("tail=0", "1"),
                ("tail=-3", "1"),
                ("tail=abc", "200"),
                ("tail=", "200"),
            ):
                resp = self.get_json(f"/api/apps/logs?id=it-tools&{query}", cookie)
                self.assertEqual(resp.status, 200, (query, resp.text))
                self.assertEqual(calls[-1][3], expected, query)
            # 命令失败 → 500 err.op_failed
            with mock.patch.object(
                self.manager, "_run", side_effect=OpsError("daemon error")
            ):
                resp = self.get_json("/api/apps/logs?id=it-tools", cookie)
        self.assertEqual(resp.status, 500, resp.text)
        self.assertEqual(resp.json()["code"], "err.op_failed")


class AppsApiCustomTests(AppsApiBase):
    def test_custom_create_delete_roundtrip(self):
        cookie, csrf = self.auth()
        resp = self.get_json("/api/apps/catalog", cookie)
        self.assertEqual(resp.json()["data"]["custom"], [])
        body = {
            "name": "Demo App",
            "image": "nginx:alpine",
            "ports": [{"host": 18080, "container": 80}],
            "volumes": [{"host": "", "container": "/data"}],
            "env": {"FOO": "bar"},
        }
        resp = self.post_json("/api/apps/custom", body, cookie, csrf)
        self.assertEqual(resp.status, 200, resp.text)
        payload = resp.json()
        self.assertTrue(payload["ok"])
        tpl = payload["data"]["template"]
        self.assertRegex(tpl["id"], r"^custom-[0-9a-f]{8}$")
        self.assertEqual(tpl["name"], "Demo App")
        self.assertEqual(tpl["kind"], "docker")
        self.assertEqual(tpl["category"], "custom")
        self.assertTrue(tpl["custom"])
        self.assertEqual(tpl["image"], "nginx:alpine")
        entry = self.last_audit()
        self.assertEqual(
            (entry["action"], entry["target"], entry["ok"]),
            ("app.custom.create", tpl["id"], True),
        )
        # 目录包含新自定义模板（含 default_host）
        resp = self.get_json("/api/apps/catalog", cookie)
        custom = resp.json()["data"]["custom"]
        self.assertEqual([c["id"] for c in custom], [tpl["id"]])
        self.assertEqual(
            custom[0]["volumes"][0]["default_host"],
            os.path.join(resp.json()["data"]["apps_root"], tpl["id"], "vol0"),
        )
        # 非法自定义模板 → 400 + 失败审计
        for bad_body in (
            dict(body, image="nginx;rm -rf /"),
            dict(body, name=""),
            dict(body, ports=[{"host": 0, "container": 80}]),
            dict(body, volumes=[{"container": "relative"}]),
            dict(body, env={"BAD KEY": "x"}),
            {"name": "X"},
        ):
            resp = self.post_json("/api/apps/custom", bad_body, cookie, csrf)
            self.assertEqual(resp.status, 400, (bad_body, resp.text))
            self.assertEqual(resp.json()["code"], "err.invalid_arg")
            entry = self.last_audit()
            self.assertEqual(entry["action"], "app.custom.create")
            self.assertFalse(entry["ok"])
        self.assertEqual(len(self.manager.catalog()["custom"]), 1)
        # 删除：缺失 / 未知 → 400 / 404
        resp = self.post_json("/api/apps/custom/delete", {}, cookie, csrf)
        self.assertEqual(resp.status, 400, resp.text)
        self.assertFalse(self.last_audit()["ok"])
        resp = self.post_json(
            "/api/apps/custom/delete", {"id": "custom-deadbeef"}, cookie, csrf
        )
        self.assertEqual(resp.status, 404, resp.text)
        self.assertEqual(resp.json()["code"], "err.not_found")
        self.assertFalse(self.last_audit()["ok"])
        # 删除成功
        resp = self.post_json(
            "/api/apps/custom/delete", {"id": tpl["id"]}, cookie, csrf
        )
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json(), {"ok": True, "data": {}})
        entry = self.last_audit()
        self.assertEqual(
            (entry["action"], entry["target"], entry["ok"]),
            ("app.custom.delete", tpl["id"], True),
        )
        resp = self.get_json("/api/apps/catalog", cookie)
        self.assertEqual(resp.json()["data"]["custom"], [])

    def test_custom_installed_cannot_be_deleted(self):
        cookie, csrf = self.auth()
        resp = self.post_json(
            "/api/apps/custom",
            {"name": "Keep", "image": "redis:7"},
            cookie,
            csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        tpl_id = resp.json()["data"]["template"]["id"]
        self.patch_docker(installed=True, running=True)

        def runner(argv, timeout=None, env=None, check=True):
            if argv[:2] == ["docker", "pull"]:
                return (0, "pulled\n")
            if argv[:2] == ["docker", "run"]:
                return (0, "cid1\n")
            return (0, "")

        with mock.patch.object(self.manager, "_run", side_effect=runner):
            resp = self.post_json(
                "/api/apps/install", {"id": tpl_id}, cookie, csrf
            )
            self.assertEqual(resp.status, 200, resp.text)
            self.assertEqual(self.manager.wait_task(tpl_id, timeout=5)["state"], "done")
            # 已安装 → 不能删除（400 err.invalid_arg）
            resp = self.post_json(
                "/api/apps/custom/delete", {"id": tpl_id}, cookie, csrf
            )
            self.assertEqual(resp.status, 400, resp.text)
            self.assertEqual(resp.json()["code"], "err.invalid_arg")
            entry = self.last_audit()
            self.assertEqual(entry["action"], "app.custom.delete")
            self.assertFalse(entry["ok"])
            resp = self.get_json("/api/apps/catalog", cookie)
            self.assertEqual([c["id"] for c in resp.json()["data"]["custom"]], [tpl_id])
            # 卸载后可删除
            resp = self.post_json(
                "/api/apps/uninstall", {"id": tpl_id}, cookie, csrf
            )
            self.assertEqual(resp.status, 200, resp.text)
            resp = self.post_json(
                "/api/apps/custom/delete", {"id": tpl_id}, cookie, csrf
            )
        self.assertEqual(resp.status, 200, resp.text)
        self.assertTrue(self.last_audit()["ok"])
        # 真实管理器的自定义安装：记录与 argv 固定来自模板
        resp = self.post_json(
            "/api/apps/custom",
            {
                "name": "Web2",
                "image": "nginx:alpine",
                "ports": [[18081, 80]],
                "volumes": [{"container": "/data"}],
                "env": {"A": "1"},
            },
            cookie,
            csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        tpl2 = resp.json()["data"]["template"]["id"]
        seen: list = []

        def runner2(argv, timeout=None, env=None, check=True):
            seen.append(list(argv))
            if argv[:2] == ["docker", "pull"]:
                return (0, "pulled\n")
            if argv[:2] == ["docker", "run"]:
                return (0, "cid2\n")
            return (0, "")

        with mock.patch.object(self.manager, "_run", side_effect=runner2):
            resp = self.post_json("/api/apps/install", {"id": tpl2}, cookie, csrf)
            self.assertEqual(resp.status, 200, resp.text)
            self.assertEqual(self.manager.wait_task(tpl2, timeout=5)["state"], "done")
        run_argv = [c for c in seen if c[:2] == ["docker", "run"]][0]
        self.assertIn("18081:80", run_argv)
        self.assertIn("A=1", run_argv)
        self.assertIn(
            os.path.join(str(self.app.data_dir), "apps", tpl2, "vol0") + ":/data",
            run_argv,
        )


class AppsApiErrorMappingTests(AppsApiBase):
    def test_error_mapping_from_manager(self):
        cookie, csrf = self.auth()
        cases = (
            ("catalog", "GET", "/api/apps/catalog", None, Unsupported("x"), 501, "err.unsupported"),
            ("installed", "GET", "/api/apps/installed", None, OpsError("x"), 500, "err.op_failed"),
            ("installed", "GET", "/api/apps/installed", None, NeedsAdmin("x"), 403, "err.needs_admin"),
            ("task", "GET", "/api/apps/task?id=it-tools", None, InvalidArg("x"), 400, "err.invalid_arg"),
            ("logs", "GET", "/api/apps/logs?id=it-tools", None, Unsupported("x"), 501, "err.unsupported"),
            ("install", "POST", "/api/apps/install", {"id": "it-tools"}, Exists("already"), 409, "err.exists"),
            ("create_custom", "POST", "/api/apps/custom", {"name": "X", "image": "nginx:1"}, OpsError("disk"), 500, "err.op_failed"),
        )
        for method_name, method, path, body, exc, status, code in cases:
            with mock.patch.object(self.manager, method_name, side_effect=exc):
                if method == "GET":
                    resp = self.get_json(path, cookie)
                else:
                    resp = self.post_json(path, body, cookie, csrf)
            self.assertEqual(resp.status, status, (method_name, path, resp.text))
            payload = resp.json()
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["code"], code)
            if method == "POST":
                entry = self.last_audit()
                self.assertFalse(entry["ok"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
