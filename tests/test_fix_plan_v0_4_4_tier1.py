"""``fix_plan_v0_4_4.md`` 第一梯队（7 项）的回归测试。

对应项：F-1 / F-2 / F-3 / F-7 / F-8 / F-12 / F-21。

每一条都用「先回退修复、确认变红」做过变异验证（见
``dev/docs/IMPLEMENTATION-2026-11-24-fix-plan-v0_4_4-tier1.md`` §变异验证）。
"""
from __future__ import annotations

import io
import json
import re
import unittest
from pathlib import Path

from core.matcher import scan_worldbooks

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "views" / "worldinfo" / "app.js"
STYLE_CSS = ROOT / "views" / "worldinfo" / "style.css"
I18N_JS = ROOT / "views" / "worldinfo" / "i18n.js"
README = ROOT / "README.md"


def _block(src: str, start: str, end: str) -> str:
    index = src.index(start)
    stop = src.index(end, index + len(start))
    return src[index:stop]


def _rule(css: str, selector: str) -> str:
    """取出一条 CSS 规则的声明体（只匹配行首的精确选择器）。"""
    match = re.search(
        r"^\s*" + re.escape(selector) + r"\{([^}]*)\}", css, re.MULTILINE
    )
    return match.group(1) if match else ""


# ---------------------------------------------------------------------------
# F-1 · 弹窗在矮视口里必须可滚、保存按钮可达
# ---------------------------------------------------------------------------


class ModalScrollTests(unittest.TestCase):
    """.modal 原先只有 overflow:hidden —— 内容 789px 而 iframe 可用高 712px 时
    上下各溢出 39px，且 scrollHeight == clientHeight 意味着**根本不能滚**，
    「保存」按钮落在视口外。"""

    @classmethod
    def setUpClass(cls):
        cls.css = STYLE_CSS.read_text(encoding="utf-8")
        cls.js = APP_JS.read_text(encoding="utf-8")

    def test_modal_has_bounded_height_and_column_flex(self):
        body = _rule(self.css, ".modal")
        self.assertIn("max-height:90vh", body.replace(" ", ""))
        self.assertIn("flex-direction:column", body.replace(" ", ""))
        self.assertIn("display:flex", body.replace(" ", ""))

    def test_modal_body_is_the_scroll_container(self):
        body = _rule(self.css, ".modal-body").replace(" ", "")
        self.assertIn("overflow-y:auto", body)
        # min-height:0 是 flex 子项能真正滚起来的必要条件
        self.assertIn("min-height:0", body)

    def test_header_and_footer_do_not_shrink(self):
        body = self.css.replace(" ", "")
        self.assertIn(".modal>h3,.modal>p,.modal>.modal-foot{flex:00auto}", body)

    def test_both_tall_modals_wrap_their_body(self):
        self.assertEqual(self.js.count('class="modal-body"'), 2)
        scope = _block(self.js, "async function openScope", "function openGroupMenu")
        self.assertIn('class="modal-body"', scope)
        settings = _block(self.js, "function openSettings()", '$("#settingsBtn").onclick')
        self.assertIn('class="modal-body"', settings)

    def test_body_closes_before_the_footer(self):
        """包裹顺序必须是 body(…)</div><div class=modal-foot>。"""
        lines = self.js.splitlines()
        footers = [i for i, l in enumerate(lines) if 'class="modal-foot"' in l]
        wrapped = 0
        for idx in footers:
            if "</div>" in lines[idx - 1] and "modal-body" in "\n".join(
                lines[max(0, idx - 120): idx]
            ):
                wrapped += 1
        # 设置 + 范围两处是新增包裹；其余弹窗（确认 / 输入 / 分组菜单）本来就短
        self.assertGreaterEqual(wrapped, 2)


# ---------------------------------------------------------------------------
# F-2 · 抽屉改动不能被全屏编辑静默覆盖
# ---------------------------------------------------------------------------


