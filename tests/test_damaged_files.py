"""Damaged-data-file isolation.

These tests pin the behaviour that turned a single unreadable JSON file from
"the whole Plugin View is a red error page" into "one book is skipped, a
warning bar explains why, nothing is overwritten".

Design references (archived): `dev/docs/archive/REVIEW-2026-11-21-silent-failures.md` §3,
`dev/docs/archive/OBJECTIONS-2026-11-21-silent-failures.md` X1–X5,
`dev/docs/archive/resolution_2026_11_21_silent_failures.md`.
"""
from __future__ import annotations

import json
import tempfile
import types
import unittest
from pathlib import Path

from core.storage import DamagedFileError, WorldInfoStore, _safe_int


def _make_logger():
    """Record warnings so the "only once" contract is testable."""
    calls = {"warning": [], "debug": []}
    logger = types.SimpleNamespace(
        warning=lambda message, *a, **k: calls["warning"].append(message % a if a else message),
        debug=lambda message, *a, **k: calls["debug"].append(message % a if a else message),
        error=lambda *a, **k: None,
        exception=lambda *a, **k: None,
    )
    return logger, calls


def _book_doc(name: str, *, entries=None) -> dict:
    return {
        "name": name,
        "format": "st",
        "entries": entries if entries is not None else [
            {"uid": "1", "data": {"uid": 1, "key": ["甲"], "content": "正文"}},
        ],
    }


class DamagedFileTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "worldinfo"
        self.logger, self.calls = _make_logger()
        self.store = WorldInfoStore(self.root, logger=self.logger)

    def write_raw(self, name: str, text: str) -> Path:
        path = self.root / name if "/" not in name else self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def book_path(self, stem: str) -> Path:
        return self.root / "books" / f"{stem}.json"


