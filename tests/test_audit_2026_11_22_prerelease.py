"""上线前全量审核（``dev/docs/archive/audit_2026_11_22_v0_4_1_prerelease.md``）的回归测试。

按「一个断言点锁一条边界」写。**未实施的条目在这里不出现**，
理由与「复现与报告不一致」的部分统一记在实施报告里。
"""
from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from core.matcher import _entry_groups, _group_weight, as_list, scan_worldbooks
from core.parser import (
    entry_disabled,
    merge_edited_entry,
    normalize_entry,
    tavern_only_signals,
)
from core.positions import entry_position, order_block
from core.storage import WorldInfoStore

from tests.match_test_support import load_plugin_module

INF = float("inf")
ROOT = Path(__file__).resolve().parents[1]


def _v2_book(entries, *, book_id="b1", fmt="character_card_v2"):
    return {
        "id": book_id,
        "name": book_id,
        "enabled": True,
        "format": fmt,
        "scope": {"mode": "global", "target_umos": []},
        "entries": [
            {"uid": str(index), "data": data} for index, data in enumerate(entries)
        ],
    }


# ---------------------------------------------------------------------------
# P1-1 匹配测试与 Hook 在 V2 无 keys 常驻条目上的排序一致
# ---------------------------------------------------------------------------


class V2ParityTests(unittest.TestCase):
    """两条路径的 position 必须一致。

    匹配测试直接调 ``scan_worldbooks``，Hook 先过 ``apply_timed_effects``。
    后者会把书级 ``character_book`` 标志透传进 ``normalize_entry``，前者原先
    没有，于是「无 keys 的 V2 常驻条目」在两条路径上分别算成 0 和 1。
    """

    def _orders(self, bpos):
        from core.runtime import apply_timed_effects

        book = _v2_book(
            [
                {"id": 1, "constant": True, "content": "AAA", "enabled": True},
                {"id": 2, "keys": ["hi"], "content": "BBB", "enabled": True, "position": bpos},
            ]
        )
        formats = {"b1": "character_card_v2"}
        test_order = [
            c["uid"]
            for c in order_block(
                scan_worldbooks([book], ["hi"])["activated"], formats, enabled=True
            )
        ]
        hook_books = apply_timed_effects([book], {}, message_count=1)
        hook_order = [
            c["uid"]
            for c in order_block(
                scan_worldbooks(hook_books, ["hi"])["activated"], formats, enabled=True
            )
        ]
        return test_order, hook_order

    def test_after_char_matches(self):
        test_order, hook_order = self._orders("after_char")
        self.assertEqual(test_order, hook_order)

    def test_numeric_one_matches(self):
        test_order, hook_order = self._orders(1)
        self.assertEqual(test_order, hook_order)

    def test_before_char_still_matches(self):
        test_order, hook_order = self._orders(0)
        self.assertEqual(test_order, hook_order)

    def test_scan_worldbooks_passes_book_format(self):
        """直接断言根源：无 keys 的 V2 条目在两条路径上的 position 相同。"""
        from core.runtime import apply_timed_effects

        book = _v2_book([{"id": 1, "constant": True, "content": "AAA", "enabled": True}])
        direct = scan_worldbooks([book], ["hi"])["activated"][0]["entry"]["position"]
        hooked = scan_worldbooks(
            apply_timed_effects([book], {}, message_count=1), ["hi"]
        )["activated"][0]["entry"]["position"]
        self.assertEqual(direct, hooked)
        self.assertEqual(direct, "after_char")


# ---------------------------------------------------------------------------
# P1-2 / P2-4 extensions 别名清理
# ---------------------------------------------------------------------------


class ExtensionsAliasTests(unittest.TestCase):
    def test_camel_case_sensitive_is_cleared(self):
        orig = {"id": 1, "keys": ["a"], "content": "x", "extensions": {"caseSensitive": True}}
        merged = merge_edited_entry(orig, {"caseSensitive": None}, character_book=True)
        self.assertIsNone(normalize_entry(merged, character_book=True)["caseSensitive"])

    def test_camel_alias_migrates_to_snake(self):
        orig = {"id": 1, "keys": ["a"], "content": "x", "extensions": {"caseSensitive": True}}
        merged = merge_edited_entry(orig, {"caseSensitive": False}, character_book=True)
        ext = merged["extensions"]
        self.assertNotIn("caseSensitive", ext)
        self.assertIs(ext["case_sensitive"], False)

    def test_selective_logic_snake_alias_removed(self):
        orig = {"id": 1, "keys": ["a"], "extensions": {"selective_logic": 3}}
        merged = merge_edited_entry(orig, {"selectiveLogic": 1}, character_book=True)
        self.assertNotIn("selective_logic", merged["extensions"])
        self.assertEqual(normalize_entry(merged, character_book=True)["selectiveLogic"], 1)

    def test_selective_logic_none_does_not_revive(self):
        """传 None 清空时，旧蛇形值不能「复活」。"""
        orig = {"id": 1, "keys": ["a"], "extensions": {"selective_logic": 3}}
        merged = merge_edited_entry(orig, {"selectiveLogic": None}, character_book=True)
        self.assertNotIn("selective_logic", merged["extensions"])


