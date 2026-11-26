"""`regex` 可选引擎兜底（变长 look-behind）的回归测试。

背景：酒馆用 JavaScript 正则，V8 允许**变长** look-behind：

    (?<!Deep\\s+Space\\s+)Citadel            ← \\s+ 长度不定
    (?<!(?:分子|灵能|生体灵能|相位))裂解炮      ← 2~4 字不等长

标准库 ``re`` 硬性要求固定宽度，这类关键词直接 ``re.error``，降级成字面量
匹配后基本永不命中。实测 ``Stellaris_System_V3.5_Information_Age`` 一书中
5345 个斜杠关键词有 **52 条（0.97%）** 是这样死掉的。

修法是**可选增强**：只在 ``re`` 编译失败时用第三方 ``regex`` 重试，能编译的
pattern 行为完全不变。项目 venv 没装 ``regex``，所以这里用替身引擎验证接线，
另有一组 ``skipUnless`` 用真实模块验证语义。
"""
from __future__ import annotations

import sys
import types
import unittest
from unittest import mock

from core import matcher

try:  # 真实模块只在装了的环境里跑语义用例
    import regex as _real_regex
except Exception:  # pragma: no cover - 取决于环境
    _real_regex = None


VARIABLE_LOOKBEHIND = r"(?<![A-Za-z0-9_])(?<!Deep\s+Space\s+)Citadel(?![A-Za-z0-9_])"
ALT_LOOKBEHIND = r"(?<!(?:撕裂者|火风暴|纳米))机关炮"


class _EngineHarness(unittest.TestCase):
    """把模块级的探测状态恢复原样，避免污染其他测试文件。"""

    def setUp(self):
        self.addCleanup(self._restore)
        self._saved = (
            matcher._REGEX_FALLBACK_ENGINE,
            matcher._REGEX_FALLBACK_PROBED,
            matcher._REGEX_FALLBACK_RESCUED,
        )
        self.addCleanup(matcher._compile_cached_regex.cache_clear)

    def _restore(self):
        (
            matcher._REGEX_FALLBACK_ENGINE,
            matcher._REGEX_FALLBACK_PROBED,
            matcher._REGEX_FALLBACK_RESCUED,
        ) = self._saved
        matcher._compile_cached_regex.cache_clear()

    def install_engine(self, engine):
        matcher._REGEX_FALLBACK_ENGINE = engine
        matcher._REGEX_FALLBACK_PROBED = True
        matcher._compile_cached_regex.cache_clear()

    def disable_engine(self):
        self.install_engine(None)


