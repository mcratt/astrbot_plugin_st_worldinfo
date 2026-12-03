"""v0.4.2 上线前全量审核（`dev/docs/archive/audit_report_v0_4_2_prerelease.md`）的回归测试。

一个断言点锁一条边界。**未实施的条目在这里不出现**，理由见
`dev/docs/archive/resolution_2026_11_23_audit_v0_4_2.md`。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

from core import matcher, runtime
from core.exporter import write_export_zip
from core.parser import (
    build_export,
    dumps_export,
    merge_edited_entry,
    normalize_entry,
    numeric_position,
    parse_worldbook,
)
from core.positions import entry_position
from core.storage import DamagedFileError, WorldInfoStore

from tests.match_test_support import load_plugin_module, make_logger

ROOT = Path(__file__).resolve().parents[1]
_module = load_plugin_module()


# ---------------------------------------------------------------------------
# P1-1 / P1-2 / P2-11 · extensions.position 有效性
# ---------------------------------------------------------------------------


class ExtensionPositionValidityTests(unittest.TestCase):
    """`extensions.position: null` 不得遮住顶层有效位置。

    外部工具会导出 `"extensions": {"position": null}`（非有限浮点清洗后也会
    变成 None）。旧代码只看 `"position" in extensions`，于是 None 覆盖了顶层
    的 "before_char"，运行时位置从 0 变成 1。
    """

    def test_null_extension_does_not_shadow_top_level(self):
        entry = {
            "id": 1, "keys": ["hero"], "position": "before_char",
            "extensions": {"position": None},
        }
        norm = normalize_entry(entry, character_book=True)
        self.assertEqual(norm["position"], "before_char")
        self.assertEqual(entry_position(entry, True), 0)
        self.assertEqual(entry_position(norm, True), 0)

    def test_numeric_extension_still_wins(self):
        entry = {"id": 1, "keys": ["hero"], "position": "before_char",
                 "extensions": {"position": 4}}
        self.assertEqual(normalize_entry(entry, character_book=True)["position"], 4)

    def test_merge_position_none_clears_both_stores(self):
        cases = [
            ({"id": 1, "keys": ["hero"]}, {"id": 1, "keys": ["hero"]}),
            ({"id": 1, "keys": ["hero"], "position": 0}, {"id": 1, "keys": ["hero"]}),
            (
                {"id": 1, "keys": ["hero"], "position": "before_char",
                 "extensions": {"position": 4}},
                {"id": 1, "keys": ["hero"], "extensions": {}},
            ),
        ]
        for original, expected in cases:
            with self.subTest(original=original):
                merged = merge_edited_entry(
                    original, {"position": None}, character_book=True
                )
                self.assertEqual(merged, expected)
                self.assertNotIn("position", merged.get("extensions") or {})

    def test_equivalent_default_is_not_materialised(self):
        merged = merge_edited_entry(
            {"id": 1, "keys": ["hero"]}, {"position": 1}, character_book=True
        )
        self.assertEqual(merged, {"id": 1, "keys": ["hero"]})

    def test_revision_sees_top_level_change_behind_null_extension(self):
        key = WorldInfoStore._entry_order_key
        before = key(
            {"uid": "1", "data": {"keys": ["a"], "position": "before_char",
                                  "extensions": {"position": None}}},
            character_book=True,
        )
        after = key(
            {"uid": "1", "data": {"keys": ["a"], "position": "after_char",
                                  "extensions": {"position": None}}},
            character_book=True,
        )
        self.assertNotEqual(before, after)

    def test_numeric_position_accepts_integral_floats(self):
        self.assertEqual(numeric_position(4.0), 4)
        self.assertIsNone(numeric_position(4.5))
        self.assertIsNone(numeric_position(True))
        self.assertIsNone(numeric_position(float("inf")))
        self.assertEqual(numeric_position("after_char"), 1)


# ---------------------------------------------------------------------------
# P1-3 · 混合 V2 条目的 caseSensitive 顶层遮蔽
# ---------------------------------------------------------------------------


class MixedCaseSensitiveTests(unittest.TestCase):
    def test_top_level_camel_no_longer_shadows(self):
        original = {"id": 1, "keys": ["hero"], "caseSensitive": False,
                    "case_sensitive": True}
        merged = merge_edited_entry(original, {"caseSensitive": True}, character_book=True)
        self.assertNotIn("caseSensitive", merged)
        self.assertIs(normalize_entry(merged, character_book=True)["caseSensitive"], True)

    def test_clear_also_drops_extension_snake(self):
        original = {"id": 1, "keys": ["hero"], "case_sensitive": True,
                    "extensions": {"case_sensitive": False}}
        merged = merge_edited_entry(original, {"caseSensitive": None}, character_book=True)
        self.assertNotIn("case_sensitive", merged.get("extensions") or {})
        self.assertIsNone(normalize_entry(merged, character_book=True)["caseSensitive"])

    def test_extension_camel_migrates_in_place(self):
        original = {"id": 1, "keys": ["a"], "extensions": {"caseSensitive": True}}
        merged = merge_edited_entry(original, {"caseSensitive": False}, character_book=True)
        self.assertNotIn("caseSensitive", merged["extensions"])
        self.assertIs(merged["extensions"]["case_sensitive"], False)


# ---------------------------------------------------------------------------
# P1-4 / P1-5 / P2-7 · 单调时钟的脏值、冷启动与 /reset
# ---------------------------------------------------------------------------


class ClockDirtyStateTests(unittest.TestCase):
    def test_single_side_damage_keeps_the_valid_clock(self):
        for corrupted, visible, expected in (
            ({"message_clock": 20, "last_visible_count": "bad"}, 12, 22),
            ({"message_clock": 20, "last_visible_count": "bad"}, 1, 22),
            ({"message_clock": "bad", "last_visible_count": 10}, 12, 12),
            ({"message_clock": "bad", "last_visible_count": 10}, 8, 12),
            ({"message_clock": -5, "last_visible_count": 10}, 12, 12),
        ):
            with self.subTest(state=corrupted, visible=visible):
                state = {**corrupted, "entries": {}}
                self.assertEqual(
                    runtime.advance_message_clock(state, visible), (expected, False)
                )

    def test_both_sides_damaged_uses_entry_floor(self):
        state = {"message_clock": "x", "last_visible_count": "y",
                 "entries": {"b:1": {"last_activated_message_count": 30}}}
        self.assertEqual(runtime.advance_message_clock(state, 12), (32, False))

    def test_fresh_session_first_turn_is_not_bumped(self):
        """全新会话首轮不能跳成 step：`delay=2` 会被提前解锁。"""
        self.assertEqual(runtime.advance_message_clock({}, 1), (1, False))
        self.assertEqual(runtime.advance_message_clock({}, 3), (3, False))

    def test_legacy_null_does_not_shadow_last_activated(self):
        state = {"entries": {"b:1": {
            "last_activated_message_count": None, "last_activated": 20}}}
        self.assertEqual(runtime.advance_message_clock(state, 3), (22, False))

    def test_image_only_message_is_not_a_reset(self):
        req = SimpleNamespace(contexts=[{"role": "assistant", "content": "摘要"}], prompt="")
        visible = runtime.count_visible_messages(req)
        contexts = runtime.count_context_messages(req)
        self.assertEqual((visible, contexts), (1, 1))
        state = {"message_clock": 10, "last_visible_count": 2}
        self.assertEqual(
            runtime.advance_message_clock(state, visible, context_count=contexts),
            (12, False),
        )

    def test_real_reset_still_detected(self):
        state = {"message_clock": 20, "last_visible_count": 20}
        self.assertEqual(
            runtime.advance_message_clock(state, 1, context_count=0), (1, True)
        )

    def test_dirty_contexts_container_is_ignored(self):
        for broken in ("abc", b"abc", {"a": 1}, None):
            with self.subTest(broken=type(broken).__name__):
                req = SimpleNamespace(contexts=broken, prompt="hi")
                self.assertEqual(runtime.count_visible_messages(req), 1)
                self.assertEqual(runtime.count_context_messages(req), 0)


class HookClockContextCountTests(unittest.TestCase):
    """P1-5 端到端：纯图片消息不能清空会话定时器。

    只测 `advance_message_clock(context_count=...)` 是不够的 —— 真正会漏的是
    ``main.py`` 忘了把 `len(contexts)` 传进去。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "worldinfo"
        self.store = WorldInfoStore(self.root)
        self.store.save_settings({
            "include_names": False, "recursive": False, "max_recursion_steps": 1,
            "budget_chars": 10000, "show_source_tags": False, "match_whole_words": False,
        })
        self.umo = "qq:GroupMessage:123"
        parsed = parse_worldbook(
            {"entries": {"0": {"uid": 0, "key": ["trigger"], "content": "lore", "sticky": 6}},
             "name": "B"},
            "B.json",
        )
        self.book = self.store.add_book(parsed)

    def _turn(self, contexts, prompt):
        plugin = object.__new__(_module.Main)
        plugin.store = self.store
        plugin.logger = make_logger()
        plugin.config = None
        event = SimpleNamespace(
            unified_msg_origin=self.umo,
            message_obj=SimpleNamespace(type="GroupMessage", group_id="123", platform_name="qq"),
            get_group_id=lambda: "123",
            get_sender_id=lambda: "456",
            get_sender_name=lambda: "成员",
            get_platform_name=lambda: "qq",
        )
        req = SimpleNamespace(
            system_prompt="s", contexts=contexts, prompt=prompt, extra_user_content_parts=[]
        )
        asyncio.run(plugin.inject_world_info(event, req))
        return self.store.get_session_state(self.umo)

    def test_image_only_turn_keeps_timers(self):
        self._turn([{}, {}], "trigger")
        state = self.store.get_session_state(self.umo)
        self.assertIn(f"{self.book['id']}:0", state.get("entries", {}))
        clock_before = state["message_clock"]

        # 压缩后只剩 1 条摘要 + 用户只发了图片（prompt 为空）→ visible 掉到 1
        state = self._turn([{}], "")
        self.assertIn(f"{self.book['id']}:0", state.get("entries", {}))
        self.assertGreater(state["message_clock"], clock_before)

    def test_real_reset_clears_timers(self):
        self._turn([{}, {}], "trigger")
        # 真正的 /reset：历史清空，本轮新消息在 prompt 里。
        state = self._turn([], "你好")
        self.assertEqual(state["message_clock"], 1)
        self.assertEqual(state.get("entries", {}), {})


