"""终审红队报告（R1 / R2 / S）的回归测试。

对应文档：`dev/docs/redteam_audit_v0_4_1_final.md`。

按「一个断言点锁一条边界」写。**未实施的条目在这里不出现**，
理由统一记在 `dev/docs/archive/IMPLEMENTATION-2026-11-22-redteam-v0_4_1.md`。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from core.exporter import write_export_zip
from core.matcher import (
    _entry_groups,
    _probability_passes,
    normalize_recursion_steps,
    scan_worldbooks,
)
from core.parser import (
    dumps_export,
    entry_disabled,
    merge_edited_entry,
    normalize_entry,
    normalize_entry_frozen,
    numeric_position,
    parse_worldbook,
)
from core.positions import order_block
from core.runtime import apply_timed_effects, run_activation
from core.storage import DamagedFileError, WorldInfoStore, safe_id

from tests.match_test_support import load_plugin_module

INF = float("inf")
NAN = float("nan")


def _book(entries, *, fmt="st", name="T", scope=None):
    return {
        "id": "b1",
        "name": name,
        "enabled": True,
        "format": fmt,
        "scope": scope or {"mode": "global", "target_umos": []},
        "entries": [
            {"uid": str(index), "data": data} for index, data in enumerate(entries)
        ],
    }


# ---------------------------------------------------------------------------
# R1-1 ~ R1-3 前端（静态源码断言）
# ---------------------------------------------------------------------------


class FrontendSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        cls.source = (root / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")

    def _block(self, header, end_marker="\n  /* ----------------"):
        start = self.source.index(header)
        end = self.source.index(end_marker, start) if end_marker in self.source[start:] else -1
        return self.source[start : end if end > 0 else len(self.source)]

    def test_retry_remaining_pages_passes_revision(self):
        """R1-1：漏传 revision 时后端会跳过 409 校验，把两版分页拼起来。"""
        block = self.source[
            self.source.index("function retryRemainingPages()") : self.source.index(
                "function renderEntries()"
            )
        ]
        self.assertIn("state.revision", block)
        self.assertNotIn(
            "loadRemainingPages(state.loadToken, { loaded, total }, state.fetchLimit || fetchPageSize());",
            block,
        )

    def test_drawer_patch_is_serialized(self):
        """R1-2：抽屉快速编辑必须串行化，且用最新快照。"""
        block = self._block("function savePatch(", "\n  /* ----------------")
        self.assertIn("drawerSaveChain = drawerSaveChain.then(", block)
        self.assertIn("state.entries.find((x) => String(x.uid) === uid)", block)
        self.assertIn("if (state.activeBookId !== bookId) return;", block)

    def test_scope_resync_after_move(self):
        """R1-3：移书后必须重算 scope，否则徽章仍显示旧分组的范围。"""
        self.assertIn("function syncLocalBookScope(book)", self.source)
        block = self.source[
            self.source.index("function applyLocalMove(") : self.source.index(
                "async function moveBookNear("
            )
        ]
        self.assertIn("syncLocalBookScope(book)", block)
        # 批量移书 / 删分组只刷新列表，refreshBooks 里也要对齐
        refresh = self.source[
            self.source.index("async function refreshBooks()") : self.source.index(
                "async function refreshTargets()"
            )
        ]
        self.assertIn("scope_source", refresh)

    def test_scope_resync_uses_own_scope_not_effective(self):
        """R1-3 残留：`book.scope` 是有效范围，书自身范围在 `book.book_scope`。

        拿有效范围当自身范围时，从「带范围的分组」拖回顶层会让徽章停在旧分组的
        「指定会话 · N」（文字对了颜色对了、内容是错的）。
        """
        self.assertIn("function ownScopeOf(book)", self.source)
        block = self.source[
            self.source.index("function ownScopeOf(") : self.source.index(
                "function syncLocalBookScope("
            )
        ]
        self.assertIn("book.book_scope", block)

        sync_block = self.source[
            self.source.index("function syncLocalBookScope(") : self.source.index(
                "function syncActiveBookGroup("
            )
        ]
        self.assertIn("ownScopeOf(book)", sync_block)

        # refreshBooks 不能把有效范围写进 state.book.scope
        refresh = self.source[
            self.source.index("async function refreshBooks()") : self.source.index(
                "async function refreshTargets()"
            )
        ]
        self.assertNotIn("state.book.scope = active.scope", refresh)
        self.assertIn("ownScopeOf(active)", refresh)

    def test_move_syncs_active_book_group_and_rerenders(self):
        """移书时必须先同步 state.book.group_id 再 applyBookMeta，并重绘顶栏。"""
        helper = self.source[
            self.source.index("function syncActiveBookGroup(") : self.source.index(
                "function applyLocalMove("
            )
        ]
        group_id_at = helper.index("state.book.group_id = groupId")
        apply_at = helper.index("applyBookMeta(state.book)")
        self.assertLess(group_id_at, apply_at, "group_id 必须先于 applyBookMeta 同步")
        self.assertIn("renderEntries()", helper)

        apply_block = self.source[
            self.source.index("function applyLocalMove(") : self.source.index(
                "async function moveBookNear("
            )
        ]
        self.assertIn("syncActiveBookGroup(bookId, groupId)", apply_block)

        near_block = self.source[
            self.source.index("async function moveBookNear(") : self.source.index(
                "async function reorderGroup("
            )
        ]
        self.assertIn("syncActiveBookGroup(srcId, groupId)", near_block)


# ---------------------------------------------------------------------------
# R1-4 safe_id 尾部换行
# ---------------------------------------------------------------------------


class SafeIdNewlineTests(unittest.TestCase):
    def test_trailing_newline_is_rejected(self):
        for value in ("book1\n", "CON\n", "book\n"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    safe_id(value)

    def test_normal_ids_still_pass(self):
        self.assertEqual(safe_id("book1"), "book1")
        self.assertEqual(safe_id("b_1-a"), "b_1-a")


# ---------------------------------------------------------------------------
# R1-5（未实施：见报告 §四）
# R1-6 热缓存不被只读书壳驱逐
# ---------------------------------------------------------------------------


class NormalizedCacheEvictionTests(unittest.TestCase):
    def test_readonly_shell_does_not_evict_live_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_book(_book([{"key": ["a"], "content": "x"}]))
            view = store.get_book_view("b1")
            store.get_normalized_book(view)
            self.assertIn("b1", store._normalized_cache)
            # 匹配测试给禁用书造的只读壳：身份不同，但缓存本身仍然有效
            store.get_normalized_book({**view, "enabled": True})
            self.assertIn("b1", store._normalized_cache)

    def test_stale_cache_is_dropped(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_book(_book([{"key": ["a"], "content": "x"}]))
            old_view = store.get_book_view("b1")
            store.get_normalized_book(old_view)
            store.save_book(_book([{"key": ["b"], "content": "y"}]))
            new_view = store.get_book_view("b1")
            self.assertIsNot(old_view, new_view)
            store.get_normalized_book(new_view)
            self.assertIs(store._normalized_cache["b1"][0], new_view)


# ---------------------------------------------------------------------------
# R1-7 parse_worldbook / entry_disabled / 顶层 caseSensitive
# ---------------------------------------------------------------------------


class ParseNonFiniteTests(unittest.TestCase):
    def test_parse_worldbook_normalizes_non_finite(self):
        book = parse_worldbook(
            '{"name":"x","entries":[{"uid":0,"order":NaN,"content":"hi"}]}'
        )
        self.assertIsNone(book["entries"][0]["data"].get("order"))
        self.assertNotIn("NaN", dumps_export(book))

    def test_parse_worldbook_normalizes_dict_payload(self):
        book = parse_worldbook(
            {"name": "x", "entries": [{"uid": 0, "order": INF, "content": "hi"}]}
        )
        self.assertIsNone(book["entries"][0]["data"].get("order"))

    def test_import_with_non_finite_survives_add_book(self):
        """上一轮 allow_nan=False 让这类文件导入直接 500（R1-7 的回归）。"""
        book = parse_worldbook(
            '{"name":"x","entries":[{"uid":0,"order":NaN,"content":"hi"}]}'
        )
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.add_book(book)
            raw = (store.books_dir / f"{store.list_books()[0]['id']}.json").read_text(
                encoding="utf-8"
            )
        self.assertNotIn("NaN", raw)
        self.assertNotIn("Infinity", raw)


class EntryDisabledMappingTests(unittest.TestCase):
    def test_frozen_mapping_is_supported(self):
        frozen = normalize_entry_frozen({"uid": 1, "key": ["a"], "content": "c", "disable": True})
        self.assertTrue(entry_disabled(frozen))
        self.assertFalse(entry_disabled(normalize_entry_frozen({"content": "c"})))

    def test_runtime_respects_disabled_frozen_entry(self):
        """runtime 三处同义判断统一走 entry_disabled，语义不能翻。"""
        books = [_book([{"key": ["a"], "content": "c", "disable": True}])]
        prepared = apply_timed_effects(books, {}, 5)
        self.assertTrue(entry_disabled(prepared[0]["entries"][0]["_runtime_data"]))

    def test_storage_enabled_count_uses_entry_disabled(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_book(
                _book(
                    [
                        {"key": ["a"], "content": "1"},
                        {"key": ["b"], "content": "2", "enabled": False},
                    ]
                )
            )
            listed = store.list_books()[0]
        self.assertEqual(listed["enabled_count"], 1)


class V2TopLevelCaseSensitiveTests(unittest.TestCase):
    def test_edit_wins_over_top_level_alias(self):
        merged = merge_edited_entry(
            {"keys": ["a"], "caseSensitive": True},
            {"caseSensitive": False},
            character_book=True,
        )
        self.assertIs(normalize_entry(merged)["caseSensitive"], False)

    def test_untouched_value_is_preserved(self):
        merged = merge_edited_entry(
            {"keys": ["a"], "caseSensitive": True}, {"content": "z"}, character_book=True
        )
        self.assertIs(normalize_entry(merged)["caseSensitive"], True)


# ---------------------------------------------------------------------------
# R1-9 / R1-10 / R1-11
# ---------------------------------------------------------------------------


class V2EntryIdTests(unittest.TestCase):
    def test_wrapper_uid_does_not_overwrite_id(self):
        merged = merge_edited_entry(
            {"id": 0, "keys": ["a"], "content": "x"},
            {"uid": "0#2", "content": "z"},
            character_book=True,
        )
        self.assertEqual(merged["id"], 0)

    def test_new_v2_entry_still_gets_id(self):
        merged = merge_edited_entry({}, {"uid": 5}, character_book=True)
        self.assertEqual(merged["id"], 5)


class DirtySettingsTests(unittest.TestCase):
    def test_run_activation_tolerates_dirty_settings(self):
        result = run_activation([], "hi", {"scan_depth": None})
        self.assertEqual(result["activated"], [])

    def test_run_activation_tolerates_non_finite_setting(self):
        result = run_activation([], "hi", {"budget_chars": INF, "scan_depth": NAN})
        self.assertEqual(result["activated"], [])

    def test_apply_timed_effects_tolerates_non_dict_state(self):
        self.assertEqual(apply_timed_effects([], "corrupt", 5), [])

    def test_candidate_text_tolerates_infinite_scan_depth(self):
        books = [_book([{"key": ["a"], "content": "c", "scanDepth": INF}])]
        result = scan_worldbooks(books, "a", scan_depth=3)
        self.assertEqual(len(result["activated"]), 1)


class UnicodeUidTests(unittest.TestCase):
    """api_entry_save 的数值 UID 计算只认 ASCII 十进制（R1-11）。"""

    @classmethod
    def setUpClass(cls):
        cls.module = load_plugin_module()

    def test_helper_ignores_unicode_digits(self):
        # 直接验证口径：'²'.isdigit() 为 True，但 isascii() 为 False
        used = {"1", "\u00b2"}
        numeric = [int(x) for x in used if x.isascii() and x.isdigit() and len(x) <= 18]
        self.assertEqual(numeric, [1])
        self.assertEqual(str(max(numeric + [0]) + 1), "2")


# ---------------------------------------------------------------------------
# R2 组
# ---------------------------------------------------------------------------


class EntryGroupsDedupTests(unittest.TestCase):
    def test_string_form_is_deduped_in_order(self):
        self.assertEqual(_entry_groups({"group": "g, h, g"}), ["g", "h"])

    def test_list_form_is_deduped(self):
        self.assertEqual(_entry_groups({"group": ["g", "g", "h"]}), ["g", "h"])


class ProbabilitySafeFloatTests(unittest.TestCase):
    def test_non_numeric_probability_does_not_silently_block(self):
        # 配置写坏时不应该是「永远不触发」
        self.assertTrue(_probability_passes({"probability": False}))
        self.assertTrue(_probability_passes({"probability": float("-inf")}))

    def test_real_zero_still_blocks(self):
        self.assertFalse(_probability_passes({"probability": 0}))


class NegativeRecursionStepsTests(unittest.TestCase):
    def test_negative_falls_back_to_default_not_zero(self):
        """负值钳成 0 会变成「一直扫到 21 轮」，比任何正数都跑得久。"""
        self.assertEqual(normalize_recursion_steps(-1), 5)
        self.assertEqual(normalize_recursion_steps(-100), 5)

    def test_explicit_zero_keeps_the_hard_cap(self):
        self.assertEqual(normalize_recursion_steps(0), 0)

    def test_dirty_values_use_default(self):
        for value in (None, "", "abc", INF, NAN, True):
            with self.subTest(value=value):
                self.assertEqual(normalize_recursion_steps(value), 5)

    def test_upper_bound(self):
        self.assertEqual(normalize_recursion_steps(1000), 20)
        self.assertEqual(normalize_recursion_steps(7), 7)


class PendingDelaySkipsDisabledTests(unittest.TestCase):
    def _scan(self, entries):
        return scan_worldbooks(
            [_book(entries)],
            "a",
            scan_depth=3,
            delay_scan_policy="st_release",
            recursive=False,
        )

    def test_disabled_entries_do_not_add_delay_levels(self):
        """st_release + recursive=False 下，禁用条目不该撑出额外延迟轮。

        禁用条目声明 ``delayUntilRecursion=1`` 时，旧实现会把它算进
        ``pending_delay_levels``，于是多出一轮扫描把 delay=2 的条目放进来。
        """
        with_disabled = self._scan(
            [
                {"key": ["a"], "content": "live", "delayUntilRecursion": 2},
                {"key": ["a"], "content": "off", "disable": True, "delayUntilRecursion": 1},
            ]
        )
        without_disabled = self._scan(
            [{"key": ["a"], "content": "live", "delayUntilRecursion": 2}]
        )
        # 禁用条目存在与否必须完全等价
        self.assertEqual(with_disabled["passes"], without_disabled["passes"])
        self.assertEqual(with_disabled["activated"], without_disabled["activated"])

    def test_live_entries_still_produce_their_levels(self):
        """对照：同样两层级的活条目仍然要能靠延迟释放进来。"""
        result = self._scan(
            [
                {"key": ["a"], "content": "live", "delayUntilRecursion": 2},
                {"key": ["a"], "content": "yes", "delayUntilRecursion": 1},
            ]
        )
        self.assertEqual(result["passes"], 2)
        self.assertEqual(len(result["activated"]), 2)


class V2DefaultPositionTests(unittest.TestCase):
    def test_constant_entry_without_keys_in_v2_book_uses_after(self):
        """R2-11：没有 keys 的 V2 常驻条目看不出形态，必须靠书籍格式判定。"""
        self.assertEqual(normalize_entry({"content": "x"}, character_book=True)["position"], "after_char")
        self.assertEqual(normalize_entry({"content": "x"}, character_book=False)["position"], 0)

    def test_storage_passes_book_format(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_book(_book([{"content": "x", "constant": True}], fmt="character_book"))
            view = store.get_book_view("b1")
            cache = store.get_normalized_book(view)
        self.assertEqual(cache.records[0].data["position"], "after_char")


class MoveBooksDamagedGroupTests(unittest.TestCase):
    def test_damaged_groups_file_raises_409_not_400(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_book(_book([{"key": ["a"], "content": "x"}]))
            store.groups_path.write_text("{bad", encoding="utf-8")
            store.list_groups()
            with self.assertRaises(DamagedFileError):
                store.move_books(["b1"], "nosuchgroup")


class MetadataIsolationTests(unittest.TestCase):
    def test_page_scope_is_deep_copied(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_book(
                _book([], scope={"mode": "selected", "target_umos": ["qq:g:1"]})
            )
            page = store.get_book_page("b1")
            page["book"]["scope"]["target_umos"].append("polluted")
            self.assertNotIn("polluted", store.get_book_view("b1")["scope"]["target_umos"])

    def test_list_books_scope_is_deep_copied(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_book(
                _book([], scope={"mode": "selected", "target_umos": ["qq:g:1"]})
            )
            listed = store.list_books()[0]
            listed["book_scope"]["target_umos"].append("polluted")
            again = store.list_books()[0]
        self.assertNotIn("polluted", again["book_scope"]["target_umos"])


class StructureCacheCleanupTests(unittest.TestCase):
    def test_external_delete_clears_all_caches(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_book(_book([{"key": ["a"], "content": "x"}]))
            store.get_normalized_book(store.get_book_view("b1"))
            self.assertIn("b1", store._normalized_cache)
            (store.books_dir / "b1.json").unlink()
            store.list_books()
            self.assertNotIn("b1", store._normalized_cache)
            self.assertEqual(store._book_cache, {})

    def test_damaged_book_clears_normalized_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_book(_book([{"key": ["a"], "content": "x"}]))
            store.get_normalized_book(store.get_book_view("b1"))
            (store.books_dir / "b1.json").write_text("{bad", encoding="utf-8")
            store.list_books()
            self.assertNotIn("b1", store._normalized_cache)


# ---------------------------------------------------------------------------
# S 组
# ---------------------------------------------------------------------------


class BomToleranceTests(unittest.TestCase):
    def test_file_with_bom_is_readable(self):
        """S-1：记事本保存带 BOM，用 utf-8 读会在第一个字符就报错。"""
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            path = store.books_dir / "b1.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"id": "b1", "name": "带 BOM", "entries": []}, ensure_ascii=False)
            path.write_text(payload, encoding="utf-8-sig")
            book = store.get_book("b1")
            self.assertIsNotNone(book)
            self.assertEqual(book["name"], "带 BOM")


class PositionsNumericParseTests(unittest.TestCase):
    """``core.positions._as_int`` 已删除（C-1），改测公共单一事实源。

    ``_as_int`` 从 P2-3 起就已被 ``core.parser.numeric_position()`` 取代，
    只是没人删。两个函数的韧性与归一语义完全相同，所以这里改测真正在用的
    那个 —— 否则测试锁住的是一个已死实现，反而给人「还有人在用」的错觉。
    """

    def test_malformed_strings_do_not_raise(self):
        for value in ("+-1", "--2", "²", "abc", "-", "+"):
            with self.subTest(value=value):
                self.assertIsNone(numeric_position(value))

    def test_valid_values_still_parse(self):
        self.assertEqual(numeric_position("  +5 "), 5)
        self.assertEqual(numeric_position("-3"), -3)
        self.assertEqual(numeric_position(4), 4)
        self.assertIsNone(numeric_position(True))


class CharacterBookIdNormalisationTests(unittest.TestCase):
    def test_int_book_id_matches_string_formats_key(self):
        activated = [
            {"uid": "1", "book_id": 7, "entry": {"position": "after_char", "order": 10}},
        ]
        ordered = order_block(activated, {7: "character_book"}, enabled=True)
        self.assertEqual(len(ordered), 1)


class ExportZipCleanupTests(unittest.TestCase):
    def test_failed_export_leaves_no_partial_zip(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "out.zip"
            # 用无法序列化的内容让 dumps_export 抛错
            broken = {"id": "b1", "name": "T", "entries": [], "source_document": {"x": INF}}
            with self.assertRaises(ValueError):
                write_export_zip([broken], [], output)
            self.assertFalse(output.exists())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
