"""Diagnostics must not change activation results.

The match-test panel asks `scan_worldbooks()` to explain why entries did not
activate. That explanation is collected through an optional sink. These tests
prove the sink is purely observational: with two independently seeded RNGs, the
run with diagnostics must produce byte-identical activation, budget and group
results to the run without them.
"""
from __future__ import annotations

import random
import unittest

from core.matcher import scan_worldbooks


def _book(entries, book_id="b1", enabled=True):
    return {
        "id": book_id,
        "name": book_id,
        "enabled": enabled,
        "format": "st",
        "entries": [{"uid": str(index), "data": data} for index, data in enumerate(entries)],
    }


def _run(books, text, **kwargs):
    """Run once with a fresh private RNG and return (result, report)."""
    seed = kwargs.pop("seed", 4242)
    collect = kwargs.pop("collect", False)
    report = {} if collect else None
    result = scan_worldbooks(
        books,
        text,
        rng=random.Random(seed),
        miss_report=report,
        **kwargs,
    )
    return result, report


class DiagnosticParityTests(unittest.TestCase):
    def assert_parity(self, books, text, **kwargs):
        plain, _ = _run(books, text, collect=False, **kwargs)
        diag, report = _run(books, text, collect=True, **kwargs)

        def tokens(result):
            return [(item["book_id"], item["uid"]) for item in result["activated"]]

        self.assertEqual(tokens(plain), tokens(diag), "activated sequence differs")
        self.assertEqual(plain["passes"], diag["passes"], "passes differ")
        self.assertEqual(plain["budget_chars_used"], diag["budget_chars_used"], "budget differs")
        self.assertEqual(plain["budget_overflowed"], diag["budget_overflowed"], "overflow differs")
        self.assertEqual(plain["activated_groups"], diag["activated_groups"], "groups differ")
        self.assertEqual(plain["scanned_count"], diag["scanned_count"], "scanned_count differs")
        self.assertEqual(plain["candidate_count"], diag["candidate_count"], "candidate_count differs")
        return plain, diag, report

    def test_plain_keyword_parity(self):
        books = [_book([
            {"key": ["龙"], "content": "龙设定"},
            {"key": ["猫"], "content": "猫设定"},
            {"key": ["龙"], "content": "另一条龙"},
        ])]
        plain, diag, report = self.assert_parity(books, "龙出现了")
        self.assertEqual(len(plain["activated"]), 2)
        self.assertIn(("b1", "1"), report)   # 猫 not activated, so still reported

    def test_recursion_parity(self):
        books = [_book([
            {"key": ["甲"], "content": "乙出现了"},
            {"key": ["乙"], "content": "乙设定"},
        ])]
        plain, diag, report = self.assert_parity(books, "甲", recursive=True, max_recursion_steps=5)
        self.assertEqual(len(plain["activated"]), 2)
        self.assertEqual(report, {})   # everything activated

    def test_multi_delay_level_parity(self):
        books = [_book([
            {"key": ["甲"], "content": "种子"},
            {"key": ["甲"], "delayUntilRecursion": 1, "content": "一级"},
            {"key": ["甲"], "delayUntilRecursion": 2, "content": "二级"},
        ])]
        for policy in ("safe", "st_release"):
            with self.subTest(policy=policy):
                plain, _diag, _report = self.assert_parity(
                    books, "甲", recursive=True, max_recursion_steps=5,
                    delay_scan_policy=policy,
                )
                self.assertGreaterEqual(len(plain["activated"]), 1)

    def test_group_scoring_parity(self):
        books = [_book([
            {"key": ["甲"], "content": "高分内容甲甲甲甲", "group": "g", "useGroupScoring": True},
            {"key": ["甲"], "content": "低分", "group": "g", "useGroupScoring": True},
        ])]
        plain, _diag, report = self.assert_parity(books, "甲", group_scoring=True)
        self.assertEqual(len(plain["activated"]), 1)
        # Which member wins is a random draw, so only assert that exactly the
        # other one is explained rather than silently dropped.
        winners = {item["uid"] for item in plain["activated"]}
        self.assertEqual(set(report), {("b1", uid) for uid in {"0", "1"} - winners})
        self.assertEqual({value["reason"] for value in report.values()}, {"group"})

    def test_weighted_group_parity(self):
        books = [_book([
            {"key": ["甲"], "content": "A", "group": "g", "groupWeight": 3},
            {"key": ["甲"], "content": "B", "group": "g", "groupWeight": 1},
        ])]
        plain, _diag, report = self.assert_parity(books, "甲")
        self.assertEqual(len(plain["activated"]), 1)
        self.assertEqual(len(report), 1)

    def test_probability_failure_parity(self):
        books = [_book([
            {"key": ["甲"], "content": "必然", "probability": 100},
            {"key": ["甲"], "content": "不可能", "probability": 0, "useProbability": True},
        ])]
        plain, _diag, report = self.assert_parity(books, "甲")
        self.assertEqual([item["uid"] for item in plain["activated"]], ["0"])
        self.assertEqual(report[("b1", "1")]["reason"], "probability")

    def test_ignore_budget_parity(self):
        books = [_book([
            {"key": ["甲"], "content": "占满预算的内容" * 10, "order": 200},
            {"key": ["甲"], "content": "普通条目", "order": 100},
            {"key": ["甲"], "content": "无视预算", "order": 1, "ignoreBudget": True},
        ])]
        plain, _diag, _report = self.assert_parity(books, "甲", budget_chars=50)
        uids = [item["uid"] for item in plain["activated"]]
        self.assertIn("2", uids)          # ignoreBudget always survives
        self.assertTrue(plain["budget_overflowed"])

    def test_budget_overflow_parity(self):
        books = [_book([
            {"key": ["甲"], "content": "很长的内容" * 20, "order": 300},
            {"key": ["甲"], "content": "普通一", "order": 200},
            {"key": ["甲"], "content": "普通二", "order": 100},
        ])]
        plain, _diag, report = self.assert_parity(books, "甲", budget_chars=40)
        self.assertTrue(plain["budget_overflowed"])
        reasons = {value["reason"] for value in report.values()}
        self.assertTrue(reasons <= {"budget", "budget_overflowed"}, reasons)

    def test_triggered_flag_parity(self):
        """`triggered` style entries (constant / sticky) still match."""
        books = [_book([
            {"key": ["无关"], "content": "常驻内容", "constant": True},
            {"key": ["甲"], "content": "触发内容"},
        ])]
        plain, _diag, _report = self.assert_parity(books, "甲")
        self.assertEqual(len(plain["activated"]), 2)

    def test_disabled_entries_still_skipped(self):
        books = [_book([
            {"key": ["甲"], "content": "禁用", "disable": True},
            {"key": ["甲"], "content": "启用"},
        ])]
        plain, _diag, report = self.assert_parity(books, "甲")
        self.assertEqual([item["uid"] for item in plain["activated"]], ["1"])
        self.assertEqual(report[("b1", "0")]["reason"], "disabled")

    def test_candidate_count_equals_entries_in_enabled_books(self):
        books = [
            _book([{"key": ["甲"], "content": "1"}, {"key": ["乙"], "content": "2"}], "b1"),
            _book([{"key": ["甲"], "content": "3"}], "b2"),
            _book([{"key": ["甲"], "content": "4"}], "b3", enabled=False),
        ]
        result = scan_worldbooks(books, "甲")
        self.assertEqual(result["candidate_count"], 3)

    def test_miss_report_none_keeps_legacy_result_shape(self):
        result = scan_worldbooks([_book([{"key": ["甲"], "content": "x"}])], "甲")
        self.assertIn("candidate_count", result)
        # The pre-existing keys must all still be present.
        for key in ("activated", "passes", "budget_chars_used", "budget_overflowed",
                    "scanned_count", "activated_groups"):
            self.assertIn(key, result)


