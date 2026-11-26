"""WebUI 展示偏好（``ui_state.json``）的回归测试。

**为什么这些状态必须存在服务端**：插件 View 跑在
``sandbox="allow-scripts allow-forms allow-downloads"`` 的 iframe 里，没有
``allow-same-origin`` → 不透明源（``window.origin === "null"``）。实测六种
浏览器端存储全部抛 ``SecurityError``：``localStorage`` / ``sessionStorage`` /
``document.cookie`` / ``indexedDB`` / ``caches``；唯一可写的 ``window.name``
在 F5 与「切菜单再回来」之后都被清空（iframe 被销毁重建）。宿主 bridge 的
成员里也没有任何存储 API。

**为什么不能用 groups.json**：它在 ``_PROTECTED_ROOT_FILES`` 里，损坏时会
登记 + 拒写 + 409。塞进去意味着用户点一下折叠会收到「分组数据损坏」，
语义彻底错位。
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

from core.storage import (
    UI_STATE_BOOK_ID_MAX_LEN,
    UI_STATE_GROUP_ID_MAX_LEN,
    UI_STATE_MAX_COLLAPSED_GROUPS,
    UI_STATE_VERSION,
    WorldInfoStore,
    normalize_ui_state,
    safe_id,
)
from tests.match_test_support import FakeRequest, load_plugin_module, make_logger

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "views" / "worldinfo" / "app.js"

DEFAULT_UI_STATE = {
    "version": UI_STATE_VERSION,
    "collapsed_groups": [],
    "lib_collapsed": False,
    "active_book_id": "",
}


def _block(src: str, start: str, end: str) -> str:
    index = src.index(start)
    stop = src.index(end, index + len(start))
    return src[index:stop]


def _logger(warnings: list) -> object:
    return make_logger() if not warnings else type(
        "CapturingLogger",
        (),
        {
            "debug": staticmethod(lambda *a, **k: None),
            "exception": staticmethod(lambda *a, **k: None),
            "error": staticmethod(lambda *a, **k: None),
            "warning": staticmethod(lambda *a, **k: warnings.append(a)),
        },
    )()


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


class NormalizeUiStateTests(unittest.TestCase):
    """``normalize_ui_state()`` 永不抛异常 —— 脏值只退回默认。"""

    def test_non_mapping_returns_defaults(self):
        for raw in (None, [], "x", 3, 4.5, True):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_ui_state(raw), DEFAULT_UI_STATE)

    def test_cleans_dedupes_and_trims_group_ids(self):
        result = normalize_ui_state({
            "collapsed_groups": ["  g1  ", "g1", "g2", "", "   ", None, 7, "g3"],
        })
        self.assertEqual(result["collapsed_groups"], ["g1", "g2", "g3"])

    def test_rejects_over_long_group_ids(self):
        # 上限必须与 ``safe_id()`` 的 80 对齐（F-10）：卡在 64 会让 65~80 字的
        # 合法分组 id 在保存展示状态时被静默丢弃。
        self.assertEqual(UI_STATE_GROUP_ID_MAX_LEN, 80)
        # 上限必须容得下 ``safe_id()`` 允许的最长 id，否则「能建但不能记住」。
        longest = safe_id("g" * 80)
        self.assertEqual(
            normalize_ui_state({"collapsed_groups": [longest]})["collapsed_groups"],
            [longest],
        )
        # 超出 safe_id 上限的一律丢弃
        self.assertEqual(
            normalize_ui_state({"collapsed_groups": ["g" * 81]})["collapsed_groups"], []
        )

    def test_caps_the_number_of_collapsed_groups(self):
        ids = [f"g{i}" for i in range(UI_STATE_MAX_COLLAPSED_GROUPS + 50)]
        result = normalize_ui_state({"collapsed_groups": ids})
        self.assertEqual(len(result["collapsed_groups"]), UI_STATE_MAX_COLLAPSED_GROUPS)
        self.assertEqual(result["collapsed_groups"][0], "g0")

    def test_string_instead_of_list_is_not_split_into_chars(self):
        """``"abc"`` 不能变成三个分组 id。"""
        self.assertEqual(
            normalize_ui_state({"collapsed_groups": "abc"})["collapsed_groups"], []
        )

    def test_lib_collapsed_requires_a_real_boolean(self):
        # 真布尔
        self.assertIs(normalize_ui_state({"lib_collapsed": True})["lib_collapsed"], True)
        self.assertIs(normalize_ui_state({"lib_collapsed": False})["lib_collapsed"], False)
        # 客户端 bug：字符串 / 数字一律不当 True，否则用户一打开就看到折叠书库
        for bogus in ("true", "false", 1, 0, "1", [], {}):
            with self.subTest(value=bogus):
                self.assertIs(
                    normalize_ui_state({"lib_collapsed": bogus})["lib_collapsed"], False
                )

    def test_always_returns_exactly_four_keys(self):
        result = normalize_ui_state({"collapsed_groups": ["g1"], "extra": 1})
        self.assertEqual(
            set(result),
            {"version", "collapsed_groups", "lib_collapsed", "active_book_id"},
        )
        self.assertEqual(result["version"], UI_STATE_VERSION)

    def test_active_book_id_cleans_and_caps(self):
        self.assertEqual(
            normalize_ui_state({"active_book_id": "abc123"})["active_book_id"], "abc123"
        )
        self.assertEqual(
            normalize_ui_state({"active_book_id": "  x  "})["active_book_id"], "x"
        )
        # 上限同 ``safe_id()`` 的 80：书本身能建、能打开，就不能记不住它是上次选中那本。
        self.assertEqual(UI_STATE_BOOK_ID_MAX_LEN, 80)
        ok_id = safe_id("b" * 80)
        self.assertEqual(
            normalize_ui_state({"active_book_id": ok_id})["active_book_id"], ok_id
        )
        self.assertEqual(
            normalize_ui_state({"active_book_id": "b" * 81})["active_book_id"], ""
        )

    def test_active_book_id_accepts_only_strings(self):
        for bogus in (1, 0, True, False, [], {}, ["a"], None):
            with self.subTest(value=bogus):
                self.assertEqual(
                    normalize_ui_state({"active_book_id": bogus})["active_book_id"], ""
                )

    def test_active_book_id_is_not_validated_against_the_book_list(self):
        """后端不查 books/：那会让两个文件耦合，且外部删书期间会把整份状态判无效。

        「这本书还在不在」归前端（它手里有 books 列表）—— 不在就忽略，
        正好是「没了就恢复默认」的要求。
        """
        with tempfile.TemporaryDirectory() as td:
            store = WorldInfoStore(Path(td))
            _state, persisted = store.save_ui_state({"active_book_id": "does-not-exist"})
            self.assertTrue(persisted)
            self.assertEqual(store.get_ui_state()["active_book_id"], "does-not-exist")


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


class UiStateStoreTests(unittest.TestCase):
    def test_missing_file_returns_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            store = WorldInfoStore(Path(td))
            self.assertEqual(store.get_ui_state(), DEFAULT_UI_STATE)
            # 读出默认值不该顺手把文件创建出来
            self.assertFalse((Path(td) / "ui_state.json").exists())

    def test_round_trip_across_instances(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = WorldInfoStore(root)
            state, persisted = store.save_ui_state({
                "collapsed_groups": ["g1", "g2"],
                "lib_collapsed": True,
                "active_book_id": "book123",
            })
            self.assertTrue(persisted)
            self.assertEqual(state["collapsed_groups"], ["g1", "g2"])
            self.assertTrue(state["lib_collapsed"])
            self.assertEqual(state["active_book_id"], "book123")

            on_disk = json.loads((root / "ui_state.json").read_text(encoding="utf-8"))
            self.assertEqual(on_disk["collapsed_groups"], ["g1", "g2"])
            self.assertTrue(on_disk["lib_collapsed"])
            self.assertEqual(on_disk["active_book_id"], "book123")

            fresh = WorldInfoStore(root)
            self.assertEqual(fresh.get_ui_state(), on_disk)

    def test_reads_the_file_only_once(self):
        """首读之后全在内存 —— 与「启动读一次」等价，但不在 ``__init__`` 里做 IO。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = WorldInfoStore(root)
            store.save_ui_state({"collapsed_groups": ["g1"]})
            path = root / "ui_state.json"
            # 绕过 store 直接改盘：内存已缓存，不应看到新值
            path.write_text(
                json.dumps({"collapsed_groups": ["hacked"], "lib_collapsed": False}),
                encoding="utf-8",
            )
            self.assertEqual(store.get_ui_state()["collapsed_groups"], ["g1"])
            # 新实例才会读盘
            self.assertEqual(
                WorldInfoStore(root).get_ui_state()["collapsed_groups"], ["hacked"]
            )

    def test_corrupt_file_degrades_silently_and_self_heals(self):
        """损坏时：用默认值、不进 ``damaged_files()``、不打 warning、下次写入自愈。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ui_state.json").write_text("{corrupted", encoding="utf-8")
            warnings: list = []
            store = WorldInfoStore(root, logger=_logger(warnings))

            self.assertEqual(store.get_ui_state(), DEFAULT_UI_STATE)
            self.assertEqual(store.damaged_files(), [])
            self.assertEqual(warnings, [])

            # 写入必须成功（不受「损坏即拒写」约束）并覆盖坏文件
            _state, persisted = store.save_ui_state({"collapsed_groups": ["g1"]})
            self.assertTrue(persisted)
            self.assertEqual(
                json.loads((root / "ui_state.json").read_text(encoding="utf-8"))[
                    "collapsed_groups"
                ],
                ["g1"],
            )

    def test_not_a_protected_file(self):
        """静态防线：``ui_state.json`` 一旦进保护列表，折叠会报「数据损坏」。"""
        self.assertNotIn("ui_state.json", WorldInfoStore._PROTECTED_ROOT_FILES)
        with tempfile.TemporaryDirectory() as td:
            store = WorldInfoStore(Path(td))
            self.assertFalse(store._is_protected_path(store.ui_state_path))

    def test_unknown_field_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            store = WorldInfoStore(Path(td))
            with self.assertRaises(ValueError) as ctx:
                store.save_ui_state({"collapsed_groups": [], "evil": 1})
            self.assertIn("evil", str(ctx.exception))
            # 被拒时不能写盘，也不能改内存
            self.assertFalse((Path(td) / "ui_state.json").exists())
            self.assertEqual(store.get_ui_state(), DEFAULT_UI_STATE)

    def test_non_mapping_payload_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            store = WorldInfoStore(Path(td))
            for payload in (None, ["g1"], "x", 3):
                with self.subTest(payload=payload):
                    with self.assertRaises(ValueError):
                        store.save_ui_state(payload)

    def test_write_failure_keeps_memory_state(self):
        """磁盘写不进去时：``persisted=False``，但内存已生效、不抛异常。"""
        with tempfile.TemporaryDirectory() as td:
            store = WorldInfoStore(Path(td))

            def boom(*_args, **_kwargs):
                raise OSError("disk full")

            store._write_json = boom  # type: ignore[method-assign]
            state, persisted = store.save_ui_state({
                "collapsed_groups": ["g1"],
                "lib_collapsed": True,
            })
            self.assertFalse(persisted)
            self.assertEqual(state["collapsed_groups"], ["g1"])
            # 内存已生效：本次会话里折叠状态照常工作
            self.assertEqual(store.get_ui_state()["collapsed_groups"], ["g1"])

    def test_bom_prefixed_file_is_accepted(self):
        """Windows 记事本会写 BOM —— 不能因此判成损坏。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ui_state.json").write_bytes(
                '\ufeff{"collapsed_groups": ["g1"], "lib_collapsed": true}'.encode("utf-8")
            )
            self.assertEqual(
                WorldInfoStore(root).get_ui_state()["collapsed_groups"], ["g1"]
            )


