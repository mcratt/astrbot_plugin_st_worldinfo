"""第三批（0.5.1 前置纯重构）的结构与行为守卫。

对应 `dev/docs/archive/st_worldinfo_gap_roadmap_v0_5_0_v5.md` 第三批：把
`scan_worldbooks()` 主循环里的「包含组 → 概率 → 预算 → 记录激活」抽成闭包
`_accept_batch()`，为第四批（`min_activations` 补扫）复用同一套管线做准备。

本批是**纯重构**，所以这里锁两类东西：

**结构**（防止后来者把管线又内联回去，或改动出口数量）
* `_accept_batch` 存在且只被主循环调用一次；
* 四个管线阶段各自只在 `_accept_batch` 里出现一次，主循环里不得重复；
* `advance_scan` 仍然是 4 个调用点 —— 这是 H5 的核心：`_accept_batch` 用
  3-tuple 的 `sweep_done` 表达「批次在管线内部被清空」，调用方据此执行
  `advance_scan([])` + `continue`，从而既不多调也不少调。

**行为**（防止「纯重构」悄悄改掉扫描轮次）
* 三个中途/末尾出口的 `passes` / `activated` 与重构前逐值一致。
  这些数值是先在重构前的 HEAD 版本上实测取得、再写进断言的，不是推断出来的。
"""
import pathlib
import random
import re
import unittest

from core.matcher import scan_worldbooks

ROOT = pathlib.Path(__file__).resolve().parents[1]
MATCHER = ROOT / "core" / "matcher.py"

# 主循环里「管线内出现即算重复」的阶段标记。每个都只该在 _accept_batch 内出现一次。
PIPELINE_MARKERS = (
    "apply_inclusion_groups(",
    "_probability_passes(candidate[\"entry\"], rng)",
    "sorted(passed, key=candidate_priority_key)",
    "sorted(selected, key=prompt_order_key)",
)


def _scan_body() -> str:
    """抠出 ``def scan_worldbooks(...)`` 到下一个顶层 def 之间的源码。"""
    source = MATCHER.read_text(encoding="utf-8")
    start = source.index("def scan_worldbooks(")
    tail = source[start + 10 :]
    nxt = tail.find("\ndef ")
    return source[start : start + 10 + (nxt if nxt >= 0 else len(tail))]


def _accept_batch_body() -> str:
    """抠出闭包 ``_accept_batch`` 的函数体。"""
    body = _scan_body()
    start = body.index("def _accept_batch(")
    nxt = body.find("\n    def ", start + 10)
    return body[start : nxt if nxt >= 0 else len(body)]


def _book(entries, book_id="b1"):
    return {
        "id": book_id,
        "name": book_id,
        "enabled": True,
        "format": "st",
        "entries": [{"uid": str(i), "data": d} for i, d in enumerate(entries)],
    }


def _run(entries, **kwargs):
    report = {}
    result = scan_worldbooks(
        [_book(entries)],
        "hit",
        scan_depth=1,
        recursive=True,
        rng=random.Random(1),
        miss_report=report,
        **kwargs,
    )
    return result, report


