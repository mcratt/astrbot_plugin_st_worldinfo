"""`audit_report_v0_4_6_full.md` 的修复验证（0.4.7）。

报告共 1 P1 + 10 P2 + 2 Low，经核对后有 5 条需要修正定级/描述（见
`dev/docs/archive/IMPLEMENTATION-2026-11-25-audit-v0_4_6.md`）。本文件逐条锁住
**真实行为**，不只是源码里出现了某个词 —— 前端部分一律用 node 真跑。

分组：
  * `PositionVocabularyTests`  —— P2-5（并入 0.4.4 F-10 收尾）
  * `DeepcopyBudgetTests`      —— P2-4
  * `ScopeWriteValidationTests` —— P2-1
  * `ReorderBooksIsolationTests` —— P2-3
  * `ServerErrorHygieneTests`  —— P2-2
  * `ExportFrozenViewTests`    —— L-1
  * `BookSaveEnabledTests` / `BulkArrayLimitTests` —— L-2
  * `CollapsedLibrarySyncTests` —— P1-1（报告定 P1，实际 P2）
  * `SayPatchNoResurrectionTests` —— P2-7
  * `DeleteReentrancyTests`    —— P2-9
  * `CopyInFlightSwitchTests`  —— P2-8
  * `CopyNameLengthTests`      —— R-10 / R-11
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

from core.parser import (
    build_export,
    merge_edited_entry,
    normalize_entry,
    parse_worldbook,
    tavern_only_signals,
)
from core.positions import entry_position
from core.storage import (
    BOOK_NAME_MAX_LEN,
    validate_scope,
)

from tests.match_test_support import FakeRequest, load_plugin_module, make_logger

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "views" / "worldinfo" / "app.js"
STYLE_CSS = ROOT / "views" / "worldinfo" / "style.css"
I18N_JS = ROOT / "views" / "worldinfo" / "i18n.js"

NODE = shutil.which("node")

_module = load_plugin_module()
_Store = _module.WorldInfoStore


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _js_function(src: str, name: str) -> str:
    """抠出 `function name(...) { ... }` 整段（按花括号配平）。"""
    start = src.index(f"function {name}(")
    depth = 0
    for index in range(start, len(src)):
        char = src[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return src[start:index + 1]
    raise AssertionError(f"未找到 {name}() 的结束括号")


# ---------------------------------------------------------------------------
# P2-5 · position 的三方口径（并入 0.4.4 F-10 收尾）
# ---------------------------------------------------------------------------

V2_SHAPED_IN_ST_BOOK = {
    "keys": ["dragon"],
    "content": "hi",
    "position": "before_char",
    "extensions": {"position": 4},
}
PLAIN_ST_BOTH = {
    "key": ["a"],
    "content": "x",
    "position": "after_char",
    "extensions": {"position": 0},
}


class PositionVocabularyTests(unittest.TestCase):
    def test_v2_shaped_entry_in_st_book_reads_extension(self):
        """P2-5：旧行为返回 'before_char'，运行时却是 4。"""
        self.assertEqual(normalize_entry(V2_SHAPED_IN_ST_BOOK, character_book=False)["position"], 4)

    def test_read_path_agrees_with_runtime(self):
        norm = normalize_entry(V2_SHAPED_IN_ST_BOOK, character_book=False)
        self.assertEqual(entry_position(norm, False), 4)

    def test_write_path_can_actually_change_every_position(self):
        """伤害不止「显示错」：旧行为下 2/3/4/5/6/7 提交后磁盘一个字节都不写。"""
        for target in (0, 1, 2, 3, 4, 5, 6, 7):
            with self.subTest(target=target):
                merged = merge_edited_entry(dict(V2_SHAPED_IN_ST_BOOK), {"position": target},
                                            character_book=False)
                self.assertEqual(
                    entry_position(normalize_entry(merged, character_book=False), False),
                    target,
                )

    def test_unchanged_equivalent_value_does_not_materialise_defaults(self):
        merged = merge_edited_entry(dict(V2_SHAPED_IN_ST_BOOK), {"position": 4},
                                    character_book=False)
        self.assertEqual(merged.get("position"), "before_char")
        self.assertEqual(merged.get("extensions", {}).get("position"), 4)

    def test_plain_st_entry_still_ignores_extensions_position(self):
        """F-10 反向保护：纯 ST 条目一个都不能回退读扩展值。"""
        self.assertEqual(normalize_entry(PLAIN_ST_BOTH, character_book=False)["position"],
                         "after_char")
        self.assertEqual(
            tavern_only_signals({"key": ["a"], "extensions": {"position": "bad"}},
                                character_book=False),
            [],
        )

    def test_v2_shaped_entry_without_top_level_position_still_reads_extension(self):
        entry = {"keys": ["雪原"], "content": "x", "extensions": {"position": 4}}
        self.assertEqual(normalize_entry(entry, character_book=False)["position"], 4)

    def test_dirty_extension_falls_back_to_top_level_not_none(self):
        entry = {"keys": ["d"], "content": "x", "position": "before_char",
                 "extensions": {"position": "garbage"}}
        self.assertEqual(normalize_entry(entry, character_book=False)["position"], "before_char")


# ---------------------------------------------------------------------------
# P2-4 · 冗余 deepcopy
# ---------------------------------------------------------------------------


class DeepcopyBudgetTests(unittest.TestCase):
    DOC = {
        "name": "big",
        "entries": [{"uid": i, "key": [f"k{i}"], "content": "x" * 50} for i in range(5)],
    }

    def test_parse_worldbook_copies_entries_once(self):
        """document 是私有局部对象，返回时不该再整份深拷。

        必须**数次数**，不能只断言「不是同一个对象」—— 恢复那一次冗余深拷后，
        对象依旧不是同一个，那个断言会活下来（变异 M2 第一版就没被杀死）。
        """
        import copy as copy_module
        from unittest import mock

        original = copy_module.deepcopy
        calls: list[int] = []

        def counting(value, *args, **kwargs):
            calls.append(1)
            return original(value, *args, **kwargs)

        with mock.patch.object(copy_module, "deepcopy", counting):
            parse_worldbook(self.DOC, "b.json")

        # 1 次摊平 payload + 每条条目 1 次。多出来的就是 document 的冗余全量深拷。
        self.assertEqual(
            len(calls), len(self.DOC["entries"]) + 1,
            f"deepcopy 次数 {len(calls)}，期望 {len(self.DOC['entries']) + 1}",
        )

    def test_add_book_owned_skips_the_defensive_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _Store(Path(tmp) / "worldinfo", logger=make_logger())
            fresh = {"name": "A", "format": "st_entries_array", "entries": []}
            created = store.add_book(fresh, owned=True)
            # owned=True 会原地改入参（这正是「省掉一次拷贝」的含义）
            self.assertEqual(fresh.get("id"), created["id"])

            plain = {"name": "B", "format": "st_entries_array", "entries": []}
            other = store.add_book(plain)
            self.assertIsNone(plain.get("id"))
            self.assertNotEqual(other["id"], created["id"])

    def test_copy_is_still_isolated(self):
        """省拷贝不能把隔离性弄丢：改副本不许影响原书。"""
        with tempfile.TemporaryDirectory() as tmp:
            store = _Store(Path(tmp) / "worldinfo", logger=make_logger())
            src = store.add_book(parse_worldbook(self.DOC, "b.json"), owned=True)
            dup_src = store.get_book(src["id"])
            for key in ("id", "order", "updated_at"):
                dup_src.pop(key, None)
            dup = store.add_book(dup_src, owned=True)

            edited = store.get_book(dup["id"])
            edited["entries"][0]["data"]["content"] = "改过的"
            store.save_book(edited)
            self.assertNotEqual(
                store.get_book(src["id"])["entries"][0]["data"]["content"], "改过的"
            )


# ---------------------------------------------------------------------------
# P2-1 · scope 写路径 fail-closed
# ---------------------------------------------------------------------------


class ScopeWriteValidationTests(unittest.TestCase):
    def test_non_mapping_is_rejected(self):
        for bad in (None, [], "global", 3):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_scope(bad)

    def test_misspelled_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_scope({"mode": "select", "target_umos": ["group:1"]})

    def test_misspelled_persona_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_scope({"persona_mode": "select", "persona_ids": ["p1"]})

    def test_valid_values_and_case_are_accepted(self):
        self.assertEqual(validate_scope({"mode": " SELECTED ",
                                         "target_umos": ["a"]})["mode"], "selected")
        self.assertEqual(validate_scope({})["mode"], "global")

    def test_mapping_proxy_is_still_accepted(self):
        """冻结视图是 Mapping，不能被写路径拒掉（OPT-3 契约）。"""
        frozen = MappingProxyType({"mode": "global"})
        self.assertEqual(validate_scope(frozen)["mode"], "global")

    def test_save_group_treats_blank_string_as_inherit(self):
        """纯空白串曾经会落进 validate_scope → 变成强制全局。"""
        with tempfile.TemporaryDirectory() as tmp:
            store = _Store(Path(tmp) / "worldinfo", logger=make_logger())
            group = store.save_group({"name": "组", "scope": "   "})
            self.assertIsNone(group.get("scope"))
            group2 = store.save_group({"id": group["id"], "name": "组", "scope": None})
            self.assertIsNone(group2.get("scope"))

    def test_save_group_still_rejects_typos(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _Store(Path(tmp) / "worldinfo", logger=make_logger())
            with self.assertRaises(ValueError):
                store.save_group({"name": "组", "scope": {"mode": "select"}})


# ---------------------------------------------------------------------------
# P2-3 · reorder_books 不该全库读入
# ---------------------------------------------------------------------------


class ReorderBooksIsolationTests(unittest.TestCase):
    def test_only_target_files_are_touched(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _Store(Path(tmp) / "worldinfo", logger=make_logger())
            ids = [store.add_book({"name": f"书{i}", "format": "st_entries_array",
                                   "entries": []})["id"] for i in range(4)]
            changed = store.reorder_books([ids[2], ids[0]])
            self.assertEqual(changed, 2)
            self.assertEqual(store.get_book(ids[2])["order"], 0)
            self.assertEqual(store.get_book(ids[0])["order"], 1)
            # 未出现在列表里的书不该被改动
            self.assertEqual(store.get_book(ids[1])["order"], 1)

    def test_does_not_glob_the_whole_library(self):
        """结构断言：实现里不能再出现 `glob("*.json")`。

        只查代码段：docstring 里为了说明「旧写法是什么」提到了这个调用，
        直接对整个函数做 ``assertNotIn`` 会把自己的说明文字当成违规代码。
        """
        source = _read(ROOT / "core" / "storage.py")
        body = source.split("def reorder_books(", 1)[1].split("def move_books(", 1)[0]
        code = body.split('"""', 2)[-1] if body.count('"""') >= 2 else body
        self.assertNotIn('glob("*.json")', code)
        self.assertIn("self.books_dir / f\"{book_id}.json\"", code)
        # 0.4.7 P2-1：内容 id 校验已删（`_read_book()` 恒把 id 覆写成文件名 stem，
        # 该分支不可达）。它里面的 self.logger.debug 也没判 None。
        self.assertNotIn('book.get("id")', code)
        self.assertNotIn("skip reorder", code)

    def test_mismatched_content_id_is_normalised_not_skipped(self):
        """P2-1：文件名 stem 是权威 ID，失配时由 `_read_book()` 自愈，不再跳过。

        旧用例（`test_file_with_mismatched_content_id_is_skipped`）是**假阳性**：
        它只建 1 本书（`order` 一开始就是 0），`book["order"] != next_order` 为
        False，所以巧合返回 0 —— 并没有真的走到「跳过」分支，而那个分支本身
        也不可达。现在同时用 2 本书把顺序真实打乱，才能分辨「跳过」与「重排」。
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "worldinfo"
            store = _Store(root, logger=make_logger())
            first = store.add_book({"name": "一", "format": "st_entries_array", "entries": []})
            second = store.add_book({"name": "二", "format": "st_entries_array", "entries": []})
            self.assertEqual(second["order"], 1)

            path = root / "books" / f"{second['id']}.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["id"] = "deadbeefdeadbeef"
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            store._invalidate_book_caches(path, second["id"])

            changed = store.reorder_books([second["id"], first["id"]])
            # 两本都要重排（second: 1 -> 0，first: 0 -> 1）
            self.assertEqual(changed, 2, "失配文件不应该被跳过")
            on_disk = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(on_disk["order"], 0)
            # _read_book() 的既定契约：内存与落盘都改回文件名 stem
            self.assertEqual(on_disk["id"], second["id"])

    def test_no_logger_store_does_not_crash_on_reorder(self):
        """P2-1 副作用：`WorldInfoStore(root)` 默认 logger=None，reorder 不能炸。"""
        with tempfile.TemporaryDirectory() as tmp:
            store = _Store(Path(tmp) / "worldinfo")  # 不传 logger
            self.assertIsNone(store.logger)
            ids = [store.add_book({"name": f"书{i}", "format": "st_entries_array",
                                   "entries": []})["id"] for i in range(3)]
            # 初始 order = 0/1/2；逆序后只有首尾两本真的变了（中间那本恰好仍是 1）
            self.assertEqual(store.reorder_books(list(reversed(ids))), 2)
            self.assertEqual([store.get_book(i)["order"] for i in reversed(ids)], [0, 1, 2])

    def test_invalid_ids_are_skipped_not_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _Store(Path(tmp) / "worldinfo", logger=make_logger())
            first = store.add_book({"name": "一", "format": "st_entries_array", "entries": []})
            second = store.add_book({"name": "二", "format": "st_entries_array", "entries": []})
            # 非法 id 不能抛，也不能占掉 next_order
            changed = store.reorder_books(["../escape", second["id"], first["id"]])
            self.assertEqual(store.get_book(second["id"])["order"], 0)
            self.assertEqual(store.get_book(first["id"])["order"], 1)
            self.assertGreaterEqual(changed, 1)


