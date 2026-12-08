"""0.5.1 第一批（1.2 来源优先级 + 1.5 预算溢出可观测性）的验证用例。

对应 `dev/docs/archive/st_worldinfo_gap_roadmap_v0_5_0_v5.md` 第一组第一批：

* 1.2 `Lore Insertion Strategy`：`evenly` / `persona_first` / `global_first`
  三种来源优先级，**默认 evenly 必须与 0.5.0 逐字一致**。
* 1.5 `Alert on Overflow`：溢出快照可读、不影响激活结果。

设计约束（见 v5 第零章红线）：

* 新增参数一律 keyword-only + 安全默认值，现有调用零改动；
* `INSERTION_STRATEGY_*` 常量只有 `core/matcher.py` 一处权威定义，
  `storage` 反向导入，不得复制字面量；
* `order_block()` 的桶内排序键必须与 `prompt_order_key()` 同口径，
  否则「位置排序」开关打开后块内顺序会与预算竞争顺序分叉。
"""
import pathlib
import random
import re
import unittest

import core.matcher as M
from core.matcher import (
    INSERTION_STRATEGIES,
    INSERTION_STRATEGY_EVENLY,
    INSERTION_STRATEGY_GLOBAL_FIRST,
    INSERTION_STRATEGY_PERSONA_FIRST,
    candidate_priority_key,
    prompt_order_key,
    scan_worldbooks,
)
from core.positions import order_block
from core.storage import DEFAULT_SETTINGS, WorldInfoStore

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _book(entries, book_id="b1", name=None):
    return {
        "id": book_id,
        "name": name or book_id,
        "enabled": True,
        "format": "st",
        "entries": [
            {"uid": str(index), "data": data} for index, data in enumerate(entries)
        ],
    }


def _activated_ids(result):
    return [
        (str(item["book_id"]), str(item["uid"])) for item in result["activated"]
    ]


class InsertionStrategyConstantTests(unittest.TestCase):
    """常量只有一处权威定义，且被 storage 反向复用。"""

    def test_strategies_tuple_is_complete(self):
        self.assertEqual(
            INSERTION_STRATEGIES,
            (INSERTION_STRATEGY_EVENLY, INSERTION_STRATEGY_PERSONA_FIRST, INSERTION_STRATEGY_GLOBAL_FIRST),
        )

    def test_storage_reuses_matcher_constants(self):
        """storage 不得复制字面量：拼错枚举名时静默回退是真实风险。"""
        source = (ROOT / "core" / "storage.py").read_text(encoding="utf-8")
        self.assertIn("from .matcher import", source)
        self.assertIn("INSERTION_STRATEGIES", source)
        # 不允许在 storage 里出现策略字面量（会与 matcher 漂移）。
        for literal in ('"evenly"', '"persona_first"', '"global_first"'):
            self.assertNotIn(
                f"merged[\"insertion_strategy\"] = {literal}",
                source,
                "storage 里出现了策略字面量，应改用 INSERTION_STRATEGY_EVENLY 常量",
            )

    def test_default_settings_has_new_keys(self):
        self.assertEqual(DEFAULT_SETTINGS["insertion_strategy"], INSERTION_STRATEGY_EVENLY)
        self.assertIs(DEFAULT_SETTINGS["alert_on_overflow"], False)


class NormalizeInsertionStrategyTests(unittest.TestCase):
    """非法枚举必须回退默认，而不是让 source_rank 恒 0 却以为生效。"""

    def _normalize(self, raw):
        return WorldInfoStore._normalize_settings(raw)

    def test_unknown_strategy_falls_back(self):
        for bad in ("persona-first", "", "PERSONA_FIRST", 123, None, ["evenly"]):
            with self.subTest(bad=bad):
                merged = self._normalize({"insertion_strategy": bad})
                self.assertEqual(merged["insertion_strategy"], INSERTION_STRATEGY_EVENLY)

    def test_known_strategy_kept(self):
        for good in INSERTION_STRATEGIES:
            with self.subTest(good=good):
                merged = self._normalize({"insertion_strategy": good})
                self.assertEqual(merged["insertion_strategy"], good)

    def test_alert_on_overflow_must_be_bool(self):
        merged = self._normalize({"alert_on_overflow": "yes"})
        self.assertIs(merged["alert_on_overflow"], False)
        merged = self._normalize({"alert_on_overflow": True})
        self.assertIs(merged["alert_on_overflow"], True)