class NoFallbackBehaviourTests(_EngineHarness):
    """没有 ``regex`` 时必须与改动前**逐字一致**：报错 + 字面量降级。"""

    def test_variable_lookbehind_still_reports_error(self):
        self.disable_engine()
        compiled, error = matcher._compile_cached_regex(VARIABLE_LOOKBEHIND, 0)
        self.assertIsNone(compiled)
        self.assertIn("look-behind", error)

    def test_error_message_explains_the_js_gap_and_the_fix(self):
        """原来只说 ``look-behind requires fixed-width pattern``，用户根本不知道怎么改。"""
        self.disable_engine()
        _compiled, error = matcher._compile_cached_regex(VARIABLE_LOOKBEHIND, 0)
        self.assertIn("变长 look-behind", error)
        self.assertIn("JavaScript", error)
        self.assertIn("regex", error)

    def test_error_is_not_double_suffixed(self):
        """没装 regex 时不该出现「已用 regex 引擎重试仍失败」这种误导文案。"""
        self.disable_engine()
        _compiled, error = matcher._compile_cached_regex(VARIABLE_LOOKBEHIND, 0)
        self.assertNotIn("已用 regex 引擎重试", error)

    def test_ordinary_syntax_errors_do_not_mention_lookbehind(self):
        """普通语法错误不能挂「装 regex 就能修好」的提示。

        `/[abc/i` 是括号未闭合、`/(?P<1>x)/i` 是非法组名，两者与 look-behind
        毫无关系。把「该语法需要变长 look-behind…安装 regex 可自动支持」拼在
        后面会让用户以为装个模块就好了，实际是关键词本身写错了。
        """
        self.disable_engine()
        probes = {
            "[abc": "unterminated character set",
            "(": "unterminated subpattern",
            "*": "nothing to repeat",
            "(?P<1>x)": "bad character in group name",
        }
        for pattern, expected in probes.items():
            with self.subTest(pattern=pattern):
                compiled, error = matcher._compile_cached_regex(pattern, 0)
                self.assertIsNone(compiled)
                # 保留 re 的原始信息
                self.assertIn(expected, error)
                # 但不能被拼上 look-behind 的提示
                self.assertNotIn("变长 look-behind", error)
                self.assertNotIn("look-behind（", error)
                self.assertNotIn("模块后可自动支持", error)

    def test_lookbehind_suffix_is_gated_by_the_error_text(self):
        """后缀是否追加只取决于 primary error 是否提到 look-behind。"""
        self.assertTrue(
            matcher._is_variable_lookbehind_error("look-behind requires fixed-width pattern")
        )
        self.assertTrue(
            matcher._is_variable_lookbehind_error("LOOK-BEHIND REQUIRES FIXED-WIDTH")
        )
        # 早期/变体拼写
        self.assertTrue(
            matcher._is_variable_lookbehind_error("lookbehind requires fixed-width")
        )
        for unrelated in (
            "unterminated character set at position 0",
            "nothing to repeat at position 0",
            "bad character in group name '1' at position 4",
            "RecursionError: maximum recursion depth exceeded",
        ):
            with self.subTest(unrelated=unrelated):
                self.assertFalse(matcher._is_variable_lookbehind_error(unrelated))

    def test_ordinary_patterns_are_unaffected(self):
        self.disable_engine()
        for pattern in ("共鸣", r"(?<![A-Za-z0-9_])hp(?![A-Za-z0-9_])", r"a{1,3}b"):
            with self.subTest(pattern=pattern):
                compiled, error = matcher._compile_cached_regex(pattern, 0)
                self.assertIsNotNone(compiled, error)

    def test_len_limit_still_wins(self):
        """长度上限是第一道闸，先于任何引擎尝试。"""
        self.disable_engine()
        _compiled, error = matcher._compile_cached_regex(
            "a" * (matcher.MAX_REGEX_PATTERN_LEN + 1), 0
        )
        self.assertIn("长度超过", error)

    def test_engine_info_reports_unavailable(self):
        self.disable_engine()
        info = matcher.regex_engine_info()
        self.assertEqual(info["primary"], "re")
        self.assertIsNone(info["fallback"])
        self.assertFalse(info["fallback_available"])


