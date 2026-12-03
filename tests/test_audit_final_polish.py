"""0.4.0 最终审查（v3）的回归测试。

覆盖：
* FINAL-1  条目表/书库的 uid、order 必须转义（防属性注入）
* FINAL-2  三段 UMO 校验（前后端）
* FINAL-3  probability = 0 的概率徽章
* FINAL-4  前后端 position 默认口径同构
* FINAL-5  编辑器 Esc 叠层 / Ctrl+Z 放行 / hideEditor 清防抖
* FINAL-6  切书守卫、设置保存后重绘、错误文案
* POLISH-1 硬编码中文 toast 已清零
* POLISH-2 非对象 JSON 请求体返回 400
* POLISH-3 新建条目 uid 端到端
"""
from __future__ import annotations

import asyncio
import json
import re
import tempfile
import unittest
from pathlib import Path

from core.parser import _field_is_default, build_export, parse_worldbook
from core.storage import WorldInfoStore

from tests.match_test_support import FakeRequest, load_plugin_module

_module = load_plugin_module()
ROOT = Path(__file__).resolve().parents[1]


def _read(name: str) -> str:
    return (ROOT / "views/worldinfo" / name).read_text(encoding="utf-8")


class _ApiCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "worldinfo"
        self.store = _module.WorldInfoStore(self.root)
        self.plugin = object.__new__(_module.Main)
        self.plugin.store = self.store
        self.plugin.logger = _module.Main.__dict__.get("logger") or __import__(
            "tests.match_test_support", fromlist=["make_logger"]
        ).make_logger()
        self.plugin.config = None

    def request(self, payload=None, query=None):
        fake = FakeRequest(payload, query)
        _module.request = fake
        return fake


class XssEscapingTests(unittest.TestCase):
    """FINAL-1：条目表与书库行不得直接插入未转义的 uid / order。"""

    def setUp(self):
        self.app = _read("app.js")

    def test_render_entries_does_not_interpolate_raw_uid(self):
        for pattern in (
            'data-uid="${e.uid}"',
            'data-switch="${e.uid}"',
            'data-entry-check="${e.uid}"',
        ):
            self.assertNotIn(pattern, self.app, pattern)

    def test_render_entries_does_not_interpolate_raw_order(self):
        self.assertNotIn("#${e.order ?? 100}", self.app)

    def test_uid_is_escaped_before_use(self):
        block = self.app.split("$(\"#tbody\").innerHTML = slice.map((e) => {", 1)[1]
        block = block.split("}).join(\"\");", 1)[0]
        self.assertIn('const uidAttr = esc(String(e.uid ?? ""));', block)
        self.assertIn("data-uid=\"${uidAttr}\"", block)
        self.assertIn("data-switch=\"${uidAttr}\"", block)

    def test_order_is_escaped_before_use(self):
        block = self.app.split("$(\"#tbody\").innerHTML = slice.map((e) => {", 1)[1]
        block = block.split("}).join(\"\");", 1)[0]
        self.assertIn("const orderText = esc(String(e.order ?? 100));", block)
        self.assertIn("#${orderText}", block)

    def test_library_rows_escape_ids(self):
        self.assertNotIn('data-book="${book.id}"', self.app)
        self.assertNotIn('data-group="${g.id}"', self.app)
        self.assertNotIn('data-rail="${g.id}"', self.app)
        self.assertNotIn('data-filter-id="${item.id}"', self.app)


class ProbabilityZeroTests(unittest.TestCase):
    """FINAL-3：probability = 0 必须显示 0% 徽章。"""

    def test_render_entries_uses_nullish_coalescing(self):
        app = _read("app.js")
        self.assertNotIn("e.probability || 100", app)
        block = app.split("$(\"#tbody\").innerHTML = slice.map((e) => {", 1)[1]
        block = block.split("}).join(\"\");", 1)[0]
        self.assertIn("const probability = Number(e.probability ?? 100);", block)
        self.assertIn("probability < 100", block)

    def test_progress_flag_uses_escaped_text(self):
        app = _read("app.js")
        block = app.split("$(\"#tbody\").innerHTML = slice.map((e) => {", 1)[1]
        block = block.split("}).join(\"\");", 1)[0]
        self.assertIn("${probabilityText}", block)
        self.assertNotIn("${e.probability}%", block)