# ---------------------------------------------------------------------------
# Web API
# ---------------------------------------------------------------------------


class UiStateApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_plugin_module()
        cls.web = sys.modules["astrbot.api.web"]

    def _plugin(self, store):
        plugin = object.__new__(self.module.Main)
        plugin.store = store
        plugin.logger = make_logger()
        return plugin

    def _request(self, payload=None, query=None):
        fake = FakeRequest(payload, query)
        self.web.request = fake
        self.module.request = fake
        return fake

    def test_get_returns_default_state(self):
        with tempfile.TemporaryDirectory() as td:
            plugin = self._plugin(WorldInfoStore(Path(td)))
            result = asyncio.run(plugin.api_ui_state())
            self.assertEqual(result["state"], DEFAULT_UI_STATE)

    def test_save_then_get_round_trip(self):
        with tempfile.TemporaryDirectory() as td:
            store = WorldInfoStore(Path(td))
            plugin = self._plugin(store)
            self._request({"collapsed_groups": ["g1"], "lib_collapsed": True})
            saved = asyncio.run(plugin.api_ui_state_save())
            self.assertTrue(saved["persisted"])
            self.assertEqual(saved["state"]["collapsed_groups"], ["g1"])

            self._request()
            self.assertEqual(
                asyncio.run(plugin.api_ui_state())["state"]["collapsed_groups"], ["g1"]
            )

    def test_unknown_field_returns_400(self):
        with tempfile.TemporaryDirectory() as td:
            plugin = self._plugin(WorldInfoStore(Path(td)))
            self._request({"collapsed_groups": [], "evil": 1})
            result = asyncio.run(plugin.api_ui_state_save())
            self.assertEqual(result["status"], 400)
            self.assertIn("evil", result["error"])

    def test_non_object_body_returns_400(self):
        with tempfile.TemporaryDirectory() as td:
            plugin = self._plugin(WorldInfoStore(Path(td)))
            self._request(["g1"])
            result = asyncio.run(plugin.api_ui_state_save())
            self.assertEqual(result["status"], 400)

    def test_endpoints_are_registered(self):
        main_src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('f"/{PLUGIN_NAME}/ui_state"', main_src)
        self.assertIn('f"/{PLUGIN_NAME}/ui_state/save"', main_src)
        self.assertIn("api_ui_state", main_src)
        self.assertIn("api_ui_state_save", main_src)


