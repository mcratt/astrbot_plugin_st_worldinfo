"""设置字段三处对齐：`_conf_schema.json`（AstrBot 原生配置页）/
`core/storage.DEFAULT_SETTINGS` / `views/worldinfo/app.js`（WebUI 设置面板）。

为什么需要这个测试：这三处各自独立维护，任何一处新增字段而忘记另两处，
用户就会遇到「原生配置页有这个开关、WebUI 里找不到」或者反过来的情况 ——
表现为「设置改了没生效」，实际是改的是两个不同的键。顺序漂移同样有害：
同一个设置项在两个页面出现在不同位置，排查时极易看漏。
"""
import json
import pathlib
import re
import unittest

from core.storage import DEFAULT_SETTINGS

ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_JS = ROOT / "views" / "worldinfo" / "app.js"
SCHEMA = ROOT / "_conf_schema.json"

# 渲染变量名 → 设置键。除了行内 `chk/num/sel/card("key", ...)` 之外，
# 有两块是先用 const 拼好再插值的（会话勾选列表、向量面板），要显式映射。
_SEL_VARS = {
    # 会话勾选列表：卡片本体是 scopeListCard（内部 data-key=default_scope_umos）。
    "scopeListCard": "default_scope_umos",
}


def _webui_keys_in_order() -> list[str]:
    """按 WebUI 设置网格的**渲染顺序**返回设置键。

    顺序 = 网格模板里各插值出现的位置。行内调用
    （`${chk("key", ...)}` / `num` / `sel` / `card`）直接取第一个参数；
    `const` 拼好的整块（`${scopeListCard}`）走 `_SEL_VARS` 映射。
    向量状态块 `${vectorPanel}` 不对应任何设置键，跳过。
    """
    js = APP_JS.read_text(encoding="utf-8")
    start = js.index('<div class="settings-grid">')
    end = js.index("</div>\n      </div>", start)
    fragment = js[start:end]

    items: list[tuple[int, str]] = []
    for match in re.finditer(
        r'\$\{(?:chk|num|sel|card)\("([a-z_]+)"', fragment
    ):
        items.append((match.start(), match.group(1)))
    for match in re.finditer(r"\$\{(" + "|".join(_SEL_VARS) + r")\}", fragment):
        items.append((match.start(), _SEL_VARS[match.group(1)]))
    items.sort()
    return [key for _pos, key in items]


class SettingsFieldsAlignedTests(unittest.TestCase):
    def setUp(self):
        self.schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        self.default = list(DEFAULT_SETTINGS)
        self.webui = _webui_keys_in_order()

    def test_webui_renders_every_key(self):
        # WebUI 必须覆盖全部设置键：少一个就是「原生页能改、WebUI 改不了」。
        missing = [key for key in self.default if key not in self.webui]
        self.assertEqual(missing, [], f"WebUI 设置面板缺少字段：{missing}")

    def test_webui_has_no_unknown_key(self):
        extra = [key for key in self.webui if key not in DEFAULT_SETTINGS]
        self.assertEqual(extra, [], f"WebUI 渲染了后端不认识（或已删除）的键：{extra}")

    def test_schema_and_defaults_share_the_same_key_set(self):
        self.assertEqual(set(self.schema), set(DEFAULT_SETTINGS))

    def test_defaults_order_matches_schema_order(self):
        # AstrBot 原生配置页按 schema 的键顺序渲染，所以 DEFAULT_SETTINGS
        # 的顺序必须与它逐位一致，否则两个页面的分组/顺序会整体错位。
        self.assertEqual(self.default, list(self.schema))

    def test_webui_order_matches_schema_order(self):
        # WebUI 两列网格是「按写下的顺序填充」，所以顺序必须与 schema 一致。
        self.assertEqual(self.webui, list(self.schema))

    def test_default_scope_fields_present(self):
        # 这两个键此前只在原生配置页存在、WebUI 完全没有。
        for key in ("default_scope_mode", "default_scope_umos"):
            self.assertIn(key, self.webui)
            self.assertIn(key, self.schema)


# 只有标签、没有独立说明行的设置项。列在这里 = 已确认「标签本身已足够自解释」。
# 新增设置项若不带说明行，必须显式决定是否加进这里，否则测试会红 —— 这样
# 「原生配置页写了长说明、WebUI 一个字都没有」这类漂移不可能被静默放过。
# 只有标签、没有独立说明行的设置项。现在**所有** 28 个键都有说明行，
# 白名单保留为空集但保留机制：将来若某个键确实只需要标题，显式加进这里。
_LABEL_ONLY_KEYS = frozenset()


