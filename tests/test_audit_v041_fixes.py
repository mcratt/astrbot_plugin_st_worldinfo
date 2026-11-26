"""0.4.1 验收补修（F-1~F-6）的回归测试。

对应文档：`dev/docs/acceptance_followup_v0_4_1.md`。

上一轮（全量审计 31 项）只新增了 2 条测试（712 → 714），这正是 F-1~F-6 六项
残留能漏过验收的原因。本文件按「一个断言点锁一条边界」来写，覆盖：

* F-1 前端成功路径的切书守卫（静态源码断言，见 ``JsSourceTests``）
* F-2 ``Infinity`` / ``NaN`` 在 7 个数值入口的归一（含审核报告未列出的 2 处）
* F-3 混合 V2 条目顶层旧键遮蔽
* F-4 ``register_target()`` 不降级 ``kind``
* F-5 ``targets`` 缓存 stat 顺序 + ``get_book_page`` 不外泄共享对象
* F-6 ``_to_numeric_position`` 遇到畸形数字串不抛错

另加一组「根因」测试：JSON 读写层对非有限值的处置。
"""
from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path

from core.matcher import (
    _group_weight,
    _safe_order,
    entry_matches,
    normalize_recursion_delay,
    required_scan_depth,
)
from core.parser import merge_edited_entry, normalize_entry, safe_float, safe_int
from core.positions import order_block
from core.storage import WorldInfoStore

from tests.match_test_support import load_plugin_module

INF = float("inf")
NAN = float("nan")


# ---------------------------------------------------------------------------
# 根因：JSON 层
# ---------------------------------------------------------------------------