class BookContractTests(DamagedFileTestBase):
    def test_one_bad_book_does_not_hide_good_books(self):
        good = self.store.add_book(_book_doc("好书"))
        self.write_raw("books/broken.json", '{"name": "坏书", "entries": [')

        names = [book["name"] for book in self.store.list_books()]
        self.assertEqual(names, ["好书"])
        damaged = self.store.damaged_files()
        self.assertEqual([item["file"] for item in damaged], ["books/broken.json"])
        self.assertTrue(self.store.is_book_damaged("broken"))
        self.assertFalse(self.store.is_book_damaged(good["id"]))

    def test_entries_of_wrong_type_are_rejected_not_coerced(self):
        for stem, entries in (
            ("str_entries", "oops"),
            ("dict_entries", {"k": "v"}),
            ("str_items", ["x", "y"]),
            ("bad_data", [{"uid": "1", "data": "not-a-dict"}]),
        ):
            with self.subTest(entries=entries):
                self.write_raw(f"books/{stem}.json", json.dumps({"name": stem, "entries": entries}, ensure_ascii=False))
                self.assertIsNone(self.store.get_book_view(stem))
                self.assertIsNone(self.store.get_book_page(stem, offset=0, limit=10))
                self.assertTrue(self.store.is_book_damaged(stem))
                self.assertEqual(
                    [book["id"] for book in self.store.list_books() if book["id"] == stem],
                    [],
                )

    def test_missing_entries_key_is_treated_as_empty(self):
        self.write_raw("books/empty.json", json.dumps({"name": "空"}, ensure_ascii=False))
        book = self.store.get_book_view("empty")
        self.assertIsNotNone(book)
        self.assertEqual(book["entries"], [])
        self.assertFalse(self.store.is_book_damaged("empty"))

    def test_scalar_noise_is_normalised_without_damaging_the_book(self):
        self.write_raw(
            "books/noisy.json",
            json.dumps({"name": ["列表名"], "order": "abc", "entries": []}, ensure_ascii=False),
        )
        book = self.store.get_book_view("noisy")
        self.assertIsNotNone(book)
        self.assertEqual(book["name"], "['列表名']")
        self.assertEqual(book["order"], 0)

    def test_id_mismatch_uses_filename_and_stays_readable(self):
        self.write_raw(
            "books/foo.json",
            json.dumps({**_book_doc("内部 id 不同"), "id": "bar"}, ensure_ascii=False),
        )
        book = self.store.get_book_view("foo")
        self.assertIsNotNone(book)
        self.assertEqual(book["id"], "foo")
        self.assertFalse(self.store.is_book_damaged("foo"))
        # 只提示一次，不重复刷日志
        self.assertEqual(len(self.calls["warning"]), 1)
        self.assertIn("does not match filename", self.calls["warning"][0])

    def test_illegal_filename_is_damaged(self):
        self.write_raw("books/我的世界书.json", json.dumps(_book_doc("非法名"), ensure_ascii=False))
        self.assertEqual(self.store.list_books(), [])
        self.assertTrue(any(item["file"].endswith("我的世界书.json") for item in self.store.damaged_files()))

    def test_damage_record_clears_after_external_repair(self):
        path = self.write_raw("books/later.json", "{")
        self.assertEqual(self.store.list_books(), [])
        self.assertTrue(self.store.is_book_damaged("later"))

        path.write_text(json.dumps(_book_doc("修好了"), ensure_ascii=False), encoding="utf-8")
        names = [book["name"] for book in self.store.list_books()]
        self.assertEqual(names, ["修好了"])
        self.assertFalse(self.store.is_book_damaged("later"))

    def test_damage_record_clears_after_external_delete(self):
        path = self.write_raw("books/gone.json", "{")
        self.store.list_books()
        self.assertTrue(self.store.is_book_damaged("gone"))

        path.unlink()
        self.store.list_books()
        self.assertFalse(self.store.is_book_damaged("gone"))
        self.assertEqual(self.store.damaged_files(), [])

    def test_damaged_book_write_is_blocked(self):
        path = self.write_raw("books/sealed.json", "{")
        # 损坏状态由一次读取建立（真实链路：API 先 get_book 拿到 None 再返回 409）
        self.assertIsNone(self.store.get_book_view("sealed"))
        with self.assertRaises(DamagedFileError):
            self.store.save_book({"id": "sealed", "name": "覆盖", "entries": []})
        # 原文件字节必须原样保留
        self.assertEqual(path.read_text(encoding="utf-8"), "{")

    def test_explicit_delete_still_works_for_damaged_book(self):
        self.write_raw("books/broken.json", "{")
        self.store.list_books()
        self.assertTrue(self.store.is_book_damaged("broken"))
        self.assertTrue(self.store.delete_book("broken"))
        self.assertFalse(self.store.is_book_damaged("broken"))


class ConfigContractTests(DamagedFileTestBase):
    def test_settings_json_syntax_error_falls_back_and_refuses_write(self):
        path = self.write_raw("settings.json", "{")
        self.assertTrue(self.store.get_settings()["enabled"])
        self.assertTrue(self.store.is_damaged_settings())
        with self.assertRaises(DamagedFileError):
            self.store.save_settings({"enabled": False})
        self.assertEqual(path.read_text(encoding="utf-8"), "{")

    def test_settings_json_wrong_top_level_type_is_damaged(self):
        path = self.write_raw("settings.json", "[]")
        self.store.get_settings()
        self.assertTrue(self.store.is_damaged_settings())
        with self.assertRaises(DamagedFileError):
            self.store.save_settings({"enabled": False})
        self.assertEqual(path.read_text(encoding="utf-8"), "[]")

    def test_groups_json_wrong_type_falls_back_and_refuses_write(self):
        path = self.write_raw("groups.json", "{}")
        self.assertEqual(self.store.list_groups(), [])
        with self.assertRaises(DamagedFileError):
            self.store.save_group({"name": "新分组"})
        self.assertEqual(path.read_text(encoding="utf-8"), "{}")

    def test_group_with_bad_order_does_not_break_the_list(self):
        self.write_raw(
            "groups.json",
            json.dumps([{"id": "g1", "name": "组一", "order": "abc"},
                        {"id": "g2", "name": "组二", "order": 2}], ensure_ascii=False),
        )
        groups = self.store.list_groups()
        self.assertEqual([group["id"] for group in groups], ["g1", "g2"])
        self.assertEqual(groups[0]["order"], 0)

    def test_targets_json_array_is_not_overwritten(self):
        path = self.write_raw("targets.json", "[]")
        self.store.list_targets()
        with self.assertRaises(DamagedFileError):
            self.store.register_target({"umo": "qq:GroupMessage:1", "kind": "group"})
        self.assertEqual(path.read_text(encoding="utf-8"), "[]")
        with self.assertRaises(DamagedFileError):
            self.store.unregister_target("qq:GroupMessage:1")

    def test_damaged_targets_does_not_block_book_reads(self):
        book = self.store.add_book(_book_doc("好书"))
        self.write_raw("targets.json", "[]")
        self.assertEqual([item["id"] for item in self.store.list_books()], [book["id"]])


