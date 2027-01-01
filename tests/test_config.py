"""Task 1 测试：配置读写、PBKDF2 密码哈希与 --set-password CLI。"""

import contextlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import panel
from ayane_panel import VERSION
from ayane_panel.config import (
    DEFAULTS,
    ConfigError,
    hash_password,
    load_config,
    save_config,
    set_password_cli,
    verify_password,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class HashPasswordTests(unittest.TestCase):
    def test_hash_verify_roundtrip(self):
        h = hash_password("abc12345")
        self.assertTrue(h.startswith("pbkdf2_sha256$"))
        self.assertTrue(verify_password("abc12345", h))
        self.assertFalse(verify_password("wrong", h))

    def test_hash_salted(self):
        self.assertNotEqual(hash_password("x"), hash_password("x"))

    def test_hash_format(self):
        algo, salt_hex, digest_hex = hash_password("abc12345").split("$")
        self.assertEqual(algo, "pbkdf2_sha256")
        self.assertEqual(len(bytes.fromhex(salt_hex)), 16)
        self.assertEqual(len(bytes.fromhex(digest_hex)), 32)

    def test_unicode_password_roundtrip(self):
        h = hash_password("密码Abc123!")
        self.assertTrue(verify_password("密码Abc123!", h))
        self.assertFalse(verify_password("密码Abc123", h))

    def test_verify_password_malformed(self):
        for stored in (
            "",
            "garbage",
            "pbkdf2_sha256$onlytwo",
            "pbkdf2_sha256$zz$zz",
            "md5$00$00",
            "pbkdf2_sha256$00$00$00",
            None,
        ):
            with self.subTest(stored=stored):
                self.assertFalse(verify_password("abc12345", stored))


class ConfigFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.cfg_path = self.tmp / "config.json"

    def test_module_constants(self):
        self.assertEqual(VERSION, "1.1.0")
        self.assertEqual(DEFAULTS["host"], "0.0.0.0")
        self.assertEqual(DEFAULTS["port"], 8098)
        self.assertEqual(DEFAULTS["username"], "admin")
        self.assertEqual(DEFAULTS["data_dir"], "data")
        self.assertEqual(DEFAULTS["default_lang"], "zh")
        self.assertEqual(DEFAULTS["default_theme"], "auto")
        self.assertEqual(DEFAULTS["refresh_seconds"], 2)
        self.assertEqual(DEFAULTS["session_hours"], 12)
        self.assertFalse(DEFAULTS["allow_basic_auth"])
        self.assertEqual(DEFAULTS["password_hash"], "")

    def test_load_creates_config_with_random_password(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cfg = load_config(self.cfg_path)

        self.assertTrue(self.cfg_path.exists())

        pw = cfg["_generated_password"]
        self.assertEqual(len(pw), 16)
        self.assertTrue(set(pw) <= set(
            "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        ))
        self.assertTrue(verify_password(pw, cfg["password_hash"]))
        # 首次密码只打印到标准输出一次
        self.assertIn(pw, buf.getvalue())

        on_disk = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertNotIn("_generated_password", on_disk)
        self.assertNotIn(pw, self.cfg_path.read_text(encoding="utf-8"))
        for key, value in DEFAULTS.items():
            if key != "password_hash":
                self.assertEqual(on_disk[key], value, msg=key)

        # 再次加载不再生成密码
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            cfg2 = load_config(self.cfg_path)
        self.assertNotIn("_generated_password", cfg2)
        self.assertEqual(cfg2["password_hash"], on_disk["password_hash"])
        self.assertEqual(buf2.getvalue(), "")

    def test_load_creates_parent_directories(self):
        nested = self.tmp / "a" / "b" / "config.json"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cfg = load_config(nested)
        self.assertTrue(nested.exists())
        self.assertEqual(cfg["port"], 8098)

    def test_load_fills_defaults(self):
        self.cfg_path.write_text(
            json.dumps({"password_hash": hash_password("a")}), encoding="utf-8"
        )
        cfg = load_config(self.cfg_path)
        self.assertEqual(cfg["port"], 8098)
        self.assertEqual(cfg["host"], "0.0.0.0")
        self.assertEqual(cfg["username"], "admin")
        self.assertEqual(cfg["data_dir"], "data")
        self.assertEqual(cfg["default_lang"], "zh")
        self.assertEqual(cfg["default_theme"], "auto")
        self.assertEqual(cfg["refresh_seconds"], 2)
        self.assertEqual(cfg["session_hours"], 12)
        self.assertFalse(cfg["allow_basic_auth"])
        self.assertNotIn("_generated_password", cfg)

    def test_load_preserves_overrides(self):
        h = hash_password("a")
        self.cfg_path.write_text(
            json.dumps({"password_hash": h, "port": 9000, "host": "127.0.0.1"}),
            encoding="utf-8",
        )
        cfg = load_config(self.cfg_path)
        self.assertEqual(cfg["port"], 9000)
        self.assertEqual(cfg["host"], "127.0.0.1")
        self.assertEqual(cfg["password_hash"], h)

    def test_load_rejects_empty_hash(self):
        for bad in ("", "   ", "change-me", "CHANGE-ME", "changeme"):
            with self.subTest(password_hash=bad):
                self.cfg_path.write_text(
                    json.dumps({"password_hash": bad}), encoding="utf-8"
                )
                with self.assertRaises(ConfigError):
                    load_config(self.cfg_path)

        # 字段缺失同样拒绝
        self.cfg_path.write_text(json.dumps({"port": 8098}), encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(self.cfg_path)

    def test_load_rejects_invalid_json_and_non_dict(self):
        self.cfg_path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(self.cfg_path)

        self.cfg_path.write_text("[1, 2, 3]", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(self.cfg_path)

    def test_save_config_strips_generated_password(self):
        cfg = dict(DEFAULTS)
        cfg["password_hash"] = hash_password("abc12345")
        cfg["_generated_password"] = "temporary-secret"
        save_config(self.cfg_path, cfg)

        raw = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertNotIn("_generated_password", raw)
        self.assertNotIn("temporary-secret", self.cfg_path.read_text(encoding="utf-8"))
        # 调用方的 dict 不应被修改
        self.assertEqual(cfg["_generated_password"], "temporary-secret")

    @unittest.skipIf(os.name == "nt", "POSIX 权限位在 Windows 上不生效")
    def test_save_config_permissions(self):
        cfg = dict(DEFAULTS)
        cfg["password_hash"] = hash_password("abc12345")
        save_config(self.cfg_path, cfg)
        mode = stat.S_IMODE(os.stat(self.cfg_path).st_mode)
        self.assertEqual(mode, 0o600)

    @unittest.skipIf(os.name == "nt", "POSIX 权限位在 Windows 上不生效")
    def test_load_created_config_permissions(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            load_config(self.cfg_path)
        mode = stat.S_IMODE(os.stat(self.cfg_path).st_mode)
        self.assertEqual(mode, 0o600)

    def test_example_config_is_rejected_but_has_all_keys(self):
        example = PROJECT_ROOT / "config.example.json"
        raw = json.loads(example.read_text(encoding="utf-8"))
        self.assertEqual(set(raw.keys()), set(DEFAULTS.keys()))
        self.assertEqual(raw["password_hash"], "")
        with self.assertRaises(ConfigError):
            load_config(example)


class SetPasswordCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.cfg_path = self.tmp / "config.json"

    def _write_cfg(self, **overrides):
        cfg = dict(DEFAULTS)
        cfg["password_hash"] = hash_password("oldpassword1")
        cfg.update(overrides)
        save_config(self.cfg_path, cfg)
        return cfg

    def test_updates_existing_config_and_username(self):
        self._write_cfg(port=9001)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = set_password_cli(self.cfg_path, username="ops", password="newpass123")
        self.assertIsNone(result)

        cfg = load_config(self.cfg_path)
        self.assertEqual(cfg["username"], "ops")
        self.assertEqual(cfg["port"], 9001)
        self.assertTrue(verify_password("newpass123", cfg["password_hash"]))
        self.assertFalse(verify_password("oldpassword1", cfg["password_hash"]))
        self.assertNotIn("newpass123", self.cfg_path.read_text(encoding="utf-8"))

    def test_keeps_username_when_not_given(self):
        self._write_cfg(username="boss")
        with contextlib.redirect_stdout(io.StringIO()):
            set_password_cli(self.cfg_path, password="newpass123")
        cfg = load_config(self.cfg_path)
        self.assertEqual(cfg["username"], "boss")

    def test_creates_config_when_missing(self):
        with contextlib.redirect_stdout(io.StringIO()):
            set_password_cli(self.cfg_path, username="root", password="newpass123")
        self.assertTrue(self.cfg_path.exists())
        cfg = load_config(self.cfg_path)
        self.assertEqual(cfg["username"], "root")
        self.assertEqual(cfg["port"], 8098)
        self.assertTrue(verify_password("newpass123", cfg["password_hash"]))

    def test_interactive_prompts_twice(self):
        self._write_cfg()
        with mock.patch("getpass.getpass", side_effect=["newpass123", "newpass123"]) as gp:
            with contextlib.redirect_stdout(io.StringIO()):
                set_password_cli(self.cfg_path, username="admin")
        self.assertEqual(gp.call_count, 2)
        cfg = load_config(self.cfg_path)
        self.assertTrue(verify_password("newpass123", cfg["password_hash"]))

    def test_interactive_mismatch_raises_and_does_not_write(self):
        with mock.patch("getpass.getpass", side_effect=["newpass123", "newpass124"]):
            with self.assertRaises(ValueError):
                set_password_cli(self.cfg_path)
        self.assertFalse(self.cfg_path.exists())

    def test_rejects_short_or_blank_password(self):
        self._write_cfg()
        before = self.cfg_path.read_text(encoding="utf-8")
        for bad in ("", "short", "       ", "1234567"):
            with self.subTest(password=bad):
                with self.assertRaises(ValueError):
                    set_password_cli(self.cfg_path, password=bad)
        self.assertEqual(self.cfg_path.read_text(encoding="utf-8"), before)

    def test_rejects_blank_username(self):
        with self.assertRaises(ValueError):
            set_password_cli(self.cfg_path, username="   ", password="newpass123")
        self.assertFalse(self.cfg_path.exists())

    def test_can_reset_when_existing_hash_is_invalid(self):
        self.cfg_path.write_text(
            json.dumps({**DEFAULTS, "password_hash": ""}), encoding="utf-8"
        )
        with contextlib.redirect_stdout(io.StringIO()):
            set_password_cli(self.cfg_path, password="newpass123")
        cfg = load_config(self.cfg_path)
        self.assertTrue(verify_password("newpass123", cfg["password_hash"]))


class PanelCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.cfg_path = self.tmp / "config.json"

    def test_parser_accepts_server_options(self):
        args = panel.build_parser().parse_args(
            [
                "--host",
                "127.0.0.1",
                "--port",
                "9001",
                "--config",
                "x.json",
                "--data-dir",
                "d",
            ]
        )
        self.assertEqual(args.host, "127.0.0.1")
        self.assertEqual(args.port, 9001)
        self.assertEqual(args.config, "x.json")
        self.assertEqual(args.data_dir, "d")
        self.assertIsNone(args.set_password)
        self.assertIsNone(args.password)

    def test_main_without_set_password_starts_server(self):
        out = io.StringIO()
        with mock.patch.object(panel, "serve") as serve_mock:
            with contextlib.redirect_stdout(out):
                rc = panel.main(
                    [
                        "--config",
                        str(self.cfg_path),
                        "--host",
                        "127.0.0.1",
                        "--port",
                        "9001",
                    ]
                )
        self.assertEqual(rc, 0)
        serve_mock.assert_called_once()
        args, kwargs = serve_mock.call_args
        app = args[0]
        self.addCleanup(app.sampler.stop)
        self.assertEqual(kwargs.get("host"), "127.0.0.1")
        self.assertEqual(kwargs.get("port"), 9001)
        self.assertTrue(self.cfg_path.exists())
        self.assertEqual(app.config_path, self.cfg_path)
        self.assertEqual(app.config["username"], "admin")
        # 首次启动生成的随机密码在 stdout 打印；哈希与打印的密码一致
        match = re.search(r"首次启动管理员密码：\S+ / (\S+)（", out.getvalue())
        self.assertIsNotNone(match, out.getvalue())
        self.assertTrue(verify_password(match.group(1), app.config["password_hash"]))
        # --host / --port 仅覆盖本次运行，不写回 config.json
        disk = load_config(self.cfg_path)
        self.assertEqual(disk["host"], "0.0.0.0")
        self.assertEqual(disk["port"], 8098)

    def test_main_data_dir_override_not_persisted(self):
        override = self.tmp / "custom-data"
        with mock.patch.object(panel, "serve") as serve_mock:
            with contextlib.redirect_stdout(io.StringIO()):
                rc = panel.main(
                    [
                        "--config",
                        str(self.cfg_path),
                        "--data-dir",
                        str(override),
                        "--port",
                        "0",
                    ]
                )
        self.assertEqual(rc, 0)
        app = serve_mock.call_args.args[0]
        self.addCleanup(app.sampler.stop)
        self.assertEqual(app.data_dir, override)
        self.assertTrue((override / "session_secret").is_file())
        disk = load_config(self.cfg_path)
        self.assertEqual(disk["data_dir"], "data")
        self.assertFalse((self.tmp / "data" / "session_secret").exists())

    def test_main_invalid_config_returns_1(self):
        self.cfg_path.write_text("{not json", encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            with mock.patch.object(panel, "serve") as serve_mock:
                rc = panel.main(["--config", str(self.cfg_path)])
        self.assertEqual(rc, 1)
        self.assertIn("错误", buf.getvalue())
        serve_mock.assert_not_called()

    def test_main_bind_failure_returns_1(self):
        err = io.StringIO()

        def fail_serve(app, **kwargs):
            # build_app 已启动后台采样线程；监听失败退出前停止它，避免线程泄漏。
            app.sampler.stop()
            raise OSError("address already in use")

        with mock.patch.object(panel, "serve", side_effect=fail_serve):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                rc = panel.main(["--config", str(self.cfg_path), "--port", "9001"])
        self.assertEqual(rc, 1)
        self.assertIn("无法监听", err.getvalue())

    def test_main_set_password_with_flag(self):
        with contextlib.redirect_stdout(io.StringIO()):
            rc = panel.main(
                [
                    "--config",
                    str(self.cfg_path),
                    "--set-password",
                    "admin",
                    "--password",
                    "newpass123",
                ]
            )
        self.assertEqual(rc, 0)
        cfg = load_config(self.cfg_path)
        self.assertTrue(verify_password("newpass123", cfg["password_hash"]))
        self.assertEqual(cfg["username"], "admin")

    def test_main_set_password_default_user(self):
        with contextlib.redirect_stdout(io.StringIO()):
            rc = panel.main(
                [
                    "--config",
                    str(self.cfg_path),
                    "--set-password",
                    "--password",
                    "newpass123",
                ]
            )
        self.assertEqual(rc, 0)
        cfg = load_config(self.cfg_path)
        self.assertEqual(cfg["username"], "admin")

    def test_main_set_password_bad_password_returns_1(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc = panel.main(
                ["--config", str(self.cfg_path), "--set-password", "--password", "x"]
            )
        self.assertEqual(rc, 1)
        self.assertFalse(self.cfg_path.exists())

    def test_main_password_without_set_password(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                panel.main(["--password", "newpass123"])
        self.assertEqual(cm.exception.code, 2)

    def test_cli_subprocess_version_and_set_password(self):
        proc = subprocess.run(
            [sys.executable, str(PROJECT_ROOT / "panel.py"), "--version"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(VERSION, proc.stdout)

        proc = subprocess.run(
            [
                sys.executable,
                str(PROJECT_ROOT / "panel.py"),
                "--config",
                str(self.cfg_path),
                "--set-password",
                "admin",
                "--password",
                "newpass123",
            ],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        cfg = load_config(self.cfg_path)
        self.assertTrue(verify_password("newpass123", cfg["password_hash"]))


if __name__ == "__main__":
    unittest.main()
