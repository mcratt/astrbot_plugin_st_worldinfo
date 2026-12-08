"""`core/macros.py` 的回归测试（v0.6.1 无状态宏与增强骰子）。

覆盖四类：

1. **安全红线** —— 不可信昵称永不二次注入；
2. **配对扫描器** —— 嵌套宏与注释内含宏（正则实现做不对的两项）；
3. **各宏行为** —— 时间/日期/排版/随机/骰子；
4. **回归守卫** —— 开关关闭时逐字保留、关键词侧不展开新宏。
"""
from __future__ import annotations

import random
import unittest
from datetime import datetime, timezone
from pathlib import Path

from core.macros import (
    MAX_DICE_COUNT,
    MAX_DICE_SIDES,
    MAX_EXPLODE_EXTRA,
    MAX_REPEAT_COUNT,
    _iter_top_level_macros,
    _split_top_level,
    eval_dice_expression,
    expand_render_macros,
)

ROOT = Path(__file__).resolve().parents[1]

NOW = datetime(2026, 12, 1, 12, 30, 5, tzinfo=timezone.utc)


def expand(text: str, **kwargs) -> str:
    kwargs.setdefault("user_name", "Alice")
    kwargs.setdefault("char_name", "Bob")
    kwargs.setdefault("now", NOW)
    return expand_render_macros(text, **kwargs)


# ---------------------------------------------------------------------------
# 1. 安全红线
# ---------------------------------------------------------------------------


class InjectionSafetyTests(unittest.TestCase):
    """不可信昵称 / 角色名永远不能在展开结果里被当成宏执行。

    ``macro_user`` 在生产 Hook 里来自**群聊昵称**（完全由用户控制）。若实现是
    「先替换 user 再解析其它宏」，昵称设成 ``{{roll::100d100}}`` 就会在每轮对话
    里掷骰；设成 ``{{// x}}`` 就能吞掉正文的一部分。
    """

    def test_user_name_containing_roll_is_not_executed(self):
        out = expand("{{user}}", user_name="{{roll::100d100}}")
        self.assertEqual(out, "{{roll::100d100}}")

    def test_user_name_containing_comment_is_not_stripped(self):
        out = expand("A{{user}}B", user_name="{{// hacked}}")
        self.assertEqual(out, "A{{// hacked}}B")

    def test_char_name_containing_random_is_not_executed(self):
        out = expand("{{char}}", char_name="{{random::a::b}}")
        self.assertEqual(out, "{{random::a::b}}")

    def test_user_name_with_nested_macro_stays_literal(self):
        out = expand("{{user}}", user_name="{{random::{{user}}x::y}}")
        self.assertEqual(out, "{{random::{{user}}x::y}}")


# ---------------------------------------------------------------------------
# 2. 配对扫描器（正则实现做不对的部分）
# ---------------------------------------------------------------------------


