"""One test per miss reason, plus the count invariants from the design doc.

The reason taxonomy is fixed at twelve matcher reasons plus a separate
`skipped_books` list produced by the API layer (see
`dev/docs/archive/DESIGN-0.3.9-match-test-final.md` §3). Book-level skips are deliberately not
entry reasons: a disabled book never reaches the matcher, so inventing one
reason per entry would be misleading.
"""
from __future__ import annotations

import random
import unittest

from core.matcher import (
    MISS_BUDGET,
    MISS_BUDGET_OVERFLOWED,
    MISS_DELAY_INITIAL,
    MISS_DELAY_UNRELEASED,
    MISS_DISABLED,
    MISS_EMPTY_CONTENT,
    MISS_EXCLUDE_RECURSION,
    MISS_GROUP,
    MISS_INVALID_REGEX,
    MISS_KEYWORDS,
    MISS_PROBABILITY,
    MISS_REASONS,
    MISS_SELECTIVE,
    scan_worldbooks,
)


def _book(entries, book_id="b1"):
    return {
        "id": book_id,
        "name": book_id,
        "enabled": True,
        "format": "st",
        "entries": [{"uid": str(index), "data": data} for index, data in enumerate(entries)],
    }


def _scan(books, text, **kwargs):
    report = {}
    result = scan_worldbooks(books, text, rng=random.Random(7), miss_report=report, **kwargs)
    return result, report