class FallbackEngineWiringTests(_EngineHarness):
    """用替身引擎验证接线：只在 re 失败时重试、flags 透传、计数器累加。"""

    def _fake_engine(self):
        engine = types.SimpleNamespace()
        engine.calls = []
        engine.__version__ = "fake-1.0"

        class _Compiled:
            def __init__(self, pattern, flags):
                self.pattern = pattern
                self.flags = flags

            def search(self, text):
                # 只用来证明「返回的对象真的被拿去 search 了」
                return "Citadel" in text

        def compile_(pattern, flags=0):
            engine.calls.append((pattern, flags))
            return _Compiled(pattern, flags)

        engine.compile = compile_
        return engine

    def test_re_failure_falls_back_to_engine(self):
        engine = self._fake_engine()
        self.install_engine(engine)
        compiled, error = matcher._compile_cached_regex(VARIABLE_LOOKBEHIND, 0)
        self.assertIsNone(error)
        self.assertIsNotNone(compiled)
        self.assertEqual(len(engine.calls), 1)

    def test_re_success_never_touches_the_fallback(self):
        """能编译的 pattern 必须一条都不进兜底引擎，否则性能与语义都变。"""
        engine = self._fake_engine()
        self.install_engine(engine)
        for pattern in ("共鸣", r"a{1,3}b", r"(?<![A-Za-z0-9_])hp(?![A-Za-z0-9_])"):
            with self.subTest(pattern=pattern):
                matcher._compile_cached_regex(pattern, 0)
        self.assertEqual(engine.calls, [])

    def test_flags_are_translated_for_the_fallback_engine(self):
        """⚠ 核心契约：绝不复用 ``re`` 的整数位值给别的引擎。

        `re.ASCII == 256`，而 `regex.ASCII == 128` —— `regex` 把 256 分给了
        `V1`。直接透传不会报错，只会**静默丢掉 ASCII 语义**，所以必须按
        目标引擎的位值表重拼。I/M/S 两边恰好同值（2/8/16），但**不能靠巧合**。
        """
        import re as _re

        engine = self._fake_engine()
        # 故意声明与 re 不同的 ASCII 位，模拟真实 regex 的位值表
        engine.IGNORECASE = 2
        engine.ASCII = 128
        self.install_engine(engine)
        matcher._compile_cached_regex(VARIABLE_LOOKBEHIND, _re.IGNORECASE | _re.ASCII)
        sent = engine.calls[0][1]
        self.assertEqual(sent & 2, 2, "IGNORECASE 两边同值，应保留")
        self.assertEqual(sent & 128, 128, "目标引擎的 ASCII 位必须被置上")
        self.assertFalse(sent & 256, "绝不能把 re.ASCII(256) 原样透传给别的引擎")

    def test_translate_flags_is_identity_for_re(self):
        """`re` 是主引擎，必须原样返回，否则纯 re 路径的语义就被改了。"""
        import re as _re

        for flags in (0, _re.IGNORECASE, _re.IGNORECASE | _re.MULTILINE | _re.DOTALL, _re.ASCII):
            with self.subTest(flags=flags):
                self.assertEqual(matcher._translate_flags(_re, flags), flags)

    def test_rescue_counter_increases(self):
        engine = self._fake_engine()
        self.install_engine(engine)
        before = matcher.regex_engine_info()["rescued"]
        matcher._compile_cached_regex(VARIABLE_LOOKBEHIND, 0)
        self.assertEqual(matcher.regex_engine_info()["rescued"], before + 1)

    def test_rescued_pattern_is_cached(self):
        """救回的 pattern 也要进 LRU，否则每轮都重编译一遍。"""
        engine = self._fake_engine()
        self.install_engine(engine)
        matcher._compile_cached_regex(VARIABLE_LOOKBEHIND, 0)
        matcher._compile_cached_regex(VARIABLE_LOOKBEHIND, 0)
        self.assertEqual(len(engine.calls), 1)

    def test_broken_pattern_reports_both_engines(self):
        """两边都失败时文案要说明已经试过兜底引擎。"""

        class _NeverEngine:
            __version__ = "fake-broken"

            @staticmethod
            def compile(pattern, flags=0):
                raise RuntimeError("nope")

        self.install_engine(_NeverEngine())
        compiled, error = matcher._compile_cached_regex(VARIABLE_LOOKBEHIND, 0)
        self.assertIsNone(compiled)
        self.assertIn("已用 regex 引擎重试仍失败", error)

    def test_recovering_from_engine_exception_does_not_raise(self):
        """兜底引擎抛任何异常都只能降级为「编译失败」，不能冒到 Hook。

        文案应保留**主引擎**（``re``）的错误 —— 那才是用户需要知道的
        （pattern 本身哪里写错了）；兜底引擎的 ``MemoryError`` 是偶发环境
        问题，对用户没有指导意义，不应顶替掉主错误。
        """

        class _ExplodingEngine:
            __version__ = "fake-boom"

            @staticmethod
            def compile(pattern, flags=0):
                raise MemoryError("boom")

        self.install_engine(_ExplodingEngine())
        compiled, error = matcher._compile_cached_regex(VARIABLE_LOOKBEHIND, 0)
        self.assertIsNone(compiled)
        # 不能抛出去
        self.assertIsInstance(error, str)
        # 主错误保留（这才是用户能行动的线索）
        self.assertIn("look-behind", error)
        # 并且说明已经试过兜底引擎，避免用户以为插件没尝试
        self.assertIn("已用 regex 引擎重试仍失败", error)
        # 兜底的实现细节不应污染用户可见文案
        self.assertNotIn("MemoryError", error)

    def test_engine_info_exposes_version(self):
        self.install_engine(self._fake_engine())
        info = matcher.regex_engine_info()
        self.assertEqual(info["primary"], "re")
        self.assertEqual(info["fallback"], "regex")
        self.assertTrue(info["fallback_available"])
        self.assertEqual(info["fallback_version"], "fake-1.0")

    def test_cache_info_includes_engine_block(self):
        self.install_engine(self._fake_engine())
        self.assertIn("engine", matcher.regex_cache_info())