class SchemaTitleHintSplitTests(unittest.TestCase):
    """原生配置页的「加粗标题 + 独立一行说明」结构。

    宿主前端的渲染契约（来自 webui/assets 里的共享 schema 渲染器）::

        <div class="config-title">{description}</div>       ← 加粗标题
        <div class="config-hint">
          {obvious_hint && hint ? <span>‼️</span> : null}   ← 只负责插图标
          <span innerHTML={hint} />                          ← 说明，始终渲染
        </div>

    所以正确做法是 ``description`` 放短标题、``hint`` 放说明，**不带**
    ``obvious_hint`` —— 带上就会在每条说明前面多一个 ‼️。
    """

    def setUp(self):
        self.schema = json.loads(SCHEMA.read_text(encoding="utf-8"))

    def test_every_key_has_title_and_hint(self):
        missing = [
            key for key, meta in self.schema.items()
            if not isinstance(meta, dict)
            or not str(meta.get("description") or "").strip()
            or not str(meta.get("hint") or "").strip()
        ]
        self.assertEqual(missing, [], f"这些键缺少 description 或 hint：{missing}")

    def test_no_key_uses_obvious_hint(self):
        # obvious_hint 的唯一作用就是给说明加 ‼️ 图标；我们要的是不加粗说明，
        # 所以一个都不该有。
        offenders = [
            key for key, meta in self.schema.items()
            if isinstance(meta, dict) and "obvious_hint" in meta
        ]
        self.assertEqual(offenders, [], f"这些键带了 obvious_hint（会显示 ‼️）：{offenders}")

    def test_titles_are_short(self):
        # 说明已挪到 hint，标题若仍然很长，就会在加粗行里跟控件抢宽度。
        # 阈值 30：实测最长标题是「展开 {{user}} / {{char}} 宏」(24 字)，
        # 而真实说明都在 190 字以上 —— 两者区分度很大，30 既容纳合理标题，
        # 又能抓住「把说明塞回 description」的回归。
        too_long = {
            key: meta["description"]
            for key, meta in self.schema.items()
            if isinstance(meta, dict) and len(str(meta.get("description") or "")) > 30
        }
        self.assertEqual(too_long, {}, f"标题过长（说明应放 hint）：{too_long}")

    def test_hint_is_not_duplicating_title(self):
        # hint 不该是 description 的复制粘贴 —— 那等于没有说明。
        duplicated = [
            key for key, meta in self.schema.items()
            if isinstance(meta, dict)
            and str(meta.get("hint") or "").strip() == str(meta.get("description") or "").strip()
        ]
        self.assertEqual(duplicated, [], f"这些键的 hint 与 description 完全相同：{duplicated}")