class SessionStateTests(DamagedFileTestBase):
    """Session state is derived data: it must reset, never raise."""

    def test_corrupt_session_state_is_reset_and_overwritten(self):
        import hashlib

        umo = "qq:GroupMessage:1"
        stem = hashlib.sha256(umo.encode("utf-8")).hexdigest()
        path = self.write_raw(f"sessions/{stem}.json", "{")
        self.assertEqual(self.store.get_session_state(umo), {})
        # 派生状态不进损坏清单
        self.assertEqual(self.store.damaged_files(), [])
        self.store.save_session_state(umo, {"turn_index": 2, "entries": {}})
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["turn_index"], 2)

    def test_clear_book_state_survives_corrupt_session_file(self):
        self.write_raw("sessions/broken.json", "{")
        self.store.clear_book_state("book1")  # 不得抛异常


class SettingsFallbackTests(DamagedFileTestBase):
    def test_fallback_supplies_runtime_values_without_writing(self):
        path = self.write_raw("settings.json", "{")
        self.store.get_settings()
        self.store.set_damaged_settings_fallback({"scan_depth": 7, "respect_position_order": True})
        settings = self.store.get_settings()
        self.assertEqual(settings["scan_depth"], 7)
        self.assertTrue(settings["respect_position_order"])
        # fallback 只存内存
        self.assertEqual(path.read_text(encoding="utf-8"), "{")

    def test_fallback_applies_to_other_store_readers(self):
        self.write_raw("settings.json", "{")
        self.write_raw("groups.json", "[]")
        self.store.get_settings()
        self.store.set_damaged_settings_fallback({"respect_position_order": True, "enabled": True})
        # list_books() 内部会读 settings；fallback 必须对它也生效，否则
        # 界面显示的行为会和 AstrBot 面板里配置的不一致。
        self.assertEqual(self.store.list_books(), [])

    def test_fallback_is_dropped_once_the_file_is_repaired(self):
        path = self.write_raw("settings.json", "{")
        self.store.get_settings()
        self.store.set_damaged_settings_fallback({"scan_depth": 7})
        self.assertEqual(self.store.get_settings()["scan_depth"], 7)

        path.write_text(json.dumps({"scan_depth": 2}), encoding="utf-8")
        self.assertEqual(self.store.get_settings()["scan_depth"], 2)


class LoggingTests(DamagedFileTestBase):
    def test_same_damage_warns_only_once(self):
        self.write_raw("books/broken.json", "{")
        for _ in range(5):
            self.store.list_books()
        self.assertEqual(len(self.calls["warning"]), 1)

    def test_changed_reason_warns_again(self):
        path = self.write_raw("books/broken.json", "{")
        self.store.list_books()
        path.write_text("[]", encoding="utf-8")
        self.store.list_books()
        self.assertEqual(len(self.calls["warning"]), 2)