class PositionDefaultParityTests(unittest.TestCase):
    """FINAL-4：前端 fieldIsDefault 与后端 _field_is_default 必须同构。"""

    def test_backend_reference_table(self):
        # V2 默认位置是 after_char / 1
        self.assertTrue(_field_is_default("position", {"position": "after_char"}, True))
        self.assertTrue(_field_is_default("position", {"position": 1}, True))
        self.assertTrue(_field_is_default("position", {"position": "1"}, True))
        self.assertTrue(_field_is_default("position", {"position": None}, True))
        # before_char / 0 在 V2 里是「非默认」
        self.assertFalse(_field_is_default("position", {"position": "before_char"}, True))
        self.assertFalse(_field_is_default("position", {"position": 0}, True))
        # 普通 ST 默认位置是 before_char / 0
        self.assertTrue(_field_is_default("position", {"position": 0}, False))
        self.assertTrue(_field_is_default("position", {"position": "before_char"}, False))
        self.assertFalse(_field_is_default("position", {"position": "after_char"}, False))

    def test_frontend_matches_backend(self):
        app = _read("app.js")
        block = app.split("function numericPosition(", 1)[1].split('if (key === "depth")', 1)[0]
        # 与后端 numeric_position() / _field_is_default() 同口径：V2 期望 1，ST 期望 0
        self.assertIn("const expected = bookIsV2() ? 1 : 0;", block)
        self.assertIn("return numericPosition(value) === expected;", block)
        self.assertIn('if (text === "before_char") return 0;', block)
        self.assertIn('if (text === "after_char" || text === "before_system") return 1;', block)
        # 不能再把 0 / "0" / before_char 当成 V2 默认值
        self.assertNotIn('[0, "0", 1, "1", "before_char", "after_char"]', block)


class EditorInteractionTests(unittest.TestCase):
    """FINAL-5：编辑器三处交互缺陷。"""

    def setUp(self):
        self.app = _read("app.js")

    def test_hide_editor_clears_debounce_timer(self):
        block = self.app.split("function hideEditor() {", 1)[1].split("function editorIsDirty", 1)[0]
        self.assertIn("clearTimeout(editor.timer)", block)
        self.assertIn("editor.timer = null;", block)

    def test_escape_closes_modal_first(self):
        block = self.app.split('document.addEventListener("keydown"', 1)[1]
        block = block.split("});", 1)[0]
        self.assertIn("modalOpen", block)
        # Esc 分支必须在 closeEditor 之前处理确认框。
        # 关窗动作统一走 `closeModalMask()`（0.6.0 r8 P2-3/P2-4）：三条关窗路径
        # 必须一致，否则 Esc 关窗不会复位 state.vectorBuilding。
        #
        # 只在 **Esc 分支内部**查找：同一個 keydown 监听器里「编辑器没开」的
        # 前置分支也有一次 closeModalMask()，全局 index() 会先命中它。
        esc_branch = block.split('if (e.key === "Escape") {', 1)[1]
        esc_branch = esc_branch.split("closeEditor();", 1)[0]
        modal_index = esc_branch.index("closeModalMask()")
        self.assertGreaterEqual(modal_index, 0, "Esc 分支必须调用 closeModalMask()")
        # 整段校验：Esc 判定 → 关确认框 → 才 closeEditor()
        esc_index = block.index('e.key === "Escape"')
        close_index = block.index("closeEditor();")
        self.assertLess(esc_index + modal_index, close_index)

    def test_ctrl_z_yields_to_other_inputs(self):
        block = self.app.split('document.addEventListener("keydown"', 1)[1]
        block = block.split("});", 1)[0]
        self.assertIn("activeElement", block)
        self.assertIn("editingOther", block)
        # 放行判断必须在 preventDefault 之前
        yield_index = block.index("if (editingOther) return;")
        prevent_index = block.index("e.preventDefault();", yield_index)
        self.assertLess(yield_index, prevent_index)