# ---------------------------------------------------------------------------
# P1-3 / P2-5 顶层 ST 同义键
# ---------------------------------------------------------------------------


class MixedV2TopLevelTests(unittest.TestCase):
    def test_key_and_order_no_longer_shadowed(self):
        orig = {
            "id": 1, "key": ["old"], "keys": ["old"],
            "order": 50, "insertion_order": 50, "content": "x",
        }
        merged = merge_edited_entry(orig, {"key": ["new"], "order": 200}, character_book=True)
        norm = normalize_entry(merged, character_book=True)
        self.assertEqual(norm["key"], ["new"])
        self.assertEqual(norm["order"], 200)

    def test_untouched_top_level_keys_survive(self):
        orig = {"id": 1, "key": ["old"], "keys": ["old"], "content": "x"}
        merged = merge_edited_entry(orig, {"content": "y"}, character_book=True)
        self.assertEqual(merged["key"], ["old"])

    def test_insertion_order_alone_counts_as_v2(self):
        """只有 insertion_order 的条目也要按 V2 处理（P2-5）。"""
        merged = merge_edited_entry(
            {"id": 1, "insertion_order": 10}, {"order": 20}, character_book=False
        )
        self.assertEqual(merged["insertion_order"], 20)
        self.assertNotIn("order", merged)


# ---------------------------------------------------------------------------
# P1-4 extensions 非 dict
# ---------------------------------------------------------------------------


class BrokenExtensionsTests(unittest.TestCase):
    def test_non_dict_extensions_does_not_crash(self):
        for broken in (["corrupt"], "corrupt", 42):
            with self.subTest(broken=broken):
                merged = merge_edited_entry(
                    {"id": 1, "keys": ["a"], "content": "x", "extensions": broken},
                    {"group": "g1"},
                    character_book=True,
                )
                self.assertIsInstance(merged.get("extensions") or {}, dict)


# ---------------------------------------------------------------------------
# P2-1 / P2-2 / P2-3
# ---------------------------------------------------------------------------


class V2DefaultPositionTests(unittest.TestCase):
    def test_no_keys_constant_entry_does_not_materialise_position(self):
        """P2-1：无 keys 的 V2 常驻条目提交 after_char 时不该写出 position。"""
        merged = merge_edited_entry(
            {"id": 1, "constant": True, "content": "old"},
            {"content": "new", "position": "after_char"},
            character_book=True,
        )
        self.assertNotIn("position", merged)
        self.assertNotIn("position", merged.get("extensions") or {})

    def test_tavern_signals_no_false_positive(self):
        """P2-2：V2 无 keys 常驻条目的默认位置就是 after，不该报「position 不生效」。"""
        signals = tavern_only_signals(
            {"id": 1, "constant": True, "extensions": {"position": 1}},
            respect_position_order=False,
            character_book=True,
        )
        self.assertEqual(signals, [])

    def test_st_entry_still_reports_position(self):
        self.assertIn("position", tavern_only_signals({"position": 2}, respect_position_order=False))

    def test_top_level_string_position_can_be_cleared(self):
        """P2-3：传 None 要能清掉顶层字符串 position。"""
        merged = merge_edited_entry(
            {"keys": ["a"], "position": "before_char"}, {"position": None}, character_book=True
        )
        self.assertNotIn("position", merged)


# ---------------------------------------------------------------------------
# P1-6 structure_revision 覆盖 extensions.position
# ---------------------------------------------------------------------------