class MissReasonTests(unittest.TestCase):
    def test_reason_list_is_exactly_twelve(self):
        """Guards against re-adding `unscanned` or `book_disabled`."""
        self.assertEqual(len(MISS_REASONS), 12)
        self.assertNotIn("unscanned", MISS_REASONS)
        self.assertNotIn("book_disabled", MISS_REASONS)

    def test_invalid_regex_is_a_distinct_reason(self):
        """坏正则回退为字面量后仍未命中，应报 invalid_regex 而不是 keywords。"""
        _result, report = _scan([_book([{"key": ["/[/i"], "content": "x"}])], "无关文本")
        self.assertEqual(report[("b1", "0")]["reason"], MISS_INVALID_REGEX)

    def test_disabled(self):
        _result, report = _scan([_book([{"key": ["甲"], "content": "x", "disable": True}])], "甲")
        self.assertEqual(report[("b1", "0")]["reason"], MISS_DISABLED)

    def test_disabled_via_enabled_false(self):
        _result, report = _scan([_book([{"key": ["甲"], "content": "x", "enabled": False}])], "甲")
        self.assertEqual(report[("b1", "0")]["reason"], MISS_DISABLED)

    def test_exclude_recursion(self):
        books = [_book([
            {"key": ["甲"], "content": "乙出现了"},
            {"key": ["乙"], "content": "x", "excludeRecursion": True},
        ])]
        _result, report = _scan(books, "甲", recursive=True, max_recursion_steps=3)
        self.assertEqual(report[("b1", "1")]["reason"], MISS_EXCLUDE_RECURSION)
        self.assertGreater(report[("b1", "1")]["pass_index"], 0)

    def test_delay_initial(self):
        """Recursion disabled => only the initial sweep, where delayed entries never run."""
        books = [_book([{"key": ["甲"], "delayUntilRecursion": 2, "content": "x"}])]
        result, report = _scan(books, "甲", recursive=False)
        self.assertEqual(result["passes"], 1)
        self.assertEqual(report[("b1", "0")]["reason"], MISS_DELAY_INITIAL)

    def test_delay_unreleased(self):
        books = [_book([
            {"key": ["甲"], "content": "乙"},
            {"key": ["乙"], "delayUntilRecursion": 1, "content": "一级"},
            {"key": ["乙"], "delayUntilRecursion": 5, "content": "五级"},
        ])]
        _result, report = _scan(books, "甲", recursive=True, max_recursion_steps=3)
        self.assertEqual(report[("b1", "2")]["reason"], MISS_DELAY_UNRELEASED)

    def test_keywords(self):
        _result, report = _scan([_book([{"key": ["甲"], "content": "x"}])], "完全无关")
        self.assertEqual(report[("b1", "0")]["reason"], MISS_KEYWORDS)

    def test_selective(self):
        books = [_book([
            {"key": ["甲"], "keysecondary": ["乙"], "selective": True,
             "selectiveLogic": 3, "content": "x"},
        ])]
        _result, report = _scan(books, "只有甲")
        entry = report[("b1", "0")]
        self.assertEqual(entry["reason"], MISS_SELECTIVE)
        self.assertEqual(entry["keys"], ["甲"])

    def test_probability(self):
        books = [_book([
            {"key": ["甲"], "content": "x", "probability": 0, "useProbability": True},
        ])]
        _result, report = _scan(books, "甲")
        self.assertEqual(report[("b1", "0")]["reason"], MISS_PROBABILITY)

    def test_group(self):
        """`groupOverride` makes the winner deterministic, so the loser is fixed."""
        books = [_book([
            {"key": ["甲"], "content": "低序", "group": "g", "groupOverride": True, "order": 100},
            {"key": ["甲"], "content": "高序", "group": "g", "groupOverride": True, "order": 200},
        ])]
        result, report = _scan(books, "甲")
        self.assertEqual([item["uid"] for item in result["activated"]], ["1"])
        self.assertEqual(report[("b1", "0")]["reason"], MISS_GROUP)

    def test_empty_content(self):
        books = [_book([{"key": ["甲"], "content": "   \n\t  "}])]
        _result, report = _scan(books, "甲")
        self.assertEqual(report[("b1", "0")]["reason"], MISS_EMPTY_CONTENT)

    def test_budget_is_the_entry_that_trips_the_limit(self):
        books = [_book([
            {"key": ["甲"], "content": "十"},   # order default 100, uid 0 -> first
            {"key": ["甲"], "content": "十一"},
        ])]
        _result, report = _scan(books, "甲", budget_chars=1)
        self.assertEqual(report[("b1", "0")]["reason"], MISS_BUDGET)

    def test_budget_overflowed_is_everything_after(self):
        books = [_book([
            {"key": ["甲"], "content": "十"},
            {"key": ["甲"], "content": "十一"},
            {"key": ["甲"], "content": "十二"},
        ])]
        _result, report = _scan(books, "甲", budget_chars=1)
        self.assertEqual(report[("b1", "0")]["reason"], MISS_BUDGET)
        self.assertEqual(report[("b1", "1")]["reason"], MISS_BUDGET_OVERFLOWED)
        self.assertEqual(report[("b1", "2")]["reason"], MISS_BUDGET_OVERFLOWED)

    def test_ignore_budget_never_reports_budget_reasons(self):
        books = [_book([
            {"key": ["甲"], "content": "十"},
            {"key": ["甲"], "content": "十一", "ignoreBudget": True},
        ])]
        result, report = _scan(books, "甲", budget_chars=1)
        self.assertEqual([item["uid"] for item in result["activated"]], ["1"])
        self.assertNotIn(("b1", "1"), report)

    def test_every_reason_in_list_is_reachable(self):
        """No dead constants: each one is produced by at least one scenario."""
        produced = set()
        produced.add(MISS_DISABLED)
        for books, text, kwargs, uid in (
            ([_book([{"key": ["甲"], "content": "乙"},
                     {"key": ["乙"], "content": "x", "excludeRecursion": True}])],
             "甲", {"recursive": True, "max_recursion_steps": 3}, "1"),
            ([_book([{"key": ["甲"], "delayUntilRecursion": 2, "content": "x"}])],
             "甲", {"recursive": False}, "0"),
            ([_book([{"key": ["甲"], "content": "乙"},
                     {"key": ["乙"], "delayUntilRecursion": 1, "content": "a"},
                     {"key": ["乙"], "delayUntilRecursion": 5, "content": "b"}])],
             "甲", {"recursive": True, "max_recursion_steps": 3}, "2"),
            ([_book([{"key": ["甲"], "content": "x"}])], "无关", {}, "0"),
            ([_book([{"key": ["甲"], "keysecondary": ["乙"], "selective": True,
                      "selectiveLogic": 3, "content": "x"}])], "只有甲", {}, "0"),
            ([_book([{"key": ["甲"], "content": "x", "probability": 0,
                      "useProbability": True}])], "甲", {}, "0"),
            ([_book([{"key": ["甲"], "content": "低", "group": "g",
                      "groupOverride": True, "order": 100},
                     {"key": ["甲"], "content": "高", "group": "g",
                      "groupOverride": True, "order": 200}])], "甲", {}, "0"),
            ([_book([{"key": ["甲"], "content": "  "}])], "甲", {}, "0"),
            ([_book([{"key": ["甲"], "content": "十"}])], "甲", {"budget_chars": 1}, "0"),
            ([_book([{"key": ["甲"], "content": "十"},
                     {"key": ["甲"], "content": "十一"}])], "甲", {"budget_chars": 1}, "1"),
            # 非法正则：回退为字面量后仍未命中
            ([_book([{"key": ["/[/i"], "content": "x"}])], "无关文本", {}, "0"),
        ):
            _result, report = _scan(books, text, **kwargs)
            self.assertIn(("b1", uid), report, kwargs)
            produced.add(report[("b1", uid)]["reason"])
        self.assertEqual(produced, set(MISS_REASONS))


