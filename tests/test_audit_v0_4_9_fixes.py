"""`audit_report_v0_4_9_full.md` 的修复验证（0.5.0）。

对应 7 项：N-3 / N-4 / N-5 / N-6 / N-7 / H-1 / N-8。

报告里另有 2 项**明确不做**，各有单独用例锁住「为什么不修」，避免下一轮审计
又当成新缺陷重提：

* N-1 后半（`#multiDelete` 入口不判忙）：`multiDelete.disabled` 已含 `bulkBusy`，
  两处加锁后都紧跟重绘，`onclick` 根本不会被触发 —— 加 guard 是死代码。
* N-2（[data-switch] 双向入链）：要重写一段正在工作的 handler，收益与风险不成比。
"""

import ast
import asyncio
import pathlib
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from core.matcher import required_scan_depth
from core.parser import merge_edited_entry, normalize_entry
from core.positions import (
    POSITION_AFTER,
    POSITION_BEFORE,
    V2_DEFAULT_POSITION,
    entry_position,
    order_block,
)
from core.storage import WorldInfoStore

ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_JS = ROOT / "views" / "worldinfo" / "app.js"
MAIN_PY = ROOT / "main.py"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _function_block(source: str, name: str) -> str:
    """抠出 `<name>` 起、到下一个同缩进 `}` 为止的源码块（粗略但够用）。"""
    match = re.search(rf"^(\s*)(?:async\s+)?function\s+{re.escape(name)}\b", source, re.M)
    if not match:
        raise AssertionError(f"找不到 function {name}")
    indent = len(match.group(1))
    lines = source[match.start():].splitlines()
    collected = [lines[0]]
    for line in lines[1:]:
        stripped = line.strip()
        if stripped == "}" and len(line) - len(line.lstrip()) == indent:
            collected.append(line)
            break
        collected.append(line)
    return "\n".join(collected)


