"""书库多选栏的批量启用 / 禁用（0.4.3）。

在此之前书库多选只能「移动」和「删除」：改启用状态必须逐本点行内开关，
选 20 本就要点 20 次。词条多选早有「启用 / 禁用」，书库这里补齐。
"""
from __future__ import annotations

import asyncio
import json
import re
import tempfile
import unittest
from pathlib import Path

from core.storage import WorldInfoStore

ROOT = Path(__file__).resolve().parents[1]


class _ApiCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from tests.match_test_support import load_plugin_module

        cls.module = load_plugin_module()

    def _plugin(self, book_count=3):
        from tests.match_test_support import make_logger

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = WorldInfoStore(Path(directory.name) / "worldinfo", logger=make_logger())
        ids = []
        for i in range(book_count):
            book = store.add_book({
                "name": f"书{i}", "format": "st_entries_array",
                "entries": [{"uid": "1", "data": {"key": ["甲"], "content": "内容"}}],
            })
            ids.append(book["id"])
        plugin = object.__new__(self.module.Main)
        plugin.logger = make_logger()
        plugin.store = store
        plugin.config = None
        return plugin, ids

    def _post(self, plugin, payload):
        from tests.match_test_support import FakeRequest

        self.module.request = FakeRequest(payload)
        return asyncio.run(plugin.api_books_toggle())


class BulkToggleApiTests(_ApiCase):
    def test_disables_all_selected(self):
        plugin, ids = self._plugin()
        result = self._post(plugin, {"ids": ids, "enabled": False})
        self.assertEqual(result["changed"], 3)
        self.assertEqual(result["skipped"], [])
        for item in plugin.store.list_books():
            self.assertFalse(item["enabled"])

    def test_enables_back(self):
        plugin, ids = self._plugin()
        self._post(plugin, {"ids": ids, "enabled": False})
        result = self._post(plugin, {"ids": ids, "enabled": True})
        self.assertEqual(result["changed"], 3)
        for item in plugin.store.list_books():
            self.assertTrue(item["enabled"])

    def test_missing_books_are_skipped_not_fatal(self):
        """ID 合法但文件不存在时只跳过它，其余照改 —— 不能整批失败。"""
        plugin, ids = self._plugin()
        ghost = "ffffffffffffffff"          # 合法 ID 形态，但不存在
        result = self._post(plugin, {"ids": ids + [ghost], "enabled": False})
        self.assertEqual(result["changed"], 3)
        self.assertEqual(result["skipped"], [ghost])

    def test_invalid_id_syntax_is_rejected(self):
        """非法 ID 是调用方 bug，必须 400 而不是 500。"""
        plugin, ids = self._plugin()
        for bad in ("不存在的ID", "../../etc/passwd", "", "a b"):
            with self.subTest(bad=bad):
                result = self._post(plugin, {"ids": ids + [bad], "enabled": False})
                self.assertEqual(result.get("status"), 400, f"{bad!r} 未被拦截：{result}")
        # 被拒绝时不能有副作用
        for item in plugin.store.list_books():
            self.assertTrue(item["enabled"])

    def test_duplicate_ids_are_harmless(self):
        plugin, ids = self._plugin()
        result = self._post(plugin, {"ids": [ids[0], ids[0], ids[0]], "enabled": False})
        # 同一本书写三次：changed 会算 3 次，但状态正确
        self.assertGreaterEqual(result["changed"], 1)
        book = plugin.store.get_book(ids[0])
        self.assertFalse(book["enabled"])

    def test_empty_ids_rejected(self):
        plugin, _ids = self._plugin()
        result = self._post(plugin, {"ids": [], "enabled": True})
        self.assertEqual(result.get("status"), 400)

    def test_ids_must_be_list(self):
        plugin, _ids = self._plugin()
        for bad in ("abc", 123, None, {"a": 1}):
            with self.subTest(bad=bad):
                result = self._post(plugin, {"ids": bad, "enabled": True})
                self.assertEqual(result.get("status"), 400)

    def test_missing_enabled_is_rejected(self):
        """缺 enabled 时不能静默当成 false 把书全关掉（与 book/toggle 同口径）。"""
        plugin, ids = self._plugin()
        result = self._post(plugin, {"ids": ids})
        self.assertEqual(result.get("status"), 400)
        for item in plugin.store.list_books():
            self.assertTrue(item["enabled"], "被拒绝的请求不该改动任何书")

    def test_non_bool_enabled_is_rejected(self):
        plugin, ids = self._plugin()
        for bad in ("true", 1, 0, [], {}):
            with self.subTest(bad=bad):
                result = self._post(plugin, {"ids": ids, "enabled": bad})
                self.assertEqual(result.get("status"), 400)

    def test_payload_must_be_object(self):
        plugin, _ids = self._plugin()
        from tests.match_test_support import FakeRequest

        self.module.request = FakeRequest(["not", "a", "dict"])
        result = asyncio.run(plugin.api_books_toggle())
        self.assertEqual(result.get("status"), 400)


