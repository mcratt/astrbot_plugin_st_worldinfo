"""宏展开的输入健壮性回归（v0.6.1 审计批次）。

覆盖四项：

1. **Unicode 数字不得让展开抛异常**：``"²".isdigit()`` 为 True，但
   ``int("²")`` 抛 ``ValueError``。``expand_render_macros`` 在 LLM Hook 关键
   路径上，一旦抛出就会让**整轮注入归零**（外层兜底打成「已跳过本轮注入」），
   所以坏输入必须降级为「原样保留宏」。这与 ``core/parser.py`` 里 F-6 是同一个坑。
2. **``{{random}}`` 旧逗号语法嵌套 ``::`` 宏**：不能因为内层的 ``::`` 就误判成
   双冒号写法，把整串当成唯一候选项（实测曾直接输出 ``"1,固定"``）。
3. **带前导空格的宏名**：``{{ time }}`` / ``{{ roll::1d6 }}`` 必须与
   ``{{trim}}`` / ``{{// 注释}}`` 口径一致地生效。
4. **设置说明文案卫生**：不得有前导空行（``white-space: pre-line`` 下顶部多
   一行空白），也不得出现裸露的 Markdown ``**``（说明行走 ``esc()`` 纯文本）。
"""
from __future__ import annotations

import json
import random
import re
import unittest
from datetime import datetime, timezone
from pathlib import Path

from core.macros import (
    _parse_repeat_count,
    _split_choices,
    _split_name_arg,
    eval_dice_expression,
    expand_render_macros,
)

ROOT = Path(__file__).resolve().parents[1]
I18N = ROOT / "views" / "worldinfo" / "i18n.js"
SCHEMA = ROOT / "_conf_schema.json"

NOW = datetime(2026, 12, 1, 12, 30, 5, tzinfo=timezone.utc)

D1_TO_D6 = {"1", "2", "3", "4", "5", "6"}


def expand(text: str, **kwargs) -> str:
    kwargs.setdefault("user_name", "Alice")
    kwargs.setdefault("char_name", "Bob")
    kwargs.setdefault("now", NOW)
    return expand_render_macros(text, **kwargs)


# ---------------------------------------------------------------------------
# 1. Unicode 数字：永不抛异常
# ---------------------------------------------------------------------------


class UnicodeDigitSafetyTests(unittest.TestCase):
    """``isdigit()`` 为 True 不代表 ``int()`` 能解析 —— 必须判 ``isascii()``。"""

    def test_isdigit_alone_would_raise(self):
        # 前提校验：这正是坑本身，若哪天变了说明 Python 语义改了，测试需重看。
        self.assertTrue("²".isdigit())
        self.assertFalse("²".isascii())
        with self.assertRaises(ValueError):
            int("²")

    def test_repeat_count_rejects_unicode_digit(self):
        self.assertIsNone(_parse_repeat_count("²"))
        self.assertIsNone(_parse_repeat_count("³"))

    def test_dice_expression_rejects_unicode_digit(self):
        # 纯修正值项（``body.isdigit()`` 分支）与骰子项（``\\d``）两条路径都不能崩。
        self.assertIsNone(eval_dice_expression("²"))
        self.assertIsNone(eval_dice_expression("2d²"))
        self.assertIsNone(eval_dice_expression("²d6"))

    def test_expand_does_not_raise_on_superscript(self):
        # 宏无法求值 → 原样保留，绝不抛异常。
        for text in ("{{roll::²}}", "{{newline::²}}", "{{space::³}}", "{{time::UTC+²}}"):
            with self.subTest(text=text):
                self.assertEqual(expand(text), text)

    def test_expand_does_not_raise_on_fullwidth_digit(self):
        # 刻意收紧：只认 ASCII 十进制，与 UID 判定（``main.py`` R1-11）同口径。
        for text in ("{{newline::１}}", "{{roll::2d６}}"):
            with self.subTest(text=text):
                self.assertEqual(expand(text), text)

    def test_ascii_digits_still_work(self):
        self.assertEqual(_parse_repeat_count("3"), 3)
        self.assertEqual(expand("{{newline::2}}"), "\n\n")
        self.assertIn(expand("{{roll::2d6}}", rng=random.Random(0)), {str(n) for n in range(2, 13)})


# ---------------------------------------------------------------------------
# 2. {{random}} 候选切分
# ---------------------------------------------------------------------------