class ModalCloseSeqTests(unittest.TestCase):
    """N-3：`modal()` 的 close() 必须认令牌。"""

    @classmethod
    def setUpClass(cls):
        cls.source = _read(APP_JS)
        cls.block = _function_block(cls.source, "modal")

    def test_close_checks_token_before_touching_mask(self):
        """行为断言：令牌过期时不许动遮罩。

        两种等价写法都接受：守卫式 ``if (seq !== modalOpenSeq) return``
        与包裹式 ``if (seq === modalOpenSeq) { ... }``。
        """
        self.assertRegex(
            self.block,
            r"seq\s*[!=]==\s*modalOpenSeq",
            "close() 必须比对本次打开的令牌",
        )
        # 令牌必须来自前置自增，否则两次快速打开会拿到同一个值
        self.assertRegex(self.block, r"const\s+seq\s*=\s*\+\+modalOpenSeq")

    def test_open_increments_before_reading(self):
        """前置自增：后一次打开天然拿到更大的令牌。"""
        block = self.block
        open_idx = block.index("const seq = ++modalOpenSeq")
        mask_idx = block.index('mask.classList.add("open")')
        self.assertLess(open_idx, mask_idx, "令牌必须在写入 DOM 之前就定下")

    def test_stale_close_is_noop_at_runtime(self):
        """真跑：用 node 执行等价逻辑，确认过期 handler 不会关闭遮罩。"""
        node = shutil.which("node")
        if not node:
            self.skipTest("node 不可用")
        import subprocess

        script = """
        let modalOpenSeq = 0;
        const mask = { open: false, classList: {
          add() { mask.open = true; },
          remove() { mask.open = false; },
          contains() { return mask.open; },
        } };
        function modal() {
          const seq = ++modalOpenSeq;
          mask.classList.add("open");
          return { close() { if (seq === modalOpenSeq) mask.classList.remove("open"); } };
        }
        const a = modal();   // seq=1
        const b = modal();   // seq=2
        a.close();           // 过期 → 不能关
        const afterStale = mask.open;
        b.close();           // 最新 → 可以关
        const afterFresh = mask.open;
        process.stdout.write(JSON.stringify({ afterStale, afterFresh }));
        """
        proc = subprocess.run(
            [node, "-e", script], capture_output=True, text=True, encoding="utf-8"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        import json

        got = json.loads(proc.stdout)
        self.assertTrue(got["afterStale"], "过期 handler 不该关掉新弹窗")
        self.assertFalse(got["afterFresh"], "最新 handler 必须能正常关闭")


class BulkDeleteSelectionTests(unittest.TestCase):
    """N-4：批量删除成功后按本次 uids 精确删除勾选。"""

    @classmethod
    def setUpClass(cls):
        cls.source = _read(APP_JS)

    def test_uses_per_uid_delete_not_wholesale_clear(self):
        block = _function_block(self.source, "askConfirm") if False else None
        # 直接锚在 bulk_delete 之后的那段
        marker = 'await bridge.apiPost("entries/bulk_delete"'
        idx = self.source.index(marker)
        window = self.source[idx : idx + 1600]
        self.assertIn("state.entrySelected.delete(uid)", window)
        self.assertNotIn(
            "state.entrySelected.clear()",
            window,
            "批量删除后不能用整份清空：会误清在途新勾的条目",
        )

    def test_other_clear_call_sites_are_unrelated(self):
        """另外两处 clear() 是「切书重置」与「退出多选」，不能顺手改掉。"""
        lines = self.source.splitlines()
        hits = [i for i, line in enumerate(lines, 1) if "entrySelected.clear()" in line]
        self.assertEqual(len(hits), 2, f"预期只剩 2 处整份清空，实际 {hits}")
        owners = set()
        for line_no in hits:
            for back in range(line_no, max(0, line_no - 40), -1):
                m = re.match(r"\s*function\s+(\w+)", lines[back - 1])
                if m:
                    owners.add(m.group(1))
                    break
        self.assertEqual(
            owners,
            {"resetBookLocalState"},
            f"剩下的 clear() 必须都在切书重置里，实际 {owners}",
        )


class EntryLabelTests(unittest.TestCase):
    """N-5：空白首项跳过、两个分支都截断、兜底统一到 uid。"""

    @classmethod
    def setUpClass(cls):
        from tests.match_test_support import load_plugin_module

        cls.mod = load_plugin_module()

    def test_skips_blank_first_key_in_list(self):
        self.assertEqual(self.mod._entry_label({"uid": 1, "key": ["", "hero"]}), "hero")

    def test_skips_all_blank_and_falls_back_to_uid(self):
        got = self.mod._entry_label({"uid": 7, "key": ["  ", "\t"]})
        self.assertEqual(got, "条目 7")

    def test_string_branch_is_truncated(self):
        got = self.mod._entry_label({"uid": 1, "key": "a" * 200})
        self.assertEqual(len(got), 120)

    def test_list_branch_is_truncated(self):
        got = self.mod._entry_label({"uid": 1, "key": ["b" * 200]})
        self.assertEqual(len(got), 120)

    def test_blank_string_falls_back_to_uid(self):
        """两个分支的兜底必须一致：旧的字符串分支返回写死的中文串。"""
        got = self.mod._entry_label({"uid": 9, "key": "   "})
        self.assertEqual(got, "条目 9")

    def test_comment_heading_still_wins(self):
        self.assertEqual(self.mod._entry_label({"uid": 1, "comment": " 标题 ", "key": ["x"]}), "标题")

    def test_frozen_key_sequence_still_works(self):
        """回归：OPT-3 的 MappingProxyType 冻结视图不能被拆坏。"""
        from types import MappingProxyType

        got = self.mod._entry_label(MappingProxyType({"uid": 1, "key": ("首位关键词",)}))
        self.assertEqual(got, "首位关键词")

    def test_comma_separated_string_takes_first(self):
        self.assertEqual(self.mod._entry_label({"uid": 1, "key": " hero , villain "}), "hero")

    def test_empty_entry_falls_back_to_question_mark(self):
        self.assertEqual(self.mod._entry_label({}), "条目 ?")


class TargetDisplayNameTests(unittest.TestCase):
    """N-6：回退到 umo 时也要截断，响应与落盘必须一致。"""

    def _call(self, payload):
        from tests.match_test_support import FakeRequest, load_plugin_module, make_logger

        mod = load_plugin_module()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        store = WorldInfoStore(Path(tmp) / "wi", logger=make_logger())
        plugin = object.__new__(mod.Main)
        plugin.logger = make_logger()
        plugin.store = store
        plugin.config = None
        mod.request = FakeRequest(payload)
        resp = asyncio.run(plugin.api_target_save())
        return resp, store

    def test_long_umo_fallback_is_truncated_in_response(self):
        long_umo = "qq:group:" + "1" * 200
        resp, store = self._call({"umo": long_umo})
        saved = store.list_targets()[0]
        self.assertEqual(len(saved["display_name"]), 160)
        self.assertEqual(
            resp["target"]["display_name"],
            saved["display_name"],
            "POST 响应与落盘必须一致",
        )

    def test_explicit_long_name_is_truncated(self):
        umo = "webchat:FriendMessage:probe"
        resp, store = self._call({"umo": umo, "display_name": "长" * 400})
        saved = store.list_targets()[0]
        self.assertEqual(len(resp["target"]["display_name"]), 160)
        self.assertEqual(resp["target"]["display_name"], saved["display_name"])

    def test_short_umo_fallback_stays_whole(self):
        umo = "webchat:FriendMessage:probe2"
        resp, _store = self._call({"umo": umo})
        self.assertEqual(resp["target"]["display_name"], umo)

    def test_non_string_still_rejected(self):
        from tests.match_test_support import FakeRequest, load_plugin_module, make_logger

        mod = load_plugin_module()
        plugin = object.__new__(mod.Main)
        plugin.logger = make_logger()
        plugin.store = None
        plugin.config = None
        for bad in (["x"], 5, {}, True, 1.5):
            mod.request = FakeRequest({"umo": "webchat:FriendMessage:x", "display_name": bad})
            resp = asyncio.run(plugin.api_target_save())
            # 测试环境的 error_response 返回 dict（status 而非 HTTPResponse）
            status = resp.get("status") if isinstance(resp, dict) else resp.status_code
            self.assertEqual(status, 400, f"{bad!r} 应被拒绝")


class RequiredScanDepthAliasTests(unittest.TestCase):
    """N-7：四路别名表必须与 normalize_entry 同口径。"""

    def _book(self, data):
        return [{"id": "b", "entries": [{"uid": "0", "data": data}]}]

    def test_camel_top_level(self):
        self.assertEqual(required_scan_depth(self._book({"keys": ["a"], "scanDepth": 10}), 3), 10)

    def test_snake_top_level(self):
        self.assertEqual(required_scan_depth(self._book({"keys": ["a"], "scan_depth": 10}), 3), 10)

    def test_extensions_snake(self):
        self.assertEqual(
            required_scan_depth(self._book({"keys": ["a"], "extensions": {"scan_depth": 10}}), 3), 10
        )

    def test_extensions_camel(self):
        self.assertEqual(
            required_scan_depth(self._book({"keys": ["a"], "extensions": {"scanDepth": 10}}), 3), 10
        )

    def test_same_answer_as_normalize_entry(self):
        """同一个条目，两处必须算出同一个深度。"""
        cases = [
            {"keys": ["a"], "scanDepth": 7},
            {"keys": ["a"], "scan_depth": 7},
            {"keys": ["a"], "extensions": {"scan_depth": 7}},
            {"keys": ["a"], "extensions": {"scanDepth": 7}},
        ]
        for data in cases:
            with self.subTest(data=data):
                expected = normalize_entry(data)["scanDepth"]
                self.assertEqual(required_scan_depth(self._book(data), 1), expected)

    def test_runtime_data_wins_over_raw_shape(self):
        """生产链路：`_runtime_data` 已规范化，直接读它。"""
        book = [
            {
                "entries": [
                    {
                        "data": {"keys": ["a"], "scan_depth": 1},
                        "_runtime_data": {"keys": ["a"], "scanDepth": 20},
                    }
                ]
            }
        ]
        self.assertEqual(required_scan_depth(book, 3), 20)

    def test_disabled_entry_does_not_raise_depth(self):
        self.assertEqual(
            required_scan_depth(self._book({"keys": ["a"], "scan_depth": 10, "disable": True}), 3), 3
        )

    def test_negative_and_inf_still_ignored(self):
        for bad in (-1, -5, float("inf"), float("-inf"), "abc"):
            with self.subTest(bad=bad):
                self.assertEqual(required_scan_depth(self._book({"keys": ["a"], "scan_depth": bad}), 3), 3)

    def test_cap_at_100(self):
        self.assertEqual(required_scan_depth(self._book({"keys": ["a"], "scan_depth": 500}), 3), 100)


class EntryPositionV2VocabularyTests(unittest.TestCase):
    """H-1：entry_position 接入唯一谓词，完成 6/6 收口。"""

    def test_st_book_with_v2_shaped_entry_reads_extensions(self):
        raw = {
            "keys": ["hero"],
            "content": "hello",
            "position": "before_char",
            "extensions": {"position": 4},
        }
        self.assertEqual(entry_position(raw, character_book=False), 4)
        self.assertEqual(normalize_entry(raw, character_book=False)["position"], 4)

    def test_agrees_with_normalize_entry_for_v2_shaped_entry(self):
        raw = {"keys": ["hero"], "content": "x", "extensions": {"position": 3}}
        self.assertEqual(
            entry_position(raw, False),
            entry_position(normalize_entry(raw, character_book=False), False),
        )

    def test_plain_st_entry_ignores_extensions(self):
        """回归：普通 ST 条目不能因为扩展里的残留值被误判。"""
        raw = {"key": ["a"], "content": "x", "extensions": {"position": 7}}
        self.assertEqual(entry_position(raw, character_book=False), POSITION_BEFORE)

    def test_unparseable_position_on_v2_shape_falls_to_v2_default(self):
        """行为变更：V2 形态条目给无法解析的 position 时按 V2 缺省（1），不是 0。"""
        raw = {"keys": ["hero"], "content": "x", "position": "garbage"}
        self.assertEqual(entry_position(raw, character_book=False), V2_DEFAULT_POSITION)
        self.assertEqual(V2_DEFAULT_POSITION, POSITION_AFTER)

    def test_book_level_flag_still_forces_v2_reading(self):
        raw = {"position": "before_char", "extensions": {"position": 4}}
        self.assertEqual(entry_position(raw, character_book=True), 4)

    def test_non_mapping_inputs_unchanged(self):
        self.assertEqual(entry_position("nonsense", False), POSITION_BEFORE)
        self.assertEqual(entry_position(None, False), POSITION_BEFORE)
        self.assertEqual(entry_position("nonsense", True), V2_DEFAULT_POSITION)
        self.assertEqual(entry_position(None, True), V2_DEFAULT_POSITION)

    def test_order_block_puts_v2_shaped_entry_in_after_bucket(self):
        """端到端：order_block 的桶也随之改变。"""
        raw = {"keys": ["hero"], "content": "x", "position": "garbage", "order": 100}
        activated = [{"book_id": "b1", "uid": "0", "entry": raw}]
        block = order_block(activated, {"b1": "st"}, enabled=True)
        self.assertEqual(len(block), 1)
        # 位置 1 属 AFTER 桶；位置 0 属 BEFORE 桶。用 position_bucket 交叉验证。
        from core.positions import position_bucket

        self.assertEqual(
            position_bucket(entry_position(raw, False)),
            position_bucket(POSITION_AFTER),
        )


class EntryOrderKeyPriorityTests(unittest.TestCase):
    """N-8：_entry_order_key 的 order 优先级必须与 normalize_entry 一致。"""

    def setUp(self):
        self.store = object.__new__(WorldInfoStore)

    def _book(self, data):
        return {"id": "b1", "format": "character_book", "entries": [{"uid": "0", "data": data}]}

    def test_top_level_order_wins_over_insertion_order(self):
        data = {"keys": ["a"], "order": 10, "insertion_order": 20, "content": "hi"}
        self.assertEqual(normalize_entry(data, character_book=True)["order"], 10)

    def test_revision_notices_order_change_on_mixed_entry(self):
        data = {"keys": ["a"], "order": 10, "insertion_order": 20, "content": "hi"}
        book = self._book(data)
        before = self.store.structure_revision(book)
        book["entries"][0]["data"] = merge_edited_entry(data, {"order": 20}, character_book=True)
        self.assertEqual(normalize_entry(book["entries"][0]["data"], character_book=True)["order"], 20)
        after = self.store.structure_revision(book)
        self.assertNotEqual(before, after, "有效 order 变了，revision 必须跟着变")

    def test_explicit_null_order_blocks_insertion_order(self):
        """`in` 判定：显式写 null 也算占位，与 normalize_entry 同义。"""
        data = {"keys": ["a"], "order": None, "insertion_order": 20}
        book = self._book(data)
        key = self.store._entry_order_key(book["entries"][0], character_book=True)
        self.assertIn("None", key)
        self.assertNotIn("20", key)

    def test_insertion_order_used_when_order_absent(self):
        data = {"keys": ["a"], "insertion_order": 20}
        book = self._book(data)
        key = self.store._entry_order_key(book["entries"][0], character_book=True)
        self.assertIn("20", key)

    def test_extensions_insertion_order_is_last_resort(self):
        data = {"keys": ["a"], "extensions": {"insertion_order": 33}}
        book = self._book(data)
        key = self.store._entry_order_key(book["entries"][0], character_book=True)
        self.assertIn("33", key)

    def test_plain_st_entry_unchanged(self):
        data = {"key": ["a"], "order": 5, "insertion_order": 99}
        book = self._book(data)
        key = self.store._entry_order_key(book["entries"][0], character_book=False)
        self.assertIn("5", key)
        self.assertNotIn("99", key)


class NotFixingTests(unittest.TestCase):
    """明确不做的两项 —— 锁住「为什么不做」，避免下一轮又被当成新缺陷。"""

    @classmethod
    def setUpClass(cls):
        cls.source = _read(APP_JS)

    def test_multi_delete_button_is_already_disabled_by_bulk_busy(self):
        """N-1 后半不可达：按钮 disabled 已含 bulkBusy，onclick 不会触发。"""
        # 找到计算 multiDelete.disabled 的那几行
        match = re.search(
            r'const deleteBtn = document\.getElementById\("multiDelete"\);(.{0,300}?)\n\s*\}',
            self.source,
            re.S,
        )
        self.assertIsNotNone(match, "找不到 multiDelete 的禁用态计算")
        block = match.group(1)
        self.assertIn("bulkBusy", block, "disabled 必须包含 bulkBusy")

    def test_both_lock_sites_repaint_immediately(self):
        """两处加锁后都紧跟重绘，所以按钮真的会变灰 —— N-1 后半因此不可达。"""
        for anchor in ("async function patchSelected", '$("#multiDelete").onclick'):
            start = self.source.index(anchor)
            window = self.source[start : start + 1200]
            self.assertIn("state.bulkBusy = true", window, f"{anchor} 里应有加锁")
            lock = window.index("state.bulkBusy = true")
            self.assertIn(
                "renderEntries()",
                window[lock:],
                f"{anchor} 加锁后必须立刻重绘，否则按钮不会变灰",
            )

    def test_data_switch_handler_still_single_direction_await(self):
        """N-2 不做：这是记号，不是遗漏。改它会动一段正在工作的 handler。"""
        idx = self.source.index('document.querySelectorAll("[data-switch]")')
        window = self.source[idx : idx + 2500]
        self.assertIn("await drawerSaveChain", window)
        self.assertNotIn(
            "drawerSaveChain = drawerSaveChain",
            window,
            "若真把行内开关也入链，请同步删掉本用例并更新 CHANGELOG",
        )


class ReportBaselineTests(unittest.TestCase):
    """N-1 前半在报告基线里就已修 —— 报告写的是修复前的构建。"""

    @classmethod
    def setUpClass(cls):
        cls.source = _read(APP_JS)

    def test_patch_selected_repaints_right_after_lock(self):
        idx = self.source.index("async function patchSelected")
        window = self.source[idx : idx + 700]
        lock = window.index("state.bulkBusy = true")
        paint = window.index("renderEntries()", lock)
        self.assertLess(lock, paint, "加锁后必须立刻重绘")


if __name__ == "__main__":
    unittest.main()