class BulkToggleSourceTests(unittest.TestCase):
    """前端接线的结构断言（没有 DOM 环境）。"""

    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / "views" / "worldinfo" / "index.html").read_text(encoding="utf-8")
        cls.js = (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")

    def test_library_foot_has_bulk_buttons_in_order(self):
        """顺序按用户要求：启用 → 禁用，然后到「退出多选」。

        删除世界书**不**在多选栏里重复一份 —— 顶部工具栏那个按钮在多选时
        本来就把 `libSelected` 当作目标（`bookTargets()`），两处等价。
        """
        foot = self.html.split('id="libFoot"', 1)[1].split("</div>", 1)[0]
        order = ["libEnable", "libDisable", "libMoveBtn", "libCancelBtn"]
        positions = []
        for bid in order:
            self.assertIn(f'id="{bid}"', foot, f"多选栏缺少 {bid}")
            positions.append(foot.index(f'id="{bid}"'))
        self.assertEqual(positions, sorted(positions), "按钮顺序不符")
        # 不得再出现第二份删除入口
        self.assertNotIn('id="libDelete"', foot)
        self.assertNotIn('id="libDelete"', self.js)

    def test_exit_button_takes_its_own_row(self):
        """退出多选独占整行，位置确定不随语言/宽度跳动。

        侧栏很窄，四个按钮自然换行时「退出多选」落在哪一行取决于前面按钮的
        实际宽度 —— 切到英文就变了。用 `flex:1 1 100%` 固定到最下方。
        """
        css = (ROOT / "views" / "worldinfo" / "style.css").read_text(encoding="utf-8")
        rule = re.search(r"\.lib-foot #libCancelBtn\{([^}]*)\}", css)
        self.assertIsNotNone(rule, "缺少 `.lib-foot #libCancelBtn` 规则")
        self.assertIn("flex:1 1 100%", rule.group(1))

    def test_count_lives_in_the_pager_not_the_footer(self):
        """「已选 N 本」住在翻页栏左侧，不在 lib-foot 里。

        `lib-foot` 在多选时要装 5 个按钮，再带一行计数会把书库树挤得更矮。
        翻页栏左边本来就有空位，移过去能省 23px。
        """
        pager = self.html.split('id="libPager"', 1)[1].split("</div>", 1)[0]
        self.assertIn('id="libCount"', pager, "计数应在翻页栏内")
        foot = self.html.split('id="libFoot"', 1)[1].split("</div>", 1)[0]
        self.assertNotIn('id="libCount"', foot, "计数不应再留在 lib-foot 里")

    def test_count_hidden_outside_multi_mode(self):
        """非多选时必须整条隐藏：它带 margin-right:auto，留着会把分页控件推歪。"""
        fn = self.js.split("function renderLibFoot()", 1)[1].split("\n  }", 1)[0]
        self.assertRegex(fn, r"count\.hidden\s*=\s*!state\.libMulti")
        self.assertRegex(self.html, r'id="libCount"[^>]*hidden')

    def test_count_uses_margin_auto_to_sit_left(self):
        css = (ROOT / "views" / "worldinfo" / "style.css").read_text(encoding="utf-8")
        rule = re.search(r"\.lib-pager #libCount\{([^}]*)\}", css)
        self.assertIsNotNone(rule, "缺少 `.lib-pager #libCount` 规则")
        self.assertIn("margin-right:auto", rule.group(1))

    def test_move_dropdown_has_no_inline_size(self):
        """行内尺寸会压过 CSS，且它曾经正是错位的元凶。

        原先写的是 `style="width:120px;height:26px"`（照搬翻页栏 58x26 的
        尺寸），行内 height 盖掉 `.field` 的 30px，在多选栏里比按钮矮 4px、
        上下各错位 2px。留在行内就等于随时可能再被写歪。
        """
        tag = self.html.split('id="libMoveTarget"', 1)[0].rsplit("<select", 1)[1]
        self.assertNotIn("height", tag, "分组下拉不应在行内写死高度")
        self.assertNotIn("width", tag, "分组下拉不应在行内写死宽度")

    def test_move_dropdown_matches_button_height(self):
        """分组下拉必须与同排按钮等高 —— 这是对齐的唯一不变量。

        不硬编码 30px：分别解析 `.btn` 与该规则的 height 再比较，这样把按钮
        改成 32px 而忘了改下拉时，测试会红。两者任一缺失也视为失败。
        """
        css = (ROOT / "views" / "worldinfo" / "style.css").read_text(encoding="utf-8")

        btn = re.search(r"(?:^|\})\s*\.btn\{([^}]*)\}", css, re.MULTILINE)
        self.assertIsNotNone(btn, "缺少 `.btn` 规则")
        btn_h = re.search(r"height:(\d+)px", btn.group(1))
        self.assertIsNotNone(btn_h, "`.btn` 未声明像素高度")

        sel = re.search(r"\.lib-foot #libMoveTarget\{([^}]*)\}", css)
        self.assertIsNotNone(sel, "缺少 `.lib-foot #libMoveTarget` 规则")
        sel_h = re.search(r"height:(\d+)px", sel.group(1))
        self.assertIsNotNone(sel_h, "分组下拉未声明像素高度，会回落成 .field 的默认值")

        self.assertEqual(
            btn_h.group(1),
            sel_h.group(1),
            f"分组下拉 {sel_h.group(1)}px 与按钮 {btn_h.group(1)}px 不等高，多选栏会错位",
        )

    def test_bulk_toggle_uses_one_request(self):
        fn = self.js.split("async function bulkToggleBooks(", 1)[1].split(
            '$("#libEnable")', 1
        )[0]
        self.assertIn('bridge.apiPost("books/toggle"', fn)
        self.assertIn("enabled", fn)
        # 不能逐本调 book/toggle
        self.assertNotIn('apiPost("book/toggle"', fn)

    def test_bulk_buttons_disabled_when_nothing_selected(self):
        fn = self.js.split("function renderLibFoot()", 1)[1].split("\n  }", 1)[0]
        self.assertIn("libEnable", fn)
        self.assertIn("libDisable", fn)
        self.assertIn("libMoveBtn", fn)
        self.assertIn("empty", fn)

    def test_toast_uses_server_count(self):
        """报「已启用 N 本」必须用后端返回的 changed，不是本地 ids.length。"""
        fn = self.js.split("async function bulkToggleBooks(", 1)[1].split(
            '$("#libEnable")', 1
        )[0]
        self.assertIn("res.changed", fn)

    def test_endpoint_registered(self):
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('"/{PLUGIN_NAME}/books/toggle"', main)
        self.assertIn("api_books_toggle", main)


class ToastKeyTests(unittest.TestCase):
    def test_new_toast_keys_exist_in_both_locales(self):
        i18n = (ROOT / "views" / "worldinfo" / "i18n.js").read_text(encoding="utf-8")
        for key in ("toast.booksEnabled", "toast.booksDisabled", "toast.toggleFailed"):
            with self.subTest(key=key):
                self.assertEqual(i18n.count(f'"{key}"'), 2, f"{key} 需要中英各一份")


class MultiModePersistenceTests(unittest.TestCase):
    """批量操作后必须**保留**多选状态（0.4.3 用户反馈）。

    以前删除 / 批量改状态都会 `state.libMulti = false`，用户勾了 10 本删 3 本
    之后想继续处理剩下的，必须重新进一次多选。现在只清无效的选中项。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")

    def _delete_body(self):
        return self.js.split('$("#deleteBookBtn").onclick', 1)[1].split(
            '$("#newBookBtn")', 1
        )[0]

    def test_delete_keeps_multi_mode(self):
        body = self._delete_body()
        self.assertNotIn("state.libMulti = false", body)
        self.assertNotIn("state.libSelected.clear()", body)
        # 但必须把被删掉的 id 从选择集里摘掉，否则计数虚高
        self.assertIn("state.libSelected.delete(id)", body)

    def test_delete_prunes_ids_that_vanished_elsewhere(self):
        """刷新后只保留仍存在的书，否则「已选 N 本」与列表对不上。"""
        body = self._delete_body()
        self.assertIn("const alive = new Set(state.books.map((b) => b.id))", body)
        self.assertIn("if (!alive.has(id)) state.libSelected.delete(id)", body)

    def test_bulk_toggle_keeps_multi_mode(self):
        fn = self.js.split("async function bulkToggleBooks(", 1)[1].split(
            '$("#libEnable")', 1
        )[0]
        self.assertNotIn("state.libMulti = false", fn)
        self.assertNotIn("state.libSelected.clear()", fn)

    def test_explicit_exit_still_available(self):
        """保留多选不等于无法退出 —— 两个出口都还在。"""
        self.assertIn('$("#libCancelBtn").onclick', self.js)
        self.assertIn("state.libMulti = false", self.js.split('$("#libCancelBtn").onclick', 1)[1][:300])


class MoveDropdownSyncTests(unittest.TestCase):
    """「移动」下拉必须跟着分组增删改同步（0.4.3 用户反馈）。

    原来 `renderLibrary()` 只调 `syncBookActionButtons` + `syncLibCheckAll`，
    「移动」下拉选项不在其中 —— 分组改名后下拉框仍显示旧名字。虽然 option 的
    value 是分组 id（移动本身仍正确），但用户看到的是一个已经不存在的名字。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")

    def test_render_library_refreshes_the_footer(self):
        """`renderLibrary()` 的所有非折叠路径都经 `renderLibRows()`。

        底栏刷新必须放在这一层，否则折叠 / 筛选 / 无匹配等分支各漏一处。
        """
        body = self.js.split("function renderLibRows(", 1)[1].split(
            "function bookRow(", 1
        )[0]
        self.assertIn("renderLibFoot()", body)
        # 不能再用「只同步一半」的旧写法（少了下拉选项）
        self.assertNotIn("syncBookActionButtons();\n    syncLibCheckAll();", body)

    def test_every_render_library_branch_goes_through_render_lib_rows(self):
        body = self.js.split("function renderLibrary()", 1)[1].split(
            "function bindRail()", 1
        )[0]
        # 折叠分支是唯一例外（CSS 已隐藏 .lib-foot，且此时不能多选）
        self.assertIn("state.libCollapsed", body)
        non_rail = [line for line in body.splitlines()
                    if "renderLibRows(" in line]
        self.assertGreaterEqual(len(non_rail), 3, f"非折叠分支应都调 renderLibRows: {non_rail}")

    def test_move_options_are_rebuilt_from_current_groups(self):
        fn = self.js.split("function renderLibMoveOptions()", 1)[1].split(
            "function renderLibFoot()", 1
        )[0]
        self.assertIn("filterGroups()", fn)
        self.assertIn("sel.innerHTML", fn)

    def test_group_rename_goes_through_render_library(self):
        """改名 / 新建 / 删除三条路径都必须触发 renderLibrary()。"""
        for label, anchor in (
            ("rename", 'bridge.apiPost("group/save", { id: group.id, name, scope: group.scope })'),
            ("create", 'bridge.apiPost("group/save", { name })'),
        ):
            with self.subTest(label=label):
                idx = self.js.index(anchor)
                tail = self.js[idx:idx + 260]
                self.assertIn("renderLibrary()", tail)

    def test_move_keeps_multi_mode(self):
        """移动后保留多选模式（与删除 / 批量改状态一致）。"""
        fn = self.js.split('$("#libMoveBtn").onclick', 1)[1].split(
            '$("#newGroupBtn")', 1
        )[0]
        self.assertNotIn("state.libMulti = false", fn)
        # 移走的书已经不在当前分组里了，那些 id 必须从选中集摘掉。
        #
        # 0.4.8 审核 P2-8 起**刻意不用无参 clear()**：请求在途期间用户仍可继续
        # 勾选（书库多选的勾选框不受批量按钮的 disabled 影响），`clear()` 会把
        # 这些新勾的书一并误清。改为按 `ids` 精确 delete —— 本函数里 `ids` 就是
        # 发起时的全部选中，所以「本次移走的都清掉」这一语义不变。
        self.assertIn("state.libSelected.delete(id)", fn)
        self.assertNotIn("state.libSelected.clear()", fn)
        # 书移走后要从当前视图消失，必须重绘列表而不只是底栏
        self.assertIn("renderLibrary()", fn)

    def test_move_has_reentrancy_lock(self):
        """0.4.8 P2-8：批量移动必须与批量启停共用 `libBulkBusy` 锁。"""
        fn = self.js.split('$("#libMoveBtn").onclick', 1)[1].split(
            '$("#newGroupBtn")', 1
        )[0]
        self.assertIn("if (state.libBulkBusy) return;", fn)
        self.assertIn("state.libBulkBusy = true;", fn)
        self.assertIn("state.libBulkBusy = false;", fn.split("} finally {", 1)[1])
        # 底栏不能再把「移动」排除在忙禁用之外
        foot = self.js.split("function renderLibFoot(", 1)[1].split(
            "/* ---------------- entries", 1
        )[0]
        self.assertNotIn('id !== "libMoveBtn"', foot)
        self.assertIn("!!state.libBulkBusy", foot)


if __name__ == "__main__":
    unittest.main()