class RevisionCoversExtPositionTests(unittest.TestCase):
    def test_no_keys_v2_entry_extension_position_changes_revision(self):
        import copy

        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            book = {
                "id": "v2const",
                "format": "character_card_v2",
                "entries": [
                    {
                        "uid": "1",
                        "data": {"id": 1, "constant": True, "content": "x",
                                 "extensions": {"position": 1}},
                    }
                ],
            }
            before = store.structure_revision(book)
            changed = copy.deepcopy(book)
            changed["entries"][0]["data"]["extensions"]["position"] = 4
            self.assertNotEqual(before, store.structure_revision(changed))

    def test_st_entry_order_still_tracked(self):
        import copy

        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            book = {"id": "b1", "format": "st", "entries": [
                {"uid": "1", "data": {"key": ["a"], "content": "x", "order": 10}}]}
            before = store.structure_revision(book)
            changed = copy.deepcopy(book)
            changed["entries"][0]["data"]["order"] = 20
            self.assertNotEqual(before, store.structure_revision(changed))


# ---------------------------------------------------------------------------
# P1-5 损坏标记去重
# ---------------------------------------------------------------------------


class DamagedWarningDedupeTests(unittest.TestCase):
    def _warnings(self, filename, payload):
        """收集 5 次 ``list_books()`` 期间 logger 收到的全部消息。

        用纯测试替身而不是 ``logging.Handler``：本用例只关心「同一损坏只告警一次」，
        与 ``logging`` 的级别过滤 / 传播无关。替身也不需要真实 handler 链，
        因此不会因全局 logger 状态（如其他测试改过 root level）而变成闪烁。
        """
        records = []

        class _CaptureLogger:
            def _record(self, msg, *args, **kwargs):
                records.append(str(msg) % args if args else str(msg))

            debug = info = warning = error = exception = _record

        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory), logger=_CaptureLogger())
            store.books_dir.mkdir(parents=True, exist_ok=True)
            (store.books_dir / filename).write_text(payload, encoding="utf-8")
            for _ in range(5):
                store.list_books()
        return records

    def test_structural_error_warns_once(self):
        records = self._warnings("struct_bad.json", '{"id":"struct_bad","entries":"not-a-list"}')
        self.assertEqual(len(records), 1, records)

    def test_json_error_warns_once(self):
        records = self._warnings("syntax_bad.json", "{bad")
        self.assertEqual(len(records), 1, records)


# ---------------------------------------------------------------------------
# P2-9 / P2-10 缓存清理
# ---------------------------------------------------------------------------