class DefaultStrategyIsByteIdenticalTests(unittest.TestCase):
    """默认 evenly 必须与不含 source_rank 的旧排序结果完全一致。"""

    def test_source_rank_zero_when_evenly(self):
        self.assertEqual(
            M._book_source_rank("any", INSERTION_STRATEGY_EVENLY, {"any"}), 0
        )

    def test_source_rank_zero_without_persona_set(self):
        self.assertEqual(
            M._book_source_rank("any", INSERTION_STRATEGY_PERSONA_FIRST, None), 0
        )
        self.assertEqual(
            M._book_source_rank("any", INSERTION_STRATEGY_PERSONA_FIRST, set()), 0
        )

    def test_priority_key_matches_legacy_shape(self):
        """sticky=0/1 + source_rank + -order + source_index，且默认 rank 为 0。"""
        forced = {"entry": {"_worldinfo_sticky_forced": True, "order": 5}, "source_index": 3}
        plain = {"entry": {"order": 5}, "source_index": 4}
        self.assertEqual(candidate_priority_key(forced), (0, 0, -5.0, 3))
        self.assertEqual(candidate_priority_key(plain), (1, 0, -5.0, 4))
        # forced 仍排在前面（与原 -sticky 等价）
        self.assertLess(candidate_priority_key(forced), candidate_priority_key(plain))

    def test_prompt_order_key_matches_legacy(self):
        item = {"entry": {"order": 7}, "activation_index": 2, "source_index": 0}
        self.assertEqual(prompt_order_key(item), (0, 7.0, -2))

    def test_activation_order_unchanged_by_default(self):
        """两本书都命中且 order 相同时，默认 evenly 下顺序按来源，不因新字段改变。"""
        books = [
            _book([{"key": ["hit"], "content": "A"}], book_id="a"),
            _book([{"key": ["hit"], "content": "B"}], book_id="b"),
        ]
        baseline = _activated_ids(
            scan_worldbooks(books, "hit", scan_depth=1, recursive=False, rng=random.Random(1))
        )
        with_param = _activated_ids(
            scan_worldbooks(
                books,
                "hit",
                scan_depth=1,
                recursive=False,
                rng=random.Random(1),
                insertion_strategy=INSERTION_STRATEGY_EVENLY,
                persona_bound_ids={"a"},
            )
        )
        self.assertEqual(baseline, with_param)


class PersonaFirstStrategyTests(unittest.TestCase):
    """persona_first：绑定人格的书在预算竞争与块内顺序里都优先。"""

    def test_persona_book_wins_budget_race(self):
        """预算只够装一条时，persona_first 让绑定人格的书先拿预算。"""
        books = [
            _book([{"key": ["hit"], "content": "X" * 40}], book_id="global"),
            _book([{"key": ["hit"], "content": "Y" * 40}], book_id="persona"),
        ]
        # order 相同 → 默认 evenly 按来源顺序（global 先）；persona_first 应反转。
        common = dict(scan_depth=1, recursive=False, rng=random.Random(7), budget_chars=60)
        evenly = _activated_ids(scan_worldbooks(books, "hit", **common))
        persona_first = _activated_ids(
            scan_worldbooks(
                books,
                "hit",
                insertion_strategy=INSERTION_STRATEGY_PERSONA_FIRST,
                persona_bound_ids={"persona"},
                **common,
            )
        )
        self.assertEqual(len(evenly), 1)
        self.assertEqual(len(persona_first), 1)
        self.assertEqual(evenly[0][0], "global")
        self.assertEqual(persona_first[0][0], "persona")

    def test_global_first_is_opposite(self):
        books = [
            _book([{"key": ["hit"], "content": "X" * 40}], book_id="global"),
            _book([{"key": ["hit"], "content": "Y" * 40}], book_id="persona"),
        ]
        common = dict(scan_depth=1, recursive=False, rng=random.Random(7), budget_chars=60)
        result = _activated_ids(
            scan_worldbooks(
                books,
                "hit",
                insertion_strategy=INSERTION_STRATEGY_GLOBAL_FIRST,
                persona_bound_ids={"persona"},
                **common,
            )
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][0], "global")


