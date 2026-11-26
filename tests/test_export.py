"""ZIP batch export tests: grouping, folder layout and filename safety."""
import asyncio
import importlib
import json
import sys
import tempfile
import types
import zipfile
from pathlib import Path
from unittest import TestCase

from core.exporter import (
    archive_member_name,
    group_folder_names,
    safe_archive_name,
    write_export_zip,
)


def _book(name, group_id=None, content="body", book_id=None):
    return {
        "id": book_id or name,
        "name": name,
        "group_id": group_id,
        "format": "st_entries_object",
        "entries_key": "entries",
        "source_document": {"name": name, "entries": {}},
        "entries": [{"uid": "1", "data": {"uid": 1, "key": ["k"], "content": content}}],
    }


class SafeArchiveNameTests(TestCase):
    def test_path_separators_and_reserved_characters_are_replaced(self):
        self.assertEqual(safe_archive_name("a/b\\c"), "a_b_c")
        self.assertEqual(safe_archive_name('a<b>c:d"e|f?g*h'), "a_b_c_d_e_f_g_h")

    def test_windows_reserved_names_are_escaped(self):
        # CON.json 在 Windows 上无法创建，必须加前缀避开。
        self.assertEqual(safe_archive_name("CON"), "_CON")
        self.assertEqual(safe_archive_name("lpt1"), "_lpt1")

    def test_trailing_dots_and_spaces_are_stripped(self):
        self.assertEqual(safe_archive_name("book..."), "book")
        self.assertEqual(safe_archive_name("  book  "), "book")

    def test_empty_input_falls_back(self):
        self.assertEqual(safe_archive_name(""), "worldbook")
        self.assertEqual(safe_archive_name(None), "worldbook")
        self.assertEqual(safe_archive_name("..."), "worldbook")

    def test_length_is_bounded(self):
        self.assertEqual(len(safe_archive_name("x" * 500)), 80)

    def test_no_path_traversal_survives(self):
        self.assertNotIn("/", safe_archive_name("../../etc/passwd"))
        self.assertNotIn("\\", safe_archive_name("..\\..\\windows"))


class GroupFolderTests(TestCase):
    def test_group_names_become_folders(self):
        groups = [{"id": "g1", "name": "示例 RP"}, {"id": "g2", "name": "测试组"}]
        self.assertEqual(group_folder_names(groups), {"g1": "示例 RP", "g2": "测试组"})

    def test_duplicate_group_names_get_unique_folders(self):
        groups = [{"id": "g1", "name": "同名"}, {"id": "g2", "name": "同名"}]
        folders = group_folder_names(groups)
        self.assertEqual(folders["g1"], "同名")
        self.assertEqual(folders["g2"], "同名 (2)")

    def test_group_without_name_uses_fallback(self):
        self.assertEqual(group_folder_names([{"id": "g1"}])["g1"], "分组")

    def test_top_level_book_has_no_folder(self):
        folders = group_folder_names([{"id": "g1", "name": "分组甲"}])
        self.assertEqual(archive_member_name(_book("顶层书"), folders), "顶层书.json")
        self.assertEqual(
            archive_member_name(_book("组内书", group_id="g1"), folders),
            "分组甲/组内书.json",
        )

    def test_book_in_unknown_group_falls_back_to_root(self):
        folders = group_folder_names([{"id": "g1", "name": "分组甲"}])
        self.assertEqual(archive_member_name(_book("孤儿", group_id="gone"), folders), "孤儿.json")