class SafeIntTests(unittest.TestCase):
    """F1：``_safe_int`` 的 ``default`` 必须真正生效。

    旧实现是 ``int(value or 0)``，``None`` / ``""`` 会被 `or` 吃掉变成 0，
    ``True`` 变成 1 —— 于是配置里的 ``scan_depth: null`` 会把扫描深度变成
    0（等于禁用提示词扫描）、``budget_chars: null`` 会把预算变成无限制。
    """

    def test_none_uses_default(self):
        self.assertEqual(_safe_int(None, 24000), 24000)
        self.assertEqual(_safe_int(None, 0), 0)

    def test_empty_string_uses_default(self):
        self.assertEqual(_safe_int("", 3), 3)

    def test_bool_uses_default(self):
        self.assertEqual(_safe_int(True, 3), 3)
        self.assertEqual(_safe_int(False, 3), 3)

    def test_zero_is_still_a_real_zero(self):
        self.assertEqual(_safe_int(0, 3), 0)
        self.assertEqual(_safe_int("0", 3), 0)

    def test_unparsable_uses_default(self):
        self.assertEqual(_safe_int("abc", 7), 7)
        self.assertEqual(_safe_int([], 7), 7)

    def test_normalize_settings_keeps_real_defaults_for_null(self):
        merged = WorldInfoStore._normalize_settings(
            {"budget_chars": None, "scan_depth": "", "max_import_mb": None}
        )
        self.assertEqual(merged["budget_chars"], 24000)
        self.assertEqual(merged["scan_depth"], 3)
        self.assertEqual(merged["max_import_mb"], 100)


class GroupRebindingTests(DamagedFileTestBase):
    """F5 + 悬空 group_id：删组遇到损坏书时不得静默当成「组不存在」。"""

    def test_delete_group_on_damaged_file_raises(self):
        path = self.write_raw("groups.json", "{}")
        self.store.list_groups()
        with self.assertRaises(DamagedFileError):
            self.store.delete_group("g1")
        self.assertEqual(path.read_text(encoding="utf-8"), "{}")

    def test_delete_group_clears_members(self):
        group = self.store.save_group({"name": "组一"})
        book = self.store.add_book({**_book_doc("组内书"), "group_id": group["id"]})
        self.assertTrue(self.store.delete_group(group["id"]))
        reloaded = self.store.get_book(book["id"])
        self.assertIsNone(reloaded["group_id"])

    def test_deleting_group_skips_damaged_member_without_raising(self):
        group = self.store.save_group({"name": "组一"})
        good = self.store.add_book({**_book_doc("好书"), "group_id": group["id"]})
        self.write_raw("books/broken.json", "{")
        self.store.list_books()  # 建立损坏状态

        self.assertTrue(self.store.delete_group(group["id"]))
        self.assertIsNone(self.store.get_book(good["id"])["group_id"])
        # 损坏书跳过的痕迹要留下（debug 级别）
        self.assertTrue(any("damaged book" in message for message in self.calls["debug"]))

    def test_dangling_group_id_is_not_shown_as_a_ghost_group(self):
        """损坏书修好之后仍带着已删除组的 id，不能让它从书库消失。

        前端用 `b.group_id === g.id` 找组、`!b.group_id` 判断顶层；
        group_id 指向不存在的组时两边都不匹配，书会彻底从书库消失。
        """
        path = self.write_raw(
            "books/orphan.json",
            json.dumps({**_book_doc("孤儿书"), "group_id": "gone"}, ensure_ascii=False),
        )
        listed = self.store.list_books()
        self.assertEqual([book["name"] for book in listed], ["孤儿书"])
        self.assertIsNone(listed[0]["group_id"])
        self.assertEqual(listed[0]["group_name"], "")
        # 展示层纠正不应改写文件
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["group_id"], "gone")


if __name__ == "__main__":
    unittest.main()
