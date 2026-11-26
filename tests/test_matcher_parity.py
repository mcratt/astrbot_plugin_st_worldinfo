"""ST parity regressions for inclusion groups, budget and ordering.

These tests pin the behaviour required by the 0.3.4 code audit:
group winners are locked per scan cycle, every sticky member survives, the
tri-state ``useGroupScoring`` flag is honoured, the budget stops at the first
overflow, and ordering never depends on UID strings.
"""
import unittest
from unittest import mock

import core.matcher as matcher
from core.matcher import apply_inclusion_groups, prompt_order_key, scan_worldbooks
from core.positions import order_block


def _book(entries, book_id="b"):
    return {
        "id": book_id,
        "name": book_id,
        "enabled": True,
        "entries": [{"uid": entry.pop("uid"), "data": entry} for entry in entries],
    }


def _candidate(uid, entry, score=1, source_index=0):
    return {
        "uid": uid,
        "entry": entry,
        "score": score,
        "book_id": "b",
        "source_index": source_index,
    }


def _uids(items):
    return [item["uid"] for item in items]


class StickyGroupTests(unittest.TestCase):
    def test_all_sticky_members_survive_a_group(self):
        # 1. 一个组内两个 Sticky 同时保留
        candidates = [
            _candidate("sticky-a", {"group": "g", "_worldinfo_sticky_forced": True, "order": 10}),
            _candidate("sticky-b", {"group": "g", "_worldinfo_sticky_forced": True, "order": 20}),
            _candidate("normal", {"group": "g", "order": 100}, score=9),
        ]
        self.assertEqual(_uids(apply_inclusion_groups(candidates)), ["sticky-a", "sticky-b"])

    def test_sticky_group_skips_override_and_random(self):
        candidates = [
            _candidate("sticky", {"group": "g", "_worldinfo_sticky_forced": True, "order": 1}),
            _candidate("override", {"group": "g", "groupOverride": True, "order": 999}, score=50),
        ]
        self.assertEqual(_uids(apply_inclusion_groups(candidates)), ["sticky"])

    def test_sticky_multi_group_entry_is_not_dropped(self):
        # 11. Sticky 多组条目不会在迭代处理中被错误删除
        candidates = [
            _candidate("sticky", {"group": "g1, g2", "_worldinfo_sticky_forced": True}),
            _candidate("n1", {"group": "g1"}),
            _candidate("n2", {"group": "g2"}),
        ]
        self.assertEqual(_uids(apply_inclusion_groups(candidates)), ["sticky"])


class GroupLockTests(unittest.TestCase):
    def test_locked_group_removes_every_member(self):
        candidates = [
            _candidate("a", {"group": "g"}),
            _candidate("b", {"group": "g"}),
            _candidate("other", {"group": "h"}),
        ]
        result = apply_inclusion_groups(candidates, locked_groups=["g"])
        self.assertEqual(_uids(result), ["other"])

    def test_multi_group_entry_is_locked_by_any_overlap(self):
        # 10. 多组条目与任意已激活组重合时被锁定
        candidates = [
            _candidate("multi", {"group": "g1, g2"}),
            _candidate("single", {"group": "g1"}),
        ]
        result = apply_inclusion_groups(candidates, locked_groups=["g2"])
        self.assertEqual(_uids(result), ["single"])

    def test_group_winner_lock_blocks_same_group_in_later_sweep(self):
        # 2. 第一轮组胜者成功激活后，第二轮同组败者不能激活
        books = [_book([
            # groupOverride 让胜者确定，避免权重随机影响断言
            {"uid": "winner", "key": ["go"], "content": "reveals the betakey", "group": "g",
             "groupOverride": True, "order": 200},
            {"uid": "loser", "key": ["go", "betakey"], "content": "loser lore", "group": "g", "order": 100},
        ])]
        result = scan_worldbooks(books, "go", recursive=True, max_recursion_steps=4)
        self.assertEqual(_uids(result["activated"]), ["winner"])
        self.assertEqual(result["activated_groups"], ["g"])

    def test_group_loser_can_retry_after_winner_fails_probability(self):
        # 3. 第一轮组胜者概率失败后，败者可以在后续递归轮次重新竞争
        books = [_book([
            {"uid": "winner", "key": ["go"], "content": "winner lore", "group": "g",
             "groupOverride": True, "order": 200, "probability": 0},
            {"uid": "loser", "key": ["go"], "content": "loser lore", "group": "g", "order": 100},
            {"uid": "seed", "key": ["go"], "content": "seed lore"},
        ])]
        result = scan_worldbooks(books, "go", recursive=True, max_recursion_steps=4)
        activated = _uids(result["activated"])
        self.assertNotIn("winner", activated)
        self.assertIn("loser", activated)
        self.assertGreaterEqual(result["passes"], 2)
        # The group is locked, but only because the loser eventually activated.
        self.assertEqual(result["activated_groups"], ["g"])

    def test_group_loser_is_re_evaluated_in_the_next_sweep(self):
        # 4. 组败者不会被提前记入永久的 scanned 集合
        books = [_book([
            {"uid": "winner", "key": ["go"], "content": "winner lore", "group": "g",
             "groupOverride": True, "order": 200, "probability": 0},
            {"uid": "loser", "key": ["go"], "content": "loser lore", "group": "g", "order": 100},
            {"uid": "seed", "key": ["go"], "content": "seed lore"},
        ])]
        evaluated: list[tuple[int, str]] = []
        real = matcher.entry_matches

        def spy(entry_raw, text, *args, **kwargs):
            outcome = real(entry_raw, text, *args, **kwargs)
            if outcome[0]:
                evaluated.append((kwargs.get("recursion_level", 0), str(entry_raw.get("content"))))
            return outcome

        with mock.patch.object(matcher, "entry_matches", spy):
            scan_worldbooks(books, "go", recursive=True, max_recursion_steps=4)
        # The loser is scanned again in the recursive sweep...
        self.assertIn((1, "loser lore"), evaluated)
        # ...while the probability failure stays permanently excluded.
        self.assertNotIn((1, "winner lore"), evaluated)


