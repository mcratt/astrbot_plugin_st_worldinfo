from __future__ import annotations

import json
import unittest
from pathlib import Path

import struct

ROOT = Path(__file__).resolve().parents[1]


def _fn_block(source: str, name: str) -> str:
    """按函数名抠出整段，不依赖参数列表 —— 签名变了断言不该跟着断。"""
    lines = source.splitlines()
    start = None
    for i, line in enumerate(lines):
        if f"function {name}(" in line:
            start = i
            break
    if start is None:
        raise AssertionError(f"找不到 function {name}")
    indent = len(lines[start]) - len(lines[start].lstrip())
    for n in range(start + 1, len(lines)):
        if lines[n].strip() == "}" and (len(lines[n]) - len(lines[n].lstrip())) == indent:
            return "\n".join(lines[start : n + 1])
    raise AssertionError(f"function {name} 没有找到配对的 }}")



def _extract_close_body(source: str) -> str | None:
    """从 ``handle = { close() { ... } }`` 里取出 close 的函数体。

    缩进感知的简易扫描：从 ``close() {`` 起按花括号配对，取到匹配的 ``}``。
    close() 里的语句数量会随需求变化（0.4.9 加了令牌比对，0.6.0 加了停轮询），
    测试关心的是「它做了什么」，不是「它写成几行」。
    """
    start = source.find("close() {")
    if start < 0:
        return None
    index = source.find("{", start)
    if index < 0:
        return None
    depth = 0
    for cursor in range(index, len(source)):
        char = source[cursor]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start : cursor + 1]
    return None