class BookSwitchGuardTests(unittest.TestCase):
    """FINAL-6：请求期间切书后不得污染新书视图。"""

    def setUp(self):
        self.app = _read("app.js")

    def test_inline_switch_guards_against_book_switch(self):
        block = self.app.split('document.querySelectorAll("[data-switch]")', 1)[1]
        block = block.split("document.querySelectorAll(\".row\")", 1)[0]
        self.assertIn("const bookId = state.activeBookId;", block)
        self.assertIn("if (state.activeBookId !== bookId) return;", block)

    def test_bulk_patch_guards_against_book_switch(self):
        block = self.app.split("async function patchSelected(", 1)[1].split("}\n", 1)[0]
        self.assertIn("const bookId = state.activeBookId;", block)
        self.assertIn("if (state.activeBookId !== bookId) return;", block)

    def test_settings_save_repaints_entries_and_drawer(self):
        block = self.app.split('const res = await bridge.apiPost("settings/save", payload);', 1)[1]
        block = block.split("h.close();", 1)[0]
        self.assertIn("renderLibrary();", block)
        self.assertIn("renderEntries();", block)
        self.assertIn("renderDrawer();", block)

    def test_error_messages_are_specific(self):
        self.assertIn("toast.entryToggleFailed", self.app)
        self.assertIn("toast.settingsSaveFailed", self.app)
        self.assertIn("toast.scopeSaveFailed", self.app)


class I18nHardcodedToastTests(unittest.TestCase):
    """POLISH-1：app.js 里不能再出现硬编码中文 toast。"""

    def test_no_hardcoded_chinese_toast(self):
        app = _read("app.js")
        offenders = [
            line.strip()
            for line in app.split("\n")
            if "toast(`" in line and re.search(r"[\u4e00-\u9fff]", line)
        ]
        self.assertEqual(offenders, [], offenders)

    def test_new_keys_exist_in_both_languages(self):
        i18n = _read("i18n.js")
        for key in (
            "toast.booksDeleted", "toast.importFailed", "toast.imported",
            "toast.exportedOne", "toast.exportedMany", "toast.entriesDeleted",
            "toast.entryToggleFailed", "toast.settingsSaveFailed",
            "toast.scopeSaveFailed", "toast.bulkDoneWithMissing",
            "toast.scopeNeedsFullUmo", "entry.untitled",
        ):
            self.assertEqual(i18n.count(f'"{key}"'), 2, key)

    def test_every_key_used_by_app_exists_in_both_languages(self):
        import re as _re
        app = _read("app.js")
        i18n = _read("i18n.js")
        # 动态拼接的键（如 T("trigger." + value)）不参与静态校验
        used = {
            m.group(1) for m in _re.finditer(r'\bT\(\s*"([^"]+)"\s*[,)]', app)
        }
        missing = [key for key in sorted(used) if f'"{key}"' not in i18n]
        self.assertEqual(missing, [])
        asymmetric = [key for key in sorted(used) if i18n.count(f'"{key}"') != 2]
        self.assertEqual(asymmetric, [])