class SplitChoicesTests(unittest.TestCase):
    """候选切分必须真正按顶层切，不能凭 ``"::" in body`` 猜写法。"""

    def test_old_comma_syntax_with_nested_double_colon_macro(self):
        # 修复前：命中外层 arg 里内层宏的 ``::``，整串塌成 1 个候选项。
        self.assertEqual(
            _split_choices("{{roll::1d6}},固定"),
            ["{{roll::1d6}}", "固定"],
        )

    def test_plain_comma_syntax(self):
        self.assertEqual(_split_choices("a,b"), ["a", "b"])

    def test_double_colon_syntax(self):
        self.assertEqual(_split_choices("a::b"), ["a", "b"])

    def test_double_colon_takes_precedence_over_comma(self):
        # ST 标准写法里逗号是普通字符。
        self.assertEqual(_split_choices("a::b,c"), ["a", "b,c"])

    def test_comma_inside_nested_macro_is_not_a_separator(self):
        self.assertEqual(
            _split_choices("{{random::a,b}},c"),
            ["{{random::a,b}}", "c"],
        )

    def test_escaped_comma_is_a_literal(self):
        self.assertEqual(_split_choices(r"a\,b,c"), ["a,b", "c"])

    def test_random_actually_draws_between_dice_and_literal(self):
        outs = {
            expand("{{random:{{roll::1d6}},固定}}", rng=random.Random(seed))
            for seed in range(40)
        }
        # 修复前恒定输出 ``"N,固定"``（未抽签，且骰子文本原样漏进 prompt）。
        self.assertLessEqual(outs, D1_TO_D6 | {"固定"}, outs)
        self.assertGreater(len(outs), 1, f"从未真正抽签：{outs}")
        for out in outs:
            self.assertNotIn("{{", out)


# ---------------------------------------------------------------------------
# 3. 宏名前导空格
# ---------------------------------------------------------------------------


class MacroNameWhitespaceTests(unittest.TestCase):
    """``{{ time }}`` 这类写法不能被当成「不认识的宏」。"""

    def test_split_name_arg_strips_leading_whitespace(self):
        self.assertEqual(_split_name_arg(" roll::1d6 ")[0], "roll")
        self.assertEqual(_split_name_arg(" time "), ("time", None))

    def test_leading_space_time(self):
        self.assertEqual(expand("{{ time }}"), "12:30")

    def test_leading_space_roll(self):
        self.assertIn(expand("{{ roll::1d6 }}"), D1_TO_D6)

    def test_leading_space_newline(self):
        self.assertEqual(expand("{{ newline::2 }}"), "\n\n")

    def test_trailing_space_before_close_still_works(self):
        self.assertIn(expand("{{roll::1d6 }}"), D1_TO_D6)

    def test_whitespace_separator_still_supported(self):
        self.assertIn(expand("{{roll 1d6}}"), D1_TO_D6)


# ---------------------------------------------------------------------------
# 4. 说明文案卫生
# ---------------------------------------------------------------------------

_I18N_PAIR_RE = re.compile(r'"([\w.]+)"\s*:\s*"((?:[^"\\]|\\.)*)"')


def _i18n_blocks() -> dict[str, dict[str, str]]:
    """把 ``i18n.js`` 拆成 ``{语言: {键: 值}}``（值里的转义保持原样）。"""
    src = I18N.read_text(encoding="utf-8")
    # 只认语言块（``zh: {`` / ``en: {``）：缩进量会变，不能写死两个空格。
    starts = [(m.group(1), m.start()) for m in re.finditer(r"^\s*(zh|en)\s*:\s*\{", src, re.M)]
    blocks: dict[str, dict[str, str]] = {}
    for index, (lang, start) in enumerate(starts):
        end = starts[index + 1][1] if index + 1 < len(starts) else len(src)
        blocks[lang] = dict(_I18N_PAIR_RE.findall(src[start:end]))
    return blocks


class HintTextHygieneTests(unittest.TestCase):
    """说明行是 ``esc()`` 纯文本 + ``white-space: pre-line``。"""

    def test_all_languages_present(self):
        self.assertEqual(set(_i18n_blocks()), {"zh", "en"})

    def test_no_i18n_value_starts_with_blank_line(self):
        for lang, table in _i18n_blocks().items():
            offenders = [key for key, value in table.items() if value.startswith("\\n")]
            with self.subTest(lang=lang):
                self.assertEqual(offenders, [], f"{lang} 以下文案以换行开头（顶部多一空行）：{offenders}")

    def test_no_markdown_bold_in_i18n(self):
        for lang, table in _i18n_blocks().items():
            offenders = [key for key, value in table.items() if "**" in value]
            with self.subTest(lang=lang):
                self.assertEqual(offenders, [], f"{lang} 以下文案含裸露星号（不会被解析成加粗）：{offenders}")

    def test_no_markdown_bold_in_schema(self):
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        offenders = [
            key for key, meta in schema.items()
            if isinstance(meta, dict)
            and ("**" in str(meta.get("hint") or "") or "**" in str(meta.get("description") or ""))
        ]
        self.assertEqual(offenders, [], f"这些 schema 条目含裸露星号：{offenders}")

    def test_no_schema_hint_starts_with_blank_line(self):
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        offenders = [
            key for key, meta in schema.items()
            if isinstance(meta, dict) and str(meta.get("hint") or "").startswith("\n")
        ]
        self.assertEqual(offenders, [], f"这些 schema hint 以换行开头：{offenders}")


if __name__ == "__main__":
    unittest.main()