# ---------------------------------------------------------------------------
# P2-6 / P2-8 / P2-9 · matcher
# ---------------------------------------------------------------------------


class MatchKeywordTests(unittest.TestCase):
    def test_selective_false_does_not_scan_secondary(self):
        entry = {"uid": 1, "key": ["alpha"], "keysecondary": ["beta"],
                 "selective": False, "content": "ok"}
        self.assertEqual(matcher.entry_matches(entry, "alpha beta"), (True, 1, ["alpha"]))

    def test_selective_true_still_reports_secondary_hits(self):
        entry = {"uid": 1, "key": ["alpha"], "keysecondary": ["beta"],
                 "selective": True, "content": "ok"}
        self.assertEqual(
            matcher.entry_matches(entry, "alpha beta"), (True, 2, ["alpha", "beta"])
        )

    def test_missing_primary_short_circuits(self):
        entry = {"uid": 1, "key": ["nomatch"], "keysecondary": ["beta"]}
        self.assertEqual(matcher.entry_matches(entry, "alpha beta"), (False, 0, []))

    def test_slash_commands_are_split(self):
        self.assertEqual(matcher.as_list("/help, /reset"), ["/help", "/reset"])

    def test_group_names_use_plain_split(self):
        self.assertEqual(
            matcher._entry_groups({"group": "/faction, other"}), ["/faction", "other"]
        )

    def test_backslash_outside_regex_does_not_swallow_comma(self):
        self.assertEqual(matcher.as_list("foo\\, bar"), ["foo\\", "bar"])

    def test_regex_comma_and_slash_still_preserved(self):
        self.assertEqual(matcher.as_list("/a{1,3}b/i, /c/"), ["/a{1,3}b/i", "/c/"])
        self.assertEqual(matcher.as_list("/foo/bar,baz/i"), ["/foo/bar,baz/i"])