class GroupOverrideTests(unittest.TestCase):
    def test_override_member_beats_unflagged_higher_order(self):
        # 5. groupOverride 只从标记成员中选胜者
        candidates = [
            _candidate("flagged", {"group": "g", "groupOverride": True, "order": 10}),
            _candidate("ordinary", {"group": "g", "groupOverride": False, "order": 100}),
        ]
        self.assertEqual(_uids(apply_inclusion_groups(candidates)), ["flagged"])

    def test_multiple_override_members_pick_highest_order(self):
        # 6. groupOverride 多个标记成员时按 Order 选择
        candidates = [
            _candidate("low", {"group": "g", "groupOverride": True, "order": 5}),
            _candidate("high", {"group": "g", "groupOverride": True, "order": 77}),
            _candidate("ordinary", {"group": "g", "order": 500}),
        ]
        self.assertEqual(_uids(apply_inclusion_groups(candidates)), ["high"])

    def test_global_prioritize_only_applies_without_override_members(self):
        candidates = [
            _candidate("low", {"group": "g", "order": 5}),
            _candidate("high", {"group": "g", "order": 77}),
        ]
        self.assertEqual(_uids(apply_inclusion_groups(candidates, prioritize=True)), ["high"])


class GroupScoringTriStateTests(unittest.TestCase):
    def test_explicit_false_member_survives_global_scoring(self):
        # 7. 全局评分开启，逐条 False 的低分成员仍然保留
        candidates = [
            _candidate("scored-high", {"group": "g", "useGroupScoring": True, "groupWeight": 0}, score=9),
            _candidate("unscored-low", {"group": "g", "useGroupScoring": False, "groupWeight": 100}, score=1),
        ]
        # Scoring must not drop the opt-out member; the weighted roll then picks it.
        self.assertEqual(
            _uids(apply_inclusion_groups(candidates, group_scoring=True)),
            ["unscored-low"],
        )

    def test_explicit_true_member_enables_scoring_when_global_is_off(self):
        # 8. 全局评分关闭，逐条 True 的成员启用评分
        candidates = [
            _candidate("high", {"group": "g", "useGroupScoring": True}, score=9),
            _candidate("low", {"group": "g", "useGroupScoring": True}, score=1),
        ]
        self.assertEqual(_uids(apply_inclusion_groups(candidates, group_scoring=False)), ["high"])

    def test_unset_flag_inherits_the_global_setting(self):
        # 9. 未配置 useGroupScoring 时继承全局设置
        def build():
            return [
                _candidate("high", {"group": "g", "groupWeight": 0}, score=9),
                _candidate("low", {"group": "g", "groupWeight": 100}, score=1),
            ]

        self.assertEqual(_uids(apply_inclusion_groups(build(), group_scoring=True)), ["high"])
        # With scoring off the two survive and the weighted roll decides.
        self.assertEqual(_uids(apply_inclusion_groups(build(), group_scoring=False)), ["low"])

    def test_neither_explicit_false_nor_unset_is_coerced(self):
        # Tri-state must survive normalize_entry: "not configured" is ``None``,
        # which is distinct from an explicit ``False`` (exempt from scoring).
        from core.parser import normalize_entry

        self.assertIsNone(normalize_entry({"key": ["x"]})["useGroupScoring"])
        self.assertIs(normalize_entry({"useGroupScoring": False})["useGroupScoring"], False)
        self.assertTrue(normalize_entry({"useGroupScoring": True})["useGroupScoring"])


