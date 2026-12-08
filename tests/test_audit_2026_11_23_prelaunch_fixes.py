"""本轮（v0.4.2 上线前终审）的回归测试。

覆盖：P2-1（三层数值配置口径）/ P2-2（非 Mapping 入参）/ L-1（顶层 position 为
null 或空串）/ L-2（前后端启停判据同构）/ L-3（import 体积解析）/ L-4（旧全量
分支排序）/ L-5（无 BOM）/ C-1（死代码已清）/ 匹配测试面板越界兜底。

放在独立文件而不是拆进各模块测试，理由：这些条目都来自同一份审核报告，
一起归档时便于对照；且 P2-1 同时涉及 storage + main 两层，拆开反而看不出
「三层口径必须一致」这条不变量。0.4.3 归并测试时会按模块分散。
"""
from __future__ import annotations

import ast
import asyncio
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path

from core import matcher
from core.parser import (
    entry_disabled,
    entry_enabled_authority,
    merge_edited_entry,
    normalize_entry,
    numeric_position,
)
from core.storage import WorldInfoStore

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# P2-1 · 四个数值配置：越下界回退默认，越上界截断
# ---------------------------------------------------------------------------


class NumericSettingsClampTests(unittest.TestCase):
    """``max(下界, ...)`` 会把手误的负数静默升级成**另一个合法但语义完全不同**的值。

    最危险的是 ``scan_depth: -2 → 0``：``0`` 的语义是「关闭聊天扫描」，表现
    为关键词条目全都不触发，而配置页上写着 3。``max_recursion_steps: -3 → 0``
    则是「不限递归，硬上限 21 轮」。

    AstrBot 原生配置页的数字框没有 ``min`` 约束
    （``astrbot_config.check_config_integrity()`` 只看缺键 / None / 类型），
    所以用户能直接输负数，``_normalize_settings()`` 是唯一的拦截点。
    """

    DEFAULTS = {
        "scan_depth": 3,
        "max_recursion_steps": 5,
        "budget_chars": 24000,
        "max_import_mb": 100,
    }

    def _store(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return WorldInfoStore(Path(directory.name) / "worldinfo")

    def test_negative_values_fall_back_to_defaults(self):
        store = self._store()
        saved = store.save_settings({
            "scan_depth": -2,
            "max_recursion_steps": -1,
            "budget_chars": -10,
            "max_import_mb": -5,
        })
        for key, expected in self.DEFAULTS.items():
            with self.subTest(key=key, expected=expected):
                self.assertEqual(saved[key], expected)

    def test_zero_keeps_its_meaning(self):
        """显式 0 是合法语义，不能被当成脏值回退。"""
        store = self._store()
        saved = store.save_settings({
            "scan_depth": 0,           # 关闭聊天扫描
            "max_recursion_steps": 0,  # 不限递归（硬上限 21 轮）
            "budget_chars": 0,         # 不限预算
        })
        self.assertEqual(saved["scan_depth"], 0)
        self.assertEqual(saved["max_recursion_steps"], 0)
        self.assertEqual(saved["budget_chars"], 0)
        # max_import_mb 的下界是 1，0 MB 无法导入任何文件 → 回退默认
        self.assertEqual(store.save_settings({"max_import_mb": 0})["max_import_mb"], 100)

    def test_values_above_ceiling_are_truncated(self):
        store = self._store()
        saved = store.save_settings({
            "scan_depth": 5000,
            "max_recursion_steps": 99,
            "budget_chars": 99_999_999,
            "max_import_mb": 99999,
        })
        self.assertEqual(saved["scan_depth"], 100)
        self.assertEqual(saved["max_recursion_steps"], 20)
        self.assertEqual(saved["budget_chars"], 1_000_000)
        self.assertEqual(saved["max_import_mb"], 1024)

    def test_storage_and_matcher_agree_on_negative(self):
        """storage 与 matcher 必须同口径，否则「存进去的值」和「实际用的值」不同。"""
        store = self._store()
        for raw in (-1, -3, -10):
            with self.subTest(raw=raw):
                self.assertEqual(
                    store.save_settings({"max_recursion_steps": raw})["max_recursion_steps"],
                    matcher.normalize_recursion_steps(raw),
                )

    def test_dirty_types_still_fall_back(self):
        store = self._store()
        for bad in (None, "abc", [], {}, float("nan")):
            with self.subTest(bad=bad):
                saved = store.save_settings({"scan_depth": bad})
                self.assertEqual(saved["scan_depth"], 3)


class SettingsApiRejectionTests(unittest.TestCase):
    """WebUI 保存接口必须**明确拒绝**越界值，而不是静默回退。

    ``_normalize_settings()`` 的回退是给「手改 settings.json / AstrBot 原生
    配置页」兜底的；WebUI 走 API 时如果也走静默回退，用户会看到 200 保存成功
    却读回另一个值，只会以为「保存没生效」。

    注意：成功路径返回 ``{"settings": ...}``（**没有** ``status`` 键），所以
    断言一律用 ``result.get("status")``；裸 ``result["status"]`` 在修复未落地
    时会抛 KeyError 而不是给出可读的失败信息。
    """

    @classmethod
    def setUpClass(cls):
        from tests.match_test_support import load_plugin_module

        cls.module = load_plugin_module()

    def setUp(self):
        from tests.match_test_support import FakeRequest, make_logger

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.plugin = object.__new__(self.module.Main)
        self.plugin.store = self.module.WorldInfoStore(
            Path(self._tmp.name) / "worldinfo", logger=make_logger()
        )
        self.plugin.logger = make_logger()
        self.plugin.config = None
        self._fake_request = FakeRequest

    def _post(self, payload):
        self.module.request = self._fake_request(payload)
        return asyncio.run(self.plugin.api_settings_save())

    def test_out_of_range_numeric_values_are_rejected(self):
        for key, bad in (
            ("scan_depth", -2),
            ("max_recursion_steps", -1),
            ("budget_chars", -10),
            ("max_import_mb", 0),
        ):
            with self.subTest(key=key, bad=bad):
                result = self._post({key: bad})
                self.assertEqual(
                    result.get("status"), 400,
                    f"{key}={bad} 未被拦截，返回 {result}",
                )

    def test_valid_values_still_saved(self):
        result = self._post({"scan_depth": 5, "max_recursion_steps": 3,
                             "budget_chars": 0, "max_import_mb": 1})
        self.assertNotIn("status", result, f"合法值被拒：{result}")
        self.assertEqual(result["settings"]["scan_depth"], 5)
        self.assertEqual(result["settings"]["max_recursion_steps"], 3)
        self.assertEqual(result["settings"]["budget_chars"], 0)
        self.assertEqual(result["settings"]["max_import_mb"], 1)

    def test_non_integer_still_rejected(self):
        for bad in ("3", 3.5, True):
            with self.subTest(bad=bad):
                result = self._post({"scan_depth": bad})
                self.assertEqual(result.get("status"), 400)


# ---------------------------------------------------------------------------
# P2-2 · entry_matches() 对非 Mapping 入参
# ---------------------------------------------------------------------------


class EntryMatchesDirtyInputTests(unittest.TestCase):
    """A-2 让 `normalize_entry()` 容忍脏入参，但 `entry_matches()` 随后仍裸调
    `entry_raw.get(...)`，于是同一个入参在两层得到不同待遇（P2-2）。"""

    def test_non_mapping_inputs_do_not_raise(self):
        for bad in (None, "not-a-dict", 123, ["list"], b"bytes", 1.5):
            with self.subTest(bad=bad):
                matched, score, hits = matcher.entry_matches(bad, "hello")
                self.assertFalse(matched)
                self.assertEqual(score, 0)
                self.assertEqual(hits, [])

    def test_normal_dict_still_matches(self):
        entry = {"uid": 1, "key": ["hello"], "content": "x"}
        self.assertTrue(matcher.entry_matches(entry, "hello")[0])

    def test_sticky_flag_still_honoured_from_raw_mapping(self):
        """加 Mapping 守卫不能把 sticky 强制的语义一起挡住。"""
        entry = {"uid": 1, "key": ["nomatch"], "content": "x",
                 "_worldinfo_sticky_forced": True}
        self.assertTrue(matcher.entry_matches(entry, "完全无关")[0])


# ---------------------------------------------------------------------------
# L-1 · 顶层 position 为 null / 空串
# ---------------------------------------------------------------------------


class TopLevelPositionNullTests(unittest.TestCase):
    """`aliases` 循环里 `if canonical in result: continue` 会放过显式的 None，
    `setdefault` 又因键已存在而不生效，于是 `normalize_entry()` 吐出非法值。

    刻意**只**处理 None 与空串，不扩大成 `numeric_position() is None`：
    `merge_edited_entry()` 承诺保留无法解析的字符串让编辑器回显，
    `_field_is_default()` 靠这些脏值报「position 不生效」。
    """

    def test_null_and_empty_become_defaults(self):
        for raw in (None, ""):
            with self.subTest(raw=raw):
                v2 = normalize_entry({"keys": ["a"], "position": raw},
                                     character_book=True)
                self.assertEqual(v2["position"], "after_char")
                st = normalize_entry({"key": ["a"], "position": raw},
                                     character_book=False)
                self.assertEqual(st["position"], 0)

    def test_null_extension_plus_null_top_level(self):
        norm = normalize_entry(
            {"keys": ["a"], "position": None, "extensions": {"position": None}},
            character_book=True,
        )
        self.assertEqual(norm["position"], "after_char")

    def test_garbage_string_is_preserved_on_purpose(self):
        """反例保护：不能把无法解析的值也改写成默认，否则编辑器无法回显。"""
        norm = normalize_entry({"keys": ["a"], "position": "garbage"},
                               character_book=True)
        self.assertEqual(norm["position"], "garbage")

        merged = merge_edited_entry({"id": 1, "keys": ["a"]},
                                    {"position": "garbage"}, True)
        self.assertEqual(merged["extensions"]["position"], "garbage")

    def test_bool_values_are_not_rewritten(self):
        """`False`/`True` 是脏值但不是 None/空串，保持原样让 L-9 的检测生效。"""
        for raw in (True, False):
            with self.subTest(raw=raw):
                norm = normalize_entry({"keys": ["a"], "position": raw},
                                       character_book=True)
                self.assertIs(norm["position"], raw)

    def test_zero_is_not_rewritten(self):
        """`0 in (None, "")` 是 False，普通 ST 的 before_char 不会被误改。"""
        norm = normalize_entry({"key": ["a"], "position": 0}, character_book=False)
        self.assertEqual(norm["position"], 0)


# ---------------------------------------------------------------------------
# L-2 · 前后端启停判据同构
# ---------------------------------------------------------------------------


def _js() -> str:
    return (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")


def _js_function(source: str, name: str) -> str:
    """按大括号配对提取 JS 函数体（不依赖「下一个函数名」做切分）。"""
    marker = f"function {name}("
    start = source.index(marker)
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    raise AssertionError(f"{name} 花括号未配对")


class EntryDisabledParityTests(unittest.TestCase):
    """`entry_disabled()` 与 `entry_enabled_authority()` 在矛盾条目上给出相反答案。

    前端必须跟**运行时**那个，否则「条目表显示禁用、实际却在注入」。
    保存一次后 `merge_edited_entry()` 会清掉冗余 `disable` 使三方统一，
    所以这条只影响导入后未编辑的条目 —— 定级低危。
    """

    def test_helper_exists_and_is_used_everywhere(self):
        js = _js()
        body = _js_function(js, "entryIsDisabled")
        self.assertIn('if ("disable" in e) return !!e.disable;', body)
        self.assertIn("return e.enabled === false;", body)
        # 5 处调用点 + 1 处定义
        self.assertEqual(js.count("entryIsDisabled"), 6)

    def test_helper_does_not_skip_null_disable(self):
        """`disable: null` 必须算「存在」，否则与后端 `bool(None)` 相反。"""
        body = _js_function(_js(), "entryIsDisabled")
        self.assertNotIn("!== null", body)
        self.assertNotIn("!== undefined", body)

    def test_no_legacy_inline_criterion_left(self):
        """旧的 `x.disable || x.enabled === false` 必须全部改成助手调用。"""
        code = "\n".join(
            line for line in _js().splitlines()
            if not line.strip().startswith("//")
        )
        leftovers = [
            line.strip() for line in code.splitlines()
            if re.search(r"\.disable \|\| \w+\.enabled === false", line)
        ]
        self.assertEqual(leftovers, [], f"仍在用旧判据：{leftovers}")

    def test_backend_agrees_on_the_contradictory_entry(self):
        """把手写规则与后端逐字对齐验证一遍（含 null 分支）。"""
        # JS: if ("disable" in e) return !!e.disable; return e.enabled === false;
        def frontend(e):
            if not isinstance(e, dict):
                return False
            if "disable" in e:
                return bool(e["disable"])
            return e.get("enabled") is False

        cases = [
            {"keys": ["k"], "disable": False, "enabled": False},
            {"keys": ["k"], "disable": True, "enabled": True},
            {"keys": ["k"], "disable": None, "enabled": False},
            {"keys": ["k"], "enable": None},
            {"keys": ["k"], "disable": "", "enabled": False},
            {"keys": ["k"], "disable": 0, "enabled": False},
            {"keys": ["k"], "enabled": False},
            {"keys": ["k"], "enabled": True},
        ]
        for data in cases:
            with self.subTest(data=data):
                self.assertEqual(
                    frontend(data), entry_disabled(data, True),
                    f"前端与 entry_disabled 不一致：{data}",
                )

    def test_authority_still_differs_for_the_contradictory_entry(self):
        """记录口径取舍：UI 跟运行时，不跟导出态。"""
        data = {"keys": ["k"], "disable": False, "enabled": False}
        self.assertIs(entry_disabled(data, True), False)
        self.assertIs(entry_enabled_authority(data, True), True)


# ---------------------------------------------------------------------------
# 匹配测试面板：越界输入兜底
# ---------------------------------------------------------------------------


class MatchTestOverrideBoundsTests(unittest.TestCase):
    """面板的数值框原先没有 min/max，`Number(value) || 0` 会把 `-3` 原样送出，
    后端 `merge_test_overrides()` 再夹成 `0` —— 而 `0` 是「不限递归 21 轮」。
    修复后 storage 改回退默认 `5`，若面板仍夹成 `0`，面板就不再模拟真实行为。
    """

    def test_mt_overrides_declare_bounds(self):
        js = _js()
        for key, lo, hi in (("scan_depth", 0, 100),
                            ("max_recursion_steps", 0, 20),
                            ("budget_chars", 0, 1000000)):
            pattern = rf'key: "{key}".*?min: {lo}, max: {hi}, fallback:'
            with self.subTest(key=key):
                self.assertRegex(js, pattern)

    def test_render_passes_bounds_to_input(self):
        body = _js_function(_js(), "renderMtOverrides")
        self.assertIn("min=", body)
        self.assertIn("max=", body)
        self.assertIn("step=\"1\"", body)

    def test_change_handler_clamps_to_fallback(self):
        js = _js()
        start = js.index('$("#mtOverrides").addEventListener("change"')
        body = js[start:start + 1800]
        self.assertIn("spec.fallback", body, "越界必须回退 fallback，而不是夹到 min")
        self.assertIn("Math.trunc", body, "小数必须截断成整数")
        # 正在输入（清空 / 只敲负号）不能回写，否则 max_recursion_steps 的 0
        # 会静默变成「不限递归」
        self.assertIn('raw === "" || raw === "-"', body)

    def test_empty_input_restores_displayed_value(self):
        """清空后失焦必须回显当前生效值。

        `change` 在失焦时也会触发。早退分支如果只 `return`，框会停在空白而
        `matchTest.overrides` 仍是上一次的有效值 —— 用户会以为「覆盖项被清掉了」，
        实际下一轮测试仍按旧值跑。取值链必须与 `renderMtOverrides()` 一致：
        override → `mtOverrideSeed()`（当前设置）→ fallback。
        """
        js = _js()
        start = js.index('$("#mtOverrides").addEventListener("change"')
        body = js[start:start + 1800]
        early = body[body.index('raw === ""'):body.index("const parsed = Number(raw);")]
        self.assertIn("mtOverrideSeed(spec)", early, "回显应复用 mtOverrideSeed")
        self.assertIn("e.target.value = String(", early)
        # 渲染时的取值链必须与回显一致，否则两处会显示不同的数字
        render = _js_function(js, "renderMtOverrides")
        self.assertIn("matchTest.overrides[spec.key] ?? current ?? spec.fallback", render)

    def test_backend_contract_is_untouched(self):
        """`merge_test_overrides()` 的 `-3 → 0` 契约由别的测试锁定，这里只确认没动。"""
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("merged[key] = max(low, min(int(value), high))", source)


# ---------------------------------------------------------------------------
# L-3 / L-4 / L-5 / C-1 · 源码级核对
# ---------------------------------------------------------------------------


class SourceCleanupTests(unittest.TestCase):
    def test_import_declared_size_uses_safe_int(self):
        """L-3：裸 `int()` 遇到 `""` / 非数字会抛 ValueError → 500 + 英文原文。"""
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("safe_int(declared_size, 0) > max_bytes", source)
        self.assertNotIn("int(declared_size) > max_bytes", source)

    def test_api_book_legacy_branch_uses_sorted_indices(self):
        """L-4：旧全量分支必须与分页分支同一排序口径。"""
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("if raw_limit is None:")
        body = source[start:start + 1200]
        self.assertIn("sorted_entry_indices", body)
        self.assertIn("_entry_view(raw_entries[index]", body)

    def test_bench_tool_has_no_bom(self):
        """L-5：BOM 让 `ast.parse` 抛 `invalid non-printable character U+FEFF`。"""
        for path in sorted((ROOT / "tools").glob("*.py")):
            with self.subTest(tool=path.name):
                raw = path.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} 含 BOM")
                ast.parse(raw.decode("utf-8"))

    def test_dead_code_is_gone(self):
        """C-1：死函数 / 死常量 / 未用 import 已清理。"""
        positions = (ROOT / "core" / "positions.py").read_text(encoding="utf-8")
        self.assertNotIn("def _as_int(", positions)
        self.assertNotIn("def entry_uses_outlet(", positions)
        self.assertNotIn("_SIGNED_INT_RE", positions)

        matcher_src = (ROOT / "core" / "matcher.py").read_text(encoding="utf-8")
        self.assertNotIn("LOGIC_NAMES", matcher_src)
        self.assertNotIn("\nimport copy\n", matcher_src)

        runtime_src = (ROOT / "core" / "runtime.py").read_text(encoding="utf-8")
        self.assertNotIn("\nimport copy\n", runtime_src)

        main_src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("\nimport re\n", main_src)

        storage_src = (ROOT / "core" / "storage.py").read_text(encoding="utf-8")
        self.assertNotIn("new_worldbook", storage_src)

        js = _js()
        self.assertNotIn("function mtGroupOf", js)
        # controlHtml 里只剩首行那一处 custom 短路
        control = _js_function(js, "controlHtml")
        self.assertEqual(control.count('f.kind === "custom"'), 1)

    def test_numeric_position_is_the_only_numeric_parser(self):
        """`_as_int` 删除后，数字位置解析只剩 `core.parser.numeric_position()`。"""
        self.assertIsNotNone(numeric_position)
        self.assertIsNone(numeric_position("²"))
        self.assertEqual(numeric_position("  +5 "), 5)


if __name__ == "__main__":
    unittest.main()
