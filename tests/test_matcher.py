import random
import unittest

from core.matcher import apply_inclusion_groups, entry_matches, scan_worldbooks
from core.runtime import apply_timed_effects, build_scan_segments


class MatcherTests(unittest.TestCase):
    def test_primary_and_secondary_logic(self):
        base = {"key": ["Riverport"], "keysecondary": ["Northland", "Wanderer"], "selective": True, "content": "x"}
        self.assertTrue(entry_matches({**base, "selectiveLogic": 0}, "Riverport Northland")[0])
        self.assertFalse(entry_matches({**base, "selectiveLogic": 0}, "Riverport only")[0])
        self.assertTrue(entry_matches({**base, "selectiveLogic": 1}, "Riverport Northland")[0])
        self.assertFalse(entry_matches({**base, "selectiveLogic": 2}, "Riverport Northland")[0])
        self.assertFalse(entry_matches({**base, "selectiveLogic": 3}, "Riverport Northland")[0])
        self.assertTrue(entry_matches({**base, "selectiveLogic": 3}, "Riverport Northland Wanderer")[0])

    def test_regex_and_whole_word(self):
        self.assertTrue(entry_matches({"key": ["/riverport/i"], "content": "x"}, "RIVERPORT")[0])
        self.assertFalse(entry_matches({"key": ["riv"], "matchWholeWords": True, "content": "x"}, "Riverport")[0])

    def test_global_matching_defaults_and_entry_overrides(self):
        # ST defaults to whole-word matching; an absent entry value
        # inherits global settings, while explicit False/True takes precedence.
        self.assertFalse(entry_matches({"key": ["king"]}, "liking")[0])
        self.assertTrue(entry_matches({"key": ["king"]}, "king")[0])
        self.assertTrue(entry_matches({"key": ["king"], "matchWholeWords": False}, "liking")[0])
        self.assertTrue(entry_matches({"key": ["Rose"]}, "rose", default_case_sensitive=False)[0])
        self.assertFalse(entry_matches({"key": ["Rose"]}, "rose", default_case_sensitive=True)[0])
        self.assertTrue(entry_matches({"key": ["Rose"], "caseSensitive": False}, "rose", default_case_sensitive=True)[0])
        self.assertFalse(entry_matches({"key": ["Rose"], "caseSensitive": True}, "rose", default_case_sensitive=False)[0])

    def test_constant_and_recursion(self):
        books = [{"id": "b", "name": "book", "entries": [
            {"uid": "1", "data": {"uid": 1, "key": ["Bessie"], "content": "Bessie knows Rufus."}},
            {"uid": "2", "data": {"uid": 2, "key": ["Rufus"], "content": "Rufus is a dog."}},
        ]}]
        result = scan_worldbooks(books, "Bessie", recursive=True, max_recursion_steps=4)
        # Equal ``order`` values keep insertion order, then ST's
        # ``unshift`` reverses it, so the later-activated entry renders first.
        self.assertEqual([x["uid"] for x in result["activated"]], ["2", "1"])
        result_no_recursion = scan_worldbooks(books, "Bessie", recursive=False)
        self.assertEqual([x["uid"] for x in result_no_recursion["activated"]], ["1"])

    def test_group_resolves_to_one(self):
        candidates = [
            {"uid": "a", "entry": {"group": "weather", "groupWeight": 100}, "score": 1},
            {"uid": "b", "entry": {"group": "weather", "groupWeight": 100}, "score": 1},
        ]
        result = apply_inclusion_groups(candidates, rng=random.Random(2))
        self.assertEqual(len(result), 1)

    def test_group_scoring_keeps_more_specific_candidate(self):
        candidates = [
            {"uid": "a", "entry": {"group": "weather", "order": 200}, "score": 1},
            {"uid": "b", "entry": {"group": "weather", "order": 100}, "score": 3},
        ]
        result = apply_inclusion_groups(candidates, group_scoring=True, rng=random.Random(5))
        self.assertEqual([x["uid"] for x in result], ["b"])

    def test_timed_effects_sticky_and_cooldown(self):
        books = [{"id": "book", "entries": [{"uid": "1", "data": {"uid": 1, "key": ["x"], "content": "x", "sticky": 2, "cooldown": 2}}]}]
        state = {"entries": {"book:1": {"last_activated": 10}}}
        sticky = apply_timed_effects(books, state, 12)
        self.assertTrue(sticky[0]["entries"][0]["_runtime_data"]["_worldinfo_sticky_forced"])
        cooldown = apply_timed_effects(books, state, 14)
        self.assertTrue(cooldown[0]["entries"][0]["_runtime_data"]["disable"])

    def test_entry_scan_depth_overrides_global_segments(self):
        books = [{"id": "b", "name": "book", "entries": [
            {"uid": "old", "data": {"uid": 1, "key": ["oldword"], "content": "old hit", "scanDepth": 2}},
            {"uid": "recent", "data": {"uid": 2, "key": ["recentword"], "content": "recent hit", "scanDepth": 1}},
            {"uid": "recursive", "data": {"uid": 3, "key": ["deepword"], "content": "deep hit", "scanDepth": 0}},
        ]}]
        result = scan_worldbooks(books, ["oldword", "recentword"], scan_depth=2, recursive=True, max_recursion_steps=0)
        self.assertEqual({x["uid"] for x in result["activated"]}, {"old", "recent"})

    def test_zero_global_depth_still_allows_constant_and_recursion(self):
        books = [{"id": "b", "entries": [
            {"uid": "constant", "data": {"uid": 1, "constant": True, "content": "mentions Lake Shore"}},
            {"uid": "child", "data": {"uid": 2, "key": ["Lake Shore"], "content": "child lore"}},
        ]}]
        result = scan_worldbooks(books, ["user text should not match"], scan_depth=0, recursive=True, max_recursion_steps=2)
        self.assertEqual([x["uid"] for x in result["activated"]], ["child", "constant"])

    def test_ignore_budget_entry_bypasses_character_budget(self):
        books = [{"id": "b", "entries": [
            {"uid": "normal", "data": {"key": ["x"], "content": "normal content"}},
            {"uid": "forced", "data": {"key": ["x"], "content": "forced content", "ignoreBudget": True, "order": 200}},
        ]}]
        result = scan_worldbooks(books, "x", budget_chars=5, recursive=False)
        self.assertEqual({x["uid"] for x in result["activated"]}, {"forced"})

    def test_use_regex_flag_and_timed_effect_message_units(self):
        self.assertTrue(entry_matches({"key": ["Riv\\w+"], "useRegex": True}, "Riverport")[0])
        books = [{"id": "b", "entries": [{"uid": "1", "data": {"key": ["x"], "content": "x", "sticky": 3, "cooldown": 2}}]}]
        state = {"entries": {"b:1": {"last_activated_message_count": 10}}}
        self.assertTrue(apply_timed_effects(books, state, 13)[0]["entries"][0]["_runtime_data"]["_worldinfo_sticky_forced"])
        self.assertTrue(apply_timed_effects(books, state, 14)[0]["entries"][0]["_runtime_data"]["disable"])
        self.assertFalse(apply_timed_effects(books, state, 16)[0]["entries"][0]["_runtime_data"]["disable"])

    def test_delay_uses_message_count(self):
        books = [{"id": "b", "entries": [{"uid": "1", "data": {"key": ["x"], "content": "x", "delay": 2}}]}]
        self.assertTrue(apply_timed_effects(books, {"entries": {}}, 1)[0]["entries"][0]["_runtime_data"]["disable"])
        self.assertFalse(apply_timed_effects(books, {"entries": {}}, 2)[0]["entries"][0]["_runtime_data"]["disable"])

    def test_build_scan_segments_depth_and_count(self):
        class Request:
            contexts = [
                {"role": "user", "content": "old"},
                {"role": "assistant", "content": "middle"},
            ]
            prompt = "current"
        segments, count = build_scan_segments(Request(), 2, True, "Alice")
        self.assertEqual(segments, ["assistant: middle", "Alice: current"])
        self.assertEqual(count, 3)

    def test_per_entry_scan_depth_can_exceed_global_default(self):
        books = [{"id": "b", "entries": [
            {"uid": "deep", "data": {"key": ["older lore"], "content": "hit", "scanDepth": 3}},
            {"uid": "default", "data": {"key": ["older lore"], "content": "miss"}},
        ]}]
        result = scan_worldbooks(books, ["older lore", "middle", "current"], scan_depth=1, recursive=False)
        self.assertEqual([item["uid"] for item in result["activated"]], ["deep"])

    def test_one_recursion_step_setting_means_initial_scan_only(self):
        books = [{"id": "b", "entries": [
            {"uid": "first", "data": {"key": ["start"], "content": "reveals secret"}},
            {"uid": "second", "data": {"key": ["secret"], "content": "second lore"}},
        ]}]
        result = scan_worldbooks(books, "start", recursive=True, max_recursion_steps=1)
        self.assertEqual([item["uid"] for item in result["activated"]], ["first"])

    def test_probability_can_be_disabled_per_entry(self):
        self.assertTrue(entry_matches({"key": ["x"], "probability": 0, "useProbability": False}, "x")[0])
        self.assertFalse(entry_matches({"key": ["x"], "probability": 0, "useProbability": True}, "x", rng=random.Random(1))[0])

    def test_selective_false_ignores_secondary_keywords(self):
        entry = {"key": ["Riverport"], "keysecondary": ["Wanderer"], "selective": False}
        self.assertTrue(entry_matches(entry, "Riverport only")[0])

    # ---------------------------------------------------------------
    # Whole-word boundaries must follow JavaScript \W (ASCII only).
    # ---------------------------------------------------------------

    def test_whole_word_matches_inside_cjk_text(self):
        self.assertTrue(entry_matches({"key": ["雪原"], "matchWholeWords": True}, "我在雪原城")[0])
        self.assertTrue(entry_matches({"key": ["守护者"], "matchWholeWords": True}, "守护者的力量")[0])

    def test_whole_word_still_rejects_ascii_substrings(self):
        self.assertFalse(entry_matches({"key": ["king"], "matchWholeWords": True}, "liking")[0])
        self.assertTrue(entry_matches({"key": ["king"], "matchWholeWords": True}, "long live the king!")[0])

    def test_multi_word_keys_degrade_to_substring_matching(self):
        self.assertTrue(entry_matches({"key": ["black cat"], "matchWholeWords": True}, "black cats")[0])

    def test_entry_level_override_beats_global_default(self):
        self.assertTrue(entry_matches({"key": ["king"], "matchWholeWords": False}, "liking", default_whole_words=True)[0])
        self.assertFalse(entry_matches({"key": ["king"], "matchWholeWords": True}, "liking", default_whole_words=False)[0])

    # ---------------------------------------------------------------
    # Constant / sticky short-circuit while keeping scores.
    # ---------------------------------------------------------------

    def test_constant_skips_secondary_keyword_filter(self):
        entry = {"key": ["a"], "keysecondary": ["b"], "selectiveLogic": 2, "constant": True}
        self.assertTrue(entry_matches(entry, "a b", default_whole_words=False)[0])

    def test_constant_needs_no_primary_keyword(self):
        self.assertTrue(entry_matches({"constant": True}, "no keys here")[0])

    def test_constant_still_rolls_probability(self):
        entry = {"constant": True, "probability": 0, "useProbability": True}
        self.assertFalse(entry_matches(entry, "x", rng=random.Random(1))[0])

    def test_sticky_bypasses_keyword_and_recursion_guards(self):
        entry = {"key": ["zzz"], "_worldinfo_sticky_forced": True, "excludeRecursion": True, "delayUntilRecursion": 3}
        self.assertTrue(entry_matches(entry, "unrelated", recursion_level=1, current_recursion_delay_level=1)[0])

    def test_disabled_entry_is_never_revived_by_sticky(self):
        books = [{"id": "b", "entries": [
            {"uid": "1", "data": {"uid": 1, "key": ["x"], "content": "x", "sticky": 2, "disable": True}},
        ]}]
        state = {"entries": {"b:1": {"last_activated_message_count": 10}}}
        runtime = apply_timed_effects(books, state, 12)[0]["entries"][0]["_runtime_data"]
        self.assertTrue(runtime["disable"])
        self.assertNotIn("_worldinfo_sticky_forced", runtime)

    # ---------------------------------------------------------------
    # AND ANY scoring counts every matched secondary key.
    # ---------------------------------------------------------------

    def test_and_any_scores_each_secondary_key(self):
        entry = {"key": ["a", "b", "c"], "keysecondary": ["x", "y"], "selectiveLogic": 0}
        matched, score, _hits = entry_matches(entry, "a b c x y", default_whole_words=False)
        self.assertTrue(matched)
        self.assertEqual(score, 5)

    def test_and_all_scores_full_secondary_set_only(self):
        entry = {"key": ["a", "b"], "keysecondary": ["x", "y"], "selectiveLogic": 3}
        # AND ALL rejects the entry when a secondary key is missing.
        self.assertFalse(entry_matches(entry, "a b x", default_whole_words=False)[0])
        self.assertEqual(entry_matches(entry, "a b x y", default_whole_words=False)[1], 4)

    def test_group_scoring_prefers_more_keyword_hits(self):
        entry_a = {"key": ["a", "b", "c"], "keysecondary": ["x", "y"], "selectiveLogic": 0, "group": "g"}
        entry_b = {"key": ["a"], "keysecondary": ["x"], "selectiveLogic": 0, "group": "g"}
        books = [{"id": "b", "entries": [
            {"uid": "wide", "data": {**entry_a, "content": "wide"}},
            {"uid": "narrow", "data": {**entry_b, "content": "narrow"}},
        ]}]
        result = scan_worldbooks(books, "a b c x y", group_scoring=True, recursive=False)
        self.assertEqual([item["uid"] for item in result["activated"]], ["wide"])

    # ---------------------------------------------------------------
    # Probability runs after inclusion groups resolve.
    # ---------------------------------------------------------------

    def test_group_winner_probability_failure_does_not_fall_back(self):
        books = [{"id": "b", "entries": [
            {"uid": "winner", "data": {"key": ["trigger"], "content": "A", "group": "g",
                                       "groupOverride": True, "order": 200,
                                       "probability": 0, "useProbability": True}},
            {"uid": "fallback", "data": {"key": ["trigger"], "content": "B", "group": "g",
                                         "order": 100, "probability": 100, "useProbability": True}},
        ]}]
        result = scan_worldbooks(books, "trigger", recursive=False)
        self.assertEqual(result["activated"], [])

    def test_probability_failure_is_not_retried_in_later_sweeps(self):
        books = [{"id": "b", "entries": [
            {"uid": "a", "data": {"key": ["start"], "content": "mentions target",
                                  "probability": 0, "useProbability": True}},
            {"uid": "b", "data": {"key": ["target"], "content": "child lore"}},
        ]}]
        result = scan_worldbooks(books, "start", recursive=True, max_recursion_steps=0)
        self.assertEqual(result["activated"], [])
        self.assertEqual(result["passes"], 1)

    # ---------------------------------------------------------------
    # delayUntilRecursion is a numeric level, not a boolean.
    # ---------------------------------------------------------------

    def test_delay_level_blocks_deeper_entries(self):
        books = [{"id": "b", "entries": [
            {"uid": "root", "data": {"key": ["start"], "content": "hint one"}},
            {"uid": "level1", "data": {"key": ["hint one"], "content": "hint two", "delayUntilRecursion": True}},
            {"uid": "level2", "data": {"key": ["hint two"], "content": "deep lore", "delayUntilRecursion": 2}},
        ]}]
        limited = scan_worldbooks(books, "start", recursive=True, max_recursion_steps=2)
        self.assertEqual([item["uid"] for item in limited["activated"]], ["level1", "root"])
        full = scan_worldbooks(books, "start", recursive=True, max_recursion_steps=0)
        self.assertEqual([item["uid"] for item in full["activated"]], ["level2", "level1", "root"])

    def test_remaining_delay_level_releases_after_recursion_stalls(self):
        books = [{"id": "b", "entries": [
            {"uid": "seed", "data": {"key": ["start"], "content": "seed text"}},
            {"uid": "level1", "data": {"key": ["seed"], "content": "level one", "delayUntilRecursion": 1,
                                       "preventRecursion": True}},
            {"uid": "level2", "data": {"key": ["seed"], "content": "level two", "delayUntilRecursion": 2}},
        ]}]
        result = scan_worldbooks(books, "start", recursive=True, max_recursion_steps=0)
        self.assertEqual([item["uid"] for item in result["activated"]], ["level2", "level1", "seed"])

    def test_delayed_entries_need_a_recursion_sweep(self):
        books = [{"id": "b", "entries": [
            {"uid": "blocker", "data": {"key": ["start"], "content": "no more", "preventRecursion": True}},
            {"uid": "delayed", "data": {"key": ["start"], "content": "delayed lore", "delayUntilRecursion": 1}},
        ]}]
        result = scan_worldbooks(books, "start", recursive=True, max_recursion_steps=0)
        self.assertEqual([item["uid"] for item in result["activated"]], ["blocker"])
        disabled = scan_worldbooks(books, "start", recursive=False)
        self.assertEqual([item["uid"] for item in disabled["activated"]], ["blocker"])

    # ---------------------------------------------------------------
    # Budget competition vs. final rendering order.
    # ---------------------------------------------------------------

    def test_budget_prefers_higher_order_then_renders_ascending(self):
        books = [{"id": "b", "entries": [
            {"uid": "low", "data": {"key": ["x"], "content": "low order content", "order": 100}},
            {"uid": "high", "data": {"key": ["x"], "content": "high order content", "order": 250}},
        ]}]
        tight = scan_worldbooks(books, "x", budget_chars=20, recursive=False)
        self.assertEqual([item["uid"] for item in tight["activated"]], ["high"])
        roomy = scan_worldbooks(books, "x", budget_chars=10000, recursive=False)
        self.assertEqual([item["uid"] for item in roomy["activated"]], ["low", "high"])

    def test_constant_has_no_budget_or_render_priority(self):
        """Constant is an activation shortcut, not an insertion priority."""
        books = [{"id": "b", "entries": [
            {"uid": "constant", "data": {"constant": True, "content": "constant content", "order": 10}},
            {"uid": "normal", "data": {"key": ["x"], "content": "normal content", "order": 200}},
        ]}]
        # 预算竞争：普通项 order 更高，先占预算
        tight = scan_worldbooks(books, "x", budget_chars=20, recursive=False)
        self.assertEqual([item["uid"] for item in tight["activated"]], ["normal"])
        # 预算充足：最终顺序只由 order 决定，低 order 在前
        roomy = scan_worldbooks(books, "x", budget_chars=10000, recursive=False)
        self.assertEqual([item["uid"] for item in roomy["activated"]], ["constant", "normal"])

    def test_constant_high_order_still_sorts_last(self):
        books = [{"id": "b", "entries": [
            {"uid": "constant", "data": {"constant": True, "content": "constant content", "order": 200}},
            {"uid": "normal", "data": {"key": ["x"], "content": "normal content", "order": 10}},
        ]}]
        result = scan_worldbooks(books, "x", budget_chars=10000, recursive=False)
        # 常驻不因 constant 提前，仍然按 order 升序
        self.assertEqual([item["uid"] for item in result["activated"]], ["normal", "constant"])

    def test_sticky_member_wins_inclusion_group(self):
        candidates = [
            {"uid": "sticky", "entry": {"group": "g", "groupWeight": 1, "_worldinfo_sticky_forced": True}, "score": 0},
            {"uid": "plain", "entry": {"group": "g", "groupWeight": 1000}, "score": 9},
        ]
        result = apply_inclusion_groups(candidates, group_scoring=True, rng=random.Random(1))
        self.assertEqual([item["uid"] for item in result], ["sticky"])

    def test_sticky_group_skips_scoring(self):
        # 即使普通成员得分更高，Sticky 仍直接胜出
        candidates = [
            {"uid": "sticky", "entry": {"group": "g", "_worldinfo_sticky_forced": True}, "score": 1},
            {"uid": "better", "entry": {"group": "g", "useGroupScoring": True}, "score": 5},
        ]
        result = apply_inclusion_groups(candidates, rng=random.Random(2))
        self.assertEqual([item["uid"] for item in result], ["sticky"])

    def test_whitespace_only_content_starts_no_timer_and_uses_no_budget(self):
        books = [{"id": "b", "entries": [
            {"uid": "blank", "data": {"key": ["x"], "content": "   "}},
            {"uid": "real", "data": {"key": ["x"], "content": "real lore"}},
        ]}]
        result = scan_worldbooks(books, "x", recursive=False)
        self.assertEqual([item["uid"] for item in result["activated"]], ["real"])
        self.assertEqual(result["budget_chars_used"], len("real lore"))

    # ---------------------------------------------------------------
    # Key string splitting keeps regex commas intact.
    # ---------------------------------------------------------------

    def test_key_string_split_preserves_regex_commas(self):
        from core.matcher import as_list
        self.assertEqual(as_list("/a{1,3}b/i, other"), ["/a{1,3}b/i", "other"])
        self.assertEqual(as_list(["/a{1,3}b/i", " other "]), ["/a{1,3}b/i", "other"])
        self.assertEqual(as_list("plain one,\nplain two"), ["plain one", "plain two"])

    # ---------------------------------------------------------------
    # Message prefix modes.
    # ---------------------------------------------------------------

    def test_name_prefix_modes(self):
        class Request:
            contexts = [{"role": "user", "content": "hi", "name": "Bob"}]
            prompt = "now"

        self.assertEqual(build_scan_segments(Request(), 2, "name", "Alice")[0], ["Bob: hi", "Alice: now"])
        self.assertEqual(build_scan_segments(Request(), 2, "role", "Alice")[0], ["user: hi", "user: now"])
        self.assertEqual(build_scan_segments(Request(), 2, "off", "Alice")[0], ["hi", "now"])
        self.assertEqual(build_scan_segments(Request(), 2, False, "Alice")[0], ["hi", "now"])
        self.assertEqual(build_scan_segments(Request(), 2, True, "Alice")[0], ["Bob: hi", "Alice: now"])

    # ------------------------------------------------------------------
    # order=0 是合法优先级，不能被当成「未配置」
    # ------------------------------------------------------------------

    def _order_zero_book(self):
        return [{
            "id": "b1", "name": "B", "enabled": True,
            "format": "st_entries_object",
            "entries": [
                {"uid": "1", "data": {"key": ["go"], "content": "A", "order": 0}},
                {"uid": "2", "data": {"key": ["go"], "content": "B", "order": 50}},
            ],
        }]

    def test_order_zero_is_not_replaced_by_default(self):
        from core.matcher import _safe_order

        self.assertEqual(_safe_order({"order": 0}), 0.0)
        self.assertEqual(_safe_order({"order": "0"}), 0.0)
        # 只有缺省 / None / 空串 / 非法值才用默认
        self.assertEqual(_safe_order({}), 100.0)
        self.assertEqual(_safe_order({"order": None}), 100.0)
        self.assertEqual(_safe_order({"order": ""}), 100.0)
        self.assertEqual(_safe_order({"order": "abc"}), 100.0)

    def test_order_zero_budget_competition_prefers_real_higher_order(self):
        """预算只有 2 字符时，order=50 应挤掉 order=0。"""
        result = scan_worldbooks(
            self._order_zero_book(), "go",
            budget_chars=2, recursive=False, scan_depth=1,
        )
        self.assertEqual([item["uid"] for item in result["activated"]], ["2"])

    def test_order_zero_position_block_sort(self):
        from core.positions import order_block

        activated = [
            {"uid": "1", "book_id": "b1", "entry": {"order": 0, "position": 0}, "activation_index": 0},
            {"uid": "2", "book_id": "b1", "entry": {"order": 50, "position": 0}, "activation_index": 1},
        ]
        ordered = order_block(activated, {"b1": "st_entries_object"}, enabled=True)
        self.assertEqual([item["uid"] for item in ordered], ["1", "2"])

        # 缺省 order 仍按 100 处理，因此 50 在前
        missing = [
            {"uid": "1", "book_id": "b1", "entry": {"position": 0}, "activation_index": 0},
            {"uid": "2", "book_id": "b1", "entry": {"order": 50, "position": 0}, "activation_index": 1},
        ]
        ordered2 = order_block(missing, {"b1": "st_entries_object"}, enabled=True)
        self.assertEqual([item["uid"] for item in ordered2], ["2", "1"])

    def test_order_zero_group_override(self):
        candidates = [
            {"uid": "1", "entry": {"order": 0, "group": "g", "groupOverride": True}, "source_index": 0, "score": 0},
            {"uid": "2", "entry": {"order": 50, "group": "g", "groupOverride": True}, "source_index": 1, "score": 0},
        ]
        kept = apply_inclusion_groups(candidates, prioritize=False, group_scoring=False, rng=None)
        self.assertEqual([item["uid"] for item in kept], ["2"])

    # ------------------------------------------------------------------
    # 去重复制后必须保持行为与数据不变
    # ------------------------------------------------------------------

    def _sample_books(self):
        return [{
            "id": "b1", "name": "B", "enabled": True,
            "format": "st_entries_object",
            "source_document": {"huge": ["payload"] * 50},
            "scope": {"mode": "global", "target_umos": []},
            "entries": [
                {"uid": "1", "data": {"key": ["go"], "content": "A", "order": 10,
                                      "sticky": 3, "delay": 0, "cooldown": 0}},
                {"uid": "2", "data": {"key": ["go"], "content": "B", "order": 20}},
            ],
        }]

    def test_activation_does_not_mutate_source_book(self):
        import copy

        books = self._sample_books()
        snapshot = copy.deepcopy(books)
        apply_timed_effects(books, {"entries": {}}, 1)
        scan_worldbooks(books, "go", budget_chars=0, recursive=False, scan_depth=1)
        self.assertEqual(books, snapshot)

    def test_prepared_entries_are_isolated_between_runs(self):
        books = self._sample_books()
        first = apply_timed_effects(books, {"entries": {}}, 1)
        first[0]["entries"][0]["_runtime_data"]["content"] = "mutated"
        second = apply_timed_effects(books, {"entries": {}}, 1)
        self.assertEqual(second[0]["entries"][0]["_runtime_data"]["content"], "A")
        # 书级字段只读共享，但源数据未被改动
        self.assertEqual(books[0]["entries"][0]["data"]["content"], "A")

    def test_pre_normalized_matches_default_normalization(self):
        entry = {"keys": ["go"], "content": "x", "insertion_order": 7}
        from core.parser import normalize_entry

        default = entry_matches(entry, "go")
        pre = entry_matches(normalize_entry(entry), "go", pre_normalized=True)
        self.assertEqual(default, pre)

    def test_repeated_scan_keeps_runtime_entries_usable(self):
        """同一 prepared 结果可重复扫描，candidate 仍持有私有副本。"""
        books = self._sample_books()
        prepared = apply_timed_effects(books, {"entries": {}}, 1)
        first = scan_worldbooks(prepared, "go", budget_chars=0, recursive=False, scan_depth=1)
        second = scan_worldbooks(prepared, "go", budget_chars=0, recursive=False, scan_depth=1)
        self.assertEqual([i["uid"] for i in first["activated"]],
                         [i["uid"] for i in second["activated"]])


if __name__ == "__main__":
    unittest.main()
