"""审核报告里 API 层缺陷的回归测试（BUG-4 / BUG-8 / BUG-17 / BUG-18）。
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from tests.match_test_support import FakeRequest, load_plugin_module, make_logger

# 必须用插件包内那一份类对象：main.py 里的 except 只认自己导入的类。
_module = load_plugin_module()


class _ApiCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "worldinfo"
        self.store = _module.WorldInfoStore(self.root, logger=make_logger())
        self.plugin = object.__new__(_module.Main)
        self.plugin.store = self.store
        self.plugin.logger = make_logger()
        self.plugin._match_test_busy = False
        self.plugin._match_test_task = None
        self.plugin.config = None

    def request(self, payload=None, query=None):
        fake = FakeRequest(payload, query)
        _module.request = fake
        return fake

    def make_book(self, entries=None, name="书"):
        return self.store.add_book({
            "name": name, "format": "st_entries_array",
            "entries": entries or [],
        })


class EntryDeleteZeroUidTests(_ApiCase):
    """BUG-4：``uid: 0`` 是合法值，不能因为 truthiness 被当成空。"""

    def _book_with_zero_uid(self):
        return self.store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [
                {"uid": "0", "data": {"uid": 0, "key": ["甲"], "content": "第一条"}},
                {"uid": "1", "data": {"uid": 1, "key": ["乙"], "content": "第二条"}},
            ],
            "ui_order": ["1", "0"],
        })

    def test_deleting_uid_zero_works(self):
        book = self._book_with_zero_uid()
        self.request({"book_id": book["id"], "uid": 0})
        result = asyncio.run(self.plugin.api_entry_delete())
        self.assertTrue(result["deleted"])
        remaining = self.store.get_book(book["id"])["entries"]
        self.assertEqual([item["uid"] for item in remaining], ["1"])

    def test_ui_order_is_pruned(self):
        book = self._book_with_zero_uid()
        self.request({"book_id": book["id"], "uid": 0})
        asyncio.run(self.plugin.api_entry_delete())
        self.assertEqual(self.store.get_book(book["id"])["ui_order"], ["1"])

    def test_missing_uid_is_rejected(self):
        book = self._book_with_zero_uid()
        self.request({"book_id": book["id"]})
        result = asyncio.run(self.plugin.api_entry_delete())
        self.assertEqual(result["status"], 400)

    def test_unknown_uid_does_not_rewrite_the_book(self):
        book = self._book_with_zero_uid()
        before = (self.root / "books" / f"{book['id']}.json").read_bytes()
        self.request({"book_id": book["id"], "uid": "nonexistent"})
        result = asyncio.run(self.plugin.api_entry_delete())
        self.assertFalse(result["deleted"])
        after = (self.root / "books" / f"{book['id']}.json").read_bytes()
        self.assertEqual(before, after)


class InvalidIdReturns400Tests(_ApiCase):
    """BUG-8：非法 ID 是用户输入问题，不该变成 500。"""

    def test_book_endpoint_with_illegal_id(self):
        self.request(query={"id": "非法!!", "limit": "20"})
        result = asyncio.run(self.plugin.api_book())
        self.assertEqual(result["status"], 400)

    def test_entry_delete_with_illegal_book_id(self):
        self.request({"book_id": "非法!!", "uid": "0"})
        result = asyncio.run(self.plugin.api_entry_delete())
        self.assertEqual(result["status"], 400)

    def test_book_delete_with_illegal_id(self):
        self.request({"id": "非法!!"})
        result = asyncio.run(self.plugin.api_book_delete())
        self.assertEqual(result["status"], 400)

    def test_export_with_illegal_id(self):
        self.request(query={"id": "非法!!"})
        result = asyncio.run(self.plugin.api_export())
        self.assertEqual(result["status"], 400)

    def test_group_delete_with_illegal_id(self):
        self.request({"id": "非法!!"})
        result = asyncio.run(self.plugin.api_group_delete())
        self.assertEqual(result["status"], 400)

    def test_books_move_with_illegal_group_id(self):
        book = self.make_book()
        self.request({"ids": [book["id"]], "group_id": "非法!!"})
        result = asyncio.run(self.plugin.api_books_move())
        self.assertEqual(result["status"], 400)

    def test_damaged_file_still_reports_409_not_400(self):
        """``DamagedFileError`` 继承 ValueError，不能被误判成 400。"""
        (self.root / "books" / "broken.json").write_text("{", encoding="utf-8")
        self.store.list_books()
        self.request(query={"id": "broken", "limit": "20"})
        result = asyncio.run(self.plugin.api_book())
        self.assertEqual(result["status"], 409)
        self.assertEqual(result["data"]["code"], "DAMAGED_FILE")


class SaveGroupScalarTests(_ApiCase):
    """BUG-8 后半：``order: null`` 不能把新建分组打成 500。"""

    def test_null_order_is_tolerated(self):
        self.request({"name": "新分组", "order": None})
        result = asyncio.run(self.plugin.api_group_save())
        self.assertIn("group", result, result)
        self.assertEqual(result["group"]["name"], "新分组")

    def test_non_numeric_order_is_tolerated(self):
        self.request({"name": "新分组", "order": "abc"})
        result = asyncio.run(self.plugin.api_group_save())
        self.assertIn("group", result, result)


class NewEntryDiffMergeTests(_ApiCase):
    """BUG-17：普通 ST 新建条目不应把整张默认值表写进源 JSON。"""

    def test_new_entry_only_writes_touched_fields(self):
        book = self.make_book()
        self.request({
            "book_id": book["id"],
            "entry": {"key": ["甲"], "content": "正文"},
        })
        result = asyncio.run(self.plugin.api_entry_save())
        self.assertTrue(result["saved"])

        stored = self.store.get_book(book["id"])["entries"][0]["data"]
        self.assertEqual(stored["key"], ["甲"])
        self.assertEqual(stored["content"], "正文")
        # 用户没碰过的字段不应该落盘
        for untouched in ("sticky", "cooldown", "delay", "depth", "role",
                          "preventRecursion", "excludeRecursion", "outletName"):
            self.assertNotIn(untouched, stored, untouched)

    def test_new_entry_keeps_explicit_values(self):
        book = self.make_book()
        self.request({
            "book_id": book["id"],
            "entry": {"key": ["甲"], "content": "正文", "sticky": 5, "disable": True},
        })
        asyncio.run(self.plugin.api_entry_save())
        stored = self.store.get_book(book["id"])["entries"][0]["data"]
        self.assertEqual(stored["sticky"], 5)
        self.assertIs(stored["disable"], True)


class TargetKindTests(_ApiCase):
    """BUG-18.3：只有消息类型段含 "group" 才算群聊。"""

    def test_private_session_with_group_in_id_is_private(self):
        self.request({"umo": "qq:FriendMessage:group_123"})
        result = asyncio.run(self.plugin.api_target_save())
        self.assertEqual(result["target"]["kind"], "private")

    def test_group_message_is_group(self):
        self.request({"umo": "qq:GroupMessage:123"})
        result = asyncio.run(self.plugin.api_target_save())
        self.assertEqual(result["target"]["kind"], "group")

    def test_platform_name_with_group_is_private(self):
        self.request({"umo": "mygroupbot:FriendMessage:1"})
        result = asyncio.run(self.plugin.api_target_save())
        self.assertEqual(result["target"]["kind"], "private")


class MatchTestEmptyBookTests(_ApiCase):
    """BUG-18.4：禁用且无条目的书不该被记成「强制启用」。"""

    def test_empty_disabled_book_is_reported_as_no_entries(self):
        book = self.store.add_book({
            "name": "空书", "format": "st_entries_array", "entries": [],
            "enabled": False,
        })
        self.store.save_book(book, owned=True)
        self.request({"text": "甲", "book_ids": [book["id"]],
                      "include_disabled_books": True})
        result = asyncio.run(self.plugin.api_test())
        self.assertEqual(result["skipped_books"][0]["reason"], "no_entries")
        self.assertEqual(result["summary"]["forced_disabled_books"], [])


class ExportUsesReadOnlyViewTests(_ApiCase):
    """BUG-18.5：单本导出不应多一次整本深拷贝。"""

    def test_export_still_produces_valid_json(self):
        book = self.store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [{"uid": "0", "data": {"key": ["甲"], "content": "正文"}}],
        })
        self.request(query={"id": book["id"]})
        result = asyncio.run(self.plugin.api_export())
        self.assertIn("file", result)
        payload = json.loads(Path(result["file"][0]).read_text(encoding="utf-8"))
        self.assertEqual(payload["entries"][0]["content"], "正文")

    def test_export_does_not_mutate_the_cached_book(self):
        book = self.store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [{"uid": "0", "data": {"key": ["甲"], "content": "正文"}}],
        })
        self.request(query={"id": book["id"]})
        asyncio.run(self.plugin.api_export())
        self.assertEqual(self.store.get_book(book["id"])["entries"][0]["data"]["content"], "正文")


if __name__ == "__main__":
    unittest.main()