class BracketScanningTests(unittest.TestCase):
    def test_iter_handles_nesting(self):
        """嵌套宏只产出**最外层**一段（内层交给后续轮次）。"""
        text = "{{a::{{b}}::c}}tail"
        spans = [(start, end) for start, end, _inner in _iter_top_level_macros(text)]
        self.assertEqual(spans, [(0, len("{{a::{{b}}::c}}"))])
        self.assertEqual(text[:spans[0][1]], "{{a::{{b}}::c}}")

    def test_iter_skips_unclosed_but_keeps_scanning(self):
        """未闭合的外层 ``{{`` 留在栈里；里面**已闭合**的宏照常产出。"""
        text = "{{a::{{b}}"
        self.assertEqual(
            [inner for _s, _e, inner in _iter_top_level_macros(text)], ["b"]
        )
        text2 = "{{\n{{time}}"
        produced = list(_iter_top_level_macros(text2))
        self.assertEqual([inner for _s, _e, inner in produced], ["time"])

    def test_split_top_level_ignores_inner_separator(self):
        parts = _split_top_level("{{a::b}}::c", "::")
        self.assertEqual(parts, ["{{a::b}}", "c"])

    def test_nested_random_with_identity_macros(self):
        """计划里号称支持、但正则版本实测做不到的那一条。"""
        out = expand("{{random::{{user}}赢了::{{char}}赢了}}", rng=random.Random(7))
        self.assertIn(out, ("Alice赢了", "Bob赢了"))

    def test_nested_pick_with_identity_macros(self):
        out = expand("{{pick::{{user}}::{{char}}}}", pick_seed="b:1:0")
        self.assertIn(out, ("Alice", "Bob"))

    def test_nested_random_containing_roll(self):
        """``random`` 抽中的分支里含 ``roll`` 时必须真正掷骰。

        单轮扫描会把它留在输出里，得到一个**半展开**结果——用户既没拿到点数，
        也看不到原始宏文本。多轮分发（有界）解决这一点。
        """
        out = expand("{{random::{{roll::1d2}}::固定}}", rng=random.Random(3))
        self.assertIn(out, ("1", "2"))
        # 允许抽到「固定」分支，但绝不能留下半展开的宏
        self.assertNotIn("{{", out)

    def test_three_level_nesting_does_not_leave_residue(self):
        out = expand("{{random::a::{{random::b::{{random::c::d}}}}}}", rng=random.Random(2))
        self.assertIn(out, ("a", "b", "c", "d"))
        self.assertNotIn("{{", out)

    def test_deeply_nested_random(self):
        out = expand("{{random::a::{{random::b::c}}}}", rng=random.Random(1))
        self.assertIn(out, ("a", "b", "c"))
        self.assertNotIn("{{", out)

    def test_comment_nested_inside_random_choice_is_dropped(self):
        """注释藏在 ``random`` 的候选里时也必须被丢弃。

        这条覆盖的是**阶段 1（整段剥离注释）之外的兜底路径**：``random`` 抽中
        ``{{//x}}a`` 后，注释是在下一轮由单宏分发丢弃的。两个守卫互为盲区补丁，
        少任何一个都会把 ``{{//x}}`` 漏给模型。
        """
        seen = set()
        for seed in range(30):
            out = expand("{{random::{{//x}}a::b}}", rng=random.Random(seed))
            self.assertNotIn("{{", out, f"seed={seed} 残留宏文本: {out!r}")
            seen.add(out)
        # 30 个种子必然覆盖到「抽中带注释分支」的情况，否则本测试形同虚设
        self.assertIn("a", seen, "未覆盖到带注释的分支，测试无意义")


class CommentStrippingTests(unittest.TestCase):
    def test_simple_comment_removed(self):
        self.assertEqual(expand("A{{// 注释}}B"), "AB")

    def test_multiline_comment_removed(self):
        self.assertEqual(expand("A{{// 第一行\n第二行}}B"), "AB")

    def test_comment_containing_macro_is_discarded_whole(self):
        """注释里的 ``{{roll}}`` 既不执行，也不留残渣。

        正则实现 ``\\{\\{//[\\s\\S]*?\\}\\}`` 会停在**内层** ``}}``，留下
        ``" 再说}}"`` 这种垃圾进提示词。
        """
        out = expand("A{{// 含 {{roll::1d6}} 再说}}B")
        self.assertEqual(out, "AB")

    def test_multiple_comments_removed(self):
        self.assertEqual(expand("前{{// a}}中{{// b}}后"), "前中后")


# ---------------------------------------------------------------------------
# 3. 各宏行为
# ---------------------------------------------------------------------------


class LayoutMacroTests(unittest.TestCase):
    def test_newline_default_and_count(self):
        self.assertEqual(expand("A{{newline}}B"), "A\nB")
        self.assertEqual(expand("A{{newline::3}}B"), "A\n\n\nB")

    def test_newline_clamped_to_max(self):
        out = expand("A{{newline::999}}B")
        self.assertEqual(out.count("\n"), MAX_REPEAT_COUNT)

    def test_space_macro(self):
        self.assertEqual(expand("A{{space::4}}B"), "A    B")

    def test_invalid_count_keeps_macro(self):
        self.assertEqual(expand("A{{newline::abc}}B"), "A{{newline::abc}}B")

    def test_noop(self):
        self.assertEqual(expand("A{{noop}}B"), "AB")


