"""审核报告 BUG-1 / BUG-2 / BUG-7 / BUG-11 / BUG-17 的回归测试。

这些都是「用户操作看起来成功、但数据没按预期落盘」或「导入即产生不可操作
数据」的缺陷，静态断言抓不到，必须走真实的解析与合并路径。
"""
from __future__ import annotations

import json
import unittest

from core.parser import (
    merge_edited_entry,
    normalize_entry,
    parse_worldbook,
    set_entry_disabled,
)


def _parse(entries: list[dict], *, v2: bool = False) -> dict:
    if v2:
        payload = {
            "spec": "chara_card_v2",
            "data": {"name": "书", "character_book": {"entries": entries}},
        }
    else:
        payload = {"name": "书", "entries": entries}
    return parse_worldbook(json.dumps(payload).encode("utf-8"), "t.json")


class UidResolutionTests(unittest.TestCase):
    """BUG-7：``uid: null`` 与重复 uid 都会让条目无法被单独操作。"""

    def test_null_uid_falls_back_to_index(self):
        book = _parse([{"uid": None, "key": ["a"], "content": "1"},
                       {"uid": None, "key": ["b"], "content": "2"}])
        self.assertEqual([item["uid"] for item in book["entries"]], ["0", "1"])

    def test_duplicate_uid_is_disambiguated(self):
        book = _parse([{"uid": 0, "key": ["a"], "content": "1"},
                       {"uid": 0, "key": ["b"], "content": "2"},
                       {"uid": 0, "key": ["c"], "content": "3"}])
        uids = [item["uid"] for item in book["entries"]]
        self.assertEqual(len(set(uids)), 3, uids)
        self.assertEqual(uids[0], "0")
        # 后缀形式稳定可预测，便于用户理解
        self.assertEqual(uids[1], "0#2")
        self.assertEqual(uids[2], "0#3")

    def test_empty_string_uid_falls_back(self):
        book = _parse([{"uid": "   ", "key": ["a"], "content": "1"}])
        self.assertEqual(book["entries"][0]["uid"], "0")

    def test_object_form_source_key_is_kept_as_fallback(self):
        payload = {"name": "书", "entries": {"aa": {"key": ["a"], "content": "1"}}}
        book = parse_worldbook(json.dumps(payload).encode("utf-8"), "t.json")
        self.assertEqual(book["entries"][0]["uid"], "aa")
        self.assertEqual(book["entries"][0]["source_key"], "aa")

    def test_payload_is_not_rewritten(self):
        """消歧只改内部 uid，条目本体必须原样保留以便无损导出。"""
        book = _parse([{"uid": 0, "key": ["a"], "content": "1"},
                       {"uid": 0, "key": ["b"], "content": "2"}])
        self.assertEqual(book["entries"][1]["data"]["uid"], 0)


class V2DisableCleanupTests(unittest.TestCase):
    """BUG-2：V2 条目残留的 ST ``disable`` 会让「启用」操作失效。"""

    def test_re_enabling_a_v2_entry_drops_stale_disable(self):
        original = {"id": 0, "keys": ["甲"], "content": "x",
                    "enabled": False, "disable": True}
        merged = merge_edited_entry(original, {"disable": False, "enabled": True}, True)
        self.assertIs(merged["enabled"], True)
        self.assertNotIn("disable", merged)
        # entry_disabled 以 disable 优先，所以「启用」必须真的生效
        self.assertFalse(_disabled(merged, True))

    def test_disabling_a_v2_entry_also_drops_stale_disable(self):
        original = {"id": 0, "keys": ["甲"], "content": "x",
                    "enabled": True, "disable": False}
        merged = merge_edited_entry(original, {"disable": True}, True)
        self.assertIs(merged["enabled"], False)
        self.assertNotIn("disable", merged)
        self.assertTrue(_disabled(merged, True))

    def test_plain_st_entry_keeps_disable_field(self):
        """普通 ST 书籍的权威字段就是 disable，不能被删掉。"""
        original = {"key": ["甲"], "content": "x", "disable": True}
        merged = merge_edited_entry(original, {"disable": False}, False)
        self.assertIn("disable", merged)
        self.assertIs(merged["disable"], False)

    def test_matches_set_entry_disabled_contract(self):
        """两条写入路径必须产出同样的形状。"""
        base = {"id": 0, "keys": ["甲"], "content": "x", "enabled": False, "disable": True}
        via_helper = dict(base)
        set_entry_disabled(via_helper, False, True)
        via_merge = merge_edited_entry(base, {"disable": False}, True)
        for doc in (via_helper, via_merge):
            self.assertIs(doc["enabled"], True)
            self.assertNotIn("disable", doc)