class SettingsDescriptionCoverageTests(unittest.TestCase):
    """`_conf_schema.json` 的 description 在 WebUI 必须有对应说明。"""

    def setUp(self):
        self.schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        self.js = APP_JS.read_text(encoding="utf-8")
        self.i18n = (ROOT / "views" / "worldinfo" / "i18n.js").read_text(encoding="utf-8")
        start = self.js.index('<div class="settings-grid">')
        end = self.js.index("</div>\n      </div>", start)
        self.fragment = self.js[start:end]

    def _zh_dict(self) -> dict[str, str]:
        src = self.i18n
        zh_start = src.index("zh: {")
        en_start = src.index("en: {")
        block = src[zh_start:en_start]
        out = {}
        for match in re.finditer(r'"([\w.]+)"\s*:\s*"((?:[^"\\]|\\.)*)"', block):
            out[match.group(1)] = match.group(2).replace('\\"', '"').replace("\\\\", "\\")
        return out

    def _hint_refs(self) -> set[str]:
        """`openSettings()` 里被渲染成说明行的 i18n 键。

        不能只扫 settings-grid 片段：说明行是 `const depthHint = ...` 在上部
        定义、网格里用 `${depthHint}` 插值的，`T()` 调用不在网格片段内。
        """
        start = self.js.index("function openSettings()")
        end = self.js.index('$("#settingsBtn").onclick', start)
        return set(re.findall(r'T\("(settings\.[\w]+Hint)"\)', self.js[start:end]))

    def test_every_key_has_hint_or_is_whitelisted(self):
        zh = self._zh_dict()
        # hint 键 -> 覆盖的设置键（靠词条命名无法 1:1 反推，用显式映射）
        hint_to_key = {
            "settings.enabledHint": "enabled",
            "settings.scanDepthHint": "scan_depth",
            "settings.recursiveHint": "recursive",
            "settings.maxRecursionHint": "max_recursion_steps",
            "settings.delayPolicyHint": "delay_scan_policy",
            "settings.budgetHint": "budget_chars",
            "settings.prioritizeHint": "prioritize_inclusion",
            "settings.groupScoringHint": "group_scoring",
            "settings.includeNamesHint": "include_names",
            "settings.namePrefixHint": "name_prefix_mode",
            "settings.positionHint": "respect_position_order",
            "settings.caseHint": "case_sensitive_keys",
            "settings.wholeHint": "match_whole_words",
            "settings.sourceTagsHint": "show_source_tags",
            "settings.insertionHint": "insertion_strategy",
            "settings.alertOverflowHint": "alert_on_overflow",
            "settings.minActivationsHint": "min_activations",
            "settings.minActivationsDepthHint": "min_activations_depth_max",
            "settings.stSeparatorHint": "use_st_message_separator",
            "settings.expandMacrosHint": "expand_basic_macros",
            "settings.vectorEnabledHint": "vector_enabled",
            "settings.vectorProviderHint": "vector_provider_id",
            "settings.vectorThresholdHint": "vector_threshold",
            "settings.vectorMaxHitsHint": "vector_max_hits",
            "settings.maxImportHint": "max_import_mb",
            "settings.regexCacheHint": "regex_cache_size",
            "settings.defaultScopeHint": "default_scope_mode",
            "settings.defaultScopeTargetsHint": "default_scope_umos",
        }
        refs = self._hint_refs()
        documented = {hint_to_key[r] for r in refs if r in hint_to_key}
        undocumented_refs = [r for r in refs if r not in hint_to_key]
        self.assertEqual(undocumented_refs, [], f"说明行引用了未登记的键：{undocumented_refs}")
        gap = [
            key for key in self.schema
            if key not in documented and key not in _LABEL_ONLY_KEYS
        ]
        self.assertEqual(
            gap, [],
            f"这些设置项在原生配置页有描述、WebUI 没有说明行也没进白名单：{gap}",
        )

    def test_hint_entries_exist_in_both_languages(self):
        zh = self._zh_dict()
        refs = self._hint_refs()
        self.assertTrue(refs, "设置面板没有渲染任何说明行")
        missing_zh = sorted(r for r in refs if r not in zh)
        self.assertEqual(missing_zh, [], f"zh 缺失词条：{missing_zh}")
        en_block = self.i18n[self.i18n.index("en: {"):]
        missing_en = sorted(r for r in refs if f'"{r}"' not in en_block)
        self.assertEqual(missing_en, [], f"en 缺失词条：{missing_en}")

    def test_name_prefix_hint_documents_all_modes(self):
        # 这个键的 description 有 150+ 字讲四个模式的差别；WebUI 缺说明是
        # 实打实的「说明不对齐」，用户看不出 role 模式会误触发英文关键词。
        zh = self._zh_dict()
        hint = zh.get("settings.namePrefixHint", "")
        for token in ("自动", "名称", "角色", "不加前缀"):
            self.assertIn(token, hint, f"来源前缀说明缺少模式：{token}")