# ---------------------------------------------------------------------------
# 前端源码结构
# ---------------------------------------------------------------------------


class UiStateFrontendTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = APP_JS.read_text(encoding="utf-8")

    def test_debounce_coalesces_rapid_toggles(self):
        self.assertIn("const UI_STATE_DEBOUNCE_MS = 500;", self.js)
        block = _block(self.js, "function scheduleUiStateSave()", "async function refreshAll()")
        self.assertIn("clearTimeout(uiStateTimer)", block)
        self.assertIn("setTimeout(", block)

    def test_remembered_book_group_is_revealed_and_written_back(self):
        """方案 B：当前书藏在折叠分组里时展开它，**并且写回文件**（所见即所存）。

        早期版本只展开内存、不写回，想保住用户的折叠设置 —— 但结果是界面
        显示展开、文件记着折叠，于是「折叠 A → 刷新（看到展开）→ 切一本书 →
        刷新（A 莫名收起）」。设置丢了可见可重做；状态跳变不可理解，所以
        选择写回。
        """
        block = _block(self.js, "function revealActiveBookGroup()", "async function boot()")
        # 必须真的展开（从集合里删掉，而不是加进去）
        self.assertIn("state.collapsedGroups.delete(groupId)", block)
        # 必须只看当前书的归属分组
        self.assertIn("const groupId = book && book.group_id;", block)
        # **展开后必须写回**：否则界面与实际存储分叉
        self.assertIn("scheduleUiStateSave();", block)

    def test_reveal_runs_after_books_are_loaded(self):
        """`state.books` 要在 refreshAll() 之后才就绪，才知道书属于哪个分组。"""
        boot = _block(self.js, "async function boot()", "function setupAutoPaging()")
        self.assertIn("revealActiveBookGroup();", boot)
        self.assertLess(boot.index("await refreshAll();"), boot.index("revealActiveBookGroup();"))
        # 两处 reloadBook 之后才做（恢复的书与回退的第一本都要覆盖）
        self.assertLess(boot.rindex("await reloadBook();"), boot.index("revealActiveBookGroup();"))

    def test_single_source_of_truth_for_collapsed_groups(self):
        """折叠状态只有一个集合，payload 直接读它（所见即所存）。

        曾短暂引入 ``userCollapsed``（「用户意图」）与 ``collapsedGroups``
        （「渲染状态」）双集合，代价是二者会分叉：界面展开、文件记折叠。
        已回退为单集合 —— 这条断言锁住「不要再分裂」。
        """
        payload = _block(self.js, "function uiStatePayload()", "async function saveUiState()")
        self.assertIn("collapsed_groups: [...state.collapsedGroups]", payload)
        # 不得再有第二份折叠状态
        self.assertNotIn("userCollapsed", self.js)

    def test_every_collapse_mutation_persists(self):
        """每一处折叠状态变化都必须触发保存，漏一处就会出现「刷新后跳回去」。"""
        lines = self.js.splitlines()
        checked = 0
        for idx, line in enumerate(lines):
            if "collapsedGroups.delete(" not in line and "collapsedGroups.add(" not in line:
                continue
            window = "\n".join(lines[idx: idx + 6])
            self.assertIn(
                "scheduleUiStateSave();",
                window,
                f"第 {idx + 1} 行折叠状态改动没有持久化（{line.strip()}）",
            )
            checked += 1
        # 分组行 toggle / 筛选器 / 导轨 / reveal 至少四处
        self.assertGreaterEqual(checked, 4)

    def test_apply_ui_state_seeds_the_single_set(self):
        block = _block(self.js, "function applyUiState(raw)", "async function refreshUiState()")
        self.assertIn("state.collapsedGroups = new Set(ids);", block)
        self.assertNotIn("state.userCollapsed", block)

    def test_active_book_id_is_tracked_and_restored(self):
        """上次打开的书：列表里有就用，没了就回退到「选第一本」。"""
        # 上报
        payload = _block(self.js, "function uiStatePayload()", "async function saveUiState()")
        self.assertIn('active_book_id: state.activeBookId || ""', payload)
        # 暂存（不能直接写 activeBookId：refreshAll 并发，books 可能还没到）
        restore = _block(self.js, "function applyUiState(raw)", "async function refreshUiState()")
        self.assertIn("state.pendingActiveBookId", restore)
        self.assertNotIn("state.activeBookId =", restore)
        # 消费点：books 就绪后「有则用，无则忽略」
        boot = _block(self.js, "async function boot()", "function setupAutoPaging()")
        self.assertIn("state.pendingActiveBookId", boot)
        self.assertIn("state.books.some((b) => b.id === rememberedBookId)", boot)
        # 回退分支仍然存在（这就是「没了就恢复当前代码逻辑」）
        self.assertIn("if (!state.activeBookId && state.books.length)", boot)
        # 消费后必须清掉，避免下次 refreshBooks 又莫名地用上旧值
        self.assertIn("state.pendingActiveBookId = null", boot)

    def test_every_active_book_change_persists(self):
        """四处业务赋值点都必须上报，漏一处会出现「刷新后回到旧书」。

        只断言「字符串存在」是假锁 —— 变异把 ``const rememberedBookId =
        state.pendingActiveBookId`` 改成 ``= null`` 后字符串还在。所以这里
        逐个赋值点检查它**后面 40 行内**真的调用了保存。
        """
        import re as _re

        lines = self.js.splitlines()
        boot_start = next(
            i for i, line in enumerate(lines) if "async function boot()" in line
        )
        checked = 0
        for idx, line in enumerate(lines):
            if not _re.search(r"state\.activeBookId\s*=", line):
                continue
            if idx > boot_start:
                # boot 内的赋值是「从文件恢复」，回写会造成每次刷新都写盘
                continue
            window = "\n".join(lines[idx: idx + 40])
            self.assertIn(
                "scheduleUiStateSave();",
                window,
                f"第 {idx + 1} 行的 activeBookId 赋值没有持久化（{line.strip()}）",
            )
            checked += 1
        # 4 处：refreshBooks 置空 / 切书 / 删书回退 / 新建书
        self.assertGreaterEqual(checked, 4)

    def test_pending_active_book_id_drives_the_restore_decision(self):
        """破 ``= null`` 型变异：恢复必须真的读暂存值，不能只在旁边提到它。"""
        boot = _block(self.js, "async function boot()", "function setupAutoPaging()")
        # 读出来的值必须参与判断，而不只是被赋成常量 null
        self.assertIn("const rememberedBookId = state.pendingActiveBookId;", boot)
        self.assertNotIn("const rememberedBookId = null", boot)
        # 且必须被用于「书还在不在」的判断
        self.assertIn("state.books.some((b) => b.id === rememberedBookId)", boot)
        self.assertIn("state.activeBookId = rememberedBookId;", boot)

    def test_payload_drops_deleted_group_ids(self):
        """否则「建组 → 折叠 → 删组」会让文件无限增长。"""
        block = _block(self.js, "function uiStatePayload()", "function scheduleUiStateSave()")
        self.assertIn("const alive = new Set(state.groups.map((g) => g.id));", block)
        self.assertIn("alive.has(id)", block)

    def test_state_is_restored_before_the_first_render(self):
        """``boot()`` 末尾会 renderLibrary()；晚一步恢复就会闪一下全展开。"""
        block = _block(self.js, "async function refreshAll()", "state.settings =")
        self.assertIn("refreshUiState()", block)
        boot = self.js[self.js.index("async function boot()"):]
        self.assertLess(boot.index("await refreshAll();"), boot.index("renderLibrary()"))

    def test_restore_does_not_crash_when_groups_are_not_loaded_yet(self):
        """``Promise.all`` 是并发的，恢复时 groups 可能还没到 —— 不能在这里过滤。"""
        block = _block(self.js, "function applyUiState(raw)", "function uiStatePayload()")
        self.assertNotIn("state.groups.some", block)
        self.assertNotIn("state.groups.filter", block)

    def test_library_panel_state_is_restored_with_its_dom_and_tooltip(self):
        block = _block(self.js, "function applyUiState(raw)", "function uiStatePayload()")
        self.assertIn('classList.toggle("collapsed", state.libCollapsed)', block)
        self.assertIn("syncCollapseBtnTitle()", block)

    def test_filters_win_over_remembered_collapse(self):
        """否则会出现「勾了筛选器却看不到书」。"""
        block = _block(self.js, "function applyUiState(raw)", "function uiStatePayload()")
        self.assertIn("!state.libFilters.has(id)", block)

    def test_no_browser_storage_is_used(self):
        """守住既有禁令：iframe 是不透明源，这些 API 会直接抛 SecurityError。"""
        self.assertNotRegex(self.js, r"\blocalStorage\s*\.\s*[gsr]et")
        self.assertNotRegex(self.js, r"\bsessionStorage\s*\.")
        self.assertNotRegex(self.js, r"\bindexedDB\s*\.")
        self.assertNotRegex(self.js, r"document\s*\.\s*cookie\s*=")

    def test_save_failures_never_surface_to_the_user(self):
        """UI 偏好写失败不值得弹 toast，更不能阻断任何数据操作。"""
        block = _block(self.js, "async function saveUiState()", "async function refreshAll()")
        self.assertIn("catch", block)
        self.assertNotIn("toast(", block)


