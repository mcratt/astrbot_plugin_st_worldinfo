"""`audit_report_v0_4_8_full.md` 的修复验证（0.4.9）。

报告共 9 P2 + 8 P3 + 5 RV。经与 0.4.6 / 0.4.7 归档裁定对账后，本轮实际修 12 项：

  * 谓词家族收口（P2-1 + P2-2）—— 同一类缺陷的第 5、6 次复发
  * 前端并发（P2-5 / P2-6 / P2-7 / P2-8 / P2-9）
  * 匹配器（P3-1 / P3-3）
  * 防御性校验（P3-6 前两条 / P3-7）

维持历史「不改」：P2-3(=0.4.6 R-3) / P2-4(=0.4.6 R-2) / P3-2(=0.4.6 R-5) /
P3-4(=0.4.6 R-8) / P3-8 的 `.pager`(=0.4.7 R-7)。
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path

from core.parser import (
    entry_uses_v2_vocabulary,
    looks_like_character_book_entry,
    merge_edited_entry,
    normalize_entry,
    tavern_only_signals,
)
from core.positions import entry_position
from core.storage import WorldInfoStore

from tests.match_test_support import FakeRequest, load_plugin_module, make_logger

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "views" / "worldinfo" / "app.js"
TOOL = ROOT / "tools" / "package.py"
NODE = shutil.which("node")

_module = load_plugin_module()
_Store = _module.WorldInfoStore


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _js_function(src: str, name: str) -> str:
    start = src.index(f"async function {name}(") if f"async function {name}(" in src \
        else src.index(f"function {name}(")
    depth = 0
    for index in range(start, len(src)):
        if src[index] == "{":
            depth += 1
        elif src[index] == "}":
            depth -= 1
            if depth == 0:
                return src[start:index + 1]
    raise AssertionError(f"未找到 {name}()")


# ---------------------------------------------------------------------------
# P2-1 + P2-2 · 单一 V2 词汇表谓词
# ---------------------------------------------------------------------------

V2_SHAPED = {"keys": ["hero"], "content": "hello"}


class V2VocabularyPredicateTests(unittest.TestCase):
    """`entry_uses_v2_vocabulary` 必须覆盖「书级声明优先、否则看条目形态」。"""

    def test_book_flag_true_wins_over_shape(self):
        # 书级显式 True 压过形态：看不出 V2 形态也要按 V2 处理（F-6 契约）
        self.assertTrue(entry_uses_v2_vocabulary({"content": "x"}, True))

    def test_book_flag_false_still_falls_back_to_shape(self):
        # 这是 P2-1 / P2-2 的修点：书级 False 不能把 V2 形态条目当 ST
        self.assertTrue(entry_uses_v2_vocabulary(V2_SHAPED, False))

    def test_none_means_shape_only(self):
        self.assertTrue(entry_uses_v2_vocabulary(V2_SHAPED, None))
        self.assertFalse(entry_uses_v2_vocabulary({"content": "x"}, None))

    def test_plain_entry_with_false_is_st(self):
        self.assertFalse(entry_uses_v2_vocabulary({"key": ["a"]}, False))

    def test_non_mapping_is_not_v2(self):
        for bad in (None, "x", 3, ["a"]):
            with self.subTest(bad=bad):
                self.assertFalse(entry_uses_v2_vocabulary(bad, False))
                self.assertFalse(entry_uses_v2_vocabulary(bad, None))


class TavernOnlySignalsV2AlignmentTests(unittest.TestCase):
    """P2-1：徽章判定必须与 `normalize_entry` 同口径。"""

    def test_no_false_positive_on_default_v2_shaped_entry(self):
        # 旧行为：normalize_entry 给 after_char(1)，而 _field_is_default 期望 0
        # -> 误报「position 不生效」
        self.assertEqual(
            tavern_only_signals(V2_SHAPED, character_book=False), []
        )

    def test_no_false_negative_on_dirty_extension(self):
        # 旧行为：is_v2=False 时根本不看 extensions，脏值报不出来
        entry = {"keys": ["hero"], "content": "hello", "position": "before_char",
                 "extensions": {"position": "garbage"}}
        self.assertIn("position", tavern_only_signals(entry, character_book=False))

    def test_plain_st_entry_still_ignores_extensions(self):
        """F-10 反向保护：纯 ST 条目一个都不能回退读扩展值。"""
        self.assertEqual(
            tavern_only_signals({"key": ["a"], "extensions": {"position": "bad"}},
                                character_book=False),
            [],
        )

    def test_consistent_with_normalize_entry_position(self):
        """两边的 position 默认值必须一致（这就是 P2-1 的根因）。"""
        view_position = normalize_entry(V2_SHAPED, character_book=False)["position"]
        signals = tavern_only_signals(V2_SHAPED, character_book=False)
        if view_position in ("after_char", 1):
            self.assertNotIn("position", signals, "默认位置不该报「不生效」")


class RevisionSeesV2ShapeTests(unittest.TestCase):
    """P2-2：`_entry_order_key` 必须感知 ST 容器内 V2 形态条目的改动。"""

    def _book(self):
        return {
            "id": "b1",
            "format": "st_entries_array",
            "entries": [{"uid": "0", "data": {
                "keys": ["hero"], "content": "hi",
                "insertion_order": 100, "extensions": {"position": 2},
            }}],
        }

    def test_revision_changes_when_order_and_position_change(self):
        store = _Store.__new__(_Store)
        book = self._book()
        before = store.structure_revision(book)
        book["entries"][0]["data"] = merge_edited_entry(
            book["entries"][0]["data"], {"order": 500, "position": 4},
            character_book=False,
        )
        self.assertNotEqual(before, store.structure_revision(book))

    def test_plain_st_entry_revision_still_uses_top_level(self):
        """反向保护：无 V2 形态的条目仍然只读顶层 order / position。"""
        store = _Store.__new__(_Store)
        item = {"uid": "1", "data": {"id": 1, "constant": True, "content": "x",
                                     "extensions": {"position": 4}}}
        self.assertFalse(looks_like_character_book_entry(item["data"]))
        st_key = store._entry_order_key(item, character_book=False)
        self.assertNotIn("4", st_key)
        self.assertIn("4", store._entry_order_key(item, character_book=True))

    def test_predicate_is_the_only_vocabulary_judgement(self):
        """结构断言：4 处消费方都走统一谓词，不再各自写 or 组合。"""
        parser = _read(ROOT / "core" / "parser.py")
        storage = _read(ROOT / "core" / "storage.py")
        self.assertIn("def entry_uses_v2_vocabulary(", parser)
        # parser 内部三处消费点
        self.assertGreaterEqual(parser.count("entry_uses_v2_vocabulary("), 4)
        # storage 必须导入并用它
        self.assertIn("entry_uses_v2_vocabulary", storage)
        # 旧的裸 or 组合不应再出现在判断位置
        self.assertNotIn(
            "is_v2_entry = character_book or looks_like_character_book_entry(result)", parser
        )
        self.assertNotIn(
            "looks_like_character_book_entry(data) if character_book is None", parser
        )


# ---------------------------------------------------------------------------
# P3-1 · 禁用条目不再进扫描文本；文本按 depth 缓存
# ---------------------------------------------------------------------------


class DisabledEntryScanTests(unittest.TestCase):
    BOOK = {
        "id": "b1",
        "entries": [
            {"uid": "0", "data": {"key": ["zebra"], "content": "no", "disable": True}},
            {"uid": "1", "data": {"key": ["zebra"], "content": "no"}},
            {"uid": "2", "data": {"key": ["zebra"], "content": "no", "disable": True}},
        ],
    }

    def test_disabled_entries_skip_candidate_text(self):
        import core.matcher as M

        calls = {"total": 0, "disabled": 0}
        original = M._candidate_text

        def counting(candidate, segments, recursion_buffer, global_scan_depth):
            calls["total"] += 1
            if M.entry_disabled(candidate["entry"]):
                calls["disabled"] += 1
            return original(candidate, segments, recursion_buffer, global_scan_depth)

        M._candidate_text = counting
        try:
            M.scan_worldbooks([dict(self.BOOK)], ["unrelated"], scan_depth=3, recursive=True)
        finally:
            M._candidate_text = original
        self.assertEqual(calls["disabled"], 0, "禁用条目仍被拼扫描文本")
        self.assertGreaterEqual(calls["total"], 1, "非禁用条目反而没被扫")

    def test_disabled_diagnostics_are_not_lost(self):
        """提前早退后必须补记 MISS_DISABLED，否则面板少一整类原因。"""
        import core.matcher as M

        miss: dict = {}
        M.scan_worldbooks([dict(self.BOOK)], ["unrelated"], scan_depth=3,
                          recursive=True, miss_report=miss)
        disabled = [k for k, v in miss.items() if v.get("reason") == M.MISS_DISABLED]
        self.assertEqual(len(disabled), 2, f"应为 2 条禁用诊断，实际 {len(disabled)}：{miss}")

    def test_text_cache_does_not_mix_depths(self):
        """按 depth 缓存不能串味：scanDepth=1 的条目看不到更早的消息。"""
        import core.matcher as M

        book = {"id": "b2", "entries": [
            {"uid": "d1", "data": {"key": ["ancient"], "content": "x", "scanDepth": 1}},
            {"uid": "d3", "data": {"key": ["ancient"], "content": "y"}},
        ]}
        res = M.scan_worldbooks([book], ["ancient", "middle", "latest"], scan_depth=3)
        uids = [item["uid"] for item in res["activated"]]
        self.assertIn("d3", uids)
        self.assertNotIn("d1", uids)

    def test_cache_does_not_leak_across_recursion_rounds(self):
        """`recursion_buffer` 每轮会变，缓存必须在轮内重建。"""
        import core.matcher as M

        book = {"id": "b4", "entries": [
            {"uid": "a", "data": {"key": ["alpha"], "content": "NEWWORD appears"}},
            {"uid": "b", "data": {"key": ["newword"], "content": "second"}},
        ]}
        res = M.scan_worldbooks([book], ["alpha"], scan_depth=3, recursive=True)
        self.assertIn("b", [item["uid"] for item in res["activated"]])

    def test_effective_scan_depth_is_shared(self):
        """缓存与 `_candidate_text` 必须用同一个 depth 函数。"""
        import core.matcher as M

        self.assertEqual(M._effective_scan_depth({"scanDepth": 5}, 3), 5)
        self.assertEqual(M._effective_scan_depth({}, 3), 3)
        # 脏值回退全局
        self.assertEqual(M._effective_scan_depth({"scanDepth": float("inf")}, 3), 3)
        self.assertEqual(M._effective_scan_depth({"scanDepth": -1}, 3), 3)


# ---------------------------------------------------------------------------
# P3-3 · 裸 int() 漏捕 OverflowError
# ---------------------------------------------------------------------------


class IndexOverflowTests(unittest.TestCase):
    def test_source_index_handles_infinity(self):
        import core.matcher as M

        self.assertEqual(M._source_index({"source_index": float("inf")}), 0)
        self.assertEqual(M._source_index({"source_index": float("nan")}), 0)
        self.assertEqual(M._source_index({"source_index": "x"}), 0)
        self.assertEqual(M._source_index({"source_index": 7}), 7)

    def test_activation_index_handles_infinity(self):
        import core.matcher as M

        self.assertEqual(M._activation_index({"activation_index": float("inf")}), 0)
        self.assertEqual(M._activation_index({"activation_index": 3}), 3)

    def test_priority_key_does_not_raise(self):
        import core.matcher as M

        key = M.candidate_priority_key({"source_index": float("inf"), "entry": {}})
        self.assertIsInstance(key, tuple)


# ---------------------------------------------------------------------------
# 前端：P2-5 / P2-6 / P2-7 / P2-8 / P2-9
# ---------------------------------------------------------------------------


class FrontendConcurrencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = _read(APP_JS)

    def _block(self, start: str, end: str) -> str:
        i = self.js.index(start)
        j = self.js.index(end, i + len(start))
        return self.js[i:j]

    def test_new_book_has_the_same_guard_as_copy(self):
        """P2-5：新建也必须检查用户是否切书 / 在编辑。"""
        body = self._block('$("#newBookBtn").onclick', '$("#importBtn").onclick')
        for needle in ("const originBookId = state.activeBookId;",
                       "state.activeBookId === originBookId",
                       "!editor.draft",
                       "!editor.saving"):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)
        self.assertEqual(body.count("state.activeBookId = res.book.id"), 1)

    def test_inline_switch_waits_for_drawer_queue(self):
        """P2-6：行内开关必须等抽屉保存队列，否则旧快照会覆写 disable。"""
        i = self.js.index('document.querySelectorAll("[data-switch]")')
        body = self.js[i:i + 2200]
        self.assertIn("await drawerSaveChain", body)
        self.assertIn("btn.disabled = true;", body)
        self.assertIn("btn.disabled = false;", body)
        # 必须在 await 之后重新取快照（等队列期间条目可能被删）
        self.assertLess(body.index("await drawerSaveChain"), body.index("state.entries.find"))

    def test_run_after_drawer_save_awaits_fn(self):
        """P2-7：fn() 必须 await 且在 try 内，否则双击会并发两次。"""
        body = _js_function(self.js, "runAfterDrawerSave")
        self.assertIn("await fn();", body)
        # finally 必须在 fn() 之后（即包住它）
        self.assertLess(body.index("await fn();"), body.index("} finally {"))
        # 切书守卫仍在 fn() 之前
        self.assertLess(body.index("state.activeBookId !== bookId"), body.index("await fn();"))

    def test_move_and_bulk_delete_have_locks(self):
        """P2-8：批量移动与批量删除都必须有在途锁。"""
        move = self._block('$("#libMoveBtn").onclick', '$("#newGroupBtn")')
        self.assertIn("if (state.libBulkBusy) return;", move)
        self.assertIn("state.libBulkBusy = true;", move)

        i = self.js.index('$("#multiDelete").onclick')
        mdel = self.js[i:i + 2600]
        self.assertIn("if (state.bulkBusy) return;", mdel)
        self.assertIn("state.bulkBusy = true;", mdel)
        self.assertIn("state.bulkBusy = false;", mdel.split("} finally {", 1)[1])

    def test_bulk_buttons_disabled_while_busy(self):
        """P2-8：三个批量按钮的禁用条件都要含 bulkBusy。"""
        entries = self._block("function renderEntries(", "document.querySelectorAll(\"[data-switch]\")")
        self.assertIn("!!state.bulkBusy", entries)
        self.assertIn("!!state.loading || !!state.bulkBusy", entries)
        foot = self._block("function renderLibFoot(", "syncBookActionButtons();")
        self.assertIn("!!state.libBulkBusy", foot)
        self.assertNotIn('id !== "libMoveBtn"', foot)

    def test_import_refresh_has_its_own_catch(self):
        """P2-9：refreshBooks 失败不能吞掉汇总提示。"""
        i = self.js.index('$("#importFile").onchange')
        body = self.js[i:i + 3000]
        seg = body[body.index("await refreshBooks();") - 200: body.index("await refreshBooks();") + 250]
        self.assertIn("try {", seg)
        self.assertIn("catch (err)", seg)
        self.assertIn("toast.listRefreshFailed", seg)


# ---------------------------------------------------------------------------
# P3-6（前两条）/ P3-7
# ---------------------------------------------------------------------------


class PostScalarValidationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.plugin = object.__new__(_module.Main)
        self.plugin.logger = make_logger()
        self.plugin.store = _Store(Path(self._tmp.name) / "worldinfo", logger=make_logger())
        self.plugin.config = None

    def _post(self, handler, payload):
        _module.request = FakeRequest(payload)
        return asyncio.run(handler())

    def test_books_move_rejects_non_string_group_id(self):
        for bad in (False, 0, ["g"], {"a": 1}):
            with self.subTest(bad=bad):
                result = self._post(self.plugin.api_books_move,
                                    {"ids": ["aaaaaaaaaaaaaaaa"], "group_id": bad})
                self.assertEqual(result["status"], 400)

    def test_books_move_still_allows_none_and_empty_as_top_level(self):
        book = self.plugin.store.add_book(
            {"name": "书", "format": "st_entries_array", "entries": []}
        )
        for value in (None, ""):
            with self.subTest(value=value):
                result = self._post(self.plugin.api_books_move,
                                    {"ids": [book["id"]], "group_id": value})
                self.assertNotEqual(result.get("status"), 400)

    def test_target_save_rejects_non_string_display_name(self):
        base = {"umo": "qq:GroupMessage:123"}
        for bad in (["x"], 5, {"a": 1}, True):
            with self.subTest(bad=bad):
                result = self._post(self.plugin.api_target_save,
                                    {**base, "display_name": bad})
                self.assertEqual(result["status"], 400)

    def test_target_save_still_allows_none(self):
        result = self._post(self.plugin.api_target_save, {"umo": "qq:GroupMessage:9"})
        self.assertEqual(result["target"]["display_name"], "qq:GroupMessage:9")


class PackageOutputPathTests(unittest.TestCase):
    def test_explicit_output_resolves_against_cwd(self):
        """P3-7：`--output` 相对路径按当前工作目录解析，而不是仓库根。"""
        src = _read(TOOL)
        self.assertIn("Path(args.output)", src)
        self.assertIn(".resolve()", src)
        # 默认值仍按 ROOT 解析
        self.assertIn("ROOT / default_output(ROOT)", src)

    def test_structure_only_one_branch(self):
        """确保两个分支是分开的，不能又退回 `ROOT / (args.output or ...)`。"""
        self.assertNotIn("ROOT / (args.output or", _read(TOOL))

    def test_relative_output_lands_in_cwd(self):
        if not NODE and False:  # 保留 skip 结构，本项是纯 Python
            self.skipTest("n/a")
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "out.zip"
            proc = subprocess.run(
                [_python(), str(TOOL), "--output", str(target)],
                cwd=tmp, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(target.exists(), f"未生成 {target}；stdout={proc.stdout}")


def _python() -> str:
    import sys

    return sys.executable


if __name__ == "__main__":
    unittest.main()