class MatchingIntegrationTests(_EngineHarness):
    """走完整匹配链：救回后必须真的能命中，且不再产生 invalid_regex 警告。"""

    def _fake_engine(self):
        import re as _re

        engine = types.SimpleNamespace()
        engine.__version__ = "fake-2.0"
        engine.calls = []

        def compile_(pattern, flags=0):
            engine.calls.append((pattern, flags))
            return _re.compile("Citadel", flags & ~_re.IGNORECASE)

        engine.compile = compile_
        return engine

    def test_rescued_keyword_matches_end_to_end(self):
        self.install_engine(self._fake_engine())
        self.assertTrue(
            matcher._matches_one(f"/{VARIABLE_LOOKBEHIND}/i", "我们造了 Citadel", False, True)
        )

    def test_no_invalid_regex_warning_when_rescued(self):
        """警告只应出现在真正救不回来的时候。"""
        self.install_engine(self._fake_engine())
        seen: list[tuple[str, str]] = []
        matcher._matches_one(
            f"/{VARIABLE_LOOKBEHIND}/i", "Citadel", False, True,
            on_invalid=lambda k, e: seen.append((k, e)),
        )
        self.assertEqual(seen, [])

    def test_warning_still_fires_without_engine(self):
        self.disable_engine()
        seen: list[tuple[str, str]] = []
        matcher._matches_one(
            f"/{VARIABLE_LOOKBEHIND}/i", "Citadel", False, True,
            on_invalid=lambda k, e: seen.append((k, e)),
        )
        self.assertEqual(len(seen), 1, seen)

    def test_scan_worldbooks_warnings_drop_when_engine_available(self):
        book = {
            "id": "b1", "name": "b1", "enabled": True, "format": "st",
            "entries": [{"uid": "1", "data": {"key": [f"/{VARIABLE_LOOKBEHIND}/i"],
                                              "content": "设定"}}],
        }
        self.disable_engine()
        w1: list[dict] = []
        matcher.scan_worldbooks([book], "Citadel", scan_depth=3, warnings=w1)
        self.assertEqual(len(w1), 1)

        self.install_engine(self._fake_engine())
        w2: list[dict] = []
        result = matcher.scan_worldbooks([book], "Citadel", scan_depth=3, warnings=w2)
        self.assertEqual(w2, [])
        self.assertEqual(len(result["activated"]), 1)


@unittest.skipUnless(_real_regex is not None, "当前环境未安装 regex 模块")
class RealRegexEngineTests(_EngineHarness):
    """装了真实 ``regex`` 时的语义验证（含否定后顾是否真的生效）。"""

    def setUp(self):
        super().setUp()
        self.install_engine(_real_regex)

    def test_variable_lookbehind_compiles(self):
        compiled, error = matcher._compile_cached_regex(VARIABLE_LOOKBEHIND, 0)
        self.assertIsNotNone(compiled, error)

    def test_negative_lookbehind_actually_excludes(self):
        compiled, _ = matcher._compile_cached_regex(VARIABLE_LOOKBEHIND, 0)
        self.assertTrue(compiled.search("Citadel"))
        self.assertFalse(compiled.search("Deep Space Citadel"))
        self.assertFalse(compiled.search("Deep  Space  Citadel"))
        self.assertFalse(compiled.search("xCitadel"))

    def test_alternation_lookbehind_excludes_all_alternatives(self):
        compiled, error = matcher._compile_cached_regex(ALT_LOOKBEHIND, 0)
        self.assertIsNotNone(compiled, error)
        self.assertTrue(compiled.search("机关炮"))
        for prefix in ("纳米", "撕裂者", "火风暴"):
            with self.subTest(prefix=prefix):
                self.assertFalse(compiled.search(prefix + "机关炮"))

    def test_re_compilable_patterns_keep_identical_results(self):
        """普通 pattern 换引擎后**结果必须逐字一致**（位置 + 内容）。

        不能用 `isinstance(compiled, re.Pattern)` 判定：主引擎是 ``regex``，
        返回的自然是 ``regex.Pattern``。正确的不变量是「匹配结果相同」。
        """
        import re as _re

        samples = [
            (r"共鸣", "共鸣100% 与 共鸣回响"),
            (r"(?<![A-Za-z0-9_])hp(?![A-Za-z0-9_])", "hp 100 hp"),
            (r"a{1,3}b", "aaab ab"),
            (r"^第[一二三]章", "第一章\n第二章"),
        ]
        for pattern, text in samples:
            with self.subTest(pattern=pattern):
                compiled, err = matcher._compile_cached_regex(pattern, _re.IGNORECASE)
                self.assertIsNotNone(compiled, err)
                expected = _re.compile(pattern, _re.IGNORECASE).search(text)
                got = compiled.search(text)
                self.assertEqual(
                    (expected and (expected.start(), expected.end(), expected.group(0))),
                    (got and (got.start(), got.end(), got.group(0))),
                    f"{pattern} 在新旧引擎下结果不同",
                )

    def test_ascii_flag_semantics_survive_the_engine_switch(self):
        """ASCII 位值不一致的直接回归：翻译错了会在这里暴露。

        ``re.ASCII == 256`` 而 ``regex.ASCII == 128``，而 256 在 ``regex`` 里是
        ``V1``。若把 re 的整数直接透传，ASCII 语义会**静默丢失**，
        ``\\w`` 就会开始吃中文。
        """
        import re as _re

        compiled, err = matcher._compile_cached_regex(r"\w+", _re.ASCII)
        self.assertIsNotNone(compiled, err)
        self.assertEqual(
            compiled.findall("中文abc"),
            ["abc"],
            "ASCII 语义丢失（位值未能正确翻译）",
        )
        # 对照：不加 ASCII 时应当吃中文
        plain, err2 = matcher._compile_cached_regex(r"\w+", 0)
        self.assertIsNotNone(plain, err2)
        self.assertEqual(plain.findall("中文abc"), ["中文abc"])


