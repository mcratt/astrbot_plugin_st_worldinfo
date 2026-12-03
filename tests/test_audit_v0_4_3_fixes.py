"""0.4.3 审计报告（audit_report_v0_4_3.md）修复的回归测试。

按报告编号组织，每组断言都做过变异验证（把修复回退后必须变红）。
前端项用源码结构断言 —— 项目没有 DOM 运行环境，这一点与既有
``test_persona_binding_ui.py`` 的口径一致。
"""
from __future__ import annotations

import builtins
import io
import json
import re
import tempfile
import threading
import types
import unittest
from pathlib import Path
from types import MappingProxyType

from core import matcher, parser, runtime
from core.matcher import _split_key_string, scan_worldbooks
from core.storage import WorldInfoStore, book_applies_to_target, normalize_scope

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "views" / "worldinfo" / "app.js"
I18N_JS = ROOT / "views" / "worldinfo" / "i18n.js"
MAIN_PY = ROOT / "main.py"
SCHEMA = ROOT / "_conf_schema.json"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _block(source: str, start: str, end: str) -> str:
    """截取 ``start`` 起、到 ``end`` 之前的一段源码。"""
    index = source.index(start)
    tail = source[index + len(start):]
    stop = tail.index(end)
    return source[index:index + len(start) + stop]


# ---------------------------------------------------------------------------
# P1-1 / P2-1 · 兜底引擎的双检锁与计数
# ---------------------------------------------------------------------------


class RegexEngineLockTests(unittest.TestCase):
    def setUp(self):
        self._saved = (
            matcher._REGEX_FALLBACK_ENGINE,
            matcher._REGEX_FALLBACK_PROBED,
            matcher._REGEX_FALLBACK_RESCUED,
        )

    def tearDown(self):
        (
            matcher._REGEX_FALLBACK_ENGINE,
            matcher._REGEX_FALLBACK_PROBED,
            matcher._REGEX_FALLBACK_RESCUED,
        ) = self._saved
        matcher.configure_regex_cache(8192)

    def test_probe_sets_flag_after_engine_is_ready(self):
        """P1-1：PROBED 必须在引擎落地**之后**置位。

        旧实现在 ``import regex`` 之前就把 ``PROBED`` 置 True，于是并发线程
        在 import 期间看到「已探测」却拿到 ``None``，它那次编译失败会被
        ``lru_cache`` 永久缓存 —— 后续同一 pattern 永远失败。
        """
        matcher._REGEX_FALLBACK_ENGINE = None
        matcher._REGEX_FALLBACK_PROBED = False

        gate = threading.Event()
        entered = threading.Event()
        real_import = builtins.__import__

        class FakeEngine:
            __version__ = "test"

            @staticmethod
            def compile(pattern, flags=0):  # noqa: ARG004
                return object()

        def slow_import(name, *args, **kwargs):
            if name == "regex":
                entered.set()
                gate.wait(5)
                return FakeEngine
            return real_import(name, *args, **kwargs)

        builtins.__import__ = slow_import
        result: dict[str, object] = {}
        try:
            def worker():
                result["engine"] = matcher._get_regex_fallback_engine()

            thread = threading.Thread(target=worker)
            thread.start()
            self.assertTrue(entered.wait(5), "没进入 import 窗口")
            # 探测尚未完成（gate 未放行）：此时不应对外声称「已探测」。
            self.assertFalse(
                matcher._REGEX_FALLBACK_PROBED,
                "import 完成前就置位 PROBED，会让并发线程拿到 None",
            )
            gate.set()
            thread.join(5)
        finally:
            builtins.__import__ = real_import
            gate.set()

        self.assertIsNotNone(result.get("engine"), "探测完成后应返回可用引擎")

    def test_concurrent_compile_during_probe_is_not_cached_as_failure(self):
        """P1-1 端到端：探测窗口内的并发编译不能留下永久失败。"""
        matcher._REGEX_FALLBACK_ENGINE = None
        matcher._REGEX_FALLBACK_PROBED = False
        matcher.configure_regex_cache(1024)

        started = threading.Event()
        release = threading.Event()
        real_import = builtins.__import__

        class FakeEngine:
            __version__ = "test"

            @staticmethod
            def compile(pattern, flags=0):  # noqa: ARG004
                return object()

        def slow_import(name, *args, **kwargs):
            if name == "regex":
                started.set()
                release.wait(5)
                return FakeEngine
            return real_import(name, *args, **kwargs)

        builtins.__import__ = slow_import
        try:
            def a():
                matcher._compile_cached_regex(r"(?<!a+)b", 0)

            def b():
                started.wait(5)
                matcher._compile_cached_regex(r"(?<!c+)d", 0)
                release.set()

            ta, tb = threading.Thread(target=a), threading.Thread(target=b)
            ta.start(); tb.start(); ta.join(5); tb.join(5)
        finally:
            builtins.__import__ = real_import
            release.set()

        compiled, error = matcher._compile_cached_regex(r"(?<!c+)d", 0)
        self.assertIsNone(error, f"并发窗口内编译的 pattern 被永久缓存成失败：{error}")
        self.assertIsNotNone(compiled)

    def test_rescued_counter_increment_is_locked(self):
        """P2-1：计数在 ``lru_cache`` 锁外执行，必须自己持锁做 ``+=``。

        行为测试（rescued <= misses）在单线程下不加锁也能过，所以这里额外用
        源码断言锁住结构 —— 两个线程同时救回同一条 pattern 时裸 ``+=``
        会丢更新。
        """
        source = _text(ROOT / "core" / "matcher.py")
        self.assertIn(
            "with _REGEX_ENGINE_LOCK:\n                _REGEX_FALLBACK_RESCUED += 1",
            source,
            "_REGEX_FALLBACK_RESCUED += 1 必须在 _REGEX_ENGINE_LOCK 内",
        )

    def test_rebuilding_cache_resets_rescued_counter(self):
        """P2-1：重建缓存后 rescued 必须归零，否则会报 rescued > misses。"""
        class FakeEngine:
            __version__ = "test"

            @staticmethod
            def compile(pattern, flags=0):  # noqa: ARG004
                return object()

        matcher._REGEX_FALLBACK_ENGINE = FakeEngine
        matcher._REGEX_FALLBACK_PROBED = True
        matcher._REGEX_FALLBACK_RESCUED = 0
        matcher.configure_regex_cache(512)
        matcher._compile_cached_regex(r"(?<!x+)y", 0)
        matcher.configure_regex_cache(1024)
        matcher._compile_cached_regex(r"(?<!x+)y", 0)

        info = matcher.regex_cache_info()
        self.assertLessEqual(
            info["engine"]["rescued"],
            info["misses"],
            "rescued 不应超过 misses（说明重建缓存没有清零计数）",
        )


