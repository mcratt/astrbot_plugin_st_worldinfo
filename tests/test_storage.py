import tempfile
import unittest
from pathlib import Path

from core.storage import WorldInfoStore


class StorageTests(unittest.TestCase):
    def test_project_matching_defaults(self):
        """项目自选默认值：与酒馆模块初始变量不同，是有意取舍。"""
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            settings = store.get_settings()
            self.assertFalse(settings["case_sensitive_keys"])
            # 酒馆模块初始变量为 false；插件默认 true，与酒馆随包 settings.json 一致
            self.assertTrue(settings["match_whole_words"])
            saved = store.save_settings({"case_sensitive_keys": True, "match_whole_words": False})
            self.assertTrue(saved["case_sensitive_keys"])
            self.assertFalse(saved["match_whole_words"])

    def test_position_ordering_defaults_off(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            self.assertFalse(store.get_settings()["respect_position_order"])
            self.assertTrue(store.save_settings({"respect_position_order": True})["respect_position_order"])

    def test_delay_scan_policy_defaults_to_safe_and_rejects_unknown(self):
        """非法策略必须回退 safe，不能让配置写错意外启用更宽松的扫描。"""
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            self.assertEqual(store.get_settings()["delay_scan_policy"], "safe")
            self.assertEqual(
                store.save_settings({"delay_scan_policy": "st_release"})["delay_scan_policy"],
                "st_release",
            )
            for bad in ("compat", "", "st", None, 1, ["safe"]):
                saved = store.save_settings({"delay_scan_policy": bad})
                self.assertEqual(saved["delay_scan_policy"], "safe", bad)
            # 未提供该键时不重置已有值
            store.save_settings({"delay_scan_policy": "st_release"})
            self.assertEqual(store.save_settings({})["delay_scan_policy"], "st_release")

    def test_enum_settings_reject_non_string_values_without_raising(self):
        """非字符串的枚举值不能让保存抛 TypeError。"""
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            saved = store.save_settings({
                "name_prefix_mode": ["auto"],
                "default_scope_mode": {"mode": "global"},
            })
            self.assertEqual(saved["name_prefix_mode"], "auto")
            self.assertEqual(saved["default_scope_mode"], "global")

    def test_session_state_isolated_and_entry_state_clears(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_session_state("session-a", {"entries": {"book:uid": {"last_activated_message_count": 3}}})
            store.save_session_state("session-b", {"entries": {"book:other": {"last_activated_message_count": 4}}})
            store.clear_entry_state("book", "uid")
            self.assertNotIn("book:uid", store.get_session_state("session-a").get("entries", {}))
            self.assertIn("book:other", store.get_session_state("session-b").get("entries", {}))
            store.clear_book_state("book")
            self.assertEqual(store.get_session_state("session-b").get("entries", {}), {})

    def test_book_view_is_cached_and_get_book_returns_a_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            book = store.add_book({"name": "Lore", "entries": [
                {"uid": "1", "data": {"uid": 1, "content": "x"}},
            ]})
            view = store.get_book_view(book["id"])
            self.assertIsNotNone(view)
            # Same cached object while the file is untouched.
            self.assertIs(view, store.get_book_view(book["id"]))
            editable = store.get_book(book["id"])
            self.assertIsNot(editable, view)
            editable["name"] = "mutated locally"
            self.assertEqual(store.get_book_view(book["id"])["name"], "Lore")
            # Saving invalidates the cached view.
            store.save_book({**store.get_book(book["id"]), "name": "Renamed"})
            self.assertEqual(store.get_book_view(book["id"])["name"], "Renamed")

    def test_book_view_drops_deleted_books(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            book = store.add_book({"name": "Temp", "entries": []})
            self.assertIsNotNone(store.get_book_view(book["id"]))
            store.delete_book(book["id"])
            self.assertIsNone(store.get_book_view(book["id"]))
            self.assertIsNone(store.get_book(book["id"]))

    def test_ui_order_is_stored_as_book_metadata_only(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            book = store.add_book({
                "name": "Layout",
                "entries": [
                    {"uid": "1", "data": {"uid": 1, "order": 10}},
                    {"uid": "2", "data": {"uid": 2, "order": 20}},
                ],
            })
            saved = store.save_book({**store.get_book(book["id"]), "ui_order": ["2", "1", "2", ""]})
            self.assertEqual(saved["ui_order"], ["2", "1"])
            # 条目数据本身不受影响
            self.assertEqual([item["data"]["order"] for item in saved["entries"]], [10, 20])
            # 视图顺序不会进入导出
            from core.parser import build_export
            exported = build_export(saved)
            self.assertNotIn("ui_order", exported)


if __name__ == "__main__":
    unittest.main()

class ScopeAndTargetTests(unittest.TestCase):
    def test_global_and_selected_scope_matching(self):
        from core.storage import book_applies_to_target, normalize_scope

        global_book = {"scope": {"mode": "global", "target_umos": []}}
        selected_book = {"scope": {"mode": "selected", "target_umos": ["qq:GroupMessage:100", "qq:FriendMessage:200"]}}
        self.assertTrue(book_applies_to_target(global_book, "qq:GroupMessage:999"))
        self.assertTrue(book_applies_to_target(selected_book, "qq:GroupMessage:100"))
        self.assertTrue(book_applies_to_target(selected_book, "qq:FriendMessage:200"))
        self.assertFalse(book_applies_to_target(selected_book, "qq:GroupMessage:999"))
        self.assertFalse(book_applies_to_target(selected_book, ""))
        # 0.4.3 起 normalize_scope() 恒定返回四个键（会话 + 人格两个维度）。
        # 这是有意变更：main.py 的 needs_persona 门控直接读 persona_mode，
        # 缺键会让绑定人格的书静默不生效。
        self.assertEqual(normalize_scope({"mode": "bad", "target_umos": ["x", "x", " "]}), {
            "mode": "global",
            "target_umos": [],
            "persona_mode": "all",
            "persona_ids": [],
        })

    def test_book_scope_save_and_selected_scope_requires_target(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            book = store.add_book({"name": "Lore", "entries": []})
            saved = store.set_book_scope(book["id"], {
                "mode": "selected", "target_umos": ["qq:GroupMessage:100"]
            })
            self.assertEqual(saved["scope"]["mode"], "selected")
            self.assertEqual(saved["scope"]["target_umos"], ["qq:GroupMessage:100"])
            with self.assertRaises(ValueError):
                store.set_book_scope(book["id"], {"mode": "selected", "target_umos": []})
            self.assertTrue(store.set_book_scope(book["id"], {"mode": "global"})["scope"]["mode"] == "global")

    def test_target_registry_deduplicates_and_filters_group_private(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.register_target({"umo": "qq:GroupMessage:100", "kind": "group", "display_name": "测试群"})
            store.register_target({"umo": "qq:GroupMessage:100", "kind": "group", "display_name": "测试群更新"})
            store.register_target({"umo": "qq:FriendMessage:200", "kind": "private", "display_name": "测试用户"})
            self.assertEqual(len(store.list_targets()), 2)
            self.assertEqual(len(store.list_targets(kind="group")), 1)
            self.assertEqual(len(store.list_targets(query="测试用户")), 1)

    def test_new_selected_default_without_targets_falls_back_to_global(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_settings({"default_scope_mode": "selected", "default_scope_umos": []})
            created = store.add_book({"name": "New", "entries": []})
            self.assertEqual(created["scope"], {
            "mode": "global",
            "target_umos": [],
            "persona_mode": "all",
            "persona_ids": [],
        })

    def test_target_registry_avoids_sync_write_on_every_message(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            writes = []
            original_write = store._write_json
            def tracked_write(path, data):
                writes.append(Path(path))
                return original_write(path, data)
            store._write_json = tracked_write
            target = {"umo": "qq:GroupMessage:100", "kind": "group", "group_id": "100", "display_name": "测试群"}
            store.register_target(target)
            self.assertEqual(len(writes), 1)
            store.register_target(target)
            self.assertEqual(len(writes), 1)
            store.register_target({**target, "display_name": "测试群新名称"})
            self.assertEqual(len(writes), 2)
