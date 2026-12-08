"""v0.4.2 全量复审（`dev/docs/audit_report_v0_4_2_full_review.md`）的回归测试。

对应裁决见 `dev/docs/OBJECTIONS-2026-11-23-full-review.md` 的 6 项异议最终决策表
（O-1 ~ O-6）。一个断言点锁一条边界，每个断言都做过「去掉修复即变红」的
变异验证。

设计原则：断言**用户可观察的读回结果**（`normalize_entry()` 的输出），
而不是「某个键必须消失」。同一个语义在 V2 里有多处合法存储位
（顶层驼峰 / 顶层蛇形 / `extensions`），断言具体键名会把实现细节锁死。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest import mock

from core import matcher, runtime
from core.exporter import _UNSAFE_NAME_CHARS, write_export_zip
from core.parser import (
    V2_EXTENSION_MAP,
    build_export,
    merge_edited_entry,
    normalize_entry,
    normalize_entry_frozen,
    numeric_position,
    parse_worldbook,
)
from core.positions import entry_position, order_block
from core.storage import WorldInfoStore

from tests.match_test_support import load_plugin_module, make_logger

ROOT = Path(__file__).resolve().parents[1]
_module = load_plugin_module()


# ---------------------------------------------------------------------------
# P1-1 / O-4 · 顶层蛇形扩展字段不得遮蔽编辑结果（遍历真实扩展表）
# ---------------------------------------------------------------------------

_BOOL_FIELDS = frozenset({
    "preventRecursion", "excludeRecursion", "delayUntilRecursion", "caseSensitive",
    "matchWholeWords", "useRegex", "useProbability", "useGroupScoring",
    "ignoreBudget", "vectorized", "matchCharacterDescription",
    "matchCharacterPersonality", "matchScenario", "matchPersonaDescription",
    "matchCharacterDepthPrompt", "matchCreatorNotes",
})
_TEXT_FIELDS = frozenset({"role", "group", "outletName", "automationId", "selectiveLogic"})


def old_value_for(canonical: str):
    """给每个扩展字段一个合法的「旧值」，且与 `new_value_for` 语义不同。"""
    if canonical in _BOOL_FIELDS:
        return True
    if canonical in _TEXT_FIELDS:
        return "system" if canonical == "role" else "old-text"
    return 3


def new_value_for(canonical: str):
    if canonical in _BOOL_FIELDS:
        return False
    if canonical in _TEXT_FIELDS:
        return "user" if canonical == "role" else "new-text"
    return 8


def same_value(canonical: str, read_back, expected) -> bool:
    """按字段语义比较读回值（`position` 会被归一成数字枚举）。"""
    if canonical == "position":
        return numeric_position(read_back) == numeric_position(expected)
    if canonical in _BOOL_FIELDS:
        return bool(read_back) is bool(expected)
    if canonical in _TEXT_FIELDS:
        return str(read_back) == str(expected)
    try:
        return int(read_back) == int(expected)
    except (TypeError, ValueError):  # pragma: no cover - 只在类型意外时触发
        return read_back == expected


class TopLevelSnakeAliasShadowTests(unittest.TestCase):
    """混合 V2 条目把 ST 键写在**顶层**时，只清 canonical 不够。

    ``normalize_entry()`` 的读取顺序是「顶层优先，再回退 extensions」。
    用户改了 ``groupWeight``、写回 ``extensions.group_weight`` 后，如果顶层
    还留着旧的 ``group_weight``，读回来仍是旧值 —— 看起来像「保存没生效」。

    用例直接遍历 `V2_EXTENSION_MAP`（O-4 明确要求）：以后新增字段时这条
    回归自动覆盖，不用人工补测试。
    """

    def _assert_single_truth(self, merged, canonical, target):
        ext = merged.get("extensions") or {}
        if target in ext:
            self.assertTrue(
                same_value(canonical, ext[target], new_value_for(canonical)),
                f"extensions.{target} 仍是旧值 {ext[target]!r}",
            )
        if target != canonical and target in merged:
            self.assertTrue(
                same_value(canonical, merged[target], new_value_for(canonical)),
                f"顶层 {target} 仍是旧值 {merged[target]!r}",
            )

    def test_every_snake_target_reads_back_after_edit(self):
        checked = 0
        for canonical, target in V2_EXTENSION_MAP.items():
            if target == canonical:
                continue  # 同名键走 canonical 那条路径，下面单独覆盖
            with self.subTest(canonical=canonical, target=target):
                original = {
                    "id": 7, "keys": ["alpha"], "comment": "c", "content": "x",
                    # 第三方导出常见形态：ST 键直接躺在条目顶层。
                    target: old_value_for(canonical),
                    "extensions": {},
                }
                edited = {"comment": "c", canonical: new_value_for(canonical)}
                merged = merge_edited_entry(original, edited, True)
                read_back = normalize_entry(merged, character_book=True).get(canonical)
                self.assertTrue(
                    same_value(canonical, read_back, new_value_for(canonical)),
                    f"顶层 {target} 遮蔽了 {canonical}：读到 {read_back!r}",
                )
                # extensions / 顶层也不允许留一个矛盾的旧值。
                self._assert_single_truth(merged, canonical, target)
                checked += 1
        self.assertEqual(checked, 21, "extension_map 里应有 21 个 target != canonical")

    def test_same_name_targets_read_back_after_edit(self):
        """`position` / `vectorized` 等 target == canonical 的字段同样要读回。"""
        for canonical, target in V2_EXTENSION_MAP.items():
            if target != canonical:
                continue
            with self.subTest(canonical=canonical):
                original = {"id": 1, "keys": ["a"], "comment": "c", "extensions": {}}
                edited = {"comment": "c", canonical: new_value_for(canonical)}
                merged = merge_edited_entry(original, edited, True)
                read_back = normalize_entry(merged, character_book=True).get(canonical)
                self.assertTrue(
                    same_value(canonical, read_back, new_value_for(canonical)),
                    f"{canonical} 未写入：读到 {read_back!r}",
                )

    def test_untouched_top_level_field_is_preserved(self):
        """只清用户真改过的字段：没碰过的顶层数据必须原样保留。"""
        original = {
            "id": 1, "keys": ["a"], "comment": "c",
            "group_weight": 5, "scan_depth": 9, "extensions": {},
        }
        merged = merge_edited_entry(original, {"comment": "c", "groupWeight": 77}, True)
        self.assertEqual(merged.get("scan_depth"), 9, "未编辑的顶层字段被误删")
        self.assertEqual(
            normalize_entry(merged, character_book=True).get("groupWeight"), 77
        )


# ---------------------------------------------------------------------------
# P1-2 / O-1 · scanDepth 按「消息槽位」计数
# ---------------------------------------------------------------------------


class ScanSlotSemanticsTests(unittest.TestCase):
    """空消息不占位会让 `scanDepth` 窗口整体前移一条。

    旧实现把空文本消息直接丢掉，于是「深 3」实际看到的是 3 条**有文本**的
    消息 —— 用户设定的窗口边界变了。新语义：一个消息槽位一个段，空文本也
    留一个空串占位；顺序是**历史在前、本轮在尾**。
    """

    def _req(self, contexts, prompt):
        return SimpleNamespace(contexts=contexts, prompt=prompt)

    def test_empty_message_keeps_its_slot(self):
        req = self._req(
            [
                {"role": "user", "content": "老消息"},
                {"role": "assistant", "content": ""},  # 空槽位
            ],
            "secret_word",
        )
        segments, count = runtime.build_scan_segments(req, 3, False, "我")
        self.assertEqual(segments, ["老消息", "", "secret_word"])
        self.assertEqual(count, 3)

    def test_scan_depth_two_keeps_one_history_slot(self):
        req = self._req(
            [
                {"role": "user", "content": "太老的消息"},
                {"role": "assistant", "content": ""},  # 空槽位仍占位
            ],
            "secret_word",
        )
        segments, _ = runtime.build_scan_segments(req, 2, False, "我")
        self.assertEqual(segments, ["", "secret_word"])

    def test_history_first_current_message_at_tail(self):
        """O-1 切片顺序核对：历史在前、本轮在尾。"""
        req = self._req([{"role": "user", "content": "secret_word"}], "")
        segments, count = runtime.build_scan_segments(req, 2, False, "我")
        self.assertEqual(segments, ["secret_word", ""])
        self.assertEqual(count, 1)
        req2 = self._req([], "secret_word")
        self.assertEqual(
            runtime.build_scan_segments(req2, 2, False, "我")[0], ["secret_word"]
        )

    def test_scan_depth_zero_sees_nothing(self):
        req = self._req([{"role": "user", "content": "a"}], "b")
        self.assertEqual(runtime.build_scan_segments(req, 0, False, "我")[0], [])

    def test_scan_depth_one_sees_only_the_current_message(self):
        """深 1 只扫本轮 —— 旧的「丢空消息」写法会退到上一轮并误触发。"""
        req = self._req([{"role": "user", "content": "上一轮的关键词"}], "")
        self.assertEqual(runtime.build_scan_segments(req, 1, False, "我")[0], [""])


# ---------------------------------------------------------------------------
# P2-1 / O-2 · forced 分支的 secondary 与 sticky 延迟层级
# ---------------------------------------------------------------------------


class ForcedBranchTests(unittest.TestCase):
    def test_forced_entry_reports_secondary_hits(self):
        entry = {"uid": 1, "key": ["alpha"], "keysecondary": ["beta"],
                 "selective": True, "constant": True, "content": "ok"}
        self.assertEqual(
            matcher.entry_matches(entry, "alpha beta"), (True, 2, ["alpha", "beta"])
        )

    def test_forced_entry_without_selective_skips_secondary(self):
        entry = {"uid": 1, "key": ["alpha"], "keysecondary": ["beta"],
                 "selective": False, "constant": True, "content": "ok"}
        self.assertEqual(matcher.entry_matches(entry, "alpha beta"), (True, 1, ["alpha"]))

    def test_sticky_forced_entry_does_not_raise_delay_level(self):
        """O-2 / L-5：sticky 强制条目的 `delayUntilRecursion` 不得抬高扫描层数。

        Sticky 复活的条目由 `apply_timed_effects()` 打上
        `_worldinfo_sticky_forced`，它的 `delayUntilRecursion` 早已生效过，
        再算进 `pending_delay_levels` 会让引擎多跑一整轮全库扫描。

        实测用例（三个条目：普通 / delay=1 / delay=2 且 sticky 强制）：
        修复后 ``passes == 3``，去掉守卫后变成 ``4``。走真实
        `scan_worldbooks()`，不是复述那段推导式。
        """

        def build(forced: bool) -> list[dict]:
            entries = []
            for uid, (delay_until, is_forced) in enumerate(
                ((0, False), (1, False), (2, forced))
            ):
                raw = {"uid": uid, "key": ["trigger"], "content": f"c{uid}"}
                if delay_until:
                    raw["delayUntilRecursion"] = delay_until
                if is_forced:
                    raw["sticky"] = 2
                runtime_data = normalize_entry(dict(raw))
                if is_forced:
                    runtime_data["_worldinfo_sticky_forced"] = True
                entries.append(
                    {"uid": uid, "data": raw, "_runtime_data": runtime_data}
                )
            return entries

        def passes(forced: bool) -> int:
            book = {"id": "b", "name": "B", "enabled": True, "entries": build(forced)}
            return matcher.scan_worldbooks([book], ["trigger"], recursive=True)["passes"]

        self.assertEqual(passes(True), 3, "sticky 强制条目被算进了延迟层级，多跑一轮")
        # 对照：同一条目未强制时，它自己的 delay=2 必须真实生效（多跑若干轮）。
        self.assertGreater(passes(False), passes(True))

    def test_sticky_forced_entry_still_skips_delay_blocking(self):
        """不是所有 delay 都要被剥掉：sticky 条目自身永远不被 delay 阻挡。"""
        runtime_data = normalize_entry({
            "uid": 0, "key": ["trigger"], "content": "lore",
            "sticky": 2, "delayUntilRecursion": 9,
        })
        runtime_data["_worldinfo_sticky_forced"] = True
        self.assertTrue(matcher.entry_matches(runtime_data, "trigger")[0])


# ---------------------------------------------------------------------------
# P2-2 · `_safe_int` 归一化上下文计数
# ---------------------------------------------------------------------------


class SafeIntClockTests(unittest.TestCase):
    def test_string_context_count_does_not_crash_reset(self):
        state = {"message_clock": 20, "last_visible_count": 20}
        self.assertEqual(
            runtime.advance_message_clock(state, 1, context_count="0"), (1, True)
        )

    def test_bool_context_count_is_not_a_reset(self):
        """`True` 是 int 的子类，会被 `_safe_int` 读成 1，不能当 0 用。"""
        state = {"message_clock": 20, "last_visible_count": 20}
        self.assertFalse(runtime.advance_message_clock(state, 1, context_count=True)[1])


# ---------------------------------------------------------------------------
# P2-3 / L-8 · positions
# ---------------------------------------------------------------------------


class PositionReuseTests(unittest.TestCase):
    def test_extension_bool_position_is_ignored(self):
        entry = {"id": 1, "keys": ["a"], "position": "before_char",
                 "extensions": {"position": True}}
        self.assertEqual(entry_position(entry, True), 0)

    def test_extension_float_position_is_accepted(self):
        entry = {"id": 1, "keys": ["a"], "position": "before_char",
                 "extensions": {"position": 4.0}}
        self.assertEqual(entry_position(entry, True), 4)

    def test_order_block_tolerates_non_mapping_entry(self):
        """L-8：外部构造的脏 `entry` 不能让整轮排序崩掉。"""
        activated = [
            {"book_id": "b", "entry": "不是字典"},
            {"book_id": "b", "entry": {"id": 1, "keys": ["a"], "position": "before_char"}},
        ]
        blocks = order_block(
            activated, {"b": "character_book"}, enabled=True, skip_outlets=False
        )
        self.assertIsInstance(blocks, list)
        self.assertEqual(len(blocks), 2)


# ---------------------------------------------------------------------------
# P2-4 · 脏数据不落盘
# ---------------------------------------------------------------------------


class DirtyPayloadTests(unittest.TestCase):
    def test_nan_is_scrubbed_before_export(self):
        original = {"id": 1, "keys": ["a"], "comment": "c", "extensions": {}}
        merged = merge_edited_entry(original, {"comment": "c", "depth": float("nan")}, True)
        # NaN 不允许留在结构里（`dumps_export()` 会整个请求 500）。
        self.assertIsNone((merged.get("extensions") or {}).get("depth"))

    def test_non_mapping_extensions_is_replaced(self):
        original = {"id": 1, "keys": ["a"], "comment": "c", "extensions": "脏"}
        merged = merge_edited_entry(original, {"comment": "c", "depth": 5}, True)
        self.assertIsInstance(merged["extensions"], dict)


# ---------------------------------------------------------------------------
# P2-5 / P2-6 / P2-7 / L-9 · 导出
# ---------------------------------------------------------------------------


class ExportTests(unittest.TestCase):
    def test_build_export_survives_non_dict_source_document(self):
        book = {"id": "b", "name": "B", "source_document": "脏", "entries": []}
        self.assertIsInstance(build_export(book), dict)

    def test_export_skips_non_dict_books(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.zip"
            result = write_export_zip(
                [{"id": "b", "name": "B", "entries": []}, "脏"], [], path
            )
            self.assertTrue(path.exists())
            self.assertGreater(path.stat().st_size, 0)
            self.assertEqual(result.get("count"), 1, "非 dict 的书应被跳过，不计入 count")

    def test_unreferenced_group_is_not_exported(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.zip"
            write_export_zip(
                [{"id": "b", "name": "B", "group": "", "entries": []}],
                [{"id": "g1", "name": "没人用的分组"}],
                path,
            )
            with zipfile.ZipFile(path) as zf:
                names = zf.namelist()
            self.assertFalse(any("没人用的分组" in name for name in names))

    def test_del_char_is_sanitised_in_file_names(self):
        """L-9：`\\x7f` 不在 `\\x00-\\x1f` 里，必须单独列进去。"""
        for ch in ("\x00", "\x1f", "\x7f"):
            with self.subTest(ch=repr(ch)):
                self.assertIsNotNone(_UNSAFE_NAME_CHARS.search(ch))
        for ch in ("a", "中", "-"):
            with self.subTest(ch=ch):
                self.assertIsNone(_UNSAFE_NAME_CHARS.search(ch))


# ---------------------------------------------------------------------------
# L-4 / L-6 / L-7 · parser 细节
# ---------------------------------------------------------------------------


class ParserDetailTests(unittest.TestCase):
    def test_sticky_flag_is_stripped_on_normalize(self):
        """L-4：内部标记不允许漏进导出 / 存储结构。"""
        norm = normalize_entry({"uid": 1, "key": ["a"], "_worldinfo_sticky_forced": True})
        self.assertNotIn("_worldinfo_sticky_forced", norm)

    def test_sticky_flag_still_honoured_by_matcher(self):
        """L-4 的细化：normalize 剥掉标记后，直接调用方传的标记仍要生效。"""
        entry = {"uid": 1, "key": ["nomatch"], "content": "x",
                 "_worldinfo_sticky_forced": True}
        matched, _, _ = matcher.entry_matches(entry, "完全无关的文本")
        self.assertTrue(matched, "sticky 强制的条目必须跳过关键词判定")

    def test_case_sensitive_has_one_truth_only(self):
        """L-6：同一开关不允许在顶层与 extensions 里留两份矛盾的值。

        顶层蛇形是权威存储，改它的时候 `extensions` 里的同名旧值必须一起
        清掉：否则导出的 JSON 会同时带 `case_sensitive: false` 与
        `extensions.case_sensitive: true`，读起来取决于先看哪一处。
        """
        original = {
            "id": 1, "keys": ["a"], "comment": "c",
            "case_sensitive": True,
            "extensions": {"caseSensitive": True, "case_sensitive": True},
        }
        merged = merge_edited_entry(original, {"comment": "c", "caseSensitive": False}, True)
        self.assertIs(merged.get("case_sensitive"), False)
        ext = merged.get("extensions") or {}
        self.assertNotIn(
            "case_sensitive", ext,
            f"extensions 里留着矛盾的旧值：{ext!r}",
        )
        self.assertNotIn("caseSensitive", ext, f"extensions 里留着驼峰旧值：{ext!r}")
        read_back = normalize_entry(merged, character_book=True).get("caseSensitive")
        self.assertIs(read_back, False, f"读回到 {read_back!r}")

    def test_blank_name_falls_back_to_title(self):
        """L-7：`name` 为空串时应回退到 `title`，不能直接采信空串。"""
        parsed = parse_worldbook({"name": "", "title": "真名", "entries": {}}, "x.json")
        self.assertEqual(parsed.get("name"), "真名")

    def test_blank_name_and_title_gives_non_empty_fallback(self):
        parsed = parse_worldbook({"name": "  ", "title": "  ", "entries": {}}, "x.json")
        self.assertTrue(str(parsed.get("name") or "").strip())


# ---------------------------------------------------------------------------
# F-2 · V2 position 传空串 = 「恢复默认」
# ---------------------------------------------------------------------------


class ResetPositionTests(unittest.TestCase):
    """F-2：`position: ""` 必须和 `None` 走同一条「恢复默认」路径。

    旧代码把空串分支嵌在 `elif isinstance(result.get("position"), str)` 里、
    排在 `elif "position" in ext:` 之后，于是三种输入都写反了：

    | 输入 | 旧结果 |
    |---|---|
    | `extensions.position=4` | 改写成 `extensions.position=""` |
    | 干净 V2 条目 | 凭空写出 `extensions.position=""` |
    | 顶层 `position=1` | 顶层旧值 1 留在原地，只多一个空串 |
    """

    CASES = (
        ("扩展权威位", {"id": 1, "keys": ["a"], "comment": "c",
                       "extensions": {"position": 4}}),
        ("干净 V2", {"id": 1, "keys": ["a"], "comment": "c"}),
        ("顶层字符串", {"id": 1, "keys": ["a"], "comment": "c",
                       "position": "after_char"}),
        ("顶层数字", {"id": 1, "keys": ["a"], "comment": "c", "position": 1}),
        ("混合两层", {"id": 1, "keys": ["a"], "comment": "c",
                     "position": 1, "extensions": {"position": 4}}),
    )

    def test_blank_and_none_both_reset(self):
        for label, original in self.CASES:
            for sentinel in ("", None):
                with self.subTest(case=label, sentinel=sentinel):
                    merged = merge_edited_entry(
                        original, {"comment": "c", "position": sentinel}, True
                    )
                    ext = merged.get("extensions") or {}
                    self.assertNotIn(
                        "position", ext,
                        f"extensions 里留下了 {ext.get('position')!r}（{label}）",
                    )
                    self.assertNotIn(
                        "position", merged,
                        f"顶层里留下了 {merged.get('position')!r}（{label}）",
                    )

    def test_reset_reads_back_as_book_default(self):
        for label, original in self.CASES:
            with self.subTest(case=label):
                merged = merge_edited_entry(original, {"position": ""}, True)
                norm = normalize_entry(merged, character_book=True)
                self.assertEqual(norm.get("position"), "after_char")

    def test_real_values_still_written(self):
        """回归：正常值不能被「恢复默认」分支吃掉。"""
        merged = merge_edited_entry(
            {"id": 1, "keys": ["a"], "extensions": {"position": 4}}, {"position": 2}, True
        )
        self.assertEqual(merged["extensions"]["position"], 2)

        merged = merge_edited_entry(
            {"id": 1, "keys": ["a"], "position": "after_char"},
            {"position": "before_char"}, True,
        )
        self.assertEqual(merged["position"], "before_char")

        # 2..7 无法用 V2 顶层字符串表达，只能落到 extensions.position。
        merged = merge_edited_entry(
            {"id": 1, "keys": ["a"], "position": "after_char"}, {"position": 3}, True
        )
        self.assertEqual(merged["extensions"]["position"], 3)

        # 无法解析的字符串不能静默丢弃。
        merged = merge_edited_entry({"id": 1, "keys": ["a"]}, {"position": "garbage"}, True)
        self.assertEqual(merged["extensions"]["position"], "garbage")


# ---------------------------------------------------------------------------
# F-3 · normalize_entry 的 position 必须始终合法
# ---------------------------------------------------------------------------


class NormalizePositionValidityTests(unittest.TestCase):
    """F-3：`extensions.position` 无效时不许把无效值兜进 `result`。

    旧代码在 `numeric_position(extension_position) is None` 时不收尾，落到
    下面的通用别名循环把同一个无效值再拷一遍，于是
    `normalize_entry()["position"] is None`，遮蔽了后面 `setdefault` 给的
    `"after_char"`。`entry_position()` / 前端 `positionValue()` /
    `_field_is_default()` 三处都各自兜住了 None，所以没有现实故障 —— 但
    `normalize_entry()` 是公共入口，让它吐出非法值是纯粹的陷阱。
    """

    INVALID = (None, "", "garbage", [], {})

    def test_invalid_extension_position_falls_back_to_book_default(self):
        for bad in self.INVALID:
            with self.subTest(bad=bad):
                norm = normalize_entry(
                    {"id": 1, "keys": ["a"], "extensions": {"position": bad}},
                    character_book=True,
                )
                self.assertEqual(norm.get("position"), "after_char")

    def test_invalid_extension_keeps_valid_top_level(self):
        for bad in self.INVALID:
            with self.subTest(bad=bad):
                norm = normalize_entry(
                    {"id": 1, "keys": ["a"], "position": "before_char",
                     "extensions": {"position": bad}},
                    character_book=True,
                )
                self.assertEqual(norm.get("position"), "before_char")

    def test_valid_extension_position_still_wins(self):
        norm = normalize_entry(
            {"id": 1, "keys": ["a"], "position": "before_char",
             "extensions": {"position": 4}},
            character_book=True,
        )
        self.assertEqual(norm.get("position"), 4)

    def test_position_always_agrees_with_entry_position(self):
        """两个口径必须始终一致 —— 这是 R2-11 的核心。"""
        payloads = [
            {"id": 1, "keys": ["a"], "extensions": {"position": bad}}
            for bad in self.INVALID
        ] + [
            {"id": 1, "keys": ["a"], "extensions": {"position": 4}},
            {"id": 1, "keys": ["a"]},
            {"id": 1, "keys": ["a"], "position": "before_char"},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                norm = normalize_entry(payload, character_book=True)
                self.assertEqual(
                    entry_position(norm, True),
                    entry_position(payload, True),
                    f"normalized 与原始条目的位置不一致：{norm.get('position')!r}",
                )

    def test_st_entries_unaffected(self):
        for payload, expected in (
            ({}, 0),
            ({"position": 0}, 0),
            ({"position": 2}, 2),
        ):
            with self.subTest(payload=payload):
                norm = normalize_entry(payload, character_book=False)
                self.assertEqual(norm.get("position"), expected)


# ---------------------------------------------------------------------------
# L-1 / L-3 · storage 细节
# ---------------------------------------------------------------------------


class StorageDetailTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "worldinfo"
        self.store = WorldInfoStore(self.root)

    def _book(self):
        # 用小写文件名，这样 ``.upper()`` 真的能改出不同大小写的 id。
        parsed = parse_worldbook(
            {"entries": {"0": {"uid": 0, "key": ["a"], "content": "x"}}, "name": "B"},
            "mybook.json",
        )
        return self.store.add_book(parsed)

    def test_book_cache_key_lowercases_via_normcase(self):
        """L-1：两层缓存的键必须过 ``os.path.normcase``。

        **不能直接比较两个大小写不同的 book_id**：POSIX 上 ``normcase`` 是
        恒等函数，那个断言只在 Windows 成立，Linux 跑全量会 FAIL（A-3）。
        改成打补丁确认 ``normcase`` **确实被调用**，三个平台都成立。
        """
        with mock.patch(
            "core.storage.os.path.normcase", side_effect=str.lower
        ) as patched:
            key = WorldInfoStore._book_cache_key("Bad.JSON")
        self.assertEqual(key, "bad.json")
        patched.assert_called_once_with("Bad.JSON")

    def test_wrong_case_book_id_hits_the_same_cache(self):
        """L-1 行为侧：热缓存下换大小写请求仍命中同一份规范化缓存。

        `get_normalized_book()` 的命中条件是「缓存键相同 **且** 书对象是同一个」
        （OPT-3 方案 3B 的身份绑定）。这里保持对象不变、只改 id 的大小写：
        键归一后应命中，否则每轮都要重建整本书。

        旧实现先算一次键、再改 id 算第二次，但两次都没打补丁 —— 在 POSIX 上
        两次键本来就不同，想起「两个大小写不同的 id 应命中同一格」就得依赖
        真实的 ``normcase`` 行为，于是测试在 Linux/macOS 上必错（A-3）。
        现在两次调用都在补丁内，比较的是「归一后是否同一格」这个语义本身。
        """
        book = self._book()
        # 整段都在补丁内：`_book_cache` 的键同样过 `os.path.normcase`
        # （`_cache_path_key()`），热缓存若在补丁外建立，进去后键就不一致了。
        with mock.patch("core.storage.os.path.normcase", side_effect=str.lower):
            # 先走一次读路径，让 ``_book_cache`` 里挂上这个 book 对象 —— 否则
            # ``get_normalized_book()`` 不会回写 ``_normalized_cache``。
            self.assertIsNotNone(self.store.get_book_view(book["id"]))
            warmed = self.store.get_book_view(book["id"])
            first = self.store.get_normalized_book(warmed)
            self.assertIsNotNone(first)
            warmed["id"] = str(warmed["id"]).upper()
            self.assertIs(
                self.store.get_normalized_book(warmed), first,
                "大小写不同的同一个 id 没有命中同一份缓存",
            )

    def test_save_group_blank_name_keeps_existing(self):
        """L-3：改名时提交空串不应把分组名清成空。"""
        group = self.store.save_group({"name": "原名"})
        kept = self.store.save_group({"id": group["id"], "name": "   "})
        self.assertEqual(kept["name"], "原名")

    def test_new_group_gets_max_order_plus_one(self):
        a = self.store.save_group({"name": "A"})
        b = self.store.save_group({"name": "B"})
        self.assertGreater(b["order"], a["order"])

    def test_negative_budget_is_clamped_to_default(self):
        settings = self.store.save_settings({"budget_chars": -10})
        self.assertEqual(settings["budget_chars"], 24000)


# ---------------------------------------------------------------------------
# L-10 / L-11 / O-5 · 前端与部署脚本的源码断言
# ---------------------------------------------------------------------------


def _code_only(source: str) -> str:
    """去掉注释，避免注释里的示例文本触发断言。"""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$", "", source)


def _block_after(source: str, anchor: str) -> str:
    """返回从 ``anchor`` 之后第一个 ``{`` 起、到配对 ``}`` 为止的块内容。

    前端没有 DOM 测试环境，只能做源码结构断言；想确认「某句在 if 块内部」
    就必须真的按花括号配对切出来，不能只数出现次数。
    """
    start = source.index(anchor)
    open_at = source.index("{", start)
    depth = 0
    for index in range(open_at, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[open_at + 1:index]
    raise AssertionError(f"{anchor} 的花括号没有配对")


class FrontendSourceTests(unittest.TestCase):
    """前端没有 DOM 测试环境，这里锁源码结构（顺序敏感）。"""

    @classmethod
    def setUpClass(cls):
        raw = (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")
        cls.js = _code_only(raw)

    def test_comment_clear_restores_fallback_title(self):
        self.assertIn("entryTitle({ ...d, comment: el.value })", self.js)

    def test_settings_number_inputs_reject_negative(self):
        # 数字控件已抽到 ctlNum（卡片版式）：num() 只负责包卡片，
        # 真正拼 <input> 的是 ctlNum，所以下界绑定要在它身上验。
        #
        # 💡 不能用 ``[^`]*`` 取模板串：里面嵌套了 ``max != null ? ` max=...` ``，
        # 那个内层反引号会提前结束匹配。改成取「到行尾 + 下一行」。
        start = self.js.index("const ctlNum =")
        segment = self.js[start : start + 400]
        self.assertIn('min="${min}"', segment)
        self.assertIn('step="${step}"', segment)
        self.assertNotIn('min="0"', segment)

    def test_regex_cache_input_uses_its_own_floor(self):
        # regex_cache_size 的有效下界是 512，走默认 min=0 的话用户在浏览器里
        # 可以一路减到 0，然后被后端夹回 8192，看起来像「填了没生效」。
        self.assertIn(
            'num("regex_cache_size", T("settings.regexCache"), 512, T("settings.regexCacheHint"))',
            self.js,
        )

    def test_batch_delete_uses_server_count(self):
        self.assertIn("res.deleted !== false", self.js)

    def test_no_hardcoded_danger_colour(self):
        self.assertNotIn("#b3261e", self.js.lower())
        self.assertIn("var(--danger)", self.js)

    def test_both_locales_exist(self):
        for locale in ("zh-CN.json", "en-US.json"):
            with self.subTest(locale=locale):
                path = ROOT / ".astrbot-plugin" / "i18n" / locale
                self.assertTrue(path.exists(), f"缺少 {locale}")
                self.assertIn("views", json.loads(path.read_text(encoding="utf-8")))


class ReloadNoDoubleRefreshTests(unittest.TestCase):
    def test_reload_catch_has_no_second_refresh(self):
        """O-5：`handleApiError()` 已刷新损坏横幅，再调一次就是冗余请求。"""
        js = _code_only(
            (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")
        )
        start = js.index("async function reloadBook(")
        body = js[start:js.index("async function ", start + 10)]
        self.assertIn("handleApiError", body, "统一错误入口不能少")
        self.assertEqual(
            body.count("refreshDamaged"), 0,
            "handleApiError 已经刷新横幅，再调一次就是冗余请求（O-5）",
        )


class LoadRemainingDoubleHandleTests(unittest.TestCase):
    """F-4：`loadRemainingPages()` 的内层 catch 不许再调 `handleApiError()`。

    内层 catch 要么自己处理（revision 冲突 → `reloadBook`），要么 `throw err`
    交给外层 catch —— 外层已经调过一次。旧写法两处都调，续页遇 409
    DAMAGED_FILE 会打两次 `GET damaged`（与 O-5 同一类）。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = _code_only(
            (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")
        )

    def _body(self):
        start = self.js.index("async function loadRemainingPages(")
        return self.js[start:start + 2600]

    def test_inner_catch_does_not_double_handle(self):
        """每条错误只能被处理一次。

        内层 catch 有两条出路：
          · revision 冲突 → 自己 `handleApiError()` + `reloadBook()` + return
          · 其它         → `throw err` 交给外层 catch 的 `handleApiError()`
        所以文件里出现 2 次是正常的（各管一条路），重复处理指的是**同一条路
        上**出现两次。这里断言内层 catch 的 `throw err` 之前只有冲突分支那
        一次，且 `throw err` 之后到外层结尾之间只出现一次。
        """
        body = self._body()
        self.assertEqual(body.count("handleApiError"), 2, "冲突分支 + 外层各一次")
        throw_at = body.index("throw err")
        self.assertEqual(body[throw_at:].count("handleApiError"), 1, "外层只有一次")
        # 关键：内层那次必须在冲突 if 块**内部**。放到 if 外面就等价于对所有
        # 错误无条件执行，`throw err` 之后外层再处理一次仍是两次（F-4）。
        conflict_body = _block_after(
            body[:throw_at], "if (reason.includes(REVISION_CONFLICT)"
        )
        self.assertIn(
            "handleApiError",
            conflict_body,
            "内层的 handleApiError 必须在冲突 if 块内部，不能对所有错误执行（F-4）",
        )

    def test_conflict_path_still_handles_the_error(self):
        """冲突分支不经过外层 catch，必须自己补一次处理。"""
        body = self._body()
        conflict = body.index("REVISION_CONFLICT)")
        throw_at = body.index("throw err")
        handled = body.index("handleApiError")
        self.assertLess(
            handled, throw_at,
            "handleApiError 必须在 throw 之前（冲突路径要靠它）",
        )
        self.assertLess(handled, conflict + 400)
        self.assertGreater(handled, conflict - 400)

    def test_outer_catch_still_handles_the_error(self):
        body = self._body()
        # 外层 catch 在 throw err 之后
        after_throw = body[body.index("throw err"):]
        self.assertIn("handleApiError", after_throw)


class RefreshDamagedRecursionTests(unittest.TestCase):
    """F-5：`refreshDamaged()` 不许再调 `handleApiError()`。

    `handleApiError()` 在识别出 409 DAMAGED_FILE 时会调 `refreshDamaged()`，
    而 `refreshDamaged()` 的 catch 若又调 `handleApiError()`，只要
    `GET damaged` 自身失败且错误文本含 "DAMAGED_FILE" / "损坏"，就形成
    `refreshDamaged → handleApiError → refreshDamaged` 的无限请求循环。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = _code_only(
            (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")
        )

    def _body(self):
        start = self.js.index("function refreshDamaged()")
        return self.js[start:self.js.index("function renderDamageWarning()")]

    def test_no_recursive_forwarding(self):
        self.assertNotIn(
            "handleApiError", self._body(),
            "refreshDamaged 调 handleApiError 会形成无限请求循环（F-5）",
        )

    def test_concurrent_calls_share_one_request(self):
        """并发调用必须复用同一个 Promise，而不是各发一次请求。"""
        body = self._body()
        self.assertIn("damagedInFlight", body)
        self.assertIn("if (damagedInFlight) return damagedInFlight", body)

    def test_in_flight_gate_is_cleared_after_completion(self):
        body = self._body()
        self.assertIn("damagedInFlight = null", body)
        # 清空必须发生在 renderDamageWarning() 之前，避免已完成的 Promise
        # 被下一次调用复用（那样永远拿不到新数据）。
        self.assertLess(
            body.index("damagedInFlight = null"),
            body.index("renderDamageWarning()"),
        )

    def test_handler_error_still_refreshes(self):
        """反向保护：handleApiError 仍然要能刷新横幅。"""
        start = self.js.index("function handleApiError(")
        body = self.js[start:self.js.index("const LIST_SEP", start)]
        self.assertIn("refreshDamaged()", body)
        self.assertIn("isDamagedError(err)", body)


# ---------------------------------------------------------------------------
# A-1 · 打包脚本的父链联接判据必须与 cwd 无关
# ---------------------------------------------------------------------------


def _load_tool(name: str, relative: str):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PackageJunctionParentTests(unittest.TestCase):
    """A-1：`_is_link_or_junction(root / parent)` 必须是绝对路径。

    旧写法把 `path.relative_to(root).parents`（`Path('sub/nested')` 这类相对
    路径）直接传给 `os.lstat`，解析基准是 **cwd** 而不是 root。调用方不在
    root 目录下时查的是一个不存在的位置，`lstat` 抛 `OSError` 被吞成 `False`
    —— 联接拦截静默失效，仓库外经 junction 挂进来的文件会被打进发布包。
    """

    @classmethod
    def setUpClass(cls):
        cls.pkg = _load_tool("package_probe", "tools/package.py")

    def test_parent_check_uses_absolute_paths(self):
        source = (ROOT / "tools" / "package.py").read_text(encoding="utf-8")
        start = source.index("def iter_package_files")
        body = source[start:source.index("\ndef ", start + 10)]
        self.assertIn("_is_link_or_junction(root / parent)", body)
        self.assertNotIn(
            "_is_link_or_junction(parent)", body,
            "父链判断必须拼成 root/parent，不能传相对路径（A-1）",
        )

    @unittest.skipUnless(hasattr(os.path, "isjunction"), "仅 Windows 有目录联接")
    def test_junction_is_excluded_regardless_of_cwd(self):
        """端到端：造一个真实 junction，两个 cwd 下都必须排除。"""
        import shutil
        import subprocess

        base = Path(tempfile.mkdtemp(prefix="pkgjoin_"))
        self.addCleanup(shutil.rmtree, base, True)
        outside = base / "outside"
        inside = base / "repo"
        outside.mkdir()
        inside.mkdir()
        (outside / "secret.txt").write_text("外部文件", encoding="utf-8")
        (inside / "README.md").write_text("x", encoding="utf-8")
        link = inside / "linked"
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True, text=True,
        )
        if not link.exists():  # pragma: no cover - 环境不支持
            self.skipTest(f"无法创建 junction: {created.stderr.strip()}")

        original = os.getcwd()
        try:
            for cwd in (ROOT, inside):
                with self.subTest(cwd=str(cwd)):
                    os.chdir(cwd)
                    names = {name for _, name in self.pkg.iter_package_files(inside)}
                    self.assertNotIn(
                        "linked/secret.txt", names,
                        "仓库外经 junction 挂进来的文件被打进了包（A-1）",
                    )
                    self.assertIn("README.md", names)
        finally:
            os.chdir(original)


# ---------------------------------------------------------------------------
# A-2 · normalize_entry() 对脏 / 冻结入参的健壮性
# ---------------------------------------------------------------------------


class NormalizeDirtyInputTests(unittest.TestCase):
    """A-2：`normalize_entry()` 是写路径与读路径的公共入口，不能在脏入参上崩。

    P2-4 上一轮只修了 `runtime.py` / `matcher.py` 的「跳过脏条目」，
    `normalize_entry()` 本身仍会在 `None` 上抛 `AttributeError`、在
    `dict()` 浅拷过的冻结视图上抛 `TypeError: cannot pickle 'mappingproxy'`。
    """

    def test_non_mapping_inputs_return_defaults(self):
        baseline = normalize_entry({}, True)
        for label, payload in (
            ("None", None),
            ("str", "脏"),
            ("int", 42),
            ("list", [1, 2]),
            ("bytes", b"x"),
        ):
            with self.subTest(payload=label):
                result = normalize_entry(payload, True)
                self.assertIsInstance(result, dict)
                # 与 normalize_entry({}) 同构：下游拿到的形状一致。
                self.assertEqual(set(result), set(baseline))

    def test_nested_mappingproxy_falls_back_to_thaw(self):
        """顶层是 dict、值里夹着映射代理：`dict()` 只摊平一层，deepcopy 仍会炸。"""
        payload = {"uid": 1, "extensions": MappingProxyType({"depth": 3})}
        result = normalize_entry(payload, True)
        self.assertEqual(result["extensions"]["depth"], 3)

    def test_frozen_view_output_is_editable(self):
        frozen = normalize_entry_frozen({"uid": 1, "key": ["a"], "content": "x"})
        result = normalize_entry(frozen, True)
        result["content"] = "改过"
        self.assertEqual(result["content"], "改过")

    def test_deeply_nested_mappingproxy(self):
        payload = {
            "uid": 1,
            "extensions": MappingProxyType(
                {"nested": MappingProxyType({"a": MappingProxyType({"b": 1})})}
            ),
        }
        result = normalize_entry(payload, True)
        self.assertEqual(result["extensions"]["nested"]["a"]["b"], 1)


# ---------------------------------------------------------------------------
# A-4 · 批量删条目的提示用服务端计数
# ---------------------------------------------------------------------------


class BulkDeleteToastTests(unittest.TestCase):
    """A-4：`multiDelete` 也必须用服务端返回的 `deleted`。

    L-10 只改了删书的 `deleteBookBtn`（`book/delete`），批量删**条目**的
    `entries/bulk_delete` 仍在用请求前的 `count`。并发下部分 uid 已被别人删掉
    时后端把它们归入 `missing`，界面却照样报「已删除 N 条」。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = _code_only(
            (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")
        )

    def _multi_delete_body(self) -> str:
        start = self.js.index('$("#multiDelete").onclick')
        return self.js[start:start + 2200]

    def test_bulk_delete_uses_server_count(self):
        body = self._multi_delete_body()
        self.assertIn('"entries/bulk_delete"', body)
        self.assertIn("res.deleted", body, "批量删条目必须用服务端返回的 deleted（A-4）")
        self.assertIn("typeof res.deleted", body)

    def test_bulk_delete_does_not_toast_raw_count(self):
        body = self._multi_delete_body()
        self.assertNotIn(
            'toast(T("toast.entriesDeleted", { count }))', body,
            "不能再用请求前的 count 弹提示",
        )
        self.assertIn('toast(T("toast.entriesDeleted", { count: deleted }))', body)

    def test_backend_reports_deleted_and_missing(self):
        """前端依赖的字段必须真的存在。"""
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("async def api_entries_bulk_delete")
        body = source[start:start + 3000]
        self.assertIn('"deleted": len(deleted)', body)
        self.assertIn('"missing": missing', body)


# ---------------------------------------------------------------------------
# 移除 · 本地同步脚本不再分发
# ---------------------------------------------------------------------------


class NoLocalSyncScriptTests(unittest.TestCase):
    """`tools/deploy_local.py` 已删除，且不许重新进发布包。

    它会在用户磁盘上 ``unlink()`` / ``rmtree()``，5 轮审核里出过 3 次
    P0/P1 边界缺陷（联接穿透、父目录误判、缺归属校验、`--force` 过宽）。
    普通用户没有源码仓库，这个脚本对他们零用途。移除理由与替代流程见
    ``dev/docs/DEVELOPMENT.md`` §「为什么删掉本地同步脚本」。
    """

    def test_script_is_gone(self):
        self.assertFalse((ROOT / "tools" / "deploy_local.py").exists())

    def test_script_is_not_in_package(self):
        pkg = _load_tool("package_probe_nosync", "tools/package.py")
        names = {name for _, name in pkg.iter_package_files(ROOT)}
        self.assertNotIn("tools/deploy_local.py", names)

    def test_no_other_distributed_tool_deletes_files(self):
        """剩下的 tools 脚本必须都是只读的（不含 unlink / rmtree / os.remove）。"""
        dangerous = ("unlink(", "rmtree(", "os.remove(", "os.rmdir(")
        for path in sorted((ROOT / "tools").glob("*.py")):
            with self.subTest(tool=path.name):
                source = path.read_text(encoding="utf-8")
                code = "\n".join(
                    line for line in source.splitlines()
                    if not line.strip().startswith("#")
                )
                for token in dangerous:
                    self.assertNotIn(
                        token, code,
                        f"{path.name} 含删除操作 {token}，分发前需重新评估风险",
                    )


if __name__ == "__main__":
    unittest.main()