class OrderBlockUsesSourceRankTests(unittest.TestCase):
    """order_block 必须与 prompt_order_key 同口径把 source_rank 放在 order 之前。"""

    def test_order_block_prefers_lower_source_rank(self):
        items = [
            {"book_id": "b", "uid": "1", "entry": {"order": 10, "position": 0},
             "activation_index": 0, "source_rank": 1},
            {"book_id": "b", "uid": "2", "entry": {"order": 100, "position": 0},
             "activation_index": 1, "source_rank": 0},
        ]
        ordered = order_block(items, {}, enabled=True)
        self.assertEqual([item["uid"] for item in ordered], ["2", "1"])

    def test_order_block_unchanged_when_rank_zero(self):
        items = [
            {"book_id": "b", "uid": "1", "entry": {"order": 100, "position": 0}, "activation_index": 0},
            {"book_id": "b", "uid": "2", "entry": {"order": 10, "position": 0}, "activation_index": 1},
        ]
        ordered = order_block(items, {}, enabled=True)
        self.assertEqual([item["uid"] for item in ordered], ["2", "1"])


class RunActivationSignatureTests(unittest.TestCase):
    """H1：run_activation 必须接受 persona_bound_ids 且透传给 scan_worldbooks。"""

    def test_run_activation_accepts_persona_bound_ids(self):
        import inspect

        from core.runtime import run_activation

        params = inspect.signature(run_activation).parameters
        self.assertIn("persona_bound_ids", params)
        self.assertIsNone(params["persona_bound_ids"].default)

    def test_run_activation_forwards_strategy(self):
        from core.runtime import run_activation

        books = [
            _book([{"key": ["hit"], "content": "X" * 40}], book_id="global"),
            _book([{"key": ["hit"], "content": "Y" * 40}], book_id="persona"),
        ]
        settings = {
            "scan_depth": 1,
            "recursive": False,
            "budget_chars": 60,
            "insertion_strategy": INSERTION_STRATEGY_PERSONA_FIRST,
        }
        result = run_activation(
            books, "hit", settings, rng=random.Random(7), persona_bound_ids={"persona"}
        )
        self.assertEqual(len(result["activated"]), 1)
        self.assertEqual(str(result["activated"][0]["book_id"]), "persona")