class UmoValidationTests(_ApiCase):
    """FINAL-2：三段均非空才允许写入会话注册表。"""

    def _save(self, umo):
        self.request({"umo": umo})
        return asyncio.run(self.plugin.api_target_save())

    def test_rejects_empty_segments(self):
        for bad in (
            ":GroupMessage:123456",
            "aiocqhttp::123456",
            "aiocqhttp:GroupMessage:",
            "   :GroupMessage:1",
            "GroupMessage:123456",
        ):
            with self.subTest(umo=bad):
                result = self._save(bad)
                self.assertEqual(result["status"], 400, result)
        self.assertEqual(self.store.list_targets(), [])

    def test_accepts_valid_umo(self):
        result = self._save("aiocqhttp:GroupMessage:123456")
        self.assertIn("target", result, result)
        self.assertEqual(result["target"]["kind"], "group")

    def test_kind_only_inspects_message_type_segment(self):
        self.assertEqual(self._save("qq:FriendMessage:group_1")["target"]["kind"], "private")
        self.assertEqual(self._save("mygroupbot:FriendMessage:1")["target"]["kind"], "private")


class NonObjectJsonBodyTests(_ApiCase):
    """POLISH-2：请求体为数组/字符串时返回 400 而不是 500。"""

    def test_list_payload_is_rejected(self):
        self.request([])
        result = asyncio.run(self.plugin.api_book_save())
        self.assertEqual(result["status"], 400)

    def test_string_payload_is_rejected(self):
        self.request("hello")
        result = asyncio.run(self.plugin.api_entry_delete())
        self.assertEqual(result["status"], 400)

    def test_every_json_post_endpoint_guards_dict(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        lines = source.split("\n")
        missing = []
        for index, line in enumerate(lines):
            if line.strip() != "payload = await request.json(default={})":
                continue
            following = lines[index + 1] + lines[index + 2]
            if "isinstance(payload, dict)" not in following:
                missing.append(index + 1)
        self.assertEqual(missing, [], f"缺少 JSON 对象校验的行号: {missing}")


class NewEntryUidEndToEndTests(_ApiCase):
    """POLISH-3：新建条目走 api_entry_save 后源数据必须带 uid 且可往返。"""

    def test_root_object_new_entry_persists_uid(self):
        book = self.store.add_book({
            "name": "root_obj",
            "format": "st_root_object",
            "source_document": {},
            "entries_key": "entries",
            "entries": [],
        })
        self.request({"book_id": book["id"], "uid": "", "entry": {"key": [], "content": ""}})
        result = asyncio.run(self.plugin.api_entry_save())
        self.assertTrue(result.get("saved"), result)

        saved_book = self.store.get_book(book["id"])
        stored = saved_book["entries"][0]["data"]
        self.assertIn("uid", stored)
        # 只写 uid：BUG-17 的「不灌默认值」必须保住
        self.assertEqual(set(stored), {"uid"})

        exported = build_export(saved_book)
        reparsed = parse_worldbook(
            json.dumps(exported).encode("utf-8"), "root_obj.json"
        )
        self.assertEqual([item["uid"] for item in reparsed["entries"]], ["1"])

    def test_array_book_new_entry_keeps_uid_on_round_trip(self):
        book = self.store.add_book({
            "name": "arr",
            "format": "st_entries_array",
            "source_document": {"name": "arr", "entries": [{"uid": 5, "key": ["A"], "content": "旧"}]},
            "entries_key": "entries",
            "entries": [{"uid": "5", "source_key": None,
                         "data": {"uid": 5, "key": ["A"], "content": "旧"}}],
        })
        self.request({"book_id": book["id"], "uid": "", "entry": {"key": ["B"], "content": "新"}})
        self.assertTrue(asyncio.run(self.plugin.api_entry_save()).get("saved"))

        saved_book = self.store.get_book(book["id"])
        new_uid = saved_book["entries"][1]["uid"]
        self.assertIn("uid", saved_book["entries"][1]["data"])

        reparsed = parse_worldbook(
            json.dumps(build_export(saved_book)).encode("utf-8"), "arr.json"
        )
        self.assertIn(new_uid, [item["uid"] for item in reparsed["entries"]])


if __name__ == "__main__":
    unittest.main()
