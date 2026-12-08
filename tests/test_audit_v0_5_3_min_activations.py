"""第四批（0.5.3）：`min_activations` / `min_activations_depth_max` 的验证。

对应 `dev/docs/archive/st_worldinfo_gap_roadmap_v0_5_0_v5.md` 第四批。除了常规功能点，
本文件重点锁住三个**在实现过程中实测暴露出来的坑**：

1. **M5 方案 B 有个洞（本批修复）**：初始轮 `pending_delay_levels.pop(0)` 会把
   最低那一级消耗掉，而 level=0 的轮次里延迟条目一律 `MISS_DELAY_INITIAL`。
   于是「只有 1 级延迟」的书本来靠「普通递归」顺带推进到第二轮才生效；
   一旦 `allow_ordinary_recursion=False`，那条路没了，延迟条目会**完全失效**
   （实测 passes 3 → 1）。所以 advance_scan 在关闭普通递归时补一次推进。
2. **N2**：补扫必须跳过显式设了 `scanDepth` 的条目，否则 `scanDepth=1`
   （只扫本轮）的条目会被 20 条历史误命中。
3. **边界 2**：补扫必须跳过 `delayUntilRecursion > 0` 的条目，否则
   `recursion_level=0` 会把它们原本正常的 `delay_unreleased` 覆写成
   误导性的 `delay_initial`。
"""
import pathlib
import random
import unittest

from core.matcher import (
    DEFAULT_MIN_ACTIVATIONS_DEPTH_MAX,
    _build_sweep_depths,
    scan_worldbooks,
)
from core.storage import DEFAULT_SETTINGS, WorldInfoStore

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _book(entries, book_id="b1"):
    return {
        "id": book_id,
        "name": book_id,
        "enabled": True,
        "format": "st",
        "entries": [{"uid": str(i), "data": d} for i, d in enumerate(entries)],
    }


def _scan(entries, segments, *, collect=False, **kwargs):
    report = {} if collect else None
    result = scan_worldbooks(
        [_book(entries)],
        segments,
        rng=random.Random(1),
        miss_report=report,
        **kwargs,
    )
    return result, report


# 关键词只出现在**最早**一段历史里；scan_depth=1 时主扫只看本轮，命中 0 条。
EARLY = ["old here", "s2", "s3", "s4", "now"]


class SweepDepthsTests(unittest.TestCase):
    """`_build_sweep_depths` 的序列形状（N3：<=20 精确、>20 近似）。"""

    def test_default_cap_is_twenty(self):
        self.assertEqual(DEFAULT_MIN_ACTIVATIONS_DEPTH_MAX, 20)

    def test_linear_until_cap(self):
        self.assertEqual(_build_sweep_depths(3, 10), [4, 5, 6, 7, 8, 9, 10])
        self.assertEqual(_build_sweep_depths(3, 20), list(range(4, 21)))

    def test_doubles_beyond_cap(self):
        """超过 20 后是 2 倍步进 —— 明确是近似，会跳过区间。"""
        self.assertEqual(_build_sweep_depths(3, 40), list(range(4, 21)) + [40])
        self.assertEqual(
            _build_sweep_depths(3, 100), list(range(4, 21)) + [40, 80, 100]
        )

    def test_never_exceeds_limit(self):
        for limit in (1, 2, 5, 21, 22, 39, 40, 99, 100):
            with self.subTest(limit=limit):
                depths = _build_sweep_depths(3, limit)
                self.assertTrue(all(d <= limit for d in depths), depths)
                self.assertEqual(depths, sorted(depths))

    def test_no_room_yields_empty(self):
        self.assertEqual(_build_sweep_depths(5, 5), [])
        self.assertEqual(_build_sweep_depths(20, 20), [])
        self.assertEqual(_build_sweep_depths(0, 0), [])

    def test_start_zero_sweeps_from_one(self):
        self.assertEqual(_build_sweep_depths(0, 3), [1, 2, 3])