class CacheCleanupTests(unittest.TestCase):
    def test_external_rewrite_drops_old_object_refs(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_book({"id": "b1", "name": "T", "entries": [
                {"uid": "1", "data": {"key": ["a"], "content": "x"}}]})
            old = store.get_book_view("b1")
            store.get_normalized_book(old)
            store.get_book_page("b1")
            path = store.books_dir / "b1.json"
            path.write_text(path.read_text(encoding="utf-8").replace('"T"', '"T2"'), encoding="utf-8")
            store.get_book_view("b1")
            entry = store._structure_cache.get("b1")
            self.assertTrue(entry is None or entry[0] is not old)
            norm = store._normalized_cache.get("b1")
            self.assertTrue(norm is None or norm[0] is not old)

    def test_delete_missing_file_clears_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_book({"id": "b1", "name": "T", "entries": []})
            store.get_book_view("b1")
            (store.books_dir / "b1.json").unlink()
            self.assertFalse(store.delete_book("b1"))
            self.assertEqual(store._book_cache, {})


# ---------------------------------------------------------------------------
# P2-6 / P2-7 / P2-8
# ---------------------------------------------------------------------------


class GroupOrderDefaultTests(unittest.TestCase):
    def test_group_override_uses_100_default(self):
        """``order: None`` 在组竞争里也要按 100 算，与渲染 / 预算同口径。"""
        book = _v2_book(
            [
                {"uid": "1", "key": ["hi"], "content": "A", "group": "g",
                 "groupOverride": True, "order": None},
                {"uid": "2", "key": ["hi"], "content": "B", "group": "g",
                 "groupOverride": True, "order": 50},
            ],
            fmt="st",
        )
        result = scan_worldbooks([book], ["hi"], prioritize_inclusion=False)
        uids = [c["uid"] for c in result["activated"]]
        self.assertEqual(uids, ["0"], uids)  # 条目 1（order 默认 100）应获胜


class NoneKeywordTests(unittest.TestCase):
    def test_as_list_drops_none(self):
        self.assertEqual(as_list([None, "foo"]), ["foo"])

    def test_entry_groups_drops_none(self):
        self.assertEqual(_entry_groups({"group": [None, "g"]}), ["g"])


class GroupWeightOverflowTests(unittest.TestCase):
    def test_huge_weights_do_not_raise(self):
        book = _v2_book(
            [
                {"uid": "1", "key": ["hi"], "content": "A", "group": "g", "groupWeight": 1e308},
                {"uid": "2", "key": ["hi"], "content": "B", "group": "g", "groupWeight": 1e308},
            ],
            fmt="st",
        )
        result = scan_worldbooks([book], ["hi"])
        self.assertEqual(len(result["activated"]), 1)

    def test_group_weight_still_finite(self):
        self.assertTrue(_group_weight({"groupWeight": 1e308}) < INF)

    def test_required_scan_depth_tolerates_dirty_global(self):
        """P2-8 后半段：``global_depth`` 也可能来自手改的 settings.json。"""
        from core.matcher import required_scan_depth

        for value in ("abc", INF, None, "", True):
            with self.subTest(value=value):
                self.assertEqual(required_scan_depth([], value), 0)
        self.assertEqual(required_scan_depth([], 8), 8)


# ---------------------------------------------------------------------------
# P2-11 分页参数容错
# ---------------------------------------------------------------------------


class PaginationArgToleranceTests(unittest.TestCase):
    def test_list_targets_limit_dirty(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            self.assertEqual(store.list_targets(limit="bad"), [])
            self.assertEqual(store.list_targets(limit=INF), [])

    def test_get_book_page_dirty_args(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_book({"id": "b1", "name": "T", "entries": [
                {"uid": str(i), "data": {"key": ["a"], "content": "x"}} for i in range(5)]})
            page = store.get_book_page("b1", offset="bad", limit="bad")
            self.assertFalse(page["conflict"])
            self.assertEqual(page["total"], 5)


# ---------------------------------------------------------------------------
# 前端静态断言
# ---------------------------------------------------------------------------


class FrontendSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")

    def test_loading_carries_locked_revision(self):
        """P1-8：重试必须用本轮分页锁定的 revision，不是被编辑覆写的全局值。"""
        self.assertIn("revision: expectedRevision", self.source)
        self.assertIn("state.loading.revision", self.source)
        self.assertIn("const lockedRevision = (state.loading && state.loading.revision) || state.revision;", self.source)

    def test_sync_book_views_helper_used(self):
        """P1-9：移书 / 删组 / 改范围必须同时刷主视图与抽屉。"""
        self.assertIn("function syncBookViews()", self.source)
        start = self.source.index("function syncBookViews()")
        block = self.source[start : self.source.index("function applyLocalMove(", start)]
        self.assertIn("renderEntries()", block)
        self.assertIn("renderDrawer()", block)
        # openScope 保存范围后也必须走 syncBookViews：抽屉里就显示着范围，
        # 只重绘书库与表格会让它停在旧值。
        scope_block = self.source[
            self.source.index('$("#modal [data-act=save]").onclick') :
            self.source.index("}, { close: true });", self.source.index('$("#modal [data-act=save]").onclick'))
        ]
        self.assertIn("updateFilterUI(); syncBookViews();", scope_block)
        self.assertNotIn("updateFilterUI(); renderLibrary(); renderEntries();", self.source)

    def test_drawer_patch_supports_factory(self):
        """P1-10：布尔翻转 / 数组增删必须基于排队时的最新快照计算。"""
        self.assertIn("typeof patchOrFn === \"function\" ? patchOrFn(latest) : patchOrFn", self.source)
        self.assertIn("savePatch(entry, (cur) => ({ disable:", self.source)
        self.assertIn("savePatch(entry, (cur) => ({ key: [...keyArray(cur.key), value] })", self.source)

    def test_create_entry_checks_book_after_wait_all(self):
        """P1-11：waitAll 结束后必须再校验一次 activeBookId。"""
        block = self.source[
            self.source.index("async function createEntry(") : self.source.index(
                "/* ---------------- scope modal"
            )
        ]
        reload_at = block.index("await reloadBook({ waitAll: true });")
        after = block[reload_at:]
        self.assertIn("if (bookId !== state.activeBookId) return;", after)
        # state.page 必须在校验之后
        self.assertLess(
            after.index("if (bookId !== state.activeBookId) return;"),
            after.index("state.page = 1e6"),
        )

    def test_batch_delete_refreshes_and_resets(self):
        """P1-12：批量删书半途失败也要刷新；切书要重置书内状态。"""
        self.assertIn("function resetBookLocalState()", self.source)
        block = self.source[
            self.source.index('$("#deleteBookBtn").onclick') : self.source.index(
                '$("#newBookBtn").onclick'
            )
        ]
        self.assertIn("let deleted = 0;", block)
        self.assertIn("resetBookLocalState();", block)
        new_book = self.source[
            self.source.index('$("#newBookBtn").onclick') : self.source.index(
                '$("#importBtn").onclick'
            )
        ]
        self.assertIn("resetBookLocalState();", new_book)

    def test_reset_book_local_state_syncs_multi_ui(self):
        """P1-12：只改 state 不够，多选按钮与工具栏的可见性要手动同步。"""
        block = self.source[
            self.source.index("function resetBookLocalState()") : self.source.index(
                "function syncBookViews()"
            )
        ]
        self.assertIn('multiBtn.classList.remove("active")', block)
        self.assertIn('multiBtn.title = T("entries.multiSelect")', block)
        self.assertIn("multiBar.hidden = true", block)

    def test_override_specs_have_fallbacks(self):
        """P1-13：取消跟随时若 settings 缺键，必须写 fallback 而不是 undefined。

        断言按**结构**判定（每个覆盖项一条 fallback），不再硬编码条数：
        硬编码会让「新增一个可覆盖设置」变成无意义的测试改动，而它本来
        不该关心有几个开关。
        """
        self.assertIn("function mtOverrideSeed(spec)", self.source)
        block = self.source[
            self.source.index("const MT_OVERRIDES = [") : self.source.index(
                "function mtOverrideSeed("
            )
        ]
        for key in ("scan_depth", "budget_chars", "delay_scan_policy"):
            self.assertIn(f'key: "{key}"', block)
        # 每个挂 key: 的覆盖项都必须带 fallback，避免出现 undefined 起始值。
        self.assertEqual(
            block.count("key:"),
            block.count("fallback:"),
            "MT_OVERRIDES 里存在缺少 fallback 的覆盖项：\n" + block,
        )
        self.assertNotIn("matchTest.overrides[followKey] = state.settings ? state.settings[followKey] : undefined;", self.source)

    def test_escape_closes_modal_and_match_test(self):
        """P2-17：没有编辑器时 Esc 也要能关掉弹窗与匹配测试面板。"""
        block = self.source[
            self.source.index('document.addEventListener("keydown"') : self.source.index(
                'if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s")'
            )
        ]
        self.assertIn("closeMatchTest()", block)
        self.assertIn('$("#modalMask")', block)

    def test_empty_book_resets_controls(self):
        """P2-18：没有书时控件要一起禁用 / 清空。"""
        block = self.source[
            self.source.index("function renderEntries()") : self.source.index(
                '$("#bookTitle").textContent = state.book.name;'
            )
        ]
        self.assertIn('$("#bookScopeBadge").className = "badge";', block)
        # 「有书 / 无书」两态改用同一个 id 清单维护：P2-18 的「新建」按钮与
        # F-20 的「范围 / 多选」按钮必须都在里面，否则下次又只改一边。
        for button_id in ("newEntryBtn", "bookScopeBtn", "entryMultiBtn"):
            self.assertIn(f'"{button_id}"', block)
        self.assertIn("el.disabled = true", block)
        self.assertIn('$("#checkAll").checked = false;', block)

    def test_position_change_does_not_render_whole_editor(self):
        """P2-18：改插入位置只切深度行的禁用态，不整区重绘。"""
        self.assertIn("const depthRow = $(\"#eDepthRoleRow\");", self.source)
        self.assertNotIn('if (f.id === "ePosition") renderEditor();', self.source)

    def test_import_guard(self):
        """P2-19：批量导入要防重入。"""
        self.assertIn("if (state.importing) return;", self.source)
        self.assertIn("state.importing = true;", self.source)

    def test_move_toast_after_success(self):
        """P2-19：拖拽移书的成功提示要在请求成功之后。"""
        block = self.source[
            self.source.index('el.ondrop = async (e) => {') : self.source.index(
                'el.querySelector("[data-group-menu]").onclick'
            )
        ]
        self.assertLess(
            block.index('await bridge.apiPost("books/move"'),
            block.index('toast(T("toast.movedToGroup"'),
        )

    def test_warn_colors_use_semantic_variables(self):
        """P2-19：暗色下硬编码橙色对比度不足，必须走 --warn / --warn-soft。"""
        css = (ROOT / "views" / "worldinfo" / "style.css").read_text(encoding="utf-8")
        self.assertNotIn("#b5761f", css)
        self.assertNotIn("#c2410c", css)
        dirty = css.split(".editor-head .status.dirty{", 1)[1].split("}", 1)[0]
        self.assertIn("var(--warn)", dirty)
        mt_warn = css.split(".mt-warn{", 1)[1].split("}", 1)[0]
        self.assertIn("var(--warn)", mt_warn)
        self.assertIn("var(--warn-soft)", mt_warn)


# ---------------------------------------------------------------------------
# 结构加固：V2 书级格式的单一事实源
# ---------------------------------------------------------------------------


class V2BookFlagSourceTests(unittest.TestCase):
    """V2 书级标志不允许再散落在各处手写。

    「是不是 V2 书」原先写成
    ``str(book.get("format") or "") in ("character_book", "character_card_v2")``，
    在 ``main`` / ``positions`` / ``matcher`` / ``runtime`` / ``storage`` 里共 8
    份拷贝。每多一份拷贝，就多一次「漏掉一种格式 → 静默退回 ST 默认位置」
    的机会。这里把两件事锁死：判断本身只有一份实现，且内部调用路径不许
    省略这个参数。
    """

    def test_helper_truth_table(self):
        from core.parser import is_v2_book

        self.assertTrue(is_v2_book({"format": "character_book"}))
        self.assertTrue(is_v2_book({"format": "character_card_v2"}))
        self.assertFalse(is_v2_book({"format": "st_entries_object"}))
        self.assertFalse(is_v2_book({"format": "st_root_object"}))
        self.assertFalse(is_v2_book({"format": "st_entries_array"}))
        # 脏数据不能让整轮 Hook 崩掉。
        self.assertFalse(is_v2_book({"format": None}))
        self.assertFalse(is_v2_book({"format": ""}))
        self.assertFalse(is_v2_book({}))
        self.assertFalse(is_v2_book(None))
        self.assertFalse(is_v2_book("character_book"))
        self.assertFalse(is_v2_book(["character_book"]))

    def test_helper_accepts_mapping_proxy(self):
        """冻结视图（``MappingProxyType``）也必须认得出来。"""
        from types import MappingProxyType

        from core.parser import is_v2_book

        self.assertTrue(is_v2_book(MappingProxyType({"format": "character_card_v2"})))
        self.assertFalse(is_v2_book(MappingProxyType({"format": "st_entries_object"})))

    def test_formats_constant_matches_helper(self):
        from core.parser import V2_BOOK_FORMATS, is_v2_book

        self.assertEqual(V2_BOOK_FORMATS, frozenset({"character_book", "character_card_v2"}))
        for fmt in V2_BOOK_FORMATS:
            with self.subTest(fmt=fmt):
                self.assertTrue(is_v2_book({"format": fmt}))

    def test_no_duplicated_v2_literal_outside_parser(self):
        """除 ``core/parser.py`` 的定义外，不许再手写这两个格式的元组判断。"""
        pattern = re.compile(r'"character_book"\s*,\s*"character_card_v2"')
        parser_text = (ROOT / "core" / "parser.py").read_text(encoding="utf-8")
        # 事实源本身必须存在（docstring 里提到旧写法是允许的）。
        self.assertIn(
            'V2_BOOK_FORMATS: frozenset[str] = frozenset({"character_book", "character_card_v2"})',
            parser_text,
        )
        offenders = []
        for path in [ROOT / "main.py", *(ROOT / "core").glob("*.py")]:
            if path.name == "parser.py":
                continue
            for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1
            ):
                if pattern.search(line.split("#", 1)[0]):
                    offenders.append(f"{path.name}:{lineno}")
        self.assertEqual(offenders, [], offenders)

    def test_positions_order_block_shares_constant(self):
        """``order_block`` 拿到的是 ``{book_id: format}``，只能比对常量。"""
        for fmt in ("character_book", "character_card_v2"):
            with self.subTest(fmt=fmt):
                activated = [
                    {"book_id": "v2", "entry": {"position": 1}},
                    {"book_id": "st", "entry": {"position": 0}},
                ]
                ordered = order_block(
                    activated,
                    {"v2": fmt, "st": "st_entries_object"},
                    enabled=True,
                )
                self.assertEqual([item["book_id"] for item in ordered], ["st", "v2"], fmt)

    def test_entry_order_key_requires_book_flag(self):
        """省略书级标志必须立刻失败，而不是安静地退回单条猜测。"""
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            item = {"uid": "1", "data": {"id": 1, "constant": True, "content": "x"}}
            with self.assertRaises(TypeError):
                store._entry_order_key(item)
            # 显式传参照常工作。
            self.assertIsInstance(
                store._entry_order_key(item, character_book=True), str
            )

    def test_entry_order_key_v2_sees_extension_position(self):
        """必填标志生效：V2 分支要读 ``extensions.position``，ST 分支只读顶层。"""
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            item = {
                "uid": "1",
                "data": {"id": 1, "constant": True, "content": "x",
                         "extensions": {"position": 4}},
            }
            v2_key = store._entry_order_key(item, character_book=True)
            st_key = store._entry_order_key(item, character_book=False)
            self.assertIn("4", v2_key)
            self.assertNotIn("4", st_key)

    def test_entry_view_v2_constant_entry_uses_v2_default_position(self):
        """编辑器必须看到 V2 的默认位置 ``after_char``，而不是 ST 的 ``0``。

        这条曾是真 BUG：``_entry_view()`` 不传书级格式，于是 V2 里没有
        ``keys`` / ``secondary_keys`` / ``insertion_order`` 的常驻条目单看自身
        认不出形态，编辑器把它显示在「角色定义之前」。存储的 JSON 没坏，
        但用户看到的插入位置是错的。
        """
        module = load_plugin_module()
        item = {"uid": "1", "data": {"id": 1, "constant": True, "content": "x", "enabled": True}}
        v2_view = module._entry_view(item, character_book=True)
        st_view = module._entry_view(item, character_book=False)
        self.assertEqual(v2_view["data"]["position"], "after_char")
        self.assertEqual(st_view["data"]["position"], 0)

    def test_entry_view_requires_book_flag(self):
        module = load_plugin_module()
        with self.assertRaises(TypeError):
            module._entry_view({"uid": "1", "data": {}})


class DeployLocalTests(unittest.TestCase):
    """P1-7：``.env`` / 字节码过滤必须与大小写无关。

    原先这里加载已删除的 ``tools/deploy_local.py``。为确保**发布包**侧的口径
    不退化，改为直接测 ``tools/package.py`` 的 ``_excluded_name()`` ——
    ``deploy_local.py`` 只影响本机开发目录，而 ``package.py`` 影响每一个下载
    这个插件的用户。
    """

    @classmethod
    def setUpClass(cls):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "package_probe", ROOT / "tools" / "package.py"
        )
        cls.pkg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.pkg)

    def test_env_filter_is_case_insensitive(self):
        """Windows 上 ``.ENV`` 与 ``.env`` 是同一个文件。"""
        for name in (".env", ".ENV", ".Env", ".env.local", ".ENV.LOCAL"):
            with self.subTest(name=name):
                self.assertTrue(self.pkg._excluded_name(name), name)

    def test_bytecode_and_system_files_are_excluded(self):
        self.assertTrue(self.pkg._excluded_name("mod.pyc"))
        self.assertTrue(self.pkg._excluded_name("mod.PYO"))
        self.assertTrue(self.pkg._excluded_name(".GITIGNORE"))
        self.assertTrue(self.pkg._excluded_name("THUMBS.DB"))

    def test_regular_source_file_is_not_excluded(self):
        self.assertFalse(self.pkg._excluded_name("main.py"))
        self.assertFalse(self.pkg._excluded_name("README.md"))

    def test_dangerous_local_sync_script_is_not_distributed(self):
        """``tools/deploy_local.py`` 已移除，不许再进发布包。

        它会在用户磁盘上 ``unlink()`` / ``rmtree()``，5 轮审核里出过 3 次
        P0/P1 边界缺陷（详见 ``dev/docs/DEVELOPMENT.md`` §「为什么删掉本地同步
        脚本」）。删掉它之后本地流程改为「打包 → WebUI 上传」。
        """
        self.assertFalse(
            (ROOT / "tools" / "deploy_local.py").exists(),
            "deploy_local.py 已按决策删除，不要重新引入",
        )
        names = {name for _, name in self.pkg.iter_package_files(ROOT)}
        self.assertNotIn("tools/deploy_local.py", names)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