class UIAssetTests(unittest.TestCase):
    def test_plugin_logo_is_square_256_png(self):
        logo = ROOT / "logo.png"
        self.assertTrue(logo.is_file())
        data = logo.read_bytes()
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", data[16:24]), (256, 256))

    def test_only_worldinfo_view_is_shipped(self):
        """插件只暴露一个 Plugin View，入口名即目录名 worldinfo。"""
        self.assertTrue((ROOT / "views/worldinfo/index.html").is_file())
        self.assertFalse((ROOT / "views/atlas").exists())
        i18n = json.loads((ROOT / ".astrbot-plugin/i18n/zh-CN.json").read_text(encoding="utf-8"))
        self.assertEqual(list(i18n.get("views", {})), ["worldinfo"])

    def test_webui_batches_entry_operations_and_lazy_loads_pages(self):
        """批量操作必须一次请求；保存单条不得重新拉整本。"""
        app = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        # 20/21/22/23. 批量启用 / 禁用 / 删除都走批量接口，不再逐条请求
        self.assertIn('apiPost("entries/bulk"', app)
        self.assertIn('apiPost("entries/bulk_delete"', app)
        for handler in ("#multiEnable", "#multiDisable", "#multiDelete"):
            self.assertIn(handler, app)
        # 整块从 patchSelected 起算：批量启停走它、批量删除独立成 onOk，
        # 两者共用同一个 bulkBusy 锁，必须一起看才是完整的「批量区」。
        multi_block = app.split("async function patchSelected", 1)[1].split('$("#newEntryBtn")', 1)[0]
        # 批量操作不能拆成逐条请求。旧写法用「块里不能出现 for (const uid」当代理特征，
        # 但「按本次 uids 清勾选」本身就要遍历 —— 代理不准，会把正常代码判成违规。
        # 直接数请求次数：本块只允许 "entries/bulk" 与 "entries/bulk_delete" 两处。
        self.assertEqual(
            multi_block.count("apiPost("),
            2,
            "批量区只应有两次请求；多出来就是退回了逐条",
        )
        self.assertNotIn('apiPost("entry/', multi_block, "不允许出现单条写入接口")
        self.assertNotIn('apiPost("entry/delete"', multi_block)
        # 20. postEntry 不再无条件 reloadBook
        post_entry = app.split("async function postEntry(", 1)[1].split("function applyLocalEntry(", 1)[0]
        self.assertNotIn("reloadBook()", post_entry)
        self.assertIn("applyLocalEntry", post_entry)
        # 分页与补齐
        self.assertIn('apiGet("book/entries"', app)
        self.assertIn("loadRemainingPages", app)
        self.assertIn("loadToken", app)
        self.assertIn("REVISION_CONFLICT", app)
        # 补齐进度：位于词条翻页栏左侧，只有一个进度条 + 已加载/总数
        self.assertIn('id="loadBar"', html)
        self.assertIn('id="loadRetry"', html)
        self.assertIn("renderLoadingBanner", app)
        pager_html = html.split('<div class="pager">', 1)[1]
        self.assertGreater(pager_html.index('id="loadBar"'), pager_html.index('id="pageInfo"'))
        self.assertLess(pager_html.index('id="loadBar"'), pager_html.index('id="pageFirst"'))
        # 简化版：进度条填充元素 + 计数文本，不再是整行提示条
        self.assertIn('id="loadFill"', html)
        self.assertIn('class="load-track"', html)
        self.assertNotIn('class="load-bar"', html)
        self.assertIn('fill.style.width', app)
        self.assertIn('`${loaded} / ${total}`', app)
        # 改变分页结构的按钮在补齐期间必须置灰
        self.assertIn('deleteBtn.disabled = state.entrySelected.size === 0 || !!state.loading', app)
        self.assertIn("newEntryBtn.disabled = !state.book || !!state.loading", app)

    def test_library_has_select_all_for_current_page(self):
        """书库多选必须提供「全选本页」，且只覆盖当前页。"""
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        css = (ROOT / "views/worldinfo/style.css").read_text(encoding="utf-8")
        self.assertIn('id="libCheckAll"', html)
        self.assertIn('id="libCheckAllWrap"', html)
        # 全选框在搜索框左侧，且不带边框（只是裸勾选框）
        self.assertLess(html.index('id="libCheckAllWrap"'), html.index('id="libSearch"'))
        check_all_rule = css.split(".lib-check-all{", 1)[1].split("}", 1)[0]
        self.assertNotIn("border", check_all_rule)
        self.assertNotIn("background", check_all_rule)
        # 全选作用在 state.visibleBooks（当前页），不是全部书
        self.assertIn('const visible = state.visibleBooks || [];', js)
        self.assertIn('visible.forEach((id) => state.libSelected.add(id))', js)
        self.assertIn("function syncLibCheckAll()", js)
        # 非多选模式隐藏
        self.assertIn("wrap.hidden = !state.libMulti || visible.length === 0;", js)
        # 部分选中时半选
        self.assertIn("box.indeterminate", js)

    def test_language_and_theme_follow_the_host(self):
        """语言与明暗不再由插件自己记，一律跟随 AstrBot 宿主。

        插件视图跑在 sandbox iframe 里（不透明源），`localStorage` 会抛
        `SecurityError`，所以自己存偏好必然失效；改用 bridge 的
        `getContext()` / `onContext()` 读取宿主的 locale 与 isDark。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        css = (ROOT / "views/worldinfo/style.css").read_text(encoding="utf-8")
        # 只检查代码：注释里会解释「为什么不能用 localStorage」。
        code = "\n".join(line.split("//", 1)[0] for line in js.splitlines())

        # 宿主上下文读取与订阅
        self.assertIn("function applyHostContext(", js)
        self.assertIn("bridge.getContext()", js)
        self.assertIn("bridge.onContext(", js)
        self.assertIn("ctx.isDark", js)
        self.assertIn("ctx.locale", js)

        # 不再保留任何本地存储
        for banned in ("localStorage", "sessionStorage", "readStored", "writeStored",
                       "THEME_STORAGE_KEY", "LANG_STORAGE_KEY"):
            self.assertNotIn(banned, code, f"{banned} 必须移除")

        # 不再有三态主题，也没有切换按钮
        self.assertNotIn("sepia", code)
        self.assertNotIn("sepia", css)
        self.assertNotIn("paper-texture", css)
        self.assertNotIn('id="langBtn"', html)
        self.assertNotIn('id="themeBtn"', html)
        self.assertNotIn("renderLangBtn", js)
        # 三态主题的图标集合已删除（注意 FOLLOW_THEME_ICONS 是新加的，不算）
        self.assertNotIn("const THEME_ICONS", js)

        # 改为不可点击的跟随标识
        self.assertIn('id="followBadge"', html)
        self.assertIn('class="follow-badge"', html)
        self.assertIn("function renderFollowBadge(", js)
        badge_tag = html.split('id="followBadge"', 1)[0].rsplit("<", 1)[1]
        self.assertNotIn("button", badge_tag, "徽标不能是按钮")
        rule = css.split(".follow-badge{", 1)[1].split("}", 1)[0]
        self.assertIn("cursor:default", rule)
        self.assertNotIn("cursor:pointer", rule)
        # 纯图标展示，不套边框 / 底色，避免看起来像可点的按钮
        self.assertNotIn("border", rule)
        self.assertNotIn("background", rule)
        # 纯图标：地球（右下角 A = Auto，表示跟随宿主）+ 太阳 / 月亮，无文字
        self.assertIn("FOLLOW_LANG_ICON", js)
        self.assertIn("FOLLOW_THEME_ICONS", js)
        self.assertIn("data-follow-lang", js)
        self.assertIn("data-follow-theme", js)
        self.assertIn("FOLLOW_THEME_ICONS[themeKey]", js)
        # 徽标内不放文字节点，具体值只在 tooltip 里。
        # 只查 renderFollowBadge() 本体：原先写成对**整个 app.js** 的
        # assertNotIn("badge.textContent")，于是任何函数里出现一个叫 badge 的
        # 局部变量（例如 renderScopeBadge）都会误报。
        follow_fn = _fn_block(js, "renderFollowBadge")
        self.assertNotIn("textContent", follow_fn)
        self.assertIn("badge.innerHTML", follow_fn)
        self.assertIn("badge.title", follow_fn)
        self.assertIn('<span class="follow-icon"', js)
        icon_rule = css.split(".follow-icon{", 1)[1].split("}", 1)[0]
        self.assertIn("display:grid", icon_rule)
        # 徽标位于品牌之后，品牌宽度变化不会推动它
        top_right = html.split('<div class="top-right">', 1)[1]
        self.assertLess(top_right.index('class="brand"'), top_right.index('id="followBadge"'))

    def test_host_theme_is_light_or_dark_only(self):
        """AstrBot 只提供 isDark，所以主题集合不能有第三种状态。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        css = (ROOT / "views/worldinfo/style.css").read_text(encoding="utf-8")
        code = "\n".join(line.split("//", 1)[0] for line in js.splitlines())
        self.assertIn('const next = ctx.isDark ? "dark" : "light";', code)
        # 两套配色变量都在
        self.assertIn('html[data-theme="dark"]{', css)
        # 三态循环的痕迹必须清除
        for banned in ("THEMES[", "toSepia", "parchment"):
            self.assertNotIn(banned, code)

    def test_i18n_dictionary_has_matching_keys(self):
        """zh / en 键集必须一致，且 app.js 引用的 key 都存在于词典。"""
        import re

        dict_src = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        app = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")

        zh_block = dict_src.split("zh: {", 1)[1].split("\n    en: {", 1)[0]
        en_block = dict_src.split("en: {", 1)[1].split("\n  };", 1)[0]
        zh_keys = set(re.findall(r'"([a-zA-Z][\w.]*)":', zh_block))
        en_keys = set(re.findall(r'"([a-zA-Z][\w.]*)":', en_block))
        self.assertEqual(zh_keys - en_keys, set(), "zh 有 en 缺失")
        self.assertEqual(en_keys - zh_keys, set(), "en 有 zh 缺失")

        used = set(re.findall(r'T\("([^"]+)"', app))
        used |= set(re.findall(r'data-i18n="([^"]+)"', html))
        used |= set(re.findall(r'data-i18n-title="([^"]+)"', html))
        used |= set(re.findall(r'data-i18n-placeholder="([^"]+)"', html))
        # 动态拼接前缀（T("field." + key) 等）不算缺失
        used = {key for key in used if not key.endswith(".")}
        self.assertEqual(sorted(used - zh_keys), [], "app.js 引用了词典里没有的 key")

        # 动态前缀必须有实际词条支撑
        for prefix in ("field.", "trigger.", "match.", "pos."):
            self.assertTrue(
                any(key.startswith(prefix) for key in zh_keys), prefix
            )

        # 品牌只有 WORLD INFO 主标题，副标题已移除（含中英词条）
        self.assertNotIn("brand.sub", html)
        self.assertNotIn("brand.sub", dict_src)

    def test_packaging_keeps_tests_and_tools(self):
        """按项目约定，tests/ 与 tools/ 随插件分发，不得被排除。"""
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "worldinfo_package_for_ui", ROOT / "tools" / "package.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        names = [name for _path, name in module.iter_package_files(module.ROOT)]
        for shipped in ("tests/test_ui_assets.py", "tools/package.py"):
            self.assertIn(shipped, names)

    def test_webui_exposes_export_button_for_single_and_batch(self):
        """导出按钮必须同时接上单本 JSON 与多本 ZIP 两条路径。"""
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        self.assertIn('id="exportBtn"', html)
        app = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        self.assertIn('bridge.download("export"', app)
        self.assertIn('bridge.download("export/batch"', app)
        # 一本走 JSON，多本走 ZIP，由数量决定
        self.assertIn("ids.length === 1", app)
        self.assertIn(".zip", app)
        # 不再残留已改名的 deleteTargets 调用
        self.assertNotIn("deleteTargets", app)

    def test_webui_has_batch_import_and_pagination_controls(self):
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        self.assertIn('id="importFile"', html)
        self.assertIn("multiple", html.split('id="importFile"', 1)[1].split(" />", 1)[0])
        app = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        self.assertIn('bridge.upload("import", file)', app)
        for element_id in ("pageSize", "pageFirst", "pagePrev", "pageNext", "pageLast", "libPageSize", "libPrev", "libNext"):
            self.assertIn(f'id="{element_id}"', html)

    def test_scope_panel_supports_manual_target_entry_and_removal(self):
        # 范围面板是运行时生成的，断言写在 app.js 的模板里
        app = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        for element_id in ("scopeSearch", "scopeManual", "scopeAddBtn", "scope-target-del"):
            self.assertIn(element_id, app)
        self.assertIn('apiPost("target/save"', app)
        self.assertIn('apiPost("target/delete"', app)

    def test_scrollbars_are_present(self):
        css = (ROOT / "views/worldinfo/style.css").read_text(encoding="utf-8")
        self.assertIn("::-webkit-scrollbar", css)

    def test_native_plugin_config_contains_engine_settings_and_umo_picker(self):
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        for key in ("enabled", "scan_depth", "recursive", "budget_chars", "default_scope_mode", "default_scope_umos"):
            self.assertIn(key, schema)
        self.assertEqual(schema["default_scope_umos"].get("_special"), "umo")
        self.assertEqual(schema["default_scope_umos"].get("type"), "list")

    def test_webui_is_astrbot_plugin_view_without_local_server(self):
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        self.assertIn("window.AstrBotPluginView", js)
        self.assertNotIn("localhost:", html + js)
        self.assertNotIn("127.0.0.1:", html + js)

    def test_page_does_not_use_native_prompt_or_confirm(self):
        """插件 iframe 的 sandbox 没有 allow-modals，原生弹窗会静默失败。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        self.assertNotIn("window.prompt", js)
        self.assertNotIn("window.confirm", js)

    def test_book_and_entry_rows_have_drag_handle_and_switch(self):
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        # 书库行：拖拽点在启用开关之前
        book_row = js.split("function bookRow(", 1)[1].split("function railHtml(", 1)[0]
        template = book_row.split("return `", 1)[1].split("`;", 1)[0]
        self.assertLess(template.index("book-drag"), template.index("${sw}"))
        # 词条行也有拖动手柄，且行本身可拖动（补齐期间动态改为不可拖动）
        entry_row = js.split('class="row${checked', 1)[1].split("}).join", 1)[0]
        self.assertIn("class=\"entry-drag\"", entry_row)
        self.assertIn('draggable="${draggable}"', entry_row)
        self.assertIn("state.loading ? \"false\" : \"true\"", js)
        self.assertIn('class="col-drag"', html)
        self.assertIn('apiPost("entries/reorder"', js)
        self.assertIn('apiPost("book/toggle"', js)

    def test_scope_badge_is_hidden_until_a_book_is_selected(self):
        """没选书时不能留下一个没有文字的空药丸边框。

        真机量过：``.badge`` 有 ``padding:1px 6px`` + ``border:1px`` +
        ``border-radius:99px``，空 ``textContent`` 时渲染成 **14×4 px 的空框**，
        看上去像「徽章加载失败」。所以首帧与空态都必须 ``hidden``
        （``[hidden]{display:none !important}`` 在 style.css 顶部全局生效）。
        """
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        tag = html.split('id="bookScopeBadge"', 1)[1].split(">", 1)[0]
        self.assertIn("hidden", tag, "首帧就必须 hidden，否则会闪一下空框")

        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        empty_block = js[
            js.index("function renderEntries()") : js.index('$("#bookTitle").textContent = state.book.name;')
        ]
        self.assertIn('$("#bookScopeBadge").hidden = true', empty_block)
        # className 清理仍然必须保留：留着 .group 会让空态徽章是蓝色（P2-18）。
        self.assertIn('$("#bookScopeBadge").className = "badge";', empty_block)

    def test_scope_badge_hides_when_the_label_is_empty(self):
        """有书分支也要按同一个值决定显隐，别只赌 bookScopeText() 永不为空。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        block = _fn_block(js, "renderScopeBadge")
        self.assertIn("const text = bookScopeText(state.book);", block)
        self.assertIn("badge.textContent = text;", block)
        self.assertIn("badge.hidden = !text;", block)

    def test_book_actions_group_is_separated_on_both_sides(self):
        """「当前书」那组左右都要有分隔线，否则删除与匹配测试会贴在一起。

        原来只有 ``border-left``，于是「新建世界书│重命名 复制 删除 匹配测试」——
        组的前面有线、后面没有，看上去匹配测试也属于这一组。
        """
        import re

        css = (ROOT / "views/worldinfo/style.css").read_text(encoding="utf-8")
        rule = re.search(r"\n\s*\.book-actions\{([^}]*)\}", css)
        self.assertIsNotNone(rule, "缺少 .book-actions 规则")
        body = rule.group(1)
        self.assertIn("border-left:1px solid var(--line)", body)
        self.assertIn("border-right:1px solid var(--line)", body)
        # 两侧留白对称：只加线不加 padding 会让线紧贴按钮。
        self.assertIn("padding:0 12px", body)
        self.assertIn("margin:0 4px", body)

    def test_book_actions_separators_vanish_when_the_group_is_hidden(self):
        """这组是 hidden 属性控制的，隐藏后两条线必须一起消失（不会剩孤立竖线）。"""
        css = (ROOT / "views/worldinfo/style.css").read_text(encoding="utf-8")
        self.assertIn("[hidden]{display:none !important}", css)
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        tag = html.split('id="bookActions"', 1)[1].split(">", 1)[0]
        self.assertIn("hidden", tag)

    def test_badge_lists_at_most_two_names_then_ellipsis(self):
        """徽章只列前 2 个名字，其余用省略号；完整名单只进 tooltip / 弹窗。

        书库行只有 264px，会话名可能是 70+ 字符的 UMO。不封顶时 CSS 会把
        字符串从**中间**切断（`spica、qq:GroupMe…`），读者既数不出还有几个，
        也不知道是不是全部。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        self.assertIn("const BADGE_NAME_MAX = 2;", js)
        block = _fn_block(js, "joinBadgeNames")
        self.assertIn("labels.slice(0, BADGE_NAME_MAX)", block)
        self.assertIn("+ \"…\"", block)
        # full=true 时不能截断，否则 tooltip 也没了完整名单
        self.assertIn("if (full ||", block)

    def test_badge_tooltips_carry_the_full_list(self):
        """三处徽章（分组行 / 书行 / 词条顶端）的 title 都必须是完整名单。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        # 分组行
        self.assertIn("const gScopeFull = g.scope ? scopeText(g.scope, true)", js)
        self.assertIn('title="${esc(gScopeFull)}"', js)
        # 书行
        self.assertIn("const badgeFull = group && group.scope", js)
        self.assertIn('title="${esc(badgeFull)}"', js)
        # 词条顶端
        self.assertIn("const full = bookScopeText(state.book, true);", js)
        self.assertIn("${full}", js)

    def test_scope_dialog_shows_every_name(self):
        """抽屉 / 生效范围弹窗是「看全部」的地方，不能跟着封顶。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        block = _fn_block(js, "scopeTitle")
        # 两个维度都要 full=true
        self.assertEqual(
            block.count(", true)"),
            2,
            "scopeTitle 里会话与人格两处都必须传 full=true",
        )

    def test_group_following_books_render_only_the_short_label(self):
        """分组下的书徽章只写「跟随分组」—— 具体范围分组行已经列过了。

        每本书再重复一遍「跟随分组 · 指定会话 · spica、qq:GroupMessage:99003」
        在 264px 宽的库里必然被截成半截，而且同一条信息在 N 本书上重复 N 次。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        # bookScopeText：显示用短词条，full=true（tooltip）才带具体范围
        scope_fn = _fn_block(js, "bookScopeText")
        self.assertIn('T("lib.followGroupPlain")', scope_fn)
        self.assertIn('T("lib.followGroup", { scope: scopeText(scope, true) })', scope_fn)
        # bookRow：分组分支同样只写短词条
        row_fn = _fn_block(js, "bookRow")
        self.assertIn('const badgeText = group && group.scope', row_fn)
        self.assertIn('T("lib.followGroupPlain")', row_fn)
        self.assertNotIn(
            'T("lib.followGroup", { scope: scopeText(group.scope) })',
            row_fn,
            "徽章文本不能再拼具体范围",
        )

    def test_short_label_exists_in_both_locales(self):
        i18n = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        self.assertEqual(i18n.count('"lib.followGroupPlain"'), 2, "中英各一条")
        self.assertIn('"lib.followGroupPlain": "跟随分组"', i18n)
        self.assertIn('"lib.followGroupPlain": "Follows group"', i18n)
        # 短词条不能带占位符，否则 translate() 会把 {scope} 原样留在界面上
        self.assertNotIn('"lib.followGroupPlain": "跟随分组 · {scope}"', i18n)

    def test_scope_title_keeps_mode_context_when_persona_dimension_is_off(self):
        """未启用人格维度时，空选要说出「指定会话」，不能只剩「未选择」。

        ``scopeTitle()`` 的 ``!personaSel`` 分支直接返回裸名字列表，
        那里没有外层「会话：」前缀。若空态也用 ``lib.nonePicked``，
        ``bookMeta`` 会变成「生效范围：未选择」，看不出当前是哪种模式。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        block = _fn_block(js, "scopeTitle")
        plain_branch = block[block.index("if (!personaSel)") : block.index("const chatPart")]
        self.assertIn('chatNames("scope.unselected")', plain_branch)
        self.assertNotIn('chatNames("lib.nonePicked")', plain_branch)

    def test_no_orphan_scope_i18n_keys(self):
        """`translate()` 缺词条会返回裸键名，反向也成立：词条没人用就是死键。

        `scope.unselected` 曾因空态改用 `lib.nonePicked` 变成全仓零引用。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        i18n = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        for key in ("scope.unselected", "lib.nonePicked", "lib.followGroupPlain",
                    "scope.personaUnselected", "lib.followGroup"):
            with self.subTest(key=key):
                self.assertEqual(i18n.count(f'"{key}"'), 2, f"{key} 中英各一条")
                self.assertIn(f'"{key}"', js, f"{key} 成了孤儿词条（i18n 有、代码不用）")

    def test_target_delete_repaints_background_scope_labels(self):
        """弹窗里删掉已绑定会话后，书库行与词条顶端的徽章必须跟着改。

        这两处靠 `state.targets` 查 `display_name`；只 `refreshList()` 刷新弹窗
        自身的话，背景会一直显示已删除会话的旧名字。
        刻意**不**用 `syncBookViews()`：它会连带 `renderDrawer()`，把用户正在
        抽屉里输入、还没落盘的内容清掉。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        idx = js.index('await bridge.apiPost("target/delete"')
        window = js[idx : idx + 900]
        self.assertIn("renderLibrary()", window)
        self.assertIn("renderScopeBadge()", window)
        self.assertNotIn("syncBookViews()", window)


    def test_table_grid_columns_match_visible_cells(self):
        """网格列数必须等于可见单元格数，否则窄屏会换行、行尾按钮错位。"""
        import re

        css = (ROOT / "views/worldinfo/style.css").read_text(encoding="utf-8")
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        thead = html.split('<div class="thead">', 1)[1].split('<div class="tbody"', 1)[0]
        self.assertEqual(thead.count("<div"), 7)

        def columns(value):
            tokens, depth, current = 0, 0, ""
            for ch in value:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                if ch.isspace() and depth == 0:
                    if current:
                        tokens += 1
                        current = ""
                else:
                    current += ch
            if current:
                tokens += 1
            return tokens

        def grid_rules(segment):
            found = []
            for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", segment):
                match = re.search(r"grid-template-columns\s*:\s*([^;}]+)", body)
                if not match or ".thead" not in selector:
                    continue
                found.append((".multi" not in selector, columns(match.group(1).strip())))
            return found

        # 默认布局：多选 7 列（勾选 + 拖动 + 状态 + 标题 + 关键词 + 顺序 + 操作），
        # 非多选隐藏勾选列，剩 6 列。
        self.assertEqual(grid_rules(css.split("@media", 1)[0]), [(True, 7), (False, 6)])

        # 窄屏隐藏关键词列，列数必须同步减一，不能沿用旧列定义。
        narrow = css.split("@media (max-width:1180px)", 1)[1]
        self.assertIn(".col-keys{display:none}", narrow)
        self.assertEqual(grid_rules(narrow.split("@media", 1)[0]), [(True, 6), (False, 5)])

    def test_long_keys_wrap_instead_of_overflowing(self):
        """长正则关键词必须能换行，不能撑破关键词列。

        `.key` 曾经是 `white-space:nowrap` + `.keys{overflow:hidden}`：真实世界书
        里的 `/(?:工程学)…{0,26}…/i` 这类正则没有空格可断，整行文字会顶到列边界
        后被裁断（实测 672px 的列里内容宽 877px）。改成允许任意位置断行 + 行高
        用 min-height 撑开，同时把完整内容放进 title。
        """
        css = (ROOT / "views/worldinfo/style.css").read_text(encoding="utf-8")
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")

        key_rule = css.split("\n  .key{", 1)[1].split("}", 1)[0]
        self.assertIn("overflow-wrap:anywhere", key_rule)
        self.assertIn("white-space:normal", key_rule)
        self.assertNotIn("white-space:nowrap", key_rule)
        # max-width:100% 让 flex 子项不会因为 min-width:auto 拒绝收缩
        self.assertIn("max-width:100%", key_rule)

        keys_rule = css.split("\n  .keys{", 1)[1].split("}", 1)[0]
        self.assertIn("flex-wrap:wrap", keys_rule)

        # 行高必须能跟着长高，否则换行后的第二行会被裁掉
        row_rule = css.split("\n  .row{", 1)[1].split("}", 1)[0]
        self.assertIn("min-height:38px", row_rule)
        # 不能退回固定高度（`min-height` 里也含 `height:38px` 子串，先剔掉再查）
        self.assertNotIn("height:38px", row_rule.replace("min-height:38px", ""))

        # 抽屉是编辑区：不能像表格那样截断（inline-flex 让 -webkit-line-clamp 失效）
        drawer_rule = css.split(".keys-edit .key{", 1)[1].split("}", 1)[0]
        self.assertIn("inline-flex", drawer_rule)
        self.assertIn("overflow-wrap:anywhere", drawer_rule)

        # 表格里最多 3 行，完整 pattern 靠 title 悬停查看
        self.assertIn('-webkit-line-clamp:3', key_rule)
        self.assertIn('<span class="key" title="${esc(k)}">', js)

    def test_switches_keep_fixed_width(self):
        css = (ROOT / "views/worldinfo/style.css").read_text(encoding="utf-8")
        switch_rule = css.split(".switch{", 1)[1].split("}", 1)[0]
        self.assertIn("min-width:34px", switch_rule)
        book_switch = css.split(".book-row .switch{", 1)[1].split("}", 1)[0]
        self.assertIn("min-width:30px", book_switch)

    def test_editor_sections_separate_live_and_tavern_fields(self):
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        dict_src = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        # 分区必须存在，且酒馆专用区带警告横幅（文案在 i18n 词条里）
        for section in ("basic", "trigger", "live", "tavern"):
            self.assertIn(f'{section}: {{ titleKey: "section.{section}"', js) if section != "tavern" \
                else self.assertIn('tavern: {\n      titleKey: "section.tavern"', js)
        self.assertIn('"section.tavern": "酒馆专用 · 可能不生效"', dict_src)
        self.assertIn("这些字段默认不影响 AstrBot 的触发结果", dict_src)
        self.assertIn("T(\"band.noop\")", js)
        # 生效但此前缺少 UI 的字段必须出现在 live 分区
        for field_id in ("eExcludeRec", "eDelayRec", "eGroupWeight", "eGroupOverride",
                         "eGroupScoring", "eIgnoreBudget", "eUseProb", "eSelective",
                         # 0.6.0：`vectorized` 是真正控制索引与语义召回的开关，
                         # 必须待在 live 区，不能被「酒馆专用 · 可能不生效」的
                         # 横幅罩住（否则用户会以为勾了没用）。
                         "eVectorized"):
            self.assertIn(f'id: "{field_id}"', js)
        # 酒馆专用字段
        for field_id in ("ePosition", "ePosDepth", "eRole", "eOutlet", "eTriggers",
                         "eAutomationId"):
            self.assertIn(f'id: "{field_id}"', js)
        # 角色过滤器是自定义控件，用 HTML 属性 id
        self.assertIn('id="eCfExclude"', js)

    def test_vectorized_row_sits_above_the_tavern_banner(self):
        """`eVectorized` 必须定义在 tavern 区之前，且是独立顶层开关。

        它原先与 `eAutomationId` 捆在同一个 ``eAutomationRow`` 里、放在
        ``section: "tavern"``。那个区顶部挂着「酒馆专用 · 可能不生效」横幅，
        于是真正控制索引的核心开关看起来像摆设。这里做**顺序断言**：
        `eVectorized` 的声明位置必须早于第一个 ``section: "tavern"`` 的字段。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        body = js.split("const ENTRY_FIELDS = [", 1)[1].split("const SECTION_META", 1)[0]

        self.assertIn('id: "eVectorized"', body)
        vec_at = body.index('id: "eVectorized"')
        first_tavern = body.index('section: "tavern"')
        self.assertLess(
            vec_at, first_tavern,
            "eVectorized 又跑到 tavern 区了（会被「可能不生效」横幅罩住）",
        )
        # 它必须是 live 区的独立开关，不能继续跟 automationId 捆在 row 里
        vec_line = body[max(0, vec_at - 200):vec_at]
        self.assertIn('section: "live"', vec_line)
        self.assertNotIn("eAutomationRow", body)
        # automationId 仍留在 tavern 区（它是真的 noop 字段）
        auto_at = body.index('id: "eAutomationId"')
        self.assertGreater(auto_at, first_tavern)

    def test_char_filter_explains_persona_binding_replaces_it(self):
        """「角色过滤器」必须说明它被世界书级人格绑定替代、不生效。

        用户看到这个控件会以为能限定角色，于是白填一遍角色名。加一句说明
        直接指向正确的替代方案（世界书级绑定人格）。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        dict_src = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")

        self.assertIn('T("field.charFilterHint")', js)
        # 中英各一条，与 triggersHint 同一机制（自定义字段 html() 内的 field-hint）
        self.assertEqual(dict_src.count('"field.charFilterHint"'), 2)
        # 说明必须点出「保留与导出」和「不在 AstrBot 侧执行」两个关键事实
        self.assertIn("保留与导出", dict_src)
        self.assertIn("not evaluated by AstrBot", dict_src)

    def test_new_field_hints_have_chinese_and_english(self):
        """新增的 `field.*Hint` 词条必须中英对称（各一条）。"""
        dict_src = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        for key in ("field.charFilterHint", "field.vectorizedHint"):
            with self.subTest(key=key):
                self.assertEqual(
                    dict_src.count(f'"{key}"'), 2,
                    f"{key} 的中英词条数量不是 2（缺失或重复）",
                )

    def test_editor_left_column_wraps_each_section_in_a_card(self):
        """编辑器左栏必须「每分区一张卡片、每字段一格」。

        这是纯视觉改造，但结构不能退化成平铺 —— 一旦 `.ed-item` 包裹丢失，
        `.field-hint` 就会被划到下一格的分隔线之外，读起来像属于下一个字段；
        悬停高亮也会变成只亮控件不亮说明。

        同时钉住「不破坏既有控件 id」：这层包裹必须是纯装饰性的。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        css = (ROOT / "views/worldinfo/style.css").read_text(encoding="utf-8")

        render = js.split("function renderEditor()", 1)[1]
        # 分区卡片：.ed-sec 包住 sec-title + banner + .ed-sec-body
        self.assertIn('class="ed-sec ${meta.className || ""}"', render)
        self.assertIn('class="ed-sec-body"', render)
        # 每字段一格：fieldHtml 必须整体包进 .ed-item
        self.assertIn(
            'fields.map((f) => `<div class="ed-item">${fieldHtml(f, d)}</div>`)',
            render,
            ".ed-item 包裹丢失或写错，字段说明会与分隔线错位",
        )
        # 纯装饰：不得改动 fieldHtml 的产出契约
        field_html_src = js.split("function fieldHtml(f, d) {", 1)[1].split("function renderEditor()", 1)[0]
        self.assertNotIn("ed-item", field_html_src)

        # 样式必须真的定义出来（只加 class 不写规则等于没改）
        for selector in (".ed-sec{", ".ed-sec-body{", ".ed-item{", ".ed-item:hover{"):
            with self.subTest(selector=selector):
                self.assertIn(selector, css, f"缺少样式规则 {selector}")
        # 卡片化后 sec-title 的旧分隔线必须被覆盖掉，否则卡片里多一条横线
        self.assertIn(".ed-sec > .sec-title{margin:0 0 8px;padding-top:0;border-top:0}", css)
        # 酒馆区卡片沿用暖色描边
        self.assertIn(".ed-sec.sec-tavern{border-color:var(--warn-line)}", css)

    def test_custom_editor_fields_carry_own_labels(self):
        """自定义字段必须自带上位标签，且不能被 `<label>` 包裹。

        `eCharFilter` 的三个子控件标签曾写成空 span：`.field-row` 的空标签
        拿到 0 宽度，「排除模式」开关被挤到单独一行。整块又包在 `<label>` 里，
        点标题文字会顺带拨动第一个开关。这里锁住两件事：子控件用 i18n 词条
        当标签，外层用 `<div>` 分组。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        dict_src = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        # 三个子控件的标签词条早就存在，不能再留空 span
        for key in ("field.charFilterExclude", "field.charFilterNames", "field.charFilterTags"):
            self.assertIn(f'T("{key}")', js)
            self.assertIn(f'"{key}"', dict_src)
        self.assertNotIn('<span class="field-label"></span>', js)
        # custom 分支必须先于通用 <label> 兜底返回，且自己用 div 包裹
        field_html = js.split("function fieldHtml(f, d) {", 1)[1].split("function renderEditor()", 1)[0]
        custom_at = field_html.index('if (f.kind === "custom") {')
        label_at = field_html.index('return `<label style="display:block;margin-bottom:10px">')
        self.assertLess(custom_at, label_at)
        custom_block = field_html[custom_at:label_at]
        self.assertIn('return `<div style="margin-bottom:10px">`', custom_block)
        self.assertNotIn('return `<label', custom_block)
        self.assertIn("f.html(d)", custom_block)

    def test_tavern_marker_is_ui_only(self):
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        py = (ROOT / "core" / "parser.py").read_text(encoding="utf-8")
        storage = (ROOT / "core" / "storage.py").read_text(encoding="utf-8")
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        # 标记在前端按条目字段实时计算，不写入世界书
        self.assertIn("function tavernSignals(entry)", js)
        self.assertIn("function tavernFlagHtml(entry)", js)
        # 后端同样只做派生统计，不落盘
        self.assertIn("def tavern_only_signals", py)
        self.assertIn("tavern_only_count", storage)
        for forbidden in ('"tavern_only":', 'book["tavern_only"] =', 'data["tavern_only"] ='):
            self.assertNotIn(forbidden, py)
            self.assertNotIn(forbidden, storage)
            self.assertNotIn(forbidden, main)

    def test_position_control_is_format_aware(self):
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        dict_src = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        # ST 使用数字位置，Character Book V2 使用字符串位置；
        # 选项标签是 i18n key，中文文案在词典里。
        self.assertIn('["before_char", "pos.before_char"]', js)
        self.assertIn('["4", "pos.atDepth"]', js)
        self.assertIn('"pos.before_char": "角色定义前"', dict_src)
        self.assertIn('"pos.atDepth": "@ 深度"', dict_src)
        self.assertIn("bookIsV2", js)
        # 深度 / 角色仅在 @ 深度 时可用
        self.assertIn('gate: "depth"', js)
        self.assertIn("isDepthPosition", js)

    def test_entry_drag_only_changes_display_order(self):
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        # 拖拽绝不能再改写触发用的 order
        self.assertNotIn("entry.order = index", js)
        self.assertNotIn("list.forEach((entry, index)", js)
        self.assertIn("ui_order", js)
        # 提示文案已迁移到 i18n 词条
        dict_src = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        self.assertIn('"entries.tipDrag": "拖动调整显示顺序（不影响触发顺序）"', dict_src)
        self.assertIn("entries.tipDrag", js)
        self.assertIn('data-i18n-title="entries.dragHint"', html)

    def test_select_fields_always_carry_options(self):
        """每个 kind:"select" 字段必须带 options 或 optionsFor。

        `eLogic` 曾因把 `options` 写成 `optionKeys` 让 `undefined.map()`
        抛异常，进而使整个左栏渲染中断，因此这里按字段表做结构化校验。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        table = js.split("const ENTRY_FIELDS = [", 1)[1].split("\n  ];", 1)[0]
        self.assertNotIn("optionKeys", table)
        for name in ("eLogic", "ePosition", "eRole"):
            start = table.index(f'id: "{name}"')
            block = table[max(0, start - 260): start + 600]
            self.assertTrue(
                "options:" in block or "optionsFor:" in block,
                f"{name} 缺少 options / optionsFor",
            )

    def test_enum_constants_are_not_destructured(self):
        """TM 常量是一维字符串数组，消费端不得再按二维键值对解构。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        # 违规写法会把 "impersonate" 拆成 "i"、把六个匹配来源全压成 "m"
        self.assertNotIn("TRIGGER_TYPES.map(([", js)
        self.assertNotIn("MATCH_SOURCES.map(([", js)
        self.assertIn("TRIGGER_TYPES.map((value)", js)
        self.assertIn("MATCH_SOURCES.map((key)", js)
        # 列控件 id 到规范字段名的映射必须保留（徽章查询依赖它）
        for mapping in (
            'eLogic: "selectiveLogic"',
            'eTriggers: "triggers"',
            'eMatchSources: "matchScenario"',
        ):
            self.assertIn(mapping, js)

    def test_editor_blocks_saving_when_render_fails(self):
        """渲染失败必须显式阻断保存，并保留可退出的关闭路径。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        dict_src = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        # 状态标志与按钮禁用只能通过同一个入口设置
        self.assertIn("renderBlocked: false", js)
        self.assertIn("function setEditorSaveBlocked(blocked)", js)
        self.assertIn("editor.renderBlocked = !!blocked", js)
        # 按钮禁用必须综合 renderBlocked 与 saving 两个标志（P0-1：混用一个
        # 标志会让保存失败后永久置灰）
        self.assertIn("function syncEditorSaveButton()", js)
        self.assertIn("editor.renderBlocked || editor.saving", js)
        # 保存函数必须自查，不能只依赖按钮 disabled（Ctrl+S 直接调用）
        save_block = js.split("async function saveEditor()", 1)[1].split("/* ---", 1)[0]
        self.assertIn("editor.renderBlocked", save_block)
        # 打开与退出都要复位，避免坏状态泄漏到下一条目
        open_block = js.split("function openEditor(uid)", 1)[1].split("function closeEditor()", 1)[0]
        self.assertIn("setEditorSaveBlocked(false)", open_block)
        hide_block = js.split("function hideEditor()", 1)[1].split("function setEditorSaveBlocked", 1)[0]
        self.assertIn("setEditorSaveBlocked(false)", hide_block)
        # 阻断时关闭只能「放弃改动」，否则用户会被困在编辑器里
        close_block = js.split("function closeEditor()", 1)[1].split("function hideEditor()", 1)[0]
        self.assertIn("editor.renderBlocked", close_block)
        self.assertIn("common.discardAndClose", close_block)
        self.assertIn('"common.discardAndClose": "放弃改动并关闭"', dict_src)
        self.assertIn('"editor.renderFailedDiscard"', dict_src)
        self.assertIn('"editor.renderFailed"', dict_src)

    def test_unsaved_close_offers_discard_as_a_third_option(self):
        """「取消」只关闭确认框、留在编辑器里，所以必须另有「放弃改动」。

        没有第三个按钮时，用户想丢弃改动退出，点「取消」只会回到编辑器，
        只能被迫保存。编辑已有条目和新建条目走同一个 `closeEditor()`，
        所以两种情况都自动包含「放弃改动」。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        dict_src = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")

        # askConfirm 支持可选的 discard 按钮，且放在取消与确认之间
        confirm_block = js.split("function askConfirm(opts)", 1)[1].split("function askPrompt(", 1)[0]
        self.assertIn("opts.discard", confirm_block)
        self.assertIn('data-act="discard"', confirm_block)
        self.assertIn("opts.onDiscard", confirm_block)
        self.assertIn('class="btn danger"', confirm_block)
        # 只比较 modal-foot 模板内的出现顺序（discardBtn 变量定义在它上方）
        foot = confirm_block.split('<div class="modal-foot">', 1)[1].split("</div>", 1)[0]
        self.assertLess(foot.index('data-act="cancel"'), foot.index("discardBtn"))
        self.assertLess(foot.index("discardBtn"), foot.index('data-act="ok"'))

        # 未保存时的确认框必须同时给出放弃与保存两条出路
        close_block = js.split("function closeEditor()", 1)[1].split("function hideEditor()", 1)[0]
        self.assertIn('discard: T("common.discard")', close_block)
        self.assertIn("onDiscard: hideEditor", close_block)
        self.assertIn('ok: T("confirm.saveAndClose")', close_block)
        self.assertIn("onOk: saveEditor", close_block)

        # 中英词条齐备
        self.assertEqual(dict_src.count('"common.discard"'), 2)
        self.assertIn('"common.discard": "放弃改动"', dict_src)
        self.assertIn('"common.discard": "Discard changes"', dict_src)

        # 新建条目复用 closeEditor，因此「放弃改动」同样可用
        self.assertIn('$("#editorClose").onclick = closeEditor;', js)
        new_block = js.split("function openNewEntry()", 1)[1].split("function closeEditor()", 1)[0]
        self.assertNotIn("hideEditor", new_block, "新建时不应直接关闭，必须走确认流程")

    def test_new_entry_is_created_only_after_saving(self):
        """点「新建条目」只打开草稿，不发请求；只有点保存才真正创建。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        dict_src = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        # 新建按钮不得直接调用后端
        block = js.split('$("#newEntryBtn").onclick', 1)[1].split('$("#loadRetry").onclick', 1)[0]
        self.assertNotIn('apiPost("entry/save"', block)
        self.assertIn("openNewEntry()", block)
        # 空白草稿由 openNewEntry 构造，并用 isNew 标记未落盘
        open_new = js.split("function openNewEntry()", 1)[1].split("function openEditor(uid)", 1)[0]
        self.assertIn("editor.isNew = true", open_new)
        self.assertIn("newEntryDraft()", open_new)
        # 保存路径按 isNew 分流到 createEntry，且创建时 uid 为空
        save_block = js.split("async function saveEditor()", 1)[1].split("async function createEntry", 1)[0]
        self.assertIn("editor.isNew", save_block)
        self.assertIn("createEntry(draft, bookId)", save_block)
        create_block = js.split("async function createEntry(draft, bookId)", 1)[1].split("/* ---", 1)[0]
        self.assertIn('uid: ""', create_block)
        self.assertIn("book_id: bookId", create_block)
        self.assertIn('toast(T("toast.entryCreated"))', create_block)
        self.assertIn("toast.listRefreshFailed", create_block)
        # 创建失败保留草稿，不能悄悄关掉编辑器
        self.assertIn('toast(T("toast.createFailed"', create_block)
        # 新建状态在打开已有条目与退出编辑器时都必须复位
        open_existing = js.split("function openEditor(uid)", 1)[1].split("function closeEditor()", 1)[0]
        self.assertIn("editor.isNew = false", open_existing)
        hide_block = js.split("function hideEditor()", 1)[1].split("function setEditorSaveBlocked", 1)[0]
        self.assertIn("editor.isNew = false", hide_block)
        # 未保存的新条目不能显示「已保存」
        status_block = js.split("function updateEditorStatus()", 1)[1].split("function bindOneField", 1)[0]
        self.assertIn("editor.isNew ||", status_block)
        self.assertIn('"toast.listRefreshFailed"', dict_src)
        # 已不可达的旧词条不应残留
        self.assertNotIn("toast.editorOpenFailed", dict_src)

    def test_save_is_bound_to_the_book_that_opened_the_editor(self):
        """草稿归属书与界面选中的书必须解耦，保存请求使用显式 bookId。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        dict_src = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        # editor 必须记住打开时的书
        self.assertIn("bookId: null", js)
        self.assertIn("editor.bookId = state.activeBookId", js)
        # hideEditor 必须清空，避免泄漏给下一条目
        hide_block = js.split("function hideEditor()", 1)[1].split("function editorIsDirty", 1)[0]
        self.assertIn("editor.bookId = null", hide_block)
        # postEntry 必须接受并校验显式 bookId，不再隐式读全局
        post_block = js.split("async function postEntry(uid, data, bookId)", 1)[1].split("function applyLocalEntry", 1)[0]
        self.assertIn("bookId !== state.activeBookId", post_block)
        self.assertIn("throw new Error(T(\"editor.switchBlocked\"))", post_block)
        self.assertIn("book_id: bookId", post_block)
        self.assertNotIn("book_id: state.activeBookId", post_block)
        # 响应回来时若已切书，不得把结果套用到当前列表
        self.assertIn("if (bookId !== state.activeBookId) return res;", post_block)
        self.assertIn('"editor.switchBlocked"', dict_src)
        self.assertIn('"editor.saveBlocked"', dict_src)

    def test_switching_books_clears_entries_before_request(self):
        """切书必须先清空条目再请求，否则等待期间旧条目仍可点击。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        click_block = js.split("function bindLibrary()", 1)[1].split("el.ondragstart", 1)[0]
        # 脏草稿 / 保存中都要拦住
        self.assertIn("editor.saving", click_block)
        self.assertIn("editorIsDirty()", click_block)
        self.assertIn('toast(T("editor.switchBlocked"))', click_block)
        # 清空必须发生在 await reloadBook() 之前
        clear_at = click_block.index("state.entries = [];")
        await_at = click_block.index("await reloadBook();")
        self.assertLess(clear_at, await_at)
        self.assertIn("state.book = null;", click_block)
        self.assertIn("++state.loadToken;", click_block)
        # 清空后要立刻重绘，DOM 里不能继续留着旧书的行
        between = click_block[clear_at:await_at]
        self.assertIn("renderEntries()", between)
        # 同一本书重复点击不应重新加载
        self.assertIn("if (id === state.activeBookId) return;", click_block)

    def test_saving_guards_against_reentry(self):
        """并发保存必须被挡住：网络慢时连点或 Ctrl+S 只能产生一次请求。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        self.assertIn("saving: false", js)
        save_block = js.split("async function saveEditor()", 1)[1].split("async function createEntry", 1)[0]
        self.assertIn("if (editor.saving) return;", save_block)
        self.assertIn("editor.saving = true;", save_block)
        self.assertIn("editor.saving = false;", save_block)
        # 必须用 try/finally 恢复，失败路径也要解锁
        self.assertIn("} finally {", save_block)
        # 失败恢复时只能清 saving，不能顺手把 renderBlocked 也置真/置假；
        # 也不允许再用 `setEditorSaveBlocked(!!editor.draft && editor.renderBlocked)`
        # 这种写法（那正是 P0-1 的永久死锁根因）。
        self.assertNotIn("setEditorSaveBlocked(!!editor.draft && editor.renderBlocked)", save_block)
        self.assertIn("syncEditorSaveButton();", save_block)
        # 请求飞行期间 closeEditor 必须拒绝关闭（否则 saving 被提前清掉）
        close_block = js.split("function closeEditor()", 1)[1].split("function hideEditor()", 1)[0]
        self.assertIn("if (editor.saving) return", close_block)

    def test_drawer_patch_also_carries_book_id(self):
        """抽屉行内保存是同一根因的第三条路径，也必须走 bookId 校验。

        同时锁定 R1-2：快速编辑必须串行化、必须用列表里的最新快照，
        失败分支必须有切书守卫。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        patch_block = js.split("function savePatch(", 1)[1].split("/* ----------------", 1)[0]
        # 显式 bookId 而不是渲染期快照 + 当前 activeBookId
        self.assertIn("const bookId = state.activeBookId", patch_block)
        self.assertIn("postEntry(uid, { ...latest, ...patch }, bookId)", patch_block)
        # 串行化：后到的请求不能覆盖先到的写入
        self.assertIn("drawerSaveChain = drawerSaveChain.then(", patch_block)
        # 用最新快照而不是闭包里的渲染期快照
        self.assertIn("state.entries.find((x) => String(x.uid) === uid)", patch_block)
        # 失败恢复也必须有切书守卫
        catch_block = patch_block.split("catch (err)", 1)[1]
        self.assertIn("if (state.activeBookId !== bookId) return;", catch_block)

    def test_tavern_badge_title_joins_with_separator_value(self):
        """徽章 tooltip 必须调用 LIST_SEP()，漏括号会把函数源码写进标题。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        self.assertIn("signals.join(LIST_SEP())", js)
        # 禁止把 join 的分隔符写成函数引用本身
        self.assertNotIn("signals.join(LIST_SEP)", js.replace("signals.join(LIST_SEP())", ""))

    def test_within_page_enum_constants_are_flat_strings(self):
        """TRIGGER_TYPES / MATCH_SOURCES 必须是一维字符串字面量。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        trigger_line = next(
            line for line in js.splitlines() if "const TRIGGER_TYPES =" in line
        )
        self.assertIn('const TRIGGER_TYPES = ["normal"', trigger_line)
        self.assertNotIn("[[]", trigger_line)
        match_block = js.split("const MATCH_SOURCES = [", 1)[1].split("];", 1)[0]
        self.assertIn('"matchScenario"', match_block)
        self.assertNotIn("[", match_block)

    def test_enum_labels_resolve_to_existing_i18n_keys(self):
        """枚举值的标签必须能查到词条，不能渲染成裸 key。

        MATCH_SOURCES 存的是 ``matchScenario``，词条键是 ``match.scenario``，
        直接拼接会得到不存在的 ``match.matchScenario``。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        dict_src = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        import re

        zh_block = dict_src.split("zh: {", 1)[1].split("\n    en: {", 1)[0]
        match_block = js.split("const MATCH_SOURCES = [", 1)[1].split("];", 1)[0]
        keys = re.findall(r'"(match[A-Za-z]+)"', match_block)
        self.assertEqual(len(keys), 6)
        for key in keys:
            # 前端推导规则：去掉 match 前缀并小写首字母
            label = f"match.{key[5].lower()}{key[6:]}"
            self.assertIn(f'"{label}":', zh_block, key)
        # 推导函数本身必须存在，禁止退回 "match." + key 的直拼写法
        self.assertIn("const matchLabelKey", js)
        self.assertNotIn('T("match." + key)', js)

    def test_trigger_labels_resolve_to_existing_i18n_keys(self):
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        dict_src = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        import re

        zh_block = dict_src.split("zh: {", 1)[1].split("\n    en: {", 1)[0]
        trigger_line = next(l for l in js.splitlines() if "const TRIGGER_TYPES =" in l)
        values = re.findall(r'"([a-z]+)"', trigger_line)
        self.assertEqual(len(values), 6)
        for value in values:
            self.assertIn(f'"trigger.{value}":', zh_block, value)

    def test_v2_default_position_is_not_marked_as_tavern_only(self):
        """前端默认值判断必须与后端 _field_is_default 同口径。

        V2 的缺省位置是 after_char / before_system（= 1，对齐 convertCharacterBook），
        不能按 ST 格式的 before_char（= 0）判定，否则缺省条目会被误标「酒馆专用」。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        helper = js.split("function numericPosition(", 1)[1].split("function tavernSignals", 1)[0]
        # 必须区分书籍格式并复用数值映射
        self.assertIn("bookIsV2()", helper)
        self.assertIn('"after_char"', helper)
        self.assertIn('"before_system"', helper)
        self.assertIn('"before_char"', helper)
        self.assertIn("numericPosition(value) === expected", helper)
        # 后端同样复用 numeric_position(value) == expected
        parser = (ROOT / "core/parser.py").read_text(encoding="utf-8")
        self.assertIn("return numeric_position(value) == expected", parser)

    def test_progressive_entry_save_preserves_total_entry_count(self):
        """渐进加载期间保存单条不得把全书总数改成已加载数。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        block = js.split("function applyLocalEntry(", 1)[1].split("function applyLocalEntries", 1)[0]
        self.assertIn("!state.loading", block)
        self.assertIn("state.book.entry_count = state.entries.length", block)
        # 不能再无条件覆盖
        self.assertNotIn("if (state.book) state.book.entry_count", block)

    def test_delay_scan_policy_is_exposed_and_documented(self):
        """延迟扫描策略必须同时出现在 schema、原生设置与 WebUI，且默认 safe。"""
        import json

        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertIn("delay_scan_policy", schema)
        entry = schema["delay_scan_policy"]
        self.assertEqual(entry["default"], "safe")
        self.assertEqual(entry["options"], ["safe", "st_release"])
        # 说明必须点明 st_release 的两条关键行为与预算风险。
        # AstrBot 把 description（加粗标题）与 hint（下方说明）分开，文案在 hint 里。
        desc = f"{entry.get('description', '')}\n{entry.get('hint', '')}"
        self.assertIn("ignoreBudget", desc)
        self.assertIn("字符数", desc)

        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        dict_src = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        # WebUI 下拉存在并参与保存。卡片版式后 id 由 ctlSel() 动态拼出
        # （`id="set-${key}"`），所以源码里验不到字面量 id —— 改验键名与保存行。
        self.assertIn('sel("delay_scan_policy"', js)
        self.assertIn('payload.delay_scan_policy = $("#set-delay_scan_policy").value;', js)
        # 风险提示必须渲染
        self.assertIn("settings.delayPolicyHint", js)
        for key in ("settings.delayPolicy", "settings.delayPolicySafe",
                    "settings.delayPolicySt", "settings.delayPolicyHint"):
            self.assertIn(f'"{key}"', dict_src)

        # 存储层默认值存在
        storage = (ROOT / "core" / "storage.py").read_text(encoding="utf-8")
        self.assertIn('"delay_scan_policy": "safe"', storage)
        self.assertIn('not in {"safe", "st_release"}', storage)

    def test_boot_does_not_wait_for_bridge_ready(self):
        """boot() 不等待 `bridge.ready()`，也不需要超时兜底。

        实测：bridge-sdk 是普通脚本、app.js 是 defer 脚本，前者先执行并在末尾
        同步调用 `__setInitialContext()`，因此 `getContext()` 在 app.js 运行时
        就已经有完整值（`locale` / `isDark`）。语言与明暗改由 `onContext()`
        订阅驱动——它注册时若已有 context 会立刻回调一次，之后宿主切换时再回调，
        同时承担首屏与后续更新。

        所以既不需要 `await bridge.ready()`（会阻塞首屏），也不需要为它加超时
        兜底（那是为「永远不 resolve」准备的代码，本项目不引入这种可能上万年
        才跑一次的防御层）。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        boot_block = js.split("async function boot()", 1)[1].split("function setupAutoPaging", 1)[0]
        # 不等待 ready()，也不再有超时包装层
        self.assertNotIn("bridge.ready()", js)
        self.assertNotIn("BRIDGE_READY_TIMEOUT_MS", js)
        self.assertNotIn("waitBridgeReady", js)
        # 首屏直接用同步可得的 context，并注册 onContext 订阅
        self.assertIn("readHostContext();", boot_block)
        self.assertIn("subscribeHostContext();", boot_block)
        self.assertIn("applyStaticI18n();", boot_block)
        # waitBridge() 仍保留：bridge-sdk 可能真的没加载成功（例如 401），
        # 那时需要明确报错而不是静默白屏。
        self.assertIn("async function waitBridge()", js)
        self.assertIn('throw new Error(T("error.bridgeMissing"))', js)

    def test_collapsed_rail_truncates_by_chars_and_keeps_title(self):
        """折叠书库：竖排标签按字数截断不加省略号，标题「书库」仍需可见。

        竖排 10px 字号 / max-height:36px 只能容纳 3 个字，省略号本身也占一格，
        加了反而少显示一个字。折叠态头部只剩标题（其余按钮已隐藏），52px 够用。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        css = (ROOT / "views/worldinfo/style.css").read_text(encoding="utf-8")

        self.assertIn("function railLabel(", js)
        self.assertIn("RAIL_LABEL_CHARS", js)
        block = js.split("function railHtml()", 1)[1].split("function renderLibrary()", 1)[0]
        self.assertNotIn("…", block)
        # 标签必须走 railLabel，避免又冒出 slice(0, 2) 这类硬编码
        self.assertEqual(block.count("railLabel("), 3)

        # CSS 侧不得再补一个省略号，也不得整段隐藏头部 span（会连标题一起藏掉）
        self.assertNotIn("text-overflow:ellipsis;white-space:nowrap}\n.rail-dot", css)
        label_rule = css.split(".rail-label{", 1)[1].split("}", 1)[0]
        self.assertNotIn("text-overflow", label_rule)
        self.assertNotIn(".library.collapsed .lib-head span,", css)
        title_rule = css.split(".library.collapsed .lib-title{", 1)[1].split("}", 1)[0]
        self.assertNotIn("display:none", title_rule)
        # nowrap 必须在基础规则上：写在折叠分支里时，展开瞬间 .collapsed 已移除，
        # 标题的 flex 最小宽度会退到一个汉字，宽度过渡期间逐字换行成竖排。
        self.assertIn("white-space:nowrap", css.split("\n  .lib-title{", 1)[1].split("}", 1)[0])
        self.assertNotIn("white-space:nowrap", title_rule)

    def _match_test_block(self):
        """The match-test section only, with line comments stripped.

        Comments legitimately mention `bookRow(` and `state.activeBookId =` when
        explaining what must *not* be reused, so the negative assertions have to
        look at code only. The block is bounded by the two section markers so
        that unrelated code such as `boot()` cannot leak in.
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        block = js.split("/* ---------------- match test ---------------- */", 1)[1]
        block = block.split("/* ---------------- boot ---------------- */", 1)[0]
        return "\n".join(line.split("//", 1)[0] for line in block.splitlines())

    def test_match_test_button_sits_between_delete_and_settings(self):
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        topbar = html.split('<div class="top-actions">', 1)[1].split("</div>", 1)[0]
        self.assertIn('id="testBtn"', topbar)
        self.assertLess(topbar.index('id="deleteBookBtn"'), topbar.index('id="testBtn"'))
        self.assertLess(topbar.index('id="testBtn"'), topbar.index('id="settingsBtn"'))
        self.assertIn('data-i18n="top.matchTest"', topbar)

    def test_match_test_does_not_reuse_library_renderers(self):
        """书库渲染函数会直接读写 state.libSelected / collapsedGroups 等全局状态。"""
        block = self._match_test_block()
        for banned in ("bookRow(", "groupRowHtml(", "renderLibRows(",
                       "renderLibrary(", "bindLibrary("):
            self.assertNotIn(banned, block)

    def test_match_test_does_not_write_library_state(self):
        block = self._match_test_block()
        for field in ("libSelected", "libMulti", "libQuery", "libFilters",
                      "collapsedGroups", "libPage", "visibleBooks", "activeBookId"):
            for pattern in (f"state.{field} =", f"state.{field}.add(", f"state.{field}.delete(",
                            f"state.{field}.clear("):
                self.assertNotIn(pattern, block, f"{pattern} must not appear in match test code")

    def test_match_test_reuses_sort_helpers(self):
        """排序口径必须与书库一致，所以复用而非另写。"""
        block = self._match_test_block()
        self.assertIn("sortedLibBooks(", block)
        self.assertIn("filterGroups()", block)

    def test_match_test_does_not_cache_arrays(self):
        """refreshBooks() 整体替换 state.books，缓存引用会变成过期快照。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        literal = js.split("const matchTest = {", 1)[1].split("};", 1)[0]
        for banned in ("books:", "groups:", "settings:", "entries:"):
            self.assertNotIn(banned, literal)

    def test_match_test_has_request_generation(self):
        block = self._match_test_block()
        self.assertIn("let matchTestRequestSeq = 0;", block)
        self.assertIn("++matchTestRequestSeq", block)
        self.assertIn("requestId !== matchTestRequestSeq", block)
        # 关闭面板必须作废在途响应
        close_block = block.split("function closeMatchTest()", 1)[1].split("async function runMatchTest", 1)[0]
        self.assertIn("matchTestRequestSeq += 1", close_block)

    def test_match_test_scope_resolves_to_book_ids_only(self):
        block = self._match_test_block()
        self.assertIn("book_ids: [...new Set(mtBookIdsInScope())]", block)
        # 分组只是前端批量勾选，绝不能进请求体
        self.assertNotIn("group_ids", block)
        self.assertNotIn("scope:", block)

    def test_match_test_keeps_current_book_snapshot(self):
        block = self._match_test_block()
        self.assertIn("matchTest.currentBookId = state.activeBookId", block)
        # 执行时用快照，不再实时读 activeBookId
        resolve = block.split("function mtBookIdsInScope()", 1)[1].split("function renderMtTree", 1)[0]
        self.assertIn("matchTest.currentBookId", resolve)
        self.assertNotIn("state.activeBookId", resolve)

    def test_match_test_overrides_default_to_follow(self):
        block = self._match_test_block()
        self.assertIn("const following = !(spec.key in matchTest.overrides);", block)
        # 覆盖项只进请求体，不写设置
        self.assertNotIn("settings/save", block)

    def test_match_test_blocked_detail_is_rendered_lazily(self):
        block = self._match_test_block()
        self.assertIn('data-mt-reason-body', block)
        self.assertIn('body.dataset.rendered === "1"', block)
        lazy = block.split('$("#mtResult").addEventListener("toggle"', 1)[1]
        self.assertIn("matchTest.result.blocked", lazy)

    def test_match_test_declares_the_fixed_no_timed_state_notice(self):
        block = self._match_test_block()
        self.assertIn("matchTest.notes", block)
        i18n = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        self.assertIn("无会话定时状态的匹配模拟", i18n)
        self.assertIn("不模拟条目 sticky、cooldown 和 delay 的会话时序状态", i18n)
        # 不得再出现「等价于冷启动」「最终注入块」这类不准确表述
        for stale in ("等价于冷启动", "最终注入块"):
            self.assertNotIn(stale, i18n)
            self.assertNotIn(stale, block)

    def test_match_test_does_not_use_native_dialogs(self):
        block = self._match_test_block()
        self.assertNotIn("window.prompt", block)
        self.assertNotIn("window.confirm", block)

    def test_match_test_mask_does_not_use_hidden_attribute(self):
        """项目全局 `[hidden]{display:none!important}` 会永久压住 `.mt-mask.open`。"""
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        css = (ROOT / "views/worldinfo/style.css").read_text(encoding="utf-8")
        self.assertIn("[hidden]{display:none !important}", css)
        mask = html.split('id="testMask"', 1)[1].split(">", 1)[0]
        self.assertNotIn("hidden", mask)
        self.assertIn(".mt-mask.open{display:flex}", css)

    def test_close_buttons_use_a_shared_top_right_x(self):
        """所有可关闭弹窗的关闭动作统一为右上角 X，不再用底部文字按钮。

        `askConfirm` 是危险操作确认，保留底部文字的「取消」以免误触；其余
        弹窗（新建 / 重命名、生效范围、分组菜单、设置、匹配测试）一律用 X。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        css = (ROOT / "views/worldinfo/style.css").read_text(encoding="utf-8")
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")

        # modal() 支持 close 选项并注入 X
        self.assertIn("function modal(html, mount, options)", js)
        self.assertIn('class="icon-btn modal-x"', js)
        self.assertIn("#modal .modal-x", js)

        # 四个弹窗显式声明 close；askConfirm 不声明。
        # 用 `close: true` 而不是 `{ close: true }` 计数：设置页还需要
        # `wide: true`（两列网格 + 长中文标签，420px 会挤压），写法是
        # `{ close: true, wide: true }`。
        self.assertEqual(js.count("close: true"), 4)
        confirm_block = js.split("function askConfirm(", 1)[1].split("function askPrompt(", 1)[0]
        self.assertNotIn("close: true", confirm_block)

        # 宽版弹窗：只有设置页声明 wide，其余保持窄幅
        self.assertEqual(js.count("wide: true"), 1)
        self.assertIn(".modal.wide{width:min(760px,94vw)}", css)
        self.assertIn('classList.toggle("wide", !!opts.wide)', js)

        # 除 askConfirm 外，没有任何弹窗仍渲染底部的取消按钮
        cancel_buttons = [
            line for line in js.splitlines()
            if 'data-act="cancel"' in line
        ]
        self.assertEqual(len(cancel_buttons), 1, cancel_buttons)
        self.assertIn("askConfirm", js.split('data-act="cancel"', 1)[0][-400:])

        # 匹配测试的 X 是面板直接子元素且带 mt-x
        panel = html.split('class="mt-panel"', 1)[1].split('class="mt-head"', 1)[0]
        self.assertIn('class="icon-btn mt-x"', panel)
        self.assertIn('id="testClose"', panel)

        # 样式：两个 X 都是绝对定位在右上角，标题留出右侧空间
        self.assertIn(".modal-x{position:absolute;right:8px;top:8px", css)
        self.assertIn(".mt-x{position:absolute;right:8px;top:8px", css)
        self.assertIn("position:relative;width:min(420px,92vw)", css)
        self.assertIn("position:relative;width:min(1080px,96vw)", css)
        h3_rule = css.split("\n  .modal h3{", 1)[1].split("}", 1)[0]
        self.assertIn("padding:16px 46px 6px 18px", h3_rule)
        head_rule = css.split("\n  .mt-head{", 1)[1].split("}", 1)[0]
        self.assertIn("padding:0 46px 0 12px", head_rule)

    def test_close_buttons_keep_their_original_closing_behaviour(self):
        """把「取消」换成 X 只是外观变化：点 X 仍然只关闭，不提交任何写入。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        modal_block = js.split("function modal(html, mount, options)", 1)[1].split("function askConfirm(", 1)[0]
        # X 的处理器只调用 handle.close()
        self.assertIn("x.onclick = () => handle.close();", modal_block)
        self.assertNotIn("apiPost", modal_block)
        # 关闭本身仍然只是「移除 open 类 + 停轮询」，不做任何写入。
        # 用行为断言而不是锁完整字面量：close 体里新增了令牌比对（0.4.9 N-3），
        # 锁字面量会让任何合理改造都变红，而这里真正关心的是「不改别的状态」。
        # close() 可能是多行（关闭时还要停向量轮询），所以取**整个函数体**
        # 而不是「含 close() { 的那一行」。
        #
        # 0.6.0 r8 起实际动作收敛到模块层 `closeModalMask()`（P2-3/P2-4）：
        # 三条关窗路径（X / Esc / 点遮罩）必须一致，否则 Esc 关窗不会复位
        # `state.vectorBuilding`，重开设置页后构建按钮会被永久吞掉点击。
        close_body = _extract_close_body(modal_block)
        self.assertIsNotNone(close_body, "modal 的 handle 必须提供 close()")
        self.assertIn("closeModalMask()", close_body)
        self.assertIn("modalOpenSeq", close_body, "close() 必须核对弹窗令牌")

    def test_close_modal_mask_removes_open_and_stops_polling(self):
        """`closeModalMask()` 是唯一出口：移除 open + 停轮询 + 作废令牌。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        self.assertIn("function closeModalMask()", js)
        body = js.split("function closeModalMask()", 1)[1].split("\n  }\n", 1)[0]
        self.assertIn('remove("open")', body)
        self.assertIn("stopVectorPolling()", body)
        self.assertIn("modalOpenSeq += 1", body)

    def test_close_button_slots_do_not_reintroduce_cancel_bindings(self):
        """移除底部按钮后，不能留下对被删节点的 onclick 赋值（会抛空引用）。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        scope_block = js.split("function openScope(", 1)[1].split("function openGroupMenu(", 1)[0]
        for block, name in ((scope_block, "openScope"),):
            self.assertNotIn("[data-act=cancel]", block, name)
            self.assertNotIn("[data-act=close]", block, name)
        group_block = js.split("function openGroupMenu(", 1)[1].split("/* ---------------- events", 1)[0]
        self.assertNotIn("[data-act=close]", group_block)
        settings_block = js.split("function openSettings(", 1)[1].split('$("#settingsBtn").onclick', 1)[0]
        self.assertNotIn("[data-act=cancel]", settings_block)
        prompt_block = js.split("function askPrompt(", 1)[1].split("/* ---------------- data", 1)[0]
        self.assertNotIn("[data-act=cancel]", prompt_block)

    def test_every_dismissable_surface_has_exactly_one_close_entry(self):
        """所有可关闭面板只有一个关闭入口：右上角 ×。

        编辑器曾经同时有右上角 `#editorClose` 与底部 `#editorCancel`，两者绑定
        同一个 `closeEditor()`，底部那个纯属重复。抽屉与匹配测试本来就是 ×。
        """
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")

        # 编辑器：X 在头部，底部只剩保存
        self.assertIn('id="editorClose"', html)
        self.assertNotIn('id="editorCancel"', html)
        self.assertNotIn("editorCancel", js)
        editor_foot = html.split('<div class="editor-foot">', 1)[1].split("</div>", 1)[0]
        self.assertIn('id="editorSave"', editor_foot)
        self.assertNotIn("common.cancel", editor_foot)
        # X 确实在头部，且被 .status 的 auto margin 推到最右
        editor_head = html.split('<div class="editor-head">', 1)[1].split('<div class="editor-body">', 1)[0]
        self.assertIn('id="editorClose"', editor_head)
        self.assertIn(".editor-head .status{font-size:11px;color:var(--faint);margin-left:auto}",
                      (ROOT / "views/worldinfo/style.css").read_text(encoding="utf-8"))

        # 抽屉与匹配测试：都是 ×
        self.assertIn('id="drawerClose"', js)
        self.assertIn('id="testClose"', html)

    def test_mode_exit_buttons_are_not_treated_as_dialog_close(self):
        """两处多选栏的退出按钮都必须存在，且是模式切换而不是关闭弹窗。

        文案统一为「退出多选」（`entries.multiExit` / `lib.multi.exit`），
        **不用**「取消」：「取消」在弹窗语境里意味着放弃本次操作，而这里
        只是退出选择模式，已经生效的启用 / 禁用 / 删除都不会回滚。
        """
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")

        # 书库：保留退出按钮，绑定模式切换
        self.assertIn('id="libCancelBtn"', html)
        lib_block = js.split('$("#libCancelBtn").onclick', 1)[1].split('$("#libMoveBtn")', 1)[0]
        self.assertIn("state.libMulti = false", lib_block)
        self.assertIn("state.libSelected.clear()", lib_block)
        self.assertNotIn("classList.remove", lib_block)

        # 词条：退出按钮存在，等价于再点一次工具栏「多选」
        self.assertIn('id="multiCancel"', html)
        multi_block = js.split('$("#multiCancel").onclick', 1)[1].split('$("#checkAll")', 1)[0]
        self.assertIn('$("#entryMultiBtn").click()', multi_block)
        self.assertNotIn("classList.remove", multi_block)

        # 文案：两处都是「退出多选」，不再是「取消多选 / 取消」
        self.assertIn('id="multiCancel" data-i18n="entries.multiExit"', html)
        self.assertIn('id="libCancelBtn" data-i18n="lib.multi.exit"', html)
        self.assertNotIn('data-i18n="entries.multiCancel"', html)
        self.assertNotIn('data-i18n="common.cancel">取消</button>\n      </div>\n      <div class="drag-hint"', html)

    def test_danger_confirmation_keeps_a_text_cancel(self):
        """危险操作确认框保留文字「取消」。

        确认框的「取消」表达的是「否定这个操作」而非「关闭窗口」，与表单弹窗
        的 × 不是一回事；两个明确按钮能降低误触删除的概率。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        confirm_block = js.split("function askConfirm(", 1)[1].split("function askPrompt(", 1)[0]
        self.assertIn('data-act="cancel"', confirm_block)
        self.assertIn('data-act="ok"', confirm_block)
        self.assertIn('$("#modal [data-act=cancel]").onclick = () => m.close();', confirm_block)
        # 且它不带右上角 ×（避免出现两个等价的取消入口）
        self.assertNotIn("close: true", confirm_block)

    def test_match_test_reason_labels_exist_for_every_reason(self):
        """12 个诊断原因都必须能在中英词典里查到，否则界面会显示原始 key。"""
        i18n = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")
        block = self._match_test_block()
        reasons_block = block.split("const MT_MISS_REASONS = [", 1)[1].split("];", 1)[0]
        reasons = [token.strip().strip('"') for token in reasons_block.split(",") if token.strip()]
        self.assertEqual(len(reasons), 12)
        self.assertIn("invalid_regex", reasons)
        for reason in reasons:
            self.assertEqual(i18n.count(f'"miss.{reason}"'), 2, f"miss.{reason} needs zh+en")
        for key in ("matchTest.skipped.disabled", "matchTest.skipped.missing",
                    "matchTest.skipped.damaged", "matchTest.skipped.no_entries",
                    "matchTest.render.outlet",
                    "matchTest.render.unknown_position"):
            self.assertEqual(i18n.count(f'"{key}"'), 2, f"{key} needs zh+en")

    def test_damaged_files_show_a_warning_bar(self):
        """损坏文件只能提示，不能拖垮整页，也不能提供删除/自动修复。

        以前一本坏书会让 `refreshAll()` 整体 reject，`boot()` 直接把
        `document.body` 换成一行红字，用户连其他书都看不到。
        """
        html = (ROOT / "views/worldinfo/index.html").read_text(encoding="utf-8")
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        css = (ROOT / "views/worldinfo/style.css").read_text(encoding="utf-8")
        i18n = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")

        # 常驻容器在书库内、搜索框之下、列表之上
        self.assertIn('id="libDamaged"', html)
        self.assertLess(html.index('id="libSearch"'), html.index('id="libDamaged"'))
        self.assertLess(html.index('id="libDamaged"'), html.index('id="libTree"'))
        # 默认隐藏，由脚本按清单决定是否显示
        self.assertIn('<div class="lib-damaged" id="libDamaged" hidden></div>', html)

        # 必须串行拉取：并发会更早返回的书单响应漏掉后一个文件的损坏状态
        refresh = js.split("async function refreshAll()", 1)[1].split("// 损坏文件清单", 1)[0]
        self.assertIn("await refreshDamaged();", refresh)
        self.assertIn('bridge.apiGet("damaged")', js)
        self.assertIn("state.damaged", js)
        self.assertIn("renderDamageWarning", js)

        # 只提示：不提供删除或自动修复入口
        damage_block = js.split("function renderDamageWarning()", 1)[1].split("function ", 1)[0]
        self.assertNotIn("apiPost", damage_block)
        self.assertNotIn("delete", damage_block)
        self.assertIn("lib.damagedTitle", damage_block)
        self.assertIn("lib.damagedHint", damage_block)

        # 文案中英都得有
        for key in ("lib.damagedTitle", "lib.damagedHint"):
            self.assertEqual(i18n.count(f'"{key}"'), 2, f"{key} needs zh+en")

        # 样式：警告条可滚动，折叠书库时隐藏
        self.assertIn(".lib-damaged{", css)
        self.assertIn(".library.collapsed .lib-damaged{display:none}", css)

    def test_refresh_damaged_keeps_previous_hint_on_failure(self):
        """F4：健康接口失败时不能把已经显示的警告条清掉。

        注释写着「保留上一次的提示」，旧代码却在 catch 里执行
        `state.damaged = []` —— 一次网络抖动就会让用户以为文件自己修好了。

        F-5 起 `refreshDamaged()` 从 `async function` 改成返回共享 Promise 的
        普通函数（并发调用复用同一轮请求），所以这里按函数名定位、不依赖
        `async` 前缀。
        """
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        block = js.split("function refreshDamaged()", 1)[1].split(
            "function renderDamageWarning", 1
        )[0]
        catch_block = block.split("} catch (err) {", 1)[1].split("}", 1)[0]
        self.assertNotIn("state.damaged = []", catch_block)
        self.assertIn("renderDamageWarning();", block)

    def test_match_test_renders_invalid_regex_warnings(self):
        """坏正则会回退成字面量，可能仍然命中，所以必须独立于「未生效」展示。"""
        block = self._match_test_block()
        self.assertIn("result.warnings", block)
        self.assertIn("matchTest.warnings", block)
        self.assertIn("matchTest.invalidRegex", block)
        # warnings 必须在「未生效条目」之前，否则用户会误以为它们没生效
        self.assertLess(block.index("matchTest.warnings"), block.index("matchTest.blocked"))

    def test_drag_reorders_only_the_target_group(self):
        """BUG-9：同组拖动不该重排全库，也不该多写一次盘。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        block = js.split("async function moveBookNear(", 1)[1].split("async function reorderGroup", 1)[0]
        # 只在目标分组/顶层内重排
        self.assertIn("(b.group_id || null) === groupId", block)
        self.assertNotIn(".filter((b) => b.id !== srcId).sort(", block)
        # 同组时不调用 books/move
        self.assertIn("if (prevGroupId !== groupId)", block)
        move_index = block.index('bridge.apiPost("books/move"')
        guard_index = block.index("if (prevGroupId !== groupId)")
        self.assertLess(guard_index, move_index)

    def test_drawer_and_editor_state_controls(self):
        """BUG-12：抽屉逻辑标签与常驻/启用开关的相互影响。"""
        js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")
        i18n = (ROOT / "views/worldinfo/i18n.js").read_text(encoding="utf-8")

        # 1. 抽屉里的触发逻辑走 i18n，不再显示原始数字
        self.assertIn("logicLabel(entry.selectiveLogic)", js)
        self.assertNotIn('esc(entry.selectiveLogic || "AND ANY")', js)
        self.assertIn("const LOGIC_KEYS = [", js)
        for key in ("logic.andAny", "logic.notAll", "logic.notAny", "logic.andAll"):
            self.assertEqual(i18n.count(f'"{key}"'), 2, key)

        # 2. 取消常驻只写 constant：开启时 disable=false 是对的（常驻意味着启用），
        #    关闭时不能再顺手把已禁用的条目启用。
        constant_block = js.split('$("#dConstant").onclick', 1)[1].split("};", 1)[0]
        self.assertIn(": { constant: false }", constant_block)
        self.assertEqual(constant_block.count("disable: false"), 1, constant_block)

        # 3. 启用开关只在 V2 书里写 enabled，避免污染普通 ST JSON
        enable_row = js.split('{ id: "eEnable"', 1)[1].split("{ id: \"eConstant\"", 1)[0]
        self.assertIn("if (bookIsV2()) d.enabled = v;", enable_row)

        # 4. 开启常驻要同步启用开关的视觉状态
        constant_row = js.split('{ id: "eConstant"', 1)[1].split("] },", 1)[0]
        self.assertIn('document.getElementById("eEnable")', constant_row)
        self.assertIn('"switch on"', constant_row)

        # 5. 错误文案不再复用「保存顺序失败」
        self.assertIn("toast.bookToggleFailed", js)
        self.assertEqual(i18n.count('"toast.bookToggleFailed"'), 2)


class ModalCloseUnifiedTests(unittest.TestCase):
    """P2-3 / P2-4：关窗必须只走一个出口，且该出口要停轮询 + 作废令牌。

    关窗有三条路径（右上角 X、Esc、点遮罩背景）。旧实现里只有 X 走
    ``modal().close()`` 顺带停了向量轮询，Esc / 遮罩直接 ``classList.remove("open")``：

    * ``state.vectorBuilding`` 停在 ``true`` → 重开设置页后构建按钮显示可点
      （``busy`` 取服务端 ``build.running``），但点击被本地标志永久吞掉；
    * ``modalOpenSeq`` 不递增 → ``panelAlive()`` 仍成立，在途的
      ``Promise.all`` / ``POST vector/build`` 回调继续写隐藏 DOM 并重启轮询。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "views/worldinfo/app.js").read_text(encoding="utf-8")

    def test_single_close_helper_exists_and_stops_polling(self):
        self.assertIn("function closeModalMask()", self.js)
        block = self.js.split("function closeModalMask()", 1)[1].split("\n  }\n", 1)[0]
        self.assertIn('remove("open")', block)
        self.assertIn("stopVectorPolling()", block)
        # 递增令牌是让在途回调失配的唯一手段。
        self.assertIn("modalOpenSeq += 1", block)

    def test_no_raw_mask_close_remains(self):
        """除 closeModalMask 内部外，不得再有裸 ``remove("open")`` 关弹窗。"""
        # 把 closeModalMask 的函数体挖掉，剩下的代码里不该再出现遮罩关窗。
        body = self.js.split("function closeModalMask()", 1)[1].split("\n  }\n", 1)[0]
        rest = self.js.replace(body, "", 1)
        for pattern in (
            'modalMask.classList.remove("open")',
            'modalLayer.classList.remove("open")',
            '$("#modalMask").classList.remove("open")',
        ):
            self.assertNotIn(
                pattern, rest,
                f"仍有绕过 closeModalMask 的裸关窗：{pattern}",
            )

    def test_esc_and_mask_click_use_helper(self):
        self.assertIn("closeModalMask();", self.js)
        # 遮罩点击监听器也必须走它。
        mask_line = [
            line for line in self.js.splitlines()
            if '#modalMask").addEventListener("click"' in line
        ]
        self.assertTrue(mask_line, "找不到遮罩点击监听器")
        self.assertIn("closeModalMask()", mask_line[0])

    def test_modal_close_uses_helper(self):
        block = self.js.split("const handle = {", 1)[1].split("};", 1)[0]
        self.assertIn("closeModalMask()", block)
        self.assertNotIn('mask.classList.remove("open")', block)

    def test_build_click_resets_state_when_panel_closed(self):
        """``await apiPost("vector/build")`` 返回后必须认存活守卫。"""
        block = self.js.split('btn.onclick = async () => {', 1)[1].split("\n      };", 1)[0]
        self.assertIn('await bridge.apiPost("vector/build"', block)
        self.assertIn("panelAlive()", block)
        self.assertIn("state.vectorBuilding = false", block)
        # 守卫必须排在 startPolling() **语句**之前，否则等于没加。
        # 注意用带缩进的整行匹配：注释里也会出现 "startPolling()" 这个词。
        guard = block.index("if (!panelAlive())")
        poll = block.index("\n        startPolling();")
        self.assertLess(guard, poll, "存活守卫必须排在 startPolling() 之前")

    def test_build_failure_repaints_button(self):
        """构建请求失败后必须立刻复原按钮，不能卡在「正在构建」。

        `btn.onclick` 开头就把按钮设成 `disabled = true` + 「正在构建」。
        失败分支若只复位 `state.vectorBuilding` 就 `return`，按钮会停在灰掉的
        「正在构建」态 —— 用户看到失败 toast 却点不动按钮，只能关窗重开。

        （早先没有 `return`，靠继续走 `startPolling()` 顺带刷新面板复原；
        加了存活守卫后那条路径被截断，所以必须在 catch 里显式 `repaintVectorPanel()`。）
        """
        block = self.js.split('btn.onclick = async () => {', 1)[1].split("\n      };", 1)[0]
        # 切出 catch 分支：从 `catch (err) {` 到它内部那次 `return;`
        catch_at = block.index("} catch (err) {")
        reset_at = block.index("state.vectorBuilding = false;", catch_at)
        return_at = block.index("return;", reset_at)
        catch_block = block[catch_at:return_at]

        self.assertIn(
            "repaintVectorPanel()",
            catch_block,
            "失败分支没有重绘面板，按钮会卡在「正在构建」",
        )
        self.assertIn("toast(", catch_block, "失败仍要提示用户")

        # 顺序：先复位状态，再重绘 —— 反过来的话重绘时 busy 还是 true，白画一次。
        self.assertLess(
            block.index("state.vectorBuilding = false;", catch_at),
            block.index("repaintVectorPanel()", catch_at),
            "必须先把 state.vectorBuilding 复位再重绘，否则重绘出来仍是禁用态",
        )

    def test_promise_all_then_uses_panel_alive(self):
        block = self.js.split("]).then(() => {", 1)[1].split("});", 1)[0]
        self.assertIn("panelAlive()", block)
        self.assertNotIn("openedSeq !== modalOpenSeq", block)


if __name__ == "__main__":
    unittest.main()