class NoDuplicateTestNamesTests(unittest.TestCase):
    """防止同名测试方法互相遮蔽。

    Python 里同一个类里后定义的 ``def test_x`` 会**静默覆盖**先定义的 ——
    pytest 只会收集一个，看上去一切正常，而先写的（可能是更严的那条）从此
    再也不会执行。实测踩过：``test_every_collapse_mutation_persists`` 定义了
    两次，旧版用 ``count >= 5`` 的宽松断言遮蔽了新版的逐处检查，于是变异
    「删掉一处 write-back」直接 SURVIVED。
    """

    def test_no_duplicate_method_names(self):
        import re as _re

        source = Path(__file__).read_text(encoding="utf-8")
        current_class = None
        seen: dict[str, set[str]] = {}
        duplicates: list[str] = []
        for line in source.splitlines():
            class_match = _re.match(r"^class (\w+)", line)
            if class_match:
                current_class = class_match.group(1)
                seen.setdefault(current_class, set())
                continue
            method_match = _re.match(r"^    def (\w+)\(", line)
            if not method_match or current_class is None:
                continue
            name = method_match.group(1)
            if name in seen[current_class]:
                duplicates.append(f"{current_class}::{name}")
            seen[current_class].add(name)
        self.assertEqual(duplicates, [], f"同名测试方法会互相遮蔽: {duplicates}")


if __name__ == "__main__":
    unittest.main()