class WriteExportZipTests(TestCase):
    def test_zip_contains_grouped_members_and_valid_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.zip"
            books = [
                _book("顶层书", content="top"),
                _book("组内书", group_id="g1", content="inner"),
            ]
            groups = [{"id": "g1", "name": "分组甲"}]
            summary = write_export_zip(books, groups, path)

            self.assertEqual(summary["count"], 2)
            with zipfile.ZipFile(path) as archive:
                self.assertIsNone(archive.testzip())
                names = set(archive.namelist())
                self.assertEqual(names, {"顶层书.json", "分组甲/组内书.json"})
                payload = json.loads(archive.read("分组甲/组内书.json").decode("utf-8"))
                self.assertEqual(payload["entries"]["1"]["content"], "inner")

    def test_duplicate_book_names_are_deduplicated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.zip"
            books = [_book("同名", book_id="a"), _book("同名", book_id="b")]
            write_export_zip(books, [], path)
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(sorted(archive.namelist()), ["同名 (2).json", "同名.json"])

    def test_same_name_in_different_folders_is_not_deduplicated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.zip"
            books = [_book("书", book_id="a"), _book("书", group_id="g1", book_id="b")]
            groups = [{"id": "g1", "name": "分组"}]
            write_export_zip(books, groups, path)
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(sorted(archive.namelist()), ["书.json", "分组/书.json"])

    def test_exported_entry_matches_single_book_export(self):
        from core.parser import dumps_export

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.zip"
            book = _book("对比")
            write_export_zip([book], [], path)
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(archive.read("对比.json").decode("utf-8"), dumps_export(book))

    def test_missing_group_id_key_is_tolerated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.zip"
            book = _book("无组")
            book.pop("group_id")
            summary = write_export_zip([book], None, path)
            self.assertEqual(summary["files"], ["无组.json"])