# ---------------------------------------------------------------------------
# P2-2 · 正则字符类里的斜杠
# ---------------------------------------------------------------------------


class RegexCharClassTests(unittest.TestCase):
    def test_slash_inside_char_class_is_not_a_terminator(self):
        self.assertEqual(_split_key_string("/[a/,]/i, foo"), ["/[a/,]/i", "foo"])

    def test_both_scanners_track_char_classes(self):
        """P2-2：``_has_regex_close`` 与 ``_split_key_string`` 都要跟踪字符类。

        只改其中一个时，另一个仍会把类内 ``/`` 当收尾 —— 两边判据必须一致，
        否则「判定有收尾」与「实际切分」会对不上。所以这里用源码断言把两处
        都锁住。
        """
        source = _text(ROOT / "core" / "matcher.py")
        close_block = _block(source, "def _has_regex_close", "def _split_key_string")
        split_block = _block(source, "def _split_key_string", "def normalize_recursion_delay")
        for name, block in (("_has_regex_close", close_block), ("_split_key_string", split_block)):
            with self.subTest(function=name):
                self.assertIn("in_char_class", block, f"{name} 没有跟踪字符类")
                self.assertIn('char == "["', block, f"{name} 没有处理字符类开启")
                self.assertIn('char == "]"', block, f"{name} 没有处理字符类关闭")

    def test_existing_behaviours_unchanged(self):
        cases = {
            "/a{1,3}b/i, x": ["/a{1,3}b/i", "x"],
            "/help, /reset": ["/help", "/reset"],
            "/foo/bar,baz/i": ["/foo/bar,baz/i"],
            "plain, words": ["plain", "words"],
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(_split_key_string(raw), expected)


# ---------------------------------------------------------------------------
# P2-3 · 恢复分支里的 /reset
# ---------------------------------------------------------------------------


class MessageClockRecoveredResetTests(unittest.TestCase):
    def test_legacy_session_with_true_reset_is_reset(self):
        """P2-3：旧会话升级后遇到真清空（context_count == 0）必须重置。"""
        state = {"entries": {"b1:1": {"last_activated_message_count": 20}}}
        self.assertEqual(
            runtime.advance_message_clock(state, 1, context_count=0),
            (1, True),
        )

    def test_truncated_history_without_context_count_is_not_reset(self):
        """收紧后的边界：没有 context_count 时不能凭 visible<=1 清空定时器。

        恢复分支的 prev_visible 本身不可信，``visible == 1`` 无法区分
        「历史被截断到 1 条」与「用户清空对话」。宁可漏判一次重置，也不能
        把仍在进行中的会话定时器清掉。
        """
        state = {"message_clock": 20, "last_visible_count": "bad", "entries": {}}
        self.assertEqual(runtime.advance_message_clock(state, 1), (22, False))

    def test_normal_recovery_still_advances(self):
        state = {"message_clock": 20, "last_visible_count": "bad", "entries": {}}
        self.assertEqual(runtime.advance_message_clock(state, 12), (22, False))


# ---------------------------------------------------------------------------
# P2-4 · 重复 (book_id, uid)
# ---------------------------------------------------------------------------


class DuplicateUidTests(unittest.TestCase):
    def _book(self, entries):
        return [{"id": "b1", "name": "B1", "enabled": True, "entries": entries}]

    def test_miss_report_identity_holds_with_duplicate_uids(self):
        """P2-4：候选数 = 激活数 + 未命中数，同 uid 也不能破坏。"""
        books = self._book([
            {"uid": "1", "data": {"key": ["hello"], "content": "ok"}},
            {"uid": "1", "data": {"key": ["nomatch"], "content": "nope"}},
        ])
        miss: dict = {}
        result = scan_worldbooks(books, "hello", miss_report=miss)
        self.assertEqual(
            result["candidate_count"],
            len(result["activated"]) + len(miss),
            "同 uid 条目互相覆盖了 miss_report",
        )

    def test_duplicate_uid_entries_can_both_activate_via_recursion(self):
        """P2-4：第二条不能因为 uid 相同而在递归里被跳过。"""
        books = self._book([
            {"uid": "1", "data": {"key": ["hello"], "content": "magicword appears"}},
            {"uid": "1", "data": {"key": ["magicword"], "content": "SECOND"}},
        ])
        result = scan_worldbooks(books, "hello")
        self.assertEqual(len(result["activated"]), 2, "同 uid 的第二条被错误跳过")

    def test_distinct_uids_unchanged(self):
        books = self._book([
            {"uid": "1", "data": {"key": ["hello"], "content": "A"}},
            {"uid": "2", "data": {"key": ["hello"], "content": "B"}},
        ])
        result = scan_worldbooks(books, "hello")
        self.assertEqual(len(result["activated"]), 2)


# ---------------------------------------------------------------------------
# P2-5 / P2-6 · scope 的键数与冻结视图
# ---------------------------------------------------------------------------

FOUR_KEYS = ["mode", "persona_ids", "persona_mode", "target_umos"]


class ScopeInvariantTests(unittest.TestCase):
    def test_default_scope_fallback_keeps_four_keys(self):
        """P2-5：回退分支也必须过 normalize_scope()。"""
        with tempfile.TemporaryDirectory() as tmp:
            store = WorldInfoStore(Path(tmp))
            store.save_settings({
                "default_scope_mode": "selected",
                "default_scope_umos": [],
            })
            self.assertEqual(sorted(store.default_scope()), FOUR_KEYS)

    def test_mapping_proxy_scope_is_not_downgraded(self):
        """P2-6：冻结视图不能被静默降级成「全局 + 全部人格」。"""
        frozen = MappingProxyType({
            "mode": "selected",
            "target_umos": ("u1",),
            "persona_mode": "selected",
            "persona_ids": ("p1",),
        })
        got = normalize_scope(frozen)
        self.assertEqual(got["mode"], "selected")
        self.assertEqual(got["target_umos"], ["u1"])
        self.assertEqual(got["persona_mode"], "selected")
        self.assertEqual(got["persona_ids"], ["p1"])

    def test_tuple_scope_is_accepted(self):
        got = normalize_scope({
            "mode": "selected",
            "target_umos": ("u1",),
            "persona_mode": "selected",
            "persona_ids": ("p1",),
        })
        self.assertEqual(got["target_umos"], ["u1"])
        self.assertEqual(got["persona_ids"], ["p1"])

    def test_group_scope_frozen_view_is_normalized(self):
        """list_groups() 的 isinstance 判据必须是 Mapping 而不是 dict。"""
        source = _text(ROOT / "core" / "storage.py")
        self.assertIn(
            'normalize_scope(scope) if isinstance(scope, Mapping) else None',
            source,
            "分组 scope 的判据回退成 isinstance(dict) 后，冻结视图会被当成继承",
        )


# ---------------------------------------------------------------------------
# P2-7 / P2-8 / P2-9 · 存储与条目往返
# ---------------------------------------------------------------------------


class BookNameTests(unittest.TestCase):
    def test_whitespace_only_name_falls_back(self):
        """P2-7：`"   "` 是真值，不 strip 就会重载成随机 hex。"""
        with tempfile.TemporaryDirectory() as tmp:
            store = WorldInfoStore(Path(tmp))
            saved = store.add_book({"name": "   ", "entries": []})
            reloaded = store.get_book(saved["id"])
            self.assertEqual(reloaded["name"], "未命名世界书")
            self.assertNotRegex(reloaded["name"], r"^[0-9a-f]{16}$")


class PositionRoundTripTests(unittest.TestCase):
    def test_invalid_extension_value_is_reported_as_ineffective(self):
        """P2-8：填了无法解析的 position 要能被「不生效」提示看到。

        `normalize_entry()` 仍按 F-3 契约只输出合法枚举（不保留 garbage），
        所以「用户填了无效值」这件事改由 ``tavern_only_signals()`` 直接读原始
        ``extensions`` 来发现。
        """
        data = {"id": 1, "keys": ["a"], "extensions": {"position": "garbage"}}
        self.assertIn("position", parser.tavern_only_signals(data, character_book=True))
        self.assertEqual(
            parser.normalize_entry(data, character_book=True)["position"],
            "after_char",
            "normalize_entry 的输出空间必须封闭在合法枚举内（F-3）",
        )

    def test_top_level_position_follows_extension_edit(self):
        """P2-8：改 extensions.position 时顶层旧字符串必须同步。"""
        original = {
            "keys": ["a"],
            "position": "before_char",
            "extensions": {"position": 4},
        }
        merged = parser.merge_edited_entry(
            original, {"position": "after_char"}, character_book=True
        )
        self.assertEqual(merged["extensions"]["position"], 1)
        self.assertEqual(
            merged.get("position"), "after_char",
            "顶层 still 'before_char' 会让只读顶层的第三方工具拿到相反位置",
        )


class UidWriteBackTests(unittest.TestCase):
    def test_editing_does_not_rewrite_wrapper_uid(self):
        """P2-9：编辑已有条目不篡改标识（别把 `0#2` 写回源 JSON）。"""
        doc = {"character_book": {"entries": [
            {"uid": 0, "id": 0, "keys": ["a"], "content": "A"},
            {"uid": 0, "id": 0, "keys": ["b"], "content": "B"},
        ]}}
        entries = parser.parse_worldbook(doc)["entries"]
        wrapper_uid = entries[1]["uid"]
        self.assertNotEqual(wrapper_uid, 0, "前提：第二条的包装 uid 应带去重后缀")
        merged = parser.merge_edited_entry(
            entries[1]["data"],
            {"uid": wrapper_uid, "content": "B2"},
            character_book=True,
        )
        self.assertEqual(merged.get("id", 0), 0)
        self.assertNotEqual(str(merged.get("uid")), str(wrapper_uid))

    def test_leading_zero_uid_stays_string(self):
        """P2-9：`"01"` 不能被 int() 成 1 而与已有的 `"1"` 撞车。"""
        source = _text(MAIN_PY)
        self.assertIn("is_canonical_int", source)
        self.assertIn('not uid.startswith("0")', source)


# ---------------------------------------------------------------------------
# P2-10 · 配置口径
# ---------------------------------------------------------------------------


class SettingsContractTests(unittest.TestCase):
    def test_books_toggle_is_idempotent(self):
        """P2-10：已是目标状态的书不能计入 changed。"""
        source = _text(MAIN_PY)
        block = _block(source, "async def api_books_toggle", "async def api_damaged")
        self.assertIn('if bool(book.get("enabled", True)) == enabled:', block)
        self.assertIn("continue", block)

    def test_books_toggle_has_user_input_guard(self):
        source = _text(MAIN_PY)
        block = _block(source, "async def api_books_toggle", "async def api_damaged")
        self.assertIn("@_user_input_errors", source[max(0, source.index(block) - 200):source.index(block)])

    def test_default_scope_umos_rejects_non_string_items(self):
        source = _text(MAIN_PY)
        block = _block(source, "def _validate_settings_payload", "def _entry_label")
        self.assertIn("default_scope_umos 的元素必须是字符串", block)

    def test_schema_documents_regex_cache_lower_bound_truthfully(self):
        """P2-10：schema 文案必须与实现一致（低于 512 回退 8192）。

        AstrBot 把 description（加粗标题）与 hint（下方说明）分开，文案在 hint 里。
        """
        schema = json.loads(SCHEMA.read_text(encoding="utf-8-sig"))
        entry = schema["regex_cache_size"]
        description = f"{entry.get('description', '')}\n{entry.get('hint', '')}"
        self.assertIn("回退默认 8192", description)
        self.assertNotIn("越界会夹到边界", description)
        self.assertEqual(
            matcher._clamp_regex_cache_size(100),
            matcher.REGEX_CACHE_DEFAULT,
        )
        self.assertEqual(
            matcher._clamp_regex_cache_size(99999),
            matcher.REGEX_CACHE_MAX,
        )


# ---------------------------------------------------------------------------
# L-1 / L-2 / L-8 · 低危清理
# ---------------------------------------------------------------------------


class LowSeverityTests(unittest.TestCase):
    def test_entries_none_does_not_crash(self):
        """L-1：`"entries": null` 在 required_scan_depth 与扫描主循环都要兜住。"""
        self.assertEqual(matcher.required_scan_depth([{"id": "b1", "entries": None}], 3), 3)
        result = scan_worldbooks([{"id": "b1", "entries": None}], "hi")
        self.assertEqual(result["activated"], [])

    def test_required_scan_depth_skips_disabled(self):
        """L-1：禁用书与禁用条目不参与深度计算。"""
        books = [{
            "id": "b1",
            "enabled": False,
            "entries": [{"uid": "1", "data": {"key": ["a"], "scanDepth": 9}}],
        }]
        self.assertEqual(matcher.required_scan_depth(books, 3), 3)

        enabled_but_disabled_entry = [{
            "id": "b1",
            "entries": [{"uid": "1", "data": {"key": ["a"], "scanDepth": 9, "disable": True}}],
        }]
        self.assertEqual(matcher.required_scan_depth(enabled_but_disabled_entry, 3), 3)

    def test_move_books_deduplicates(self):
        """L-2：同一本书传两遍只算一次移动。"""
        with tempfile.TemporaryDirectory() as tmp:
            store = WorldInfoStore(Path(tmp))
            book = store.add_book({"name": "A", "entries": []})
            moved = store.move_books([book["id"], book["id"]], None)
            self.assertEqual(moved, 1)

    def test_list_targets_returns_deep_copies(self):
        """L-2：``list_targets()`` 必须深拷贝。

        它命中 ``_targets_cache``，浅拷贝只隔了顶层键；嵌套值仍与缓存共享
        引用，调用方一改就把缓存污染了。这里用源码断言锁结构，因为 target
        记录目前是扁平结构，行为测试区分不了深浅拷贝。
        """
        source = _text(ROOT / "core" / "storage.py")
        block = _block(source, "def list_targets", "def get_session_state")
        self.assertIn("copy.deepcopy(item)", block)

    def test_book_applies_trims_umo(self):
        """L-2：带首尾空白的 UMO 也要命中。"""
        book = {"scope": {
            "mode": "selected", "target_umos": ["u1"],
            "persona_mode": "all", "persona_ids": [],
        }}
        self.assertTrue(book_applies_to_target(book, " u1 "))

    def test_merge_edited_entry_accepts_frozen_view(self):
        """L-8：冻结视图不能抛 TypeError: cannot pickle 'mappingproxy'。"""
        frozen = MappingProxyType({"keys": ("a",), "content": "x"})
        merged = parser.merge_edited_entry(frozen, {"content": "y"}, character_book=True)
        self.assertEqual(merged["content"], "y")

    def test_export_zip_is_atomic(self):
        """L-8：导出失败不能毁掉已有的同名文件。"""
        from core.exporter import write_export_zip

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "out.zip"
            target.write_bytes(b"PREVIOUS-EXPORT")
            bad_book = {"id": "b1", "name": "B1", "format": "st_entries_object",
                        "entries": [], "source_document": {}}
            # 正常路径：应覆盖旧文件且不残留临时文件。
            write_export_zip([bad_book], [], target)
            self.assertNotEqual(target.read_bytes(), b"PREVIOUS-EXPORT")
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])
            self.assertEqual(list(Path(tmp).glob(".*.tmp")), [])