class SettingsGridLayoutTests(unittest.TestCase):
    """设置面板的版式契约：**每个参数一张卡片**、标题加粗、说明独立一行不加粗。

    版式与 AstrBot 原生配置页对齐（原生是 `description` 当加粗标题、
    `hint`+`obvious_hint` 当下方普通字说明）。卡片外观与「向量索引状态」块
    用同一套视觉语言（细边框 + 圆角 + 浅底）。
    """

    def setUp(self):
        self.css = (ROOT / "views" / "worldinfo" / "style.css").read_text(encoding="utf-8")
        self.js = APP_JS.read_text(encoding="utf-8")

    def test_grid_is_single_column(self):
        # 说明文字普遍较长，两列会把每张卡片压到 ~350px，中文说明碎成很多短行。
        self.assertIn(".settings-grid{display:grid;grid-template-columns:1fr;", self.css)

    def test_each_item_is_a_bordered_card(self):
        # 「每个参数那加一个类似重建向量索引外圈那个框」——与 .vector-panel 同款。
        self.assertIn(".settings-card{display:flex;flex-direction:column;", self.css)
        self.assertIn("border:1px solid var(--line);border-radius:8px", self.css)

    def test_title_is_bold_and_hint_is_not(self):
        # 只有标题加粗；说明必须显式 `font-weight` 继承正常（不加粗）。
        self.assertIn(".settings-card-title{font-size:12px;font-weight:600", self.css)
        hint_rule = self.css[self.css.index(".settings-card-hint{"):]
        hint_rule = hint_rule[: hint_rule.index("}")]
        self.assertNotIn("font-weight:600", hint_rule, "说明文字不得与标题一样加粗")
        self.assertNotIn("font-weight:bold", hint_rule)
        self.assertIn("color:var(--faint)", hint_rule)

    def test_hint_preserves_line_breaks(self):
        # schema 的 hint 里用 \n 分段（如 safe：… / st_release：…），
        # 没有 pre-line 会被挤成一大段。
        hint_rule = self.css[self.css.index(".settings-card-hint{"):]
        hint_rule = hint_rule[: hint_rule.index("}")]
        self.assertIn("white-space:pre-line", hint_rule)

    def test_card_builder_shared(self):
        # 卡片必须由一个 helper 生成，否则每个调用点各写一份版式会漂移。
        self.assertIn("const card = (key, label, control, hint) =>", self.js)
        self.assertIn("settings-card-title", self.js)
        self.assertIn("settings-card-hint", self.js)

    def test_no_legacy_label_based_grid_rules(self):
        # 旧版用 `.settings-grid > label` 两列子网格，已整体废弃。
        # 若又出现，说明有人回退了一半。
        self.assertNotRegex(
            self.css,
            r"\.settings-grid\s*>\s*label\s*\{",
            "旧的两列 label 网格规则不应再出现",
        )

    def test_no_bare_hint_div_in_settings_grid(self):
        start = self.js.index('<div class="settings-grid">')
        end = self.js.index("</div>\n      </div>", start)
        self.assertNotIn('<div class="hint">', self.js[start:end])
        self.assertNotIn('class="field-hint" style="grid-column:1/-1"', self.js[start:end])

    def test_settings_modal_is_wide(self):
        # 单列卡片仍需要足够宽度，否则长说明换行过多。
        self.assertIn(".modal.wide{width:min(760px,94vw)}", self.css)
        self.assertIn("{ close: true, wide: true }", self.js)


class VectorProviderSelectTests(unittest.TestCase):
    """向量服务商下拉的 `<option>` 列表必须由**同一个函数**生成。

    P2-1 的历史 bug：`openSettings()` 同步渲染时给「已保存但宿主列表里没有」
    的服务商补了一项（提示它已失效），而 `wireVectorPanel()` 异步刷新列表后
    重绘 select 时另写了一份、漏掉该项。结果弹窗打开几十毫秒后那一项凭空
    消失，用户点保存就把 `vector_provider_id` 静默洗成 `""`。
    """

    def setUp(self):
        self.js = APP_JS.read_text(encoding="utf-8")

    def test_shared_builder_exists(self):
        self.assertIn("function buildProviderOptions(", self.js)

    def test_both_call_sites_use_the_shared_builder(self):
        # 同步渲染（模板字符串里）与异步重绘各一次。
        calls = self.js.count("buildProviderOptions(")
        # 一次定义 + 至少两次调用
        self.assertGreaterEqual(calls, 3, "buildProviderOptions 未被两处共用")

    def test_no_duplicated_option_construction(self):
        # 「失效服务商」那一项的文案只能出现一次（在共用函数里）。
        # 出现两次说明又有人复制了一份 option 构建实现。
        # 只统计 `<option ...>` 行：同一词条在状态条的警告文案里也会用到，
        # 那是**不同用途**（提示 vs 下拉项），不算重复。
        option_lines = [
            line for line in self.js.splitlines()
            if "<option" in line and "vector.notFound" in line
        ]
        self.assertEqual(
            len(option_lines), 1,
            f"vector.notFound 被用于多个 option 构建点：{option_lines}",
        )

    def test_builder_keeps_missing_provider(self):
        start = self.js.index("function buildProviderOptions(")
        end = self.js.index("\n  }", start)
        body = self.js[start:end]
        self.assertIn("missing", body)
        self.assertIn("vector.notFound", body)

    def test_async_repaint_preserves_current_selection(self):
        # 异步重绘必须优先保留用户此刻选中的值，而不是无条件回落到已保存设置。
        marker = "// 服务商列表变化后下拉框要重绘"
        start = self.js.index(marker)
        block = self.js[start : start + 900]
        self.assertIn("box.value", block)
        self.assertIn("buildProviderOptions", block)


if __name__ == "__main__":
    unittest.main()