class DrawerEditorHandoffTests(unittest.TestCase):
    """F-2：读 ``state.entries`` 快照去开编辑器 / 复制的入口，都必须先等抽屉落盘。

    0.4.4 只修了 ``#drawerEdit`` 一个入口，条目表的行尾铅笔与两个「复制」照旧读旧快照，
    等于没修完。现在统一收口到 ``runAfterDrawerSave()``，本类同时锁「包装本身正确」与
    「四个入口都用了包装」。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = APP_JS.read_text(encoding="utf-8")
        cls.wrapper = _block(
            cls.js, "async function runAfterDrawerSave", "function savePatch("
        )

    def test_editor_waits_for_the_drawer_save_queue(self):
        self.assertIn("await drawerSaveChain", self.wrapper)
        # 必须是 async，否则 await 会直接是语法错
        self.assertIn("async function runAfterDrawerSave", self.wrapper)

    def test_editor_handoff_guards_against_book_switch(self):
        """等队列期间用户可能切书：不能再把旧书的 uid 开进新书编辑器。"""
        self.assertIn("const bookId = state.activeBookId", self.wrapper)
        self.assertIn("state.activeBookId !== bookId", self.wrapper)
        self.assertIn("fn()", self.wrapper)

    def test_button_is_released_even_if_the_queue_rejects(self):
        self.assertIn("finally", self.wrapper)
        self.assertIn("btn.disabled = false", self.wrapper)

    def test_all_four_entry_points_use_the_wrapper(self):
        """抽屉编辑 / 抽屉复制 / 行尾编辑 / 行尾复制 四条路径必须都走包装。"""
        # 抽屉两个
        self.assertIn(
            '$("#drawerEdit").onclick = (ev) =>\n      runAfterDrawerSave(', self.js
        )
        self.assertIn(
            '$("#drawerCopy").onclick = (ev) =>\n      runAfterDrawerSave(', self.js
        )
        # 条目表行尾两个（在 [data-act] 分支里）
        act = _block(self.js, 'document.querySelectorAll("[data-act]")', "document.querySelectorAll(\"[data-entry-check]\")")
        self.assertIn('if (act === "copy") runAfterDrawerSave(', act)
        self.assertIn('else if (act === "edit") runAfterDrawerSave(', act)
        # 删除必须**不**走包装：它自带确认框，队列里的保存后到会把已删条目重新添回去
        self.assertIn('if (act === "del") deleteEntry(uid);', act)
        self.assertNotIn('runAfterDrawerSave(btn, () => deleteEntry', act)

    def test_drawer_save_queue_still_exists(self):
        """F-2 的前提：抽屉保存确实是串行队列（否则 await 毫无意义）。"""
        self.assertIn("let drawerSaveChain = Promise.resolve();", self.js)
        self.assertIn("drawerSaveChain = drawerSaveChain.then(", self.js)


# ---------------------------------------------------------------------------
# F-3 · 已绑定但不在候选列表的 UMO 必须可见、可取消
# ---------------------------------------------------------------------------


class ScopeMissingTargetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = APP_JS.read_text(encoding="utf-8")
        cls.i18n = I18N_JS.read_text(encoding="utf-8")

    def test_missing_targets_are_snapshotted(self):
        block = _block(self.js, "async function openScope", "const personaRows")
        self.assertIn("const targetKnown = new Set", block)
        self.assertIn("const initialMissingTargets = [...selected].filter(", block)
        self.assertIn("!targetKnown.has(u)", block)

    def test_missing_targets_are_rendered_as_rows(self):
        block = _block(self.js, "async function openScope", "const personaRows")
        # 占位行必须在已知列表**之前**渲染（与人格维度一致）
        self.assertIn("for (const umo of missing)", block)
        self.assertLess(
            block.index("for (const umo of missing)"),
            block.index("for (const t of list)"),
        )
        # 必须可勾选（否则取消不掉），且沿用已有的「缺失」标红样式
        self.assertIn('data-umo="${esc(umo)}"', block)
        self.assertIn("scope-persona-missing", block)

    def test_missing_targets_are_searchable(self):
        block = _block(self.js, "async function openScope", "const personaRows")
        self.assertIn("const missing = initialMissingTargets.filter(", block)
        self.assertIn("u.toLowerCase().includes(q)", block)

    def test_missing_rows_disappear_once_the_umo_is_back_in_targets(self):
        """已手动加回 ``state.targets`` 的 UMO 不能再渲染红色占位行。

        否则同一条 UMO 会同时出现在「缺失快照行」与「正常候选行」两处：
        两条 ``data-umo`` 相同的 checkbox，取消勾选一条时另一条视觉上仍勾着。
        """
        block = _block(self.js, "async function openScope", "const personaRows")
        self.assertIn("const liveUmos = new Set(", block)
        self.assertIn("!liveUmos.has(u) &&", block)
        # 占位行仍以快照为源（不能用实时 selected 推导，见 P2-11）
        self.assertIn("initialMissingTargets.filter(", block)

    def test_i18n_key_exists_in_both_locales(self):
        zh, en = self.i18n.split("\n    en: {", 1)
        self.assertIn('"scope.targetMissing":', zh)
        self.assertIn('"scope.targetMissing":', en)


# ---------------------------------------------------------------------------
# F-7 · 分组菜单按钮不能被长人格名挤出去
# ---------------------------------------------------------------------------


class GroupMetaWidthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.css = STYLE_CSS.read_text(encoding="utf-8")
        cls.js = APP_JS.read_text(encoding="utf-8")

    def test_group_meta_can_shrink(self):
        body = _rule(self.css, ".group-meta").replace(" ", "")
        self.assertIn("min-width:0", body)
        self.assertIn("max-width:65%", body)

    def test_menu_button_never_shrinks(self):
        body = _rule(self.css, ".group-meta .icon-btn").replace(" ", "")
        self.assertIn("flex:00auto", body)

    def test_badge_carries_full_scope_in_tooltip(self):
        """徽章只列前两个名字（超出用省略号），完整范围必须还能在 tooltip 看到。"""
        self.assertIn("const gScopeLabel = g.scope ? scopeText(g.scope)", self.js)
        # 省略号模式：完整名单不能直接当徽章文本
        self.assertIn("const gScopeFull = g.scope ? scopeText(g.scope, true)", self.js)
        self.assertIn('title="${esc(gScopeFull)}"', self.js)


# ---------------------------------------------------------------------------
# F-8 · excludeRecursion 死条目不能抢走延迟层级
# ---------------------------------------------------------------------------


class PendingDelayLevelsTests(unittest.TestCase):
    """死条目（``excludeRecursion=True``）永远不可能被递归触发，但它声明的
    ``delayUntilRecursion`` 会占掉一个 pending level，导致活条目少扫一轮、漏激活。"""

    def test_dead_entry_does_not_consume_a_delay_level(self):
        books = [{"id": "b1", "name": "B1", "entries": [
            {"uid": "0", "data": {"key": ["hello"], "content": "trigger"}},
            {"uid": "dead", "data": {
                "key": ["trigger"], "content": "x",
                "excludeRecursion": True, "delayUntilRecursion": 1,
            }},
            {"uid": "2", "data": {
                "key": ["trigger"], "content": "alive", "delayUntilRecursion": 2,
            }},
        ]}]
        result = scan_worldbooks(
            books, "hello", recursive=True, max_recursion_steps=2,
            delay_scan_policy="safe",
        )
        activated = [item["uid"] for item in result["activated"]]
        self.assertIn("2", activated, f"活条目被死条目抢走延迟层级而未激活: {activated}")

    def test_alive_delayed_entry_still_works_without_dead_sibling(self):
        """对照组：没有死条目时行为不变（确认修复没有削弱正常延迟）。"""
        books = [{"id": "b1", "name": "B1", "entries": [
            {"uid": "0", "data": {"key": ["hello"], "content": "trigger"}},
            {"uid": "2", "data": {
                "key": ["trigger"], "content": "alive", "delayUntilRecursion": 2,
            }},
        ]}]
        result = scan_worldbooks(
            books, "hello", recursive=True, max_recursion_steps=2,
            delay_scan_policy="safe",
        )
        self.assertIn("2", [item["uid"] for item in result["activated"]])

    def test_source_guards_exclude_recursion(self):
        src = (ROOT / "core" / "matcher.py").read_text(encoding="utf-8")
        block = _block(src, "pending_delay_levels = sorted({", "- {0})")
        self.assertIn('not candidate["entry"].get("excludeRecursion")', block)


# ---------------------------------------------------------------------------
# F-12 · 搜索命中不能被折叠藏起来
# ---------------------------------------------------------------------------


class SearchIgnoresCollapseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = APP_JS.read_text(encoding="utf-8")

    def test_search_ignores_collapsed_state(self):
        block = _block(self.js, "function filteredLibRows()", "function filterGroups()")
        self.assertIn("if (!q && state.collapsedGroups.has(g.id)) continue;", block)
        # 不能再是无条件跳过
        self.assertNotIn("\n      if (state.collapsedGroups.has(g.id)) continue;", block)

    def test_plain_tree_still_respects_collapse(self):
        """无搜索词时折叠必须照常生效（libRows 不受影响）。"""
        block = _block(self.js, "function libRows()", "function paginateLibRows")
        self.assertIn("if (state.collapsedGroups.has(g.id)) continue;", block)
        self.assertNotIn("!q &&", block)


# ---------------------------------------------------------------------------
# F-21 · README 的 32K 预算档位必须与其余三处一致
# ---------------------------------------------------------------------------


class BudgetTierConsistencyTests(unittest.TestCase):
    """README 写「32k 模型建议 12000~16000」，而 i18n / schema / COMPATIBILITY
    三处都写 8000~12000 —— 3 比 1，README 是孤例。"""

    def test_readme_matches_the_other_three_sources(self):
        readme = README.read_text(encoding="utf-8")
        self.assertIn("32k 模型建议 8000~12000", readme)
        self.assertNotIn("32k 模型建议 12000~16000", readme)

    def test_all_sources_agree_on_the_32k_tier(self):
        i18n = I18N_JS.read_text(encoding="utf-8")
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        compat = (ROOT / "dev" / "docs" / "COMPATIBILITY.md").read_text(encoding="utf-8")
        expected = "8000~12000"
        self.assertIn(expected, i18n)
        # AstrBot 把 description（加粗标题）与 hint（下方说明）分开，
        # 档位表在 hint 里，所以要看并集。
        entry = schema["budget_chars"]
        copy_text = f"{entry.get('description', '')}\n{entry.get('hint', '')}"
        self.assertIn(expected, copy_text)
        self.assertIn(expected, compat)
        self.assertIn(expected, README.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
