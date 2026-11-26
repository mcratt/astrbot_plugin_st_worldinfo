"""Request validation, response shape and single-flight behaviour.

The old `/test` endpoint accepted a single `book_id` and silently fell back to
"scan everything" when that id was unknown. The panel needs the opposite
behaviour: one explicit `book_ids` list, unknown ids reported instead of
silently widening the scan, and a hard 409 while a test is already running.
"""
from __future__ import annotations

import asyncio
import copy
import time
import unittest

from core.storage import DEFAULT_SETTINGS

from tests.match_test_support import FakeRequest, load_plugin_module, make_logger
from tests.test_match_test_isolation import GuardedStore, _book


class MatchTestApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_plugin_module()

    def _plugin(self, books=None, settings=None):
        store = GuardedStore(books if books is not None else _book(
            entries=[{"key": ["甲"], "content": "命中的内容"}]
        ), settings=settings)
        plugin = object.__new__(self.module.Main)
        plugin.store = store
        plugin.logger = make_logger()
        plugin._match_test_busy = False
        plugin._match_test_task = None
        return plugin

    def _call(self, plugin, payload):
        self.module.request = FakeRequest(payload)
        return asyncio.run(plugin.api_test())

    def assert_error(self, result, status=400):
        self.assertIn("error", result, result)
        self.assertEqual(result.get("status"), status, result)

    # ---------------- scope ----------------

    def test_book_ids_is_the_only_scope_source(self):
        """A legacy `scope` object must not be interpreted at all."""
        plugin = self._plugin()
        result = self._call(plugin, {
            "text": "甲",
            "scope": {"mode": "all"},
            "book_ids": ["b1"],
        })
        self.assertTrue(result.get("ok"))

    def test_missing_book_ids_is_rejected(self):
        plugin = self._plugin()
        self.assert_error(self._call(plugin, {"text": "甲"}))
        self.assert_error(self._call(plugin, {"text": "甲", "scope": {"mode": "all"}}))

    def test_empty_book_ids_is_rejected(self):
        plugin = self._plugin()
        self.assert_error(self._call(plugin, {"text": "甲", "book_ids": []}))

    def test_duplicate_book_ids_are_deduplicated(self):
        plugin = self._plugin()
        result = self._call(plugin, {"text": "甲", "book_ids": ["b1", "b1", "b1"]})
        self.assertEqual(result["summary"]["books_total"], 1)
        self.assertEqual(result["summary"]["books_scanned"], 1)

    def test_missing_book_id_is_reported_not_ignored(self):
        plugin = self._plugin()
        result = self._call(plugin, {"text": "甲", "book_ids": ["b1", "nope"]})
        self.assertEqual(
            result["skipped_books"],
            [{"id": "nope", "name": "", "reason": "missing"}],
        )
        self.assertEqual(result["summary"]["books_scanned"], 1)

    def test_unknown_id_never_widens_to_all_books(self):
        """The old endpoint degraded to full-scan; that must not come back."""
        store = GuardedStore([
            _book("b1", entries=[{"key": ["甲"], "content": "一"}]),
            _book("b2", entries=[{"key": ["甲"], "content": "二"}]),
        ])
        plugin = self._plugin()
        plugin.store = store
        result = self._call(plugin, {"text": "甲", "book_ids": ["nope"]})
        self.assertEqual(result["summary"]["books_scanned"], 0)
        self.assertEqual(result["activated"], [])

    def test_book_id_syntax_is_rejected_not_silently_rewritten(self):
        """`safe_id` 严格拒绝非法字符。

        早期实现用 `re.sub` 静默剥离，`"../etc/passwd"` 会变成 `"etcpasswd"`
        并「成功」跑一次扫描 —— 这个「成功」本身就误导用户（P1-7）。现在改为
        直接 400 拒绝，与 `test_blank_book_id_is_rejected` 口径一致。
        """
        plugin = self._plugin()
        result = self._call(plugin, {"text": "甲", "book_ids": ["../etc/passwd"]})
        self.assert_error(result)

    def test_blank_book_id_is_rejected(self):
        plugin = self._plugin()
        self.assert_error(self._call(plugin, {"text": "甲", "book_ids": ["///"]}))

    def test_no_entries_book_is_skipped(self):
        plugin = self._plugin([_book("empty", entries=[])])
        result = self._call(plugin, {"text": "甲", "book_ids": ["empty"]})
        self.assertEqual(result["skipped_books"], [{"id": "empty", "name": "empty", "reason": "no_entries"}])

    # ---------------- text ----------------

    def test_blank_text_is_rejected(self):
        plugin = self._plugin()
        self.assert_error(self._call(plugin, {"text": "   ", "book_ids": ["b1"]}))
        self.assert_error(self._call(plugin, {"text": None, "book_ids": ["b1"]}))
        self.assert_error(self._call(plugin, {"book_ids": ["b1"]}))

    def test_text_size_limit_rejects_instead_of_truncating(self):
        plugin = self._plugin()
        oversized = "甲" * (self.module.MATCH_TEST_MAX_TEXT_CHARS + 1)
        result = self._call(plugin, {"text": oversized, "book_ids": ["b1"]})
        self.assert_error(result)
        self.assertIn("上限", result["error"])

    # ---------------- overrides ----------------

    def test_unknown_override_key_is_rejected(self):
        plugin = self._plugin()
        result = self._call(plugin, {
            "text": "甲", "book_ids": ["b1"], "overrides": {"nope": 1},
        })
        self.assert_error(result)
        self.assertIn("不支持的覆盖项", result["error"])

    def test_bool_override_requires_real_boolean(self):
        plugin = self._plugin()
        result = self._call(plugin, {
            "text": "甲", "book_ids": ["b1"], "overrides": {"recursive": "false"},
        })
        self.assert_error(result)
        self.assertIn("布尔值", result["error"])

    def test_numeric_override_is_clamped(self):
        plugin = self._plugin()
        result = self._call(plugin, {
            "text": "甲", "book_ids": ["b1"],
            "overrides": {"scan_depth": 5000, "max_recursion_steps": -3,
                          "budget_chars": 99_999_999},
        })
        effective = result["summary"]["effective_settings"]
        self.assertEqual(effective["scan_depth"], 100)
        self.assertEqual(effective["max_recursion_steps"], 0)
        self.assertEqual(effective["budget_chars"], 1_000_000)

    def test_non_numeric_override_is_rejected(self):
        plugin = self._plugin()
        self.assert_error(self._call(plugin, {
            "text": "甲", "book_ids": ["b1"], "overrides": {"scan_depth": "deep"},
        }))
        self.assert_error(self._call(plugin, {
            "text": "甲", "book_ids": ["b1"], "overrides": {"budget_chars": True},
        }))

    def test_invalid_delay_policy_is_rejected(self):
        plugin = self._plugin()
        self.assert_error(self._call(plugin, {
            "text": "甲", "book_ids": ["b1"],
            "overrides": {"delay_scan_policy": "compat"},
        }))

    def test_delay_policy_is_accepted_and_echoed(self):
        plugin = self._plugin()
        result = self._call(plugin, {
            "text": "甲", "book_ids": ["b1"],
            "overrides": {"delay_scan_policy": "st_release"},
        })
        self.assertEqual(result["summary"]["effective_settings"]["delay_scan_policy"], "st_release")

    def test_overrides_must_be_an_object(self):
        plugin = self._plugin()
        self.assert_error(self._call(plugin, {
            "text": "甲", "book_ids": ["b1"], "overrides": ["recursive"],
        }))

    # ---------------- seed / limit ----------------

    def test_seed_type_is_validated(self):
        plugin = self._plugin()
        for bad in ("123", 1.5, True, [1]):
            with self.subTest(seed=bad):
                self.assert_error(self._call(plugin, {
                    "text": "甲", "book_ids": ["b1"], "seed": bad,
                }))
        self.assertTrue(self._call(plugin, {"text": "甲", "book_ids": ["b1"], "seed": None}).get("ok"))
        self.assertTrue(self._call(plugin, {"text": "甲", "book_ids": ["b1"], "seed": 0}).get("ok"))

    def test_notes_expose_regex_engine_state(self):
        """``notes.regex_fallback`` 是「未装 regex 时变长 look-behind 全失效」
        这条诊断的唯一出口 —— 去掉它用户就只剩下一堆看不懂的编译错误。

        0.4.6 起口径固定为「``re`` 优先 + ``regex`` 兜底」（实测 ``regex``
        优先是净亏，见 ``core/matcher.py`` 模块顶部）。所以 ``primary``
        恒为 ``"re"``；装上 ``regex`` 时 ``fallback == "regex"``，
        没装时为 ``None``。
        """
        plugin = self._plugin()
        result = self._call(plugin, {"text": "甲", "book_ids": ["b1"]})
        self.assertTrue(result.get("ok"), result)
        engine = result["notes"]["regex_fallback"]
        self.assertEqual(engine["primary"], "re")
        self.assertIn("fallback_available", engine)
        self.assertIn("rescued", engine)
        # flags 契约必须显式暴露：排查「ASCII 语义静默丢失」时靠它定位
        self.assertEqual(engine["flags_contract"], "canonical-re")
        # 装与未装 regex 两种环境都必须如实上报，不能缺键或空串
        if engine["fallback_available"]:
            self.assertEqual(engine["fallback"], "regex")
            self.assertTrue(engine["regex_available"])
            self.assertIsNotNone(engine["regex_version"])
        else:
            self.assertIsNone(engine["fallback"])
            self.assertFalse(engine["regex_available"])

    def test_blocked_limit_is_clamped(self):
        books = _book("b1", entries=[{"key": ["甲"], "content": str(index)} for index in range(10)])
        for raw, expected in ((None, 50), (-5, 0), (3, 3), (999, 200)):
            with self.subTest(raw=raw):
                plugin = self._plugin(books)
                result = self._call(plugin, {
                    "text": "无关", "book_ids": ["b1"], "blocked_limit": raw,
                })
                self.assertEqual(len(result["blocked"]), min(expected, 10))
                self.assertEqual(result["blocked_summary"].get("keywords"), 10)

    def test_blocked_summary_is_not_truncated(self):
        books = _book("b1", entries=[{"key": ["甲"], "content": str(index)} for index in range(20)])
        plugin = self._plugin(books)
        result = self._call(plugin, {
            "text": "无关", "book_ids": ["b1"], "blocked_limit": 2,
        })
        self.assertEqual(len(result["blocked"]), 2)
        self.assertEqual(result["summary"]["blocked_count"], 20)
        self.assertEqual(result["blocked_summary"], {"keywords": 20})
        self.assertTrue(result["blocked_truncated"]["keywords"])

    # ---------------- single flight ----------------

    def test_concurrent_second_request_returns_409(self):
        plugin = self._plugin()
        self.module.request = FakeRequest({"text": "甲", "book_ids": ["b1"]})

        async def scenario():
            first = asyncio.create_task(plugin.api_test())
            await asyncio.sleep(0)          # let the first request claim the slot
            self.assertTrue(plugin._match_test_busy)
            second = await plugin.api_test()
            outcome = await first
            return second, outcome

        second, outcome = asyncio.run(scenario())
        self.assertEqual(second.get("status"), 409)
        self.assertIn("已有匹配测试正在运行", second["error"])
        self.assertTrue(outcome.get("ok"))
        self.assertFalse(plugin._match_test_busy)

    def test_busy_is_held_until_the_worker_really_finishes(self):
        """A slow worker must keep the slot, not release it on the next tick."""
        plugin = self._plugin()
        original = self.module.run_match_test_snapshot
        seen = []

        def slow_snapshot(**kwargs):
            time.sleep(0.25)
            seen.append(True)
            return original(**kwargs)

        self.module.run_match_test_snapshot = slow_snapshot
        self.module.request = FakeRequest({"text": "甲", "book_ids": ["b1"]})
        try:
            async def scenario():
                first = asyncio.create_task(plugin.api_test())
                await asyncio.sleep(0.05)
                during = await plugin.api_test()      # still running -> 409
                outcome = await first
                after = await plugin.api_test()       # released -> ok
                return during, outcome, after

            during, outcome, after = asyncio.run(scenario())
        finally:
            self.module.run_match_test_snapshot = original

        self.assertEqual(during.get("status"), 409)
        self.assertTrue(outcome.get("ok"))
        self.assertTrue(after.get("ok"))
        self.assertEqual(seen, [True, True])

    def test_validation_failure_does_not_leave_the_slot_busy(self):
        plugin = self._plugin()
        self.assert_error(self._call(plugin, {"text": "", "book_ids": ["b1"]}))
        self.assertFalse(plugin._match_test_busy)
        self.assertTrue(self._call(plugin, {"text": "甲", "book_ids": ["b1"]}).get("ok"))

    # ---------------- response shape ----------------

    def test_response_carries_the_documented_sections(self):
        plugin = self._plugin()
        result = self._call(plugin, {"text": "甲", "book_ids": ["b1"]})
        for key in ("ok", "summary", "skipped_books", "activated", "render_skipped",
                    "blocked", "blocked_summary", "blocked_truncated",
                    "simulated_block", "notes"):
            self.assertIn(key, result)
        for key in ("books_total", "books_scanned", "entries_total", "entries_scanned",
                    "passes", "budget_chars_used", "budget_chars_limit",
                    "budget_overflowed", "matched_count", "activated_count",
                    "blocked_count", "activated_groups", "forced_disabled_books",
                    "effective_settings"):
            self.assertIn(key, result["summary"])
        self.assertTrue(result["notes"]["no_timed_state"])

    def test_activated_entries_carry_locators_and_full_content(self):
        long_content = "甲" * 900
        plugin = self._plugin([_book("b1", entries=[{"key": ["甲"], "content": long_content}])])
        result = self._call(plugin, {"text": "甲", "book_ids": ["b1"]})
        item = result["activated"][0]
        for key in ("book_id", "book", "uid", "title", "keys", "score", "order",
                    "position", "pass_index", "chars", "content", "content_truncated"):
            self.assertIn(key, item)
        self.assertEqual(item["chars"], len(long_content))
        self.assertFalse(item["content_truncated"])
        self.assertEqual(item["content"], long_content)

    def test_simulated_block_matches_the_hook_renderer(self):
        plugin = self._plugin()
        result = self._call(plugin, {"text": "甲", "book_ids": ["b1"]})
        block = result["simulated_block"]
        self.assertTrue(block["would_inject"])
        self.assertTrue(block["text"].startswith("<sillytavern_world_info>\n"))
        self.assertIn('<world_info book="b1" entry="', block["text"])
        self.assertEqual(block["chars"], len(block["text"]))

    def test_empty_result_reports_would_inject_false(self):
        plugin = self._plugin()
        result = self._call(plugin, {"text": "完全无关", "book_ids": ["b1"]})
        self.assertFalse(result["simulated_block"]["would_inject"])
        self.assertEqual(result["simulated_block"]["text"], "")
        self.assertEqual(result["activated_count"], 0) if "activated_count" in result else None

    def test_outlet_entries_land_in_render_skipped(self):
        plugin = self._plugin([_book("b1", entries=[
            {"key": ["甲"], "content": "正常", "position": 0},
            {"key": ["甲"], "content": "出口", "position": 7},
        ])], settings={**DEFAULT_SETTINGS, "respect_position_order": True})
        result = self._call(plugin, {"text": "甲", "book_ids": ["b1"]})
        self.assertEqual(result["summary"]["matched_count"], 2)
        self.assertEqual(result["summary"]["activated_count"], 1)
        self.assertEqual([item["uid"] for item in result["render_skipped"]], ["1"])
        self.assertEqual(result["render_skipped"][0]["reason"], "outlet")

    def test_render_skipped_carries_readable_book_name(self):
        # P2-2：skipped 项只带 book_id 时前端还得自己再查一次书表；直接给
        # 书名才能让「哪本书里的条目被跳过」一眼可读。
        plugin = self._plugin([_book("b1", name="测试书", entries=[
            {"key": ["甲"], "content": "出口", "position": 7},
        ])], settings={**DEFAULT_SETTINGS, "respect_position_order": True})
        result = self._call(plugin, {"text": "甲", "book_ids": ["b1"]})
        item = result["render_skipped"][0]
        self.assertEqual(item["book_id"], "b1")
        self.assertEqual(item["book"], "测试书")

    def test_render_skipped_is_empty_when_position_order_is_off(self):
        plugin = self._plugin([_book("b1", entries=[
            {"key": ["甲"], "content": "出口", "position": 7},
        ])])
        result = self._call(plugin, {"text": "甲", "book_ids": ["b1"]})
        self.assertEqual(result["render_skipped"], [])
        self.assertEqual(result["summary"]["matched_count"], 1)
        self.assertEqual(result["summary"]["activated_count"], 1)

    def test_global_disabled_is_reported_but_still_scanned(self):
        plugin = self._plugin(settings={**DEFAULT_SETTINGS, "enabled": False})
        result = self._call(plugin, {"text": "甲", "book_ids": ["b1"]})
        self.assertFalse(result["notes"]["global_enabled"])
        self.assertEqual(len(result["activated"]), 1)


if __name__ == "__main__":
    unittest.main()
