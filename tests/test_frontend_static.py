"""Task 10 测试：真实前端静态资源服务、i18n 词典键一致性。"""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

from tests.test_httpd import HttpTestCase

PROJECT_ROOT = Path(__file__).resolve().parent.parent

JS_ASSETS = [
    "js/i18n.js",
    "js/i18n-data.js",
    "js/api.js",
    "js/ui.js",
    "js/charts.js",
    "js/app.js",
    "js/terminal.js",
    "js/pages/core.js",
    "js/pages/files.js",
    "js/pages/terminal.js",
    "js/pages/system.js",
    "js/pages/net.js",
    "js/pages/apps.js",
    "js/pages/settings.js",
    "js/i18n-pages/core.js",
    "js/i18n-pages/files.js",
    "js/i18n-pages/terminal.js",
    "js/i18n-pages/system.js",
    "js/i18n-pages/net.js",
    "js/i18n-pages/apps.js",
    "js/i18n-pages/settings.js",
]

CSS_ASSETS = [
    "css/panel.css",
    "css/pages-core.css",
    "css/pages-files.css",
    "css/pages-terminal.css",
    "css/pages-system.css",
    "css/pages-net.css",
    "css/pages-settings.css",
    "css/pages-apps.css",
]

OLD_PLACEHOLDER = (
    "<!doctype html><html><head><title>Ayane Panel</title></head>"
    "<body>Ayane Panel</body></html>"
)


class FrontendStaticTests(HttpTestCase):
    def test_index_serves_real_shell(self):
        for path in ("/", "/index.html"):
            resp = self.request("GET", path)
            self.assertEqual(resp.status, 200, path)
            self.assertIn("text/html", resp.header("Content-Type") or "")
            text = resp.text
            self.assertIn('<div id="app"', text)
            self.assertIn("/static/js/app.js", text)
            self.assertIn("/static/css/panel.css", text)
            self.assertIn("绫音运维面板", text)
            lower = text.lower()
            self.assertIn('charset="utf-8"', lower)
            self.assertIn('name="viewport"', lower)
            self.assertIn("rel=\"icon\"", lower)
            self.assertIn("data:image/svg+xml", lower)
            # Task 3 placeholder must be gone.
            self.assertNotEqual(text.strip(), OLD_PLACEHOLDER)
            self.assertNotIn("<body>Ayane Panel</body>", text)
            self.assertNotIn("<title>Ayane Panel</title>", text)

    def test_static_css_served(self):
        resp = self.request("GET", "/static/css/panel.css")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.header("Content-Type"), "text/css")
        body = resp.text
        self.assertIn("--accent", body)
        self.assertIn('[data-theme="dark"]', body)
        self.assertIn("prefers-reduced-motion", body)
        self.assertIn("@media (max-width: 899px)", body)
        # Focus indicator tokens (light-theme non-text contrast) and switch variants.
        self.assertIn("--focus-ring: #a53a17", body)
        self.assertIn("outline: 2px solid var(--focus-ring)", body)
        self.assertIn("input.switch:checked", body)

    def test_page_styles_linked_and_served(self):
        resp = self.request("GET", "/")
        self.assertEqual(resp.status, 200)
        html = resp.text
        panel_pos = html.index("/static/css/panel.css")
        for group in ("core", "files", "terminal", "system", "net", "settings", "apps"):
            href = f"/static/css/pages-{group}.css"
            self.assertIn(href, html)
            self.assertGreater(html.index(href), panel_pos, href)
        for asset in CSS_ASSETS:
            with self.subTest(asset=asset):
                r = self.request("GET", f"/static/{asset}")
                self.assertEqual(r.status, 200, asset)
                self.assertEqual(r.header("Content-Type"), "text/css", asset)
                self.assertTrue(r.text.strip(), f"{asset} is empty")

    def test_static_js_modules_served(self):
        for asset in JS_ASSETS:
            with self.subTest(asset=asset):
                resp = self.request("GET", f"/static/{asset}")
                self.assertEqual(resp.status, 200, asset)
                self.assertEqual(
                    resp.header("Content-Type"), "text/javascript", asset
                )
                body = resp.text
                self.assertTrue(body.strip(), f"{asset} is empty")
                self.assertNotIn("<!doctype html>", body.lower())

    def test_i18n_data_imports_page_dicts(self):
        resp = self.request("GET", "/static/js/i18n-data.js")
        self.assertEqual(resp.status, 200)
        body = resp.text
        self.assertIn("export const DICT", body)
        for group in ("core", "files", "terminal", "system", "net", "settings", "apps"):
            self.assertIn(f"./i18n-pages/{group}.js", body)

    def test_static_traversal_blocked(self):
        for path in (
            "/static/../config.json",
            "/static/../../config.json",
            "/static/%2e%2e/config.json",
            "/static/..%2fconfig.json",
        ):
            with self.subTest(path=path):
                resp = self.request("GET", path)
                self.assertEqual(resp.status, 404, path)
                self.assertNotIn("password_hash", resp.text)

    def test_unknown_static_asset_is_404(self):
        resp = self.request("GET", "/static/js/does-not-exist.js")
        self.assertEqual(resp.status, 404)

    def test_i18n_keys_node_check(self):
        node = shutil.which("node")
        if not node:
            self.fail("node executable not found on PATH (required for i18n key check)")
        proc = subprocess.run(
            [node, "tests/test_i18n_keys.mjs"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"node tests/test_i18n_keys.mjs failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        self.assertIn("i18n key parity OK", proc.stdout)

    def test_node_frontend_helper_tests(self):
        node = shutil.which("node")
        if not node:
            self.fail("node executable not found on PATH (required for frontend JS tests)")
        for script in ("tests/test_core_pages_helpers.mjs",):
            with self.subTest(script=script):
                proc = subprocess.run(
                    [node, script],
                    cwd=str(PROJECT_ROOT),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"node {script} failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
                )
        proc = subprocess.run(
            [node, "--test", "tests/test_terminal_vt.mjs"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"node --test tests/test_terminal_vt.mjs failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        self.assertRegex(proc.stdout, r"fail 0\b")
        self.assertRegex(proc.stdout, r"pass [1-9]\d*\b")


if __name__ == "__main__":
    unittest.main()
