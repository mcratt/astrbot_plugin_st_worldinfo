"""Group storage and effective-scope resolution tests."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.storage import WorldInfoStore, book_applies_to_target, resolve_book_scope

PRIVATE = "qq:PrivateMessage:10086"
GROUP = "qq:GroupMessage:20001"


class GroupScopeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = WorldInfoStore(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_group_scope_overrides_book_scope(self):
        group = self.store.save_group({
            "name": "私聊专用",
            "scope": {"mode": "selected", "target_umos": [PRIVATE]},
        })
        book = self.store.add_book({
            "name": "全局书",
            "scope": {"mode": "global"},
            "group_id": group["id"],
        })
        groups = {group["id"]: group}

        self.assertFalse(book_applies_to_target(book, GROUP, groups))
        self.assertTrue(book_applies_to_target(book, PRIVATE, groups))

        scope, source = resolve_book_scope(book, groups)
        self.assertEqual(source, "group")
        self.assertEqual(scope["target_umos"], [PRIVATE])

    def test_group_without_scope_inherits_book(self):
        group = self.store.save_group({"name": "未设范围"})
        book = self.store.add_book({
            "name": "私聊书",
            "scope": {"mode": "selected", "target_umos": [PRIVATE]},
            "group_id": group["id"],
        })
        groups = {group["id"]: group}

        self.assertTrue(book_applies_to_target(book, PRIVATE, groups))
        self.assertFalse(book_applies_to_target(book, GROUP, groups))
        _scope, source = resolve_book_scope(book, groups)
        self.assertEqual(source, "book")

    def test_leaving_group_restores_book_scope(self):
        group = self.store.save_group({
            "name": "全局组",
            "scope": {"mode": "global"},
        })
        book = self.store.add_book({
            "name": "私聊书",
            "scope": {"mode": "selected", "target_umos": [PRIVATE]},
            "group_id": group["id"],
        })
        self.store.move_books([book["id"]], None)

        reloaded = self.store.get_book(book["id"])
        self.assertIsNone(reloaded["group_id"])
        self.assertTrue(book_applies_to_target(reloaded, PRIVATE, {}))
        self.assertFalse(book_applies_to_target(reloaded, GROUP, {}))

    def test_delete_group_returns_books_to_top_and_keeps_order(self):
        group = self.store.save_group({"name": "临时组", "scope": {"mode": "global"}})
        first = self.store.add_book({"name": "书一", "group_id": group["id"]})
        second = self.store.add_book({"name": "书二", "group_id": group["id"]})

        self.assertTrue(self.store.delete_group(group["id"]))
        self.assertEqual(self.store.list_groups(), [])

        reloaded_first = self.store.get_book(first["id"])
        reloaded_second = self.store.get_book(second["id"])
        self.assertIsNone(reloaded_first["group_id"])
        self.assertIsNone(reloaded_second["group_id"])
        self.assertEqual(reloaded_first["order"], first["order"])
        self.assertEqual(reloaded_second["order"], second["order"])

    def test_move_books_appends_to_target_group(self):
        group = self.store.save_group({"name": "目标组"})
        book_a = self.store.add_book({"name": "A"})
        book_b = self.store.add_book({"name": "B"})

        moved = self.store.move_books([book_a["id"], book_b["id"]], group["id"])
        self.assertEqual(moved, 2)

        listed = {item["id"]: item for item in self.store.list_books()}
        self.assertEqual(listed[book_a["id"]]["group_id"], group["id"])
        self.assertEqual(listed[book_a["id"]]["group_name"], "目标组")
        self.assertEqual(listed[book_b["id"]]["order"], listed[book_a["id"]]["order"] + 1)

    def test_selected_group_scope_requires_targets(self):
        with self.assertRaises(ValueError):
            self.store.save_group({
                "name": "空范围",
                "scope": {"mode": "selected", "target_umos": []},
            })

    def test_reorder_groups(self):
        first = self.store.save_group({"name": "一", "order": 0})
        second = self.store.save_group({"name": "二", "order": 1})
        third = self.store.save_group({"name": "三", "order": 2})

        ordered = self.store.reorder_groups([third["id"], first["id"], second["id"]])
        self.assertEqual([item["id"] for item in ordered], [third["id"], first["id"], second["id"]])
        self.assertEqual([item["order"] for item in ordered], [0, 1, 2])

    def test_move_books_rejects_unknown_group(self):
        book = self.store.add_book({"name": "书"})
        with self.assertRaises(ValueError):
            self.store.move_books([book["id"]], "missing-group")


if __name__ == "__main__":
    unittest.main()