# ---------------------------------------------------------------------------
# P2-2 · 500 脱敏与假 500
# ---------------------------------------------------------------------------


class ServerErrorHygieneTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.plugin = object.__new__(_module.Main)
        self.plugin.logger = make_logger()
        self.plugin.store = _Store(Path(self._tmp.name) / "worldinfo", logger=make_logger())
        self.plugin.config = None

    def test_decorator_turns_oserror_into_sanitised_500(self):
        decorator = getattr(_module, "_user_input_errors")

        async def boom(self):
            raise PermissionError(13, "Permission denied", r"C:\Users\secret\worldinfo")

        wrapped = decorator(boom)
        result = asyncio.run(wrapped(self.plugin))
        self.assertEqual(result["status"], 500)
        self.assertNotIn("C:\\Users", json.dumps(result, ensure_ascii=False))

    def test_damaged_file_still_wins_over_oserror(self):
        decorator = getattr(_module, "_user_input_errors")
        damaged = _module.DamagedFileError("books/x.json", "boom")

        async def boom(self):
            raise damaged

        result = asyncio.run(decorator(boom)(self.plugin))
        self.assertEqual(result["status"], 409)
        self.assertEqual(result["data"]["code"], "DAMAGED_FILE")

    def test_clear_state_best_effort_swallows_oserror(self):
        helper = getattr(_module, "_clear_state_best_effort")

        def failing():
            raise OSError(28, "No space left on device")

        helper(self.plugin.logger, failing)  # 不抛

    def test_main_data_survives_a_failing_state_cleanup(self):
        """sessions/ 写不进去时，删书仍然要报成功。"""
        store = self.plugin.store
        book = store.add_book({"name": "书", "format": "st_entries_array", "entries": []})

        def failing(book_id):
            raise OSError(13, "Permission denied")

        store.clear_book_state = failing  # type: ignore[assignment]
        _module.request = FakeRequest({"id": book["id"]})
        result = asyncio.run(self.plugin.api_book_delete())
        self.assertTrue(result["deleted"])
        self.assertFalse((Path(self._tmp.name) / "worldinfo" / "books" / f"{book['id']}.json").exists())

    def test_mkdir_is_inside_the_try_block(self):
        """结构断言：三处 mkdir 都必须在 try 内，否则 OSError 绕过脱敏。

        判据不能只找“前面有没有 try”：得同时看缩进 —— 写在 try 外时是 8 空格，
        写进 try 内是 12 空格。
        """
        lines = _read(ROOT / "main.py").splitlines()
        for anchor in ('staging.mkdir(parents=True, exist_ok=True)',
                       'export_dir.mkdir(parents=True, exist_ok=True)'):
            with self.subTest(anchor=anchor):
                found = [i for i, line in enumerate(lines) if anchor in line]
                self.assertTrue(found, f"未找到 {anchor}")
                for i in found:
                    self.assertTrue(
                        lines[i].startswith("            "),
                        f"mkdir 不在 try 内（缩进 {len(lines[i]) - len(lines[i].lstrip())}）: {lines[i]}",
                    )
                    window = lines[max(0, i - 15):i]
                    self.assertIn("        try:", window, f"mkdir 上方 15 行内没有 try: {anchor}")

    def test_export_oserror_branch_logs_the_failure(self):
        """脱敏不等于静默（0.4.7 §3 补充项）。

        实测修复前这一分支 logger 调用数为 **0**：用户看到 500「导出失败：...」，
        管理员翻日志却找不到任何记录，磁盘满 / 目录被占时无从定位。
        """
        calls: list[str] = []

        def bump(name):
            def inner(*args, **kwargs):
                calls.append(name)
            return inner

        logger = type("L", (), {
            name: staticmethod(bump(name))
            for name in ("exception", "warning", "debug", "error")
        })()
        self.plugin.logger = logger
        book = self.plugin.store.add_book(
            {"name": "书", "format": "st_entries_array", "entries": []}
        )
        # 让 exports 目录建不出来：同名路径上放一个普通文件 → mkdir 抛 OSError
        (self.plugin.store.root / "exports").write_text("not a dir", encoding="utf-8")

        _module.request = FakeRequest(query={"id": book["id"]})
        result = asyncio.run(self.plugin.api_export())

        self.assertEqual(result["status"], 500)
        # 响应仍必须脱敏：不能出现宿主机路径
        self.assertNotIn("secret", json.dumps(result, ensure_ascii=False))
        self.assertIn("exception", calls, f"OSError 分支没有记录日志：{calls}")