class MatchTestParityTests(unittest.TestCase):
    """``persona_bound_ids`` 必须接到匹配测试面板，否则面板与 Hook 结论分叉。

    这条缺口是在实机验证时发现的：Hook 路径改了、面板路径漏了，于是设置里
    选了 ``persona_first`` 但面板仍按 ``evenly`` 排序，用户会觉得「开关没用」。
    """

    @classmethod
    def setUpClass(cls):
        # main.py 依赖 astrbot.*，测试环境没有，必须走桩加载器。
        from tests.match_test_support import load_plugin_module

        cls.plugin_main = load_plugin_module()

    def test_snapshot_accepts_persona_bound_ids(self):
        import inspect

        params = inspect.signature(self.plugin_main.run_match_test_snapshot).parameters
        self.assertIn("persona_bound_ids", params)
        self.assertIsNone(params["persona_bound_ids"].default)

    def test_snapshot_forwards_to_run_activation(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("def run_match_test_snapshot(")
        block = source[start : source.index("# book_names 必须在", start)]
        self.assertIn("persona_bound_ids=persona_bound_ids", block)

    def test_api_test_computes_persona_bound_ids(self):
        """面板侧也要算，且必须基于 list_books（含分组覆盖）。"""
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("async def api_test(self)")
        block = source[start : source.index("self._match_test_task = task", start)]
        self.assertIn("persona_bound_ids", block)
        self.assertIn("list_books()", block)
        self.assertIn("PERSONA_MODE_SELECTED", block)

    def test_snapshot_order_differs_under_persona_first(self):
        """直接调 run_match_test_snapshot：换策略后顺序应不同、集合应相同。

        ⚠️ 书序刻意把 persona 放在**前面**：同 ``order`` 时 ``prompt_order_key``
        的 tie-break 是 ``-activation_index``（ST 的 unshift 语义，后激活的排前），
        与 source_rank 若同向就观察不到差异 —— 那是数据巧合，不是功能失效。
        """
        books = [
            _book([{"key": ["hit"], "content": "Y" * 30}], book_id="persona"),
            _book([{"key": ["hit"], "content": "X" * 30}], book_id="global"),
        ]
        common = dict(
            books=books,
            text="hit",
            rng=random.Random(3),
            book_formats={"global": "st", "persona": "st"},
            books_total=2,
            entries_total=2,
            skipped_books=[],
            forced_disabled_books=[],
            blocked_limit=50,
        )
        base = {"scan_depth": 1, "recursive": False, "budget_chars": 100}
        even = self.plugin_main.run_match_test_snapshot(
            settings={**base, "insertion_strategy": INSERTION_STRATEGY_EVENLY},
            persona_bound_ids={"persona"},
            **common,
        )
        first = self.plugin_main.run_match_test_snapshot(
            settings={**base, "insertion_strategy": INSERTION_STRATEGY_PERSONA_FIRST},
            persona_bound_ids={"persona"},
            **common,
        )
        even_ids = [(str(i["book_id"]), str(i["uid"])) for i in even["activated"]]
        first_ids = [(str(i["book_id"]), str(i["uid"])) for i in first["activated"]]
        self.assertEqual(sorted(even_ids), sorted(first_ids), "集合不该变")
        self.assertNotEqual(even_ids, first_ids, "顺序该变")
        self.assertEqual(first_ids[0][0], "persona", "persona_first 该让绑定书排最前")


class MatchTestOverrideWhitelistTests(unittest.TestCase):
    """匹配测试覆盖项：前端 ``MT_OVERRIDES`` 与后端白名单必须一致。

    这是一类「前后端白名单漂移」缺陷：0.5.1 给设置页和 ``MT_OVERRIDES``
    都加了 ``insertion_strategy``，但后端 ``MATCH_TEST_OVERRIDE_KEYS`` 漏了，
    于是面板里一切换策略就 **HTTP 400「不支持的覆盖项」**，且合法值也一起被拒。
    静态代码看起来三处都「有」，只有真跑才暴露。

    所以这里不只测值，还测**结构性一致性**：前端每个可覆盖项都必须能在
    后端被接受，反之后端白名单里的每一项也必须在前端有出口。
    """

    @classmethod
    def setUpClass(cls):
        from tests.match_test_support import load_plugin_module

        cls.plugin_main = load_plugin_module()

    def test_accepts_valid_insertion_strategy(self):
        for strategy in INSERTION_STRATEGIES:
            with self.subTest(strategy=strategy):
                merged, err = self.plugin_main.merge_test_overrides(
                    {"insertion_strategy": strategy}
                )
                self.assertEqual(err, "")
                self.assertEqual(merged, {"insertion_strategy": strategy})

    def test_rejects_unknown_insertion_strategy(self):
        for bad in ("persona-first", "PERSONA_FIRST_", "bogus", "", 123, None, ["evenly"]):
            with self.subTest(bad=bad):
                merged, err = self.plugin_main.merge_test_overrides(
                    {"insertion_strategy": bad}
                )
                self.assertEqual(merged, {})
                self.assertIn("insertion_strategy", err)

    def test_normalizes_case_and_whitespace(self):
        merged, err = self.plugin_main.merge_test_overrides(
            {"insertion_strategy": "  Persona_First  "}
        )
        self.assertEqual(err, "")
        self.assertEqual(merged["insertion_strategy"], "persona_first")

    def test_frontend_overrides_all_accepted_by_backend(self):
        """结构性：``MT_OVERRIDES`` 里每个 key 后端都必须接受。

        漏一个就会让面板在用户切换该项时 400，而设置页本身正常 —— 极难察觉。
        """
        source = (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")
        block = source[
            source.index("const MT_OVERRIDES = [") : source.index(
                "function mtOverrideSeed("
            )
        ]
        frontend_keys = set(re.findall(r'key:\s*"([a-z_]+)"', block))
        self.assertTrue(frontend_keys, "没能从 MT_OVERRIDES 里解析出任何 key")
        backend_keys = set(self.plugin_main.MATCH_TEST_OVERRIDE_KEYS)
        missing = frontend_keys - backend_keys
        self.assertEqual(
            missing, set(), f"前端有但后端会拒的覆盖项：{sorted(missing)}"
        )

    def test_backend_whitelist_has_frontend_outlet(self):
        """反向：后端白名单每项都要在前端有入口，否则是死配置。"""
        source = (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")
        block = source[
            source.index("const MT_OVERRIDES = [") : source.index(
                "function mtOverrideSeed("
            )
        ]
        frontend_keys = set(re.findall(r'key:\s*"([a-z_]+)"', block))
        extra = set(self.plugin_main.MATCH_TEST_OVERRIDE_KEYS) - frontend_keys
        self.assertEqual(
            extra, set(), f"后端接受但前端没有入口的覆盖项：{sorted(extra)}"
        )

    def test_every_override_key_has_a_validation_branch(self):
        """白名单里新增一项却没写校验分支 → 会掉到 int 分支里 KeyError。"""
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        block = source[
            source.index("def merge_test_overrides(") : source.index(
                "def ", source.index("def merge_test_overrides(") + 10
            )
        ]
        for key in self.plugin_main.MATCH_TEST_OVERRIDE_KEYS:
            if key in self.plugin_main.MATCH_TEST_BOOL_OVERRIDES:
                continue
            if key in self.plugin_main.MATCH_TEST_INT_OVERRIDES:
                continue
            self.assertIn(
                f'if key == "{key}"',
                block,
                f"覆盖项 {key} 缺少独立校验分支（会掉到 MATCH_TEST_INT_OVERRIDES[key] 抛 KeyError）",
            )


class StatusEndpointTests(unittest.TestCase):
    """1.5：/status 独立于 /fields，避免污染纯字段元数据端点。"""

    def test_status_route_registered(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('f"/{PLUGIN_NAME}/status"', source)
        self.assertIn("async def api_status(self)", source)

    def test_fields_stays_pure_metadata(self):
        """``api_fields`` 只返回元数据，不得混入运行时状态。"""
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        block = source[source.index("async def api_fields(self)") :]
        block = block[: block.index("async def api_status(self)")]
        self.assertNotIn("last_overflow", block)

    def test_overflow_snapshot_holds_no_chat_body(self):
        """溢出快照只许有 umo / used / budget / at，绝不带聊天正文。"""
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        block = source[source.index("self._last_overflow = {") :]
        block = block[: block.index("}", block.index("at\":")) + 1]
        for field in ('"umo"', '"used"', '"budget"', '"at"'):
            self.assertIn(field, block)
        for forbidden in ('"text"', '"content"', '"prompt"', '"lines"'):
            self.assertNotIn(forbidden, block)


class OverflowDoesNotChangeActivationTests(unittest.TestCase):
    """alert_on_overflow 只是观测开关，不得改变任何激活结果。"""

    def test_overflow_flag_reported_in_result(self):
        book = _book([{"key": ["hit"], "content": "Z" * 100}], book_id="b")
        result = scan_worldbooks(
            [book], "hit", scan_depth=1, recursive=False, budget_chars=10, rng=random.Random(3)
        )
        self.assertTrue(result["budget_overflowed"])
        self.assertIn("budget_chars_used", result)

    def test_alert_setting_does_not_change_activation(self):
        """``alert_on_overflow`` 是纯观测开关：走 run_activation 时结果必须一致。"""
        from core.runtime import run_activation

        books = [
            _book([{"key": ["hit"], "content": "A" * 60}], book_id="a"),
            _book([{"key": ["hit"], "content": "B" * 60}], book_id="b"),
        ]
        base = {"scan_depth": 1, "recursive": False, "budget_chars": 80}
        without = run_activation(books, "hit", base, rng=random.Random(11))
        with_alert = run_activation(
            books, "hit", {**base, "alert_on_overflow": True}, rng=random.Random(11)
        )
        self.assertEqual(_activated_ids(without), _activated_ids(with_alert))
        self.assertEqual(without["budget_chars_used"], with_alert["budget_chars_used"])
        self.assertEqual(without["budget_overflowed"], with_alert["budget_overflowed"])


if __name__ == "__main__":
    unittest.main()
