"""Slash-regex recognition and the literal fallback, aligned with SillyTavern.

Upstream reference: ``public/scripts/world-info.js``

* ``parseRegexFromString()`` recognises ``/^\\/([\\w\\W]+?)\\/([gimsuy]*)$/``
  and returns ``null`` when the pattern does not compile.
* ``WorldInfoBuffer.matchKeys()`` falls back to plain-text matching when that
  happens. It never treats an uncompilable key as "never matches".

This plugin used to return ``False`` on ``re.error`` and to recognise regexes
with a looser test, so a typo turned an entry permanently inert and
``/abc/def`` was misread as a regex. Both are covered here.
"""
from __future__ import annotations

import random
import unittest

from core.matcher import (
    MISS_INVALID_REGEX,
    MISS_KEYWORDS,
    _matches_one,
    match_keys,
    scan_worldbooks,
)


def _book(entries, book_id="b1"):
    return {
        "id": book_id,
        "name": book_id,
        "enabled": True,
        "format": "st",
        "entries": [{"uid": str(i), "data": data} for i, data in enumerate(entries)],
    }


class DelimitedRegexRecognitionTests(unittest.TestCase):
    def test_ordinary_regex_still_matches(self):
        self.assertTrue(_matches_one("/a{1,3}b/i", "xx AAAB yy", False, False))
        self.assertFalse(_matches_one("/a{1,3}b/i", "xx cb yy", False, False))

    def test_pattern_may_contain_unescaped_slash(self):
        """ST 的正则允许 pattern 内含 ``/``；收紧会让 ``/a/b/i`` 反向偏差。"""
        self.assertTrue(_matches_one("/a/b/i", "xx A/B yy", False, False))
        self.assertFalse(_matches_one("/a/b/i", "xx ab yy", False, False))
        self.assertTrue(_matches_one("/api/v1/i", "GET /API/V1/x", False, False))

    def test_trailing_text_is_not_a_flag_list(self):
        """``/abc/def`` 的 ``def`` 不是合法 flags，整串按字面量处理。"""
        self.assertFalse(_matches_one("/abc/def", "abc", False, False))
        self.assertTrue(_matches_one("/abc/def", "见 /abc/def 处", False, False))

    def test_empty_pattern_is_not_a_regex(self):
        for keyword in ("//", "//i", "a/b", "/a"):
            with self.subTest(keyword=keyword):
                # 没有识别为正则 → 走字面量匹配
                self.assertFalse(_matches_one(keyword, "completely unrelated", False, False))


class LiteralFallbackTests(unittest.TestCase):
    def test_invalid_regex_falls_back_to_literal_hit(self):
        seen: list[tuple[str, str]] = []
        self.assertTrue(
            _matches_one("/[/i", "前文 /[/i 后文", False, False, on_invalid=lambda k, e: seen.append((k, e)))
        )
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], "/[/i")

    def test_invalid_regex_falls_back_to_literal_miss(self):
        seen: list[tuple[str, str]] = []
        self.assertFalse(
            _matches_one("/[/i", "无关文本", False, False, on_invalid=lambda k, e: seen.append((k, e)))
        )
        self.assertEqual(len(seen), 1)

    def test_use_regex_key_also_falls_back(self):
        seen: list[tuple[str, str]] = []
        self.assertTrue(
            _matches_one("[", "x [ y", False, False, True, on_invalid=lambda k, e: seen.append((k, e)))
        )
        self.assertEqual(len(seen), 1)

    def test_fallback_respects_case_and_whole_word_settings(self):
        self.assertTrue(_matches_one("/[/I", "x /[/i y", False, False))
        self.assertFalse(_matches_one("/[/I", "x /[/i y", True, False))
        # 紧贴 ASCII 单词字符时整词不命中
        self.assertFalse(_matches_one("/[/i", "foo/[/ibar", False, True))
        self.assertTrue(_matches_one("/[/i", "foo/[/ibar", False, False))

    def test_match_keys_forwards_the_sink(self):
        seen: list[tuple[str, str]] = []
        hits = match_keys(["/[/i", "甲"], "甲 /[/i", on_invalid=lambda k, e: seen.append((k, e)))
        self.assertEqual(hits, ["/[/i", "甲"])
        self.assertEqual(len(seen), 1)


class ScanDiagnosticsTests(unittest.TestCase):
    def _scan(self, entries, text, **kwargs):
        report: dict = {}
        warnings: list[dict] = []
        result = scan_worldbooks(
            [_book(entries)], text,
            rng=random.Random(11),
            miss_report=report,
            warnings=warnings,
            **kwargs,
        )
        return result, report, warnings

    def test_invalid_regex_is_reported_as_its_own_reason(self):
        _result, report, warnings = self._scan([{"key": ["/[/i"], "content": "x"}], "无关文本")
        self.assertEqual(report[("b1", "0")]["reason"], MISS_INVALID_REGEX)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["type"], "invalid_regex")
        self.assertEqual(warnings[0]["fallback"], "literal")

    def test_plain_keyword_miss_still_reports_keywords(self):
        _result, report, warnings = self._scan([{"key": ["乙"], "content": "x"}], "甲")
        self.assertEqual(report[("b1", "0")]["reason"], MISS_KEYWORDS)
        self.assertEqual(warnings, [])

    def test_activated_entry_keeps_its_warning(self):
        """回退后仍可能命中，所以警告与「生效」并不互斥。"""
        result, report, warnings = self._scan([{"key": ["/[/i"], "content": "正文"}], "看 /[/i 这里")
        self.assertEqual(len(result["activated"]), 1)
        self.assertNotIn(("b1", "0"), report)
        self.assertEqual(len(warnings), 1)

    def test_recursive_sweeps_report_the_warning_once(self):
        entries = [
            {"key": ["甲"], "content": "触发词 /[/i 递归"},
            {"key": ["/[/i"], "content": "第二条"},
        ]
        _result, _report, warnings = self._scan(entries, "甲", recursive=True, max_recursion_steps=5)
        self.assertEqual(len(warnings), 1, warnings)

    def test_production_scan_passes_no_warnings(self):
        """不传 warnings 时行为与返回结构都不能变。"""
        books = [_book([{"key": ["/[/i"], "content": "正文"}])]
        result = scan_worldbooks(books, "看 /[/i 这里", rng=random.Random(3))
        self.assertEqual(len(result["activated"]), 1)
        self.assertNotIn("warnings", result)


if __name__ == "__main__":
    unittest.main()
