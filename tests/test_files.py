"""Task 6 测试：文件管理核心（files.py）与文件 API（files_api.py）。

- 核心单元测试：列表排序/CJK、读写/二进制拒绝、删除拒根、重命名/新建/删除、
  分片上传与续传、取消、覆盖保护、Range 下载、目录 zip 流、chmod、搜索。
- API 集成测试：真实 HTTP（复用 ``test_httpd.HttpTestCase``），未登录 401、
  登录 + CSRF 后走完 init→chunk→list→download(Range/416)→download-dir→delete。
- 所有文件都在 ``tempfile`` 临时目录内创建并随用例清理，不触碰项目目录。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import random
import stat
import tempfile
import threading
import types
import unittest
import urllib.parse
import zipfile
from pathlib import Path
from unittest import mock

from ayane_panel import files
from ayane_panel.api import files_api
from ayane_panel.errors import ApiError

try:  # discover -s tests 时模块以顶层名导入
    from .test_httpd import HttpTestCase
except ImportError:  # pragma: no cover - 取决于 unittest 的导入方式
    from test_httpd import HttpTestCase

MB = 1024 * 1024


def _join(iterable):
    return b"".join(iterable)


def _is_windows():
    return os.name == "nt"


class FilesCoreTests(unittest.TestCase):
    """files.py 纯核心逻辑测试（独立临时目录 + 临时数据目录）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ayane-files-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.data_dir = self.tmp / "data"
        self.data_dir.mkdir()

    def assertApiError(self, code, fn, *args, **kwargs):
        with self.assertRaises(ApiError) as ctx:
            fn(*args, **kwargs)
        exc = ctx.exception
        self.assertEqual(exc.code, code)
        return exc

    # -- list_dir -------------------------------------------------------

    def test_list_dir_sorted_and_cjk_name(self):
        root = self.tmp / "list"
        (root / "子目录").mkdir(parents=True)
        (root / "B_dir").mkdir()
        (root / "a_dir").mkdir()
        (root / "文件 中文.txt").write_bytes("你好世界".encode("utf-8"))
        (root / "A.txt").write_bytes(b"a")
        (root / "b.txt").write_bytes(b"bb")
        (root / ".hidden").write_bytes(b"h")
        (root / ".ayane-upload-deadbeef.part").write_bytes(b"part")

        res = files.list_dir(str(root))
        self.assertEqual(res["path"], str(root))
        self.assertEqual(res["parent"], str(self.tmp))
        names = [e["name"] for e in res["entries"]]
        self.assertEqual(
            names,
            ["a_dir", "B_dir", "子目录", ".hidden", "A.txt", "b.txt", "文件 中文.txt"],
        )
        by_name = {e["name"]: e for e in res["entries"]}
        for entry in res["entries"]:
            self.assertEqual(
                set(entry.keys()),
                {"name", "path", "is_dir", "size", "mtime", "mode"},
            )
            self.assertEqual(entry["path"], os.path.join(str(root), entry["name"]))
            self.assertIsInstance(entry["is_dir"], bool)
            self.assertIsInstance(entry["size"], int)
            self.assertIsInstance(entry["mtime"], float)
            self.assertIsInstance(entry["mode"], str)
        self.assertTrue(by_name["子目录"]["is_dir"])
        self.assertEqual(by_name["子目录"]["size"], 0)
        cjk = by_name["文件 中文.txt"]
        self.assertFalse(cjk["is_dir"])
        self.assertEqual(cjk["size"], len("你好世界".encode("utf-8")))
        self.assertEqual(cjk["mtime"], os.stat(str(root / "文件 中文.txt")).st_mtime)
        if not _is_windows():
            self.assertEqual(by_name["子目录"]["mode"][0], "d")
            self.assertEqual(cjk["mode"][0], "-")

        # show_hidden=False 隐藏点文件；上传临时文件永远隐藏
        shown = files.list_dir(str(root), show_hidden=False)
        shown_names = [e["name"] for e in shown["entries"]]
        self.assertNotIn(".hidden", shown_names)
        self.assertNotIn(".ayane-upload-deadbeef.part", shown_names)
        self.assertIn("A.txt", shown_names)
        # show_hidden=True 也不显示 .part
        self.assertNotIn(".ayane-upload-deadbeef.part", names)

        # 根目录 parent 为 None；默认路径为空 → 家目录
        root_listing = files.list_dir(os.path.abspath(os.sep))
        self.assertIsNone(root_listing["parent"])
        home_listing = files.list_dir("")
        self.assertEqual(home_listing["path"], os.path.abspath(str(Path.home())))

        # 错误
        self.assertApiError("err.not_found", files.list_dir, str(self.tmp / "nope"))
        self.assertApiError("err.not_dir", files.list_dir, str(root / "A.txt"))
        self.assertApiError("err.invalid_arg", files.list_dir, 123)
        self.assertApiError("err.invalid_arg", files.list_dir, str(root) + "\x00x")

    # -- read / save ----------------------------------------------------

    def test_read_save_and_binary_reject(self):
        path = self.tmp / "note.txt"
        content = "你好 world\n第二行\n"
        self.assertEqual(files.save_text(str(path), content), {})
        self.assertEqual(path.read_text(encoding="utf-8"), content)

        res = files.read_text(str(path))
        self.assertEqual(res["content"], content)
        self.assertFalse(res["truncated"])
        self.assertEqual(res["size"], len(content.encode("utf-8")))

        # 截断读取
        big = self.tmp / "big.txt"
        big.write_bytes(b"0123456789" * 10)
        res = files.read_text(str(big), max_bytes=10)
        self.assertEqual(res["content"], "0123456789")
        self.assertTrue(res["truncated"])
        self.assertEqual(res["size"], 100)

        # 二进制（含 NUL）拒绝
        binary = self.tmp / "bin.dat"
        binary.write_bytes(b"abc\x00def")
        exc = self.assertApiError("err.not_text", files.read_text, str(binary))
        self.assertEqual(exc.status, 400)

        # 目录 / 缺失
        self.assertApiError("err.is_dir", files.read_text, str(self.tmp))
        self.assertApiError("err.not_found", files.read_text, str(self.tmp / "missing"))

        # 非 UTF-8 但无 NUL：按 replace 解码，不报错
        raw = self.tmp / "latin1.txt"
        raw.write_bytes(b"caf\xe9")
        self.assertEqual(files.read_text(str(raw))["content"], "caf\ufffd")

        # save_text 校验
        self.assertApiError("err.is_dir", files.save_text, str(self.tmp), "x")
        self.assertApiError(
            "err.not_found", files.save_text, str(self.tmp / "no" / "f.txt"), "x"
        )
        self.assertApiError("err.invalid_arg", files.save_text, str(path), 123)
        parent_file = self.tmp / "afile"
        parent_file.write_bytes(b"x")
        self.assertApiError(
            "err.not_dir", files.save_text, str(parent_file / "child.txt"), "x"
        )

    def test_save_text_atomic(self):
        path = self.tmp / "atomic.txt"
        path.write_bytes(b"old")
        # 替换失败：原内容保持不变，临时文件被清理，错误映射 err.op_failed
        with mock.patch("ayane_panel.files.os.replace", side_effect=OSError("boom")):
            exc = self.assertApiError("err.op_failed", files.save_text, str(path), "new")
        self.assertEqual(exc.status, 500)
        self.assertEqual(path.read_bytes(), b"old")
        self.assertEqual(
            sorted(p.name for p in self.tmp.iterdir() if p.name.startswith(".ayane-save-")),
            [],
        )
        # 正常覆盖
        files.save_text(str(path), "new")
        self.assertEqual(path.read_text(encoding="utf-8"), "new")
        self.assertEqual(
            sorted(p.name for p in self.tmp.iterdir() if p.name.startswith(".ayane-save-")),
            [],
        )

    # -- delete / root protection ---------------------------------------

    def test_delete_refuses_root(self):
        self.assertApiError("err.invalid_arg", files.delete_paths, ["/"])
        self.assertApiError(
            "err.invalid_arg", files.delete_paths, [os.path.abspath(os.sep)]
        )
        if _is_windows():
            self.assertApiError("err.invalid_arg", files.delete_paths, ["C:\\"])
            self.assertApiError("err.invalid_arg", files.delete_paths, ["C:"])
            drive = os.path.abspath(os.sep)[:2] + "\\"
            self.assertApiError("err.invalid_arg", files.delete_paths, [drive])
        # 混合列表先整体校验：根路径被拒时其它路径也不能被删
        keep = self.tmp / "keep.txt"
        keep.write_bytes(b"keep")
        self.assertApiError("err.invalid_arg", files.delete_paths, [str(keep), "/"])
        self.assertTrue(keep.exists())
        # 非法参数
        self.assertApiError("err.invalid_arg", files.delete_paths, [])
        self.assertApiError("err.invalid_arg", files.delete_paths, "not-a-list")
        self.assertApiError("err.invalid_arg", files.delete_paths, [123])
        # 不存在的路径直接跳过
        self.assertEqual(
            files.delete_paths([str(self.tmp / "does-not-exist")]), {"deleted": 0}
        )

    # -- mkdir / new_file / rename / delete -----------------------------

    def test_rename_mkdir_newfile_delete(self):
        nested = self.tmp / "a" / "b" / "c"
        self.assertEqual(files.mkdir(str(nested)), {})
        self.assertTrue(nested.is_dir())
        self.assertEqual(files.mkdir(str(nested)), {})  # 已存在目录幂等
        f = self.tmp / "existing.txt"
        f.write_bytes(b"x")
        self.assertApiError("err.exists", files.mkdir, str(f))
        self.assertApiError("err.not_dir", files.mkdir, str(f / "child"))

        nf = nested / "new.txt"
        self.assertEqual(files.new_file(str(nf)), {})
        self.assertTrue(nf.exists())
        self.assertEqual(nf.stat().st_size, 0)
        self.assertApiError("err.exists", files.new_file, str(nf))
        self.assertApiError("err.exists", files.new_file, str(nested))
        self.assertApiError(
            "err.not_found", files.new_file, str(self.tmp / "no-dir" / "x.txt")
        )
        self.assertApiError("err.not_dir", files.new_file, str(f / "child.txt"))

        # rename
        src = self.tmp / "old name.txt"
        dst = self.tmp / "新 名称.txt"
        src.write_bytes(b"data")
        self.assertEqual(files.rename(str(src), str(dst)), {})
        self.assertFalse(src.exists())
        self.assertEqual(dst.read_bytes(), b"data")
        self.assertApiError("err.exists", files.rename, str(dst), str(f))
        self.assertApiError(
            "err.not_found", files.rename, str(self.tmp / "missing"), str(self.tmp / "x")
        )
        self.assertApiError("err.invalid_arg", files.rename, "/", str(self.tmp / "x"))
        self.assertApiError("err.invalid_arg", files.rename, str(dst), os.path.abspath(os.sep))
        if _is_windows():
            self.assertApiError("err.invalid_arg", files.rename, str(dst), "C:\\")

        # delete：文件 + 目录树一起删
        tree = self.tmp / "tree"
        (tree / "sub").mkdir(parents=True)
        (tree / "sub" / "x.txt").write_bytes(b"x")
        (tree / "y.txt").write_bytes(b"y")
        res = files.delete_paths([str(dst), str(tree), str(self.tmp / "missing")])
        self.assertEqual(res, {"deleted": 2})
        self.assertFalse(dst.exists())
        self.assertFalse(tree.exists())
        self.assertApiError("err.invalid_arg", files.delete_paths, [str(tree) + "\x00"])

    # -- upload ---------------------------------------------------------

    def test_upload_chunked_and_resume(self):
        updir = self.tmp / "up"
        updir.mkdir()
        payload = random.Random(20270101).randbytes(7 * MB)
        first, second, third = payload[: 3 * MB], payload[3 * MB : 5 * MB], payload[5 * MB :]
        mgr = files.UploadManager(self.data_dir)

        res = mgr.init(str(updir), "big.bin", len(payload))
        uid = res["id"]
        self.assertEqual(res["offset"], 0)
        self.assertEqual(len(uid), 20)
        self.assertEqual(res["part"], f".ayane-upload-{uid}.part")
        part_path = updir / res["part"]
        self.assertTrue(part_path.exists())
        self.assertEqual(part_path.stat().st_size, 0)

        # 注册表持久化到 data/uploads.json
        registry = json.loads((self.data_dir / "uploads.json").read_text("utf-8"))
        self.assertIn(uid, registry)
        entry = registry[uid]
        self.assertEqual(entry["name"], "big.bin")
        self.assertEqual(entry["size"], len(payload))
        self.assertEqual(entry["dir"], os.path.realpath(str(updir)))
        self.assertIn("created", entry)

        r = mgr.chunk(uid, 0, first)
        self.assertEqual(r, {"offset": 3 * MB, "done": False})
        self.assertEqual(part_path.stat().st_size, 3 * MB)

        # 中途 re-init 返回已有 offset（同 id）
        res2 = mgr.init(str(updir), "big.bin", len(payload))
        self.assertEqual(res2["id"], uid)
        self.assertEqual(res2["offset"], 3 * MB)
        # 新实例（模拟进程重启）同样从注册表/part 恢复
        mgr2 = files.UploadManager(self.data_dir)
        info = mgr2.get(uid)
        self.assertIsNotNone(info)
        self.assertEqual(info["offset"], 3 * MB)
        self.assertEqual(info["name"], "big.bin")
        res3 = mgr2.init(str(updir), "big.bin", len(payload))
        self.assertEqual(res3["offset"], 3 * MB)

        # .part 不出现在列表
        self.assertEqual(files.list_dir(str(updir))["entries"], [])

        # 错误偏移 → err.offset_conflict + data.offset
        exc = self.assertApiError("err.offset_conflict", mgr2.chunk, uid, 0, b"x")
        self.assertEqual(exc.status, 409)
        self.assertEqual(exc.data, {"offset": 3 * MB})

        # 超出 size → invalid_arg，且不写入部分数据
        exc = self.assertApiError(
            "err.invalid_arg", mgr2.chunk, uid, 3 * MB, payload[3 * MB :] + b"!"
        )
        self.assertEqual(exc.status, 400)
        self.assertEqual(part_path.stat().st_size, 3 * MB)

        self.assertEqual(mgr2.chunk(uid, 3 * MB, second), {"offset": 5 * MB, "done": False})
        self.assertEqual(mgr2.chunk(uid, 5 * MB, third), {"offset": 7 * MB, "done": True})
        self.assertFalse(part_path.exists())
        final = updir / "big.bin"
        self.assertEqual(final.stat().st_size, 7 * MB)
        self.assertEqual(
            hashlib.sha256(final.read_bytes()).hexdigest(),
            hashlib.sha256(payload).hexdigest(),
        )
        listing = files.list_dir(str(updir))
        self.assertEqual([e["name"] for e in listing["entries"]], ["big.bin"])
        self.assertEqual(listing["entries"][0]["size"], 7 * MB)
        # 完成后注册表清空；再用旧 id 上传 → not_found
        self.assertEqual(
            json.loads((self.data_dir / "uploads.json").read_text("utf-8")), {}
        )
        self.assertApiError("err.not_found", mgr2.chunk, uid, len(payload), b"")

    def test_upload_zero_byte_and_validation(self):
        updir = self.tmp / "up0"
        updir.mkdir()
        mgr = files.UploadManager(self.data_dir)
        res = mgr.init(str(updir), "empty.bin", 0)
        r = mgr.chunk(res["id"], 0, b"")
        self.assertEqual(r, {"offset": 0, "done": True})
        self.assertEqual((updir / "empty.bin").read_bytes(), b"")
        self.assertFalse((updir / res["part"]).exists())

        # init 校验
        for bad_name in ("", ".", "..", "../evil", "a/b", "a\\b", "x\x00y", ".ayane-upload-x.part"):
            self.assertApiError(
                "err.invalid_arg", mgr.init, str(updir), bad_name, 10
            )
        for bad_size in (-1, "10", 1.5, True, None, 64 * 1024 * MB + 1):
            self.assertApiError(
                "err.invalid_arg", mgr.init, str(updir), "ok.bin", bad_size
            )
        self.assertApiError(
            "err.not_found", mgr.init, str(self.tmp / "no-dir"), "ok.bin", 10
        )
        f = self.tmp / "notadir"
        f.write_bytes(b"x")
        self.assertApiError("err.not_dir", mgr.init, str(f), "ok.bin", 10)
        self.assertApiError("err.invalid_arg", mgr.init, 123, "ok.bin", 10)
        # chunk 参数校验
        self.assertApiError("err.invalid_arg", mgr.chunk, "x", -1, b"")
        self.assertApiError("err.invalid_arg", mgr.chunk, "x", True, b"")
        self.assertApiError("err.invalid_arg", mgr.chunk, "x", 0, "str")
        self.assertApiError("err.not_found", mgr.chunk, "unknown-id", 0, b"")
        # init 的 overwrite 必须真布尔（拒绝 "false"/1 等真值强转）
        for bad_overwrite in ("false", "true", "0", 1, 0, None):
            self.assertApiError(
                "err.invalid_arg", mgr.init, str(updir), "ok.bin", 10,
                overwrite=bad_overwrite,
            )
        self.assertFalse((updir / "ok.bin").exists())

    def test_reparse_point_junction_fallback(self):
        plain = self.tmp / "plain.txt"
        plain.write_bytes(b"x")
        # 真实普通条目：非链接、无 reparse 属性 → False
        with os.scandir(self.tmp) as it:
            entry = next(e for e in it if e.name == "plain.txt")
        self.assertFalse(files._is_reparse_or_symlink(entry))
        self.assertFalse(files._is_reparse_or_symlink(str(plain)))
        # 旧版 Python（3.9–3.11）没有 is_junction：靠 lstat 的 reparse 属性（0x400）回退
        old_style = types.SimpleNamespace(is_symlink=lambda: False, path=str(plain))
        with mock.patch(
            "ayane_panel.files.os.lstat",
            return_value=types.SimpleNamespace(st_file_attributes=0x400),
        ):
            self.assertTrue(files._is_reparse_or_symlink(old_style))
            self.assertTrue(files._is_reparse_or_symlink(str(plain)))
        # 非 reparse 属性（普通文件 ARCHIVE=0x20）→ False
        with mock.patch(
            "ayane_panel.files.os.lstat",
            return_value=types.SimpleNamespace(st_file_attributes=0x20),
        ):
            self.assertFalse(files._is_reparse_or_symlink(old_style))
            self.assertFalse(files._is_reparse_or_symlink(str(plain)))
        # Python 3.12+ 的 is_junction() 命中 → True（无需 lstat 属性）
        junction_entry = types.SimpleNamespace(
            is_symlink=lambda: False, is_junction=lambda: True, path=str(plain)
        )
        self.assertTrue(files._is_reparse_or_symlink(junction_entry))
        # is_symlink() 命中 → True
        symlink_entry = types.SimpleNamespace(is_symlink=lambda: True, path=str(plain))
        self.assertTrue(files._is_reparse_or_symlink(symlink_entry))
        # lstat 失败 → 保守视为链接
        with mock.patch(
            "ayane_panel.files.os.lstat", side_effect=OSError("cannot stat")
        ):
            self.assertTrue(files._is_reparse_or_symlink(str(plain)))

        # 调用点生效：search 不下钻、zip 遍历跳过被判定为链接的目录
        root = self.tmp / "reparse-tree"
        (root / "adir").mkdir(parents=True)
        (root / "adir" / "nested.txt").write_bytes(b"n")
        (root / "plain.txt").write_bytes(b"p")
        self.assertEqual(
            [r["rel"] for r in files.search(str(root), "nested")], ["adir/nested.txt"]
        )
        with mock.patch("ayane_panel.files._is_reparse_or_symlink", return_value=True):
            self.assertEqual(files.search(str(root), "nested"), [])
            zf = zipfile.ZipFile(io.BytesIO(_join(files.zip_stream(str(root)))))
            self.assertEqual(zf.namelist(), [])
        zf = zipfile.ZipFile(io.BytesIO(_join(files.zip_stream(str(root)))))
        self.assertEqual(sorted(zf.namelist()), ["adir/", "adir/nested.txt", "plain.txt"])

    def test_upload_cancel_removes_part(self):
        updir = self.tmp / "upc"
        updir.mkdir()
        mgr = files.UploadManager(self.data_dir)
        res = mgr.init(str(updir), "c.bin", 100)
        uid, part_name = res["id"], res["part"]
        mgr.chunk(uid, 0, b"a" * 10)
        part_path = updir / part_name
        self.assertTrue(part_path.exists())
        self.assertEqual(mgr.cancel(uid), {})
        self.assertFalse(part_path.exists())
        self.assertIsNone(mgr.get(uid))
        self.assertEqual(mgr.cancel(uid), {})  # 幂等
        self.assertEqual(mgr.cancel("unknown-id"), {})
        self.assertApiError("err.not_found", mgr.chunk, uid, 0, b"")
        self.assertEqual(
            json.loads((self.data_dir / "uploads.json").read_text("utf-8")), {}
        )

    def test_upload_exists_requires_overwrite(self):
        updir = self.tmp / "upe"
        updir.mkdir()
        target = updir / "exists.txt"
        target.write_bytes(b"old")
        mgr = files.UploadManager(self.data_dir)
        exc = self.assertApiError("err.exists", mgr.init, str(updir), "exists.txt", 3)
        self.assertEqual(exc.status, 409)
        self.assertEqual(files.list_dir(str(updir))["entries"][0]["size"], 3)

        res = mgr.init(str(updir), "exists.txt", 3, overwrite=True)
        self.assertEqual(mgr.chunk(res["id"], 0, b"new"), {"offset": 3, "done": True})
        self.assertEqual(target.read_bytes(), b"new")

        # 目标为目录：即使 overwrite=True 也拒绝
        (updir / "adir").mkdir()
        self.assertApiError("err.exists", mgr.init, str(updir), "adir", 1, overwrite=True)

        # 上传中 part 被外部删除 → 注册表条目被清理，chunk 报 not_found
        res = mgr.init(str(updir), "vanish.bin", 10)
        mgr.chunk(res["id"], 0, b"12345")
        (updir / res["part"]).unlink()
        self.assertIsNone(mgr.get(res["id"]))
        self.assertApiError("err.not_found", mgr.chunk, res["id"], 5, b"67890")

        # 损坏的注册表被忽略（不抛出）
        (self.data_dir / "uploads.json").write_text("not-json", encoding="utf-8")
        fresh = files.UploadManager(self.data_dir)
        self.assertIsNone(fresh.get("whatever"))

    # -- download -------------------------------------------------------

    def test_download_range_cases(self):
        path = self.tmp / "range.bin"
        path.write_bytes(b"0123456789")

        def get(rng, p=path):
            status, headers, it, length = files.download_range(str(p), rng)
            return status, headers, _join(it), length

        status, headers, body, length = get(None)
        self.assertEqual(status, 200)
        self.assertEqual(body, b"0123456789")
        self.assertEqual(length, 10)
        self.assertEqual(headers["Content-Length"], "10")
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertNotIn("Content-Range", headers)

        status, headers, body, length = get("")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"0123456789")

        status, headers, body, length = get("bytes=0-3")
        self.assertEqual(status, 206)
        self.assertEqual(body, b"0123")
        self.assertEqual(length, 4)
        self.assertEqual(headers["Content-Length"], "4")
        self.assertEqual(headers["Content-Range"], "bytes 0-3/10")

        status, headers, body, length = get("bytes=5-")
        self.assertEqual(status, 206)
        self.assertEqual(body, b"56789")
        self.assertEqual(headers["Content-Range"], "bytes 5-9/10")
        self.assertEqual(headers["Content-Length"], "5")

        status, headers, body, length = get("bytes=-4")
        self.assertEqual(status, 206)
        self.assertEqual(body, b"6789")
        self.assertEqual(headers["Content-Range"], "bytes 6-9/10")
        self.assertEqual(headers["Content-Length"], "4")

        # end 超出范围 → 夹取到 total-1
        status, headers, body, length = get("bytes=2-100")
        self.assertEqual(status, 206)
        self.assertEqual(body, b"23456789")
        self.assertEqual(headers["Content-Range"], "bytes 2-9/10")
        self.assertEqual(headers["Content-Length"], "8")

        # 超出总长 → 416
        for rng in (
            "bytes=999999-",
            "bytes=10-12",
            "bytes=10-",
            "bytes=-0",
            "bytes=5-2",
            "bytes=abc",
            "bytes=-",
            "bytes=0-1,3-4",
            "items=0-3",
        ):
            status, headers, body, length = get(rng)
            self.assertEqual(status, 416, rng)
            self.assertEqual(body, b"", rng)
            self.assertEqual(length, 0, rng)
            self.assertEqual(headers["Content-Range"], "bytes */10", rng)
            self.assertEqual(headers["Content-Length"], "0", rng)

        # 空文件：无 Range → 200；任意 Range → 416
        empty = self.tmp / "empty.bin"
        empty.write_bytes(b"")
        status, headers, body, length = get(None, empty)
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(length, 0)
        self.assertEqual(headers["Content-Length"], "0")
        for rng in ("bytes=0-0", "bytes=0-", "bytes=-5"):
            status, headers, body, length = get(rng, empty)
            self.assertEqual(status, 416, rng)
            self.assertEqual(headers["Content-Range"], "bytes */0")
            self.assertEqual(headers["Content-Length"], "0")

        # 大文件分块流式读取完整内容
        big = self.tmp / "big.bin"
        data = random.Random(7).randbytes(200 * 1024 + 123)
        big.write_bytes(data)
        status, headers, body, length = get("bytes=100-", big)
        self.assertEqual(status, 206)
        self.assertEqual(body, data[100:])
        self.assertEqual(length, len(data) - 100)
        self.assertGreater(len(list(files.download_range(str(big), None)[2])), 1)

        # 目录 / 缺失
        self.assertApiError("err.is_dir", files.download_range, str(self.tmp), None)
        self.assertApiError(
            "err.not_found", files.download_range, str(self.tmp / "nope"), None
        )

    # -- zip stream -----------------------------------------------------

    def test_zip_stream_valid_and_skips_parts(self):
        root = self.tmp / "zipsrc"
        (root / "sub" / "deep").mkdir(parents=True)
        (root / "empty").mkdir()
        (root / "sub" / "empty2").mkdir()
        (root / "a.txt").write_bytes(b"alpha")
        (root / "sub" / "b.txt").write_bytes(b"beta")
        (root / "sub" / "deep" / "c 中文.txt").write_bytes("中文内容".encode("utf-8"))
        (root / ".ayane-upload-x.part").write_bytes(b"should be skipped")

        symlink_created = False
        try:
            os.symlink(str(root / "a.txt"), str(root / "link.txt"))
            os.symlink(str(root / "sub"), str(root / "linkdir"))
            symlink_created = True
        except (OSError, NotImplementedError):
            pass

        data = _join(files.zip_stream(str(root)))
        self.assertTrue(data.startswith(b"PK"))
        zf = zipfile.ZipFile(io.BytesIO(data))
        self.assertIsNone(zf.testzip())
        names = set(zf.namelist())
        expected = {
            "a.txt",
            "sub/",
            "sub/b.txt",
            "sub/deep/",
            "sub/deep/c 中文.txt",
            "sub/empty2/",
            "empty/",
        }
        if symlink_created:
            expected_no_links = expected
            self.assertNotIn("link.txt", names)
            self.assertNotIn("linkdir/", names)
            self.assertEqual(names, expected_no_links)
        else:
            self.assertEqual(names, expected)
        self.assertFalse(any(".ayane-upload" in n or n.endswith(".part") for n in names))
        self.assertEqual(zf.read("a.txt"), b"alpha")
        self.assertEqual(zf.read("sub/b.txt"), b"beta")
        self.assertEqual(zf.read("sub/deep/c 中文.txt").decode("utf-8"), "中文内容")
        infos = {i.filename: i for i in zf.infolist()}
        self.assertTrue(infos["empty/"].is_dir())
        self.assertTrue(infos["sub/empty2/"].is_dir())

        # 空目录也能生成合法 zip
        empty_root = self.tmp / "zipempty"
        empty_root.mkdir()
        data = _join(files.zip_stream(str(empty_root)))
        self.assertEqual(zipfile.ZipFile(io.BytesIO(data)).namelist(), [])

        # 校验提前抛错
        self.assertApiError(
            "err.not_found", files.zip_stream, str(self.tmp / "missing-dir")
        )
        self.assertApiError(
            "err.not_dir", files.zip_stream, str(root / "a.txt")
        )
        self.assertApiError("err.invalid_arg", files.zip_stream, 123)

        # 消费者提前关闭：不抛错不挂起，后台线程在 close() 返回前结束
        gen = files.zip_stream(str(root))
        first = next(gen)
        self.assertIsInstance(first, bytes)
        gen.close()
        self.assertEqual(
            [t.name for t in threading.enumerate() if t.name == "ayane-zip" and t.is_alive()],
            [],
        )

        # 后台线程异常传播给生成器（如打包中文件读取/磁盘错误）
        with mock.patch(
            "ayane_panel.files.zipfile.ZipFile", side_effect=OSError("disk full")
        ):
            with self.assertRaises(ApiError) as ctx:
                _join(files.zip_stream(str(root)))
        self.assertEqual(ctx.exception.code, "err.op_failed")
        self.assertEqual(ctx.exception.status, 500)

    # -- search ---------------------------------------------------------

    def test_search_finds_and_limits(self):
        root = self.tmp / "search"
        (root / "A" / "deeper").mkdir(parents=True)
        (root / "sub").mkdir()
        (root / "A" / "FindMe.txt").write_bytes(b"1")
        (root / "A" / "deeper" / "findme-two.log").write_bytes(b"2")
        (root / "sub" / "other.txt").write_bytes(b"3")
        (root / ".ayane-upload-abc.part").write_bytes(b"")
        (root / "searchme").mkdir()
        (root / "searchme" / "nested.txt").write_bytes(b"4")

        results = files.search(str(root), "FINDME")
        rels = sorted(r["rel"] for r in results)
        self.assertEqual(rels, ["A/FindMe.txt", "A/deeper/findme-two.log"])
        for entry in results:
            self.assertEqual(
                set(entry.keys()),
                {"name", "path", "is_dir", "size", "mtime", "mode", "rel"},
            )
            self.assertEqual(
                entry["path"], os.path.join(str(root), *entry["rel"].split("/"))
            )

        self.assertEqual(len(files.search(str(root), "findme", limit=1)), 1)
        self.assertEqual(files.search(str(root), "findme", limit=0), [])
        # 上传临时文件永远不匹配
        self.assertEqual(files.search(str(root), ".part"), [])
        self.assertEqual(files.search(str(root), "ayane-upload"), [])
        # 目录名也匹配；子项按自身名称匹配
        dir_hits = files.search(str(root), "searchme")
        self.assertIn("searchme", [r["rel"] for r in dir_hits])
        nested_hits = files.search(str(root), "nested")
        self.assertEqual([r["rel"] for r in nested_hits], ["searchme/nested.txt"])

        # 深度限制：第 8 层可见，第 9 层不可见
        chain = root
        for i in range(1, 8):
            chain = chain / f"l{i}"
        chain.mkdir(parents=True)
        (chain / "deep8.txt").write_bytes(b"8")
        l8 = chain / "l8"
        l8.mkdir()
        (l8 / "deep9.txt").write_bytes(b"9")
        deep_rels = [r["rel"] for r in files.search(str(root), "deep8")]
        self.assertEqual(len(deep_rels), 1)
        self.assertTrue(deep_rels[0].endswith("/deep8.txt"))
        self.assertEqual(deep_rels[0].count("/"), 7)
        self.assertEqual(files.search(str(root), "deep9"), [])

        # 错误
        self.assertApiError("err.invalid_arg", files.search, str(root), "")
        self.assertApiError("err.invalid_arg", files.search, str(root), "   ")
        self.assertApiError("err.invalid_arg", files.search, str(root), None)
        self.assertApiError("err.not_found", files.search, str(self.tmp / "no-dir"), "x")
        self.assertApiError("err.not_dir", files.search, str(root / "A" / "FindMe.txt"), "x")
        # 省略 root（None/空串）→ 默认目录（用临时目录替身避免扫描真实家目录）
        with mock.patch("ayane_panel.files.default_dir", return_value=str(root)):
            self.assertEqual(
                [r["rel"] for r in files.search(None, "nested")],
                ["searchme/nested.txt"],
            )
            self.assertEqual(
                [r["rel"] for r in files.search("", "findme")],
                ["A/FindMe.txt", "A/deeper/findme-two.log"],
            )

    # -- chmod ----------------------------------------------------------

    def test_chmod_posix_only(self):
        path = self.tmp / "mode.txt"
        path.write_text("x", encoding="utf-8")
        if _is_windows():
            exc = self.assertApiError("err.unsupported", files.chmod, str(path), "600")
            self.assertEqual(exc.status, 501)
        else:
            self.assertEqual(files.chmod(str(path), "600"), {})
            self.assertEqual(stat.S_IMODE(os.stat(str(path)).st_mode), 0o600)
            self.assertEqual(files.chmod(str(path), "0644"), {})
            self.assertEqual(stat.S_IMODE(os.stat(str(path)).st_mode), 0o644)
            self.assertApiError(
                "err.not_found", files.chmod, str(self.tmp / "missing"), "644"
            )
        for bad in ("", "12", "77777", "999", "abc", "0o755", "-1", 755, None):
            self.assertApiError("err.invalid_arg", files.chmod, str(path), bad)

    def test_roots(self):
        roots = files.roots()
        self.assertIsInstance(roots, list)
        self.assertTrue(roots)
        if _is_windows():
            for r in roots:
                self.assertRegex(r, r"^[A-Z]:\\$")
                self.assertTrue(os.path.exists(r))
        else:
            self.assertEqual(roots, ["/"])


