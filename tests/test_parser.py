import json
import unittest

from core.parser import (
    build_export,
    merge_edited_entry,
    normalize_entry,
    parse_worldbook,
    tavern_only_signals,
)


class ParserTests(unittest.TestCase):
    def test_st_object_round_trip_preserves_unknown_fields(self):
        source = {
            "name": "TestBook",
            "extensions": {"vendor": "keep-me"},
            "entries": {
                "12": {
                    "uid": 12,
                    "key": ["Alice"],
                    "content": "An old note",
                    "custom_author_field": {"keep": True},
                }
            },
        }
        book = parse_worldbook(source, "test.json")
        self.assertEqual(book["format"], "st_entries_object")
        entry = book["entries"][0]["data"]
        entry["content"] = "Edited content"
        book["entries"][0]["data"] = entry
        exported = build_export(book)
        self.assertEqual(exported["entries"]["12"]["content"], "Edited content")
        self.assertEqual(exported["entries"]["12"]["custom_author_field"], {"keep": True})
        self.assertEqual(exported["extensions"], {"vendor": "keep-me"})

    def test_st_array_round_trip(self):
        source = {"name": "ArrayBook", "entries": [{"uid": 1, "key": ["x"], "content": "y"}]}
        book = parse_worldbook(source)
        self.assertEqual(book["format"], "st_entries_array")
        self.assertIsInstance(build_export(book)["entries"], list)

    def test_character_book_v2_normalization_and_export(self):
        source = {
            "name": "Card",
            "data": {
                "character_book": {
                    "name": "EmbeddedBook",
                    "scan_depth": 4,
                    "entries": [{
                        "id": "abc",
                        "keys": ["Riverport"],
                        "secondary_keys": ["Northland"],
                        "insertion_order": 150,
                        "content": "Old text",
                        "enabled": True,
                        "extensions": {"position": 4, "depth": 2, "use_probability": False, "vendor": "preserve"},
                    }],
                }
            },
        }
        book = parse_worldbook(source, "card.json")
        self.assertEqual(book["format"], "character_card_v2")
        raw = book["entries"][0]["data"]
        normalized = normalize_entry(raw)
        self.assertEqual(normalized["key"], ["Riverport"])
        self.assertEqual(normalized["keysecondary"], ["Northland"])
        self.assertEqual(normalized["order"], 150)
        self.assertEqual(normalized["position"], 4)
        self.assertFalse(normalized["useProbability"])
        normalized["key"] = ["Sunreach"]
        normalized["order"] = 220
        normalized["position"] = 1
        normalized["useProbability"] = True
        book["entries"][0]["data"] = merge_edited_entry(raw, normalized, True)
        exported = build_export(book)
        exported_entry = exported["data"]["character_book"]["entries"][0]
        self.assertEqual(exported_entry["keys"], ["Sunreach"])
        self.assertEqual(exported_entry["insertion_order"], 220)
        self.assertEqual(exported_entry["extensions"]["position"], 1)
        self.assertEqual(exported_entry["extensions"]["vendor"], "preserve")
        self.assertTrue(exported_entry["extensions"]["use_probability"])
        self.assertNotIn("useProbability", exported_entry["extensions"])

    def test_character_book_v2_standard_case_and_position_round_trip(self):
        source = {
            "spec": "chara_card_v2",
            "spec_version": "2.0",
            "data": {
                "name": "V2 Card",
                "character_book": {
                    "entries": [{
                        "id": 7,
                        "keys": ["Rose"],
                        "content": "A rose.",
                        "enabled": True,
                        "insertion_order": 100,
                        "case_sensitive": False,
                        "position": "before_char",
                        "extensions": {"third_party": {"keep": 1}},
                    }],
                },
            },
        }
        book = parse_worldbook(source, "v2.json")
        raw = book["entries"][0]["data"]
        edited = normalize_entry(raw)
        self.assertFalse(edited["caseSensitive"])
        self.assertEqual(edited["position"], "before_char")
        edited["caseSensitive"] = True
        edited["position"] = "after_char"
        book["entries"][0]["data"] = merge_edited_entry(raw, edited, True)
        output_entry = build_export(book)["data"]["character_book"]["entries"][0]
        self.assertTrue(output_entry["case_sensitive"])
        self.assertEqual(output_entry["position"], "after_char")
        self.assertEqual(output_entry["extensions"], {"third_party": {"keep": 1}})

    def test_character_book_v2_missing_position_defaults_to_after(self):
        # 酒馆 convertCharacterBook() 对缺省 position 走 after 分支。
        source = {"data": {"character_book": {"entries": [
            {"id": 1, "keys": ["Rose"], "content": "A rose.", "insertion_order": 10, "extensions": {}},
        ]}}}
        book = parse_worldbook(source, "v2.json")
        raw = book["entries"][0]["data"]
        self.assertEqual(normalize_entry(raw)["position"], "after_char")
        # 未配置的缺省位置不得被物化成酒馆专用信号，也不得写回源 JSON
        self.assertNotIn("position", tavern_only_signals(raw))
        self.assertNotIn("position", merge_edited_entry(raw, normalize_entry(raw), True))

    def test_character_book_v2_extension_position_wins_over_top_level_string(self):
        # 酒馆读取 extensions.position ?? 顶层 position，编辑视图必须一致。
        source = {"data": {"character_book": {"entries": [
            {"id": 2, "keys": ["Rose"], "content": "A rose.", "insertion_order": 10,
             "position": "after_char", "extensions": {"position": 0}},
        ]}}}
        book = parse_worldbook(source, "v2.json")
        raw = book["entries"][0]["data"]
        self.assertEqual(normalize_entry(raw)["position"], 0)
        edited = normalize_entry(raw)
        edited["position"] = "after_char"
        merged = merge_edited_entry(raw, edited, True)
        # 写回必须落在 extensions.position，且保持酒馆期望的数字枚举
        self.assertEqual(merged["extensions"]["position"], 1)
        self.assertEqual(merged["position"], "after_char")

    def test_bom_json(self):
        data = b'\xef\xbb\xbf{"name":"B","entries":{"1":{"uid":1,"key":["a"],"content":"b"}}}'
        self.assertEqual(parse_worldbook(data)["name"], "B")

    def test_character_book_uses_id_for_stable_editor_uid(self):
        source = {"data": {"character_book": {"entries": [
            {"id": "entry-42", "keys": ["Sunreach"], "content": "lore", "extensions": {}}
        ]}}}
        book = parse_worldbook(source, "card.json")
        self.assertEqual(book["entries"][0]["uid"], "entry-42")
        normalized = normalize_entry(book["entries"][0]["data"])
        normalized["uid"] = "entry-42"
        normalized["content"] = "changed"
        book["entries"][0]["data"] = merge_edited_entry(book["entries"][0]["data"], normalized, True)
        output = build_export(book)
        self.assertEqual(output["data"]["character_book"]["entries"][0]["id"], "entry-42")
        self.assertEqual(output["data"]["character_book"]["entries"][0]["content"], "changed")


    def test_runtime_scope_metadata_is_not_written_into_sillytavern_export(self):
        source = {
            "name": "Scoped Lore",
            "entries": [{"uid": 1, "key": ["Northstar"], "content": "A lore entry", "custom": "preserve"}],
        }
        book = parse_worldbook(source, "scoped.json")
        book["scope"] = {"mode": "selected", "target_umos": ["qq:GroupMessage:123"]}
        self.assertEqual(build_export(book), source)

    def test_st_entry_save_does_not_materialise_editor_defaults(self):
        original = {"uid": 1, "key": ["Alice"], "content": "old"}
        edited = normalize_entry(original)
        edited["comment"] = "Renamed"
        merged = merge_edited_entry(original, edited, character_book=False)
        self.assertEqual(merged["comment"], "Renamed")
        self.assertEqual(merged["uid"], 1)
        for field in (
            "position", "depth", "role", "sticky", "cooldown", "delay",
            "scanDepth", "caseSensitive", "matchWholeWords", "constant",
            "selective", "probability", "useProbability", "selectiveLogic",
        ):
            self.assertNotIn(field, merged, field)

    def test_st_entry_save_writes_only_changed_optional_fields(self):
        original = {"uid": 2, "key": ["Bob"], "content": "body"}
        edited = normalize_entry(original)
        edited["sticky"] = 3
        merged = merge_edited_entry(original, edited, character_book=False)
        self.assertEqual(merged["sticky"], 3)
        self.assertNotIn("cooldown", merged)
        self.assertNotIn("position", merged)

    def test_st_entry_save_persists_tavern_only_fields_when_changed(self):
        original = {"uid": 6, "key": ["Frank"], "content": "body"}
        edited = normalize_entry(original)
        edited["position"] = 4
        edited["depth"] = 2
        edited["role"] = 1
        edited["outletName"] = "Weather"
        edited["triggers"] = ["normal", "continue"]
        edited["automationId"] = "auto-1"
        edited["vectorized"] = True
        edited["characterFilter"] = {"isExclude": False, "names": ["Alice"], "tags": []}
        merged = merge_edited_entry(original, edited, character_book=False)
        self.assertEqual(merged["position"], 4)
        self.assertEqual(merged["depth"], 2)
        self.assertEqual(merged["role"], 1)
        self.assertEqual(merged["outletName"], "Weather")
        self.assertEqual(merged["triggers"], ["normal", "continue"])
        self.assertEqual(merged["automationId"], "auto-1")
        self.assertTrue(merged["vectorized"])
        self.assertEqual(merged["characterFilter"]["names"], ["Alice"])

    def test_character_book_v2_tavern_only_fields_use_snake_case_extensions(self):
        source = {"data": {"character_book": {"entries": [
            {"id": "e1", "keys": ["Sunreach"], "content": "lore", "extensions": {"third_party": {"keep": 1}}}
        ]}}}
        book = parse_worldbook(source, "card.json")
        raw = book["entries"][0]["data"]
        edited = normalize_entry(raw)
        edited["outletName"] = "Sidebar"
        edited["triggers"] = ["normal"]
        edited["automationId"] = "auto-2"
        edited["matchScenario"] = True
        book["entries"][0]["data"] = merge_edited_entry(raw, edited, True)
        exported = build_export(book)["data"]["character_book"]["entries"][0]
        self.assertEqual(exported["extensions"]["outlet_name"], "Sidebar")
        self.assertEqual(exported["extensions"]["triggers"], ["normal"])
        self.assertEqual(exported["extensions"]["automation_id"], "auto-2")
        self.assertTrue(exported["extensions"]["match_scenario"])
        self.assertEqual(exported["extensions"]["third_party"], {"keep": 1})
        # 未改动的酒馆专用字段不应被塞进 extensions
        self.assertNotIn("character_filter", exported["extensions"])
        self.assertNotIn("vectorized", exported["extensions"])

    def test_tavern_only_signals_detect_non_default_fields(self):
        from core.parser import tavern_only_signals

        self.assertEqual(tavern_only_signals({"uid": 1, "key": ["a"], "content": "b"}), [])
        self.assertEqual(tavern_only_signals({"position": 0, "depth": 4, "role": 0}), [])
        self.assertIn("position", tavern_only_signals({"position": 2}))
        self.assertIn("position", tavern_only_signals({"position": "after_char"}))
        self.assertIn("depth", tavern_only_signals({"depth": 2}))
        self.assertIn("role", tavern_only_signals({"role": 1}))
        self.assertIn("outletName", tavern_only_signals({"outletName": "Sidebar"}))
        self.assertIn("triggers", tavern_only_signals({"triggers": ["normal"]}))
        self.assertIn("automationId", tavern_only_signals({"automationId": "auto-1"}))
        # 0.6.0 起 `vectorized` 是**真实生效**的字段（只有勾选它的条目才建向量
        # 索引），因此不再属于「酒馆专用 / 不生效」信号。
        self.assertNotIn("vectorized", tavern_only_signals({"vectorized": True}))
        self.assertIn("matchScenario", tavern_only_signals({"matchScenario": True}))
        self.assertIn(
            "characterFilter",
            tavern_only_signals({"characterFilter": {"isExclude": False, "names": ["Alice"], "tags": []}}),
        )
        # V2 把酒馆专用字段放在 extensions 里，也要能识别
        self.assertIn(
            "outletName",
            tavern_only_signals({"extensions": {"outlet_name": "Sidebar"}}),
        )

    def test_match_sources_and_triggers_write_canonical_names(self):
        """UI 写入的键必须是规范名：V2 落 extensions snake_case，ST 保持顶层。

        回归背景：前端曾把六个匹配来源键全部压成 ``m``，也会把 triggers
        的枚举值截成首字母，这里从 parser 侧固定正确语义。
        """
        original = {
            "keys": ["k"], "content": "x", "enabled": True,
            "insertion_order": 100, "extensions": {"vendor": "keep"},
        }
        view = normalize_entry(original)
        view["matchScenario"] = True
        view["triggers"] = ["impersonate"]

        merged = merge_edited_entry(original, dict(view), True)
        self.assertIs(merged["extensions"]["match_scenario"], True)
        self.assertEqual(merged["extensions"]["triggers"], ["impersonate"])
        self.assertEqual(merged["extensions"]["vendor"], "keep")
        # 不得出现被截断的脏键
        self.assertNotIn("m", merged)
        self.assertNotIn("m", merged["extensions"])

        st_original = {"uid": 1, "key": ["k"], "content": "x"}
        st_view = normalize_entry(st_original)
        st_view["matchScenario"] = True
        st_view["triggers"] = ["impersonate"]
        st_merged = merge_edited_entry(st_original, dict(st_view), False)
        self.assertIs(st_merged["matchScenario"], True)
        self.assertEqual(st_merged["triggers"], ["impersonate"])
        self.assertNotIn("m", st_merged)
        # ST 不应把 canonical 键改写成 V2 的 snake_case 容器
        self.assertNotIn("match_scenario", st_merged)

    def test_st_entry_save_keeps_existing_optional_fields(self):
        original = {"uid": 3, "key": ["Carol"], "content": "body", "depth": 8, "position": 4}
        edited = normalize_entry(original)
        merged = merge_edited_entry(original, edited, character_book=False)
        self.assertEqual(merged["depth"], 8)
        self.assertEqual(merged["position"], 4)

    def test_st_entry_save_preserves_unknown_fields(self):
        original = {"uid": 4, "key": ["Dave"], "content": "old", "custom_author_field": {"keep": True}}
        edited = normalize_entry(original)
        edited["content"] = "new"
        merged = merge_edited_entry(original, edited, character_book=False)
        self.assertEqual(merged["content"], "new")
        self.assertEqual(merged["custom_author_field"], {"keep": True})

    def test_st_entry_save_round_trips_through_export(self):
        source = {"name": "Book", "entries": [{"uid": 5, "key": ["Eve"], "content": "old"}]}
        book = parse_worldbook(source, "book.json")
        raw = book["entries"][0]["data"]
        edited = normalize_entry(raw)
        edited["comment"] = "memo"
        book["entries"][0]["data"] = merge_edited_entry(raw, edited, False)
        exported = build_export(book)
        self.assertEqual(exported["entries"][0]["content"], "old")
        self.assertEqual(exported["entries"][0]["comment"], "memo")
        self.assertEqual(set(exported["entries"][0]), {"uid", "key", "content", "comment"})

    def test_empty_worldbook_is_allowed(self):
        book = parse_worldbook({"name": "Empty", "entries": []})
        self.assertEqual(book["entries"], [])
        self.assertEqual(build_export(book)["entries"], [])


if __name__ == "__main__":
    unittest.main()
