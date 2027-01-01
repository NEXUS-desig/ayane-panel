"""面板维护 API 测试：软件更新（检查 / 一键更新 / 状态）与自检修复。"""

from __future__ import annotations

import io
import json
import os
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from ayane_panel import VERSION
from ayane_panel import updater as updater_mod
from ayane_panel.errors import ApiError
from ayane_panel.selfcheck import repair, run_selfcheck
from tests.test_httpd import HttpTestCase


class _FakeApp:
    """最小 app 替身（仅 Updater 需要的属性）。"""

    def __init__(self, tmp: Path) -> None:
        self.audit = None
        self.config_path = tmp / "config.json"
        self.data_dir = tmp / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)


def _make_tarball(path: str, files: dict, top: str = "ayane-panel-main") -> None:
    with tarfile.open(path, "w:gz") as tf:
        for rel, content in files.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo(top + "/" + rel)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))


class UpdateHelpersTests(unittest.TestCase):
    def test_parse_version_and_is_newer(self):
        self.assertEqual(updater_mod.parse_version("1.2.3"), (1, 2, 3))
        self.assertEqual(updater_mod.parse_version("v2.0"), (2, 0))
        self.assertIsNone(updater_mod.parse_version("abc"))
        self.assertIsNone(updater_mod.parse_version(None))
        self.assertTrue(updater_mod.is_newer("1.10.0", "1.9.9"))
        self.assertTrue(updater_mod.is_newer("1.1", "1.0.9"))
        self.assertFalse(updater_mod.is_newer("1.1.0", "1.1.0"))
        self.assertFalse(updater_mod.is_newer(None, "1.0.0"))

    def test_check_for_update_uses_fetcher(self):
        r = updater_mod.check_for_update(current="1.0.0", fetcher=lambda: "1.1.0")
        self.assertTrue(r["update_available"])
        self.assertEqual(r["latest"], "1.1.0")
        self.assertIsNone(r["error"])
        r2 = updater_mod.check_for_update(current="1.1.0", fetcher=lambda: "1.1.0")
        self.assertFalse(r2["update_available"])

        def boom():
            raise updater_mod.UpdateError("network down")

        r3 = updater_mod.check_for_update(current="1.1.0", fetcher=boom)
        self.assertFalse(r3["update_available"])
        self.assertIsNone(r3["latest"])
        self.assertIn("network down", r3["error"])

    def test_safe_extract_tar_rejects_bad_members(self):
        with tempfile.TemporaryDirectory() as td:
            cases = (
                ("../evil.txt", "file"),
                ("/abs.txt", "file"),
                ("sub/../../evil.txt", "file"),
                ("link", "sym"),
            )
            for idx, (bad_name, kind) in enumerate(cases):
                tp = os.path.join(td, "bad-%d.tar.gz" % idx)
                with tarfile.open(tp, "w:gz") as tf:
                    info = tarfile.TarInfo(bad_name)
                    if kind == "file":
                        data = b"x"
                        info.size = len(data)
                        tf.addfile(info, io.BytesIO(data))
                    else:
                        info.type = tarfile.SYMTYPE
                        info.linkname = "/etc/passwd"
                        tf.addfile(info)
                dest = os.path.join(td, "out-%d" % idx)
                os.makedirs(dest, exist_ok=True)
                with self.assertRaises(updater_mod.UpdateError):
                    updater_mod.safe_extract_tar(tp, dest)
            # 正常包
            good = os.path.join(td, "good.tar.gz")
            _make_tarball(good, {"panel.py": "print(1)\n", "ayane_panel/__init__.py": 'VERSION = "9.9.9"\n'})
            dest = os.path.join(td, "good")
            updater_mod.safe_extract_tar(good, dest)
            root = updater_mod.find_source_root(dest)
            self.assertTrue(root and root.endswith("ayane-panel-main"))
            self.assertEqual(updater_mod.read_version_from_tree(root), "9.9.9")

    def test_copy_code_tree_skips_runtime_files(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            dst = Path(td) / "dst"
            (src / "ayane_panel").mkdir(parents=True)
            (src / "data").mkdir()
            (src / ".git").mkdir()
            (src / "__pycache__").mkdir()
            (src / "panel.py").write_text("# new", encoding="utf-8")
            (src / "config.json").write_text('{"x":1}', encoding="utf-8")
            (src / "data" / "audit.jsonl").write_text("data", encoding="utf-8")
            (src / ".git" / "config").write_text("git", encoding="utf-8")
            (src / "ayane_panel" / "__init__.py").write_text('VERSION = "9.9.9"', encoding="utf-8")
            (src / "__pycache__" / "x.pyc").write_text("x", encoding="utf-8")
            dst.mkdir()
            (dst / "config.json").write_text('{"keep":true}', encoding="utf-8")
            (dst / "data").mkdir()
            (dst / "data" / "audit.jsonl").write_text("old", encoding="utf-8")
            n = updater_mod.copy_code_tree(src, dst)
            self.assertGreaterEqual(n, 2)
            self.assertEqual((dst / "panel.py").read_text(encoding="utf-8"), "# new")
            self.assertEqual((dst / "config.json").read_text(encoding="utf-8"), '{"keep":true}')
            self.assertEqual((dst / "data" / "audit.jsonl").read_text(encoding="utf-8"), "old")
            self.assertFalse((dst / ".git").exists())
            self.assertFalse((dst / "__pycache__").exists())

    def test_update_download_extract_copy_flow(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            tar_path = str(tmp / "pkg.tar.gz")
            _make_tarball(
                tar_path,
                {
                    "panel.py": "# new version\n",
                    "ayane_panel/__init__.py": 'VERSION = "9.9.9"\n',
                    "config.json": '{"evil":1}',
                },
            )
            app = _FakeApp(tmp)
            u = updater_mod.Updater(app)
            code_dir = tmp / "code"
            code_dir.mkdir()
            (code_dir / "config.json").write_text('{"keep":1}', encoding="utf-8")
            (code_dir / "data").mkdir()
            u.code_dir = code_dir
            u._trigger_restart = lambda: None
            exited = []
            u._exit_hook = lambda code: exited.append(code)
            url = Path(tar_path).as_uri()
            with mock.patch.dict(os.environ, {"AYANE_UPDATE_TARBALL": url}):
                res = u.start_update()
                self.assertEqual(res, {"task_id": "panel"})
                deadline = time.time() + 10
                while time.time() < deadline and u.status()["state"] == "updating":
                    time.sleep(0.05)
            st = u.status()
            self.assertEqual(st["state"], "restarting", st)
            self.assertEqual(st["target_version"], "9.9.9")
            self.assertEqual((code_dir / "panel.py").read_text(encoding="utf-8"), "# new version\n")
            self.assertEqual((code_dir / "config.json").read_text(encoding="utf-8"), '{"keep":1}')
            self.assertTrue(any("9.9.9" in line or "代码已更新" in line for line in st["log"]))
            # 重启中再次更新 → 409 err.exists
            with self.assertRaises(ApiError) as cm:
                u.start_update()
            self.assertEqual(cm.exception.code, "err.exists")
            self.assertEqual(cm.exception.status, 409)

    def test_update_failure_sets_error_state(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app = _FakeApp(tmp)
            u = updater_mod.Updater(app)
            u.code_dir = tmp / "code"
            u._trigger_restart = lambda: None
            u._exit_hook = lambda code: None
            bad = (tmp / "missing.tar.gz").as_uri()
            with mock.patch.dict(os.environ, {"AYANE_UPDATE_TARBALL": bad}):
                u.start_update()
                deadline = time.time() + 10
                while time.time() < deadline and u.status()["state"] == "updating":
                    time.sleep(0.05)
            st = u.status()
            self.assertEqual(st["state"], "error")
            self.assertTrue(st["error"])
            self.assertTrue(any("更新失败" in line for line in st["log"]))


class PanelApiTests(HttpTestCase):
    def test_panel_routes_require_auth_and_csrf(self):
        for path in (
            "/api/panel/update/check",
            "/api/panel/update/status",
            "/api/panel/selfcheck",
        ):
            r = self.request("GET", path)
            self.assertEqual(r.status, 401, path)
        r = self.request("POST", "/api/panel/update")
        self.assertEqual(r.status, 401)
        cookie, csrf, _ = self.login()
        r = self.request("POST", "/api/panel/repair", cookie=cookie)
        self.assertEqual(r.status, 403)
        self.assertEqual(r.json()["code"], "err.csrf")

    def test_selfcheck_all_ok(self):
        cookie, _csrf, _ = self.login()
        r = self.request("GET", "/api/panel/selfcheck", cookie=cookie)
        self.assertEqual(r.status, 200, r.text)
        data = r.json()["data"]
        self.assertTrue(data["ok"], data)
        ids = {i["id"] for i in data["items"]}
        for expected in (
            "config_keys",
            "password_hash",
            "data_dir",
            "session_secret",
            "uploads_registry",
            "apps_registry",
            "audit_log",
            "disk_space",
        ):
            self.assertIn(expected, ids)

    def test_repair_fixes_corrupt_state(self):
        cookie, csrf, _ = self.login()
        data_dir = Path(self.app.data_dir)
        # 1) 损坏 apps.json / uploads.json
        (data_dir / "apps.json").write_text("{not json", encoding="utf-8")
        (data_dir / "uploads.json").write_text("also broken", encoding="utf-8")
        # 2) 删掉审计文件
        (data_dir / "audit.jsonl").unlink()
        # 3) 删掉会话密钥文件
        (data_dir / "session_secret").unlink()
        # 4) 配置文件缺字段
        cfg = json.loads(Path(self.config_path).read_text(encoding="utf-8"))
        cfg.pop("default_theme", None)
        cfg.pop("terminal_shell", None)
        Path(self.config_path).write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        r = self.request("GET", "/api/panel/selfcheck", cookie=cookie)
        self.assertEqual(r.status, 200)
        bad = {i["id"]: i for i in r.json()["data"]["items"] if not i["ok"]}
        for rid in ("config_keys", "session_secret", "uploads_registry", "apps_registry", "audit_log"):
            self.assertIn(rid, bad, bad)
            self.assertTrue(bad[rid]["fixable"], rid)
        self.assertFalse(r.json()["data"]["ok"])

        r = self.request("POST", "/api/panel/repair", cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 200, r.text)
        data = r.json()["data"]
        self.assertTrue(data["ok"], data)
        self.assertTrue(all(i["ok"] for i in data["items"]), data["items"])
        fixed_ids = {f["id"] for f in data["fixed"] if f.get("ok")}
        for rid in ("config_keys", "session_secret", "uploads_registry", "apps_registry", "audit_log"):
            self.assertIn(rid, fixed_ids, data["fixed"])
        # 验证修复结果
        new_cfg = json.loads(Path(self.config_path).read_text(encoding="utf-8-sig"))
        self.assertEqual(new_cfg["default_theme"], "auto")
        self.assertEqual(new_cfg["terminal_shell"], "")
        self.assertTrue(json.loads((data_dir / "apps.json").read_text(encoding="utf-8")) == {"installed": {}, "custom": []})
        self.assertEqual(json.loads((data_dir / "uploads.json").read_text(encoding="utf-8")), {})
        self.assertTrue((data_dir / "audit.jsonl").exists())
        self.assertTrue((data_dir / "session_secret").exists())
        backups = list(data_dir.glob("apps.json.corrupt-*"))
        self.assertTrue(backups, "corrupt apps.json should be backed up")
        # 审计记录 panel.repair
        audit_lines = (data_dir / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertTrue(any("panel.repair" in line for line in audit_lines))

    def test_update_check_endpoint(self):
        cookie, _csrf, _ = self.login()
        with mock.patch.object(updater_mod, "fetch_latest_version", return_value="2.0.0"):
            r = self.request("GET", "/api/panel/update/check", cookie=cookie)
        self.assertEqual(r.status, 200, r.text)
        data = r.json()["data"]
        self.assertEqual(data["current"], VERSION)
        self.assertEqual(data["latest"], "2.0.0")
        self.assertTrue(data["update_available"])
        with mock.patch.object(updater_mod, "fetch_latest_version", return_value=VERSION):
            r2 = self.request("GET", "/api/panel/update/check", cookie=cookie)
        self.assertFalse(r2.json()["data"]["update_available"])
        with mock.patch.object(
            updater_mod, "fetch_latest_version", side_effect=updater_mod.UpdateError("offline")
        ):
            r3 = self.request("GET", "/api/panel/update/check", cookie=cookie)
        self.assertEqual(r3.status, 200)
        self.assertIn("offline", r3.json()["data"]["error"])

    def test_client_ip_trusts_x_real_ip_only_from_loopback(self):
        data_dir = Path(self.app.data_dir)
        cookie, csrf, _ = self.login()
        # 回环代理带合法 X-Real-IP → 审计记录真实 IP
        r = self.request(
            "POST", "/api/settings", json_body={"refresh_seconds": 3},
            cookie=cookie, csrf=csrf, headers={"X-Real-IP": "203.0.113.9"},
        )
        self.assertEqual(r.status, 200, r.text)
        lines = [json.loads(l) for l in (data_dir / "audit.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        upd = [e for e in lines if e.get("action") == "settings.update"][-1]
        self.assertEqual(upd["ip"], "203.0.113.9")
        # 非法 X-Real-IP → 退回直连地址
        r = self.request(
            "POST", "/api/settings", json_body={"refresh_seconds": 4},
            cookie=cookie, csrf=csrf, headers={"X-Real-IP": "not-an-ip; DROP"},
        )
        self.assertEqual(r.status, 200, r.text)
        lines = [json.loads(l) for l in (data_dir / "audit.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        upd = [e for e in lines if e.get("action") == "settings.update"][-1]
        self.assertEqual(upd["ip"], "127.0.0.1")

    def test_update_status_and_start(self):
        cookie, csrf, _ = self.login()
        r = self.request("GET", "/api/panel/update/status", cookie=cookie)
        self.assertEqual(r.status, 200)
        self.assertEqual(r.json()["data"]["state"], "idle")
        with mock.patch.object(
            self.app.updater, "start_update", return_value={"task_id": "panel"}
        ) as m:
            r = self.request("POST", "/api/panel/update", cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(r.json()["data"], {"task_id": "panel"})
        m.assert_called_once()
        audit = Path(self.app.data_dir) / "audit.jsonl"
        self.assertTrue(any("panel.update" in line for line in audit.read_text(encoding="utf-8").splitlines()))


if __name__ == "__main__":
    unittest.main()