class BudgetSettingTests(unittest.TestCase):
    def test_negative_budget_falls_back_to_default(self):
        """-10 是脏值；旧写法 max(0, -10) 会静默变成「不限制预算」。"""
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory) / "worldinfo")
            store.save_settings({"budget_chars": -10})
            self.assertEqual(store.get_settings()["budget_chars"], 24000)
            store.save_settings({"budget_chars": 0})
            self.assertEqual(store.get_settings()["budget_chars"], 0)


# ---------------------------------------------------------------------------
# P2-1 / P2-2 / P2-3 / P2-4 / P2-5 / D-7 · parser
# ---------------------------------------------------------------------------


class ParserRobustnessTests(unittest.TestCase):
    def test_uid_is_stripped_and_empty_falls_back(self):
        parsed = parse_worldbook({"entries": [{"uid": " 12 ", "content": "hi"}]}, "a.json")
        self.assertEqual(parsed["entries"][0]["uid"], "12")
        empty = parse_worldbook({"entries": {"": {"content": "hi"}}}, "b.json")
        self.assertEqual(empty["entries"][0]["uid"], "entry_0")

    def test_root_object_entry_named_name_is_not_the_book_title(self):
        parsed = parse_worldbook({"name": {"uid": 0, "content": "foo"}}, "test.json")
        self.assertEqual(parsed["name"], "test")

    def test_build_export_survives_null_sub_container(self):
        book = {
            "format": "character_card_v2", "entries_key": "entries",
            "source_document": {"data": {"character_book": None}}, "entries": [],
        }
        self.assertIsInstance(build_export(book), dict)

    def test_build_export_null_uid_uses_wrapper_uid(self):
        book = {
            "format": "st_entries_object", "entries_key": "entries",
            "source_document": {"entries": {}},
            "entries": [{"uid": "7", "source_key": None,
                         "data": {"uid": None, "content": "hi"}}],
        }
        self.assertEqual(list(build_export(book)["entries"]), ["7"])

    def test_mapping_proxy_entries_are_supported(self):
        from core.parser import (
            entry_enabled_authority,
            looks_like_character_book_entry,
            tavern_only_signals,
        )

        frozen = MappingProxyType({"keys": ["a"], "enabled": True, "disable": True, "depth": 8})
        self.assertTrue(tavern_only_signals(frozen))  # depth 应被检出
        self.assertTrue(looks_like_character_book_entry(frozen))
        # V2 权威「禁用状态」= not enabled = False
        self.assertFalse(entry_enabled_authority(frozen, True))

    def test_merge_edited_entry_sanitises_non_finite(self):
        merged = merge_edited_entry({"uid": 1, "content": "hi"}, {"order": float("nan")})
        self.assertIsNone(merged["order"])
        book = {
            "format": "st_entries_array", "entries_key": "entries",
            "source_document": {"entries": []},
            "entries": [{"uid": "1", "source_key": None, "data": merged}],
        }
        dumps_export(book)  # 不应抛 ValueError

    def test_delay_until_recursion_default_is_int_zero(self):
        value = normalize_entry({"keys": ["a"], "content": "x"}, character_book=True)[
            "delayUntilRecursion"
        ]
        self.assertEqual(value, 0)
        self.assertIs(type(value), int)