# ---------------------------------------------------------------------------
# P2-6 · run_activation 的 settings 脏值
# ---------------------------------------------------------------------------


class ActivationSettingsSanitisingTests(unittest.TestCase):
    def _run(self, buffer, settings, content_len=100):
        """按需构造内容长度。

        预算用例必须用**超过默认 24000** 的内容，否则「负数是否回退 24000」
        观察不到（100 字在负数原样透传与回退 24000 两种实现下都激活）；
        整体词用例相反，内容必须小到不触发预算。
        """
        from core.runtime import run_activation

        book = {
            "id": "b1",
            "name": "B1",
            "enabled": True,
            "format": "st_entries_array",
            "entries": [{"uid": "1", "data": {"uid": 1, "key": ["cat"],
                                               "content": "x" * content_len}}],
        }
        return run_activation([book], buffer, settings)

    def test_negative_budget_is_not_unlimited(self):
        """负数预算旧行为 = 一条都不截断，与「尽量少注入」正好相反。"""
        self.assertEqual(self._run("cat", {"budget_chars": -10}, content_len=30000)["activated"], [])

    def test_zero_budget_still_means_unlimited(self):
        # 0 是既有契约：无限制，不能被负数修复误伤
        self.assertEqual(len(self._run("cat", {"budget_chars": 0}, content_len=30000)["activated"]), 1)

    def test_explicit_none_keeps_whole_word_matching_on(self):
        """``match_whole_words: None`` 不能被 bool(None) 翻成 False。"""
        self.assertEqual(self._run("concatenate", {"match_whole_words": None})["activated"], [])
        self.assertEqual(len(self._run("cat", {"match_whole_words": None})["activated"]), 1)

    def test_explicit_false_still_disables_whole_word_matching(self):
        self.assertEqual(len(self._run("concatenate", {"match_whole_words": False})["activated"]), 1)