class MinActivationsScanTests(unittest.TestCase):
    """补扫的基本行为。"""

    def test_disabled_by_default(self):
        entries = [{"key": ["old"], "content": "x"}]
        result, _ = _scan(entries, EARLY, scan_depth=1, recursive=False)
        self.assertEqual(result["activated"], [])

    def test_sweeps_into_older_history(self):
        entries = [{"key": ["old"], "content": "x"}]
        result, _ = _scan(
            entries, EARLY, scan_depth=1, recursive=False, min_activations=1
        )
        self.assertEqual(len(result["activated"]), 1)
        self.assertEqual(result["activated"][0]["clean_content"], "x")

    def test_depth_max_limits_the_sweep(self):
        """关键词在第 1 段，深度上限 2 时只扫到第 2 段，不该命中。"""
        entries = [{"key": ["old"], "content": "x"}]
        result, _ = _scan(
            entries,
            EARLY,
            scan_depth=1,
            recursive=False,
            min_activations=1,
            min_activations_depth_max=2,
        )
        self.assertEqual(result["activated"], [])

    def test_stops_once_target_reached(self):
        """本轮已凑够条数时不该再补扫。"""
        entries = [{"key": ["now"], "content": f"c{i}"} for i in range(4)]
        entries.append({"key": ["old"], "content": "from-history"})
        result, _ = _scan(
            entries, EARLY, scan_depth=1, recursive=False, min_activations=3
        )
        contents = [a["clean_content"] for a in result["activated"]]
        self.assertNotIn("from-history", contents, "已凑够 3 条，不该再补扫")

    def test_skipped_when_budget_already_overflowed(self):
        entries = [{"key": ["now"], "content": "Y" * 100}]
        result, _ = _scan(
            entries,
            EARLY,
            scan_depth=1,
            recursive=False,
            budget_chars=10,
            min_activations=3,
        )
        self.assertTrue(result["budget_overflowed"])
        self.assertEqual(result["activated"], [])

    def test_activated_by_marked_only_for_panel(self):
        """生产路径（无 miss_report）不得新增键，保持 candidate 字典原样。"""
        entries = [{"key": ["old"], "content": "x"}]
        prod, _ = _scan(
            entries, EARLY, scan_depth=1, recursive=False, min_activations=1
        )
        self.assertNotIn("activated_by", prod["activated"][0])

        panel, _ = _scan(
            entries, EARLY, scan_depth=1, recursive=False,
            min_activations=1, collect=True,
        )
        self.assertEqual(
            panel["activated"][0].get("activated_by"), "min_activations"
        )

    def test_normal_activation_marked_normal_in_panel(self):
        entries = [{"key": ["now"], "content": "x"}]
        panel, _ = _scan(
            entries, EARLY, scan_depth=1, recursive=False,
            min_activations=0, collect=True,
        )
        self.assertEqual(panel["activated"][0].get("activated_by"), "normal")


class SweepExclusionTests(unittest.TestCase):
    """N2 + 边界 2：两类条目不得被补扫碰到。"""

    def test_per_entry_scan_depth_is_not_widened(self):
        """N2：``scanDepth=1``（只扫本轮）不能被 depth=5 的补扫误命中。"""
        entries = [{"key": ["old"], "content": "x", "scanDepth": 1}]
        result, _ = _scan(
            entries, EARLY, scan_depth=1, recursive=False, min_activations=3
        )
        self.assertEqual(result["activated"], [])

    def test_per_entry_scan_depth_still_works_in_main_sweep(self):
        """对照组：局部 scanDepth 在主扫里照常生效。"""
        entries = [{"key": ["now"], "content": "x", "scanDepth": 1}]
        result, _ = _scan(entries, EARLY, scan_depth=1, recursive=False)
        self.assertEqual(len(result["activated"]), 1)

    def test_delay_entries_are_not_rescanned(self):
        """边界 2：补扫不该把 delay 条目的原因覆写成 ``delay_initial``。"""
        entries = [{"key": ["old"], "content": "x", "delayUntilRecursion": 2}]
        _, base = _scan(
            entries, EARLY, scan_depth=1, recursive=False, min_activations=0,
            collect=True,
        )
        _, swept = _scan(
            entries, EARLY, scan_depth=1, recursive=False, min_activations=3,
            collect=True,
        )
        base_reasons = sorted(v.get("reason") for v in base.values())
        swept_reasons = sorted(v.get("reason") for v in swept.values())
        self.assertEqual(base_reasons, swept_reasons, "补扫不该改变该条目的未命中原因")
        self.assertIn("delay_initial", base_reasons)