class MissReportLifecycleTests(unittest.TestCase):
    def test_activated_tokens_are_removed_from_report(self):
        books = [_book([
            {"key": ["甲"], "content": "会激活"},
            {"key": ["乙"], "content": "不会激活"},
        ])]
        _result, report = _run(books, "甲", collect=True)
        self.assertNotIn(("b1", "0"), report)
        self.assertEqual(report[("b1", "1")]["reason"], "keywords")

    def test_later_pass_overwrites_earlier_reason(self):
        """Pass 0 says "keywords", later passes may say something else.

        The recorded reason must be the *last* one, i.e. where the scan finally
        gave up, not the first obstacle it met. The seed entry's body has to
        contain the second entry's keyword, otherwise the recursive pass never
        gets far enough to hit the selective gate.
        """
        books = [_book([
            {"key": ["甲"], "content": "乙出现了"},
            # Pass 0 misses; pass 1 sees `乙` but AND ALL secondary fails.
            {"key": ["乙"], "keysecondary": ["永不出现"], "selective": True,
             "selectiveLogic": 3, "content": "主体"},
        ])]
        _result, report = _run(books, "甲", collect=True, recursive=True, max_recursion_steps=3)
        entry = report[("b1", "1")]
        self.assertEqual(entry["reason"], "selective")
        self.assertGreater(entry["pass_index"], 0)

    def test_probability_failure_is_not_reevaluated(self):
        books = [_book([
            {"key": ["甲"], "content": "乙出现了"},
            {"key": ["乙"], "content": "概率", "probability": 0, "useProbability": True},
        ])]
        _result, report = _run(books, "甲", collect=True, recursive=True, max_recursion_steps=4)
        self.assertEqual(report[("b1", "1")]["reason"], "probability")
        # Once the roll fails the entry is permanently excluded, so the reason
        # must come from the pass that actually rolled, not a later keywords miss.
        self.assertEqual(report[("b1", "1")]["pass_index"], 1)

    def test_report_entries_carry_locator_fields(self):
        books = [_book([{"key": ["乙"], "content": "x"}], "bookX")]
        _result, report = _run(books, "甲", collect=True)
        entry = report[("bookX", "0")]
        self.assertEqual(entry["book_id"], "bookX")
        self.assertEqual(entry["uid"], "0")
        self.assertIn("pass_index", entry)
        self.assertIn("score", entry)
        self.assertEqual(entry["keys"], [])

    def test_selective_rejection_keeps_primary_hits(self):
        books = [_book([
            {"key": ["甲"], "keysecondary": ["乙"], "selective": True,
             "selectiveLogic": 3, "content": "x"},
        ])]
        _result, report = _run(books, "甲只有甲", collect=True)
        entry = report[("b1", "0")]
        self.assertEqual(entry["reason"], "selective")
        self.assertEqual(entry["keys"], ["甲"])
        self.assertEqual(entry["score"], 1)


if __name__ == "__main__":
    unittest.main()