# ---------------------------------------------------------------------------
# P2-10 / P2-12 / P2-13 / 低危 4 / 低危 7 · storage
# ---------------------------------------------------------------------------


class StorageAuditTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "worldinfo"
        self.store = WorldInfoStore(self.root)

    def _add(self, name="B", entries=None):
        parsed = parse_worldbook({"entries": entries or {}, "name": name}, f"{name}.json")
        return self.store.add_book(parsed)

    def test_list_books_has_single_scope_key(self):
        """`list_books()` 里 `"scope"` 只写一次，不再被后面的同名字面量覆盖。"""
        self._add("B", {"0": {"uid": 0, "key": ["a"], "content": "x"}})
        item = self.store.list_books()[0]
        self.assertEqual(item["scope"], item["book_scope"] if False else item["scope"])
        source = (ROOT / "core" / "storage.py").read_text(encoding="utf-8")
        block = source[source.index("result.append({"):source.index("for stale in [key for key in self._meta_cache")]
        self.assertEqual(block.count('"scope":'), 1, block)

    def test_permission_error_marks_damaged(self):
        """`stat()` 抛 OSError 时必须登记，不能静默消失。"""
        book = self._add("B", {"0": {"uid": 0, "key": ["a"], "content": "x"}})
        path = self.store.books_dir / f"{book['id']}.json"
        original_stat = Path.stat

        def broken_stat(self, *args, **kwargs):
            if self == path:
                raise PermissionError(13, "denied")
            return original_stat(self, *args, **kwargs)

        Path.stat = broken_stat
        try:
            listed = self.store.list_books()
        finally:
            Path.stat = original_stat
        self.assertNotIn(book["id"], [item["id"] for item in listed])
        self.assertTrue(self.store.damaged_files())

    def test_private_fallback_name_does_not_overwrite_manual_remark(self):
        umo = "qq:FriendMessage:12345"
        self.store.register_target({"umo": umo, "kind": "private", "platform_id": "qq",
                                    "sender_id": "12345", "display_name": "测试好友",
                                    "source": "manual"})
        # Hook 后续登记：只带兜底名
        self.store.register_target({"umo": umo, "kind": "private", "platform_id": "qq",
                                    "sender_id": "12345", "display_name": "私聊 12345"})
        record = next(r for r in self.store.list_targets() if r["umo"] == umo)
        self.assertEqual(record["display_name"], "测试好友")

    def test_private_first_registration_keeps_prefix(self):
        """方案二：默认名仍是「私聊 xxx」，不降级成裸 id。"""
        umo = "qq:FriendMessage:999"
        self.store.register_target({"umo": umo, "kind": "private", "platform_id": "qq",
                                    "sender_id": "999", "display_name": ""})
        record = next(r for r in self.store.list_targets() if r["umo"] == umo)
        self.assertIn("999", record["display_name"])

    def test_new_group_order_is_max_plus_one(self):
        first = self.store.save_group({"name": "A"})
        second = self.store.save_group({"name": "B"})
        self.store.delete_group(first["id"])
        third = self.store.save_group({"name": "C"})
        self.assertGreater(third["order"], second["order"])

    def test_ui_order_separator_is_not_comma(self):
        """`,` 会让 ["1,2","3"] 与 ["1","2,3"] 算出同一 revision。"""
        book_a = {"id": "x", "entries": [], "ui_order": ["1,2", "3"]}
        book_b = {"id": "x", "entries": [], "ui_order": ["1", "2,3"]}
        self.assertNotEqual(
            self.store.structure_revision(book_a), self.store.structure_revision(book_b)
        )