class DelayLayerUnderMinActivationsTests(unittest.TestCase):
    """M5 方案 B：关普通递归时延迟层级必须照常释放。

    这里锁的是**实现过程中发现的真实缺陷**：初始轮 pop 掉最低层级后，
    ``pending_delay_levels`` 可能为空，关掉普通递归就再没有路径推进到
    level>0 的扫描，延迟条目会完全失效（修复前实测 passes 3 → 1）。
    """

    def test_single_delay_level_still_released(self):
        entries = [
            {"key": ["hit"], "content": "plain"},
            {"key": ["hit"], "content": "d1", "delayUntilRecursion": 1},
        ]
        result, _ = _scan(
            entries, ["hit"], scan_depth=1, recursive=True,
            allow_ordinary_recursion=False,
        )
        contents = sorted(a["clean_content"] for a in result["activated"])
        self.assertEqual(contents, ["d1", "plain"], "1 级延迟必须仍然释放")

    def test_two_delay_levels_still_released(self):
        entries = [
            {"key": ["hit"], "content": "plain"},
            {"key": ["hit"], "content": "d1", "delayUntilRecursion": 1},
            {"key": ["hit"], "content": "d2", "delayUntilRecursion": 2},
        ]
        result, _ = _scan(
            entries, ["hit"], scan_depth=1, recursive=True,
            allow_ordinary_recursion=False,
        )
        contents = sorted(a["clean_content"] for a in result["activated"])
        self.assertEqual(contents, ["d1", "d2", "plain"])

    def test_both_policies_behave_the_same(self):
        entries = [
            {"key": ["hit"], "content": "plain"},
            {"key": ["hit"], "content": "d1", "delayUntilRecursion": 1},
        ]
        for policy in ("safe", "st_release"):
            with self.subTest(policy=policy):
                result, _ = _scan(
                    entries, ["hit"], scan_depth=1, recursive=True,
                    delay_scan_policy=policy, allow_ordinary_recursion=False,
                )
                contents = sorted(a["clean_content"] for a in result["activated"])
                self.assertEqual(contents, ["d1", "plain"])

    def test_recursive_false_still_stops_everything(self):
        """``recursive=False`` 是用户主动关递归，延迟层也不该跑（保持原语义）。"""
        entries = [
            {"key": ["hit"], "content": "plain"},
            {"key": ["hit"], "content": "d1", "delayUntilRecursion": 1},
        ]
        result, _ = _scan(
            entries, ["hit"], scan_depth=1, recursive=False,
            allow_ordinary_recursion=False,
        )
        contents = [a["clean_content"] for a in result["activated"]]
        self.assertEqual(contents, ["plain"], "recursive=False 时延迟层不该被释放")

    def test_allow_default_preserves_legacy_behaviour(self):
        """``allow_ordinary_recursion`` 默认 True，行为与加参数前逐值一致。"""
        entries = [
            {"key": ["hit"], "content": "plain"},
            {"key": ["hit"], "content": "d1", "delayUntilRecursion": 1},
        ]
        default, _ = _scan(entries, ["hit"], scan_depth=1, recursive=True)
        explicit, _ = _scan(
            entries, ["hit"], scan_depth=1, recursive=True,
            allow_ordinary_recursion=True,
        )
        self.assertEqual(default["passes"], explicit["passes"])
        self.assertEqual(
            [a["clean_content"] for a in default["activated"]],
            [a["clean_content"] for a in explicit["activated"]],
        )

    def test_ordinary_recursion_actually_blocked(self):
        """关掉普通递归后，靠递归才能触发的条目确实不该激活。"""
        entries = [
            # 正文里含 "chain"，正常情况下靠递归触发下一条
            {"key": ["hit"], "content": "chain"},
            {"key": ["chain"], "content": "recursively-hit"},
        ]
        with_rec, _ = _scan(entries, ["hit"], scan_depth=1, recursive=True,
                            max_recursion_steps=3, allow_ordinary_recursion=True)
        without, _ = _scan(entries, ["hit"], scan_depth=1, recursive=True,
                           max_recursion_steps=3, allow_ordinary_recursion=False)
        self.assertIn("recursively-hit", [a["clean_content"] for a in with_rec["activated"]])
        self.assertNotIn("recursively-hit", [a["clean_content"] for a in without["activated"]])

    def test_chained_delay_levels_are_not_skipped(self):
        """P2：2 级**链式**延迟在关普通递归时不能丢掉最深层。

        链的结构（每一级的正文恰好是下一级的关键词）：
            plain(命中 start) → 产出 trigger_d1
            d1   (level 1, 命中 trigger_d1) → 产出 trigger_d2
            d2   (level 2, 命中 trigger_d2) → 产出 d2-hit

        缺陷形态：初始 ``pop(0)`` 已把 level 1 取到 ``current_delay_level``，
        若第一次 delay 转移又顺手 pop 了 level 2，``level=1`` 的独立轮次就被跳过。
        d1 要到下一轮才把 ``trigger_d2`` 写进缓冲，而那时 pending 已空，
        循环直接停止 —— d2 永远扫不到（实测 passes 2、缺 ``d2-hit``）。
        """
        chain = [
            {"key": ["start"], "content": "trigger_d1"},
            {"key": ["trigger_d1"], "content": "trigger_d2", "delayUntilRecursion": 1},
            {"key": ["trigger_d2"], "content": "d2-hit", "delayUntilRecursion": 2},
        ]
        without, _ = _scan(
            chain, ["start"], scan_depth=1, recursive=True,
            allow_ordinary_recursion=False,
        )
        contents = sorted(a["clean_content"] for a in without["activated"])
        self.assertEqual(
            contents, ["d2-hit", "trigger_d1", "trigger_d2"],
            "2 级链式延迟必须逐级推进，最深层不能被跳过",
        )

    def test_chained_delays_match_ordinary_recursion_set(self):
        """关普通递归与开普通递归应得到**同一集合**（只是轮次更少）。"""
        chain = [
            {"key": ["start"], "content": "trigger_d1"},
            {"key": ["trigger_d1"], "content": "trigger_d2", "delayUntilRecursion": 1},
            {"key": ["trigger_d2"], "content": "d2-hit", "delayUntilRecursion": 2},
        ]
        with_rec, _ = _scan(chain, ["start"], scan_depth=1, recursive=True,
                            allow_ordinary_recursion=True)
        without, _ = _scan(chain, ["start"], scan_depth=1, recursive=True,
                           allow_ordinary_recursion=False)
        self.assertEqual(
            sorted(a["clean_content"] for a in with_rec["activated"]),
            sorted(a["clean_content"] for a in without["activated"]),
        )

    def test_three_level_chain_also_completes(self):
        """3 级链式延迟：每一级都要有自己的轮次，最深层不能被跳掉。"""
        chain = [
            # k1 无延迟（初始轮就激活），后三级依次是 level 1 / 2 / 3
            {"key": ["start"], "content": "k1"},
            {"key": ["k1"], "content": "k2", "delayUntilRecursion": 1},
            {"key": ["k2"], "content": "k3", "delayUntilRecursion": 2},
            {"key": ["k3"], "content": "deepest", "delayUntilRecursion": 3},
        ]
        result, _ = _scan(
            chain, ["start"], scan_depth=1, recursive=True,
            max_recursion_steps=10, allow_ordinary_recursion=False,
        )
        contents = sorted(a["clean_content"] for a in result["activated"])
        self.assertEqual(contents, ["deepest", "k1", "k2", "k3"])


