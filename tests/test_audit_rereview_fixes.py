"""v2 复审 5 项问题的回归测试。

每一条都对应一个真实的、可复现的失效路径：

* ISSUE-1：批量接口在锁外读快照，会用旧数据覆盖并发提交的修改；
* ISSUE-2：普通 ST 新建条目丢了 ``uid``，数组书重导后 uid 漂移、
  对象书导出成 ``{"1": {}}`` 后无法再导入；
* ISSUE-3：正则结尾与逗号之间有空格时整行被吞成一个无效关键词；
* ISSUE-4：``move_books`` 的分组校验在锁外，存在与 ``delete_group`` 的竞态；
* ISSUE-5：编辑已有分组时传 ``"order": null`` 会把分组踢到列表末尾。
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from core.matcher import _split_key_string
from core.parser import build_export, merge_edited_entry, parse_worldbook
from core.storage import WorldInfoStore

from tests.match_test_support import FakeRequest, load_plugin_module, make_logger

_module = load_plugin_module()


class NewEntryUidTests(unittest.TestCase):
    """ISSUE-2：新建条目必须把分配到的 uid 写进源数据。"""

    def test_merge_alone_drops_uid(self):
        """锁定行为前提：merge_edited_entry 在普通 ST 分支确实跳过 uid。"""
        draft = {"uid": 6, "key": ["甲"], "content": "正文"}
        self.assertNotIn("uid", merge_edited_entry({}, draft, False))

    def test_array_book_round_trip_keeps_uid(self):
        draft = {"uid": 6, "key": ["乙"], "content": "新建"}
        source = merge_edited_entry({}, draft, False)
        source["uid"] = draft["uid"]          # 修复后的写回动作
        book = {
            "name": "arr", "format": "st_entries_array",
            "source_document": {"name": "arr", "entries": []},
            "entries_key": "entries",
            "entries": [
                {"uid": "5", "source_key": None,
                 "data": {"uid": 5, "key": ["甲"], "content": "旧"}},
                {"uid": "6", "source_key": None, "data": source},
            ],
        }
        reparsed = parse_worldbook(
            json.dumps(build_export(book)).encode("utf-8"), "arr.json"
        )
        self.assertEqual([item["uid"] for item in reparsed["entries"]], ["5", "6"])

    def test_root_object_empty_entry_is_still_importable(self):
        """全默认的空条目导出的不能是 ``{}``，否则重导入会报结构错误。"""
        draft = {"uid": 1, "key": [], "content": "", "disable": False}
        source = merge_edited_entry({}, draft, False)
        source["uid"] = draft["uid"]
        book = {
            "name": "root", "format": "st_root_object",
            "source_document": {}, "entries_key": "entries",
            "entries": [{"uid": "1", "source_key": "1", "data": source}],
        }
        exported = build_export(book)
        self.assertEqual(exported, {"1": {"uid": 1}})
        reparsed = parse_worldbook(json.dumps(exported).encode("utf-8"), "root.json")
        self.assertEqual([item["uid"] for item in reparsed["entries"]], ["1"])

    def test_only_uid_is_added_back(self):
        """补 uid 不能顺手把默认值也灌进去（BUG-17 的修复必须保住）。"""
        draft = {"uid": 7, "key": ["甲"], "content": "正文"}
        source = merge_edited_entry({}, draft, False)
        source["uid"] = draft["uid"]
        self.assertEqual(set(source), {"uid", "key", "content"})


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

    def make_book(self, entries=None):
        return self.store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": entries if entries is not None else [
                {"uid": "0", "data": {"uid": 0, "key": ["甲"], "content": "旧内容"}},
            ],
        })


class BulkLockScopeTests(_ApiCase):
    """ISSUE-1：批量接口的读取必须在事务内，否则会用旧快照覆盖并发修改。"""

    def test_bulk_does_not_overwrite_concurrent_save(self):
        book = self.make_book()
        book_id = book["id"]

        orig_transaction = self.store.transaction
        fired = {"done": False}

        def racing_transaction():
            if not fired["done"]:
                fired["done"] = True
                # 模拟：bulk 还没进入事务时，另一个请求保存了新内容
                with orig_transaction():
                    latest = self.store.get_book(book_id)
                    latest["entries"][0]["data"]["content"] = "并发新内容"
                    self.store.save_book(latest, owned=True)
            return orig_transaction()

        self.store.transaction = racing_transaction
        try:
            self.request({"book_id": book_id, "uids": ["0"], "patch": {"disable": True}})
            result = asyncio.run(self.plugin.api_entries_bulk())
        finally:
            self.store.transaction = orig_transaction

        self.assertTrue(result.get("success"), result)
        saved = self.store.get_book(book_id)["entries"][0]["data"]
        # 修复前这里会是 "旧内容"：旧快照把并发保存覆盖掉了
        self.assertEqual(saved["content"], "并发新内容")
        self.assertIs(saved["disable"], True)


class SplitKeyStringSpacingTests(unittest.TestCase):
    """ISSUE-3：正则结尾与逗号之间的空格不应把两段吞成一段。"""

    def test_space_between_regex_and_comma(self):
        self.assertEqual(_split_key_string("/a,b/i , /c,d/m"), ["/a,b/i", "/c,d/m"])
        self.assertEqual(_split_key_string("/foo/i , bar"), ["/foo/i", "bar"])
        self.assertEqual(_split_key_string("/foo/bar,baz/i , plain"),
                         ["/foo/bar,baz/i", "plain"])

    def test_trailing_spaces_are_trimmed(self):
        self.assertEqual(_split_key_string("/only/i   "), ["/only/i"])

    def test_no_space_still_works(self):
        self.assertEqual(_split_key_string("/a,b/i, /c,d/m"), ["/a,b/i", "/c,d/m"])

    def test_plain_text_unaffected(self):
        self.assertEqual(_split_key_string("甲, 乙\n丙"), ["甲", "乙", "丙"])
        self.assertEqual(_split_key_string("a/b,c"), ["a/b", "c"])

    def test_space_inside_pattern_is_not_a_terminator(self):
        """pattern 里的 ``" /"`` 不能被当成结尾。"""
        self.assertEqual(_split_key_string("/a / b/i"), ["/a / b/i"])


class MoveBooksLockTests(unittest.TestCase):
    """ISSUE-4：分组校验必须在锁内，且 save_book 要传 owned=True。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorldInfoStore(Path(self._tmp.name) / "worldinfo")

    def test_move_into_existing_group(self):
        group = self.store.save_group({"name": "组"})
        book = self.store.add_book({"name": "书", "format": "st", "entries": []})
        self.assertEqual(self.store.move_books([book["id"]], group["id"]), 1)
        self.assertEqual(self.store.get_book(book["id"])["group_id"], group["id"])

    def test_move_into_deleted_group_is_rejected(self):
        group = self.store.save_group({"name": "组"})
        book = self.store.add_book({"name": "书", "format": "st", "entries": []})
        self.store.delete_group(group["id"])
        with self.assertRaises(ValueError):
            self.store.move_books([book["id"]], group["id"])
        self.assertIsNone(self.store.get_book(book["id"])["group_id"])

    def test_move_preserves_incremental_order(self):
        group = self.store.save_group({"name": "组"})
        first = self.store.add_book({"name": "一", "format": "st", "entries": []})
        second = self.store.add_book({"name": "二", "format": "st", "entries": []})
        self.store.move_books([first["id"], second["id"]], group["id"])
        orders = [self.store.get_book(item["id"])["order"] for item in (first, second)]
        self.assertEqual(orders, [orders[0], orders[0] + 1], orders)

    def test_move_to_top_level(self):
        group = self.store.save_group({"name": "组"})
        book = self.store.add_book({"name": "书", "format": "st", "entries": [],
                                    "group_id": group["id"]})
        self.assertEqual(self.store.move_books([book["id"]], None), 1)
        self.assertIsNone(self.store.get_book(book["id"])["group_id"])