# ---------------------------------------------------------------------------
# L-1 · 导出对冻结视图 / 非 Mapping 条目的防护
# ---------------------------------------------------------------------------


class ExportFrozenViewTests(unittest.TestCase):
    def _book(self):
        parsed = parse_worldbook(
            '{"name":"t","entries":{"0":{"uid":0,"key":["a"],"content":"hi"}}}', "t.json"
        )
        return parsed

    def test_build_export_accepts_a_frozen_book(self):
        from core.parser import freeze_value

        book = self._book()
        frozen = MappingProxyType({key: freeze_value(value) if key != "entries" else tuple(
            MappingProxyType(dict(item)) for item in value
        ) for key, value in book.items()})
        # 不能抛 TypeError: cannot pickle 'mappingproxy' object
        exported = build_export(frozen)
        self.assertIn("entries", exported)

    def test_build_export_skips_non_mapping_entries_in_object_form(self):
        """对象形态（entries 是映射）：走 ``value[key] = data`` 分支。"""
        book = self._book()
        self.assertEqual(book.get("format"), "st_entries_object")
        book["entries"] = ["垃圾", None, book["entries"][0]]
        exported = build_export(book)
        self.assertEqual(len(exported["entries"]), 1)

    def test_build_export_skips_non_mapping_entries_in_array_form(self):
        """数组形态（entries 是 list）：走 ``[... for item in entries]`` 分支。

        两个分支的守卫是**各自独立**的，只测其中一个时另一个的变异会活下来
        （变异 M12 第一版就只改了数组分支而没被杀死）。
        """
        parsed = parse_worldbook('{"name":"t","entries":[{"uid":0,"key":["a"],"content":"hi"}]}',
                                 "t.json")
        self.assertEqual(parsed.get("format"), "st_entries_array")
        parsed["entries"] = ["垃圾", None, parsed["entries"][0]]
        exported = build_export(parsed)
        self.assertEqual(len(exported["entries"]), 1)

    def test_write_export_zip_uses_mapping_not_dict(self):
        source = _read(ROOT / "core" / "exporter.py")
        body = source.split("def write_export_zip(", 1)[1]
        self.assertIn("isinstance(book, Mapping)", body)
        self.assertNotIn("isinstance(book, dict)", body)