class FilesApiTests(HttpTestCase):
    """文件 API 集成测试：真实 HTTP + 登录会话 + CSRF。"""

    def api_url(self, path, params=None):
        if params:
            return path + "?" + urllib.parse.urlencode(params)
        return path

    def test_api_requires_auth_and_upload_roundtrip(self):
        # 未登录一律 401
        for method, url in (
            ("GET", "/api/files/list"),
            ("GET", "/api/files/roots"),
            ("GET", "/api/files/read?path=/"),
            ("GET", "/api/files/search?path=/&q=x"),
            ("GET", "/api/files/download?path=/etc/hosts"),
            ("GET", "/api/files/download-dir?path=/"),
            ("POST", "/api/files/mkdir"),
            ("POST", "/api/files/upload/init"),
            ("POST", "/api/files/upload/chunk?id=x&offset=0"),
        ):
            resp = self.request(method, url, json_body={} if method == "POST" else None)
            self.assertEqual(resp.status, 401, f"{method} {url}")
            self.assertEqual(resp.json()["code"], "err.unauthorized")

        cookie, csrf, _ = self.login()
        work = self.tmp / "api-work"
        work.mkdir()
        (work / ".hidden").write_bytes(b"h")

        # roots
        resp = self.request("GET", "/api/files/roots", cookie=cookie)
        self.assertEqual(resp.status, 200, resp.text)
        roots = resp.json()["data"]["roots"]
        self.assertIsInstance(roots, list)
        self.assertTrue(roots)
        if _is_windows():
            self.assertTrue(all(r.endswith(":\\") for r in roots))
        else:
            self.assertEqual(roots, ["/"])

        # list（省略 path → 家目录；指定目录 → 条目）
        resp = self.request("GET", "/api/files/list", cookie=cookie)
        self.assertEqual(resp.status, 200, resp.text)
        home = resp.json()["data"]
        self.assertEqual(home["path"], os.path.abspath(str(Path.home())))
        self.assertIsInstance(home["entries"], list)
        resp = self.request(
            "GET", self.api_url("/api/files/list", {"path": str(work), "show_hidden": "0"}),
            cookie=cookie,
        )
        self.assertEqual(resp.status, 200, resp.text)
        listing = resp.json()["data"]
        self.assertEqual(listing["path"], os.path.abspath(str(work)))
        self.assertEqual(listing["entries"], [])

        # 未带 CSRF 的写请求 403
        resp = self.request(
            "POST", "/api/files/mkdir", json_body={"path": str(work / "x")}, cookie=cookie
        )
        self.assertEqual(resp.status, 403)
        self.assertEqual(resp.json()["code"], "err.csrf")

        # mkdir / newfile / save / read
        dir1 = work / "dir1"
        resp = self.request(
            "POST", "/api/files/mkdir", json_body={"path": str(dir1)}, cookie=cookie, csrf=csrf
        )
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json(), {"ok": True, "data": {}})
        self.assertTrue(dir1.is_dir())

        nf = dir1 / "新建 文件.txt"
        resp = self.request(
            "POST", "/api/files/newfile", json_body={"path": str(nf)}, cookie=cookie, csrf=csrf
        )
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json(), {"ok": True, "data": {}})
        self.assertTrue(nf.exists())

        text = "第一行\nsecond line\n"
        resp = self.request(
            "POST",
            "/api/files/save",
            json_body={"path": str(nf), "content": text},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json(), {"ok": True, "data": {}})
        self.assertEqual(nf.read_text(encoding="utf-8"), text)

        resp = self.request(
            "GET", self.api_url("/api/files/read", {"path": str(nf)}), cookie=cookie
        )
        self.assertEqual(resp.status, 200, resp.text)
        data = resp.json()["data"]
        self.assertEqual(data["content"], text)
        self.assertFalse(data["truncated"])
        self.assertEqual(data["size"], len(text.encode("utf-8")))

        # 二进制读取 → 400 err.not_text
        binary = work / "bin.dat"
        binary.write_bytes(b"\x00\x01\x02")
        resp = self.request(
            "GET", self.api_url("/api/files/read", {"path": str(binary)}), cookie=cookie
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.json()["code"], "err.not_text")

        # 上传：init → chunk（半截）→ offset 冲突 409 → chunk（完成）
        payload = "".join(f"line {i:04d} 你好\n" for i in range(600)).encode("utf-8")
        uname = "上传 测试.txt"
        resp = self.request(
            "POST",
            "/api/files/upload/init",
            json_body={"dir": str(work), "name": uname, "size": len(payload)},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        init_data = resp.json()["data"]
        uid = init_data["id"]
        self.assertEqual(init_data["offset"], 0)
        self.assertEqual(init_data["part"], f".ayane-upload-{uid}.part")
        split = len(payload) // 2

        chunk_url = self.api_url("/api/files/upload/chunk", {"id": uid, "offset": 0})
        resp = self.request(
            "POST",
            chunk_url,
            body=payload[:split],
            headers={"Content-Type": "application/octet-stream"},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(
            resp.json(), {"ok": True, "data": {"offset": split, "done": False}}
        )

        # 上传中的 .part 不出现在列表
        resp = self.request(
            "GET", self.api_url("/api/files/list", {"path": str(work)}), cookie=cookie
        )
        names = [e["name"] for e in resp.json()["data"]["entries"]]
        self.assertNotIn(init_data["part"], names)
        self.assertIn("dir1", names)
        self.assertIn(".hidden", names)  # 默认 show_hidden=true 显示点文件

        # 错误偏移 → 409 err.offset_conflict + data.offset
        resp = self.request(
            "POST",
            self.api_url("/api/files/upload/chunk", {"id": uid, "offset": 0}),
            body=b"x",
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 409, resp.text)
        conflict = resp.json()
        self.assertEqual(conflict["code"], "err.offset_conflict")
        self.assertEqual(conflict["data"], {"offset": split})

        resp = self.request(
            "POST",
            self.api_url("/api/files/upload/chunk", {"id": uid, "offset": split}),
            body=payload[split:],
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(
            resp.json(),
            {"ok": True, "data": {"offset": len(payload), "done": True}},
        )
        target = work / uname
        self.assertEqual(target.read_bytes(), payload)
        self.assertFalse((work / init_data["part"]).exists())

        # 上传完成后列表可见（含 CJK 名称）
        resp = self.request(
            "GET",
            self.api_url("/api/files/list", {"path": str(work), "show_hidden": "1"}),
            cookie=cookie,
        )
        entries = {e["name"]: e for e in resp.json()["data"]["entries"]}
        self.assertIn(uname, entries)
        self.assertFalse(entries[uname]["is_dir"])
        self.assertEqual(entries[uname]["size"], len(payload))
        self.assertTrue(entries[uname]["is_dir"] is False and entries["dir1"]["is_dir"])

        # download（200 全量）
        dl_url = self.api_url("/api/files/download", {"path": str(target)})
        resp = self.request("GET", dl_url, cookie=cookie)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.body, payload)
        self.assertEqual(resp.header("Content-Type"), "application/octet-stream")
        self.assertEqual(resp.header("Accept-Ranges"), "bytes")
        self.assertEqual(resp.header("Content-Length"), str(len(payload)))
        self.assertIsNone(resp.header("Content-Encoding"))
        cd = resp.header("Content-Disposition")
        self.assertTrue(cd.startswith("attachment;"))
        self.assertIn('filename="', cd)
        self.assertIn("filename*=UTF-8''" + urllib.parse.quote(uname, safe=""), cd)

        # download（Range 206）
        resp = self.request(
            "GET", dl_url, headers={"Range": "bytes=0-9"}, cookie=cookie
        )
        self.assertEqual(resp.status, 206)
        self.assertEqual(resp.body, payload[:10])
        self.assertEqual(resp.header("Content-Range"), f"bytes 0-9/{len(payload)}")
        self.assertEqual(resp.header("Content-Length"), "10")
        self.assertIn("attachment;", resp.header("Content-Disposition"))

        # download（越界 416）
        resp = self.request(
            "GET", dl_url, headers={"Range": "bytes=999999999-"}, cookie=cookie
        )
        self.assertEqual(resp.status, 416)
        self.assertEqual(resp.body, b"")
        self.assertEqual(resp.header("Content-Range"), f"bytes */{len(payload)}")
        self.assertEqual(resp.header("Content-Length"), "0")

        # download 目录 → 400 err.is_dir
        resp = self.request(
            "GET", self.api_url("/api/files/download", {"path": str(dir1)}), cookie=cookie
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.json()["code"], "err.is_dir")

        # download-dir → zip 流（即使客户端接受 gzip 也不压缩）
        zip_url = self.api_url("/api/files/download-dir", {"path": str(dir1)})
        resp = self.request(
            "GET", zip_url, headers={"Accept-Encoding": "gzip"}, cookie=cookie, csrf=csrf
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.header("Content-Type"), "application/zip")
        self.assertIsNone(resp.header("Content-Encoding"))
        cd = resp.header("Content-Disposition")
        self.assertIn('filename="dir1.zip"', cd)
        self.assertIn("filename*=UTF-8''dir1.zip", cd)
        zf = zipfile.ZipFile(io.BytesIO(resp.body))
        self.assertEqual(zf.namelist(), ["新建 文件.txt"])
        self.assertEqual(zf.read("新建 文件.txt"), text.encode("utf-8"))

        # download-dir 文件 → 400 err.not_dir
        resp = self.request(
            "GET", self.api_url("/api/files/download-dir", {"path": str(target)}), cookie=cookie
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.json()["code"], "err.not_dir")

        # search
        resp = self.request(
            "GET",
            self.api_url("/api/files/search", {"path": str(work), "q": "上传"}),
            cookie=cookie,
        )
        self.assertEqual(resp.status, 200, resp.text)
        sdata = resp.json()["data"]
        self.assertEqual(sdata["query"], "上传")
        self.assertEqual(len(sdata["results"]), 1)
        hit = sdata["results"][0]
        self.assertEqual(hit["name"], uname)
        self.assertEqual(hit["rel"], uname)
        self.assertEqual(hit["size"], len(payload))
        resp = self.request(
            "GET", self.api_url("/api/files/search", {"path": str(work), "q": ""}), cookie=cookie
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.json()["code"], "err.invalid_arg")

        # rename
        renamed = dir1 / "renamed.txt"
        resp = self.request(
            "POST",
            "/api/files/rename",
            json_body={"src": str(nf), "dst": str(renamed)},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        self.assertTrue(renamed.exists())
        self.assertFalse(nf.exists())

        # chmod
        resp = self.request(
            "POST",
            "/api/files/chmod",
            json_body={"path": str(renamed), "mode": "644"},
            cookie=cookie,
            csrf=csrf,
        )
        if _is_windows():
            self.assertEqual(resp.status, 501)
            self.assertEqual(resp.json()["code"], "err.unsupported")
        else:
            self.assertEqual(resp.status, 200, resp.text)

        # upload init 参数错误（穿越/非法名）与覆盖保护
        resp = self.request(
            "POST",
            "/api/files/upload/init",
            json_body={"dir": str(work), "name": "../evil.txt", "size": 1},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.json()["code"], "err.invalid_arg")
        resp = self.request(
            "POST",
            "/api/files/upload/init",
            json_body={"dir": str(work), "name": uname, "size": len(payload)},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 409)
        self.assertEqual(resp.json()["code"], "err.exists")

        # upload cancel
        resp = self.request(
            "POST",
            "/api/files/upload/init",
            json_body={"dir": str(work), "name": "cancel.bin", "size": 10},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        cdata = resp.json()["data"]
        part_path = work / cdata["part"]
        self.assertTrue(part_path.exists())
        resp = self.request(
            "POST",
            "/api/files/upload/cancel",
            json_body={"id": cdata["id"]},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json(), {"ok": True, "data": {}})
        self.assertFalse(part_path.exists())
        resp = self.request(
            "POST",
            self.api_url("/api/files/upload/chunk", {"id": cdata["id"], "offset": 0}),
            body=b"x" * 10,
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 404)
        self.assertEqual(resp.json()["code"], "err.not_found")

        # delete（拒绝根 / 正常删除）
        resp = self.request(
            "POST",
            "/api/files/delete",
            json_body={"paths": ["/"]},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.json()["code"], "err.invalid_arg")

        resp = self.request(
            "POST",
            "/api/files/delete",
            json_body={"paths": [str(renamed), str(target)]},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json(), {"ok": True, "data": {"deleted": 2}})
        self.assertFalse(renamed.exists())
        self.assertFalse(target.exists())

        # 审计：写操作均已记录（含失败上传初始化与失败分片）
        entries = self.app.audit.tail(200)
        actions = {e["action"] for e in entries}
        for action in (
            "file.save",
            "file.mkdir",
            "file.newfile",
            "file.rename",
            "file.delete",
            "file.upload.init",
            "file.upload.chunk",
            "file.upload",
            "file.upload.cancel",
        ):
            self.assertIn(action, actions)
        upload_done = [e for e in entries if e["action"] == "file.upload"]
        self.assertTrue(any(e["ok"] and uname in e["target"] for e in upload_done))
        mkdir_entry = [e for e in entries if e["action"] == "file.mkdir"][0]
        self.assertEqual(mkdir_entry["user"], "admin")
        self.assertTrue(mkdir_entry["ok"])
        # 409 偏移冲突的分片失败写入 ok=False 审计（含错误码与目标路径）
        chunk_fail = [
            e for e in entries if e["action"] == "file.upload.chunk" and not e["ok"]
        ]
        self.assertTrue(chunk_fail)
        self.assertTrue(any("err.offset_conflict" in e["detail"] for e in chunk_fail))
        self.assertTrue(
            any(
                os.path.normcase(os.path.realpath(e["target"]))
                == os.path.normcase(os.path.realpath(str(target)))
                for e in chunk_fail
            )
        )
        self.assertTrue(all(e["user"] == "admin" for e in chunk_fail))
        # 非法上传初始化（穿越名）写入 ok=False 审计
        init_fail = [
            e for e in entries if e["action"] == "file.upload.init" and not e["ok"]
        ]
        self.assertTrue(init_fail)
        self.assertTrue(any("../evil.txt" in e["target"] for e in init_fail))

    def test_api_overwrite_strict_parsing(self):
        cookie, csrf, _ = self.login()
        work = self.tmp / "api-overwrite"
        work.mkdir()
        target = work / "exists.txt"
        target.write_bytes(b"old")

        def init(flag):
            return self.request(
                "POST",
                "/api/files/upload/init",
                json_body={
                    "dir": str(work),
                    "name": "exists.txt",
                    "size": 3,
                    "overwrite": flag,
                },
                cookie=cookie,
                csrf=csrf,
            )

        # 字符串 "false"/"0"/false 不得被真值强转成 True 而覆盖既有文件
        for flag in ("false", "FALSE", "0", " false ", False):
            resp = init(flag)
            self.assertEqual(resp.status, 409, f"overwrite={flag!r}: {resp.text}")
            self.assertEqual(resp.json()["code"], "err.exists")
            self.assertEqual(target.read_bytes(), b"old")
        # 其它非布尔值 → 400 err.invalid_arg（且不覆盖）
        for flag in ("invalid", "yes", "", 1, 0, [], {}):
            resp = init(flag)
            self.assertEqual(resp.status, 400, f"overwrite={flag!r}: {resp.text}")
            self.assertEqual(resp.json()["code"], "err.invalid_arg")
            self.assertEqual(target.read_bytes(), b"old")

        def run_chunk(uid, data):
            return self.request(
                "POST",
                self.api_url("/api/files/upload/chunk", {"id": uid, "offset": 0}),
                body=data,
                cookie=cookie,
                csrf=csrf,
            )

        # 字符串 "TRUE" 开启覆盖
        resp = init("TRUE")
        self.assertEqual(resp.status, 200, resp.text)
        resp = run_chunk(resp.json()["data"]["id"], b"new")
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(target.read_bytes(), b"new")
        # 真正的布尔 true 同样接受
        resp = init(True)
        self.assertEqual(resp.status, 200, resp.text)
        resp = run_chunk(resp.json()["data"]["id"], b"NEW")
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(target.read_bytes(), b"NEW")
        # 失败 init 均写 ok=False 审计，成功 init 写 ok=True
        init_entries = [
            e for e in self.app.audit.tail(100) if e["action"] == "file.upload.init"
        ]
        self.assertTrue(any(not e["ok"] for e in init_entries))
        self.assertTrue(any(e["ok"] and "overwrite=True" in e["detail"] for e in init_entries))

    def test_api_upload_replace_failure_is_audited_and_resumable(self):
        cookie, csrf, _ = self.login()
        work = self.tmp / "api-replace"
        work.mkdir()
        target = work / "fail.bin"
        resp = self.request(
            "POST",
            "/api/files/upload/init",
            json_body={"dir": str(work), "name": "fail.bin", "size": 10},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        data = resp.json()["data"]
        uid, part = data["id"], data["part"]
        part_path = work / part

        def chunk(offset, body):
            return self.request(
                "POST",
                self.api_url("/api/files/upload/chunk", {"id": uid, "offset": offset}),
                body=body,
                cookie=cookie,
                csrf=csrf,
            )

        # 字节已追加进 .part 后 os.replace 失败 → 500 err.op_failed，且落 ok=False 审计
        with mock.patch("ayane_panel.files.os.replace", side_effect=OSError("disk full")):
            resp = chunk(0, b"0123456789")
        self.assertEqual(resp.status, 500, resp.text)
        self.assertEqual(resp.json()["code"], "err.op_failed")
        self.assertTrue(part_path.exists())
        self.assertEqual(part_path.stat().st_size, 10)
        self.assertFalse(target.exists())
        entries = self.app.audit.tail(50)
        replace_fail = [
            e
            for e in entries
            if e["action"] == "file.upload.chunk"
            and not e["ok"]
            and os.path.normcase(os.path.realpath(e["target"]))
            == os.path.normcase(os.path.realpath(str(target)))
        ]
        self.assertTrue(replace_fail)
        self.assertIn("err.op_failed", replace_fail[0]["detail"])
        self.assertFalse(
            any(e["action"] == "file.upload" and e["ok"] for e in entries)
        )
        # 分片已完整：空分片续传即可完成最终替换
        resp = chunk(10, b"")
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json()["data"], {"offset": 10, "done": True})
        self.assertEqual(target.read_bytes(), b"0123456789")
        self.assertFalse(part_path.exists())
        done = [
            e
            for e in self.app.audit.tail(20)
            if e["action"] == "file.upload" and e["ok"]
        ]
        self.assertTrue(
            any(
                os.path.normcase(os.path.realpath(e["target"]))
                == os.path.normcase(os.path.realpath(str(target)))
                for e in done
            )
        )

    def test_api_upload_chunk_validation(self):
        cookie, csrf, _ = self.login()
        work = self.tmp / "api-chunks"
        work.mkdir()
        self.assertEqual(files_api.MAX_CHUNK_BYTES, 32 * MB)

        resp = self.request(
            "POST",
            "/api/files/upload/init",
            json_body={"dir": str(work), "name": "v.bin", "size": 20},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        uid = resp.json()["data"]["id"]

        def chunk(params, body=b"x", token=csrf):
            return self.request(
                "POST",
                self.api_url("/api/files/upload/chunk", params),
                body=body,
                cookie=cookie,
                csrf=token,
            )

        # 缺少/非法 offset
        resp = chunk({"id": uid})
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.json()["code"], "err.invalid_arg")
        for bad in ("-1", "abc", ""):
            resp = chunk({"id": uid, "offset": bad})
            self.assertEqual(resp.status, 400, bad)
            self.assertEqual(resp.json()["code"], "err.invalid_arg")
        # 缺少 id
        resp = chunk({"offset": "0"})
        self.assertEqual(resp.status, 400)
        # 未知 id
        resp = chunk({"id": "nope", "offset": "0"})
        self.assertEqual(resp.status, 404)
        self.assertEqual(resp.json()["code"], "err.not_found")
        # 缺 CSRF
        resp = chunk({"id": uid, "offset": "0"}, token=None)
        self.assertEqual(resp.status, 403)
        self.assertEqual(resp.json()["code"], "err.csrf")

        # 单次分片上限（用 mock 收小阈值避免真实传输 32MB）
        with mock.patch.object(files_api, "MAX_CHUNK_BYTES", 10):
            resp = chunk({"id": uid, "offset": "0"}, body=b"0123456789A")
            self.assertEqual(resp.status, 400, resp.text)
            self.assertEqual(resp.json()["code"], "err.invalid_arg")
            # 被拒绝的分片不改变 offset
            resp = chunk({"id": uid, "offset": "0"}, body=b"0123456789")
            self.assertEqual(resp.status, 200, resp.text)
            self.assertEqual(
                resp.json()["data"], {"offset": 10, "done": False}
            )
            resp = chunk({"id": uid, "offset": "10"}, body=b"abcdefghij")
            self.assertEqual(resp.status, 200, resp.text)
            self.assertEqual(
                resp.json()["data"], {"offset": 20, "done": True}
            )
        self.assertEqual((work / "v.bin").read_bytes(), b"0123456789abcdefghij")

    def test_api_other_validation_errors(self):
        cookie, csrf, _ = self.login()
        # 非法路径 / 缺失字段
        cases = [
            ("POST", "/api/files/save", {}, 400, "err.invalid_arg"),
            ("POST", "/api/files/save", {"path": str(self.tmp / "x.txt"), "content": 5}, 400, "err.invalid_arg"),
            ("POST", "/api/files/mkdir", {"path": ""}, 400, "err.invalid_arg"),
            ("POST", "/api/files/newfile", {"path": 12}, 400, "err.invalid_arg"),
            ("POST", "/api/files/delete", {"paths": []}, 400, "err.invalid_arg"),
            ("POST", "/api/files/rename", {"src": str(self.tmp / "a")}, 400, "err.invalid_arg"),
            ("POST", "/api/files/chmod", {"path": str(self.tmp / "a"), "mode": "zz"}, 400, "err.invalid_arg"),
            ("POST", "/api/files/upload/init", {"dir": str(self.tmp), "name": "a", "size": -5}, 400, "err.invalid_arg"),
            ("POST", "/api/files/upload/cancel", {"id": 1}, 400, "err.invalid_arg"),
        ]
        for method, url, body, status, code in cases:
            resp = self.request(method, url, json_body=body, cookie=cookie, csrf=csrf)
            self.assertEqual(resp.status, status, f"{url} {body} -> {resp.text}")
            self.assertEqual(resp.json()["code"], code, f"{url} {body} -> {resp.text}")

        # 读取不存在的文件
        resp = self.request(
            "GET",
            self.api_url("/api/files/read", {"path": str(self.tmp / "missing")}),
            cookie=cookie,
        )
        self.assertEqual(resp.status, 404)
        self.assertEqual(resp.json()["code"], "err.not_found")
        # 缺少 path 的 GET
        for url in ("/api/files/read", "/api/files/download", "/api/files/download-dir"):
            resp = self.request("GET", url, cookie=cookie)
            self.assertEqual(resp.status, 400, url)
            self.assertEqual(resp.json()["code"], "err.invalid_arg", url)
        # chmod / upload init 失败也写审计 ok=false
        resp = self.request(
            "POST",
            "/api/files/chmod",
            json_body={"path": str(self.tmp / "a"), "mode": "zz"},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 400)
        entries = self.app.audit.tail(50)
        chmod_entries = [e for e in entries if e["action"] == "file.chmod"]
        self.assertTrue(chmod_entries)
        self.assertFalse(chmod_entries[0]["ok"])


if __name__ == "__main__":
    unittest.main()