class SaveGroupOrderTests(unittest.TestCase):
    """ISSUE-5：编辑已有分组时 order=null 不能改变原顺序。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorldInfoStore(Path(self._tmp.name) / "worldinfo")

    def test_null_order_keeps_existing_position(self):
        first = self.store.save_group({"name": "第一组"})
        self.store.save_group({"name": "第二组"})
        self.assertEqual(first["order"], 0)

        updated = self.store.save_group({"id": first["id"], "name": "第一组-新名", "order": None})
        self.assertEqual(updated["name"], "第一组-新名")
        self.assertEqual(updated["order"], 0)

    def test_new_group_with_null_order_goes_last(self):
        self.store.save_group({"name": "一"})
        self.store.save_group({"name": "二"})
        created = self.store.save_group({"name": "三", "order": None})
        self.assertEqual(created["order"], 2)

    def test_explicit_order_is_still_respected(self):
        first = self.store.save_group({"name": "第一组"})
        updated = self.store.save_group({"id": first["id"], "name": "第一组", "order": 7})
        self.assertEqual(updated["order"], 7)

    def test_missing_order_keeps_existing(self):
        first = self.store.save_group({"name": "第一组"})
        updated = self.store.save_group({"id": first["id"], "name": "改名"})
        self.assertEqual(updated["order"], 0)


if __name__ == "__main__":
    unittest.main()
