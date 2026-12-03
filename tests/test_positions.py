"""Position resolution and block ordering tests.

``respect_position_order`` only reorders entries inside the single injected
text block; it is not prompt-slot parity. These tests lock down the mapping,
the Character Book V2 quirks and the Outlet skip rule.
"""
from __future__ import annotations

import unittest

from core.positions import (
    OUTLET_BUCKET,
    POSITION_AFTER,
    POSITION_AN_BOTTOM,
    POSITION_AN_TOP,
    POSITION_AT_DEPTH,
    POSITION_BEFORE,
    POSITION_EM_BOTTOM,
    POSITION_EM_TOP,
    POSITION_OUTLET,
    UNKNOWN_POSITION_BUCKET,
    V2_DEFAULT_POSITION,
    entry_position,
    order_block,
    position_bucket,
)


def _item(uid: str, entry: dict, book_id: str = "b1") -> dict:
    return {"uid": uid, "entry": entry, "book_id": book_id}


class PositionResolutionTests(unittest.TestCase):
    def test_st_numeric_position_is_used_directly(self):
        self.assertEqual(entry_position({"position": 0}), POSITION_BEFORE)
        self.assertEqual(entry_position({"position": 4}), POSITION_AT_DEPTH)
        self.assertEqual(entry_position({"position": 7}), POSITION_OUTLET)
        self.assertEqual(entry_position({}), POSITION_BEFORE)

    def test_v2_string_position_mapping_matches_sillytavern(self):
        v2 = True
        self.assertEqual(entry_position({"position": "before_char"}, v2), POSITION_BEFORE)
        self.assertEqual(entry_position({"position": "after_char"}, v2), POSITION_AFTER)
        # convertCharacterBook() maps anything that is not before_char to after
        self.assertEqual(entry_position({"position": "before_system"}, v2), POSITION_AFTER)
        self.assertEqual(entry_position({"position": "unknown_value"}, v2), V2_DEFAULT_POSITION)

    def test_v2_missing_position_defaults_to_after(self):
        self.assertEqual(V2_DEFAULT_POSITION, POSITION_AFTER)
        self.assertEqual(entry_position({}, True), POSITION_AFTER)

    def test_v2_extension_position_overrides_top_level_string(self):
        entry = {"position": "after_char", "extensions": {"position": 0}}
        self.assertEqual(entry_position(entry, True), POSITION_BEFORE)
        # 顶层数字同样让位给 extensions.position
        self.assertEqual(entry_position({"position": 5, "extensions": {"position": 3}}, True), 3)
        # ST 格式不读 extensions.position
        self.assertEqual(entry_position({"extensions": {"position": 0}}), POSITION_BEFORE)

    def test_buckets_keep_direction_between_paired_positions(self):
        self.assertLess(position_bucket(POSITION_EM_TOP), position_bucket(POSITION_EM_BOTTOM))
        self.assertLess(position_bucket(POSITION_AN_TOP), position_bucket(POSITION_AN_BOTTOM))
        self.assertLess(position_bucket(POSITION_BEFORE), position_bucket(POSITION_AFTER))
        self.assertLess(position_bucket(POSITION_AN_BOTTOM), position_bucket(POSITION_AT_DEPTH))
        self.assertEqual(position_bucket(POSITION_OUTLET), OUTLET_BUCKET)
        self.assertEqual(position_bucket(99), UNKNOWN_POSITION_BUCKET)


class BlockOrderingTests(unittest.TestCase):
    def test_disabled_keeps_input_order_untouched(self):
        items = [
            _item("a", {"order": 200, "position": 4}),
            _item("b", {"order": 10, "position": 0}),
        ]
        self.assertEqual([x["uid"] for x in order_block(items, {}, enabled=False)], ["a", "b"])

    def test_enabled_sorts_by_position_bucket_then_order(self):
        items = [
            _item("depth", {"order": 1, "position": 4}),
            _item("before", {"order": 99, "position": 0}),
            _item("after", {"order": 5, "position": 1}),
            _item("em_top", {"order": 50, "position": 5}),
        ]
        result = order_block(items, {"b1": "st_entries_array"}, enabled=True)
        self.assertEqual([x["uid"] for x in result], ["before", "after", "em_top", "depth"])

    def test_same_bucket_falls_back_to_order_then_activation_index(self):
        items = [
            _item("c", {"order": 100, "position": 0}),
            _item("b", {"order": 50, "position": 0}),
            _item("a", {"order": 50, "position": 0}),
        ]
        items[1]["activation_index"] = 0
        items[2]["activation_index"] = 1
        result = order_block(items, {"b1": "st_entries_array"}, enabled=True)
        # 同桶同 order 时按 -activation_index：后激活的排在前面
        self.assertEqual([x["uid"] for x in result], ["a", "b", "c"])

    def test_outlet_entries_are_skipped(self):
        items = [
            _item("normal", {"order": 10, "position": 0}),
            _item("outlet", {"order": 1, "position": 7, "outletName": "Sidebar"}),
        ]
        result = order_block(items, {"b1": "st_entries_array"}, enabled=True)
        self.assertEqual([x["uid"] for x in result], ["normal"])

    def test_outlet_can_be_kept_when_skip_is_disabled(self):
        items = [_item("outlet", {"order": 1, "position": 7})]
        result = order_block(items, {"b1": "st_entries_array"}, enabled=True, skip_outlets=False)
        self.assertEqual([x["uid"] for x in result], ["outlet"])

    def test_character_book_flag_comes_from_book_format(self):
        items = [
            _item("v2_default", {"order": 10}, book_id="v2"),
            _item("st_default", {"order": 20}, book_id="st"),
        ]
        formats = {"v2": "character_card_v2", "st": "st_entries_array"}
        result = order_block(items, formats, enabled=True)
        # V2 缺省 position 视为 after（1），ST 缺省视为 before（0）
        self.assertEqual([x["uid"] for x in result], ["st_default", "v2_default"])

    def test_unknown_position_is_skipped_when_enabled(self):
        # ST 渲染 switch 的 default 分支是空的，未知 position 不进入提示词。
        items = [
            _item("weird", {"order": 1, "position": 42}),
            _item("normal", {"order": 99, "position": 0}),
        ]
        skipped: list[tuple[str, int]] = []
        result = order_block(
            items, {"b1": "st_entries_array"}, enabled=True,
            on_skip=lambda reason, item, position: skipped.append((reason, position)),
        )
        self.assertEqual([x["uid"] for x in result], ["normal"])
        self.assertEqual(skipped, [("unknown_position", 42)])

    def test_unknown_position_survives_when_ordering_is_disabled(self):
        items = [
            _item("weird", {"order": 1, "position": 42}),
            _item("normal", {"order": 99, "position": 0}),
        ]
        result = order_block(items, {"b1": "st_entries_array"}, enabled=False)
        self.assertEqual([x["uid"] for x in result], ["weird", "normal"])

    def test_activation_set_is_preserved(self):
        items = [_item(str(i), {"order": i, "position": 0}) for i in range(5)]
        result = order_block(items, {"b1": "st_entries_array"}, enabled=True)
        self.assertEqual(sorted(x["uid"] for x in result), sorted(x["uid"] for x in items))


if __name__ == "__main__":
    unittest.main()