class SourceWiringTests(unittest.TestCase):
    """没有 ``regex`` 的环境也要能锁住接线，防止哪天被简化掉。"""

    @classmethod
    def setUpClass(cls):
        from pathlib import Path

        cls.source = (
            Path(__file__).resolve().parents[1] / "core" / "matcher.py"
        ).read_text(encoding="utf-8")

    def test_engine_probe_is_lazy(self):
        """不能模块级 ``import regex`` —— 没有它的环境会直接 ImportError。"""
        self.assertNotIn("\nimport regex", self.source)
        self.assertIn("_get_regex_fallback_engine()", self.source)

    def test_primary_runs_before_the_secondary(self):
        """顺序敏感：``re.compile`` 必须在 try 里先跑，兜底在 except 之后。"""
        body = self.source[self.source.index("def _compile_regex_impl"):]
        body = body[: body.index("def regex_engine_info")]
        self.assertLess(body.index("primary.compile("), body.index("secondary.compile("))
        self.assertGreater(body.index("secondary.compile("), body.index("except _compile_error_types"))

    def test_engine_priority_is_re_first(self):
        """锁死排序：``re`` 优先。（换成 ``regex`` 优先实测是净亏，
        详见 ``core/matcher.py`` 模块顶部三条实测理由。）"""
        body = self.source[self.source.index("def _get_primary_engines"):]
        body = body[: body.index("def _engine_name")]
        self.assertIn("return re, _get_regex_fallback_engine()", body)

    def test_primary_except_clause_uses_the_engine_aware_helper(self):
        """主引擎的 ``except`` 不能简化成 ``except re.error``。

        当前主引擎恒为 ``re``，两者行为相同 —— 但 ``except re.error`` 有个
        隐性陷阱：万一将来有人重排优先级（例如换成 ``regex`` 优先），
        ``regex.error`` **不是** ``re.error`` 的子类，编译错误就会漏捕、
        冒到 Hook 变成 500。保留 helper 让这种重排不会静默失效。
        """
        body = self.source[self.source.index("def _compile_regex_impl"):]
        body = body[: body.index("def regex_engine_info")]
        self.assertIn("except _compile_error_types(primary) as exc:", body)
        self.assertNotIn("except re.error as exc:", body)

    def test_every_engine_compile_goes_through_flag_translation(self):
        """两个引擎的 ``compile`` 都必须经 ``_translate_flags``。

        这是 flags 位值安全的唯一保证点 —— 任何一处直传 ``flags``
        都会让 ``re.ASCII(256)`` 在 ``regex`` 里被当成 ``V1``。
        """
        body = self.source[self.source.index("def _compile_regex_impl"):]
        body = body[: body.index("def regex_engine_info")]
        self.assertEqual(body.count(".compile(pattern, _translate_flags("), 2)
        self.assertNotIn(".compile(pattern, flags)", body)

    def test_probe_swallows_import_errors(self):
        self.assertIn("except Exception:", self.source)

    def test_registry_misses_are_not_double_counted(self):
        """计数器只能加在真正救回的分支里。"""
        body = self.source[self.source.index("def _compile_regex_impl"):]
        body = body[: body.index("def regex_engine_info")]
        self.assertEqual(body.count("_REGEX_FALLBACK_RESCUED += 1"), 1)


if __name__ == "__main__":
    unittest.main()