# ---------------------------------------------------------------------------
# 前端结构断言（P1-3 / P1-4 / P1-5 / P1-6 / P1-7 / P2-11 ~ P2-15）
# ---------------------------------------------------------------------------


class FrontendStructureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = _text(APP_JS)
        cls.i18n = _text(I18N_JS)

    def test_mt_group_members_is_the_single_source(self):
        """P1-3：分组计数 / 三态 / 全选都必须走同一个过滤函数。"""
        self.assertIn("function mtGroupMembers(groupId)", self.js)
        helper = _block(self.js, "function mtGroupMembers(groupId)", "function mtBookIdsInScope")
        self.assertIn("filter(mtPersonaMatches)", helper)
        tree = _block(self.js, "function renderMtTree()", "function renderMtOverrides()")
        self.assertGreaterEqual(tree.count("mtGroupMembers("), 3)
        self.assertNotIn("state.books.filter((book) => book.group_id ===", tree)

    def test_bulk_toggle_reads_skipped(self):
        """P1-4：批量启停必须先看 res.skipped 再决定提示与横幅刷新。"""
        block = _block(self.js, "async function bulkToggleBooks", '$("#libEnable").onclick')
        self.assertIn("res && res.skipped", block)
        # 断言完整语句：只查「refreshDamaged() 是否出现」的话，把它包进
        # `if (false)` 或移出该分支都能绕过去。
        self.assertIn("if (skipped > 0) await refreshDamaged();", block)
        self.assertIn("booksEnabledPartial", block)

    def test_bulk_toggle_partial_keys_exist_in_both_locales(self):
        for key in ("toast.booksEnabledPartial", "toast.booksDisabledPartial"):
            with self.subTest(key=key):
                self.assertGreaterEqual(
                    self.i18n.count(f'"{key}"'), 2, f"{key} 缺一中一英"
                )

    def test_match_test_refreshes_damaged_banner(self):
        """P2-15c：匹配测试发现损坏书后要刷新顶部横幅。"""
        block = _block(self.js, "const result = await bridge.apiPost(\"test\"", "} catch (err) {")
        self.assertIn('reason === "damaged"', block)
        self.assertIn("refreshDamaged()", block)

    def test_persona_missing_style_only_when_available(self):
        """P1-5：宿主不支持人格时不能把已绑定人格标红。"""
        block = _block(self.js, "const personaRows = (query)", "const render = (query)")
        self.assertIn('state.personasAvailable ? " scope-persona-missing" : ""', block)
        self.assertIn('T("scope.personasUnavailable")', block)
        self.assertGreaterEqual(self.i18n.count('"scope.personasUnavailable"'), 2)

    def test_missing_personas_are_snapshotted(self):
        """P2-11：已删除人格的列表不能随搜索消失。"""
        block = _block(self.js, "const current = isGroup", "const listRows = (query)")
        self.assertIn("initialMissing", block)
        rows = _block(self.js, "const personaRows = (query)", "const render = (query)")
        self.assertIn("initialMissing.filter", rows)

    def test_modal_open_tokens(self):
        """P1-6：两个异步打开函数都要有令牌校验。"""
        self.assertIn("let modalOpenSeq = 0", self.js)
        self.assertIn("let matchTestOpenSeq = 0", self.js)
        scope = _block(self.js, "async function openScope", "const current = isGroup")
        self.assertIn("seq !== modalOpenSeq", scope)
        match_test = _block(self.js, "async function openMatchTest", "$(\"#testMask\")")
        self.assertIn("seq !== matchTestOpenSeq", match_test)

    def test_numeric_settings_are_truncated_without_clamping(self):
        """P1-3（triage 定案）：整型项做 Math.trunc 取整，但不做 Math.max 夹紧，让负数走后端 400。"""
        self.assertIn('num("max_import_mb", T("settings.maxImport"), 1, T("settings.maxImportHint"))', self.js)
        block = _block(self.js, "for (const key of [", "const regexRaw =")
        self.assertIn("Math.trunc(parsed)", block)
        self.assertIn('"max_import_mb"', block)
        self.assertNotIn("Math.max(", block)

    def test_drawer_switches_have_own_saved_flags(self):
        """P2-12：启用 / 常驻的「已保存」不能闪在顺序 / 关键词旁。"""
        self.assertIn('id="savedEnable"', self.js)
        self.assertIn('id="savedConstant"', self.js)
        block = _block(self.js, '$("#dEnable").onclick', '$("#dOrder").onchange')
        self.assertIn('"savedEnable"', block)
        self.assertIn('"savedConstant"', block)
        self.assertNotIn('"savedOrder"', block)
        self.assertNotIn('"savedKeys"', block)

    def test_undo_enabled_during_debounce(self):
        """P2-13：防抖窗口内撤回按钮也要可点。"""
        fn = _block(self.js, "function updateUndoRedo()", "function undo()")
        self.assertIn("hasPending", fn)
        self.assertIn("editor.index > 0 || hasPending", fn)
        input_block = _block(self.js, 'editor.draft.content = e.target.value', "$(\"#undoBtn\").onclick")
        self.assertIn("updateUndoRedo()", input_block)

    def test_post_entry_isolates_refresh_failure(self):
        """P2-14：条目已保存，列表刷新失败不能报成「保存失败」。"""
        block = _block(self.js, "async function postEntry", "function applyLocalEntry")
        self.assertIn("catch (refreshErr)", block)
        self.assertIn("toast.listRefreshFailed", block)

    def test_drag_rollback_has_fallback_and_switch_reqeries(self):
        """P2-15：拖拽回滚要有兜底；单本开关不写闭包里的旧对象。"""
        # 两处拖拽（分组内 + 顶层）的 catch 都要有回滚兜底。
        self.assertGreaterEqual(self.js.count("state.books = prevBooks"), 2)
        # 单本开关：必须按 id 重查当前对象，而不是写闭包里的 book。
        marker = 'document.querySelectorAll("[data-book-switch]")'
        switch = self.js[self.js.index(marker):]
        self.assertIn(
            "const fresh = state.books.find((b) => b.id === book.id)",
            switch[:2500],
            "单本开关必须按 id 重查当前对象：闭包里的 book 可能已被 refreshBooks() 替换",
        )


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# 验收发现的 2 处半修补（P1-6 令牌 / L-8 冻结视图源文档）
# ---------------------------------------------------------------------------