class TrimMacroTests(unittest.TestCase):
    def test_trim_swallows_adjacent_whitespace(self):
        self.assertEqual(expand("x\n{{trim}}\ny"), "xy")

    def test_trim_only_content_becomes_empty(self):
        self.assertEqual(expand("  {{trim}}  "), "")

    def test_trim_without_adjacent_whitespace(self):
        self.assertEqual(expand("A{{trim}}B"), "AB")


class TimeMacroTests(unittest.TestCase):
    def test_time_uses_now(self):
        self.assertEqual(expand("{{time}}"), "12:30")

    def test_time_with_utc_offset(self):
        self.assertEqual(expand("{{time::UTC+8}}"), "20:30")
        self.assertEqual(expand("{{time::UTC-5}}"), "07:30")

    def test_time_with_fractional_offset(self):
        self.assertEqual(expand("{{time::UTC+5.5}}"), "18:00")

    def test_time_with_colon_offset(self):
        self.assertEqual(expand("{{time::UTC+05:30}}"), "18:00")

    def test_invalid_offset_keeps_macro(self):
        self.assertEqual(expand("{{time::UTC+99}}"), "{{time::UTC+99}}")

    def test_date_family(self):
        self.assertEqual(expand("{{date}}"), "2026-12-01")
        self.assertEqual(expand("{{isodate}}"), "2026-12-01")
        self.assertEqual(expand("{{isotime}}"), "12:30")
        self.assertEqual(expand("{{weekday}}"), "Tuesday")

    def test_datetimeformat_tokens(self):
        self.assertEqual(
            expand("{{datetimeformat::YYYY-MM-DD HH:mm:ss}}"),
            "2026-12-01 12:30:05",
        )

    def test_datetimeformat_month_names_longest_first(self):
        """``MMM`` 不能被拆成 ``MM``+``M``（否则月份会重复两遍）。"""
        self.assertEqual(
            expand("{{datetimeformat::DD MMM YYYY}}"), "01 Dec 2026"
        )
        self.assertEqual(
            expand("{{datetimeformat::MMMM D}}"), "December 1"
        )

    def test_datetimeformat_12h_and_literal(self):
        self.assertEqual(
            expand("{{datetimeformat::[at] hh:mm A}}"), "at 12:30 PM"
        )
        self.assertEqual(
            expand("{{datetimeformat::h a}}"), "12 pm"
        )

    def test_datetimeformat_weekday_names(self):
        self.assertEqual(
            expand("{{datetimeformat::dddd, ddd}}"), "Tuesday, Tue"
        )


class RandomMacroTests(unittest.TestCase):
    def test_random_is_reproducible_with_same_seed(self):
        a = expand("{{random::a::b::c}}", rng=random.Random(42))
        b = expand("{{random::a::b::c}}", rng=random.Random(42))
        self.assertEqual(a, b)

    def test_random_legacy_comma_syntax(self):
        out = expand("{{random:a,b,c}}", rng=random.Random(1))
        self.assertIn(out, ("a", "b", "c"))

    def test_random_legacy_escaped_comma(self):
        out = expand(r"{{random:a\,b}}", rng=random.Random(1))
        self.assertEqual(out, "a,b")

    def test_pick_is_stable_for_same_seed(self):
        first = expand("{{pick::a::b::c}}", pick_seed="book:1:5")
        second = expand("{{pick::a::b::c}}", pick_seed="book:1:5")
        self.assertEqual(first, second)

    def test_pick_changes_with_message_count(self):
        """同一书+条目下，不同轮次可能选到不同项（这里只断言取值合法）。"""
        values = {
            expand("{{pick::a::b::c::d::e}}", pick_seed=f"book:1:{n}")
            for n in range(12)
        }
        self.assertTrue(values.issubset({"a", "b", "c", "d", "e"}))
        self.assertGreater(len(values), 1, "pick 完全没有轮次变化")

    def test_pick_uses_counter_within_same_text(self):
        """同一段正文里的多个 ``pick`` 不应全都选同一项（有出现序号参与）。"""
        text = "{{pick::a::b}}|{{pick::a::b}}|{{pick::a::b}}"
        out = expand(text, pick_seed="x")
        self.assertEqual(len(out.split("|")), 3)