class BudgetOverflowTests(unittest.TestCase):
    def test_overflow_stops_following_normal_entries(self):
        # 12. 预算超限后普通条目不再继续注入
        books = [_book([
            {"uid": "big", "key": ["hit"], "content": "x" * 18, "order": 300},
            {"uid": "small", "key": ["hit"], "content": "y", "order": 100},
        ])]
        result = scan_worldbooks(books, "hit", budget_chars=10, recursive=False)
        self.assertEqual(_uids(result["activated"]), [])
        self.assertTrue(result["budget_overflowed"])

    def test_ignore_budget_entry_still_injects_after_overflow(self):
        # 13. 预算超限后 ignoreBudget 条目仍可注入
        books = [_book([
            {"uid": "big", "key": ["hit"], "content": "x" * 18, "order": 300},
            {"uid": "forced", "key": ["hit"], "content": "zzzzz", "order": 200, "ignoreBudget": True},
            {"uid": "small", "key": ["hit"], "content": "y", "order": 100},
        ])]
        result = scan_worldbooks(books, "hit", budget_chars=10, recursive=False)
        self.assertEqual(_uids(result["activated"]), ["forced"])

    def test_budget_boundary_uses_greater_or_equal(self):
        # 14. 预算恰好达到边界时遵守 >=
        exact = [_book([{"uid": "exact", "key": ["hit"], "content": "0123456789"}])]
        self.assertEqual(_uids(scan_worldbooks(exact, "hit", budget_chars=10, recursive=False)["activated"]), [])

        under = [_book([{"uid": "under", "key": ["hit"], "content": "012345678"}])]
        result = scan_worldbooks(under, "hit", budget_chars=10, recursive=False)
        self.assertEqual(_uids(result["activated"]), ["under"])
        self.assertFalse(result["budget_overflowed"])


class OrderingTests(unittest.TestCase):
    def test_equal_order_competes_by_source_index_not_uid(self):
        # 17. 同 Order 条目按照 source_index 稳定竞争预算
        books = [_book([
            {"uid": "first", "key": ["hit"], "content": "a" * 10, "order": 100},
            {"uid": "second", "key": ["hit"], "content": "b" * 10, "order": 100},
        ])]
        result = scan_worldbooks(books, "hit", budget_chars=12, recursive=False)
        self.assertEqual(_uids(result["activated"]), ["first"])

    def test_equal_order_renders_in_reverse_activation_order(self):
        # 18. 同 Order 条目最终输出遵守 activation_index 规则
        books = [_book([
            {"uid": "a", "key": ["hit"], "content": "aaa", "order": 100},
            {"uid": "b", "key": ["hit"], "content": "bbb", "order": 100},
            {"uid": "c", "key": ["hit"], "content": "ccc", "order": 100},
        ])]
        result = scan_worldbooks(books, "hit", budget_chars=100000, recursive=False)
        # Insertion order a, b, c -> ST's unshift renders c, b, a.
        self.assertEqual(_uids(result["activated"]), ["c", "b", "a"])

    def test_numeric_uids_are_not_sorted_as_strings(self):
        # 19. UID 为字符串 "9" 和 "10" 时不产生字典序错误
        books = [_book([
            {"uid": "9", "key": ["hit"], "content": "a" * 10, "order": 100},
            {"uid": "10", "key": ["hit"], "content": "b" * 10, "order": 100},
            {"uid": "100", "key": ["hit"], "content": "c" * 10, "order": 100},
        ])]
        result = scan_worldbooks(books, "hit", budget_chars=12, recursive=False)
        # Lexicographic order would pick "10" (or "100"); source order picks "9".
        self.assertEqual(_uids(result["activated"]), ["9"])

    def test_prompt_order_key_ignores_uid(self):
        low = {"entry": {"order": 100}, "uid": "zzz", "activation_index": 0}
        high = {"entry": {"order": 100}, "uid": "aaa", "activation_index": 1}
        ordered = sorted([low, high], key=prompt_order_key)
        self.assertEqual([item["uid"] for item in ordered], ["aaa", "zzz"])


class PositionSkipTests(unittest.TestCase):
    def _items(self):
        return [
            {"uid": "weird", "entry": {"order": 1, "position": 42}},
            {"uid": "normal", "entry": {"order": 99, "position": 0}},
        ]

    def test_unknown_position_is_skipped_when_enabled(self):
        # 15. 未知 position 在开启位置排序后被跳过
        skipped: list[str] = []
        result = order_block(
            self._items(), {"b": "st_entries_array"}, enabled=True,
            on_skip=lambda reason, item, position: skipped.append(reason),
        )
        self.assertEqual(_uids(result), ["normal"])
        self.assertEqual(skipped, ["unknown_position"])

    def test_unknown_position_kept_when_ordering_disabled(self):
        # 16. 位置排序关闭时保持旧行为
        result = order_block(self._items(), {"b": "st_entries_array"}, enabled=False)
        self.assertEqual(_uids(result), ["weird", "normal"])


if __name__ == "__main__":
    unittest.main()