# ---------------------------------------------------------------------------
# L-2 · enabled 与批量数组上限
# ---------------------------------------------------------------------------


class BookSaveEnabledTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.plugin = object.__new__(_module.Main)
        self.plugin.logger = make_logger()
        self.plugin.store = _Store(Path(self._tmp.name) / "worldinfo", logger=make_logger())
        self.plugin.config = None

    def _save(self, payload):
        _module.request = FakeRequest(payload)
        return asyncio.run(self.plugin.api_book_save())

    def test_create_honours_enabled_false(self):
        result = self._save({"name": "A", "enabled": False})
        self.assertIs(result["book"]["enabled"], False)

    def test_create_rejects_non_bool_enabled(self):
        result = self._save({"name": "A", "enabled": "bad"})
        self.assertEqual(result["status"], 400)

    def test_explicit_null_enabled_is_treated_as_absent(self):
        result = self._save({"name": "A", "enabled": None})
        self.assertIs(result["book"]["enabled"], True)

    def test_update_still_validates_enabled(self):
        created = self._save({"name": "A"})
        result = self._save({"id": created["book"]["id"], "enabled": 1})
        self.assertEqual(result["status"], 400)


class BulkArrayLimitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.plugin = object.__new__(_module.Main)
        self.plugin.logger = make_logger()
        self.plugin.store = _Store(Path(self._tmp.name) / "worldinfo", logger=make_logger())
        self.plugin.config = None

    def test_books_toggle_rejects_oversized_ids(self):
        cap = _module.MAX_BULK_BOOK_IDS
        _module.request = FakeRequest({"ids": ["a" * 8] * (cap + 1), "enabled": True})
        result = asyncio.run(self.plugin.api_books_toggle())
        self.assertEqual(result["status"], 400)
        self.assertIn(str(cap), result["error"])

    def test_entries_bulk_rejects_oversized_uids(self):
        cap = _module.MAX_BULK_ENTRY_UIDS
        _module.request = FakeRequest({
            "book_id": "aaaaaaaaaaaaaaaa",
            "uids": [str(i) for i in range(cap + 1)],
            "patch": {"disable": True},
        })
        result = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(result["status"], 400)

    def test_caps_exist_and_are_generous(self):
        self.assertGreaterEqual(_module.MAX_BULK_BOOK_IDS, 1000)
        self.assertGreaterEqual(_module.MAX_BULK_ENTRY_UIDS, 10000)


# ---------------------------------------------------------------------------
# 前端：P1-1 / P2-7 / P2-9 / P2-8 / R-10 / R-11
# ---------------------------------------------------------------------------


class FrontendSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = _read(APP_JS)

    def test_collapsed_render_library_syncs_the_topbar(self):
        """P1-1：折叠早退分支必须补 syncBookActionButtons()。"""
        body = self.js.split("function renderLibrary() {", 1)[1].split("};\n", 1)[0]
        collapsed = body.split("if (state.libCollapsed) {", 1)[1].split("return;", 1)[0]
        self.assertIn("syncBookActionButtons();", collapsed)

    def test_save_patch_does_not_fall_back_to_the_stale_snapshot(self):
        """P2-7：`|| entry` 会让已删条目以旧快照复活。"""
        fn = _js_function(self.js, "savePatch")
        self.assertNotIn("|| entry;", fn)
        self.assertIn("if (!latest) return;", fn)

    def test_delete_has_a_reentrancy_lock(self):
        """P2-9：批量删书必须与 copyingBook 同款加锁。"""
        self.assertIn("let deletingBooks = false;", self.js)
        body = _js_function(self.js, "syncBookActionButtons")
        self.assertIn("deletingBooks ||", body)
        handler = self.js.split('$("#deleteBookBtn").onclick', 1)[1].split(
            '$("#newBookBtn")', 1
        )[0]
        self.assertIn("if (deletingBooks) return;", handler)
        self.assertIn("deletingBooks = true;", handler)
        self.assertIn("} finally {", handler)
        self.assertIn("deletingBooks = false;", handler.split("} finally {", 1)[1])

    def test_copy_switch_is_guarded_by_four_conditions(self):
        """P2-8：在途期间用户切书 / 开编辑器，回来不能强切。"""
        handler = self.js.split('$("#copyBookBtn").onclick', 1)[1].split(
            '$("#deleteBookBtn").onclick', 1
        )[0]
        for needle in ("const originBookId = state.activeBookId;",
                       "!state.libMulti",
                       "state.activeBookId === originBookId",
                       "!editor.draft",
                       "!editor.saving"):
            with self.subTest(needle=needle):
                self.assertIn(needle, handler)

    def test_copy_root_name_limits_are_consistent(self):
        """R-11：copyRootName 与 uniqueCopyName 的上限必须一致。"""
        region = self.js.split("const BOOK_NAME_MAX = ", 1)[1].split(
            '$("#renameBookBtn").onclick', 1
        )[0]
        limits = re.findall(r"for \(let n = 2; n < (\d+);", region)
        self.assertEqual(len(limits), 2, f"应有两处编号循环: {limits}")
        self.assertEqual(limits[0], limits[1])

    def test_name_cap_matches_the_backend(self):
        """R-10：前端 BOOK_NAME_MAX 必须等于后端 BOOK_NAME_MAX_LEN。"""
        match = re.search(r"const BOOK_NAME_MAX = (\d+);", self.js)
        self.assertIsNotNone(match)
        self.assertEqual(int(match.group(1)), BOOK_NAME_MAX_LEN)

    def test_backend_copy_suffix_matches_the_zh_template(self):
        """后端兜底名用的后缀必须与前端中文模板一致。"""
        suffix = _module.COPY_NAME_SUFFIX
        self.assertEqual(suffix, "（副本）")
        i18n = _read(I18N_JS)
        self.assertIn('"lib.copyName": "{name}（副本{n}）"', i18n)

    def test_pager_can_scroll(self):
        css = _read(STYLE_CSS)
        rule = css.split(".pager{", 1)[1].split("}", 1)[0]
        self.assertIn("overflow-x:auto", rule)
        self.assertIn("min-width:0", rule)