class AcceptBatchStructureTests(unittest.TestCase):
    """抽取结果的结构约定。"""

    @classmethod
    def setUpClass(cls):
        cls.body = _scan_body()
        cls.accept = _accept_batch_body()

    def test_accept_batch_defined_inside_scan_worldbooks(self):
        self.assertIn("def _accept_batch(", self.body)
        self.assertNotIn("def _accept_batch(", MATCHER.read_text(encoding="utf-8").split("def scan_worldbooks(")[0])

    def test_accept_batch_is_reused_by_both_main_loop_and_sweep(self):
        """主循环与补扫必须走**同一份**管线，而不是各写一遍。

        第三批（纯重构）时这里是「只调用一次」；第四批加补扫后变成两处调用，
        这正是抽取它的目的 —— 断言改为「恰好两处，且其中一处来自补扫」，
        既锁住「不会内联回去」，也锁住「补扫确实复用了它」。
        """
        loop = self.body[self.body.index("while passes < max_passes:") :]
        main_loop = loop[: loop.index("最少激活补扫")]
        sweep = loop[loop.index("最少激活补扫") :]
        self.assertEqual(
            main_loop.count("_accept_batch("), 1, "主循环必须只调用一次 _accept_batch"
        )
        self.assertEqual(
            sweep.count("_accept_batch("), 1, "补扫必须复用同一份 _accept_batch"
        )
        # 两处调用都不许出现管线阶段的内联副本。
        for marker in PIPELINE_MARKERS:
            with self.subTest(marker=marker):
                self.assertNotIn(marker, main_loop, f"主循环里出现了内联阶段：{marker}")
                self.assertNotIn(marker, sweep, f"补扫里出现了内联阶段：{marker}")

    def test_accept_batch_returns_three_tuple(self):
        """H5：两态返回值无法表达「管线内部已清空」，必须是三态。"""
        self.assertIn("tuple[list[dict[str, Any]], list[str], bool]", self.accept)
        self.assertIn("return [], [], False", self.accept)
        self.assertIn("return selected, new_content, True", self.accept)

    def test_pipeline_stages_live_only_in_accept_batch(self):
        """主循环里不得再出现这四个阶段 —— 出现即说明管线被内联回去了。"""
        loop = self.body[self.body.index("while passes < max_passes:") :]
        for marker in PIPELINE_MARKERS:
            with self.subTest(marker=marker):
                self.assertIn(marker, self.accept, f"_accept_batch 缺少阶段：{marker}")
                self.assertNotIn(marker, loop, f"主循环里重复出现阶段：{marker}")

    def test_advance_scan_call_sites_and_false_returns_cover_four_exits(self):
        """H5 核心：4 个逻辑出口必须全部还在。

        重构前是 4 个 ``advance_scan`` 调用点；重构后其中「概率全灭」与「全被
        预算/空正文剔除」合并到同一个 ``if not sweep_done:`` 分支，于是变成
        **3 个调用点 + ``_accept_batch`` 里 2 处 ``return [], [], False``**。
        两者相加才能覆盖原来的 4 个逻辑出口，少任何一个都是漏出口。
        """
        loop = self.body[self.body.index("while passes < max_passes:") :]
        # 只数真实调用：注释里会出现 ``advance_scan()`` 的说明文字，必须剔除。
        code_lines = [
            line for line in loop.splitlines() if not line.lstrip().startswith("#")
        ]
        calls = re.findall(r"advance_scan\(", "\n".join(code_lines))
        self.assertEqual(
            len(calls), 3,
            f"主循环 advance_scan 调用点应为 3（第 2 个同时承担两个逻辑出口），实际 {len(calls)}",
        )
        self.assertEqual(
            self.accept.count("return [], [], False"), 2,
            "「概率全灭」与「全被剔除」两个逻辑出口都必须以 sweep_done=False 上报",
        )

    def test_sweep_done_false_path_advances_then_continues(self):
        """``sweep_done=False`` 分支必须先 advance_scan([]) 再 continue。"""
        loop = self.body[self.body.index("while passes < max_passes:") :]
        idx = loop.index("if not sweep_done:")
        window = loop[idx : idx + 200]
        self.assertIn("advance_scan([])", window)
        self.assertIn("continue", window)

    def test_accept_batch_shares_the_six_states(self):
        """6 类隐式状态必须共享而非各存一份。"""
        for token in (
            "nonlocal budget_used, budget_overflowed, activation_counter",
            "activated_groups",
            "failed_probability",
            "terminal_ids",
            "_record_item(",
        ):
            with self.subTest(token=token):
                self.assertIn(token, self.accept)


