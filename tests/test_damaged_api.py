"""API-layer contract for damaged data files.

The storage layer already refuses to read or overwrite a damaged file; this file
pins what the WebUI handlers report, because the previous behaviour (a generic
``404 世界书不存在``) made a corrupt file look like a deleted one, and
``api_book_save`` would happily create a duplicate book next to it.
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from core.storage import WorldInfoStore

from tests.match_test_support import FakeRequest, load_plugin_module, make_logger

# 必须用插件包内那一份类对象：main.py 里的 except 只认自己导入的那个类。
_module = load_plugin_module()
WorldInfoStore = _module.WorldInfoStore


class DamagedApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = _module
        cls.web = cls.module.__dict__.get("json_response") is not None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "worldinfo"
        self.store = WorldInfoStore(self.root, logger=make_logger())
        self.plugin = object.__new__(self.module.Main)
        self.plugin.store = self.store
        self.plugin.logger = make_logger()
        self.plugin._match_test_busy = False
        self.plugin._match_test_task = None
        self.plugin.config = None

    def _request(self, payload=None, query=None):
        fake = FakeRequest(payload, query)
        self.module.request = fake
        return fake

    def _damage(self, stem: str) -> None:
        (self.root / "books" / f"{stem}.json").write_text("{", encoding="utf-8")

    # ---------------- health endpoint ----------------

    def test_damaged_endpoint_lists_relative_paths(self):
        self._damage("broken")
        self.store.list_books()
        self._request()
        result = asyncio.run(self.plugin.api_damaged())
        self.assertEqual([item["file"] for item in result["damaged"]], ["books/broken.json"])
        self.assertNotIn(str(self.root), json.dumps(result))

    def test_damaged_endpoint_is_empty_when_healthy(self):
        self.store.add_book({"name": "好", "format": "st", "entries": []})
        self.store.list_books()
        self._request()
        self.assertEqual(asyncio.run(self.plugin.api_damaged()), {"damaged": []})

    # ---------------- 404 vs 409 ----------------

    def test_reading_a_damaged_book_reports_409(self):
        self._damage("broken")
        self._request(query={"id": "broken", "limit": "20"})
        result = asyncio.run(self.plugin.api_book())
        self.assertEqual(result["status"], 409)
        self.assertEqual(result["data"]["code"], "DAMAGED_FILE")
        self.assertIn("books/broken.json", result["error"])

    def test_reading_a_missing_book_still_reports_404(self):
        self._request(query={"id": "nope", "limit": "20"})
        result = asyncio.run(self.plugin.api_book())
        self.assertEqual(result["status"], 404)

    def test_exporting_a_damaged_book_reports_409(self):
        self._damage("broken")
        self.store.get_book_view("broken")
        self._request(query={"id": "broken"})
        result = asyncio.run(self.plugin.api_export())
        self.assertEqual(result["status"], 409)

    def test_batch_export_reports_damaged_books(self):
        self._damage("broken")
        self.store.get_book_view("broken")
        self._request(query={"ids": "broken"})
        result = asyncio.run(self.plugin.api_export_batch())
        self.assertEqual(result["status"], 409)
        self.assertEqual(result["data"]["code"], "DAMAGED_FILE")

    def test_entry_save_on_damaged_book_reports_409(self):
        self._damage("broken")
        self.store.get_book_view("broken")
        self._request({"book_id": "broken", "uid": "1", "entry": {"content": "x"}})
        result = asyncio.run(self.plugin.api_entry_save())
        self.assertEqual(result["status"], 409)

    # ---------------- write guards ----------------

    def test_saving_a_damaged_book_does_not_create_a_duplicate(self):
        self._damage("broken")
        self.store.get_book_view("broken")
        before = len(list((self.root / "books").glob("*.json")))
        self._request({"id": "broken", "name": "重命名"})
        result = asyncio.run(self.plugin.api_book_save())
        self.assertEqual(result["status"], 409)
        self.assertEqual(len(list((self.root / "books").glob("*.json"))), before)

    def test_settings_save_on_damaged_file_reports_409(self):
        (self.root / "settings.json").write_text("[]", encoding="utf-8")
        self.store.get_settings()
        self._request({"enabled": False})
        result = asyncio.run(self.plugin.api_settings_save())
        self.assertEqual(result["status"], 409)
        self.assertEqual((self.root / "settings.json").read_text(encoding="utf-8"), "[]")

    def test_target_save_on_damaged_registry_reports_409(self):
        (self.root / "targets.json").write_text("[]", encoding="utf-8")
        self.store.list_targets()
        self._request({"umo": "qq:GroupMessage:1"})
        result = asyncio.run(self.plugin.api_target_save())
        self.assertEqual(result["status"], 409)

    def test_group_save_on_damaged_file_reports_409(self):
        (self.root / "groups.json").write_text("{}", encoding="utf-8")
        self.store.list_groups()
        self._request({"name": "新分组"})
        result = asyncio.run(self.plugin.api_group_save())
        self.assertEqual(result["status"], 409)

    def test_group_delete_on_damaged_file_reports_409(self):
        """F5：``delete_group`` 不能在损坏时静默回 200 deleted=false。"""
        path = self.root / "groups.json"
        path.write_text("{}", encoding="utf-8")
        self.store.list_groups()
        self._request({"id": "g1"})
        result = asyncio.run(self.plugin.api_group_delete())
        self.assertEqual(result["status"], 409)
        self.assertEqual(result["data"]["code"], "DAMAGED_FILE")
        self.assertEqual(path.read_text(encoding="utf-8"), "{}")

    def test_entry_save_on_damaged_file_reports_409(self):
        """F3：``api_entry_save`` 也要和其他写接口一样返回 409 而不是 500。

        正常流程下 ``get_book`` 会先失败并返回 409，所以这里直接把
        ``save_book`` 换成会抛异常的桩，锁定「写阶段也捕获」这一点。
        """
        book = self.store.add_book({
            "name": "好", "format": "st", "entries": [
                {"uid": "1", "data": {"uid": 1, "key": ["甲"], "content": "x"}},
            ],
        })

        def boom(*args, **kwargs):
            raise _module.DamagedFileError("books/book1.json", "人为触发")

        self.store.save_book = boom
        self._request({"book_id": book["id"], "uid": "1", "entry": {"content": "改"}})
        result = asyncio.run(self.plugin.api_entry_save())
        self.assertEqual(result["status"], 409)
        self.assertEqual(result["data"]["code"], "DAMAGED_FILE")

    # ---------------- startup ----------------

    def test_startup_keeps_damaged_settings_bytes(self):
        path = self.root / "settings.json"
        path.write_text("{", encoding="utf-8")

        class NativeConfig(dict):
            def save_config(self):
                pass

        self.plugin.config = NativeConfig({"scan_depth": 7, "respect_position_order": True})
        self.plugin._initialize_settings_config()

        # 原文件一字未改
        self.assertEqual(path.read_text(encoding="utf-8"), "{")
        # 但运行值来自 AstrBot 原生配置，不是 DEFAULT_SETTINGS
        settings = self.store.get_settings()
        self.assertEqual(settings["scan_depth"], 7)
        self.assertTrue(settings["respect_position_order"])

    def test_startup_mirrors_config_when_file_is_healthy(self):
        class NativeConfig(dict):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.saves = 0

            def save_config(self):
                self.saves += 1

        self.plugin.config = NativeConfig({"scan_depth": 4})
        self.plugin._initialize_settings_config()
        self.assertEqual(self.store.get_settings()["scan_depth"], 4)


class DamagedHookTests(unittest.TestCase):
    """The LLM hook must never raise because of a damaged auxiliary file."""

    @classmethod
    def setUpClass(cls):
        cls.module = _module

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "worldinfo"
        self.store = WorldInfoStore(self.root, logger=make_logger())
        self.plugin = object.__new__(self.module.Main)
        self.plugin.store = self.store
        self.plugin.logger = make_logger()
        self.plugin.config = None

    def _event(self):
        return type("Event", (), {
            "unified_msg_origin": "qq:GroupMessage:1",
            "message_obj": type("Msg", (), {"type": "GroupMessage", "group_id": "1",
                                            "platform_name": "qq", "session_id": "1"})(),
            "get_group_id": lambda self: "1",
            "get_sender_id": lambda self: "2",
            "get_sender_name": lambda self: "成员",
            "get_platform_name": lambda self: "qq",
        })()

    def _request(self, prompt="甲"):
        return type("Req", (), {
            "system_prompt": "s", "contexts": [], "prompt": prompt,
            "extra_user_content_parts": [],
        })()

    def test_damaged_targets_registry_does_not_break_injection(self):
        self.store.add_book({
            "name": "好", "format": "st", "enabled": True,
            "scope": {"mode": "global", "target_umos": []},
            "entries": [{"uid": "1", "data": {"uid": 1, "key": ["甲"], "content": "正文"}}],
        })
        (self.root / "targets.json").write_text("[]", encoding="utf-8")

        request = self._request()
        asyncio.run(self.plugin.inject_world_info(self._event(), request))
        self.assertEqual(len(request.extra_user_content_parts), 1)
        self.assertIn("正文", request.extra_user_content_parts[0].text)

    def test_damaged_book_is_skipped_while_good_book_still_injects(self):
        good = self.store.add_book({
            "name": "好", "format": "st", "enabled": True,
            "scope": {"mode": "global", "target_umos": []},
            "entries": [{"uid": "1", "data": {"uid": 1, "key": ["甲"], "content": "正文"}}],
        })
        (self.root / "books" / "broken.json").write_text("{", encoding="utf-8")

        request = self._request()
        asyncio.run(self.plugin.inject_world_info(self._event(), request))
        text = request.extra_user_content_parts[0].text
        self.assertIn("正文", text)
        self.assertTrue(self.store.is_book_damaged("broken"))
        self.assertFalse(self.store.is_book_damaged(good["id"]))


if __name__ == "__main__":
    unittest.main()