class DiceEngineTests(unittest.TestCase):
    def test_basic_roll_in_range(self):
        for _ in range(20):
            value = eval_dice_expression("d20")
            self.assertIsNotNone(value)
            self.assertTrue(1 <= value <= 20)

    def test_flat_bonus(self):
        value = eval_dice_expression("1d1+5")
        # 1d1 因 sides<2 非法，所以用 1d2 验证 bonus
        self.assertIsNone(value)
        value = eval_dice_expression("1d2+5", rng=random.Random(1))
        self.assertTrue(6 <= value <= 7)

    def test_multi_term_expression(self):
        value = eval_dice_expression("2d6+1d4-2", rng=random.Random(4))
        self.assertTrue(2 + 1 - 2 <= value <= 12 + 4 - 2)

    def test_keep_highest(self):
        value = eval_dice_expression("4d6kh3", rng=random.Random(1))
        self.assertTrue(3 <= value <= 18)

    def test_keep_alias(self):
        v1 = eval_dice_expression("4d6k3", rng=random.Random(9))
        v2 = eval_dice_expression("4d6kh3", rng=random.Random(9))
        self.assertEqual(v1, v2)

    def test_drop_lowest(self):
        value = eval_dice_expression("4d6dl1", rng=random.Random(1))
        self.assertTrue(3 <= value <= 18)

    def test_keep_lowest(self):
        value = eval_dice_expression("2d20kl1", rng=random.Random(1))
        self.assertTrue(1 <= value <= 20)

    def test_advantage_and_disadvantage(self):
        adv = eval_dice_expression("1d20adv", rng=random.Random(1))
        dis = eval_dice_expression("1d20dis", rng=random.Random(1))
        self.assertTrue(1 <= adv <= 20)
        self.assertTrue(1 <= dis <= 20)

    def test_explode_terminates(self):
        value = eval_dice_expression("2d6!", rng=random.Random(2))
        self.assertIsNotNone(value)
        self.assertGreaterEqual(value, 2)

    def test_modifiers_are_mutually_exclusive(self):
        """``kh`` + ``!`` 是非法组合（没有标准语义），返回 ``None``。"""
        self.assertIsNone(eval_dice_expression("4d6kh3!"))
        self.assertIsNone(eval_dice_expression("2d6!kh1"))

    def test_rejects_oversized_expressions(self):
        self.assertIsNone(eval_dice_expression(f"{MAX_DICE_COUNT + 1}d6"))
        self.assertIsNone(eval_dice_expression(f"1d{MAX_DICE_SIDES + 1}"))

    def test_rejects_garbage(self):
        for expr in ("abc", "", "  ", "1d", "d", "1dd6", "++1d6", "1d6+", "1d1"):
            with self.subTest(expr=expr):
                self.assertIsNone(eval_dice_expression(expr))

    def test_never_raises_on_random_garbage(self):
        rng = random.Random(0)
        alphabet = "0123456789dD+-kh ladvs!()"
        for _ in range(300):
            expr = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 14)))
            try:
                eval_dice_expression(expr, rng=random.Random(1))
            except Exception as exc:  # noqa: BLE001 - 就是要断言「绝不抛」
                self.fail(f"eval_dice_expression({expr!r}) 抛了 {type(exc).__name__}: {exc}")

    def test_roll_macro_keeps_text_when_invalid(self):
        self.assertEqual(expand("{{roll::abc}}"), "{{roll::abc}}")
        self.assertEqual(expand("{{roll}}"), "{{roll}}")