class ExitPathParityTests(unittest.TestCase):
    """三个出口的观测值必须与重构前一致。

    期望值是在重构前的 HEAD 版本上实测得到的（同一脚本、同一 seed）。
    """

    def test_probability_kills_all_with_two_delay_levels(self):
        """概率全灭 → 走 ``not passed`` 出口，但仍按延迟层级继续扫。"""
        entries = [
            {"key": ["hit"], "content": "a", "probability": 0},
            {"key": ["hit"], "content": "d1", "delayUntilRecursion": 1},
            {"key": ["hit"], "content": "d2", "delayUntilRecursion": 2},
        ]
        result, report = _run(entries)
        self.assertEqual(result["passes"], 3)
        self.assertEqual(len(result["activated"]), 2)
        self.assertIn("probability", {v.get("reason") for v in report.values()})

    def test_probability_kills_all_without_delay_stops_after_one_pass(self):
        entries = [{"key": ["hit"], "content": "a", "probability": 0}]
        result, report = _run(entries)
        self.assertEqual(result["passes"], 1)
        self.assertEqual(result["activated"], [])
        self.assertIn("probability", {v.get("reason") for v in report.values()})

    def test_empty_content_only_walks_not_selected_exit(self):
        """全空正文 → ``not selected`` 出口。"""
        entries = [
            {"key": ["hit"], "content": "   "},
            {"key": ["hit"], "content": "\n\t"},
            {"key": ["hit"], "content": "d1", "delayUntilRecursion": 1},
            {"key": ["hit"], "content": "d2", "delayUntilRecursion": 2},
        ]
        result, report = _run(entries)
        self.assertEqual(result["passes"], 3)
        self.assertEqual(len(result["activated"]), 2)
        self.assertIn("empty_content", {v.get("reason") for v in report.values()})

    def test_empty_content_without_delay_stops_after_one_pass(self):
        entries = [{"key": ["hit"], "content": "  "}]
        result, report = _run(entries)
        self.assertEqual(result["passes"], 1)
        self.assertEqual(result["activated"], [])
        self.assertIn("empty_content", {v.get("reason") for v in report.values()})

    def test_group_losers_keep_their_reason(self):
        """包含组淘汰的原因仍由 ``_record_item`` 落到 miss_report。"""
        entries = [
            {"key": ["hit"], "content": "g1", "group": "g", "groupWeight": 0},
            {"key": ["hit"], "content": "g2", "group": "g", "groupWeight": 0},
            {"key": ["hit"], "content": "d1", "delayUntilRecursion": 1},
            {"key": ["hit"], "content": "d2", "delayUntilRecursion": 2},
        ]
        result, report = _run(entries)
        self.assertEqual(result["passes"], 5)
        self.assertEqual(len(result["activated"]), 3)
        self.assertIn("group", {v.get("reason") for v in report.values()})

    def test_budget_overflow_stops_the_sweep(self):
        entries = [
            {"key": ["hit"], "content": "Y" * 100},
            {"key": ["hit"], "content": "d1", "delayUntilRecursion": 1},
            {"key": ["hit"], "content": "d2", "delayUntilRecursion": 2},
        ]
        result, report = _run(entries, budget_chars=10)
        self.assertEqual(result["passes"], 1)
        self.assertTrue(result["budget_overflowed"])
        reasons = {v.get("reason") for v in report.values()}
        self.assertIn("budget", reasons)
        self.assertIn("delay_initial", reasons)

    def test_budget_used_and_activation_index_monotonic(self):
        """``activation_index`` 由 ``_accept_batch`` 内的计数器生成，必须仍连续。

        ℹ️ 最终 ``activated`` 是按 ``prompt_order_key`` 排过的：同 ``order`` 时
        tie-break 是 ``-activation_index``（ST 的 unshift 语义），所以数组里看到
        的是**逆序**。要断言的是「是一段连续的 0..n-1」，不是数组原序。
        """
        entries = [{"key": ["hit"], "content": f"c{i}"} for i in range(6)]
        result, _ = _run(entries, budget_chars=0)
        indexes = [item["activation_index"] for item in result["activated"]]
        self.assertEqual(len(indexes), 6)
        self.assertEqual(sorted(indexes), list(range(6)), "activation_index 必须连续且不重复")
        self.assertEqual(indexes, sorted(indexes, reverse=True), "同 order 下应为 ST 的逆序呈现")

    def test_activated_groups_still_locked(self):
        entries = [
            {"key": ["hit"], "content": "g1", "group": "locked"},
            {"key": ["hit"], "content": "plain"},
        ]
        result, _ = _run(entries)
        self.assertEqual(result["activated_groups"], ["locked"])


if __name__ == "__main__":
    unittest.main()