def _disabled(data: dict, character_book: bool) -> bool:
    from core.parser import entry_disabled

    return entry_disabled(data, character_book)


class V2PositionTests(unittest.TestCase):
    """BUG-1：V2 位置编辑不应被静默丢弃或被压成 1。"""

    def _original(self, **extra):
        return {"id": 0, "keys": ["甲"], "content": "x", "position": "before_char", **extra}

    def test_string_positions_are_written_verbatim(self):
        for value in ("after_char", "before_system"):
            with self.subTest(value=value):
                merged = merge_edited_entry(self._original(), {"position": value}, True)
                self.assertEqual(merged["position"], value)

    def test_numeric_position_on_string_top_level_is_expressed(self):
        # 0/1 能映射到 V2 字符串
        merged = merge_edited_entry(self._original(), {"position": 1}, True)
        self.assertEqual(merged["position"], "after_char")

    def test_extended_numeric_position_goes_to_extensions(self):
        # 2..7 无法用 V2 顶层字符串表达，必须落到 extensions.position 而不是被丢弃
        merged = merge_edited_entry(self._original(), {"position": 4}, True)
        self.assertEqual(merged["extensions"]["position"], 4)

    def test_numeric_string_is_converted_to_number_not_flattened(self):
        # 旧实现把 "4" 压成 1
        original = self._original(extensions={"position": 0})
        merged = merge_edited_entry(original, {"position": "4"}, True)
        self.assertEqual(merged["extensions"]["position"], 4)

    def test_extension_position_keeps_numeric_string_semantics(self):
        original = self._original(extensions={"position": 0})
        merged = merge_edited_entry(original, {"position": "after_char"}, True)
        self.assertEqual(merged["extensions"]["position"], 1)


class GroupScoringSpecTests(unittest.TestCase):
    """BUG-11：``useGroupScoring`` 是三态，不能当二态 bool 处理。"""

    def test_spec_declares_tri_state(self):
        from core.field_spec import SPEC_BY_KEY

        spec = SPEC_BY_KEY["useGroupScoring"]
        self.assertEqual(spec["type"], "bool|null")
        self.assertIsNone(spec["default"])

    def test_normalize_exposes_none_for_unconfigured(self):
        self.assertIsNone(normalize_entry({"key": ["x"]})["useGroupScoring"])

    def test_normalize_exposes_group_override_default_false(self):
        self.assertIs(normalize_entry({"key": ["x"]})["groupOverride"], False)

    def test_spec_defaults_match_normalize_output(self):
        """元数据表与 normalize 输出不能漂移。"""
        from core.field_spec import FIELD_SPECS

        blank = normalize_entry({})
        for spec in FIELD_SPECS:
            key = spec["key"]
            if key == "uid":
                continue
            self.assertIn(key, blank, key)
            self.assertEqual(blank[key], spec["default"], key)


class MixedEntryTests(unittest.TestCase):
    """BUG-17：非 V2 容器里的 V2 形状条目也要走差异合并。"""

    def test_v2_shaped_entry_does_not_materialise_all_defaults(self):
        original = {"keys": ["甲"], "secondary_keys": [], "content": "x"}
        merged = merge_edited_entry(original, normalize_entry(original), False)
        extensions = merged.get("extensions") or {}
        # 用户没改任何东西，不应该凭空写出整张默认值表
        self.assertNotIn("sticky", extensions)
        self.assertNotIn("cooldown", extensions)
        self.assertNotIn("probability", extensions)


if __name__ == "__main__":
    unittest.main()