class CountInvariantTests(unittest.TestCase):
    def test_matched_plus_blocked_equals_scanned(self):
        books = [_book([
            {"key": ["甲"], "content": "命中的内容"},
            {"key": ["乙"], "content": "不命中"},
            {"key": ["甲"], "content": "  "},
            {"key": ["甲"], "content": "又一个命中的内容"},
        ])]
        result, report = _scan(books, "甲")
        matched = len(result["activated"])
        self.assertEqual(matched + len(report), result["candidate_count"])

    def test_matched_minus_activated_equals_render_skipped(self):
        """`order_block()` drops Outlet entries; the difference is exactly that."""
        from core.positions import order_block

        books = [_book([
            {"key": ["甲"], "content": "正常", "position": 0},
            {"key": ["甲"], "content": "出口", "position": 7},
            {"key": ["甲"], "content": "越界", "position": 99},
        ])]
        result, _report = _scan(books, "甲")
        skipped = []
        rendered = order_block(
            result["activated"],
            {"b1": "st"},
            enabled=True,
            on_skip=lambda reason, item, position: skipped.append((item["uid"], reason)),
        )
        self.assertEqual(len(result["activated"]) - len(rendered), len(skipped))
        # `order_block()` walks the activated list, whose order is `order`
        # ascending then -activation_index, so compare as a set.
        self.assertEqual(set(skipped), {("1", "outlet"), ("2", "unknown_position")})

    def test_render_disabled_makes_render_skipped_empty(self):
        from core.positions import order_block

        books = [_book([{"key": ["甲"], "content": "出口", "position": 7}])]
        result, _report = _scan(books, "甲")
        skipped = []
        rendered = order_block(
            result["activated"], {"b1": "st"}, enabled=False,
            on_skip=lambda *args: skipped.append(args),
        )
        self.assertEqual(rendered, result["activated"])
        self.assertEqual(skipped, [])

    def test_blocked_count_is_independent_of_limits(self):
        """The API truncates details; totals must come from the full report."""
        books = [_book([{"key": ["甲"], "content": str(index)} for index in range(30)])]
        _result, report = _scan(books, "完全无关")
        self.assertEqual(len(report), 30)


class DisabledBookTests(unittest.TestCase):
    def test_disabled_book_produces_no_entry_reasons(self):
        book = _book([{"key": ["甲"], "content": "x"}])
        book["enabled"] = False
        result, report = _scan([book], "甲")
        self.assertEqual(result["activated"], [])
        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(report, {})

    def test_shallow_shell_reenables_for_testing_without_touching_source(self):
        book = _book([{"key": ["甲"], "content": "x"}])
        book["enabled"] = False
        shell = {**book, "enabled": True}
        result, report = _scan([shell], "甲")
        self.assertEqual(len(result["activated"]), 1)
        self.assertEqual(report, {})
        self.assertIs(book["enabled"], False)
        self.assertIs(shell["entries"], book["entries"])

    def test_shallow_shell_keeps_entry_level_disable(self):
        """Re-enabling the book must not revive entries disabled on their own."""
        book = _book([{"key": ["甲"], "content": "x", "disable": True}])
        book["enabled"] = False
        shell = {**book, "enabled": True}
        result, report = _scan([shell], "甲")
        self.assertEqual(result["activated"], [])
        self.assertEqual(report[("b1", "0")]["reason"], MISS_DISABLED)


if __name__ == "__main__":
    unittest.main()