class NormalizationTests(unittest.TestCase):
    """M6 / H6-1：归一化钳制。"""

    def _n(self, **kwargs):
        return WorldInfoStore._normalize_settings(kwargs)

    def test_defaults_present(self):
        self.assertEqual(DEFAULT_SETTINGS["min_activations"], 0)
        self.assertEqual(DEFAULT_SETTINGS["min_activations_depth_max"], 0)

    def test_negative_min_activations_clamped(self):
        self.assertEqual(self._n(min_activations=-5)["min_activations"], 0)

    def test_depth_max_zero_kept_as_use_default(self):
        """0 保留原义（= 用默认上限 20），不能被钳成别的值。"""
        self.assertEqual(
            self._n(scan_depth=3, min_activations_depth_max=0)["min_activations_depth_max"], 0
        )

    def test_depth_max_not_greater_than_scan_depth_is_raised(self):
        """M6：``0 < depth_max <= scan_depth`` 会让补扫静默空转，必须抬到 scan_depth+1。"""
        for scan_depth in (1, 3, 5, 19):
            for depth_max in range(1, scan_depth + 1):
                with self.subTest(scan_depth=scan_depth, depth_max=depth_max):
                    merged = self._n(
                        scan_depth=scan_depth, min_activations_depth_max=depth_max
                    )
                    self.assertEqual(merged["min_activations_depth_max"], scan_depth + 1)

    def test_depth_max_capped_at_101(self):
        """H6-1：scan_depth 上限 100，钳制结果不超过 101。"""
        merged = self._n(scan_depth=100, min_activations_depth_max=50)
        self.assertEqual(merged["min_activations_depth_max"], 101)

    def test_explicit_larger_value_kept(self):
        merged = self._n(scan_depth=3, min_activations_depth_max=200)
        self.assertEqual(merged["min_activations_depth_max"], 200)