class JsonNonFiniteTests(unittest.TestCase):
    """``Infinity`` / ``NaN`` 是 Python ``json`` 的非标准扩展。

    它们是 ``inf`` / ``nan`` 进入内存的**唯一**入口，所以在这里归一一次，
    比在十几个 ``int()`` / ``float()`` 处各补一个守卫更可靠。
    """

    def test_read_coerces_non_finite_to_none(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            path = store.books_dir / "b1.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                '{"id": "b1", "name": "X", "entries": [], '
                '"order": Infinity, "up": -Infinity, "bad": NaN}',
                encoding="utf-8",
            )
            self.assertNotIn(str(path), store._damaged)
            book = store.get_book("b1")
        self.assertIsNotNone(book)
        # 非有限值全部降级为 None（而不是把整本书判为损坏）
        self.assertEqual(book["order"], 0)  # normalize 把 None 归 0
        self.assertIsNone(book.get("up"))
        self.assertIsNone(book.get("bad"))

    def test_read_keeps_ordinary_numbers(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            path = store.settings_path
            path.write_text('{"scan_depth": 7, "budget_chars": 1.5}', encoding="utf-8")
            settings = store.get_settings()
        self.assertEqual(settings["scan_depth"], 7)

    def test_write_refuses_to_emit_non_finite(self):
        """``allow_nan=False``：宁可当场失败，也不写出非法 JSON。

        写出 ``Infinity`` 的文件只有 Python 能读，酒馆的 ``JSON.parse`` 会直接
        拒绝 —— 那等于把用户的数据变成单程票。

        注意：``save_settings()`` 会先过 ``_normalize_settings()``，非有限值在
        那里已经被夹回默认值，所以这条只能直接测最底层的 ``_write_json()``。
        """
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            target = store.settings_path
            before = target.read_text(encoding="utf-8") if target.exists() else None
            with self.assertRaises(ValueError):
                store._write_json(target, {"scan_depth": INF})
            with self.assertRaises(ValueError):
                store._write_json(target, {"nested": [NAN]}, compact=True)
            # 失败不能留下 .tmp 残骸
            leftovers = list(target.parent.glob(".*.tmp"))
            self.assertEqual(leftovers, [])
            # 也不能把半个文件写成正式文件：原内容必须一字不变
            after = target.read_text(encoding="utf-8") if target.exists() else None
            self.assertEqual(after, before)
            self.assertNotIn("Infinity", after or "")
            self.assertNotIn("NaN", after or "")


# ---------------------------------------------------------------------------
# F-2 数值入口
# ---------------------------------------------------------------------------


class SafeNumberHelperTests(unittest.TestCase):
    def test_safe_float_rejects_non_finite(self):
        for value in (INF, -INF, NAN, "inf", "nan", None, "", True, False, "abc"):
            self.assertEqual(safe_float(value, 100.0), 100.0, repr(value))

    def test_safe_float_keeps_real_numbers(self):
        self.assertEqual(safe_float(0, 100.0), 0.0)
        self.assertEqual(safe_float(0.0, 100.0), 0.0)
        self.assertEqual(safe_float("2.5", 100.0), 2.5)
        self.assertEqual(safe_float(-3, 100.0), -3.0)

    def test_safe_int_still_rejects_non_finite(self):
        self.assertEqual(safe_int(INF, 42), 42)
        self.assertEqual(safe_int(NAN, 42), 42)
        self.assertEqual(safe_int(0, 42), 0)


class MatcherNonFiniteTests(unittest.TestCase):
    """审核报告点名的三处（F-2）+ 我补充的两处同源穿透。"""

    def test_normalize_recursion_delay(self):
        self.assertEqual(normalize_recursion_delay(INF), 0)
        self.assertEqual(normalize_recursion_delay(NAN), 0)
        # ST 的布尔写法必须保留原语义
        self.assertEqual(normalize_recursion_delay(True), 1)
        self.assertEqual(normalize_recursion_delay(False), 0)
        self.assertEqual(normalize_recursion_delay(3), 3)

    def test_group_weight_stays_finite(self):
        """``inf`` 权重会让 ``random.choices`` 抛 ValueError，整轮 Hook 中断。"""
        self.assertEqual(_group_weight({"groupWeight": INF}), 100.0)
        self.assertEqual(_group_weight({"groupWeight": NAN}), 100.0)
        # 合法的 0 必须保留（否则整组失去优先级）
        self.assertEqual(_group_weight({"groupWeight": 0}), 0.0)
        self.assertEqual(_group_weight({"groupWeight": 12.5}), 12.5)

    def test_safe_order_stays_finite(self):
        """``nan`` 会让 ``sorted()`` 失去传递性，排序结果依赖输入顺序。"""
        self.assertEqual(_safe_order({"order": INF}), 100.0)
        self.assertEqual(_safe_order({"order": NAN}), 100.0)
        self.assertEqual(_safe_order({"order": 0}), 0.0)
        self.assertEqual(_safe_order({}), 100.0)

    def test_selective_logic_non_finite(self):
        """报告未列出：``selectiveLogic`` 直接来自用户 JSON。"""
        entry = normalize_entry(
            {"uid": 1, "key": ["x"], "content": "c", "selectiveLogic": INF}
        )
        matched, _score, hit = entry_matches(entry, "x")
        self.assertTrue(matched)
        self.assertEqual(hit, ["x"])

    def test_entry_scan_depth_non_finite(self):
        """报告未列出：条目的 ``scanDepth`` 也来自用户 JSON。"""
        books = [{"entries": [{"data": {"scanDepth": INF}}]}]
        self.assertEqual(required_scan_depth(books, 3), 3)
        books = [{"entries": [{"data": {"scanDepth": 8}}]}]
        self.assertEqual(required_scan_depth(books, 3), 8)


class PositionsNonFiniteTests(unittest.TestCase):
    def test_order_block_ignores_non_finite_order(self):
        activated = [
            {"uid": "a", "entry": {"order": INF}, "book_id": "b"},
            {"uid": "b", "entry": {"order": 5}, "book_id": "b"},
        ]
        ordered = [item["uid"] for item in order_block(activated, {}, enabled=True)]
        self.assertEqual(ordered, ["b", "a"])

        activated[0]["entry"]["order"] = NAN
        ordered = [item["uid"] for item in order_block(activated, {}, enabled=True)]
        # nan 回退成默认 100 > 5，所以 a 仍在后面且结果稳定
        self.assertEqual(ordered, ["b", "a"])

    def test_order_block_tolerates_non_finite_activation_index(self):
        activated = [
            {"uid": "a", "entry": {"order": 5}, "activation_index": INF, "book_id": "b"},
            {"uid": "b", "entry": {"order": 5}, "activation_index": NAN, "book_id": "b"},
        ]
        ordered = [item["uid"] for item in order_block(activated, {}, enabled=True)]
        self.assertEqual(sorted(ordered), ["a", "b"])


class ApiNonFiniteTests(unittest.TestCase):
    """``POST /test`` 的两个入参入口。"""

    @classmethod
    def setUpClass(cls):
        cls.module = load_plugin_module()

    def test_blocked_limit_falls_back(self):
        module = self.module
        self.assertEqual(
            module._clamp_blocked_limit(INF),
            module.MATCH_TEST_DEFAULT_BLOCKED_LIMIT,
        )
        self.assertEqual(module._clamp_blocked_limit(NAN), module.MATCH_TEST_DEFAULT_BLOCKED_LIMIT)
        self.assertEqual(module._clamp_blocked_limit(True), module.MATCH_TEST_DEFAULT_BLOCKED_LIMIT)
        self.assertEqual(module._clamp_blocked_limit(10), 10)
        self.assertEqual(
            module._clamp_blocked_limit(10**9),
            module.MATCH_TEST_MAX_BLOCKED_LIMIT,
        )

    def test_override_rejects_non_finite(self):
        module = self.module
        for value in (INF, NAN):
            overrides, error = module.merge_test_overrides({"budget_chars": value})
            self.assertEqual(overrides, {})
            self.assertIn("有限数字", error)
        overrides, error = module.merge_test_overrides({"budget_chars": 100})
        self.assertEqual((overrides, error), ({"budget_chars": 100}, ""))


class BookOrderNonFiniteTests(unittest.TestCase):
    """报告未列出：书的 ``order`` 在 ``save_book()`` 里被 ``int()`` 强转。"""

    def test_save_book_normalizes_non_finite_order(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            saved = store.save_book(
                {"id": "b1", "name": "T", "entries": [], "order": INF}
            )
            self.assertEqual(saved["order"], 0)
            # 落盘的 JSON 必须是合法 JSON（不含 Infinity 字面量）
            raw = (store.books_dir / "b1.json").read_text(encoding="utf-8")
            json.loads(raw)  # 严格模式：Python 自己也会接受 Infinity，故再查文本
            self.assertNotIn("Infinity", raw)
            self.assertNotIn("NaN", raw)


# ---------------------------------------------------------------------------
# F-3 混合 V2 条目顶层旧键
# ---------------------------------------------------------------------------


class V2TopLevelShadowTests(unittest.TestCase):
    """``normalize_entry()`` 的读取顺序是「顶层优先，再回退 extensions」。

    所以只清 extensions 里的旧别名不够：顶层那份旧值仍会遮蔽编辑结果。
    """

    def _merged_value(self, original, edited, field):
        merged = merge_edited_entry(original, edited, character_book=True)
        return normalize_entry(merged).get(field)

    def test_top_level_probability_no_longer_shadows(self):
        original = {"id": 1, "keys": ["a"], "probability": 50}
        self.assertEqual(self._merged_value(original, {"probability": 80}, "probability"), 80)

    def test_top_level_sticky_no_longer_shadows(self):
        original = {"id": 1, "keys": ["a"], "sticky": 3}
        self.assertEqual(self._merged_value(original, {"sticky": 9}, "sticky"), 9)

    def test_top_level_group_no_longer_shadows(self):
        original = {"id": 1, "keys": ["a"], "group": "Old"}
        self.assertEqual(self._merged_value(original, {"group": "New"}, "group"), "New")

    def test_top_level_camel_alias_no_longer_shadows(self):
        original = {"id": 1, "keys": ["a"], "useProbability": True}
        self.assertEqual(
            self._merged_value(original, {"useProbability": False}, "useProbability"),
            False,
        )

    def test_untouched_top_level_fields_are_preserved(self):
        """只清用户实际编辑过的字段，不能顺手删掉其它顶层数据。"""
        original = {"id": 1, "keys": ["a"], "probability": 50, "sticky": 7, "cooldown": 2}
        merged = merge_edited_entry(original, {"probability": 80}, character_book=True)
        self.assertEqual(merged.get("sticky"), 7)
        self.assertEqual(merged.get("cooldown"), 2)
        self.assertEqual(normalize_entry(merged).get("sticky"), 7)

    def test_st_entries_are_unaffected(self):
        """非 V2 条目走的是顶层写入，不该被这条清理波及。"""
        merged = merge_edited_entry(
            {"uid": 1, "key": ["a"], "probability": 50}, {"probability": 80}, character_book=False
        )
        self.assertEqual(merged["probability"], 80)


# ---------------------------------------------------------------------------
# F-4 register_target 不得降级 kind
# ---------------------------------------------------------------------------


class RegisterTargetKindTests(unittest.TestCase):
    def _roundtrip(self, seed_kind, second_kind):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.register_target(
                {
                    "umo": "qq:GroupMessage:123",
                    "kind": seed_kind,
                    "display_name": "我的RP群",
                    "group_id": "123",
                    "source": "manual",
                }
            )
            store.register_target(
                {
                    "umo": "qq:GroupMessage:123",
                    "kind": second_kind,
                    "display_name": "",
                    "group_id": "123",
                }
            )
            return store.list_targets()[0]

    def test_empty_kind_does_not_downgrade_group(self):
        """旧代码把空 kind 提前写成 ``private``，群里再说一句话就被降级。"""
        record = self._roundtrip("group", "")
        self.assertEqual(record["kind"], "group")

    def test_missing_kind_does_not_downgrade_group(self):
        record = self._roundtrip("group", None)
        self.assertEqual(record["kind"], "group")

    def test_private_stays_private(self):
        self.assertEqual(self._roundtrip("private", "")["kind"], "private")

    def test_explicit_kind_wins(self):
        self.assertEqual(self._roundtrip("private", "group")["kind"], "group")

    def test_custom_display_name_survives(self):
        self.assertEqual(self._roundtrip("group", "")["display_name"], "我的RP群")

    def test_manual_source_survives(self):
        self.assertEqual(self._roundtrip("group", "")["source"], "manual")


# ---------------------------------------------------------------------------
# F-5 targets 缓存 stat 顺序 + get_book_page 不外泄
# ---------------------------------------------------------------------------


class TargetsCacheStatTests(unittest.TestCase):
    def test_cache_binds_pre_read_stat(self):
        """旧实现「读盘 → 再 stat」：读到旧内容却绑定到新文件的 (mtime, size)。

        这里在第一次读盘期间改写文件，模拟那个窗口。
        旧实现：缓存被绑定到**新** stat + **旧**内容 → 之后一直命中陈旧缓存。
        新实现：缓存绑定的是**读之前**的 stat → 下次调用发现 stat 变了，重新读。
        """
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.register_target({"umo": "qq:g:1", "kind": "group", "group_id": "1"})
            self.assertEqual(len(store.list_targets()), 1)
            # 先让缓存失效，才能保证下面那一次调用真的去读盘
            store._targets_cache = None

            original_read = store._read_targets_from_disk_locked
            state = {"mutated": False}

            def read_then_mutate(*args, **kwargs):
                records = original_read(*args, **kwargs)
                if not state["mutated"]:
                    state["mutated"] = True
                    # 在读盘之后、回填缓存之前改写文件
                    data = json.loads(store.targets_path.read_text(encoding="utf-8"))
                    data["k2"] = {
                        "umo": "qq:g:2",
                        "kind": "group",
                        "display_name": "外部新增",
                        "group_id": "2",
                        "last_seen": "2026-01-01T00:00:00+00:00",
                    }
                    store.targets_path.write_text(
                        json.dumps(data, ensure_ascii=False), encoding="utf-8"
                    )
                return records

            store._read_targets_from_disk_locked = read_then_mutate
            try:
                # 这次读到的内容早于外部改写
                self.assertEqual(len(store.list_targets()), 1)
                # 下一次必须看到外部新增的那条（旧实现会错误地命中缓存返回 1）
                self.assertEqual(len(store.list_targets()), 2)
            finally:
                store._read_targets_from_disk_locked = original_read

    def test_damaged_file_does_not_keep_stale_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.register_target({"umo": "qq:g:1", "kind": "group", "group_id": "1"})
            self.assertEqual(len(store.list_targets()), 1)
            store.targets_path.write_text("{bad json", encoding="utf-8")
            self.assertEqual(store.list_targets(), [])
            self.assertIsNone(store._targets_cache)


class BookPageIsolationTests(unittest.TestCase):
    def test_page_hands_out_metadata_copy_only(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_book(
                {
                    "id": "b1",
                    "name": "原书名",
                    "entries": [{"uid": "1", "data": {"key": ["a"], "content": "x"}}],
                    "source_document": {"big": "x" * 1000},
                }
            )
            cached = store.get_book_view("b1")
            page = store.get_book_page("b1", offset=0, limit=10)
            self.assertIsNot(page["book"], cached)
            self.assertNotIn("entries", page["book"])
            self.assertNotIn("source_document", page["book"])
            page["book"]["name"] = "被改了"
            self.assertEqual(store.get_book_view("b1")["name"], cached["name"])
            self.assertEqual(len(page["entries"]), 1)


# ---------------------------------------------------------------------------
# F-6 _to_numeric_position
# ---------------------------------------------------------------------------


class NumericPositionTests(unittest.TestCase):
    def _position(self, value):
        merged = merge_edited_entry(
            {"id": 1, "keys": ["a"], "extensions": {"position": 4}},
            {"position": value},
            character_book=True,
        )
        return (merged.get("extensions") or {}).get("position")

    def test_malformed_numeric_strings_do_not_raise(self):
        """``"+-1"`` / ``"--2"`` / ``"²"`` 曾抛未捕获的 ``ValueError``。

        空串**不在**这里：它是「恢复默认」的哨兵值，不是需要原样保留的
        垃圾输入（F-2，见 `test_blank_position_resets_instead_of_written`）。
        """
        for value in ("+-1", "--2", "²", "³", "abc", "-", "+"):
            with self.subTest(value=value):
                self.assertEqual(self._position(value), value)

    def test_blank_position_resets_instead_of_written(self):
        """F-2：空串 = 「恢复默认」，两处存储都不能留下旧值。

        旧行为（本测试此前锁定的）是把 `""` 写进 `extensions.position`，
        既违背差异保存，又让导出的 JSON 带一个无意义的位置值。
        """
        merged = merge_edited_entry(
            {"id": 1, "keys": ["a"], "comment": "c", "extensions": {"position": 4}},
            {"comment": "c", "position": ""},
            character_book=True,
        )
        self.assertNotIn("position", merged.get("extensions") or {})
        self.assertNotIn("position", merged)

    def test_valid_numeric_strings_still_map(self):
        self.assertEqual(self._position("  +5 "), 5)
        self.assertEqual(self._position("-3"), -3)
        self.assertEqual(self._position("0"), 0)

    def test_named_positions_still_map(self):
        self.assertEqual(self._position("before_char"), 0)
        self.assertEqual(self._position("after_char"), 1)
        self.assertEqual(self._position("before_system"), 1)

    def test_plain_numbers_still_map(self):
        self.assertEqual(self._position(4), 4)


# ---------------------------------------------------------------------------
# F-1 前端成功路径的切书守卫（静态源码断言）
# ---------------------------------------------------------------------------


class JsSourceTests(unittest.TestCase):
    """纯逻辑测试跑不到浏览器，只能对源码做结构性断言。

    断言的是**顺序**（守卫紧邻在 ``reloadBook()`` 之前），而不是某一行长什么样。
    注意不能只要求「守卫出现在 ``reloadBook()`` 之前」——旧代码 catch 块里
    本来就有一条守卫，那是文本上更早的位置，这样的断言在新旧代码上都会通过。
    """

    GUARD = "if (state.activeBookId !== bookId) return;"

    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        cls.source = (root / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")

    def _function_lines(self, header):
        """返回 ``header`` 起始的那个顶层函数的源码行（到下一个顶层声明为止）。"""
        lines = self.source.splitlines()
        start = next(
            index for index, line in enumerate(lines) if line.strip().startswith(header)
        )
        body = []
        for line in lines[start:]:
            body.append(line)
            if len(body) > 1 and line.startswith("  }"):
                break
        return body

    @staticmethod
    def _line_before(lines, needle):
        """``needle`` 所在行的前一行（跳过空行与纯注释行）。"""
        index = next(i for i, line in enumerate(lines) if needle in line)
        cursor = index - 1
        while cursor >= 0:
            stripped = lines[cursor].strip()
            if stripped and not stripped.startswith("//"):
                return stripped
            cursor -= 1
        return ""

    def test_reorder_guards_immediately_before_reload(self):
        lines = self._function_lines("async function reorderEntryNear")
        previous = self._line_before(lines, "await reloadBook();")
        self.assertEqual(
            previous,
            self.GUARD,
            "reloadBook() 之前必须紧跟切书守卫，否则成功路径会重载新书（F-1）",
        )

    def test_reorder_keeps_the_failure_path_guard(self):
        lines = self._function_lines("async function reorderEntryNear")
        catch_index = next(i for i, line in enumerate(lines) if "catch (err)" in line)
        tail = "\n".join(lines[catch_index:])
        self.assertIn(self.GUARD, tail)

    def test_other_write_paths_guard_after_the_await(self):
        """同类写操作的既有守卫不能被回退掉。

        这里只要求「``await`` 之后仍有守卫」，不要求紧邻 —— 这几个函数的成功
        路径里还有别的语句（清选择、关抽屉），守卫位置本来就不一样。
        """
        for header in ("async function copyEntry", "async function deleteEntry"):
            with self.subTest(header=header):
                joined = "\n".join(self._function_lines(header))
                self.assertIn(self.GUARD, joined)
                request = joined.index("await bridge.apiPost")
                self.assertGreater(
                    joined.rindex(self.GUARD),
                    request,
                    f"{header} 必须在 await 之后重新校验 activeBookId",
                )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