# ---------------------------------------------------------------------------
# P2-14 · Web API 校验与错误码
# ---------------------------------------------------------------------------


class ApiValidationTests(unittest.TestCase):
    def test_validate_settings_rejects_non_bool(self):
        self.assertTrue(_module._validate_settings_payload({"enabled": "false"}))
        self.assertEqual(_module._validate_settings_payload({"enabled": False}), "")
        self.assertTrue(_module._validate_settings_payload({"budget_chars": -1}))
        self.assertTrue(_module._validate_settings_payload({"name_prefix_mode": "x"}))
        self.assertEqual(_module._validate_settings_payload({"scan_depth": 5}), "")

    def test_target_save_rejects_non_string_umo(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        block = source[source.index("async def api_target_save"):]
        block = block[: block.index("async def api_target_delete")]
        self.assertIn('if not isinstance(raw_umo, str):', block)

    def test_export_catches_non_oserror(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        block = source[source.index("async def api_export("):]
        block = block[: block.index("def _prune_exports(")]
        self.assertIn("except Exception as exc:", block)
        self.assertIn("status_code=500", block)


# ---------------------------------------------------------------------------
# 低危 5 · 批量导出按实际引用的分组分配目录名
# ---------------------------------------------------------------------------


class ExportFolderTests(unittest.TestCase):
    def test_unused_groups_do_not_take_the_plain_folder_name(self):
        groups = [
            {"id": "g1", "name": "Foo", "order": 0},
            {"id": "g2", "name": "Foo", "order": 1},
        ]
        books = [{"id": "b1", "name": "Book", "group_id": "g2", "entries": []}]
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "x.zip"
            summary = write_export_zip(books, groups, out)
        self.assertEqual(summary["files"], ["Foo/Book.json"])


# ---------------------------------------------------------------------------
# 前端静态断言
# ---------------------------------------------------------------------------


class FrontendAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")
        cls.html = (ROOT / "views" / "worldinfo" / "index.html").read_text(encoding="utf-8")
        cls.i18n = (ROOT / "views" / "worldinfo" / "i18n.js").read_text(encoding="utf-8")

    def test_book_switch_resets_local_state_and_banner(self):
        """P1-8：切书要清多选态并立刻重绘加载条。"""
        block = self.source[self.source.index("state.activeBookId = id;"):]
        block = block[: block.index("await reloadBook();")]
        self.assertIn("resetBookLocalState();", block)
        self.assertIn("state.loadError = \"\";", block)
        self.assertIn("renderLoadingBanner();", block)

    def test_refresh_books_invalidates_pending_load(self):
        """P1-9：当前书消失时要作废在途的渐进加载。"""
        block = self.source[
            self.source.index("if (state.activeBookId && !state.books.some(") :
            self.source.index("// 批量移书 / 删分组只刷新列表")
        ]
        self.assertIn("++state.loadToken;", block)
        self.assertIn("state.loading = null;", block)
        self.assertIn("renderLoadingBanner();", block)

    def test_load_remaining_pages_locks_book_id(self):
        self.assertIn(
            "async function loadRemainingPages(token, bookId, pager, limit, expectedRevision, waitAll = false)",
            self.source,
        )
        block = self.source[self.source.index("async function loadRemainingPages("):]
        block = block[: block.index("async function ", 10)]
        self.assertIn("const lockedBookId = bookId || state.activeBookId;", block)
        self.assertIn("id: lockedBookId, offset, limit: pageLimit, revision,", block)
        self.assertNotIn("id: state.activeBookId, offset, limit: pageLimit", block)

    def test_book_row_ondrop_checks_drag_type(self):
        """P1-10：跨类型 drop 不能把分组 id 当书 id。"""
        block = self.source[self.source.index("el.ondrop = async (e) => {"):]
        block = block[: block.index("});", block.index("await moveBookNear(")) + 3]
        self.assertIn('if (!state.drag || state.drag.type !== "book")', block)
        self.assertIn("state.drag = null;", block)

    def test_drawer_survives_editor_and_match_test_layers(self):
        """P2-15a：点全屏编辑器 / 匹配测试内部不该关掉底层抽屉。"""
        block = self.source[self.source.index('document.addEventListener("click"'):]
        block = block[: block.index("$(\"#libPageSize\")")]
        self.assertIn('e.target.closest("#editorMask")', block)
        self.assertIn('e.target.closest("#testMask")', block)

    def test_drag_success_toast_after_await(self):
        """P2-15b：成功提示必须排在 await 之后。"""
        for marker, toast_key in (
            ("async function reorderEntryNear(", "toast.displayOrderUpdated"),
            ("async function reorderGroup(", "toast.groupOrderUpdated"),
        ):
            with self.subTest(marker=marker):
                block = self.source[self.source.index(marker):]
                block = block[: block.index("\n  }", 10)]
                self.assertLess(
                    block.index("await bridge.apiPost("),
                    block.index(toast_key),
                )

    def test_catches_refresh_damaged_banner(self):
        """P2-15c：写接口收到 409 也要刷新损坏警告条。"""
        self.assertIn("function handleApiError(err)", self.source)
        self.assertGreaterEqual(self.source.count("handleApiError(err);"), 20)

    def test_constant_switch_starts_blue(self):
        """P2-15e：常驻开关初始就该是蓝色三态。"""
        block = self.source[self.source.index("function controlHtml(f, d)"):]
        block = block[: block.index("function labelHtml(")]
        self.assertIn(
            'const switchCls = f.id === "eConstant" && value ? "constant" : value ? "on" : "off";',
            block,
        )

    def test_no_hardcoded_chinese_in_static_markup(self):
        """P2-15f：静态标记里的兜底文案必须有 data-i18n。"""
        for marker in ('id="bookTitle"', 'id="pageInfo"'):
            with self.subTest(marker=marker):
                line = next(ln for ln in self.html.splitlines() if marker in ln)
                self.assertIn("data-i18n=", line)

    def test_clipboard_fallback_is_localised(self):
        self.assertNotIn('failed("clipboard unavailable")', self.source)
        self.assertIn("matchTest.clipboardUnavailable", self.source)
        self.assertIn("matchTest.clipboardUnavailable", self.i18n)

    def test_i18n_keys_are_balanced(self):
        """中英词条必须一一对应；漏一条会退化成显示 key 本身。"""
        keys = re.findall(r'^\s*"([A-Za-z][\w.]*)":', self.i18n, re.M)
        half = len(keys) // 2
        self.assertEqual(len(keys) % 2, 0)
        self.assertEqual(set(keys[:half]), set(keys[half:]))


class PackageExcludeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "package_probe", ROOT / "tools" / "package.py"
        )
        cls.package = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.package)

    def test_parts_are_case_insensitive(self):
        """Windows 上 ``Dev`` 与 ``dev`` 是同一个目录，按原样比较会连内容一起打包。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Dev").mkdir()
            (root / "Dev" / "leak.md").write_text("x", encoding="utf-8")
            (root / "main.py").write_text("x", encoding="utf-8")
            names = [name for _path, name in self.package.iter_package_files(root)]
        self.assertIn("main.py", names)
        self.assertEqual([n for n in names if "leak" in n], [])

    def test_data_directory_is_excluded(self):
        """在仓库根跑 AstrBot python 会生成 data/，不能打进发布包。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "data").mkdir()
            (root / "data" / "cmd_config.json").write_text("{}", encoding="utf-8")
            (root / "main.py").write_text("x", encoding="utf-8")
            names = [name for _path, name in self.package.iter_package_files(root)]
        self.assertEqual(names, ["main.py"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
