"""Field metadata table tests.

The table in ``core/field_spec.py`` is the single source of truth for which
editor section a field belongs to and whether AstrBot executes it. These tests
lock that contract down so a frontend/backend drift is caught statically.
"""
from __future__ import annotations

import unittest
from pathlib import Path

from core.field_spec import (
    EFFECTS,
    FIELD_SPECS,
    PARTIAL_KEYS,
    SECTIONS,
    SPEC_BY_KEY,
    TAVERN_ONLY_KEYS,
    V2_EXTENSION_KEYS,
    field_spec_payload,
)
from core.parser import normalize_entry, tavern_only_signals

ROOT = Path(__file__).resolve().parents[1]


class FieldSpecTests(unittest.TestCase):
    def test_keys_are_unique_and_vocabulary_is_valid(self):
        keys = [spec["key"] for spec in FIELD_SPECS]
        self.assertEqual(len(keys), len(set(keys)))
        for spec in FIELD_SPECS:
            self.assertIn(spec["section"], SECTIONS, spec["key"])
            self.assertIn(spec["effect"], EFFECTS, spec["key"])
            self.assertTrue(spec["label"], spec["key"])

    def test_tavern_only_keys_are_the_noop_fields(self):
        expected = tuple(spec["key"] for spec in FIELD_SPECS if spec["effect"] == "noop")
        self.assertEqual(TAVERN_ONLY_KEYS, expected)
        for key in (
            "depth", "role", "outletName", "characterFilter",
            "triggers", "automationId",
            "matchCharacterDescription", "matchScenario",
        ):
            self.assertIn(key, TAVERN_ONLY_KEYS)
        for key in ("order", "probability", "sticky", "cooldown", "delay",
                    "groupWeight", "ignoreBudget", "excludeRecursion",
                    # 0.6.0 起 vectorized 真正生效：只有勾选它的条目才会被建
                    # 向量索引并参与语义召回，所以不再是 tavern-only。
                    "vectorized"):
            self.assertNotIn(key, TAVERN_ONLY_KEYS)

    def test_vectorized_is_live(self):
        # 逐条开关必须标记为 live：UI 上不能显示「不生效」徽章。
        spec = next(item for item in FIELD_SPECS if item["key"] == "vectorized")
        self.assertEqual(spec["effect"], "live")

    def test_vectorized_lives_in_the_live_section(self):
        """`vectorized` 必须放在 `live` 区，不能留在 `tavern` 区。

        只把 ``effect`` 改成 ``live`` 是不够的：前端按 ``section`` 分组渲染，
        ``tavern`` 区顶部挂着「酒馆专用 · 可能不生效」的折叠横幅。一个真正生效的
        核心开关藏在那里，用户会以为勾了没用 —— 于是永远建不出索引。
        """
        self.assertEqual(
            SPEC_BY_KEY["vectorized"]["section"], "live",
            "vectorized 又回到了 tavern 区（会被「可能不生效」横幅罩住）",
        )
        # 顺带钉住不变量：tavern 区里不该再出现任何 live 字段。
        live_in_tavern = [
            spec["key"] for spec in FIELD_SPECS
            if spec["section"] == "tavern" and spec["effect"] == "live"
        ]
        self.assertEqual(
            live_in_tavern, [],
            f"tavern 区出现了实际生效的字段：{live_in_tavern}",
        )

    def test_position_is_partial_not_noop(self):
        # position 只影响块内相对顺序，因此标记为 partial，而不是完全生效
        self.assertEqual(SPEC_BY_KEY["position"]["effect"], "partial")
        self.assertIn("position", PARTIAL_KEYS)
        self.assertNotIn("position", TAVERN_ONLY_KEYS)
        # depth / role 仍然完全无效
        self.assertEqual(SPEC_BY_KEY["depth"]["effect"], "noop")
        self.assertEqual(SPEC_BY_KEY["role"]["effect"], "noop")

    def test_every_noop_field_can_be_read_from_normalized_entries(self):
        for key in TAVERN_ONLY_KEYS:
            self.assertIn(key, normalize_entry({}), key)
        # V2 extensions resolve through the same canonical names.
        for key in TAVERN_ONLY_KEYS:
            extension = V2_EXTENSION_KEYS.get(key)
            if not extension:
                continue
            probe = {"extensions": {extension: "__probe__"}}
            self.assertIn(key, normalize_entry(probe), key)

    def test_signals_follow_the_metadata_table(self):
        self.assertEqual(tavern_only_signals({"uid": 1, "key": ["a"], "content": "b"}), [])
        for key in TAVERN_ONLY_KEYS:
            self.assertIn(key, tavern_only_signals({key: "__probe__"}, respect_position_order=True), key)
        # position 只有开关关闭时才计入酒馆专用提示
        self.assertIn("position", tavern_only_signals({"position": 2}))
        self.assertNotIn("position", tavern_only_signals({"position": 2}, respect_position_order=True))

    def test_payload_is_json_serialisable(self):
        payload = field_spec_payload()
        self.assertEqual(payload["sections"], list(SECTIONS))
        self.assertEqual(len(payload["fields"]), len(FIELD_SPECS))
        self.assertEqual(
            {item["key"] for item in payload["fields"]},
            set(SPEC_BY_KEY),
        )

    def test_frontend_editor_reuses_the_same_classification(self):
        js = (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")
        # 前端必须通过 fields API / FIELD_KEYS 查询 effect，而不是自建第二份名单
        self.assertIn('bridge.apiGet("fields")', js)
        self.assertIn("function fieldEffect(id, fallbackSection)", js)
        self.assertIn("state.fieldSpecs", js)
        for key in ("ePosition", "eOutlet", "eCharFilter", "eTriggers", "eVectorized"):
            self.assertIn(key, js)


if __name__ == "__main__":
    unittest.main()