@unittest.skipUnless(NODE, "需要 node 才能执行 JS 行为验证")
class CopyNameLengthTests(unittest.TestCase):
    """R-10：满长书名复制后必须**名字不同**，否则去重集合当场失效。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _read(APP_JS)
        start = cls.src.index("const BOOK_NAME_MAX = ")
        end = cls.src.index('$("#renameBookBtn").onclick', start)
        cls.region = cls.src[start:end]

    def _run(self, books, base):
        script = (
            'const fs = require("fs");\n'
            'const vm = require("vm");\n'
            "vm.runInThisContext(fs.readFileSync(" + json.dumps(str(I18N_JS)) + ', "utf8"));\n'
            'const T = (key, params) => globalThis.WorldInfoI18n.translate("zh", key, params);\n'
            "const state = { books: " + json.dumps(books, ensure_ascii=False)
            + ".map((name) => ({ name })) };\n"
            + self.region
            + "\nprocess.stdout.write(JSON.stringify(uniqueCopyName("
            + json.dumps(base, ensure_ascii=False) + ")));\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "harness.js"
            path.write_text(script, encoding="utf-8", newline="\n")
            proc = subprocess.run([NODE, str(path)], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_max_length_name_still_gets_a_suffix(self):
        long_name = "长" * BOOK_NAME_MAX_LEN
        got = self._run([long_name], long_name)
        self.assertNotEqual(got, long_name, "副本名与原名相同 → 去重失效")
        self.assertTrue(got.endswith("（副本）"), got)
        self.assertLessEqual(len(got), BOOK_NAME_MAX_LEN, "超出后端 160 字上限必被截断")

    def test_second_copy_of_max_length_name_differs(self):
        long_name = "长" * BOOK_NAME_MAX_LEN
        first = self._run([long_name], long_name)
        second = self._run([long_name, first], first)
        self.assertNotEqual(first, second)
        self.assertLessEqual(len(second), BOOK_NAME_MAX_LEN)

    def test_normal_name_is_unchanged_behaviour(self):
        self.assertEqual(self._run([], "大肥鱼"), "大肥鱼（副本）")
        self.assertEqual(self._run(["大肥鱼", "大肥鱼（副本）"], "大肥鱼"), "大肥鱼（副本 2）")

    def test_truncated_legacy_suffix_is_stripped(self):
        """历史遗留：后缀被 160 上限砍成「（副」时也要能归一回根名。"""
        base = "长" * 158
        legacy = base + "（副"
        got = self._run([base, legacy], legacy)
        self.assertEqual(len(got), BOOK_NAME_MAX_LEN)
        self.assertTrue(got.endswith("（副本）"), got)


# ---------------------------------------------------------------------------
# 0.4.7 复测报告（audit_report_v0_4_7_full.md）的修复
# ---------------------------------------------------------------------------


class NextBookOrderCacheTests(unittest.TestCase):
    """P2-5：`_next_book_order()` 必须复用 `_meta_cache`，不能在锁内全库解析。"""

    def test_warm_cache_does_not_call_read_book(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _Store(Path(tmp) / "worldinfo", logger=make_logger())
            for i in range(5):
                store.add_book({"name": f"书{i}", "format": "st_entries_array", "entries": []})
            store.list_books()  # 预热 _meta_cache

            calls = {"n": 0}
            original = store._read_book

            def counting(path):
                calls["n"] += 1
                return original(path)

            store._read_book = counting  # type: ignore[assignment]
            order = store._next_book_order(None)
            self.assertEqual(order, 5)
            self.assertEqual(calls["n"], 0, f"预热后仍解析了 {calls['n']} 次书文件")

    def test_cold_cache_falls_back_to_read_book(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _Store(Path(tmp) / "worldinfo", logger=make_logger())
            for i in range(3):
                store.add_book({"name": f"书{i}", "format": "st_entries_array", "entries": []})
            self.assertEqual(store._next_book_order(None), 3)

    def test_result_matches_the_slow_path(self):
        """缓存路径与直读路径必须给出同一个 order。"""
        with tempfile.TemporaryDirectory() as tmp:
            store = _Store(Path(tmp) / "worldinfo", logger=make_logger())
            group = store.save_group({"name": "组"})
            store.add_book({"name": "顶层", "format": "st_entries_array", "entries": []})
            store.add_book({"name": "组内", "format": "st_entries_array",
                            "entries": [], "group_id": group["id"]})
            store.list_books()
            self.assertEqual(store._next_book_order(None), 1)
            self.assertEqual(store._next_book_order(group["id"]), 1)

    def test_uses_three_tuple_cache_shape(self):
        """结构断言：必须用 `(st_mtime_ns, st_size)` 三元组，元数据在 `[2]`。

        写成二元组或读错下标不会报错，只会让缓存**永不命中** —— 等于零收益，
        而这正是本项要解决的问题，所以必须锁住。
        """
        source = _read(ROOT / "core" / "storage.py")
        body = source.split("def _next_book_order(", 1)[1].split("def reorder_books(", 1)[0]
        code = body.split('"""', 2)[-1] if body.count('"""') >= 2 else body
        self.assertIn("self._cache_path_key(path)", code)
        self.assertIn("cached[0] == stat.st_mtime_ns", code)
        self.assertIn("cached[1] == stat.st_size", code)
        self.assertIn("cached[2]", code)


class ScanDepthSanitisingTests(unittest.TestCase):
    """L-1：`scan_depth < 0` 必须回退默认 3（与 budget_chars 对称）。"""

    BOOK = {
        "id": "b1", "name": "B1", "enabled": True, "format": "st_entries_array",
        "entries": [{"uid": "0", "data": {"key": ["hello"], "content": "world"}}],
    }

    def _run(self, settings):
        from core.runtime import run_activation

        return run_activation([dict(self.BOOK)], ["old", "hello"], settings)["activated"]

    def test_negative_depth_falls_back_to_default(self):
        # 缺省 scan_depth=3 时会扫到 "hello"，负数旧行为则被钳成 0、一条都不命中
        self.assertEqual(len(self._run({"scan_depth": -5})), 1)

    def test_zero_depth_is_still_valid(self):
        # 0 是合法值（只扫本轮），不能被负数修复误伤
        self.assertEqual(len(self._run({"scan_depth": 0})), 0)

    def test_default_and_explicit_positive_still_work(self):
        self.assertEqual(len(self._run({})), 1)
        self.assertEqual(len(self._run({"scan_depth": 3})), 1)


# ---------------------------------------------------------------------------
# P2-5（0.4.4 F-10 收尾之前的第 4 处）· 缺省 position 的默认值
# ---------------------------------------------------------------------------


class MissingPositionDefaultTests(unittest.TestCase):
    """P2-4（v0.4.7 复测）：ST 书 + V2 形态 + 缺省 position。"""

    ORIG = {"keys": ["foo"], "content": "bar"}

    def test_v2_shaped_entry_defaults_to_after_char(self):
        # 行为变更：从 0 对齐为 1（与 V2 及写路径一致）
        self.assertEqual(normalize_entry(self.ORIG, character_book=False)["position"], "after_char")

    def test_position_one_is_now_writable(self):
        merged = merge_edited_entry(dict(self.ORIG), {"position": 1}, character_book=False)
        self.assertEqual(normalize_entry(merged, character_book=False)["position"], "after_char")
        # 已经等于默认值，所以不该把默认值物化进源 JSON
        self.assertNotIn("position", merged)

    def test_position_zero_is_writable(self):
        merged = merge_edited_entry(dict(self.ORIG), {"position": 0}, character_book=False)
        self.assertEqual(normalize_entry(merged, character_book=False)["position"], 0)

    def test_plain_st_entry_still_defaults_to_before(self):
        """F-10 反向保护：没有 V2 形态的条目默认位置必须仍是 0。"""
        self.assertEqual(normalize_entry({"key": ["a"], "content": "x"})["position"], 0)

    def test_v2_book_still_defaults_to_after_char(self):
        self.assertEqual(
            normalize_entry({"content": "x"}, character_book=True)["position"], "after_char"
        )


class CopyNameCodePointTests(unittest.TestCase):
    """P2-2：`copyNameFor()` 必须按 Unicode 码点切片，不能切碎代理对。"""

    @unittest.skipUnless(NODE, "需要 node 才能执行 JS 行为验证")
    def test_emoji_name_is_not_split(self):
        script = (
            'const fs = require("fs");\nconst vm = require("vm");\n'
            "vm.runInThisContext(fs.readFileSync(" + json.dumps(str(I18N_JS)) + ', "utf8"));\n'
            'var T = (k, p) => globalThis.WorldInfoI18n.translate("zh", k, p);\n'
            + _read(APP_JS)[
                _read(APP_JS).index("const BOOK_NAME_MAX = "):
                _read(APP_JS).index('$("#renameBookBtn").onclick')
            ]
            + '\nconst name = "a" + "\\u{1F600}".repeat(79) + "b";\n'
            "const out = copyNameFor(name, \"\");\n"
            "let lone = 0;\n"
            "for (let i = 0; i < out.length; i++) {\n"
            "  const c = out.charCodeAt(i);\n"
            "  if (c >= 0xd800 && c <= 0xdbff) {\n"
            "    const n = out.charCodeAt(i + 1);\n"
            "    if (!(n >= 0xdc00 && n <= 0xdfff)) lone++;\n"
            "  } else if (c >= 0xdc00 && c <= 0xdfff) {\n"
            "    const p = out.charCodeAt(i - 1);\n"
            "    if (!(p >= 0xd800 && p <= 0xdbff)) lone++;\n"
            "  }\n"
            "}\n"
            "process.stdout.write(JSON.stringify({"
            "lone: lone, len: [...out].length, "
            "surrogateSafe: Buffer.from(out, 'utf8').toString('utf8') === out}));\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "h.js"
            path.write_text(script, encoding="utf-8", newline="\n")
            proc = subprocess.run([NODE, str(path)], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["lone"], 0, "出现孤立代理项 -> 后端 UTF-8 落盘会 500")
        self.assertLessEqual(result["len"], BOOK_NAME_MAX_LEN)
        self.assertTrue(result["surrogateSafe"])

    def test_uses_code_point_slicing(self):
        """结构断言：不能再出现 `.slice(0, room)`（按 UTF-16 码元切）。"""
        js = _read(APP_JS)
        body = js.split("function copyNameFor(", 1)[1].split("\n  }", 1)[0]
        self.assertIn("[...String(base)]", body)
        self.assertIn("[...suffix].length", body)
        self.assertNotIn("String(base).slice(", body)


class ScrollbarThumbTests(unittest.TestCase):
    """P2-3：4px 轨道必须重置全局 thumb 的 2px border，否则滑块高度为 0。"""

    def test_thumb_resets_border_and_clip(self):
        css = _read(STYLE_CSS)
        rule = css.split(".top-actions::-webkit-scrollbar-thumb{", 1)[1].split("}", 1)[0]
        self.assertIn("border:0", rule)
        self.assertIn("background-clip:border-box", rule)

    def test_global_thumb_still_uses_content_box(self):
        """反向保护：全局规则不能被顺手改掉（其它滚动条依赖它做内缩）。"""
        css = _read(STYLE_CSS)
        self.assertIn("border:2px solid transparent", css)
        global_rule = css.split("*::-webkit-scrollbar-thumb{", 1)[1].split("}", 1)[0]
        self.assertIn("background-clip:content-box", global_rule)


if __name__ == "__main__":
    unittest.main()