class BatchExportApiTests(TestCase):
    """Exercise the API handler against a fake store, without AstrBot installed."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()

        def _module(name):
            """Reuse an already-registered fake so both test files agree.

            ``main.py`` holds direct references to the module objects that were
            in ``sys.modules`` when it was imported, so creating a second
            ``astrbot.api.web`` object here would be a silent no-op.
            """
            existing = sys.modules.get(name)
            return existing if existing is not None else types.ModuleType(name)

        astrbot = _module("astrbot")
        api = _module("astrbot.api")
        star = _module("astrbot.api.star")
        web = _module("astrbot.api.web")
        event = _module("astrbot.api.event")
        provider = _module("astrbot.api.provider")
        agents = _module("astrbot.api.agents")

        class _Filter:
            @staticmethod
            def on_llm_request():
                return lambda fn: fn

        class _Star:
            def __init__(self, context=None):
                self.context = context
                self.logger = types.SimpleNamespace(
                    debug=lambda *a, **k: None,
                    warning=lambda *a, **k: None,
                    error=lambda *a, **k: None,
                    exception=lambda *a, **k: None,
                )

        def _file_response(path, **kwargs):
            # 只有 ZIP 才能在测试里直接读取成员；JSON 导出只校验文件名与内容。
            if str(path).endswith(".zip"):
                with zipfile.ZipFile(path) as archive:
                    names = archive.namelist()
            else:
                names = None
            return {"path": str(path), "names": names, **kwargs}

        class _TextPart:
            # 必须与 test_main_api.py 的假实现保持一致：sys.modules 是进程级
            # 单例，两处假实现不能有行为差异。
            def __init__(self, text=""):
                self.text = text
                self.is_temp = False

            def mark_as_temp(self):
                self.is_temp = True
                return self

        event.AstrMessageEvent = type("AstrMessageEvent", (), {})
        event.filter = _Filter()
        provider.ProviderRequest = type("ProviderRequest", (), {})
        star.Context = type("Context", (), {})
        star.Star = _Star
        web.json_response = lambda data: data
        web.error_response = lambda message, status_code=400, data=None: {
            "error": message, "status": status_code, "data": data if data is not None else {},
        }
        web.file_response = _file_response
        web.request = types.SimpleNamespace(query={}, json=None, files=None)
        agents.TextPart = _TextPart

        for name, module in {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.event": event,
            "astrbot.api.provider": provider,
            "astrbot.api.star": star,
            "astrbot.api.web": web,
            "astrbot.api.agents": agents,
        }.items():
            sys.modules[name] = module

        package_name = "worldinfo_export_test_target"
        if package_name not in sys.modules:
            package = types.ModuleType(package_name)
            package.__path__ = [str(Path(__file__).resolve().parents[1])]
            package.__package__ = package_name
            sys.modules[package_name] = package
        cls.module = importlib.import_module(f"{package_name}.main")
        cls.web = web

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.root = Path(self.tmp.name) / f"case{id(self)}"
        self.root.mkdir(parents=True, exist_ok=True)
        books = {
            "b1": _book("组内书", group_id="g1", book_id="b1"),
            "b2": _book("顶层书", book_id="b2"),
        }

        class Store:
            root = self.root

            def get_book_view(self, book_id):
                return books.get(book_id)

            def get_book(self, book_id):
                import copy
                book = books.get(book_id)
                return copy.deepcopy(book) if book else None

            def is_book_damaged(self, book_id):
                # 真实现会区分「不存在」与「损坏」；这批用例只覆盖后者不存在的路径。
                return None

            def list_groups(self):
                return [{"id": "g1", "name": "分组甲"}]

        plugin = object.__new__(self.module.Main)
        plugin.store = Store()
        plugin.logger = types.SimpleNamespace(
            debug=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        )
        self.plugin = plugin

    def _query(self, **params):
        fake = types.SimpleNamespace(query=params)
        self.module.request = fake
        self.web.request = fake
        return fake

    def test_single_book_export_returns_json_file(self):
        self._query(id="b2")
        result = asyncio.run(self.plugin.api_export())
        self.assertEqual(result["filename"], "顶层书.json")
        payload = json.loads(Path(result["path"]).read_text(encoding="utf-8"))
        self.assertEqual(payload["entries"]["1"]["content"], "body")

    def test_batch_export_packs_grouped_books(self):
        self._query(ids="b1,b2")
        result = asyncio.run(self.plugin.api_export_batch())
        self.assertTrue(result["filename"].startswith("worldinfo-export-"))
        self.assertTrue(result["filename"].endswith(".zip"))
        self.assertEqual(sorted(result["names"]), ["分组甲/组内书.json", "顶层书.json"])

    def test_batch_export_requires_ids(self):
        self._query(ids="")
        result = asyncio.run(self.plugin.api_export_batch())
        self.assertEqual(result["status"], 400)
        self.assertIn("请选择", result["error"])

    def test_batch_export_reports_missing_books(self):
        self._query(ids="b1,ghost")
        result = asyncio.run(self.plugin.api_export_batch())
        self.assertEqual(result["names"], ["分组甲/组内书.json"])

    def test_batch_export_fails_when_no_book_resolves(self):
        self._query(ids="ghost1,ghost2")
        result = asyncio.run(self.plugin.api_export_batch())
        self.assertEqual(result["status"], 404)

    def test_batch_export_deduplicates_repeated_ids(self):
        self._query(ids="b2,b2,b1")
        result = asyncio.run(self.plugin.api_export_batch())
        self.assertEqual(sorted(result["names"]), ["分组甲/组内书.json", "顶层书.json"])

    def test_batch_export_rejects_too_many_books(self):
        ids = ",".join(f"b{index}" for index in range(self.module.MAX_BATCH_EXPORT + 1))
        self._query(ids=ids)
        result = asyncio.run(self.plugin.api_export_batch())
        self.assertEqual(result["status"], 400)
        self.assertIn("最多", result["error"])

    def test_prune_exports_removes_only_stale_files(self):
        export_dir = self.root / "exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        stale = export_dir / "old.zip"
        fresh = export_dir / "new.zip"
        stale.write_bytes(b"old")
        fresh.write_bytes(b"new")
        import os
        os.utime(stale, (1, 1))
        self.plugin._prune_exports(export_dir, keep_seconds=60)
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())