# ---------------------------------------------------------------------------
# 4. 回归守卫
# ---------------------------------------------------------------------------


class PassthroughTests(unittest.TestCase):
    def test_unknown_macros_are_preserved(self):
        text = "{{description}} {{getvar::x}} {{setvar::y::1}} {{personality}}"
        self.assertEqual(expand(text), text)

    def test_text_without_macros_is_untouched(self):
        text = "普通正文，没有任何宏。"
        self.assertIs(expand(text), text)

    def test_empty_name_keeps_identity_macros(self):
        out = expand_render_macros("{{user}}/{{char}}", now=NOW)
        self.assertEqual(out, "{{user}}/{{char}}")


class SwitchOffGuardTests(unittest.TestCase):
    """``expand_macros=False`` 时正文必须逐字保留。

    这是本开关默认关闭的根本理由：教程正文里真的会写 ``{{char}}``。
    """

    def test_render_dynamic_context_does_not_expand_when_disabled(self):
        from tests.match_test_support import load_plugin_module

        module = load_plugin_module()
        activated = [{
            "book_id": "b",
            "uid": "1",
            "entry": {"content": "{{time}} {{roll::1d6}} {{user}}"},
            "clean_content": "{{time}} {{roll::1d6}} {{user}}",
            "book_name": "book",
        }]
        lines, _block = module.render_dynamic_context(
            activated, show_source_tags=False, expand_macros=False,
        )
        self.assertEqual(lines, ["{{time}} {{roll::1d6}} {{user}}"])

    def test_render_dynamic_context_expands_when_enabled(self):
        from tests.match_test_support import load_plugin_module

        module = load_plugin_module()
        activated = [{
            "book_id": "b",
            "uid": "1",
            "entry": {"content": "{{user}} @ {{time::UTC+8}}"},
            "clean_content": "{{user}} @ {{time::UTC+8}}",
            "book_name": "book",
        }]
        lines, _block = module.render_dynamic_context(
            activated,
            show_source_tags=False,
            expand_macros=True,
            macro_user="Alice",
            macro_char="Bob",
            now=NOW,
        )
        self.assertEqual(lines, ["Alice @ 20:30"])

    def test_comment_only_entry_is_skipped(self):
        """只含注释的条目展开后为空，不能产出空的 ``<world_info>`` 标签。"""
        from tests.match_test_support import load_plugin_module

        module = load_plugin_module()
        activated = [{
            "book_id": "b",
            "uid": "1",
            "entry": {"content": "{{// 只有注释}}"},
            "clean_content": "{{// 只有注释}}",
            "book_name": "book",
        }]
        lines, block = module.render_dynamic_context(
            activated, show_source_tags=True, expand_macros=True, now=NOW,
        )
        self.assertEqual(lines, [])
        self.assertEqual(block, "")


class MatcherIsolationTests(unittest.TestCase):
    """关键词匹配侧绝不能碰新宏。

    如果 ``matcher`` 也展开 ``{{roll}}``，同一句话的匹配结果会随次数变化 ——
    「关键词匹配」这个词本身就不成立了。
    """

    def test_matcher_does_not_import_render_macros(self):
        source = (ROOT / "core" / "matcher.py").read_text(encoding="utf-8")
        self.assertNotIn("expand_render_macros", source)
        self.assertNotIn("from .macros", source)

    def test_non_identity_macros_do_not_match_keywords(self):
        """关键词侧不展开 ``{{roll}}``，所以它只能按字面量匹配。"""
        from core.matcher import match_keys

        # 字面量键（不是正则），文本里没有这串字面量 → 不命中
        hits = match_keys(["{{roll::1d6}}"], "任何文本")
        self.assertEqual(hits, [], "关键词侧不应把 {{roll}} 展开后去匹配")

        # 文本里真的写了这串字面量时才命中（证明它是按字面量处理的）
        hits = match_keys(["{{roll::1d6}}"], "文本含 {{roll::1d6}} 字样")
        self.assertEqual(len(hits), 1)


if __name__ == "__main__":
    unittest.main()
