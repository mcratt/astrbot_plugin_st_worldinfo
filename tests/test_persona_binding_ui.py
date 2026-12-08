"""前端源码结构断言：人格绑定相关的三处关键实现。

前端没有 DOM 测试环境，只能锁源码结构。这些断言针对的是「改错一处就静默
失效」的位置 —— 例如匹配测试面板的四个消费方、人格缺失提示的两处渲染点。
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "views" / "worldinfo" / "app.js"
I18N_JS = ROOT / "views" / "worldinfo" / "i18n.js"
INDEX_HTML = ROOT / "views" / "worldinfo" / "index.html"
STYLE_CSS = ROOT / "views" / "worldinfo" / "style.css"

PERSONA_KEYS = [
    "lib.persona",
    "scope.personaMissing",
    "scope.titleChats",
    "scope.titlePersonas",
    "scope.personaUnselected",
    "scope.chatSection",
    "scope.personaSection",
    "scope.personaAll",
    "scope.personaSelected",
    "scope.filterPersonas",
    "scope.noPersonas",
    "scope.andHint",
    "matchTest.simPersona",
    "matchTest.simPersonaAny",
    "toast.personaEmptySelection",
]


def _block(source: str, start: str, end: str) -> str:
    """截取 ``start`` 之后、``end`` 之前的源码片段。"""
    head = source.index(start)
    tail = source.index(end, head)
    return source[head:tail]


class I18nCompletenessTests(unittest.TestCase):
    """`translate()` 缺词条时直接返回裸键名，所以必须中英成对。"""

    @classmethod
    def setUpClass(cls):
        cls.i18n = I18N_JS.read_text(encoding="utf-8")

    def test_all_persona_i18n_keys_exist_in_both_locales(self):
        for key in PERSONA_KEYS:
            with self.subTest(key=key):
                self.assertEqual(
                    self.i18n.count(f'"{key}"'), 2,
                    f'{key} 在两个语言里应各出现一次（缺失时界面会显示裸键名）',
                )

    def test_translate_falls_back_to_raw_key(self):
        """这条是上面那条断言存在的理由 —— 固定住 T() 的缺失行为。"""
        self.assertIn("if (text === undefined) return key;", self.i18n)

    def test_persona_badge_shows_names_not_count(self):
        """书库徽章要显示人格**名字**。

        只显示 `指定人格 · 1` 时用户看不出绑的是谁，也无法与抽屉里的
        `人格：大肥鱼` 对上号。中英文都以「人格」开头（英文 `Personas`），
        不再用 `指定人格 / Selected personas` 这种长前缀 —— 书库行宽很窄。
        """
        self.assertIn('"lib.persona": "人格 · {names}"', self.i18n)
        self.assertIn('"lib.persona": "Personas · {names}"', self.i18n)
        # 占位符必须是 {names} 而不是 {count}
        self.assertNotIn('"lib.persona": "人格 · {count}"', self.i18n)
        self.assertNotIn('"lib.persona": "Personas · {count}"', self.i18n)


class ScopeLabelTests(unittest.TestCase):
    """三个标签函数 + fallback 口径。"""

    @classmethod
    def setUpClass(cls):
        cls.js = APP_JS.read_text(encoding="utf-8")

    def test_scope_text_shows_both_dimensions(self):
        """两个维度都要显式展示，不能只显示人格那一半。

        「全局 + 指定人格」必须同时带上会话与人格两段；只渲染人格
        会让用户看不出会话维度到底是全局还是指定会话。
        """
        block = _block(self.js, "function scopeText(", "function bookScopeText(")
        self.assertIn('T("lib.persona"', block)
        # 分面数组 + join，而不是四种组合各写一个 return
        self.assertIn("parts.push", block)
        self.assertIn('parts.join(" · ")', block)
        # 会话分面在人格之前入组，保证渲染顺序是「会话 · 人格」
        self.assertLess(block.index("lib.selected"), block.index('T("lib.persona"'))
        # 会话维度必须给名字，不能退化成数量（否则与人格那一维不对称）
        self.assertIn("chatBadgeLabels(", block)
        self.assertNotIn("count:", block, "会话维度不能再只给数量")

    def test_scope_title_shows_chat_facet_when_persona_selected(self):
        """启用人格维度后，会话维度即使是「全局」也要写出来。"""
        block = _block(self.js, "function scopeTitle(scope)", "function toast(message)")
        self.assertIn('T("lib.global")', block)
        self.assertIn("scope.titleChats", block)
        self.assertIn("scope.titlePersonas", block)

    def test_group_following_book_keeps_scope_detail_in_tooltip(self):
        """分组下的书只显示「跟随分组」四个字，但具体范围（含人格）不能丢。

        原来这条断言比的是「先算 scopeText 再套 followGroup」的**语句顺序**，
        代码一改结构就红。真正要守的是两件事：
        ① 徽章文本用短词条（不重复分组行已经列出的范围）；
        ② tooltip 里仍是 `scopeText(...)` 的结果，两个维度都在。
        """
        block = _block(self.js, "function bookScopeText(", "function scopeTitle(")
        self.assertIn('T("lib.followGroupPlain")', block)
        self.assertIn('T("lib.followGroup", { scope: scopeText(scope, true) })', block)

    def test_scope_title_uses_dedicated_persona_unselected(self):
        """人格栏为空时不能借用 `scope.unselected`（那是「指定会话（未选择）」）。"""
        block = _block(self.js, "function scopeTitle(", "function toast(")
        # 只锁 personaPart 的构造：chatNames() 里合法地用到 lib.nonePicked，
        # 整段搜索会误判。
        start = block.index("const personaPart")
        end = block.index("return `", start)
        persona_part = block[start:end]
        self.assertIn('"scope.personaUnselected"', persona_part)
        self.assertNotIn('"scope.unselected"', persona_part)
        self.assertNotIn('"lib.nonePicked"', persona_part)

    def test_scope_title_shows_missing_persona(self):
        block = _block(self.js, "function scopeTitle(", "function toast(")
        self.assertIn("personaBadgeLabels", block)

    def test_own_scope_of_fallback_has_persona_fields(self):
        """两处 fallback 必须同口径，否则抽屉与弹窗算出的默认值不一致。

        断言 `return` 行本身（而不是子串）：注释里也提到了 `scopeDefault()`，
        只查子串会被注释干扰。
        """
        import re as _re

        block = _block(self.js, "function ownScopeOf(book)", "function syncLocalBookScope(book)")
        line = _re.search(r"^\s*return .*;$|^\s*return .*$", block, _re.M)
        self.assertIsNotNone(line)
        self.assertIn("scopeDefault()", line.group(0))
        default_block = _block(self.js, "function scopeDefault()", "async function refreshPersonas()")
        self.assertIn('persona_mode: "all"', default_block)
        self.assertIn("persona_ids: []", default_block)

    def test_scope_default_helper_used(self):
        self.assertIn("function scopeDefault()", self.js)
        self.assertIn("persona_mode: \"all\"", self.js)

    def test_persona_display_label_respects_availability(self):
        block = _block(self.js, "function personaDisplayLabel(", "function chatBadgeLabels(")
        # 宿主没有 persona_manager 时不能误报「已不存在」
        self.assertIn("state.personasAvailable", block)
        self.assertIn('T("scope.personaMissing"', block)


class ScopeModalTests(unittest.TestCase):
    """`openScope()` 的布局重构。"""

    @classmethod
    def setUpClass(cls):
        cls.js = APP_JS.read_text(encoding="utf-8")
        cls.block = _block(cls.js, "async function openScope(kind, id)", "function openGroupMenu(groupId)")

    def test_opens_with_fresh_personas(self):
        """每次打开都重拉人格列表，否则新建的人格会被误标为已不存在。"""
        self.assertIn("await refreshPersonas()", self.block)

    def test_inherit_is_a_checkbox_not_a_radio(self):
        """分组「继承」是维度之上的语义，不能与会话模式并列成第三个 radio。"""
        self.assertIn('id="scopeInherit"', self.block)
        self.assertIn('type="checkbox" id="scopeInherit"', self.block)
        self.assertNotIn('name="scopeMode"', self.block)

    def test_two_dimension_radio_groups(self):
        for name in ("chatMode", "personaMode"):
            with self.subTest(name=name):
                self.assertIn(f'name="{name}"', self.block)

    def test_sync_mode_handles_both_panes(self):
        sync = _block(self.block, "const syncMode = () =>", "const inheritBox")
        for pane in ("scopeSelectedPane", "scopePersonaPane"):
            with self.subTest(pane=pane):
                self.assertIn(pane, sync)
        # 两栏的 hidden 取值必须真的依赖各自的模式，而不是写成恒 false
        self.assertRegex(
            sync,
            r'chatPane\.hidden\s*=\s*disabledAll\s*\|\|\s*chatMode\s*!==\s*"selected"',
        )
        self.assertRegex(
            sync,
            r'personaPane\.hidden\s*=\s*disabledAll\s*\|\|\s*personaMode\s*!==\s*"selected"',
        )
        # 继承勾选后两组 radio 都要禁用
        self.assertIn("#scopeChatModes input", sync)
        self.assertIn("#scopePersonaModes input", sync)

    def test_save_builds_two_dimension_scope(self):
        save = self.block[self.block.index('$("#modal [data-act=save]").onclick'):]
        self.assertIn("persona_mode:", save)
        self.assertIn("persona_ids:", save)
        # 继承时发 null（不是 ""）
        self.assertIn("const scope = inherit ? null :", save)

    def test_save_validates_both_dimensions(self):
        save = self.block[self.block.index('$("#modal [data-act=save]").onclick'):]
        self.assertIn('T("toast.scopeEmptySelection")', save)
        self.assertIn('T("toast.personaEmptySelection")', save)

    def test_missing_persona_is_pinned_with_warning(self):
        rows = _block(self.block, "const personaRows =", "const render =")
        self.assertIn("scope-persona-missing", rows)
        self.assertIn("personaDisplayLabel(pid)", rows)

    def test_and_hint_rendered(self):
        self.assertIn('T("scope.andHint")', self.block)


class MatchTestPersonaFilterTests(unittest.TestCase):
    """匹配测试面板的 4 处联动。"""

    @classmethod
    def setUpClass(cls):
        cls.js = APP_JS.read_text(encoding="utf-8")
        cls.scope = _block(cls.js, "function mtBookIdsInScope()", "function renderMtTree()")

    def test_persona_helper_exists(self):
        self.assertIn("function mtPersonaMatches(book)", self.js)

    def test_filter_covers_all_scope_modes(self):
        """三个分支都要过滤，否则「选了人格还是测全部」。"""
        self.assertIn('matchTest.scopeMode === "all"', self.scope)
        self.assertIn('matchTest.scopeMode === "current"', self.scope)
        # 过滤只能出现一次（作用在汇总后的 ids 上），不能只挂在某一个分支里
        self.assertEqual(self.scope.count("mtPersonaMatches"), 1)
        self.assertIn("return ids.filter((id) => mtPersonaMatches(byId.get(id)))", self.scope)

    def test_book_tree_hides_non_matching_books(self):
        """分组级判断必须全部走 mtGroupMembers()，不能各写一遍过滤。

        只给逐行渲染加过滤是不够的：分组计数、三态复选框、点分组全选若仍
        遍历全部成员，用户勾一下分组就会把当前人格下看不见的书塞进请求
        （P1-3）。所以这里断言的是「renderMtTree 里所有成员遍历都经过
        mtGroupMembers」，而不是简单地数 mtPersonaMatches 出现次数。
        """
        tree = _block(self.js, "function renderMtTree()", "function renderMtOverrides()")
        # 逐行渲染仍然直接判一次（row 里提前 return）
        self.assertIn("mtPersonaMatches(book)", tree)
        # 分组 / 顶层 / 三态三处都必须走统一辅助函数
        self.assertGreaterEqual(
            tree.count("mtGroupMembers("), 3,
            "分组成员遍历必须统一走 mtGroupMembers()（分组循环 / 顶层 / 三态）",
        )
        # 不允许再出现裸的「按 group_id 过滤 state.books」
        self.assertNotIn("state.books.filter((book) => book.group_id ===", tree)

    def test_group_checkbox_uses_persona_filtered_members(self):
        """点分组复选框也只能增删当前人格可见的书（P1-3）。"""
        self.assertIn("function mtGroupMembers(groupId)", self.js)
        helper = _block(self.js, "function mtGroupMembers(groupId)", "function mtBookIdsInScope()")
        self.assertIn("filter(mtPersonaMatches)", helper)
        # change 处理器同样走这个辅助函数
        handler = _block(self.js, '$("#mtTree").addEventListener("change"', "renderMtTree();")
        self.assertIn("mtGroupMembers(groupId)", handler)
        self.assertNotIn("state.books.filter((book) => book.group_id ===", handler)

    def test_dropdown_rendered_with_current_value(self):
        controls = _block(self.js, "function renderMatchTestControls()", "function mtChips(")
        self.assertIn('$("#mtSimPersona")', controls)
        self.assertIn('T("matchTest.simPersonaAny")', controls)
        # 主赋值必须回显当前选择（`|| ""` 形式）。函数里还有一处「缺失人格补
        # 占位项」的赋值，只查子串会被它干扰，因此用正则锁定 `|| ""` 那一行。
        self.assertRegex(
            controls,
            r'simSel\.value\s*=\s*matchTest\.simPersona\s*\|\|\s*""',
        )

    def test_dropdown_change_recomputes_controls(self):
        """onchange 只改 state 会留下「按钮仍可点 / 计数还是旧值」的假状态。"""
        match = re.search(
            r'\$\("#mtSimPersona"\)\.addEventListener\("change".*?\}\);', self.js, re.S
        )
        self.assertIsNotNone(match)
        self.assertIn("renderMatchTestControls()", match.group(0))

    def test_state_field_exists(self):
        self.assertIn("simPersona: null", self.js)

    def test_empty_result_blocks_run(self):
        """筛选后为空时按钮必须禁用，避免后端 400「至少选择一本世界书」。"""
        blocked = _block(self.js, "function mtRunBlocked()", "function renderMatchTestControls()")
        self.assertIn("mtBookIdsInScope().length === 0", blocked)

    def test_panel_refreshes_personas_on_open(self):
        opener = _block(self.js, "async function openMatchTest()", "function closeMatchTest()")
        self.assertIn("await refreshPersonas()", opener)


class HtmlAndStyleTests(unittest.TestCase):
    """新增控件与样式必须落地（否则 JS 拿到 null 会静默失效）。"""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.css = STYLE_CSS.read_text(encoding="utf-8")

    def test_match_test_has_persona_select(self):
        self.assertIn('id="mtSimPersona"', self.html)
        self.assertIn('data-i18n="matchTest.simPersona"', self.html)

    def test_scope_modal_styles_present(self):
        for cls_name in (".scope-section", ".scope-radios", ".scope-inherit", ".scope-and-hint"):
            with self.subTest(cls_name=cls_name):
                self.assertIn(cls_name, self.css)

    def test_persona_pane_hidden_rule(self):
        """`#scopePersonaPane[hidden]` 必须显式 display:none，否则切模式收不起来。"""
        self.assertIn("#scopePersonaPane[hidden]", self.css)

    def test_badge_truncates_instead_of_wrapping(self):
        """书库徽章变长后必须省略，不能把「N 条」挤到下一行。

        `.book-sub` 是 `flex-wrap: wrap`，徽章不限宽时会被整个换到第二行，
        行高从 19px 涨到 36px。`.book-sub .badge` 因此要：
          * `flex: 0 1 auto` + `min-width: 0` —— 允许在 flex 里收缩；
          * `max-width: calc(100% - Npx)` —— 给左侧「N 条」留位置。
        配合 `.badge` 自身的 `overflow:hidden` / `text-overflow:ellipsis`
        才会显示省略号。
        """
        rule = re.search(r"\.book-sub \.badge\{([^}]*)\}", self.css)
        self.assertIsNotNone(rule, "缺少 `.book-sub .badge` 限宽规则")
        body = rule.group(1)
        self.assertIn("flex:0 1 auto", body)
        self.assertIn("min-width:0", body)
        self.assertRegex(body, r"max-width:calc\(100% - \d+px\)")

    def test_badge_has_ellipsis_properties(self):
        rule = re.search(r"\n\s*\.badge\{([^}]*)\}", self.css)
        self.assertIsNotNone(rule)
        body = rule.group(1)
        for prop in ("overflow:hidden", "text-overflow:ellipsis", "white-space:nowrap"):
            with self.subTest(prop=prop):
                self.assertIn(prop, body)

    def test_match_test_sim_persona_style(self):
        self.assertIn(".mt-sim-persona", self.css)


if __name__ == "__main__":
    unittest.main()