class WiringTests(unittest.TestCase):
    """从主循环接管的两处旁路也必须是「同一套语义」。"""

    def test_runtime_computes_allow_ordinary_recursion(self):
        source = (ROOT / "core" / "runtime.py").read_text(encoding="utf-8")
        self.assertIn("allow_ordinary_recursion = min_activations == 0", source)
        # 不能再用上一版「改 recursive」那种写法
        self.assertNotIn("False if min_activations > 0 else", source)

    def test_runtime_passes_both_new_settings(self):
        source = (ROOT / "core" / "runtime.py").read_text(encoding="utf-8")
        for token in ("min_activations=min_activations",
                      "min_activations_depth_max=min_activations_depth_max",
                      "allow_ordinary_recursion=allow_ordinary_recursion"):
            with self.subTest(token=token):
                self.assertIn(token, source)

    def test_main_widens_scan_window_for_sweep(self):
        """补扫要走更早历史，采集窗口必须先放开，否则扫的还是原来那段。"""
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("min_act = max(0, int(settings.get(\"min_activations\"")
        block = source[start : start + 1200]
        self.assertIn("DEFAULT_MIN_ACTIVATIONS_DEPTH_MAX", block)
        self.assertIn("fetch_depth", block)
        self.assertIn("build_scan_segments(", block)

    def test_schema_and_settings_agree(self):
        import json

        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        for key in ("min_activations", "min_activations_depth_max"):
            with self.subTest(key=key):
                self.assertIn(key, schema)
                self.assertEqual(schema[key]["type"], "int")
                self.assertEqual(schema[key]["default"], DEFAULT_SETTINGS[key])

    def test_match_test_override_accepts_new_settings(self):
        from tests.match_test_support import load_plugin_module

        m = load_plugin_module()
        for key in ("min_activations", "min_activations_depth_max"):
            with self.subTest(key=key):
                self.assertIn(key, m.MATCH_TEST_OVERRIDE_KEYS)
        merged, err = m.merge_test_overrides(
            {"min_activations": 5, "min_activations_depth_max": 30}
        )
        self.assertEqual(err, "")
        self.assertEqual(merged["min_activations"], 5)
        self.assertEqual(merged["min_activations_depth_max"], 30)