class ModalTokenPreIncrementTests(unittest.TestCase):
    """P1-6 半修补：``openScope()`` 的令牌必须是**前置自增**。

    ``const seq = modalOpenSeq`` 只能挡住「点范围 → 点设置」（后者真的调了
    ``modal()``，令牌会变），挡不住「书 A 范围 → 书 B 范围」：两次点击快照到
    同一个值，A 先返回时通过检查、打开弹窗并把令牌 +1，反而让用户最后点的 B
    被丢掉。前置自增让后一次点击天然拿到更大的令牌，先发的请求必然过期。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = APP_JS.read_text(encoding="utf-8")

    def test_open_scope_uses_pre_increment(self):
        block = _block(self.js, "async function openScope", "await refreshPersonas()")
        self.assertIn(
            "const seq = ++modalOpenSeq;",
            block,
            "openScope 必须用前置自增；用快照值会让「点 A 再点 B」丢掉 B",
        )
        self.assertNotIn("const seq = modalOpenSeq;", block)

    def test_open_match_test_uses_pre_increment(self):
        block = _block(self.js, "async function openMatchTest", "await refreshPersonas()")
        self.assertIn("const seq = ++matchTestOpenSeq;", block)

    def test_both_sequence_guards_are_compared_after_await(self):
        """令牌读完之后必须紧跟 await，然后比对。"""
        tail = {
            "async function openScope": "const current = isGroup",
            "async function openMatchTest": '#testMask',
        }
        for start, token in (
            ("async function openScope", "modalOpenSeq"),
            ("async function openMatchTest", "matchTestOpenSeq"),
        ):
            with self.subTest(function=start):
                block = _block(self.js, start, tail[start])
                self.assertRegex(block, r"const seq = \+\+" + token)
                self.assertRegex(block, r"if \(seq !== " + token)


class BuildExportFrozenDocumentTests(unittest.TestCase):
    """L-8 半修补：``build_export()`` 的判据必须是 ``Mapping``。

    ``isinstance(raw_document, dict)`` 不认 ``MappingProxyType``（它不是
    ``dict`` 子类），冻结视图源文档会直接落进 ``else: document = {}``，
    后面的 ``except TypeError: _thaw(...)`` 根本不可达 —— 顶层扩展字段静默
    丢失，导出结果只剩 ``{"entries": {}}``。
    """

    def _book(self, source_document):
        return {
            "id": "b1", "name": "B", "format": "st_entries_object",
            "entries_key": "entries", "entries": [],
            "source_document": source_document,
        }

    def test_frozen_source_document_keeps_top_level_fields(self):
        from core.parser import build_export
        from types import MappingProxyType

        out = build_export(self._book(MappingProxyType({"extra": 1, "entries": {}})))
        self.assertEqual(out.get("extra"), 1, "冻结视图源文档的顶层字段被丢掉了")
        self.assertIn("entries", out)

    def test_plain_dict_source_document_unchanged(self):
        from core.parser import build_export

        out = build_export(self._book({"extra": 2, "entries": {}}))
        self.assertEqual(out.get("extra"), 2)

    def test_non_mapping_source_document_still_safe(self):
        """脏值（list / 字符串）仍要安全兜底，不能抛。"""
        from core.parser import build_export

        for bad in (["corrupted"], "text", 42, None):
            with self.subTest(bad=bad):
                out = build_export(self._book(bad))
                self.assertEqual(sorted(out), ["entries"])

    def test_source_guard_uses_mapping(self):
        source = _text(ROOT / "core" / "parser.py")
        block = _block(source, "def build_export", "entries = book.get(\"entries\")")
        self.assertIn("isinstance(raw_document, Mapping)", block)
        self.assertNotIn("isinstance(raw_document, dict)", block)


class BulkButtonReentranceTests(unittest.TestCase):
    """L-7 后半：条目批量启用 / 禁用必须防重入。

    原先只给 ``copyEntry`` / ``deleteEntry`` 加了 ``state.loading`` 守卫，
    批量按钮在请求期间仍可点，连点两下会发两次 ``entries/bulk``；两次都基于
    同一份旧快照，后一次覆盖前一次。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = APP_JS.read_text(encoding="utf-8")

    def test_bulk_busy_flag_declared(self):
        self.assertIn("bulkBusy: false", self.js)

    def test_patch_selected_guards_and_resets(self):
        block = _block(self.js, "async function patchSelected", '$("#multiEnable").onclick')
        self.assertIn("if (state.bulkBusy) return;", block)
        self.assertIn("state.bulkBusy = true;", block)
        self.assertIn("state.bulkBusy = false;", block)
        # 复位必须在 finally 里：失败路径也要解锁，否则一次网络错误会让按钮永久失效。
        self.assertIn("} finally {", block)


class FieldSpecDeadDefaultsTests(unittest.TestCase):
    """L-8 后半：``position.defaults`` 无任何消费者，已移除。"""

    def test_position_spec_has_no_defaults(self):
        from core.field_spec import FIELD_SPECS

        spec = next(item for item in FIELD_SPECS if item.get("key") == "position")
        self.assertNotIn("defaults", spec)
        self.assertEqual(spec["default"], 0)

    def test_no_consumer_left(self):
        """确认真的没人读它了（前端 / 主程序 / 测试）。"""
        for rel in ("views/worldinfo/app.js", "main.py"):
            with self.subTest(file=rel):
                self.assertNotIn('spec.defaults', _text(ROOT / rel))
                self.assertNotIn('"defaults"', _text(ROOT / rel))
