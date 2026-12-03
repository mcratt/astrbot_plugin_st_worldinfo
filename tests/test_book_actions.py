"""顶部工具栏「重命名 / 复制 / 删除」世界书（0.4.6）。

三条按钮原来只有「删除」，改名要双击书名、复制要自己导出再导入。这次补齐后
最容易错的地方不是功能本身，而是**状态机**：

  可见性  actions.hidden = !(state.libMulti || state.activeBookId)
  可点性  改名/复制 = 目标恰好 1 本；删除 = 目标 ≥ 1 本

所以状态机部分用 node **真跑** ``syncBookActionButtons()``（带最小 DOM stub 与
真实 i18n 词表），而不是断言源码里出现过某个词 —— 0.4.4 那次「变量存在但没参与
过滤」的结构断言漏过了 bug。
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from core.storage import WorldInfoStore

from tests.match_test_support import FakeRequest, load_plugin_module, make_logger

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "views" / "worldinfo" / "app.js"
I18N_JS = ROOT / "views" / "worldinfo" / "i18n.js"
INDEX_HTML = ROOT / "views" / "worldinfo" / "index.html"

NODE = shutil.which("node")


# ---------------------------------------------------------------------------
# 源码 / 词表读取工具
# ---------------------------------------------------------------------------


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _sync_region(src: str) -> str:
    """抠出 ``bookTargets()`` + ``copyingBook`` + ``syncBookActionButtons()``。"""
    start = src.index("function bookTargets() {")
    end = src.index("function syncLibMultiBtn() {", start)
    return src[start:end]


def _unique_copy_name_region(src: str) -> str:
    """抠出 ``BOOK_NAME_MAX`` + ``stripPartialCopySuffix()`` + ``copyRootName()``
    + ``copyNameFor()`` + ``uniqueCopyName()``。

    起点必须是 ``BOOK_NAME_MAX`` 声明：``copyNameFor()`` 依赖它，漏掉就会在
    node 里抛 ``ReferenceError``（而不是断言失败），报错信息看不出真因。
    """
    start = src.index("const BOOK_NAME_MAX = ")
    end = src.index('$("#renameBookBtn").onclick', start)
    return src[start:end]


def _handler(src: str, start_anchor: str, end_anchor: str) -> str:
    start = src.index(start_anchor)
    end = src.index(end_anchor, start)
    return src[start:end]


_I18N_TEXT = _read(I18N_JS)
_ZH_SECTION, _EN_SECTION = _I18N_TEXT.split("    en: {", 1)
_PAIR = re.compile(r'"([^"]+)"\s*:\s*"((?:[^"\\]|\\.)*)"')


def _parse(section: str) -> dict[str, str]:
    """逐条抓 ``"key": "value"``。

    不能按行切：英文段里 ``matchTest.render.unknown_position`` 与
    ``matchTest.warnings`` 被合并到了同一行。
    """
    return {key: value for key, value in _PAIR.findall(section)}


DICT = {"zh": _parse(_ZH_SECTION), "en": _parse(_EN_SECTION)}


def tpl(lang: str, key: str, **params: object) -> str:
    """按前端 ``i18n.js`` 的同一规则做插值（缺参保留占位符）。"""
    text = DICT[lang][key]
    return re.sub(
        r"\{(\w+)\}",
        lambda m: str(params[m.group(1)]) if m.group(1) in params else m.group(0),
        text,
    )


# ---------------------------------------------------------------------------
# node 执行器
# ---------------------------------------------------------------------------

_HARNESS = r'''
"use strict";
const fs = require("fs");
const vm = require("vm");
vm.runInThisContext(fs.readFileSync(__I18N_PATH__, "utf8"));

const LANG = __LANG__;
const T = (key, params) => globalThis.WorldInfoI18n.translate(LANG, key, params);
const bridge = { download: () => {} };
const state = { books: [], activeBookId: null, libMulti: false, libSelected: new Set() };

function makeEl() { return { hidden: false, disabled: false, title: "" }; }
const ELS = {};
const $ = (sel) => (ELS[sel] = ELS[sel] || makeEl());

__REGION__

const SCENARIOS = __SCENARIOS__;
const out = [];
for (const sc of SCENARIOS) {
  state.books = sc.books.map((b) => ({ id: b.id, name: b.name }));
  state.activeBookId = sc.activeBookId;
  state.libMulti = sc.libMulti;
  state.libSelected = new Set(sc.selected);
  copyingBook = Boolean(sc.copying);
  for (const key of Object.keys(ELS)) delete ELS[key];
  syncBookActionButtons();
  const snap = {};
  for (const [key, el] of Object.entries(ELS)) {
    snap[key] = { hidden: el.hidden, disabled: el.disabled, title: el.title };
  }
  out.push({ name: sc.name, els: snap });
}
process.stdout.write(JSON.stringify(out));
'''


@unittest.skipUnless(NODE, "需要 node 才能执行 JS 行为验证")
class _NodeCase(unittest.TestCase):
    def _run_node(self, script: str) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "harness.js"
            path.write_text(script, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [NODE, str(path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def _snapshot(self, scenarios, lang="zh"):
        script = (
            _HARNESS.replace("__I18N_PATH__", json.dumps(str(I18N_JS)))
            .replace("__LANG__", json.dumps(lang))
            .replace("__REGION__", _sync_region(_read(APP_JS)))
            .replace("__SCENARIOS__", json.dumps(scenarios, ensure_ascii=False))
        )
        raw = self._run_node(script)
        data = json.loads(raw)
        return {item["name"]: item["els"] for item in data}


A = "aaaaaaaaaaaaaaaa"
B = "bbbbbbbbbbbbbbbb"
C = "cccccccccccccccc"


class SyncBookActionButtonsTests(_NodeCase):
    """状态机：可见性 + 三个按钮的 disabled / tooltip。"""

    def _all(self):
        return self._snapshot([
            {"name": "empty", "books": [], "activeBookId": None,
             "libMulti": False, "selected": [], "copying": False},
            {"name": "single", "books": [{"id": A, "name": "大肥鱼"}], "activeBookId": A,
             "libMulti": False, "selected": [], "copying": False},
            {"name": "multi0", "books": [{"id": A, "name": "大肥鱼"}], "activeBookId": A,
             "libMulti": True, "selected": [], "copying": False},
            {"name": "multi0_noopen", "books": [{"id": A, "name": "大肥鱼"}], "activeBookId": None,
             "libMulti": True, "selected": [], "copying": False},
            {"name": "multi1", "books": [{"id": A, "name": "大肥鱼"},
                                         {"id": B, "name": "书二"},
                                         {"id": C, "name": "书三"}],
             "activeBookId": A, "libMulti": True, "selected": [B], "copying": False},
            {"name": "multi3", "books": [{"id": A, "name": "大肥鱼"},
                                         {"id": B, "name": "书二"},
                                         {"id": C, "name": "书三"}],
             "activeBookId": A, "libMulti": True, "selected": [A, B, C], "copying": False},
            {"name": "copying", "books": [{"id": A, "name": "大肥鱼"}], "activeBookId": A,
             "libMulti": False, "selected": [], "copying": True},
            {"name": "ghost", "books": [], "activeBookId": A,
             "libMulti": False, "selected": [], "copying": False},
        ])

    def test_empty_library_hides_the_whole_group(self):
        snap = self._all()["empty"]
        self.assertTrue(snap["#bookActions"]["hidden"])
        for sel in ("#renameBookBtn", "#copyBookBtn", "#deleteBookBtn"):
            with self.subTest(selector=sel):
                self.assertTrue(snap[sel]["disabled"])
        # 改名 / 复制复用「先选中一本世界书」，删除保留自己原有的提示文案
        for sel in ("#renameBookBtn", "#copyBookBtn"):
            with self.subTest(selector=sel):
                self.assertEqual(snap[sel]["title"], tpl("zh", "toast.pickBookFirst"))
        self.assertEqual(
            snap["#deleteBookBtn"]["title"], tpl("zh", "top.deleteIdle")
        )

    def test_single_open_book_shows_all_three_enabled(self):
        snap = self._all()["single"]
        self.assertFalse(snap["#bookActions"]["hidden"])
        for sel in ("#renameBookBtn", "#copyBookBtn", "#deleteBookBtn"):
            with self.subTest(selector=sel):
                self.assertFalse(snap[sel]["disabled"])
        self.assertEqual(
            snap["#renameBookBtn"]["title"], tpl("zh", "top.renameOne", name="大肥鱼")
        )
        self.assertEqual(
            snap["#copyBookBtn"]["title"], tpl("zh", "top.copyOne", name="大肥鱼")
        )
        self.assertEqual(
            snap["#deleteBookBtn"]["title"], tpl("zh", "top.deleteOne", name="大肥鱼")
        )

    def test_multi_with_zero_checked_keeps_group_visible(self):
        """进多选、一本都没勾 → 三个按钮都在，全灰。"""
        snap = self._all()["multi0"]
        self.assertFalse(snap["#bookActions"]["hidden"])
        for sel in ("#renameBookBtn", "#copyBookBtn", "#deleteBookBtn"):
            with self.subTest(selector=sel):
                self.assertTrue(snap[sel]["disabled"])

    def test_multi_without_open_book_also_keeps_group_visible(self):
        """仅靠 libMulti 也能让整组出现 —— 否则用户进多选后按钮凭空消失。"""
        snap = self._all()["multi0_noopen"]
        self.assertFalse(snap["#bookActions"]["hidden"])

    def test_multi_with_one_checked_enables_all_three(self):
        """可点性只看目标数，**不看是否多选**。"""
        snap = self._all()["multi1"]
        self.assertFalse(snap["#bookActions"]["hidden"])
        for sel in ("#renameBookBtn", "#copyBookBtn", "#deleteBookBtn"):
            with self.subTest(selector=sel):
                self.assertFalse(snap[sel]["disabled"])
        # 作用对象是勾中的那一本（书二），不是打开的那一本
        self.assertEqual(
            snap["#renameBookBtn"]["title"], tpl("zh", "top.renameOne", name="书二")
        )

    def test_multi_with_many_checked_disables_rename_and_copy_only(self):
        snap = self._all()["multi3"]
        self.assertFalse(snap["#bookActions"]["hidden"])
        self.assertTrue(snap["#renameBookBtn"]["disabled"])
        self.assertTrue(snap["#copyBookBtn"]["disabled"])
        # 删除本来就支持批量，必须仍然可点
        self.assertFalse(snap["#deleteBookBtn"]["disabled"])
        self.assertEqual(
            snap["#renameBookBtn"]["title"], tpl("zh", "top.renameMany", count=3)
        )
        self.assertEqual(
            snap["#copyBookBtn"]["title"], tpl("zh", "top.copyMany", count=3)
        )
        self.assertEqual(
            snap["#deleteBookBtn"]["title"], tpl("zh", "top.deleteMany", count=3)
        )

    def test_copy_is_disabled_while_a_copy_is_in_flight(self):
        """复制不弹输入框，双击会造两本同名副本 → 必须有在途锁。"""
        snap = self._all()["copying"]
        self.assertTrue(snap["#copyBookBtn"]["disabled"])
        self.assertFalse(snap["#renameBookBtn"]["disabled"])
        self.assertFalse(snap["#deleteBookBtn"]["disabled"])

    def test_vanished_book_falls_back_to_a_readable_label(self):
        """activeBookId 指向已不存在的书时 tooltip 不能是空书名。"""
        snap = self._all()["ghost"]
        self.assertFalse(snap["#bookActions"]["hidden"])
        self.assertFalse(snap["#renameBookBtn"]["disabled"])
        self.assertEqual(
            snap["#renameBookBtn"]["title"],
            tpl("zh", "top.renameOne", name=tpl("zh", "confirm.currentBook")),
        )

    def test_english_tooltips(self):
        snap = self._snapshot(
            [{"name": "single", "books": [{"id": A, "name": "大肥鱼"}],
              "activeBookId": A, "libMulti": False, "selected": [], "copying": False}],
            lang="en",
        )["single"]
        self.assertEqual(
            snap["#renameBookBtn"]["title"], tpl("en", "top.renameOne", name="大肥鱼")
        )
        self.assertEqual(
            snap["#copyBookBtn"]["title"], tpl("en", "top.copyOne", name="大肥鱼")
        )

    def test_export_button_is_still_synced(self):
        """新增的三个按钮不能把原来的导出按钮挤掉。"""
        snap = self._all()["single"]
        self.assertIn("#exportBtn", snap)
        self.assertFalse(snap["#exportBtn"]["disabled"])
        self.assertEqual(
            snap["#exportBtn"]["title"], tpl("zh", "top.exportOne", name="大肥鱼")
        )


class UniqueCopyNameTests(_NodeCase):
    """副本默认名：原名（副本）→ 原名（副本 2）→ ……，且跳过已占用的。"""

    def _names(self, existing, base, lang="zh"):
        """真跑 ``uniqueCopyName()``：先注入 i18n 词表，再注入函数源码。"""
        script = (
            'const fs = require("fs");\n'
            'const vm = require("vm");\n'
            "vm.runInThisContext(fs.readFileSync(" + json.dumps(str(I18N_JS)) + ', "utf8"));\n'
            'const LANG = ' + json.dumps(lang) + ';\n'
            'const T = (key, params) => globalThis.WorldInfoI18n.translate(LANG, key, params);\n'
            "const state = { books: " + json.dumps(existing, ensure_ascii=False)
            + ".map((name) => ({ name })) };\n"
            + _unique_copy_name_region(_read(APP_JS))
            + "\nprocess.stdout.write(JSON.stringify(uniqueCopyName("
            + json.dumps(base, ensure_ascii=False) + ")));\n"
        )
        return json.loads(self._run_node(script))

    def test_first_copy_uses_the_bare_suffix(self):
        # {n} 传空串 → 括号里不留空格
        self.assertEqual(self._names([], "大肥鱼"), "大肥鱼（副本）")

    def test_second_copy_is_numbered(self):
        self.assertEqual(self._names(["大肥鱼", "大肥鱼（副本）"], "大肥鱼"), "大肥鱼（副本 2）")

    def test_numbers_are_reused_when_the_gap_is_free(self):
        # 「副本 2」被占了但「副本 3」空着 → 必须往后找，不能造重复名
        self.assertEqual(
            self._names(["大肥鱼", "大肥鱼（副本）", "大肥鱼（副本 2）"], "大肥鱼"),
            "大肥鱼（副本 3）",
        )

    def test_existing_whitespace_is_not_a_collision(self):
        """已存在的名字比较前要 trim，否则「大肥鱼 」会被当成不同名。"""
        self.assertEqual(self._names([" 大肥鱼（副本） "], "大肥鱼"), "大肥鱼（副本 2）")

    def test_copying_a_copy_continues_the_numbering(self):
        """复制完会切到副本，用户接着再点一次复制 —— 作用对象是副本本身。

        真机第一轮撞到过：不剥后缀会得到「大肥鱼（副本）（副本）」。
        """
        self.assertEqual(
            self._names(["大肥鱼", "大肥鱼（副本）"], "大肥鱼（副本）"), "大肥鱼（副本 2）"
        )

    def test_copying_a_numbered_copy_continues(self):
        self.assertEqual(
            self._names(
                ["大肥鱼", "大肥鱼（副本）", "大肥鱼（副本 2）"], "大肥鱼（副本 2）"
            ),
            "大肥鱼（副本 3）",
        )

    def test_double_suffixed_legacy_name_is_normalised(self):
        """修复前生成的「（副本）（副本）」也要能归一回根名。"""
        self.assertEqual(
            self._names(["大肥鱼", "大肥鱼（副本）"], "大肥鱼（副本）（副本）"),
            "大肥鱼（副本 2）",
        )

    def test_a_book_actually_named_like_a_copy_is_not_lost(self):
        """名字本身就是「（副本）」时不能剥成空串。"""
        self.assertEqual(self._names([], "（副本）"), "（副本）（副本）")

    def test_english_suffix_is_recognised(self):
        """后缀靠 i18n 模板生成，不能硬编码中文括号。"""
        self.assertEqual(
            self._names(
                ["Book", tpl("en", "lib.copyName", name="Book", n="")],
                tpl("en", "lib.copyName", name="Book", n=""),
                lang="en",
            ),
            tpl("en", "lib.copyName", name="Book", n=" 2"),
        )


class BookActionsMarkupTests(unittest.TestCase):
    """``index.html`` 结构与「删除」按钮 id 的向后兼容。"""

    @classmethod
    def setUpClass(cls):
        cls.html = _read(INDEX_HTML)
        cls.topbar = cls.html.split('<div class="top-actions">', 1)[1].split("</div>", 1)[0]

    def test_wrapper_is_a_span(self):
        """必须是 span：``</div>`` 会把测试的顶栏切分点提前。"""
        self.assertIn('<span class="book-actions" id="bookActions"', self.topbar)
        self.assertIn("</span>", self.topbar)

    def test_delete_button_keeps_its_original_id(self):
        """既有的事件绑定与测试都靠这个 id，不能改名。"""
        self.assertIn('id="deleteBookBtn"', self.topbar)

    def test_button_order_is_rename_copy_delete(self):
        group = self.topbar.split('<span class="book-actions"', 1)[1]
        order = [
            group.index('id="renameBookBtn"'),
            group.index('id="copyBookBtn"'),
            group.index('id="deleteBookBtn"'),
        ]
        self.assertEqual(order, sorted(order), "顺序必须是 重命名 → 复制 → 删除")

    def test_group_starts_hidden(self):
        """首帧不能闪出三个灰按钮：由 syncBookActionButtons() 决定显隐。"""
        tag = self.topbar.split('<span class="book-actions"', 1)[1].split(">", 1)[0]
        self.assertIn("hidden", tag)

    def test_top_actions_can_scroll_when_the_viewport_is_narrow(self):
        """加两个按钮后顶栏更容易溢出，必须能横向滚动而不是直接切掉。

        真机实测：iframe 内容宽 627px 时顶栏内容 796px（0.4.5 是 672px，
        本来就已经溢出），且 `overflow-x: visible` + `.top-actions` 不可收缩，
        「设置」落在视口外、点不到也没有提示。
        """
        css = _read(ROOT / "views" / "worldinfo" / "style.css")
        rule = css.split(".top-actions{", 1)[1].split("}", 1)[0]
        self.assertIn("overflow-x:auto", rule)
        self.assertIn("min-width:0", rule)
        # 0.4.6 P2-10：滚动条必须**看得见**（4px 极细），否则没有横向滚轮的
        # 桌面鼠标根本无从拖动。曾经写成 scrollbar-width:none 被这条用例挡回。
        self.assertIn("scrollbar-width:thin", rule)
        self.assertIn(".top-actions::-webkit-scrollbar{height:4px}", css)


class HandlerSourceTests(unittest.TestCase):
    """两个新 handler 的硬约束（结构断言，node 缺失时也有覆盖）。"""

    @classmethod
    def setUpClass(cls):
        cls.js = _read(APP_JS)
        cls.rename = _handler(cls.js, '$("#renameBookBtn").onclick', '$("#copyBookBtn").onclick')
        cls.copy = _handler(cls.js, '$("#copyBookBtn").onclick', '$("#deleteBookBtn").onclick')

    def test_rename_and_copy_both_require_exactly_one_target(self):
        for label, body in (("rename", self.rename), ("copy", self.copy)):
            with self.subTest(handler=label):
                self.assertIn("soleBookTarget()", body)
                self.assertIn("toast.pickBookFirst", body)

    def test_neither_handler_exits_multi_select(self):
        """多选态下重命名 / 复制都不能把用户踢出多选。"""
        for label, body in (("rename", self.rename), ("copy", self.copy)):
            with self.subTest(handler=label):
                self.assertNotIn("state.libMulti = false", body)
                self.assertNotIn("libSelected.clear()", body)

    def test_copy_only_switches_when_the_user_stayed_put(self):
        """0.4.6 P2-8：复制在途期间用户切书 / 开编辑器，回来不能强切。

        报告举的例子是「打开全屏编辑器」，但**更常见的是点了另一本书** ——
        请求回来时无条件赋值会把用户刚做的导航直接撤销。所以四个条件缺一不可。
        """
        self.assertIn("const originBookId = state.activeBookId;", self.copy)
        self.assertIn("!state.libMulti", self.copy)
        self.assertIn("state.activeBookId === originBookId", self.copy)
        self.assertIn("!editor.draft", self.copy)
        self.assertIn("!editor.saving", self.copy)
        # 守卫必须出现在赋值之前，否则等于没守
        self.assertLess(
            self.copy.index("state.activeBookId === originBookId"),
            self.copy.index("state.activeBookId = res.book.id"),
        )
        # 且只能有一处赋值
        self.assertEqual(self.copy.count("state.activeBookId = res.book.id"), 1)

    def test_copy_unlocks_in_a_finally_block(self):
        """请求失败也必须解锁，否则复制按钮永久变灰。"""
        self.assertIn("} finally {", self.copy)
        tail = self.copy.split("} finally {", 1)[1]
        self.assertIn("copyingBook = false", tail)
        self.assertIn("syncBookActionButtons()", tail)

    def test_rename_uses_the_server_returned_name(self):
        """后端会再 strip + 截断到 160 字，界面必须显示真正落盘的名字。"""
        self.assertIn("res.book.name", self.rename)
        self.assertIn("state.book.name = savedName", self.rename)

    def test_rename_is_a_noop_when_the_name_is_unchanged(self):
        self.assertIn("String(book.name || \"\").trim()", self.rename)

    def test_copy_hits_the_dedicated_endpoint(self):
        self.assertIn('bridge.apiPost("book/copy"', self.copy)
        self.assertNotIn('bridge.apiPost("book/save"', self.copy)


class NewI18nKeyTests(unittest.TestCase):
    NEW_KEYS = (
        "top.renameBook", "top.copyBook",
        "top.renameOne", "top.copyOne", "top.renameMany", "top.copyMany",
        "confirm.renameBookTitle", "toast.bookRenamed", "toast.bookCopied",
        "lib.copyName",
    )

    def test_every_new_key_exists_in_both_locales(self):
        for key in self.NEW_KEYS:
            with self.subTest(key=key):
                self.assertIn(key, DICT["zh"], f"{key} 缺中文")
                self.assertIn(key, DICT["en"], f"{key} 缺英文")

    def test_zh_and_en_key_sets_are_identical(self):
        self.assertEqual(set(DICT["zh"]), set(DICT["en"]))

    def test_copy_name_template_supports_both_shapes(self):
        self.assertEqual(
            tpl("zh", "lib.copyName", name="书", n=""), "书（副本）"
        )
        self.assertEqual(
            tpl("zh", "lib.copyName", name="书", n=" 2"), "书（副本 2）"
        )


# ---------------------------------------------------------------------------
# 后端
# ---------------------------------------------------------------------------


_module = load_plugin_module()
_Store = _module.WorldInfoStore


class _ApiCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "worldinfo"
        self.store = _Store(self.root, logger=make_logger())
        self.plugin = object.__new__(_module.Main)
        self.plugin.store = self.store
        self.plugin.logger = make_logger()
        self.plugin.config = None

    def _post(self, handler, payload):
        _module.request = FakeRequest(payload)
        return asyncio.run(handler())

    def _copy(self, payload):
        return self._post(self.plugin.api_book_copy, payload)

    def _save(self, payload):
        return self._post(self.plugin.api_book_save, payload)

    def _make_book(self, name="大肥鱼", **extra):
        book = {
            "name": name,
            "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"key": ["甲"], "content": "内容一", "enabled": True}},
                {"uid": "2", "data": {"key": ["乙"], "content": "内容二", "enabled": True}},
            ],
        }
        book.update(extra)
        return self.store.add_book(book)


class BookCopyApiTests(_ApiCase):
    def test_copies_the_whole_book(self):
        source = self._make_book(source_document={"extensions": {"x": 1}})
        result = self._copy({"id": source["id"], "name": "大肥鱼（副本）"})
        self.assertEqual(result["book"]["name"], "大肥鱼（副本）")
        self.assertNotEqual(result["book"]["id"], source["id"])

        copied = self.store.get_book(result["book"]["id"])
        original = self.store.get_book(source["id"])
        self.assertEqual(len(copied["entries"]), len(original["entries"]))
        # entry uid 原样保留（导出 / 覆盖导入都靠它对齐）
        self.assertEqual(
            [e["uid"] for e in copied["entries"]],
            [e["uid"] for e in original["entries"]],
        )
        # 内容一致
        self.assertEqual(
            [e["data"]["content"] for e in copied["entries"]],
            ["内容一", "内容二"],
        )

    def test_copy_preserves_display_and_trigger_settings(self):
        group = self.store.save_group({"name": "组一"})
        source = self._make_book(
            group_id=group["id"], enabled=False,
            scope={"mode": "global"}, source_document={"a": 1},
            ui_order=["2", "1"], entries_key="entries",
        )
        result = self._copy({"id": source["id"]})
        copied = self.store.get_book(result["book"]["id"])

        self.assertEqual(copied.get("group_id"), group["id"])
        self.assertIs(copied["enabled"], False)
        # scope 会被 normalize_scope() 补齐默认字段，只断言模式本身
        self.assertEqual(copied.get("scope", {}).get("mode"), "global")
        self.assertEqual(copied.get("source_document"), {"a": 1})
        self.assertEqual(copied.get("ui_order"), ["2", "1"])
        self.assertEqual(copied.get("format"), source.get("format"))
        self.assertEqual(copied.get("entries_key"), source.get("entries_key"))

    def test_copy_gets_a_fresh_order(self):
        """order 留着不摘会让两本书排序相同，列表顺序不稳定。"""
        source = self._make_book()
        result = self._copy({"id": source["id"]})
        copied = self.store.get_book(result["book"]["id"])
        self.assertNotEqual(copied["order"], source["order"])

    def test_default_name_when_client_sends_none(self):
        source = self._make_book(name="大肥鱼")
        result = self._copy({"id": source["id"]})
        self.assertEqual(result["book"]["name"], "大肥鱼（副本）")

    def test_blank_name_falls_back_to_the_default(self):
        source = self._make_book(name="大肥鱼")
        result = self._copy({"id": source["id"], "name": "   "})
        self.assertEqual(result["book"]["name"], "大肥鱼（副本）")

    def test_entries_are_independent_after_copy(self):
        """改副本不能影响原书：两边必须是各自的文件与各自的内存副本。"""
        source = self._make_book()
        result = self._copy({"id": source["id"]})
        copy_id = result["book"]["id"]

        copied = self.store.get_book(copy_id)
        copied["entries"][0]["data"]["content"] = "改过的"
        self.store.save_book(copied)

        self.assertEqual(
            self.store.get_book(source["id"])["entries"][0]["data"]["content"], "内容一"
        )
        self.assertEqual(
            self.store.get_book(copy_id)["entries"][0]["data"]["content"], "改过的"
        )

    def test_source_stays_untouched(self):
        source = self._make_book(name="大肥鱼")
        before = self.store.get_book(source["id"])
        self._copy({"id": source["id"]})
        self.assertEqual(self.store.get_book(source["id"]), before)

    def test_missing_source_reports_404(self):
        result = self._copy({"id": "ffffffffffffffff"})
        self.assertEqual(result["status"], 404)

    def test_damaged_source_reports_409(self):
        (self.root / "books" / "broken.json").write_text("{", encoding="utf-8")
        self.store.list_books()
        result = self._copy({"id": "broken"})
        self.assertEqual(result["status"], 409)
        self.assertEqual(result["data"]["code"], "DAMAGED_FILE")

    def test_ids_is_rejected(self):
        """后端约束：复制只支持单本，UI 灰掉不算约束。"""
        source = self._make_book()
        result = self._copy({"ids": [source["id"]]})
        self.assertEqual(result["status"], 400)
        self.assertIn("ids", result["error"])

    def test_missing_id_is_rejected(self):
        for payload in ({}, {"id": ""}, {"id": "   "}, {"id": None}):
            with self.subTest(payload=payload):
                self.assertEqual(self._copy(payload)["status"], 400)

    def test_non_string_id_is_rejected(self):
        for payload in ({"id": 123}, {"id": [A]}, {"id": {"a": 1}}):
            with self.subTest(payload=payload):
                self.assertEqual(self._copy(payload)["status"], 400)

    def test_non_string_name_is_rejected(self):
        source = self._make_book()
        result = self._copy({"id": source["id"], "name": 5})
        self.assertEqual(result["status"], 400)

    def test_non_object_payload_is_rejected(self):
        for payload in ([], "x", 3):
            with self.subTest(payload=payload):
                self.assertEqual(self._copy(payload)["status"], 400)

    def test_endpoint_is_registered(self):
        main = _read(ROOT / "main.py")
        self.assertIn('"/{PLUGIN_NAME}/book/copy"', main)
        self.assertIn("self.api_book_copy", main)


class BookSaveValidationTests(_ApiCase):
    def test_ids_is_rejected(self):
        source = self._make_book()
        result = self._save({"ids": [source["id"]], "name": "新名"})
        self.assertEqual(result["status"], 400)
        self.assertIn("ids", result["error"])

    def test_non_string_name_is_rejected(self):
        source = self._make_book()
        for bad in (5, ["x"], {"a": 1}, True):
            with self.subTest(name=bad):
                self.assertEqual(
                    self._save({"id": source["id"], "name": bad})["status"], 400
                )

    def test_non_string_id_is_rejected_instead_of_coerced(self):
        """旧实现 ``str(payload["id"])`` 会把 123 变成 "123" 再报「书不存在」。"""
        for bad in (123, ["x"], {"a": 1}):
            with self.subTest(id=bad):
                result = self._save({"id": bad, "name": "新名"})
                self.assertEqual(result["status"], 400)
                self.assertIn("id", result["error"])

    def test_rename_still_works(self):
        source = self._make_book(name="旧名")
        result = self._save({"id": source["id"], "name": "  新名  "})
        self.assertEqual(result["book"]["name"], "新名")
        self.assertEqual(self.store.get_book(source["id"])["name"], "新名")

    def test_creating_a_book_without_id_still_works(self):
        result = self._save({"name": "全新"})
        self.assertEqual(result["book"]["name"], "全新")

    def test_disabling_still_works(self):
        source = self._make_book()
        result = self._save({"id": source["id"], "enabled": False})
        self.assertIs(result["book"]["enabled"], False)


if __name__ == "__main__":
    unittest.main()