class FrontendWiringTests(unittest.TestCase):
    """设置面板 / i18n / schema 三处必须齐全 —— 少一处就是「配了但界面上看不到」。

    沿用 `test_audit_v0_5_1_fixes.py::MatchTestOverrideWhitelistTests` 的思路：
    这类「三份清单各写一遍」的漂移，只有真跑浏览器或做静态一致性断言才能发现。
    """

    @classmethod
    def setUpClass(cls):
        cls.app_js = (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")
        cls.i18n = (ROOT / "views" / "worldinfo" / "i18n.js").read_text(encoding="utf-8")
        import json

        cls.schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))

    def test_settings_panel_renders_both_inputs(self):
        for key in ("min_activations", "min_activations_depth_max"):
            with self.subTest(key=key):
                self.assertIn(f'num("{key}", T("settings.', self.app_js)

    def test_settings_panel_has_all_hints(self):
        """两处提示缺一不可：功能说明（含递归提示）、深度代价。

        「递归被暂停」那句原先单独占一条词条（`minActivationsRecursiveHint`），
        现在合并进 `minActivationsHint` 的第二段 —— 每项一张卡片，一段说明分两行
        比两个独立说明块更紧凑。
        """
        for key in ("settings.minActivationsHint", "settings.minActivationsDepthHint"):
            with self.subTest(key=key):
                self.assertIn(key, self.app_js)
                self.assertIn(f'"{key}"', self.i18n)

    def test_recursive_hint_says_delay_still_works(self):
        """用户拍板的文案：必须明确「延迟层级仍正常释放」，否则会误以为延迟条目也停了。"""
        for lang_key in ('"settings.minActivationsHint": "',):
            idx = self.i18n.index(lang_key)
            line = self.i18n[idx : self.i18n.index("\n", idx)]
            self.assertIn("延迟层级", line)
        # 英文版同义
        idx = self.i18n.index('"settings.minActivationsRecursiveHint": "', self.i18n.index("en") if "en" in self.i18n else 0)
        self.assertGreater(idx, 0)

    def test_save_payload_includes_both_inputs(self):
        """保存时必须真的把两个输入框读进 payload，否则保存后回退。"""
        start = self.app_js.index('bridge.apiPost("settings/save"')
        block = self.app_js[max(0, start - 3000) : start]
        for key in ("min_activations", "min_activations_depth_max"):
            with self.subTest(key=key):
                self.assertIn(f'"{key}"', block)

    def test_match_test_panel_explains_no_history(self):
        """面板只模拟单条消息，补扫无历史可扩 —— 必须写明，否则用户以为功能坏了。

        这条文案是实机验收时提出的：调大 ``min_activations`` 后面板里补扫数恒为 0，
        看起来像没生效，实际是面板固有限制。
        """
        # 1) MT_OVERRIDES 里 min_activations 项挂了 hint
        block = self.app_js[
            self.app_js.index("const MT_OVERRIDES = [") : self.app_js.index(
                "function mtOverrideSeed("
            )
        ]
        mi = block[block.index('key: "min_activations"') :]
        mi = mi[: mi.index("\n    {")] if "\n    {" in mi else mi
        self.assertIn("hint:", mi, "min_activations 覆盖项缺少面板提示")
        self.assertIn("matchTest.minActivationsNoHistory", mi)

        # 2) 渲染器真的会把 hint 渲染出来
        self.assertIn("spec.hint", self.app_js)
        self.assertIn("mt-override-note", self.app_js)

        # 3) 样式占满整行，不与控件挤在两列里
        css = (ROOT / "views" / "worldinfo" / "style.css").read_text(encoding="utf-8")
        self.assertIn(".mt-override-note{grid-column:1/-1", css)

        # 4) 中英各一条词条
        self.assertEqual(self.i18n.count('"matchTest.minActivationsNoHistory"'), 2)

    def test_i18n_has_both_languages(self):
        for key in ("settings.minActivations", "settings.minActivationsDepthMax"):
            with self.subTest(key=key):
                # 中英各一次
                self.assertEqual(self.i18n.count(f'"{key}"'), 2, f"{key} 应中英各一条")

    def test_schema_descriptions_are_substantial(self):
        """schema 的标题与说明必须分开且都讲清楚。

        AstrBot 把 ``description``（加粗标题）与 ``hint``（独立一行说明）分开，
        所以要量「讲清楚没有」必须看并集。

        注意 **不要** 用 ``obvious_hint``：宿主前端是
        ``obvious_hint && hint ? <span>‼️</span> : nothing``，即它只负责在说明
        前面插一个 ‼️ 图标。我们要的是「标题加粗 + 说明不加粗」，所以必须不带它。
        """
        for key in ("min_activations", "min_activations_depth_max"):
            with self.subTest(key=key):
                entry = self.schema[key]
                text = f"{entry.get('description', '')}\n{entry.get('hint', '')}"
                self.assertGreater(len(text), 40, f"{key} 的说明过于简略")
                # 两者都要有：只有标题没有说明 = 用户不知道填多少。
                self.assertTrue(entry.get("description"), f"{key} 缺标题")
                self.assertTrue(entry.get("hint"), f"{key} 缺说明")
                # 标题要短：说明已经挪到 hint，标题再长就会在加粗行里挤成一团。
                self.assertLessEqual(
                    len(entry["description"]), 20, f"{key} 的标题过长，说明应放 hint"
                )
                self.assertNotIn(
                    "obvious_hint", entry,
                    f"{key} 不应带 obvious_hint（那会给说明加 ‼️ 图标）",
                )


if __name__ == "__main__":
    unittest.main()
