/* World Info — AstrBot plugin view (real data edition) */
(function () {
  "use strict";

  let bridge = window.AstrBotPluginView;
  const $ = (sel) => document.querySelector(sel);
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  /* ---------------- i18n ---------------- */
  // 词条在 i18n.js；这里只负责查表并把静态 DOM 套用一次。
  // 语言与明暗**不自己记**：插件视图跑在 sandbox iframe 里（不透明源），
  // localStorage 会抛 SecurityError，所以一律跟随 AstrBot 宿主的 locale / isDark。
  const I18N = window.WorldInfoI18n || {
    translate: (_lang, key) => key,
    LANGS: ["zh"],
  };
  function T(key, params) {
    return I18N.translate(state.lang, key, params);
  }
  // 静态标签通过 data-i18n / data-i18n-title / data-i18n-placeholder 驱动，
  // 动态生成的列表在各自 render 函数里调用 T()。
  function applyStaticI18n() {
    document.documentElement.lang = state.lang === "en" ? "en" : "zh-CN";
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      el.textContent = T(el.dataset.i18n);
    });
    document.querySelectorAll("[data-i18n-title]").forEach((el) => {
      el.title = T(el.dataset.i18nTitle);
    });
    document.querySelectorAll("[data-i18n-placeholder]").forEach((el) => {
      el.placeholder = T(el.dataset.i18nPlaceholder);
    });
    syncCollapseBtnTitle();
    renderFollowBadge();
  }

  // 折叠按钮的 tooltip 只有两个状态，且 index.html 里写死了 top.collapse，
  // 所以要在初始化和每次切换后都重新对齐一次（P2-12）。
  function syncCollapseBtnTitle() {
    const btn = $("#collapseBtn");
    if (!btn) return;
    const key = state.libCollapsed ? "top.expand" : "top.collapse";
    btn.dataset.i18nTitle = key;
    btn.title = T(key);
  }

  // 顶栏不再提供语言 / 主题切换：两者都跟随 AstrBot。  // 这个徽标只显示当前跟随到的状态，不可点击、不可聚焦。
  // 语言用「地球 + 右下角 A」（A = Auto，表示跟随宿主而非手动选择）；
  // 明暗用太阳 / 月亮。具体值放在 tooltip 里。
  const FOLLOW_LANG_ICON = '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round">'
    + '<circle cx="7.1" cy="7.1" r="5"/><path d="M2.2 7.1h9.8"/><ellipse cx="7.1" cy="7.1" rx="2.3" ry="5"/>'
    + '<path d="M11.9 13.5l1.7-4 1.7 4M12.5 12.3h2.2"/></svg>';
  const FOLLOW_THEME_ICONS = {
    light: '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"><circle cx="8" cy="8" r="3.1"/><path d="M8 1.4v1.6M8 13v1.6M1.4 8H3M13 8h1.6M3.3 3.3l1.1 1.1M11.6 11.6l1.1 1.1M12.7 3.3l-1.1 1.1M4.4 11.6l-1.1 1.1"/></svg>',
    dark: '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M13.2 10.2A5.6 5.6 0 0 1 5.8 2.8a5.6 5.6 0 1 0 7.4 7.4z"/></svg>'
  };
  function renderFollowBadge() {
    const badge = $("#followBadge");
    if (!badge) return;
    const langLabel = state.lang === "en" ? "English" : "中文";
    const themeKey = state.theme === "dark" ? "dark" : "light";
    const themeLabel = T(themeKey === "dark" ? "top.follow.dark" : "top.follow.light");
    badge.innerHTML = `<span class="follow-icon" data-follow-lang>${FOLLOW_LANG_ICON}</span>`
      + `<span class="follow-icon" data-follow-theme>${FOLLOW_THEME_ICONS[themeKey]}</span>`;
    badge.title = T("top.follow.title", { lang: langLabel, theme: themeLabel });
    badge.setAttribute("aria-label", badge.title);
  }

  const ICONS = {
    copy: '<svg viewBox="0 0 16 16"><rect x="5.2" y="5.2" width="7.6" height="8.6" rx="1.4"/><path d="M3.6 10.4V3.8c0-.8.6-1.4 1.4-1.4h4.6"/></svg>',
    edit: '<svg viewBox="0 0 16 16"><path d="M9.8 2.9l3.3 3.3-7.5 7.5-3.7.4.4-3.7 7.5-7.5z"/><path d="M8.6 4.1l3.3 3.3"/></svg>',
    trash: '<svg viewBox="0 0 16 16"><path d="M2.8 4.4h10.4"/><path d="M6.2 4.4V3.1c0-.5.4-.9.9-.9h1.8c.5 0 .9.4.9.9v1.3"/><path d="M4.3 4.4l.6 8.2c0 .6.5 1 1 1h4.2c.6 0 1-.4 1-1l.6-8.2"/><path d="M6.8 7v4M9.2 7v4"/></svg>'
  };

  // 后端在分页期间检测到结构变化时返回的错误码。
  const REVISION_CONFLICT = "REVISION_CONFLICT";
  // 老版本后端只带中文 message，没有 code，这里两个都认。
  const REVISION_CONFLICT_TEXT = "结构已变化";
  // 损坏文件的错误码（后端 409 DAMAGED_FILE），用于失败后刷新警告条。
  const DAMAGED_FILE = "DAMAGED_FILE";
  const DAMAGED_FILE_TEXT = "损坏";
  function isDamagedError(err) {
    const reason = String(
      (err && (err.code || (err.data && err.data.code) || err.message)) || ""
    );
    return reason.includes(DAMAGED_FILE) || reason.includes(DAMAGED_FILE_TEXT);
  }
  // 任何写接口 / 续页请求失败后统一走这里。
  //
  // 为什么需要它：页面打开后如果某个数据文件被外部改坏，之后的保存 / 排序 /
  // 改设置都会收到 409 DAMAGED_FILE，但书库顶部的损坏警告条只在 reloadBook()
  // 里刷新，用户看不到原因，只会反复收到「保存失败」（P2-15c）。
  // 返回 true 表示「这个错误已经被这里消费」，调用方可以据此决定是否再弹 toast。
  function handleApiError(err) {
    if (isDamagedError(err)) {
      // 不 await：错误提示不该等一次额外的网络往返。
      refreshDamaged();
    }
    return isDamagedError(err);
  }
  // 列表内的多值分隔符跟随语言，避免英文界面出现中文顿号。
  const LIST_SEP = () => (state.lang === "en" ? ", " : "、");
  // 徽章里最多列几个名字。会话名可能是 70+ 字符的 UMO，书库行只有 264px，
  // 列三个以上必然被 CSS 从中间切断（`spica、qq:GroupMe…`），反而看不出还有
  // 几个。所以显式封顶 2 个 + 省略号，完整名单只放在 title 与「生效范围」弹窗。
  const BADGE_NAME_MAX = 2;

  const state = {
    theme: "light",
    lang: "zh",
    books: [],
    groups: [],
    targets: [],
    // AstrBot 人格列表（`/personas` 代理）。`personasAvailable === false`
    // 表示宿主没有 persona_manager，此时无法判定"人格是否存在"，
    // personaDisplayLabel() 一律按存在处理，避免误报缺失。
    personas: [],
    personasAvailable: undefined,
    // 宿主嵌入服务商（`/embedding/providers` 代理）。`embeddingAvailable === false`
    // 表示宿主没有该接口；`embeddingProviders` 为空但 available 为 true 时，
    // 提示用户去 AstrBot 里添加一个嵌入服务商。
    embeddingProviders: [],
    embeddingAvailable: undefined,
    embeddingReason: "",
    // 向量索引状态（`/vector/status`）。设置弹窗打开时拉取并渲染状态条。
    vectorStatus: null,
    vectorBuilding: false,
    // 构建进度轮询定时器（闭包外持有，重复打开设置页时先清掉旧的）。
    vectorPollTimer: null,
    // 读不出来的数据文件（相对路径 + 原因），用于书库顶部警告条
    damaged: [],
    activeBookId: null,
    book: null,
    entries: [],
    libCollapsed: false,
    libMulti: false,
    libSelected: new Set(),
    libQuery: "",
    libFilters: new Set(),
    collapsedGroups: new Set(),
    platformIds: [],
    libPageSizeMode: "auto",
    settings: {},
    libPage: 1,
    visibleBooks: [],
    lastBookId: null,
    entryQuery: "",
    entryFilter: "all",
    page: 1,
    pageSize: 50,
    pageSizeMode: "auto",
    entryMulti: false,
    entrySelected: new Set(),
    pageUids: [],
    lastEntryUid: null,
    drawerUid: null,
    fieldSpecs: [],
    partialEnabled: {},
    entryDrag: null,
    drag: null,
    // 分页加载状态：loadToken 递增即表示旧请求作废；revision 用于检测结构变化
    loadToken: 0,
    revision: "",
    loading: null,
    loadError: "",
    fetchLimit: 0,
    // 批量导入防重入（P2-19）
    importing: false,
    // 条目批量启用 / 禁用防重入：请求期间按钮仍可点，连点两下会发两次
    // `entries/bulk`，两次都基于同一份旧快照，后一次覆盖前一次（L-7）。
    bulkBusy: false,
    // 书库多选批量启用 / 禁用防重入（Low-5）
    libBulkBusy: false,
    // 从 ui_state.json 恢复的「上次打开的书」。这里只暂存，**不**直接写
    // activeBookId：refreshAll() 的 Promise.all 是并发的，此刻 books 可能还
    // 是空的；refreshBooks() 发现有 activeBookId 但列表里没有它会当成
    // 「书被外部删了」而清空（并作废在途加载）。boot() 在 books 就绪后才消费。
    pendingActiveBookId: null
  };

  const editor = {
    entry: null, draft: null, initial: "", history: [], index: -1, timer: null,
    renderBlocked: false, isNew: false, bookId: null, saving: false,
    // 保存序号：只有当前这一轮才能解锁 saving（R2-1）。
    saveToken: 0,
  };

  /* ---------------- helpers ---------------- */

  function keyArray(value) {
    if (Array.isArray(value)) return value.map((x) => String(x));
    return String(value || "").split(/[\n,]/).map((x) => x.trim()).filter(Boolean);
  }
  function entryTitle(data) {
    if (data.comment) return String(data.comment);
    const keys = keyArray(data.key);
    return keys[0] || T("entry.untitled", { uid: data.uid ?? "" });
  }
  // 酒馆专用字段只用于导出，不参与 AstrBot 触发；标记完全在前端计算，
  // 既不写入书籍文件，也不改变任何运行时数据。
  // 字段是否“不生效”由后端 core/field_spec.py 通过 fields API 下发，
  // 这里只保留一份离线兜底，避免接口不可用时界面失去提示。
  // label 只是兜底；正常情况下用 field.* 词条按 key 翻译。
  const TAVERN_FALLBACK = [
    { key: "position" }, { key: "depth" }, { key: "role" }, { key: "outletName" },
    { key: "characterFilter" }, { key: "triggers" }, { key: "automationId" },
    // 注意这里**没有** ``vectorized``：它已经在 0.6.0 升为 ``live`` 字段
    // （逐词条控制向量索引与召回），列进「酒馆专用 / 不生效」会产生
    // 「刚勾了向量化，界面却说它不生效」的自相矛盾提示。
    { key: "matchCharacterDescription" },
    { key: "matchCharacterPersonality" }, { key: "matchScenario" },
    { key: "matchPersonaDescription" }, { key: "matchCharacterDepthPrompt" },
    { key: "matchCreatorNotes" },
  ];
  // 后端下发的 label 是中文；英文界面下优先用本地 field.* 词条。
  function fieldLabel(key, fallback) {
    const translated = T(`field.${key}`);
    return translated === `field.${key}` ? (fallback || key) : translated;
  }
  function tavernFieldSpecs() {
    const specs = state.fieldSpecs || [];
    const partialEnabled = state.partialEnabled || {};
    // 与后端 tavern_only_signals 保持一致：noop 始终计入，
    // partial 只在对应开关关闭时计入。
    const ineffective = specs.filter((spec) =>
      spec.effect === "noop" || (spec.effect === "partial" && !partialEnabled[spec.key])
    );
    return ineffective.length ? ineffective : TAVERN_FALLBACK;
  }
  // 与后端 numeric_position() / _field_is_default() 保持同一数值口径：
  // V2 的缺省位置是 after_char / before_system（1），普通 ST 的缺省位置是 before_char（0）。
  function numericPosition(value) {
    if (typeof value === "boolean" || value === undefined || value === null) return null;
    if (typeof value === "number") {
      return Number.isFinite(value) && Number.isInteger(value) ? value : null;
    }
    if (typeof value === "string") {
      const text = value.trim();
      if (text === "before_char") return 0;
      if (text === "after_char" || text === "before_system") return 1;
      if (/^[+-]?[0-9]+$/.test(text)) return Number(text);
    }
    return null;
  }
  function fieldIsDefault(key, entry) {
    const value = entry ? entry[key] : undefined;
    if (key === "position") {
      if ([undefined, null, ""].includes(value)) return true;
      const expected = bookIsV2() ? 1 : 0;
      return numericPosition(value) === expected;
    }
    if (key === "depth") return [undefined, null, "", 4, "4"].includes(value);
    if (key === "role") return [undefined, null, "", 0, "0"].includes(value);
    if (key === "outletName" || key === "automationId") return !String(value || "").trim();
    if (key === "characterFilter") {
      if (value && typeof value === "object") {
        return !(value.isExclude || (value.names || []).length || (value.tags || []).length);
      }
      return !value;
    }
    if (key === "triggers") return !(Array.isArray(value) ? value.length : value);
    return !value;
  }
  function tavernSignals(entry) {
    if (!entry || typeof entry !== "object") return [];
    return tavernFieldSpecs()
      .filter((spec) => !fieldIsDefault(spec.key, entry))
      .map((spec) => fieldLabel(spec.key, spec.label));
  }
  function tavernFlagHtml(entry) {
    const signals = tavernSignals(entry);
    if (!signals.length) return "";
    return `<span class="entry-flag tavern" title="${esc(T("tavern.badgeTitle", { fields: signals.join(LIST_SEP()) }))}">${esc(T("tavern.badge"))}</span>`;
  }
  // ------------------------------------------------------------------
  // 生效范围（会话维度 AND 人格维度）
  //
  // 标签渲染的**唯一真源**在前端。后端只产出原始 scope 数字段，不维护文案
  // （旧的 scope_label 字段全仓零消费者，0.4.3 保持不动但不使用）。
  // ------------------------------------------------------------------
  function scopeDefault() {
    return { mode: "global", target_umos: [], persona_mode: "all", persona_ids: [] };
  }
  // 人格列表按「打开弹窗时」实时拉取：Dashboard 里新建的人格必须立刻可见，
  // 否则会被 personaDisplayLabel() 误标成「已不存在」。
  async function refreshPersonas() {
    try {
      const data = await bridge.apiGet("personas");
      state.personas = (data && data.personas) || [];
      // available === false 表示宿主 AstrBot 没有 persona_manager，或者查询失败。
      // 此时无法判定「人格是否存在」，一律按存在处理，不能误报缺失。
      state.personasAvailable = !(data && data.available === false);
    } catch {
      // 保留上一次成功拉取的结果，避免瞬时网络错误把已选人格误标为缺失
    }
  }
  function personaDisplayLabel(pid) {
    const known = state.personas || [];
    if (!state.personasAvailable || known.some((p) => p.id === pid)) return pid;
    return T("scope.personaMissing", { id: pid });
  }
  // 会话的展示名：优先 targets 里的 display_name，缺了才回退原始 UMO。
  //
  // 与 personaDisplayLabel() 同一个思路 —— 徽章里必须能看出「绑的是哪一个」。
  // 旧写法只给数量（例如「指定会话 · 2」），用户没法把它和抽屉里的会话列表
  // 对上号，也不知道到底是哪两个群。
  function targetDisplayLabel(umo) {
    const known = (state.targets || []).find((x) => x.umo === umo);
    return (known && known.display_name) || umo;
  }
  // 书库 / 分组 / 词条顶端三处的会话名字列表。
  //
  // 只给数量时看不出绑的是哪一个；全给名字又会把 264px 的书库行撑破，
  // 所以默认只列前 BADGE_NAME_MAX 个，其余用省略号收尾，完整名单进 title。
  // `full` 只由 tooltip 调用，那里面不截断。
  function chatBadgeLabels(umoList) {
    return (umoList || []).filter(Boolean).map(targetDisplayLabel);
  }
  // 书库徽章里的人格列表：同样显示**名字**而不是数量。
  // 只显示 `指定人格 · 1` 时，用户看不出到底绑的是谁，也无法和抽屉里的
  // `人格：大肥鱼` 对上号。
  function personaBadgeLabels(pidList) {
    return (pidList || []).filter(Boolean).map(personaDisplayLabel);
  }
  // 名字太多时徽章只会被 CSS 切在中间（`spica、qq:GroupMe…`），读者无法判断
  // 后面还有几个。改成显式封顶：前 N 个 + 省略号，剩下的只能到「生效范围」
  // 弹窗里看 —— 那里是唯一能完整列出全部会话/人格的地方。
  function joinBadgeNames(labels, emptyKey, full) {
    if (!labels.length) return T(emptyKey);
    if (full || labels.length <= BADGE_NAME_MAX) return labels.join(LIST_SEP());
    return labels.slice(0, BADGE_NAME_MAX).join(LIST_SEP()) + "…";
  }
  // 两个维度各自成段、用「 · 」拼接。
  // 「全局 + 指定人格」必须显示成 `全局 · 指定人格 · 大肥鱼` 而不是只显示人格
  // 那一半 —— 只显示一半会让用户看不出会话维度到底是全局还是指定会话。
  //
  // 会话维度同样要给**名字**：只给数量（例如「指定会话 · 2」）时，它与
  // 「全局 · 人格 · 大肥鱼」这种「名字可见」的形式不一致，用户会以为人格
  // 那一维丢了 —— 这正是上一轮人格修复的镜像。
  function scopeText(scope, full) {
    if (!scope) return T("lib.inherit");
    const parts = [
      scope.mode === "selected"
        ? T("lib.selected", {
            names: joinBadgeNames(chatBadgeLabels(scope.target_umos), "lib.nonePicked", full),
          })
        : T("lib.global"),
    ];
    if (scope.persona_mode === "selected") {
      parts.push(
        T("lib.persona", {
          names: joinBadgeNames(personaBadgeLabels(scope.persona_ids), "lib.nonePicked", full),
        })
      );
    }
    return parts.join(" · ");
  }
  function bookScopeText(book, full) {
    if (book && book.scope_source === "group_damaged") {
      // 固定走 i18n 词条：后端 scope_label 恒为中文（真值），用它兜底会让英文
      // 界面永远显示中文。同时保住「scope_label 全仓零消费者」这条既有约定。
      return T("lib.groupDamaged");
    }
    const scope = book.scope_effective || book.scope || scopeDefault();
    if (book.scope_source === "group") {
      // 分组下的书只显示四个字：分组行自己的徽章已经把具体范围列出来了，
      // 每本书再重复一遍既冗长、又必然被 264px 的行宽截成半截。
      // 具体范围不丢，降级到 tooltip（hover 才出现，不占版面）。
      return full
        ? T("lib.followGroup", { scope: scopeText(scope, true) })
        : T("lib.followGroupPlain");
    }
    return scopeText(scope, full);
  }
  function scopeTitle(scope) {
    if (!scope) return T("lib.inherit");
    const chatSel = scope.mode === "selected";
    const personaSel = scope.persona_mode === "selected";
    // 与徽章共用 chatBadgeLabels()：两处各自写一段名字拼接，就会出现
    // 「徽章显示 spica、抽屉显示 webchat:FriendMessage:spica!…」这种分叉。
    //
    // 这里**不封顶**：抽屉与「生效范围」弹窗是用户特意点开来看全部内容的地方，
    // 徽章上的「…」就是把人引到这里的。所以 full=true。
    const chatNames = (emptyKey) => joinBadgeNames(chatBadgeLabels(scope.target_umos), emptyKey, true);
    if (!personaSel) {
      // 未启用人格维度时保持原样：全局生效 / 裸名字列表。
      //
      // 空选必须用 scope.unselected（「指定会话（未选择）」）而不是 lib.nonePicked：
      // 这一支没有外层「会话：」前缀，只留「未选择」会让 bookMeta 变成
      // 「生效范围：未选择」，看不出当前正处于「指定会话」模式。
      return chatSel ? chatNames("scope.unselected") : T("scope.globalTitle");
    }
    // 一旦启用人格维度，会话维度也必须显式写出（哪怕是「全局」），
    // 否则抽屉里只剩「人格：大肥鱼」，看不出会话侧的限制。
    // 这里外层已经有「会话：」前缀，空态用短词条即可，不要重复「指定会话」。
    const chatPart = chatSel
      ? T("scope.titleChats", { list: chatNames("lib.nonePicked") })
      : T("lib.global");
    const personaPart = T("scope.titlePersonas", {
      list: joinBadgeNames(personaBadgeLabels(scope.persona_ids), "scope.personaUnselected", true),
    });
    return `${chatPart} · ${personaPart}`;
  }
  function toast(message) {
    const node = document.createElement("div");
    node.className = "toast";
    node.textContent = message;
    $("#toasts").append(node);
    setTimeout(() => node.remove(), 2600);
  }
  function flash(id) {
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.add("show");
    setTimeout(() => el.classList.remove("show"), 900);
  }
  // 弹窗打开序号。每次 modal() 递增；异步函数在 await 之后比对令牌，
  // 发现已变化就不再写 DOM。否则慢网下「先点 A → 再点 B」，A 迟到的响应会
  // 把 B 的弹窗换掉（P1-6）。
  let modalOpenSeq = 0;

  // **关窗的唯一出口**（P2-3 / P2-4）。
  //
  // 关窗有三条路径：右上角 X、Esc 键、点遮罩背景。旧实现里三条各自
  // `classList.remove("open")`，只有 X 走 `modal().close()` 顺带停了向量轮询。
  // 于是：
  //   * Esc / 遮罩关窗后 `state.vectorBuilding` 停在 `true` —— 再打开设置页时
  //     构建按钮渲染为「可点」（`busy` 取的是服务端 `build.running`），但点击
  //     被 `if (state.vectorBuilding) return;` 永久吞掉，只能刷新页面才好；
  //   * 关窗不递增 `modalOpenSeq`，`panelAlive()` 的令牌校验仍然成立，
  //     在途的 `Promise.all` / `POST vector/build` 回调会继续写隐藏 DOM
  //     并重启 1 秒轮询。
  //
  // 统一到这里：移除 `.open` + 停轮询 + 递增令牌（让在途回调立刻失配）。
  function closeModalMask() {
    const mask = $("#modalMask");
    if (mask) mask.classList.remove("open");
    if (typeof stopVectorPolling === "function") stopVectorPolling();
    // 递增令牌是「作废在途回调」的关键：`panelAlive()` 里的
    // `openedSeq === modalOpenSeq` 立刻变假，异步回来时不会再画隐藏 DOM。
    // `modal()` 在下一次打开时还会再递增一次，两者不冲突。
    modalOpenSeq += 1;
  }

  function modal(html, mount, options) {
    const opts = options || {};
    // 打开新弹窗即作废旧弹窗的一切异步尾巴：停掉可能还在跑的向量轮询，
    // 并把共享的 `state.vectorBuilding` 复位。只递增令牌是不够的 ——
    // `panelAlive()` 能让旧回调不再写 DOM，但 `state` 是跨弹窗共享的，
    // 旧弹窗迟到的请求仍可能把它改成新弹窗不该有的值（r13 P3-2）。
    if (typeof stopVectorPolling === "function") stopVectorPolling();
    const seq = ++modalOpenSeq;
    const mask = $("#modalMask");
    // 统一风格：关闭动作一律是右上角的 X。只对显式声明的弹窗注入，
    // askConfirm 这类危险确认框仍保留底部文字的「取消」，避免误触。
    const closeBtn = opts.close
      ? `<button class="icon-btn modal-x" type="button" title="${esc(T("common.close"))}" aria-label="${esc(T("common.close"))}">×</button>`
      : "";
    $("#modal").innerHTML = closeBtn + html;
    // 宽版弹窗是逐次声明的：设置页字段多、标签长，420px 下两列会互相挤压；
    // 确认框等窄弹窗保持原宽，避免把「删除世界书」的警告文案拉成一长条。
    $("#modal").classList.toggle("wide", !!opts.wide);
    mask.classList.add("open");
    // 关闭也必须认令牌。保存类弹窗的 close() 排在 await 之后，慢网下用户可能
    // 先按 Esc 关掉它、立刻开另一个（新建世界书等），旧请求返回后再关就会把
    // 用户正在输入的新弹窗一起关掉。令牌已经递增过，只有最新那一次能改遮罩。
    //
    // 实际的收口动作统一在模块层 `closeModalMask()`（停轮询 + 递增令牌）。
    const handle = {
      close() {
        if (seq !== modalOpenSeq) return;
        closeModalMask();
      },
    };
    if (closeBtn) {
      const x = $("#modal .modal-x");
      if (x) x.onclick = () => handle.close();
    }
    if (mount) mount(handle);
    return handle;
  }
  function askConfirm(opts) {
    // opts.discard：可选的第三个按钮（危险动作，红色），放在取消与确认之间。
    // 用于「有未保存改动」这类需要「取消 / 放弃 / 保存」三选一的场合。
    const discardBtn = opts.discard
      ? `<button class="btn danger" data-act="discard">${esc(opts.discard)}</button>`
      : "";
    const handle = modal(
      `<h3>${esc(opts.title)}</h3><p>${esc(opts.message)}</p>` +
      `<div class="modal-foot"><button class="btn" data-act="cancel">${esc(T("common.cancel"))}</button>` +
      discardBtn +
      `<button class="btn ${opts.danger ? "danger" : "primary"}" data-act="ok">${esc(opts.ok || T("common.ok"))}</button></div>`,
      (m) => {
        $("#modal [data-act=cancel]").onclick = () => m.close();
        if (opts.discard) {
          $("#modal [data-act=discard]").onclick = () => { m.close(); opts.onDiscard && opts.onDiscard(); };
        }
        $("#modal [data-act=ok]").onclick = () => { m.close(); opts.onOk && opts.onOk(); };
      }
    );
    return handle;
  }
  function askPrompt(opts) {
    return modal(
      `<h3>${esc(opts.title)}</h3><input class="field modal-input" id="promptInput" value="${esc(opts.value || "")}" />` +
      `<div class="modal-foot"><button class="btn primary" data-act="ok">${esc(opts.ok || T("common.ok"))}</button></div>`,
      (m) => {
        const input = $("#promptInput");
        input.focus(); input.select();
        const submit = () => { const v = input.value.trim(); if (!v) return; m.close(); opts.onOk && opts.onOk(v); };
        $("#modal [data-act=ok]").onclick = submit;
        input.onkeydown = (e) => { if (e.key === "Enter") submit(); };
      },
      { close: true }
    );
  }

  /* ---------------- data ---------------- */

  async function refreshGroups() {
    const data = await bridge.apiGet("groups");
    state.groups = data.groups || [];
  }
  async function refreshBooks() {
    const data = await bridge.apiGet("books");
    state.books = data.books || [];
    if (state.activeBookId && !state.books.some((b) => b.id === state.activeBookId)) {
      state.activeBookId = null;
      state.book = null;
      state.entries = [];
      // 必须作废在途的渐进加载：loadRemainingPages() 的 while 循环每轮都读
      // state.activeBookId，不作废的话下一次请求会拼出 id=null 而被后端 400（P1-9）。
      ++state.loadToken;
      state.loading = null;
      state.loadError = "";
      renderLoadingBanner();
      // 当前书被外部删了（另一个标签页 / 手动删文件）：同步记下「已无选中」，
      // 否则下次刷新会拿着失效 id 空转一次才回退。
      scheduleUiStateSave();
      return;
    }
    // 批量移书 / 删分组只刷新列表，当前打开的书不会重新拉取；不在这里对齐，
    // 主视图的范围徽章就会继续显示旧分组的生效范围（R1-3）。
    // 注意只同步范围相关字段：state.book 上的 revision / entry_count 仍属
    // 当前已加载的那一页，用列表项整体替换会把它们冲掉。
    const active = state.book && state.books.find((b) => b.id === state.book.id);
    if (active) {
      state.book.group_id = active.group_id;
      // `active.scope` 是有效范围（含分组）；书自身范围在 `active.book_scope`。
      // 把有效范围写进 state.book.scope 会让 applyBookMeta() 之后再也分不出
      // 「书自身」与「分组继承」，从分组拖回顶层时徐章停在旧分组。
      state.book.scope = ownScopeOf(active);
      if (active.scope_source === "group_damaged") {
        state.book.scope_source = "group_damaged";
        state.book.scope_effective = active.scope || scopeDefault();
      } else {
        const group = state.groups.find((g) => g.id === active.group_id);
        const groupScope = group && group.scope ? group.scope : null;
        state.book.scope_source = groupScope ? "group" : "book";
        state.book.scope_effective = groupScope || state.book.scope;
      }
    }
  }
  async function refreshTargets() {
    const data = await bridge.apiGet("targets");
    state.targets = data.targets || [];
  }
  // 宿主嵌入服务商列表。失败时降级为「不可用」而不是抛错：
  // 旧版 AstrBot 没有这个接口，设置页仍要能正常打开。
  async function refreshEmbeddingProviders() {
    try {
      const data = await bridge.apiGet("embedding/providers");
      state.embeddingProviders = data.providers || [];
      state.embeddingAvailable = data.available !== false;
      state.embeddingReason = String(data.reason || "");
    } catch (err) {
      state.embeddingProviders = [];
      state.embeddingAvailable = false;
      state.embeddingReason = "no_host_api";
    }
  }
  // 向量索引状态。同样失败降级，不影响设置页其它字段。
  async function refreshVectorStatus(bookId) {
    try {
      const query = bookId ? `?book_id=${encodeURIComponent(bookId)}` : "";
      state.vectorStatus = await bridge.apiGet(`vector/status${query}`);
    } catch (err) {
      state.vectorStatus = null;
    }
    return state.vectorStatus;
  }
  // 「结构版本」由后端计算，覆盖条目集合与展示顺序。任何会改变分页结果的
  // 操作都会让旧 revision 作废，避免把不同版本的页面拼在一起。
  function applyBookMeta(book) {
    state.book = book;
    const listed = state.books.find((b) => b.id === state.book.id);
    if (listed && listed.scope_source === "group_damaged") {
      state.book.group_id = listed.group_id;
      state.book.scope_source = "group_damaged";
      state.book.scope_effective = listed.scope || scopeDefault();
      return;
    }
    const group = state.groups.find((g) => g.id === state.book.group_id);
    const groupScope = group && group.scope ? group.scope : null;
    state.book.scope_source = groupScope ? "group" : "book";
    state.book.scope_effective = groupScope || state.book.scope;
  }
  function entryFromPayload(item) {
    return { ...(item.data || {}), uid: item.uid };
  }
  function sortEntriesLocally(entries) {
    // 后端已经排好序返回，这里只保留 ui_order 规则以兼容就地更新后的顺序。
    const uiOrder = Array.isArray(state.book && state.book.ui_order) ? state.book.ui_order : [];
    if (!uiOrder.length) return entries;
    const rank = new Map(uiOrder.map((uid, index) => [String(uid), index]));
    const missing = uiOrder.length + 1;
    return entries
      .map((entry, index) => ({ entry, index }))
      .sort((a, b) => {
        const ra = rank.has(String(a.entry.uid)) ? rank.get(String(a.entry.uid)) : missing;
        const rb = rank.has(String(b.entry.uid)) ? rank.get(String(b.entry.uid)) : missing;
        return ra - rb || a.index - b.index;
      })
      .map((pair) => pair.entry);
  }
  function entryPageSize() {
    const size = state.pageSizeMode === "auto" ? computeEntriesPageSize() : Number(state.pageSize);
    return Math.max(10, Math.min(Number(size) || 50, 200));
  }
  // 抓取页大小在一次加载内必须固定：刷新进度、内容变化或布局抖动都会让
  // 自适应页大小重算，逐页重算就会出现 11 → 160 这种不一致的翻页跨度。
  function fetchPageSize() {
    return Math.min(200, Math.max(entryPageSize(), 50));
  }
  // 首屏只取第一页；剩余条目在后台按顺序补齐，不阻塞界面。
  // opts.waitAll 为 true 时才等全部页（仅测试 / 需要完整列表时用）。
  async function reloadBook(opts = {}) {
    const token = ++state.loadToken;
    state.loading = null;
    state.loadError = "";
    // 上面刚把加载态清空，早退分支也必须把横幅奸掉：否则切到一本不存在 /
    // 损坏的书时，上一本的进度条或重试条会一直挂着（R2-3）。
    if (!state.activeBookId) {
      state.book = null;
      state.entries = [];
      renderLoadingBanner();
      return;
    }
    const limit = fetchPageSize();
    state.fetchLimit = limit;
    let data;
    try {
      data = await bridge.apiGet("book", { id: state.activeBookId, offset: 0, limit });
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      if (token !== state.loadToken) return;
      renderLoadingBanner();
      // 点一本磁盘损坏的书不能让 Promise 静默 reject（原来界面无任何提示）。
      toast(T("toast.loadFailed", { error: (err && err.message) || err }));
      // 这里不再重复调 refreshDamaged()：上面的 handleApiError() 内部已经做了。
      // 上一轮批量补 handleApiError() 时漏看本节原有的这句，曾导致一次 409
      // 打两次 GET damaged（O-5）。
      return;
    }
    if (token !== state.loadToken) return;
    if (!data || !data.book) {
      state.book = null;
      state.entries = [];
      renderLoadingBanner();
      renderEntries();
      return;
    }
    applyBookMeta(data.book);
    // 锁定本轮的 revision：后续续页必须带这个值，否则结构变化时
    // 会把两个版本的页面拼起来（P1-15）。
    const expectedRevision = data.book.revision || data.revision || "";
    state.revision = expectedRevision;
    state.entries = (data.book.entries || []).map(entryFromPayload);
    const pager = data.pagination || { total: state.entries.length, has_more: false, loaded: state.entries.length };
    // revision 必须跟着 loading 一起走：编辑条目会覆写 state.revision，
    // 重试按钮如果读全局值就会带上新版本号，后端校验通过后把两个版本的
    // 分页直接拼起来（P1-8）。
    state.loading = pager.has_more
      ? { loaded: pager.loaded, total: pager.total, revision: expectedRevision }
      : null;
    renderLoadingBanner();
    renderEntries();
    if (pager.has_more) {
      // 不 await：首屏已经可见，续页在后台拉。需要全量时显式传入 waitAll。
      const pending = loadRemainingPages(
        token, state.activeBookId, pager, limit, expectedRevision, opts.waitAll === true,
      );
      if (opts.waitAll) await pending;
    }
  }
  async function loadRemainingPages(token, bookId, pager, limit, expectedRevision, waitAll = false) {
    const pageLimit = limit || state.fetchLimit || fetchPageSize();
    const revision = expectedRevision || "";
    // bookId 必须由调用方锁死：``while`` 每轮都重新读 ``state.activeBookId``
    // 的话，后台删除当前书并触发 refreshBooks() 后下一轮会拼出 id=null（P1-9）。
    const lockedBookId = bookId || state.activeBookId;
    let offset = pager.loaded;
    let total = pager.total;
    try {
      while (offset < total) {
        if (token !== state.loadToken) return;
        let res;
        try {
          res = await bridge.apiGet("book/entries", {
            id: lockedBookId, offset, limit: pageLimit, revision,
          });
        } catch (err) {
          // 这里**不能**调 handleApiError()：下面要么自己处理（revision 冲突 →
          // reloadBook），要么 throw 给外层 catch，外层已经统一处理过一次。
          // 旧写法在这里也调了一次，续页遇 409 DAMAGED_FILE 就会打两次
          // GET damaged（F-4，与 O-5 同一类）。
          //
          // 结构已变化（新增 / 删除 / 拖拽 / 改 order）时后端返回 409，
          // 这里必须放弃本轮分页并重新加载，不能把两个版本的页面拼起来。
          // 同时兼容 err.code 与 err.data.code 两种错误形状。
          const reason = String(
            (err && (err.code || (err.data && err.data.code) || err.message)) || ""
          );
          if (reason.includes(REVISION_CONFLICT) || reason.includes(REVISION_CONFLICT_TEXT)) {
            // 冲突路径不经过外层 catch，所以必须在这里补一次。
            handleApiError(err);
            // 必须透传 waitAll：`createEntry()` 靠它等全量补齐后再跳末页，
            // 冲突重试时丢掉就会停在首页（P2-9）。
            if (token === state.loadToken) await reloadBook({ waitAll });
            return;
          }
          throw err;
        }
        if (token !== state.loadToken) return;
        const page = res.entries || [];
        if (!page.length) break;
        state.entries = state.entries.concat(page.map(entryFromPayload));
        offset += page.length;
        total = (res.pagination && res.pagination.total) || total;
        state.loading = offset < total
          ? { loaded: offset, total, revision }
          : null;
        renderLoadingBanner();
        renderEntries();
      }
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      if (token !== state.loadToken) return;
      state.loading = { loaded: offset, total, revision };
      state.loadError = String((err && err.message) || err);
      renderLoadingBanner();
      return;
    }
    if (token !== state.loadToken) return;
    state.loading = null;
    renderLoadingBanner();
    renderEntries();
  }

  /* ---------------- WebUI 展示偏好（折叠状态） ---------------- */
  //
  // 必须存服务端：本页跑在 sandbox 里（没有 allow-same-origin → 不透明源），
  // localStorage / sessionStorage / document.cookie / indexedDB / caches
  // 实测全部抛 SecurityError；唯一可写的 window.name 在 F5 与「切菜单再回来」
  // 之后都被清空（iframe 被销毁重建）。宿主 bridge 的成员里也没有存储 API。
  //
  // 抖动放在前端：连折 5 个分组只发 1 个请求。**后端不攒** —— 它每次 POST
  // 都立即原子落盘（几百字节），所以内存与磁盘永远一致，插件重载与进程
  // 崩溃都不会丢已确认的状态；唯一丢失窗口是「刚点完、500ms 内插件被重载」。
  const UI_STATE_DEBOUNCE_MS = 500;
  let uiStateTimer = null;

  function applyUiState(raw) {
    const st = raw && typeof raw === "object" ? raw : {};
    // 这里**不**用 state.groups 过滤残留 id：refreshAll() 的 Promise.all 是
    // 并发的，此刻 groups 可能还没到。多留一个已删除的 id 无害（渲染时按 id
    // 匹配，匹配不上就自动展开），而误判成空会让折叠状态整体丢失。
    // 真正的清理放在 uiStatePayload()，那时 groups 一定已就绪。
    const ids = (Array.isArray(st.collapsed_groups) ? st.collapsed_groups : [])
      .filter(
        // 筛选器优先：勾了筛选器却看不到书比「折叠记忆没恢复」更让人困惑。
        (id) => typeof id === "string" && id && !state.libFilters.has(id)
      );
    state.collapsedGroups = new Set(ids);
    if (typeof st.lib_collapsed === "boolean") {
      state.libCollapsed = st.lib_collapsed;
      const lib = $("#library");
      if (lib) lib.classList.toggle("collapsed", state.libCollapsed);
      // 按钮形态始终是 ☰，只有 tooltip 跟状态走；不补这一句会在恢复折叠后
      // 显示「折叠书库」（P2-12 同一处坑）。
      syncCollapseBtnTitle();
    }
    // 上次打开的书：只暂存，由 boot() 在 books 就绪后决定用不用。
    state.pendingActiveBookId = typeof st.active_book_id === "string" && st.active_book_id
      ? st.active_book_id
      : null;
  }

  async function refreshUiState() {
    try {
      const data = await bridge.apiGet("ui_state");
      applyUiState(data && data.state);
    } catch {
      // 拿不到就保持默认（全展开）：UI 偏好失败绝不能阻断页面加载。
    }
  }

  function uiStatePayload() {
    const alive = new Set(state.groups.map((g) => g.id));
    return {
      // 单集合 = 所见即所存。之前试过「用户意图 / 渲染状态」双集合，为了保住
      // 「临时展开不写回」，代价是界面显示的与实际存的不一致 —— 用户折叠 A、
      // 刷新看到 A 展开（因为当前书在 A 里）、切一本书再刷新 A 又收起来了。
      // 那比丢掉一次折叠更糟：设置丢了可见可恢复，界面莫名跳变却不可理解。
      // 所以现在任何一次折叠状态变化（含程序自动展开）都直接写回。
      // 剔除已删除分组的 id：不然「建组 → 折叠 → 删组」会让文件无限增长。
      collapsed_groups: [...state.collapsedGroups].filter((id) => alive.has(id)),
      lib_collapsed: !!state.libCollapsed,
      // 当前打开的书。不存在的 id 由前端在恢复时忽略，后端不校验（避免
      // 两个文件耦合）。没有书时存空串。
      active_book_id: state.activeBookId || "",
    };
  }

  async function saveUiState() {
    try {
      await bridge.apiPost("ui_state/save", uiStatePayload());
    } catch {
      // 尽力而为：写盘失败不弹提示、不阻任何数据操作（后端返回的
      // persisted=false 同理 —— 内存已生效，下次操作会再试一次）。
    }
  }

  function scheduleUiStateSave() {
    if (uiStateTimer) clearTimeout(uiStateTimer);
    uiStateTimer = setTimeout(() => {
      uiStateTimer = null;
      saveUiState();
    }, UI_STATE_DEBOUNCE_MS);
  }

  async function refreshAll() {
    const [settingsRes, fieldsRes] = await Promise.all([
      bridge.apiGet("settings"),
      bridge.apiGet("fields").catch(() => null),
      refreshGroups(), refreshBooks(), refreshTargets(),
      // 必须先于书库渲染拿到人格列表：书库徽章要显示人格**名字**，
      // 且「已不存在」的判定依赖这份清单（拿不到时会按存在处理，不误报）。
      refreshPersonas(),
      // 折叠状态的恢复也必须在这一轮完成：boot() 末尾的 renderLibrary()
      // 若先按「全展开」画一次、再被抖动覆盖，用户会看到可见的闪动。
      refreshUiState(),
      // 嵌入服务商列表与向量状态不阻塞首屏：它们只在设置弹窗里用到，
      // 且旧版宿主没有这些接口（会降级为不可用）。失败不影响其它数据。
      refreshEmbeddingProviders(),
      refreshVectorStatus(),
    ]);
    state.settings = (settingsRes && settingsRes.settings) || {};
    state.fieldSpecs = (fieldsRes && fieldsRes.fields) || [];
    state.partialEnabled = (fieldsRes && fieldsRes.partialEnabled) || {};
    await refreshDamaged();
    if (state.activeBookId) await reloadBook();
  }

  // 损坏文件清单必须等 settings / groups / books / targets 全部读完再拉，
  // 否则并发较早完成的响应会漏报后一个文件。
  // refreshDamaged() 会被 handleApiError() 调用，而 handleApiError() 又会在
  // 识别出 409 DAMAGED_FILE 时调 refreshDamaged()。如果这里再调 handleApiError，
  // 只要 GET damaged 自身失败且错误文本恰好含 "DAMAGED_FILE" / "损坏"，就会
  // 形成 refreshDamaged → handleApiError → refreshDamaged 的无限请求循环（F-5）。
  // handleApiError() 里是不 await 调用，所以不会同步爆栈，而是每轮异步再发一次。
  //
  // 健康探测接口自己失败，只说明「这次没问到」，没有别的动作可做 —— 所以这里
  // 既不转发错误，也用「同一轮请求」闸门合并并发调用：拿到的一定是同一个
  // Promise，既不重复发请求，也不会让 await 的调用方提前继续。
  let damagedInFlight = null;
  function refreshDamaged() {
    if (damagedInFlight) return damagedInFlight;
    damagedInFlight = (async () => {
      try {
        const data = await bridge.apiGet("damaged");
        state.damaged = (data && data.damaged) || [];
      } catch (err) {
        // 健康接口失败不能把整个页面拖下水；保留上一次的提示。
        // 这里刻意不清空 state.damaged：一次网络抖动不该让仍在显示的
        // 损坏警告消失，否则用户会以为文件自己修好了。
        //
        // 不调 handleApiError()：那会递归回到本函数（F-5）。调用方
        // （reloadBook / 各写接口的 catch）本来就已从自己的 err 里拿到
        // 真正的失败原因并弹了 toast。
      }
      damagedInFlight = null;
      renderDamageWarning();
    })();
    return damagedInFlight;
  }

  function renderDamageWarning() {
    const box = $("#libDamaged");
    if (!box) return;
    const items = state.damaged || [];
    if (!items.length) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    const rows = items.map((item) =>
      `<li>${esc(T("lib.damagedRow", { file: String(item.file ?? ""), reason: String(item.reason ?? "") }))}</li>`).join("");
    box.innerHTML = `<b>${esc(T("lib.damagedTitle"))}</b>`
      + `<div>${esc(T("lib.damagedHint"))}</div><ul>${rows}</ul>`;
    box.hidden = false;
  }

  // 保存单条后只用后端返回的对象替换本地那一项，不再重新拉整本世界书。
  // bookId 必须由调用方显式传入：草稿属于哪本书（身份）与当前界面选中哪本书
  // （state.activeBookId）是两件事，切书窗口期两者可能不一致。
  async function postEntry(uid, data, bookId) {
    if (!bookId || bookId !== state.activeBookId) {
      throw new Error(T("editor.switchBlocked"));
    }
    const res = await bridge.apiPost("entry/save", {
      book_id: bookId,
      uid: String(uid),
      entry: { ...data, uid: data.uid ?? uid }
    });
    // 请求期间用户可能已经切到另一本书：此时不得把结果套用到当前列表。
    if (bookId !== state.activeBookId) return res;
    if (res && res.entry) applyLocalEntry(res.entry);
    if (res && res.revision) state.revision = res.revision;
    // 条目已经落盘成功了。列表刷新失败只是显示层问题，不能把它当成
    // 「保存失败」向上抛 —— 外层 saveEditor() 会因此不关编辑器并提示失败，
    // 而磁盘上其实已经写好了（P2-14）。
    try {
      await refreshBooks();
    } catch (refreshErr) {
      handleApiError(refreshErr);
      toast(T("toast.listRefreshFailed", { error: refreshErr.message || refreshErr }));
    }
    renderLibrary();
    renderEntries();
    return res;
  }
  function applyLocalEntry(payload) {
    const entry = entryFromPayload(payload);
    const index = state.entries.findIndex((x) => String(x.uid) === String(entry.uid));
    if (index >= 0) state.entries[index] = { ...state.entries[index], ...entry };
    else state.entries.push(entry);
    state.entries = sortEntriesLocally(state.entries);
    // 渐进加载期间 state.entries 只含已加载页，用它覆盖 entry_count 会把全书
    // 总数改成已加载数；总数只由 reloadBook() 的 pagination 更新。
    if (state.book && !state.loading) state.book.entry_count = state.entries.length;
    if (state.drawerUid && String(state.drawerUid) === String(entry.uid)) renderDrawer();
    return entry;
  }
  function applyLocalEntries(payloads) {
    for (const payload of payloads || []) applyLocalEntry(payload);
  }

  async function reorderEntryNear(srcUid, targetUid, after) {
    if (!state.activeBookId) return;
    // 请求前捕获书 ID：await 期间用户可能已切书，回来时不能再动新书的状态。
    const bookId = state.activeBookId;
    // 乐观更新前先存快照：请求失败时必须回滚，否则界面永久停在未落盘的顺序，
    // 后续拖拽还会基于脏顺序继续提交（P1-3）。
    const prevEntries = state.entries;
    const list = prevEntries.slice();
    const srcIdx = list.findIndex((x) => String(x.uid) === srcUid);
    if (srcIdx < 0) return;
    const [moved] = list.splice(srcIdx, 1);
    const targetIdx = list.findIndex((x) => String(x.uid) === targetUid);
    if (targetIdx < 0) return;
    list.splice(after ? targetIdx + 1 : targetIdx, 0, moved);
    state.entries = list;
    // 拖拽只改变列表显示顺序，绝不触碰触发用的 order 值。
    renderEntries();
    try {
      await bridge.apiPost("entries/reorder", { book_id: bookId, uids: list.map((x) => String(x.uid)) });
      // 成功提示必须放在 await 之后：先弹「顺序已更新」再弹「保存失败」
      // 会让用户以为改动生效了（P2-15b）。
      toast(T("toast.displayOrderUpdated"));
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      if (state.activeBookId !== bookId) return;
      // 回滚到服务端的真实顺序，再报失败。
      state.entries = prevEntries;
      renderEntries();
      toast(T("toast.orderSaveFailed", { error: err.message || err }));
      return;
    }
    // 成功路径同样要守：await 期间切到书 B 后，继续执行 reloadBook() 会打断
    // 书 B 的加载并多打一次无意义的 GET book（F-1）。
    if (state.activeBookId !== bookId) return;
    // 拖拽改写的是 ui_order（结构数据），必须重新取一次结构版本并保持分页一致。
    await reloadBook();
    renderEntries();
    if (state.drawerUid) renderDrawer();
  }

  /* ---------------- library ---------------- */

  function groupOf(book) {
    return state.groups.find((g) => g.id === book.group_id) || null;
  }
  function groupName(id) {
    if (id === "__top") return T("lib.railTop");
    const g = state.groups.find((x) => x.id === id);
    return g ? g.name : "";
  }
  function sortedLibBooks(list) {
    return list.slice().sort((a, b) => (a.order || 0) - (b.order || 0));
  }
  // 筛选 / 搜索时保留分组层级：分组行 + 组内命中的书，不把所有书摊平到一起。
  function filteredLibRows() {
    const q = state.libQuery.trim().toLowerCase();
    const matches = (b) => !q || String(b.name || "").toLowerCase().includes(q);
    const filtersActive = state.libFilters.size > 0;
    const rows = [];
    for (const g of filterGroups()) {
      if (filtersActive && !state.libFilters.has(g.id)) continue;
      const total = state.books.filter((b) => b.group_id === g.id).length;
      const members = sortedLibBooks(state.books.filter((b) => b.group_id === g.id && matches(b)));
      if (q && !members.length) continue;
      rows.push({ type: "group", group: g, count: q ? members.length : total });
      // 搜索命中时不能因为分组折着就把命中的书藏起来：底部分页栏会显示
      // 「0 本」，而分组行里的命中数却写着 N 本，两边自相矛盾且用户无从下手。
      // 只有「纯筛选、无搜索词」时才尊重折叠（那时看到分组头就够了）。
      if (!q && state.collapsedGroups.has(g.id)) continue;
      for (const b of members) rows.push({ type: "book", book: b, group: g });
    }
    const topIncluded = !filtersActive || state.libFilters.has("__top");
    const topTotal = state.books.filter((b) => !b.group_id).length;
    const tops = sortedLibBooks(state.books.filter((b) => !b.group_id && matches(b)));
    if (topIncluded && (!q || tops.length)) {
      rows.push({ type: "label", text: T("lib.topLevelLabel", { count: q ? tops.length : topTotal }), id: "topZone" });
      for (const b of tops) rows.push({ type: "book", book: b, group: null });
    }
    return rows;
  }
  function filterGroups() {
    return state.groups.slice().sort((a, b) => (a.order || 0) - (b.order || 0));
  }
  function updateFilterUI() {
    const active = state.libFilters.size > 0;
    $("#filterBtn").classList.toggle("active", active);
    const parts = [];
    if (state.libFilters.has("__top")) parts.push(T("lib.topLevel"));
    for (const g of filterGroups()) if (state.libFilters.has(g.id)) parts.push(g.name);
    $("#filterBtn").title = active ? T("lib.filterActive", { names: parts.join(LIST_SEP()) }) : T("lib.filter");
  }
  function renderFilterList() {
    const items = [{ id: "__top", name: T("lib.topLevel"), count: state.books.filter((b) => !b.group_id).length }]
      .concat(filterGroups().map((g) => ({ id: g.id, name: g.name, count: state.books.filter((b) => b.group_id === g.id).length })));
    $("#filterList").innerHTML = items.map((item) => `
      <label class="filter-item"><input type="checkbox" data-filter-id="${esc(String(item.id ?? ""))}" ${state.libFilters.has(item.id) ? "checked" : ""}/>
      <span>${esc(item.name)}</span><em>${item.count}</em></label>`).join("");
    $("#filterList").querySelectorAll("[data-filter-id]").forEach((cb) => {
      cb.onchange = () => {
        cb.checked ? state.libFilters.add(cb.dataset.filterId) : state.libFilters.delete(cb.dataset.filterId);
        // 勾筛选器时该分组自动展开（否则「勾了却看不到书」）。这个展开也要
        // 持久化，不然取消筛选后它又收回去，用户会觉得折叠状态在乱跳。
        if (cb.checked) {
          state.collapsedGroups.delete(cb.dataset.filterId);
          scheduleUiStateSave();
        }
        state.libPage = 1;
        updateFilterUI(); renderLibrary();
      };
    });
  }
  function renderLibPager(total, pages) {
    $("#libPageInfo").textContent = T("lib.pagerInfo", { page: state.libPage, pages: Math.max(1, pages), total });
    $("#libPrev").disabled = state.libPage <= 1;
    $("#libNext").disabled = state.libPage >= pages;
  }
  const LIB_ROW_H = { group: 32, book: 50, label: 24 };
  const ENTRY_ROW_H = 38;

  function computeEntriesPageSize() {
    const h = $("#tbody").clientHeight || 0;
    return Math.max(8, Math.floor(h / ENTRY_ROW_H));
  }
  function libRows() {
    const rows = [];
    for (const g of state.groups.slice().sort((a, b) => (a.order || 0) - (b.order || 0))) {
      rows.push({ type: "group", group: g });
      if (state.collapsedGroups.has(g.id)) continue;
      for (const b of state.books.filter((x) => x.group_id === g.id).sort((a, b) => (a.order || 0) - (b.order || 0))) {
        rows.push({ type: "book", book: b, group: g });
      }
    }
    const tops = state.books.filter((b) => !b.group_id).sort((a, b) => (a.order || 0) - (b.order || 0));
    rows.push({ type: "label", text: T("lib.topLevelLabel", { count: tops.length }), id: "topZone" });
    for (const b of tops) rows.push({ type: "book", book: b, group: null });
    return rows;
  }
  function paginateLibRows(rows, avail, maxBooks) {
    const pages = [];
    let cur = [];
    let used = 0;
    let books = 0;
    const flush = () => {
      if (cur.length) { pages.push(cur); cur = []; used = 0; books = 0; }
    };
    // 自动模式按高度，手动模式只按书数（允许该页滚动）
    const fits = (h, n) => (maxBooks ? books + n <= maxBooks : used + h <= avail);

    for (let i = 0; i < rows.length; i++) {
      const row = rows[i];
      if (row.type === "group") {
        // 整个分组（头 + 成员书）算一个不可拆的块
        const block = [row];
        let j = i + 1;
        while (j < rows.length && rows[j].type === "book" && rows[j].group === row.group) {
          block.push(rows[j]);
          j++;
        }
        const blockH = block.reduce((sum, r) => sum + (LIB_ROW_H[r.type] || 40), 0);
        const blockBooks = block.length - 1;
        // 分组内部绝不拆页，也不为了放下整组而把它推到下一页；
        // 只有当前页已经装满/溢出时才从新页开始，超出的部分用滚动条看。
        const pageFull = maxBooks ? books >= maxBooks : used >= avail;
        if (cur.length && pageFull) flush();
        for (const r of block) cur.push(r);
        used += blockH;
        books += blockBooks;
        i = j - 1;
        continue;
      }
      const h = LIB_ROW_H[row.type] || 40;
      const n = row.type === "book" ? 1 : 0;
      if (cur.length && !fits(h, n)) flush();
      cur.push(row);
      used += h;
      books += n;
    }
    flush();
    return pages.length ? pages : [[]];
  }
  function groupRowHtml(g, cont, line, count) {
    const folded = state.collapsedGroups.has(g.id);
    if (count == null) count = state.books.filter((b) => b.group_id === g.id).length;
    // 分组 id 由后端 safe_id() 生成（只含 [A-Za-z0-9_-]），理论上安全；
    // 这里仍统一转义，避免将来改动 id 生成规则后出现属性注入。
    const groupId = esc(String(g.id ?? ""));
    // 徽章只见前几个名字；完整名单进 title（被截断时用户还能看到全部）。
    const gScopeLabel = g.scope ? scopeText(g.scope) : T("lib.inherit");
    const gScopeFull = g.scope ? scopeText(g.scope, true) : T("lib.inherit");
    return `<div class="group-row${line ? " lib-line" : ""}${folded ? " folded" : ""}" data-group="${groupId}" draggable="true">
      <span class="caret">${folded ? "▸" : "▾"}</span><span class="group-name">${esc(g.name)}</span>${folded ? `<span class="group-fold">${esc(T("lib.groupCount", { count }))}</span>` : ""}${cont ? `<span class="group-cont">${esc(T("lib.groupContinued"))}</span>` : ""}
      <span class="group-meta"><span class="badge group" title="${esc(gScopeFull)}">${esc(gScopeLabel)}</span>
      <button class="icon-btn" data-group-menu="${groupId}" title="${esc(T("lib.groupMenu"))}" style="width:22px;height:22px">⋯</button></span>
    </div>`;
  }
  function buildLibPageHtml(page) {
    let html = "";
    let first = true;
    for (const row of page) {
      if (row.type === "group") {
        html += groupRowHtml(row.group, false, !first, row.count);
        first = false;
      } else if (row.type === "label") {
        const id = row.id ? ` id="${row.id}"` : "";
        html += `<div class="zone-label${first ? "" : " lib-line"}"${id}>${esc(row.text)}</div>`;
        first = false;
      } else {
        html += bookRow(row.book, row.extra || null, row.group);
      }
    }
    return html;
  }
  function renderLibRows(rows, total) {
    const tree = $("#libTree");
    let avail = Math.max(160, (tree.clientHeight || 420) - 12);
    const manual = state.libPageSizeMode === "auto" ? 0 : Number(state.libPageSizeMode);
    let pages = [[]];
    let html = "";
    // 估算容量可能被内边距/滚动条带偏，渲染后按实际溢出量收紧，最多两轮。
    // 手动条数模式允许滚动，不再收紧。
    for (let attempt = 0; attempt < 3; attempt++) {
      pages = paginateLibRows(rows, avail, manual);
      state.libPage = Math.max(1, Math.min(state.libPage, pages.length));
      html = buildLibPageHtml(pages[state.libPage - 1] || []);
      tree.innerHTML = html;
      const overflow = tree.scrollHeight - tree.clientHeight;
      if (manual || overflow <= 1) break;
      // 小组件误差才收紧；整块分组超出一屏属于刻意滚动，不再压缩容量
      if (overflow > 40) break;
      avail -= Math.max(6, overflow);
    }
    state.visibleBooks = (pages[state.libPage - 1] || []).filter((row) => row.type === "book").map((row) => row.book.id);
    bindLibrary();
    // 底栏（计数 / 批量按钮禁用态 / 「移动」下拉选项）与顶部工具栏按钮都在
    // renderLibFoot() 里统一同步。以前这里只调 syncBookActionButtons +
    // syncLibCheckAll，下拉选项不在其中 —— 于是分组改名 / 新建 / 删除后
    // 下拉框仍显示旧分组名，虽然 value 是 id 不影响移动，但用户看到的是
    // 一个已经不存在的名字。
    renderLibFoot();
    renderLibPager(total, pages.length);
  }
  function bookRow(book, extra, group) {
    const active = book.id === state.activeBookId ? " active" : "";
    const enabled = book.enabled !== false;
    const checked = state.libSelected.has(book.id) ? " checked" : "";
    // 书籍 id 同样来自后端 safe_id()；保持与条目表一致的转义口径。
    const bookId = esc(String(book.id ?? ""));
    const check = state.libMulti ? `<input type="checkbox" class="book-check" data-book-check="${bookId}"${checked} />` : "";
    const sw = `<button class="switch book-switch ${enabled ? "on" : "off"}" data-book-switch="${bookId}" title="${esc(enabled ? T("lib.enabledTip") : T("lib.disabledTip"))}" aria-pressed="${enabled}"><span class="knob"></span></button>`;
    // 分组下的书一律只写「跟随分组」：具体范围在分组行里看。
    const badgeText = group && group.scope
      ? T("lib.followGroupPlain")
      : bookScopeText(book);
    // tooltip 仍给完整名单：徽章上只列前 BADGE_NAME_MAX 个名字，
    // 被截断时用户还能 hover 看全。
    const badgeFull = group && group.scope
      ? T("lib.followGroup", { scope: scopeText(group.scope, true) })
      : bookScopeText(book, true);
    const badge = group && group.scope
      ? `<span class="badge group" title="${esc(badgeFull)}">${esc(badgeText)}</span>`
      : `<span class="badge${book.scope_source === "group" ? " group" : ""}" title="${esc(badgeFull)}">${esc(badgeText)}</span>`;
    const tavern = Number(book.tavern_only_count || 0) > 0
      ? `<span class="badge tavern" title="${esc(T("lib.tavernOnlyTitle"))}">${esc(T("lib.tavernOnly", { count: book.tavern_only_count }))}</span>`
      : "";
    return `<div class="book-row${active}${enabled ? "" : " off"}" data-book="${bookId}" draggable="true">
      ${check}<span class="book-drag">⋮⋮</span>${sw}
      <span class="book-text"><span class="book-name">${esc(book.name)}</span>
      <span class="book-sub">${esc(T("lib.entryCount", { count: book.entry_count || 0 }))}${extra ? " · " + esc(extra) : ""} ${badge}${tavern}</span></span></div>`;
  }
  // 折叠态标签是竖排显示，10px 字号 / max-height:36px 大约能容纳 3 个字。
  // 这里按可见字数直接截断，不加省略号：省略号本身也要占一行，反而少显示一个字。
  const RAIL_LABEL_CHARS = 3;
  function railLabel(text) {
    return String(text || "").slice(0, RAIL_LABEL_CHARS);
  }
  function railHtml() {
    const groups = state.groups.slice().sort((a, b) => (a.order || 0) - (b.order || 0));
    let h = '<div class="rail">';
    for (const g of groups) {
      const count = state.books.filter((b) => b.group_id === g.id).length;
      h += `<button class="rail-dot" data-rail="${esc(String(g.id ?? ""))}" title="${esc(T("lib.groupNameCount", { name: g.name, count }))}"><span class="rail-label">${esc(railLabel(g.name))}</span><i class="rail-count">${count}</i></button>`;
    }
    const topCount = state.books.filter((b) => !b.group_id).length;
    if (topCount) h += `<button class="rail-dot" data-rail="__top" title="${esc(T("lib.topRailTitle", { count: topCount }))}"><span class="rail-label">${esc(railLabel(T("lib.railTop")))}</span><i class="rail-count">${topCount}</i></button>`;
    const active = state.books.find((b) => b.id === state.activeBookId);
    if (active) h += `<div class="rail-sep"></div><button class="rail-dot active" data-rail-book="${esc(String(active.id ?? ""))}" title="${esc(active.name)}"><span class="rail-label">${esc(railLabel(active.name))}</span></button>`;
    return h + "</div>";
  }
  function renderLibrary() {
    const tree = $("#libTree");
    if (state.libCollapsed) {
      state.visibleBooks = [];
      tree.innerHTML = railHtml();
      bindRail();
      renderLibPager(0, 1);
      // 折叠态提前返回时必须同步顶栏按钮（0.4.6 P1-1）：正常分支经
      // renderLibRows() -> renderLibFoot() -> syncBookActionButtons() 同步，
      // 这里一 return 就跳过了。表现是：空书库+折叠时新建一本书，主面板已
      // 打开新书，顶栏「重命名/复制/删除」整组仍隐藏、「导出」仍置灰；
      // 已有书 A 时在折叠态新建书 B，四个按钮的 tooltip 还停在 A 的名字上。
      syncBookActionButtons();
      return;
    }
    const q = state.libQuery.trim();
    if (state.libFilters.size > 0 || q) {
      const rows = filteredLibRows();
      if (!rows.length) {
        renderLibRows([{ type: "label", text: T("lib.noMatch") }], 0);
        return;
      }
      const total = rows.filter((row) => row.type === "book").length;
      $("#libTree").scrollTop = 0;
      renderLibRows(rows, total);
      return;
    }
    renderLibRows(libRows(), state.books.length);
  }
  function bindRail() {
    document.querySelectorAll("[data-rail]").forEach((el) => {
      el.onclick = async () => {
        state.libCollapsed = false;
        $("#library").classList.remove("collapsed");
        // 从折叠态点圆点展开书库时，tooltip 还停在「展开书库」（R2-2）。
        syncCollapseBtnTitle();
        state.libFilters = new Set([el.dataset.rail]);
        state.collapsedGroups.delete(el.dataset.rail);
        scheduleUiStateSave();
        state.libPage = 1;
        updateFilterUI();
        renderLibrary();
      };
    });
    document.querySelectorAll("[data-rail-book]").forEach((el) => {
      el.onclick = () => {
        state.libCollapsed = false;
        $("#library").classList.remove("collapsed");
        syncCollapseBtnTitle();
        // 从导轨上的书直接展开书库也是「取消折叠」，同样要落盘。
        scheduleUiStateSave();
        renderLibrary();
      };
    });
  }
  let hintText = "";
  function showHint(text) {
    if (text === hintText) return;
    hintText = text;
    const h = $("#dragHint");
    h.textContent = text;
    h.classList.add("show");
  }
  function hideHint() {
    hintText = "";
    $("#dragHint").classList.remove("show");
  }

  function bindLibrary() {
    document.querySelectorAll("[data-book]").forEach((el) => {
      const id = el.dataset.book;
      el.onclick = async (e) => {
        if (e.target.closest("[data-book-check]")) return;
        if (state.libMulti) { toggleBookSelection(id, e.shiftKey); return; }
        if (id === state.activeBookId) return;
        // 切书会让当前草稿失去归属；正在保存或有未保存改动时不得直接切走。
        if (editor.saving) return toast(T("editor.saveBlocked"));
        if (editorIsDirty()) return toast(T("editor.switchBlocked"));
        if (editor.draft) hideEditor();

        state.activeBookId = id;
        // 必须走 resetBookLocalState()：它同时清多选态并手动同步工具栏。
        // 只重置 state 不碰 DOM，在多选模式下切书会让操作栏滞留在屏幕上（P1-8）。
        resetBookLocalState();
        // 先同步清空旧书的元数据与条目，再发请求：
        // 否则 await 期间旧条目仍可点击，保存会写到新书里。
        state.book = null;
        state.entries = [];
        state.loading = null;
        state.loadError = "";
        ++state.loadToken;
        // 清空 loading 后必须立刻重绘：否则在 book 返回之前，底栏还挂着
        // 上一本书的进度条 / 红色失败条（P1-8）。
        renderLoadingBanner();
        renderEntries();
        renderDrawer();
        await reloadBook();
        renderLibrary(); renderEntries(); renderDrawer();
        // 切书后记住本次选择（拧动 500ms，连点多本只发 1 个请求）。
        scheduleUiStateSave();
      };
      el.ondragstart = (e) => {
        state.drag = { type: "book", id };
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", id);
      };
      el.ondragover = (e) => {
        if (!state.drag || state.drag.type !== "book") return;
        e.preventDefault();
        const rect = el.getBoundingClientRect();
        const after = e.clientY - rect.top > rect.height / 2;
        el.classList.toggle("drop-before", !after);
        el.classList.toggle("drop-after", after);
      };
      el.ondragleave = () => el.classList.remove("drop-before", "drop-after");
      el.ondrop = async (e) => {
        e.preventDefault(); e.stopPropagation();
        const rect = el.getBoundingClientRect();
        const after = e.clientY - rect.top > rect.height / 2;
        el.classList.remove("drop-before", "drop-after");
        // 必须校验拖拽类型：分组也能拖，跨类型 drop 会把分组 id 当成书 id
        // 传给 moveBookNear()。同时立刻清空 state.drag，否则 dragend 未触发时
        // 会滁留到下一次拖拽（P1-10）。
        if (!state.drag || state.drag.type !== "book") { state.drag = null; return; }
        const src = state.drag.id;
        state.drag = null;
        if (!src || src === id) return;
        await moveBookNear(src, id, after);
      };
    });

    document.querySelectorAll(".group-row").forEach((el) => {
      const gid = el.dataset.group;
      el.onclick = (e) => {
        if (e.target.closest("[data-group-menu]")) return;
        if (state.collapsedGroups.has(gid)) state.collapsedGroups.delete(gid);
        else state.collapsedGroups.add(gid);
        scheduleUiStateSave();
        renderLibrary();
      };
      el.ondragstart = (e) => {
        if (e.target.closest("[data-group-menu]")) return;
        state.drag = { type: "group", id: gid };
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", gid);
      };
      el.ondragover = (e) => {
        if (!state.drag) return;
        e.preventDefault();
        el.classList.add("drop-target");
        if (state.drag.type === "book") {
          const g = state.groups.find((x) => x.id === gid);
          // find() 可能返回 undefined（分组在等待期间被删）：直接读 .name
          // 会抛 TypeError，把整条拖拽链路打断（低危 8）。
          if (!g) return;
          showHint(T("lib.dropIntoGroup", { name: g.name, scope: g.scope ? scopeText(g.scope) : T("lib.bookOwnScope") }));
        }
      };
      el.ondragleave = () => { el.classList.remove("drop-target"); hideHint(); };
      el.ondrop = async (e) => {
        e.preventDefault(); e.stopPropagation();
        el.classList.remove("drop-target"); hideHint();
        // 先快照并立刻清空 state.drag：放到 await 之后才清的话，慢网下
        // 「拖 A 入分组 → 请求未返回 → 立刻拖 B」会被 A 的完成回调把
        // state.drag 置 null，B 的拖放静默失效（P2-8）。
        const drag = state.drag;
        state.drag = null;
        if (!drag) return;
        if (drag.type === "book") {
          const movedId = drag.id;
          // 先快照：回滚时连同当前打开书的范围一起还原（P1-4）。
          const prevBooks = state.books.map((b) => ({ ...b }));
          const prevActive = snapshotActiveBookGroup();
          applyLocalMove(movedId, gid);
          try {
            await bridge.apiPost("books/move", { ids: [movedId], group_id: gid });
            // 成功后才提示：失败时先报「已移动」再报「移动失败」会互相矛盾（P2-19）。
            toast(T("toast.movedToGroup", { name: groupName(gid) }));
          } catch (err) {
            // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
            handleApiError(err);
            toast(T("toast.moveFailed", { error: err.message || err }));
            // 刷新失败（断网 / 后端不可用）时回落到快照，否则界面会长期
            // 停留在一个服务端并不存在的「已移动」状态，刷新页面前无从纠正（P2-15 / P1-4）。
            try { await refreshBooks(); } catch { state.books = prevBooks; restoreActiveBookGroup(prevActive); }
            syncBookViews();
          }
        } else if (drag.type === "group") {
          await reorderGroup(drag.id, gid);
        }
      };
      el.querySelector("[data-group-menu]").onclick = (e) => {
        e.stopPropagation();
        openGroupMenu(gid);
      };
    });

    const topZone = $("#topZone");
    if (topZone) {
      topZone.ondragover = (e) => {
        if (!state.drag || state.drag.type !== "book") return;
        e.preventDefault(); topZone.classList.add("drop-target");
        showHint(T("lib.dropToTop"));
      };
      topZone.ondragleave = () => { topZone.classList.remove("drop-target"); hideHint(); };
      topZone.ondrop = async (e) => {
        e.preventDefault();
        // 必须校验类型：分组也能拖，不判 type 会把分组 id 当成书 id 发往
        // books/move（P2-8）。
        if (!state.drag || state.drag.type !== "book") { state.drag = null; return; }
        const movedId = state.drag.id;
        topZone.classList.remove("drop-target"); hideHint();
        state.drag = null;
        const prevBooks = state.books.map((b) => ({ ...b }));
        const prevActive = snapshotActiveBookGroup();
        applyLocalMove(movedId, null);
        try {
          await bridge.apiPost("books/move", { ids: [movedId], group_id: null });
          toast(T("toast.movedToTop"));
        } catch (err) {
          // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
          handleApiError(err);
          toast(T("toast.moveFailed", { error: err.message || err }));
          try { await refreshBooks(); } catch { state.books = prevBooks; restoreActiveBookGroup(prevActive); }
          syncBookViews();
        }
      };
    }

    document.querySelectorAll("[data-book-switch]").forEach((btn) => {
      btn.onclick = async (e) => {
        e.preventDefault();
        e.stopPropagation();
        const book = state.books.find((b) => b.id === btn.dataset.bookSwitch);
        if (!book) return;
        const enabled = book.enabled === false;
        btn.disabled = true;
        try {
          await bridge.apiPost("book/toggle", { id: book.id, enabled });
          // 不写回闭包里的 `book`：它可能已被 refreshBooks() 整体替换成
          // 新数组里的另一个对象（拖拽、批量操作、别处刷新都会重建），
          // 改旧对象等于没改，界面又重回旧状态（P2-15）。
          const fresh = state.books.find((b) => b.id === book.id);
          if (fresh) fresh.enabled = enabled;
          renderLibrary();
          toast(enabled ? T("toast.bookEnabled", { name: book.name }) : T("toast.bookDisabled", { name: book.name }));
        } catch (err) {
          // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
          handleApiError(err);
          btn.disabled = false;
          toast(T("toast.bookToggleFailed", { error: err.message || err }));
        }
      };
    });
    document.querySelectorAll("[data-book-check]").forEach((cb) => {
      cb.onclick = (e) => {
        e.stopPropagation();
        toggleBookSelection(cb.dataset.bookCheck, e.shiftKey);
      };
    });
    document.body.ondragend = () => {
      state.drag = null; state.entryDrag = null; hideHint();
      document.querySelectorAll(".drop-target,.drop-before,.drop-after").forEach((el) => el.classList.remove("drop-target", "drop-before", "drop-after"));
    };
  }

  function toggleBookSelection(id, shiftKey) {
    const list = state.visibleBooks;
    if (shiftKey && state.lastBookId && list.includes(state.lastBookId) && list.includes(id)) {
      const a = list.indexOf(state.lastBookId);
      const b = list.indexOf(id);
      const lo = Math.min(a, b);
      const hi = Math.max(a, b);
      const select = !state.libSelected.has(id);
      for (let i = lo; i <= hi; i++) {
        if (select) state.libSelected.add(list[i]);
        else state.libSelected.delete(list[i]);
      }
    } else if (state.libSelected.has(id)) {
      state.libSelected.delete(id);
    } else {
      state.libSelected.add(id);
    }
    state.lastBookId = id;
    renderLibrary();
    renderLibFoot();
  }

  // 移书只改 group_id / order 时，书的生效范围也跟着分组变了；不重算就会
  // 让侧栏徐章与主视图徐章继续显示旧分组的范围（R1-3）。
  //
  // 关键：`book.scope` 是后端算好的**有效范围**（已包含分组），书自身范围在
  // `book.book_scope` 里。若拿 `book.scope` 当自身范围，从「带范围的分组」
  // 拖回顶层时徐章会停在旧分组的「指定会话 · N」。
  function ownScopeOf(book) {
    // fallback 必须与 bookScopeText() / scopeDefault() 同口径：缺 persona 字段
    // 会让 scopeText() 把「全部人格」判成 falsy，徽章文案退化。
    return book.book_scope || book.scope || scopeDefault();
  }

  function syncLocalBookScope(book) {
    if (!book) return;
    const group = groupOf(book);
    const groupScope = group && group.scope ? group.scope : null;
    book.scope_source = groupScope ? "group" : "book";
    book.scope_effective = groupScope || ownScopeOf(book);
    // 与后端 list_books 的口径对齐：`scope` 就是有效范围。
    book.scope = book.scope_effective;
  }

  // 当前打开的书在 state.books 里另有一份对象；移书后必须先把 group_id 同步
  // 过去，否则 applyBookMeta() 会按**旧分组**算范围。徐章在 renderEntries()
  // 里渲染，所以还得补一次重绘（R1-3）。
  function syncActiveBookGroup(bookId, groupId) {
    if (!state.book || state.book.id !== bookId) return;
    state.book.group_id = groupId;
    applyBookMeta(state.book);
    renderEntries();
  }
  function snapshotActiveBookGroup() {
    return state.book ? { id: state.book.id, group_id: state.book.group_id } : null;
  }
  function restoreActiveBookGroup(snap) {
    if (snap && state.book && state.book.id === snap.id) {
      state.book.group_id = snap.group_id;
      applyBookMeta(state.book);
    }
  }

  // 切书时必须清掉的「书内」状态：页码、多选、抽屉。留在旧值上会让新书的
  // 工具栏显示「已选 3 条」、页码停在末页（P1-12）。
  function resetBookLocalState() {
    state.page = 1;
    state.entrySelected.clear();
    state.entryMulti = false;
    state.lastEntryUid = null;
    state.drawerUid = null;
    state.pageUids = [];
    // state 改了还不够：多选按钮的 .active / title 与 #multiBar 的可见性是
    // 在 onClick 里手动同步的，renderEntries() 只管表格。不补这三行，
    // 在多选模式下删书 / 新建书会让工具栏滞留在屏幕上（P1-12）。
    const multiBtn = $("#entryMultiBtn");
    if (multiBtn) {
      multiBtn.classList.remove("active");
      multiBtn.title = T("entries.multiSelect");
    }
    const multiBar = $("#multiBar");
    if (multiBar) multiBar.hidden = true;
  }

  // 移书 / 删组后要刷新的三块：书库、主视图与抽屉。只刷书库会让主视图顶栏
  // 徐章与右侧抽屉继续显示旧分组的生效范围（P1-9）。
  function syncBookViews() {
    renderLibrary();
    renderEntries();
    if (state.drawerUid) renderDrawer();
  }

  function applyLocalMove(bookId, groupId) {
    const book = state.books.find((b) => b.id === bookId);
    if (!book) return;
    book.group_id = groupId;
    const groupBooks = state.books.filter((b) => (b.group_id || null) === groupId && b.id !== bookId);
    book.order = groupBooks.reduce((max, b) => Math.max(max, b.order || 0), -1) + 1;
    syncLocalBookScope(book);
    syncActiveBookGroup(bookId, groupId);
    renderLibrary();
  }
  async function moveBookNear(srcId, targetId, after) {
    const src = state.books.find((b) => b.id === srcId);
    const target = state.books.find((b) => b.id === targetId);
    if (!src || !target) return;
    const prevBooks = state.books.map((b) => ({ ...b }));
    const prevActive = snapshotActiveBookGroup();
    // 只重排目标分组（或顶层）自己的书：混排全库会把不相干分组也一起重编号，
    // 并触发一次「重写所有世界书」的请求。
    const prevGroupId = src.group_id || null;
    const groupId = target.group_id || null;
    const list = state.books
      .filter((b) => b.id !== srcId && (b.group_id || null) === groupId)
      .sort((a, b) => (a.order || 0) - (b.order || 0));
    const idx = list.findIndex((b) => b.id === targetId);
    list.splice(after ? idx + 1 : idx, 0, src);
    src.group_id = groupId;
    list.forEach((b, i) => { b.order = i; });
    syncLocalBookScope(src);
    syncActiveBookGroup(srcId, groupId);
    renderLibrary();
    try {
      // 同组内拖动不需要 move：那会为同一个文件多写一次盘。
      if (prevGroupId !== groupId) {
        await bridge.apiPost("books/move", { ids: [srcId], group_id: groupId });
      }
      await bridge.apiPost("books/reorder", { ids: list.map((b) => b.id) });
      // 成功提示放在 await 之后，避免先报成功再报失败（P2-15b）。
      toast(T("toast.orderUpdated"));
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      toast(T("toast.orderSaveFailed", { error: err.message || err }));
      try { await refreshBooks(); } catch { state.books = prevBooks; restoreActiveBookGroup(prevActive); }
      syncBookViews();
    }
  }
  async function reorderGroup(fromId, toId) {
    if (fromId === toId) return;
    const prevGroups = state.groups.map((g) => ({ ...g }));
    const groups = state.groups.slice().sort((a, b) => (a.order || 0) - (b.order || 0));
    const fromIdx = groups.findIndex((g) => g.id === fromId);
    const toIdx = groups.findIndex((g) => g.id === toId);
    if (fromIdx < 0 || toIdx < 0) return;
    const [moved] = groups.splice(fromIdx, 1);
    groups.splice(toIdx, 0, moved);
    groups.forEach((g, i) => { g.order = i; });
    state.groups = groups;
    updateFilterUI(); renderLibrary();
    try {
      await bridge.apiPost("groups/reorder", { ids: groups.map((g) => g.id) });
      // 成功提示放在 await 之后，避免先报成功再报失败（P2-15b）。
      toast(T("toast.groupOrderUpdated"));
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      toast(T("toast.orderSaveFailed", { error: err.message || err }));
      try { await refreshGroups(); } catch { state.groups = prevGroups; }
      updateFilterUI();
      renderLibrary();
    }
  }

  function bookTargets() {
    if (state.libMulti) return [...state.libSelected];
    return state.activeBookId ? [state.activeBookId] : [];
  }
  // 复制期间置真：既用于 #copyBookBtn 的 disabled，也作为 handler 的二次守卫。
  // 为什么必须有：复制不弹确认框，大世界书（数 MB）后端落盘可能 100ms+，
  // 双击会并发发出两条 POST book/copy → 直接造出两本重名副本。
  let copyingBook = false;
  // 删除期间置真（0.4.6 P2-9）。批量删除是串行 await 循环，删 20 本可能几百毫秒，
  // 期间 #deleteBookBtn 仍可点，再点一次就会产生两路并发删书 + 交错的
  // refreshBooks() / reloadBook()。与 copyingBook 同款。
  let deletingBooks = false;

  function syncBookActionButtons() {
    const targets = bookTargets();
    const count = targets.length;
    // 书名兜底与 exportBtn 分支同口径：损坏书或瞬态缺项时 tooltip 不能是空书名。
    const oneName = () => {
      const book = state.books.find((b) => b.id === targets[0]);
      return book ? book.name : T("confirm.currentBook");
    };

    // 整组显隐：进多选就显示（哪怕 0 勾），否则看有没有打开的书。
    // 不按「有没有目标」隐藏 —— 多选下三个按钮全灰也比突然消失更可发现。
    const actions = $("#bookActions");
    if (actions) actions.hidden = !(state.libMulti || state.activeBookId);

    // 重命名 / 复制：只看目标是不是恰好 1 本（**不看是否多选**）。
    // 「多选 + 只勾 1 本」允许操作，作用于那一本。
    // 目标 0 本时复用 toast.pickBookFirst，不新建 top.renameIdle（文案一字不差）。
    const renameBtn = $("#renameBookBtn");
    if (renameBtn) {
      renameBtn.disabled = count !== 1;
      if (count === 0) renameBtn.title = T("toast.pickBookFirst");
      else if (count === 1) renameBtn.title = T("top.renameOne", { name: oneName() });
      else renameBtn.title = T("top.renameMany", { count });
    }

    const copyBtn = $("#copyBookBtn");
    if (copyBtn) {
      copyBtn.disabled = copyingBook || count !== 1;
      if (count === 0) copyBtn.title = T("toast.pickBookFirst");
      else if (count === 1) copyBtn.title = T("top.copyOne", { name: oneName() });
      else copyBtn.title = T("top.copyMany", { count });
    }

    const delBtn = $("#deleteBookBtn");
    delBtn.disabled = deletingBooks || count === 0;
    if (count === 0) delBtn.title = T("top.deleteIdle");
    else if (count > 1) delBtn.title = T("top.deleteMany", { count });
    else delBtn.title = T("top.deleteOne", { name: oneName() });

    const exportBtn = $("#exportBtn");
    if (!exportBtn) return;
    exportBtn.disabled = count === 0 || typeof bridge.download !== "function";
    if (count === 0) exportBtn.title = T("top.exportIdle");
    else if (count === 1) exportBtn.title = T("top.exportOne", { name: oneName() });
    else exportBtn.title = T("top.exportMany", { count });
  }
  function syncLibMultiBtn() {
    const btn = $("#libMultiBtn");
    btn.classList.toggle("active", state.libMulti);
    btn.title = state.libMulti ? T("lib.multi.exit") : T("lib.multi.enter");
    syncLibCheckAll();
  }
  // 书库「全选本页」：只覆盖当前页可见的书，跨页选择请继续翻页勾选。
  function syncLibCheckAll() {
    const wrap = $("#libCheckAllWrap");
    const box = $("#libCheckAll");
    if (!wrap || !box) return;
    const visible = state.visibleBooks || [];
    wrap.hidden = !state.libMulti || visible.length === 0;
    if (wrap.hidden) {
      box.checked = false;
      return;
    }
    box.checked = visible.length > 0 && visible.every((id) => state.libSelected.has(id));
    box.indeterminate = !box.checked && visible.some((id) => state.libSelected.has(id));
    wrap.title = box.checked ? T("lib.selectNone") : T("lib.selectAll");
  }
  function renderLibMoveOptions() {
    const sel = $("#libMoveTarget");
    const keep = sel.value;
    sel.innerHTML = filterGroups().map((g) => `<option value="${esc(String(g.id ?? ""))}">${esc(g.name)}</option>`).join("")
      + `<option value="__top">${esc(T("lib.topLevel"))}</option>`;
    if (keep && [...sel.options].some((opt) => opt.value === keep)) sel.value = keep;
  }
  function renderLibFoot() {
    $("#libFoot").hidden = !state.libMulti;
    // 计数住在翻页栏（见 index.html 注释），非多选时必须整条隐藏：
    // 它会用 `margin-right:auto` 吃掉左侧空间，留着会把分页控件挤到右边。
    const count = $("#libCount");
    count.hidden = !state.libMulti;
    count.textContent = T("lib.selectedCount", { count: state.libSelected.size });
    // 三个批量按钮与「移动」同样要求至少选一本：选中 0 本时点「启用」不该
    // 发出空请求再弹一个错误 toast。删除世界书不在这里 —— 它只保留在顶部
    // 工具栏（多选时 bookTargets() 就是选中集，功能不重复）。
    const empty = state.libSelected.size === 0;
    for (const id of "libEnable libDisable libMoveBtn".split(" ")) {
      const btn = document.getElementById(id);
      // "移动" 也必须纳入忙禁用（0.4.8 审核 P2-8）：旧写法把这个按钮用
      // `&&` 条件显式排除在 `libBulkBusy` 之外，于是批量启用/禁用请求在途时
      // 还能再点移动，两路并发写同一批书的 group_id / order。它当初可能只是
      // 为了「移动不受批量开关影响」，但那两件事本来就该互斥。
      if (btn) btn.disabled = empty || !!state.libBulkBusy;
    }
    syncBookActionButtons();
    syncLibCheckAll();
    renderLibMoveOptions();
  }

  /* ---------------- entries ---------------- */

  // 「这条目当前是禁用吗」的**唯一**前端判据，必须与后端
  // ``core/parser.py:entry_disabled()`` 逐字对齐：
  //     if "disable" in data: return bool(data.get("disable"))
  //     if "enabled" in data: return not bool(data.get("enabled"))
  //     return False
  //
  // 为什么要有这个函数：V2 条目理论上只该有 ``enabled``，但历史导出 / 第三方
  // 工具会同时留下 ST 的 ``disable``。两者矛盾时后端以 ``disable`` 为准
  // （运行时是否注入），而 ``entry_enabled_authority()`` 以 ``enabled`` 为准
  // （导出交回酒馆后酒馆读到什么）。UI 选择与**运行时**对齐，这样条目表、
  // 筛选器、抽屉开关与「本轮到底有没有注入」始终一致；任意一次保存后
  // ``merge_edited_entry()`` 会清掉冗余 ``disable`` 使三方重新统一。
  //
  // ``disable: null`` 必须算「存在」：``"disable" in e`` 为真 → ``!!null`` =
  // false → 判定为启用，与后端 ``bool(data.get("disable"))`` 完全一致。
  // 不能跳过 null/undefined 再看 ``enabled``，那会让
  // ``{disable: null, enabled: false}`` 得出相反的结论。
  function entryIsDisabled(e) {
    if (!e || typeof e !== "object") return false;
    if ("disable" in e) return !!e.disable;
    return e.enabled === false;
  }

  function filteredEntries() {
    const q = state.entryQuery.trim().toLowerCase();
    return state.entries.filter((e) => {
      const disabled = entryIsDisabled(e);
      if (state.entryFilter === "enabled" && disabled) return false;
      if (state.entryFilter === "disabled" && !disabled) return false;
      if (state.entryFilter === "constant" && !e.constant) return false;
      if (!q) return true;
      return `${e.comment || ""} ${e.content || ""} ${keyArray(e.key).join(" ")}`.toLowerCase().includes(q);
    });
  }
  function toggleEntrySelection(uid, shiftKey) {    const list = state.pageUids || [];
    if (shiftKey && state.lastEntryUid && list.includes(state.lastEntryUid) && list.includes(uid)) {
      const a = list.indexOf(state.lastEntryUid);
      const b = list.indexOf(uid);
      const lo = Math.min(a, b);
      const hi = Math.max(a, b);
      const select = !state.entrySelected.has(uid);
      for (let i = lo; i <= hi; i++) {
        if (select) state.entrySelected.add(list[i]);
        else state.entrySelected.delete(list[i]);
      }
    } else if (state.entrySelected.has(uid)) {
      state.entrySelected.delete(uid);
    } else {
      state.entrySelected.add(uid);
    }
    state.lastEntryUid = uid;
    renderEntries();
  }
  function switchClass(e) {
    if (entryIsDisabled(e)) return "off";
    return e.constant ? "constant" : "on";
  }
  // 补齐进度：显示在词条翻页栏左侧，只有一个进度条 + 已加载/总数。
  // 失败时进度条转红并给出重试按钮，完整说明放在 tooltip 里，不占版面。
  function renderLoadingBanner() {
    const bar = $("#loadBar");
    if (!bar) return;
    const text = $("#loadText");
    const fill = $("#loadFill");
    const retry = $("#loadRetry");
    const failed = !!state.loadError;
    if (!state.loading && !failed) {
      bar.hidden = true;
      bar.classList.remove("error");
      bar.title = "";
      if (retry) retry.hidden = true;
      return;
    }
    const loaded = state.loading ? state.loading.loaded : state.entries.length;
    const total = state.loading ? state.loading.total : (state.book && state.book.entry_count) || loaded;
    bar.hidden = false;
    bar.classList.toggle("error", failed);
    if (text) text.textContent = `${loaded} / ${total}`;
    if (fill) fill.style.width = `${total > 0 ? Math.min(100, Math.round((loaded / total) * 100)) : 0}%`;
    bar.title = failed
      ? T("entries.loadError", { loaded, total, error: state.loadError })
      : T("entries.loading", { loaded, total });
    if (retry) retry.hidden = !failed;
  }
  function retryRemainingPages() {
    if (!state.book) return;
    state.loadError = "";
    const loaded = state.loading ? state.loading.loaded : state.entries.length;
    const total = state.loading ? state.loading.total : (state.book.entry_count || loaded);
    if (loaded >= total) {
      state.loading = null;
      renderLoadingBanner();
      return;
    }
    // 必须用本轮分页锁定的 revision，而不是 state.revision：编辑条目时
    // postEntry() 会把 state.revision 覆写成新版本，拿它重试就能通过后端
    // 校验、把两个版本的页面拼起来（P1-8）。
    const lockedRevision = (state.loading && state.loading.revision) || state.revision;
    state.loading = { loaded, total, revision: lockedRevision };
    renderLoadingBanner();
    // 必须带上本轮锁定的 revision：漏传时后端会跳过 REVISION_CONFLICT 校验，
    // 把两个不同版本的分页直接拼起来（R1-1）。
    loadRemainingPages(
      state.loadToken,
      state.activeBookId,
      { loaded, total },
      state.fetchLimit || fetchPageSize(),
      lockedRevision,
    );
  }
  // 只刷新「当前书的生效范围」这一小块：词条顶端的徽章 + 下方 meta 文案。
  //
  // 供「生效范围弹窗里增删会话」这类只改 state.targets 的操作复用。
  // 那些地方不能调 syncBookViews()：它会连带 renderDrawer()，把用户正在
  // 抽屉里输入、还没落盘的内容清掉。范围文案又恰恰依赖 state.targets 的
  // display_name，不刷新就会一直显示已删除会话的旧名字。
  //
  // 调用前提：state.book 非空。（无书分支由 renderEntries() 自己处理，
  // 那里要连按钮禁用态一起改。）
  function renderScopeBadge() {
    if (!state.book) return;
    // 用同一个值同时决定文本与显隐：某天 bookScopeText() 返回空串时也不会
    // 留下一个空药丸边框（它现在只会返回非空，但不值得为此再赌一次）。
    const text = bookScopeText(state.book);
    const badge = $("#bookScopeBadge");
    badge.textContent = text;
    badge.className = "badge" + (state.book.scope_source === "group" ? " group" : "");
    badge.hidden = !text;
    // 徽章宽度受行宽限制，名字超过 BADGE_NAME_MAX 个时只列前两个 + 省略号。
    // title 必须带**完整**名单：否则被截断后用户再也看不到到底绑了哪几个会话，
    // 只能去「生效范围」弹窗里翻。
    const full = bookScopeText(state.book, true);
    badge.title = full ? `${full} · ${T("entries.scopeClick")}` : T("entries.scopeClick");
    const isGroupDamaged = state.book.scope_source === "group_damaged";
    $("#bookMeta").textContent = T("entries.meta", {
      count: state.book.entry_count ?? state.entries.length,
      // group_damaged 也要归到「范围来自分组」：groups.json 损坏时书级设置已经
      // 被 fail-closed 覆盖，再说「范围由本书设置」并与实际 scope 一起展示，
      // 会与上面徽章的「分组文件损坏（已停用）」直接矛盾（F-11）。
      scopeSource: isGroupDamaged || state.book.scope_source === "group"
        ? T("entries.scopeFromGroup")
        : T("entries.scopeFromBook"),
      scope: isGroupDamaged ? T("lib.groupDamaged") : scopeTitle(state.book.scope_effective),
    });
  }
  function renderEntries() {
    const pane = $("#entriesPane");
    pane.classList.toggle("multi", state.entryMulti);
    const scrollTop = $("#tbody").scrollTop;
    if (!state.book) {
      $("#bookTitle").textContent = T("entries.pickBook");
      $("#bookScopeBadge").textContent = "";
      // 类名也必须清掉：留着 .group 会让空状态下的徽章还是蓝色（P2-18）。
      $("#bookScopeBadge").className = "badge";
      // 光清文字不够：.badge 自带 padding / border / 99px 圆角，空文本会渲染成
      // 一个没有文字的空药丸边框，看起来像「徽章加载失败了」。没书时直接不占位。
      $("#bookScopeBadge").hidden = true;
      $("#bookMeta").textContent = T("entries.pickBookHint");
      $("#tbody").innerHTML = `<div class="empty">${esc(T("entries.none"))}</div>`;
      $("#pageInfo").textContent = T("pager.countOnly", { count: 0 });
      // 没有书时这些控件必须一起禁用/清空：否则它们会保留上一本书的状态
      // （新建按钮可点、翻页可点、全选框还是勾着的）（P2-18）。
      $("#pageFirst").disabled = $("#pagePrev").disabled =
        $("#pageNext").disabled = $("#pageLast").disabled = true;
      $("#checkAll").checked = false;
      // 空书时这两个按钮也必须禁用：它们读 state.activeBookId / 操作当前书的
      // 条目选择集，留着可点只会弹一个空弹窗或把多选栏点亮而没东西可选
      // （F-20）。用同一个清单维护「有书 / 无书」两态，避免下次又只改一边。
      for (const id of ["newEntryBtn", "bookScopeBtn", "entryMultiBtn"]) {
        const el = document.getElementById(id);
        if (el) el.disabled = true;
      }
      return;
    }
    {
      // 有书时恢复可用（空状态分支把它关掉了）。其余按钮由下方统一按
      // state.page / state.loading 计算，这里只管「有没有书」。
      for (const id of ["newEntryBtn", "bookScopeBtn", "entryMultiBtn"]) {
        const el = document.getElementById(id);
        if (el) el.disabled = false;
      }
    }
    $("#bookTitle").textContent = state.book.name;
    renderScopeBadge();

    if (state.pageSizeMode === "auto") state.pageSize = computeEntriesPageSize();
    const list = filteredEntries();
    const pages = Math.max(1, Math.ceil(list.length / state.pageSize));
    state.page = Math.max(1, Math.min(state.page, pages));
    const start = (state.page - 1) * state.pageSize;
    const slice = list.slice(start, start + state.pageSize);
    const sliceUids = slice.map((x) => String(x.uid));
    state.pageUids = sliceUids;

    if (!slice.length) {
      $("#tbody").innerHTML = `<div class="empty">${esc(T("entries.noMatch"))}</div>`;
    } else {
      $("#tbody").innerHTML = slice.map((e) => {
        const cls = switchClass(e);
        const title = entryTitle(e);
        const snippet = String(e.content || "").split("\n")[0].slice(0, 60);
        const keys = keyArray(e.key);
        // title 里放完整关键词：正则关键词动辄上百字符，表格里最多 3 行，
        // 想核对完整 pattern 时靠悬停查看（内容仍然走 esc 转义）。
        const keyHtml = keys.slice(0, 3).map((k) => `<span class="key" title="${esc(k)}">${esc(k)}</span>`).join("") +
          (keys.length > 3 ? `<span class="key more">+${keys.length - 3}</span>` : "");
        const checked = state.entrySelected.has(String(e.uid)) ? " checked" : "";
        // 分页未完成时禁止拖拽：重排需要完整的 uid 列表。
        const draggable = state.loading ? "false" : "true";
        // uid / order / probability 都来自第三方世界书 JSON，可能包含任意字符串。
        // 直接插进 HTML 会被闭合属性注入（例如 uid 里带引号 + onmouseover），
        // 而同源脚本可以直接调用 AstrBotPluginView 的写接口，所以必须一律转义。
        const uidAttr = esc(String(e.uid ?? ""));
        const orderText = esc(String(e.order ?? 100));
        // ``0`` 是合法的概率值（0% 触发）。用 ``||`` 会把 0 判成「没设置」而
        // 隐藏徽章，必须用空值合并保留 0。
        const probability = Number(e.probability ?? 100);
        const showProbability = Number.isFinite(probability) && probability < 100;
        const probabilityText = showProbability
          ? `<span class="entry-flag">${esc(String(Number.isFinite(probability) ? probability : 100))}%</span>`
          : "";
        return `<div class="row${checked ? " selected" : ""}" data-uid="${uidAttr}" draggable="${draggable}">
          <div class="col-check"><input type="checkbox" data-entry-check="${uidAttr}"${checked} /></div>
          <div class="col-drag"><span class="entry-drag" title="${esc(T("entries.tipDrag"))}">⋮⋮</span></div>
          <div><button class="switch ${cls}" data-switch="${uidAttr}" title="${esc(cls === "off" ? T("entries.tipOff") : cls === "constant" ? T("entries.tipConstant") : T("entries.tipOn"))}"><span class="knob"></span></button></div>
          <div class="title-cell"><span class="entry-title">${esc(title)}</span>${probabilityText}${tavernFlagHtml(e)}<span class="entry-snippet">${esc(snippet)}</span></div>
          <div class="keys col-keys">${keyHtml}</div>
          <div class="order-cell">#${orderText}</div>
          <div class="actions">
            <button class="icon-btn" data-act="edit" data-uid="${uidAttr}" title="${esc(T("entries.tipEdit"))}">${ICONS.edit}</button>
            <button class="icon-btn" data-act="copy" data-uid="${uidAttr}" title="${esc(T("entries.tipCopy"))}">${ICONS.copy}</button>
            <button class="icon-btn danger" data-act="del" data-uid="${uidAttr}" title="${esc(T("entries.tipDelete"))}">${ICONS.trash}</button>
          </div></div>`;
      }).join("");
    }
    $("#pageInfo").textContent = T("pager.info", {
      from: list.length ? start + 1 : 0,
      to: Math.min(start + state.pageSize, list.length),
      total: list.length,
      page: state.page,
      pages,
    });
    $("#pageFirst").disabled = $("#pagePrev").disabled = state.page <= 1;
    $("#pageNext").disabled = $("#pageLast").disabled = state.page >= pages;
    $("#multiCount").textContent = T("entries.selectedCount", { count: state.entrySelected.size });
    // 删除与新建会改变分页偏移，补齐期间直接置灰（点击处理器仍保留拦截）。
    // 批量请求在途时同样置灰（0.4.8 审核 P2-8）：不禁用的话慢网下可以
    // 再点一次「启用/禁用/删除」，两路请求拿同一份旧快照各自计算。
    ["multiEnable", "multiDisable"].forEach((btnId) => {
      const btn = document.getElementById(btnId);
      if (btn) btn.disabled = state.entrySelected.size === 0 || !!state.bulkBusy;
    });
    const deleteBtn = document.getElementById("multiDelete");
    if (deleteBtn) {
      deleteBtn.disabled = state.entrySelected.size === 0 || !!state.loading || !!state.bulkBusy;
    }
    const newEntryBtn = document.getElementById("newEntryBtn");
    if (newEntryBtn) {
      newEntryBtn.disabled = !state.book || !!state.loading;
      newEntryBtn.title = state.loading ? T("entries.tipLoadingNew") : "";
    }
    $("#checkAll").checked = slice.length > 0 && slice.every((e) => state.entrySelected.has(String(e.uid)));

    document.querySelectorAll("[data-switch]").forEach((btn) => {
      btn.onclick = async (ev) => {
        ev.stopPropagation();
        const uid = btn.dataset.switch;
        const bookId = state.activeBookId;
        // 防重入 + 串行（0.4.8 审核 P2-6）：
        //   * 不禁用：慢网双击会发两次 ``entries/bulk``；
        //   * 不等 ``drawerSaveChain``：抽屉输入框的 blur 会同时排一条
        //     ``entry/save``（拿着含旧 ``disable`` 的整条快照）。若它晚于本次
        //     bulk 落盘，就会把开关状态覆写回原状 —— 用户看到的是「点了没反应」。
        btn.disabled = true;
        try {
          await drawerSaveChain.catch(() => {});
          if (state.activeBookId !== bookId) return;
          // 等队列期间条目可能被删；重新按 uid 取最新快照，不能用可能已删的旧引用。
          const entry = state.entries.find((x) => String(x.uid) === uid);
          if (!entry) return;
          const nextDisable = !entryIsDisabled(entry);
          // 开关只改 disable，不影响分页结构，走一次批量补丁接口即可。
          const res = await bridge.apiPost("entries/bulk", {
            book_id: bookId, uids: [String(uid)], patch: { disable: nextDisable },
          });
          if (state.activeBookId !== bookId) return;
          applyLocalEntries(res && res.updated);
          if (res && res.revision) state.revision = res.revision;
          renderEntries();
          if (state.drawerUid === String(uid)) renderDrawer();
          toast(nextDisable ? T("toast.entryDisabled") : T("toast.entryEnabled"));
        } catch (err) {
          // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
          handleApiError(err);
          if (state.activeBookId !== bookId) return;
          toast(T("toast.entryToggleFailed", { error: err.message || err }));
        } finally {
          // renderEntries() 会重建 DOM，旧 btn 已脱离文档；此时恢复 disabled
          // 没有副作用，但下次重绘会拿到新按钮（初始可用）。
          btn.disabled = false;
        }
      };
    });
    document.querySelectorAll(".row").forEach((row) => {
      row.onclick = (ev) => {
        if (ev.target.closest("button") || ev.target.closest("input")) return;
        if (state.entryMulti) { toggleEntrySelection(String(row.dataset.uid), ev.shiftKey); return; }
        state.drawerUid = String(row.dataset.uid);
        renderDrawer();
      };
      row.ondragstart = (e) => {
        if (state.loading) {
          // 重排需要完整的 uid 列表，条目没补齐前不允许拖拽。
          e.preventDefault();
          return;
        }
        state.entryDrag = String(row.dataset.uid);
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", String(row.dataset.uid));
      };
      row.ondragover = (e) => {
        const uid = String(row.dataset.uid);
        if (!state.entryDrag || state.entryDrag === uid) return;
        e.preventDefault();
        const rect = row.getBoundingClientRect();
        const after = e.clientY - rect.top > rect.height / 2;
        row.classList.toggle("drop-before", !after);
        row.classList.toggle("drop-after", after);
      };
      row.ondragleave = () => row.classList.remove("drop-before", "drop-after");
      row.ondrop = async (e) => {
        e.preventDefault();
        e.stopPropagation();
        const rect = row.getBoundingClientRect();
        const after = e.clientY - rect.top > rect.height / 2;
        row.classList.remove("drop-before", "drop-after");
        const src = state.entryDrag;
        state.entryDrag = null;
        if (!src || src === String(row.dataset.uid)) return;
        await reorderEntryNear(src, String(row.dataset.uid), after);
      };
    });
    document.querySelectorAll("[data-act]").forEach((btn) => {
      btn.onclick = (ev) => {
        ev.stopPropagation();
        const uid = btn.dataset.uid;
        const act = btn.dataset.act;
        // del 不走队列：删除自带确认弹框，那一层交互已经足够隔开
        // 未落盘的保存（而且队列里的保存后到会把已删条目重新添回去）。
        if (act === "del") deleteEntry(uid);
        else if (act === "copy") runAfterDrawerSave(btn, () => copyEntry(uid));
        else if (act === "edit") runAfterDrawerSave(btn, () => openEditor(uid));
      };
    });
    document.querySelectorAll("[data-entry-check]").forEach((cb) => {
      cb.onclick = (ev) => {
        ev.stopPropagation();
        toggleEntrySelection(String(cb.dataset.entryCheck), ev.shiftKey);
      };
    });
    $("#tbody").scrollTop = scrollTop;
  }

  async function copyEntry(uid) {
    // 渐进加载未完成时 state.entries 只有已加载的几页，此时复制 / 删除
    // 会触发多次 reloadBook()，后一次把前一次的结果冲掉，用户可能看到
    // 副本消失或重复（L-7）。与新建条目保持同一道守卫。
    if (state.loading) return toast(T("entries.tipLoadingNew"));
    const entry = state.entries.find((x) => String(x.uid) === String(uid));
    if (!entry) return;
    const bookId = state.activeBookId;
    const clone = { ...entry, comment: `${entryTitle(entry)} · ${T("editor.copySuffix")}` };
    delete clone.uid;
    try {
      await bridge.apiPost("entry/save", { book_id: bookId, uid: "", entry: clone });
      if (state.activeBookId !== bookId) return;
      await reloadBook(); await refreshBooks(); renderEntries(); renderLibrary();
      toast(T("toast.entryCopied"));
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      if (state.activeBookId !== bookId) return;
      toast(T("toast.copyFailed", { error: err.message || err }));
    }
  }
  async function deleteEntry(uid) {
    if (state.loading) return toast(T("entries.tipLoadingNew"));
    const entry = state.entries.find((x) => String(x.uid) === String(uid));
    if (!entry) return;
    askConfirm({
      title: T("confirm.deleteEntryTitle"),
      message: T("confirm.deleteEntryBodyNamed", { name: entryTitle(entry) }),
      ok: T("common.delete"), danger: true,
      onOk: async () => {
        const bookId = state.activeBookId;
        try {
          await bridge.apiPost("entry/delete", { book_id: bookId, uid: String(uid) });
          if (state.activeBookId !== bookId) return;
          state.entrySelected.delete(String(uid));
          if (state.drawerUid === String(uid)) state.drawerUid = null;
          await reloadBook(); await refreshBooks();
          renderEntries(); renderDrawer(); renderLibrary(); toast(T("toast.entryDeleted"));
        } catch (err) {
          // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
          handleApiError(err);
          if (state.activeBookId !== bookId) return;
          toast(T("toast.deleteFailed", { error: err.message || err }));
        }
      }
    });
  }

  /* ---------------- drawer ---------------- */

  function renderDrawer() {
    const drawer = $("#drawer");
    const entry = state.entries.find((e) => String(e.uid) === state.drawerUid);
    if (!entry) { drawer.classList.remove("open"); drawer.innerHTML = ""; return; }
    const cls = switchClass(entry);
    const color = cls === "off" ? "var(--gray)" : cls === "constant" ? "var(--blue)" : "var(--green)";
    const keys = keyArray(entry.key);
    const tavern = tavernSignals(entry);
    const tavernNote = tavern.length
      ? `<div class="tavern-banner" style="margin:10px 0 0">${esc(T("tavern.banner", { fields: tavern.join(LIST_SEP()) }))}</div>`
      : "";
    drawer.innerHTML = `
      <div class="drawer-head"><span class="dot" style="background:${color}"></span>
        <div style="min-width:0;flex:1"><div class="drawer-title">${esc(entryTitle(entry))}</div>
        <div class="drawer-sub">UID ${esc(entry.uid)} · ${esc(state.book.name)}</div></div>
        <button class="icon-btn" id="drawerClose" title="${esc(T("common.close"))}">×</button></div>
      <div class="drawer-body">
        <div class="section-label">${esc(T("drawer.editable"))}</div>
        <div class="field-row"><span class="field-label">${esc(T("field.enable"))} <span class="saved" id="savedEnable">${esc(T("editor.statusSaved"))}</span></span><button class="switch ${cls === "off" ? "off" : "on"}" id="dEnable"><span class="knob"></span></button></div>
        <div class="field-row"><span class="field-label">${esc(T("field.constant"))} <span class="saved" id="savedConstant">${esc(T("editor.statusSaved"))}</span></span><button class="switch ${entry.constant ? "constant" : "off"}" id="dConstant"><span class="knob"></span></button></div>
        <div class="field-row"><span class="field-label">${esc(T("field.order"))} <span class="saved" id="savedOrder">${esc(T("editor.statusSaved"))}</span></span><input class="field" id="dOrder" type="number" value="${Number(entry.order ?? 100)}" /></div>
        <div class="field-row"><span class="field-label">${esc(T("field.probabilityShort"))} <span class="saved" id="savedProb">${esc(T("editor.statusSaved"))}</span></span><input class="field" id="dProb" type="number" min="0" max="100" value="${Number(entry.probability ?? 100)}" /></div>
        <div class="section-label">${esc(T("field.keysShort"))} <span class="saved" id="savedKeys">${esc(T("editor.statusSaved"))}</span></div>
        <div class="keys-edit" id="dKeys">${keys.map((k, i) => `<span class="key">${esc(k)}<button data-remove-key="${i}">×</button></span>`).join("")}<input id="dKeyInput" placeholder="${esc(T("drawer.addKey"))}" /></div>
        <div class="section-label">${esc(T("drawer.readonly"))}</div>
        <div class="field-row"><span class="field-label">${esc(T("field.secondaryShort"))}</span><span style="font-size:11px;color:var(--faint)">${esc(keyArray(entry.keysecondary).join(LIST_SEP()) || "—")}</span></div>
        <div class="field-row"><span class="field-label">${esc(T("field.logic"))}</span><span style="font-size:11px;color:var(--faint)">${esc(logicLabel(entry.selectiveLogic))}</span></div>
        <div class="field-row"><span class="field-label">${esc(T("entries.scope"))}</span><span style="font-size:11px;color:var(--faint)">${esc(bookScopeText(state.book))}</span></div>
        ${tavernNote}
        <div class="section-label">${esc(T("drawer.preview"))}</div>
        <div class="preview">${esc(entry.content || "") || esc(T("drawer.emptyContent"))}</div>
      </div>
      <div class="drawer-foot"><button class="btn primary" id="drawerEdit">${esc(T("drawer.edit"))}</button>
        <button class="btn" id="drawerCopy">${esc(T("drawer.copy"))}</button>
        <button class="btn danger" id="drawerDelete">${esc(T("drawer.delete"))}</button></div>`;
    drawer.classList.add("open");

    $("#drawerClose").onclick = () => { state.drawerUid = null; renderDrawer(); };
    // 抽屉里的「顺序 / 概率」等输入是由 blur / change 排进 ``drawerSaveChain`` 的。
    // 用户改完值直接点「全屏编辑」时，那笔保存还没落盘，而 openEditor() 用的是
    // **当前** state.entries 里的旧快照 —— 两个写法一先一后，后到的编辑器保存
    // 会把抽屉改动静默覆盖回旧值（实测：顺序 100 → 250，改完正文保存后又变 100）。
    // 因此必须先等队列排空，再打开编辑器。
    //
    // 四个入口（抽屉里的编辑/复制、条目表的行尾铅笔/复制）必须走同一个包装：
    // 0.4.4 只修了 #drawerEdit，另三个照旧读旧快照，等于没修完。
    $("#drawerEdit").onclick = (ev) =>
      runAfterDrawerSave(ev.currentTarget || $("#drawerEdit"), () => openEditor(entry.uid));
    $("#drawerCopy").onclick = (ev) =>
      runAfterDrawerSave(ev.currentTarget || $("#drawerCopy"), () => copyEntry(entry.uid));
    $("#drawerDelete").onclick = () => deleteEntry(entry.uid);
    // 抽屉里的控件都绑定**渲染时**的 entry 快照。布尔翻转 / 数组增删这类
    // 需要基于「当前值」算的 patch 必须传函数：串行队列里拿到 latest 后再算，
    // 否则连续两次点击都基于同一个旧值，后一次会把前一次覆盖掉（P1-10）。
    // flashId 必须指向**自己那一行**的提示。原先启用/常驻借用了
    // "savedOrder" / "savedKeys"，于是「已保存」闪在「顺序」与「关键词」旁，
    // 看起来像那两个字段被改了（P2-12）。
    $("#dEnable").onclick = () =>
      savePatch(entry, (cur) => ({ disable: !entryIsDisabled(cur) }), "savedEnable");
    // 取消常驻时不应顺手把已禁用的条目重新启用：只写 constant，不动 disable。
    $("#dConstant").onclick = () =>
      savePatch(
        entry,
        (cur) => (!cur.constant ? { constant: true, disable: false } : { constant: false }),
        "savedConstant",
      );
    $("#dOrder").onchange = (e) => savePatch(entry, { order: Number(e.target.value) || 0 }, "savedOrder");
    $("#dProb").onchange = (e) => savePatch(entry, { probability: Math.max(0, Math.min(100, Number(e.target.value) || 0)) }, "savedProb");
    $("#dKeyInput").onkeydown = (e) => {
      if (e.key !== "Enter") return;
      const value = e.target.value.trim();
      if (!value) return;
      e.target.value = "";
      savePatch(entry, (cur) => ({ key: [...keyArray(cur.key), value] }), "savedKeys", true);
    };
    document.querySelectorAll("[data-remove-key]").forEach((btn) => {
      btn.onclick = () => {
        // 按**值**删而不是按下标：队列里前一次删除已经改变了数组形状，
        // 闭包里那个下标到了 latest 上就指错位置了。
        const removed = keys[Number(btn.dataset.removeKey)];
        savePatch(entry, (cur) => {
          const next = keyArray(cur.key);
          const pos = next.indexOf(removed);
          if (pos >= 0) next.splice(pos, 1);
          return { key: next };
        }, "savedKeys", true);
      };
    });
  }
  // 抽屉里的快速编辑要串行化：在「顺序」输入框改完直接点「启用」时，
  // blur 与 click 会先后触发两个请求，而两者都带着**渲染时**的 entry 快照，
  // 后到的会用旧 order 覆盖先到的写入（R1-2）。
  //
  // ``patchOrFn`` 可以是对象，也可以是 ``(latest) => patch``：需要基于当前值
  // 计算的布尔翻转 / 数组增删必须传函数，否则两次排队都基于同一个旧快照，
  // 后一次会把前一次的结果覆盖掉（P1-10）。
  let drawerSaveChain = Promise.resolve();

  // 所有「读 state.entries 快照去开编辑器 / 复制」的入口都先等抽屉的串行保存
  // 队列排空（F-2）。只修其中一个入口等于没修，所以抽成公共包装。
  //
  // ``fn()`` 必须**在 try 内且 await**（0.4.8 审核 P2-7）：旧写法在 finally
  // 里就把 ``btn.disabled`` 恢复了，而 ``fn()`` 排在 finally 之后且没有 await
  // —— ``copyEntry`` 之类的异步任务还在飞行时按钮已经可以再点，慢网下双击
  // 就会并发发出两条 ``entry/save``，直接造出两份副本。
  async function runAfterDrawerSave(btn, fn) {
    const bookId = state.activeBookId;
    if (btn) btn.disabled = true;
    try {
      try {
        await drawerSaveChain;
      } catch {
        // 队列里的失败已经由 savePatch() 自己 toast + reload，这里只需继续。
      }
      // 等队列期间可能已经切书：不能再把旧书的 uid 开进新书的编辑器。
      if (state.activeBookId !== bookId) return;
      await fn();
    } finally {
      // 放在 try 的最外层：fn() 抛错也要解锁，否则按钮永久变灰。
      if (btn) btn.disabled = false;
    }
  }

  function savePatch(entry, patchOrFn, flashId, reopenInput) {
    const uid = String(entry.uid);
    const bookId = state.activeBookId;
    drawerSaveChain = drawerSaveChain.then(async () => {
      // 排队期间可能已切书：不再往新书上套旧结果。
      if (!bookId || state.activeBookId !== bookId) return;
      // 用当前列表里的最新快照，而不是闭包里的渲染期快照。
      //
      // **不能**回退成 `|| entry`（0.4.6 P2-7）：排队期间条目被删掉时，
      // 旧快照会让 `postEntry` 把整条条目再发一遍，后端 `api_entry_save`
      // 查无该 uid 就按「新建」写回磁盘 —— 已删的条目原地复活。
      // 抽屉只能对当前已加载的条目打开，未删除时必然能命中，所以直接早退。
      const latest = state.entries.find((x) => String(x.uid) === uid);
      if (!latest) return;
      const patch = typeof patchOrFn === "function" ? patchOrFn(latest) : patchOrFn;
      try {
        await postEntry(uid, { ...latest, ...patch }, bookId);
        flash(flashId || "savedOrder");
        if (reopenInput) setTimeout(() => { const input = $("#dKeyInput"); if (input) input.focus(); }, 0);
      } catch (err) {
        // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
        handleApiError(err);
        if (state.activeBookId !== bookId) return;
        toast(T("toast.entrySaveFailed", { error: err.message || err }));
        await reloadBook(); renderEntries(); if (state.drawerUid) renderDrawer();
      }
    });
    return drawerSaveChain;
  }

  /* ---------------- full-screen editor ---------------- */

  // 条目字段元数据：一张表同时驱动渲染、绑定、分区、徽章与「是否被 AstrBot 执行」。
  const V2_FORMATS = ["character_book", "character_card_v2"];
  // 标签走 trigger.<value> 词条，这里只保留酒馆的取值。
  const TRIGGER_TYPES = ["normal", "continue", "impersonate", "swipe", "regenerate", "quiet"];
  // 数据里存的是完整驼峰名（matchScenario 等），词条键则省掉 match 前缀
  // 并小写首字母（match.scenario），所以标签键要单独推导。
  const MATCH_SOURCES = [
    "matchCharacterDescription", "matchCharacterPersonality", "matchScenario",
    "matchPersonaDescription", "matchCharacterDepthPrompt", "matchCreatorNotes",
  ];
  const matchLabelKey = (key) => `match.${key.slice(5, 6).toLowerCase()}${key.slice(6)}`;

  // 辅助关键词逻辑的中文/英文标签。抽屉里曾直接显示原始数字（1/2/3），
  // 还把 0 硬编码成英文 "AND ANY"，和编辑器下拉的文案对不上。
  const LOGIC_KEYS = ["logic.andAny", "logic.notAll", "logic.notAny", "logic.andAll"];
  function logicLabel(value) {
    const index = Number(value ?? 0);
    return T(LOGIC_KEYS[index] || LOGIC_KEYS[0]);
  }

  function bookIsV2() {
    return V2_FORMATS.includes(String((state.book && state.book.format) || ""));
  }
  function charFilterOf(draft) {
    const raw = draft.characterFilter;
    return raw && typeof raw === "object" ? raw : { isExclude: false, names: [], tags: [] };
  }
  // Character Book V2 的 position 有三种形态：顶层字符串、extensions.position
  // 数字、以及缺省。后端 normalize_entry 已把 extensions.position 提到首位并
  // 用 "after_char" 补齐缺省（对齐酒馆导入器），这里只做显示层归一。
  const V2_POSITION_VALUES = ["before_char", "after_char", "before_system"];
  function positionValue(draft) {
    const raw = draft.position;
    if (bookIsV2()) {
      if (raw === undefined || raw === null || raw === "") return "after_char";
      // 数字来自 extensions.position；本下拉只表达 before/after 家族，
      // 非 0 的数值统一显示为 after，避免声称支持 AN/深度等槽位。
      if (typeof raw === "number") return raw === 0 ? "before_char" : "after_char";
      const text = String(raw);
      return V2_POSITION_VALUES.includes(text) ? text : "after_char";
    }
    if (raw === undefined || raw === null || raw === "") return 0;
    return raw;
  }
  function isDepthPosition() {
    if (bookIsV2()) return false;
    const value = Number(positionValue(editor.draft));
    return value === 4;
  }

  // section: basic | trigger | live（AstrBot 生效）| tavern（仅原样导出）
  const ENTRY_FIELDS = [
    { section: "basic", kind: "row", id: "eStateRow", fields: [
      { id: "eEnable", kind: "switch", label: "field.enable",
        get: (d) => !entryIsDisabled(d),
        // 普通 ST 世界书的权威字段只有 disable；无差别写 enabled 会把 V2 字段
        // 永久塞进源 JSON。
        set: (d, v) => { d.disable = !v; if (bookIsV2()) d.enabled = v; } },
      { id: "eConstant", kind: "switch", label: "field.constant",
        get: (d) => !!d.constant,
        set: (d, v) => {
          d.constant = v;
          if (v) {
            d.disable = false;
            if (bookIsV2()) d.enabled = true;
            // 开启常驻会把条目重新启用，上方「启用」开关必须跟着变。
            const en = document.getElementById("eEnable");
            if (en) en.className = "switch on";
          }
        } },
    ] },
    { section: "basic", kind: "text", id: "eComment", label: "field.comment",
      get: (d) => d.comment || "", set: (d, v) => { d.comment = v; } },
    { section: "basic", kind: "textarea", id: "eKeys", label: "field.keys", rows: 64,
      get: (d) => keyArray(d.key).join("\n"), set: (d, v) => { d.key = v.split("\n").map((x) => x.trim()).filter(Boolean); } },
    { section: "basic", kind: "textarea", id: "eSecondary", label: "field.secondary", rows: 52,
      get: (d) => keyArray(d.keysecondary).join("\n"), set: (d, v) => { d.keysecondary = v.split("\n").map((x) => x.trim()).filter(Boolean); } },
    { section: "basic", kind: "row", id: "eOrderRow", fields: [
      { id: "eOrder", kind: "number", label: "field.order", get: (d) => d.order ?? 100, set: (d, v) => { d.order = v; } },
      { id: "eProb", kind: "number", label: "field.probability", min: 0, max: 100,
        get: (d) => d.probability ?? 100,
        set: (d, v) => { d.probability = Math.max(0, Math.min(100, v)); } },
    ] },

    { section: "trigger", kind: "tri", id: "eWhole", label: "field.whole",
      hint: "field.wholeHint",
      get: (d) => (d.matchWholeWords === null || d.matchWholeWords === undefined ? "" : d.matchWholeWords ? "1" : "0"),
      set: (d, v) => { d.matchWholeWords = v === "" ? null : v === "1"; } },
    { section: "trigger", kind: "tri", id: "eCase", label: "field.case",
      get: (d) => (d.caseSensitive === null || d.caseSensitive === undefined ? "" : d.caseSensitive ? "1" : "0"),
      set: (d, v) => { d.caseSensitive = v === "" ? null : v === "1"; } },
    { section: "trigger", kind: "switch", id: "eRegex", label: "field.regex",
      get: (d) => !!d.useRegex, set: (d, v) => { d.useRegex = v; } },
    { section: "trigger", kind: "switch", id: "eSelective", label: "field.selective",
      get: (d) => d.selective !== false, set: (d, v) => { d.selective = v; } },
    { section: "trigger", kind: "select", id: "eLogic", label: "field.logic",
      options: [["0", "logic.andAny"], ["1", "logic.notAll"],
                ["2", "logic.notAny"], ["3", "logic.andAll"]],
      get: (d) => String(Number(d.selectiveLogic ?? 0)),
      set: (d, v) => { d.selectiveLogic = Number(v) || 0; } },
    { section: "trigger", kind: "text", id: "eGroup", label: "field.group",
      hint: "field.groupHint", get: (d) => d.group || "", set: (d, v) => { d.group = v; } },
    { section: "trigger", kind: "row", id: "eGroupRow", fields: [
      { id: "eGroupWeight", kind: "number", label: "field.groupWeight", get: (d) => d.groupWeight ?? 100, set: (d, v) => { d.groupWeight = v; } },
      { id: "eDepth", kind: "numberNull", label: "field.scanDepth", hint: "field.scanDepthHint",
        get: (d) => (d.scanDepth === null || d.scanDepth === undefined ? "" : d.scanDepth),
        set: (d, v) => { d.scanDepth = v; } },
    ] },
    { section: "trigger", kind: "row", id: "eGroupFlagsRow", fields: [
      { id: "eGroupOverride", kind: "switch", label: "field.groupOverride",
        get: (d) => !!d.groupOverride, set: (d, v) => { d.groupOverride = v; } },
      // 三态：酒馆用 entry.useGroupScoring ?? 全局设置，显式关闭必须与「未配置」区分。
      { id: "eGroupScoring", kind: "tri", label: "field.groupScoring",
        hint: "field.groupScoringHint",
        get: (d) => (d.useGroupScoring === null || d.useGroupScoring === undefined ? "" : d.useGroupScoring ? "1" : "0"),
        set: (d, v) => { d.useGroupScoring = v === "" ? null : v === "1"; } },
    ] },
    { section: "trigger", kind: "switch", id: "eUseProb", label: "field.useProbability",
      get: (d) => d.useProbability !== false, set: (d, v) => { d.useProbability = v; } },

    { section: "live", kind: "switch", id: "eNoRec", label: "field.preventRecursion",
      hint: "field.preventRecursionHint",
      get: (d) => !!d.preventRecursion, set: (d, v) => { d.preventRecursion = v; } },
    { section: "live", kind: "switch", id: "eExcludeRec", label: "field.excludeRecursion",
      get: (d) => !!d.excludeRecursion, set: (d, v) => { d.excludeRecursion = v; } },
    { section: "live", kind: "number", id: "eDelayRec", label: "field.delayRecursion",
      hint: "field.delayRecursionHint",
      get: (d) => (d.delayUntilRecursion === true ? 1 : Number(d.delayUntilRecursion) || 0),
      set: (d, v) => { d.delayUntilRecursion = v; } },
    { section: "live", kind: "row", id: "eTimedRow", fields: [
      { id: "eSticky", kind: "number", label: "field.sticky", get: (d) => d.sticky ?? 0, set: (d, v) => { d.sticky = v; } },
      { id: "eCooldown", kind: "number", label: "field.cooldown", get: (d) => d.cooldown ?? 0, set: (d, v) => { d.cooldown = v; } },
    ] },
    { section: "live", kind: "row", id: "eBudgetRow", fields: [
      { id: "eDelay", kind: "number", label: "field.delay", get: (d) => d.delay ?? 0, set: (d, v) => { d.delay = v; } },
      { id: "eIgnoreBudget", kind: "switch", label: "field.ignoreBudget",
        get: (d) => !!d.ignoreBudget, set: (d, v) => { d.ignoreBudget = v; } },
    ] },
    // `vectorized` 放在 `live` 区（与 core/field_spec.py 的 section 保持一致）：
    // 它是真正控制「是否建向量索引并参与语义召回」的开关。放在下方 tavern 区会
    // 被那个「酒馆专用字段，不在 AstrBot 侧生效」的横幅罩住 —— 用户会以为
    // 勾了也没用，于是永远建不出索引。
    { section: "live", kind: "switch", id: "eVectorized", label: "field.vectorized",
      hint: "field.vectorizedHint",
      get: (d) => !!d.vectorized, set: (d, v) => { d.vectorized = v; } },

    { section: "tavern", kind: "select", id: "ePosition", label: "field.position",
      optionsFor: () => (bookIsV2()
        ? [["before_char", "pos.before_char"], ["after_char", "pos.after_char"], ["before_system", "pos.before_system"]]
        : [["0", "pos.before_char"], ["1", "pos.after_char"], ["2", "pos.anTop"], ["3", "pos.anBottom"],
           ["4", "pos.atDepth"], ["5", "pos.emTop"], ["6", "pos.emBottom"], ["7", "pos.outlet"]]),
      get: (d) => String(positionValue(d)),
      set: (d, v) => { d.position = bookIsV2() ? v : Number(v) || 0; } },
    { section: "tavern", kind: "row", id: "eDepthRoleRow", gate: "depth", fields: [
      { id: "ePosDepth", kind: "number", label: "field.posDepth",
        get: (d) => d.depth ?? 4, set: (d, v) => { d.depth = v; } },
      { id: "eRole", kind: "select", label: "field.role",
        options: [["0", "role.system"], ["1", "role.user"], ["2", "role.assistant"]],
        get: (d) => String(Number(d.role ?? 0)), set: (d, v) => { d.role = Number(v) || 0; } },
    ] },
    { section: "tavern", kind: "text", id: "eOutlet", label: "field.outlet",
      get: (d) => d.outletName || "", set: (d, v) => { d.outletName = v; } },
    { section: "tavern", kind: "custom", id: "eCharFilter", label: "field.characterFilter",
      html: (d) => {
        const cf = charFilterOf(d);
        return `<div class="field-row"><span class="field-label">${esc(T("field.charFilterExclude"))}</span><button class="switch ${cf.isExclude ? "on" : "off"}" id="eCfExclude"><span class="knob"></span></button></div>
          <label style="display:block;margin:0 0 10px"><span style="display:block;font-size:11px;color:var(--muted);margin-bottom:4px">${esc(T("field.charFilterNames"))}</span>
          <textarea class="field" id="eCfNames" style="height:52px;padding:6px 8px;resize:vertical">${esc((cf.names || []).join("\n"))}</textarea></label>
          <label style="display:block;margin-bottom:10px"><span style="display:block;font-size:11px;color:var(--muted);margin-bottom:4px">${esc(T("field.charFilterTags"))}</span>
          <input class="field" id="eCfTags" value="${esc((cf.tags || []).join(", "))}" /></label>
          <div class="field-hint">${esc(T("field.charFilterHint"))}</div>`;
      },
      bind: (d, mark) => {
        const ex = document.getElementById("eCfExclude");
        if (ex) ex.onclick = () => {
          const cf = charFilterOf(d);
          cf.isExclude = !cf.isExclude;
          d.characterFilter = cf;
          ex.className = "switch " + (cf.isExclude ? "on" : "off");
          mark();
        };
        const names = document.getElementById("eCfNames");
        if (names) names.oninput = () => {
          const cf = charFilterOf(d);
          cf.names = names.value.split("\n").map((x) => x.trim()).filter(Boolean);
          d.characterFilter = cf; mark();
        };
        const tags = document.getElementById("eCfTags");
        if (tags) tags.oninput = () => {
          const cf = charFilterOf(d);
          cf.tags = tags.value.split(",").map((x) => x.trim()).filter(Boolean);
          d.characterFilter = cf; mark();
        };
      } },
    { section: "tavern", kind: "custom", id: "eTriggers", label: "field.triggers",
      html: (d) => {
        const active = Array.isArray(d.triggers) ? d.triggers.map(String) : [];
        return `<div class="tavern-checks">${TRIGGER_TYPES.map((value) =>
          `<label><input type="checkbox" data-trigger="${value}"${active.includes(value) ? " checked" : ""}/>${esc(T("trigger." + value))}</label>`).join("")}</div>
          <div class="field-hint">${esc(T("field.triggersHint"))}</div>`;
      },
      bind: (d, mark) => {
        document.querySelectorAll("[data-trigger]").forEach((cb) => {
          cb.onchange = () => {
            d.triggers = [...document.querySelectorAll("[data-trigger]")]
              .filter((el) => el.checked).map((el) => el.dataset.trigger);
            mark();
          };
        });
      } },
    { section: "tavern", kind: "text", id: "eAutomationId", label: "field.automationId",
      get: (d) => d.automationId || "", set: (d, v) => { d.automationId = v; } },
    { section: "tavern", kind: "custom", id: "eMatchSources", label: "field.matchSources",
      html: (d) => `<div class="tavern-checks">${MATCH_SOURCES.map((key) =>
        `<label><input type="checkbox" data-match-src="${key}"${d[key] ? " checked" : ""}/>${esc(T(matchLabelKey(key)))}</label>`).join("")}</div>`,
      bind: (d, mark) => {
        document.querySelectorAll("[data-match-src]").forEach((cb) => {
          cb.onchange = () => { d[cb.dataset.matchSrc] = cb.checked; mark(); };
        });
      } },
  ];

  const SECTION_META = {
    basic: { titleKey: "section.basic" },
    trigger: { titleKey: "section.trigger" },
    live: { titleKey: "section.live", className: "sec-live" },
    tavern: {
      titleKey: "section.tavern",
      className: "sec-tavern",
      bannerKey: "tavern.bannerBody",
    },
  };

  // DOM 控件 id → 规范字段名，用于查询后端下发的 effect（不生效 / 生效）。
  const FIELD_KEYS = {
    eComment: "comment", eKeys: "key", eSecondary: "keysecondary",
    eEnable: "disable", eConstant: "constant", eOrder: "order", eProb: "probability",
    eWhole: "matchWholeWords", eCase: "caseSensitive", eRegex: "useRegex",
    eSelective: "selective", eLogic: "selectiveLogic", eGroup: "group",
    eGroupWeight: "groupWeight", eDepth: "scanDepth",
    eGroupOverride: "groupOverride", eGroupScoring: "useGroupScoring",
    eUseProb: "useProbability",
    eNoRec: "preventRecursion", eExcludeRec: "excludeRecursion",
    eDelayRec: "delayUntilRecursion", eSticky: "sticky", eCooldown: "cooldown",
    eDelay: "delay", eIgnoreBudget: "ignoreBudget",
    ePosition: "position", ePosDepth: "depth", eRole: "role", eOutlet: "outletName",
    eCharFilter: "characterFilter", eTriggers: "triggers",
    eAutomationId: "automationId", eVectorized: "vectorized",
    eMatchSources: "matchScenario",
  };
  function fieldEffect(id, fallbackSection) {
    const key = FIELD_KEYS[id];
    const spec = key ? (state.fieldSpecs || []).find((item) => item.key === key) : null;
    if (spec) return spec.effect;
    return fallbackSection === "tavern" ? "noop" : "live";
  }
  function bandHtml(id, fallbackSection) {
    const effect = fieldEffect(id, fallbackSection);
    if (effect === "noop") return `<span class="field-band">${esc(T("band.noop"))}</span>`;
    if (effect === "partial") {
      const enabled = !!(state.partialEnabled || {})[FIELD_KEYS[id]];
      return enabled
        ? `<span class="field-band partial">${esc(T("band.partial"))}</span>`
        : `<span class="field-band">${esc(T("band.noop"))}</span>`;
    }
    return "";
  }

  function controlHtml(f, d) {
    if (f.kind === "custom") return f.html(d);
    const value = f.get(d);
    // 开关的初始配色必须与 bindOneField() 的点击分支（P2-15e）保持一致：
    // 「常驻」开着是蓝色三态（.constant），其余开关才是绿色（.on）。
    // 只写 `value ? "on" : "off"` 会让常驻开关打开时先显示绿色，
    // 用户必须点两下才看到蓝色。
    const switchCls = f.id === "eConstant" && value ? "constant" : value ? "on" : "off";
    if (f.kind === "switch") {
      return `<button class="switch ${switchCls}" id="${f.id}"><span class="knob"></span></button>`;
    }
    if (f.kind === "number") {
      const extra = `${f.min !== undefined ? ` min="${f.min}"` : ""}${f.max !== undefined ? ` max="${f.max}"` : ""}`;
      return `<input class="field" id="${f.id}" type="number"${extra} value="${Number(value ?? 0)}" />`;
    }
    if (f.kind === "numberNull") {
      return `<input class="field" id="${f.id}" type="number" value="${value === "" ? "" : Number(value)}" placeholder="${esc(T("field.inheritShort"))}" />`;
    }
    if (f.kind === "tri") {
      return `<select class="field" id="${f.id}">
        <option value=""${value === "" ? " selected" : ""}>${esc(T("field.inherit"))}</option>
        <option value="1"${value === "1" ? " selected" : ""}>${esc(T("field.on"))}</option>
        <option value="0"${value === "0" ? " selected" : ""}>${esc(T("field.off"))}</option>
      </select>`;
    }
    if (f.kind === "select") {
      const options = f.optionsFor ? f.optionsFor() : f.options;
      return `<select class="field" id="${f.id}">${options.map(([v, t]) =>
        `<option value="${esc(v)}"${String(value) === String(v) ? " selected" : ""}>${esc(T(t))}</option>`).join("")}</select>`;
    }
    if (f.kind === "textarea") {
      return `<textarea class="field" id="${f.id}" style="height:${f.rows || 52}px;padding:6px 8px;resize:vertical">${esc(value || "")}</textarea>`;
    }
    return `<input class="field" id="${f.id}" value="${esc(value || "")}" />`;
  }

  function labelHtml(f, section) {
    const band = bandHtml(f.id, section || f.section);
    const hint = f.hint ? `<div class="field-hint">${esc(T(f.hint))}</div>` : "";
    return `<span style="display:block;font-size:11px;color:var(--muted);margin-bottom:4px">${esc(T(f.label))}${band}</span>${hint}`;
  }

  function fieldHtml(f, d) {
    if (f.kind === "row") {
      const gate = f.gate === "depth" && !isDepthPosition() ? " disabled" : "";
      return `<div class="field-row${gate}" id="${f.id}" style="align-items:flex-start;border-bottom:0;padding:0;margin-bottom:10px;gap:10px">${
        f.fields.map((sub) => `<div style="flex:1;min-width:0">${labelHtml({ ...sub, section: f.section }, f.section)}${controlHtml(sub, d)}</div>`).join("")
      }</div>`;
    }
    const band = bandHtml(f.id, f.section);
    const hint = f.hint ? `<div class="field-hint">${esc(T(f.hint))}</div>` : "";
    if (f.kind === "switch") {
      return `<div class="field-row"><span class="field-label">${esc(T(f.label))}${band}</span>${controlHtml(f, d)}</div>${hint}`;
    }
    if (f.kind === "custom") {
      // 自定义字段自带完整结构（多个子控件），不能用 <label> 包裹：
      // label 会把第一个可标注控件（例如排除模式开关）当成目标，
      // 点标题文字也会拨动它。改用 div，标题依旧作为分组标题显示。
      return `<div style="margin-bottom:10px">`
        + `<span style="display:block;font-size:11px;color:var(--muted);margin-bottom:4px">${esc(T(f.label))}${band}</span>`
        + hint + f.html(d) + "</div>";
    }
    return `<label style="display:block;margin-bottom:10px"><span style="display:block;font-size:11px;color:var(--muted);margin-bottom:4px">${esc(T(f.label))}${band}</span>${hint}${controlHtml(f, d)}</label>`;
  }

  function renderEditor() {
    const d = editor.draft;
    if (!d) return;
    $("#editorTitle").textContent = T("editor.title", { book: state.book.name, entry: entryTitle(d) });
    updateEditorStatus();
    $("#charCount").textContent = T("editor.charCount", { count: String(d.content || "").length });
    $("#editorContent").value = d.content || "";
    // 先构造完整 HTML 再写入：任一字段抛异常都不会污染已经打开的旧编辑器 DOM。
    try {
      const sections = ["basic", "trigger", "live", "tavern"];
      const html = sections.map((name) => {
        const meta = SECTION_META[name];
        const fields = ENTRY_FIELDS.filter((f) => f.section === name);
        if (!fields.length) return "";
        // 每个分区一张大卡片、每条字段一格（`.ed-item`）。
        //
        // 把 `fieldHtml()` 整体包进 `.ed-item` 而不是只包控件，是因为一个字段
        // 可能同时包含控件与下方的 `.field-hint`（如「延迟到递归层级」）。
        // 只有整组同属一格，分隔线才会落在说明**下面**，悬停高亮也才是整组一起亮
        // —— 否则说明文字会被划到下一格去，读起来像属于下一个字段。
        const items = fields.map((f) => `<div class="ed-item">${fieldHtml(f, d)}</div>`).join("");
        return `<div class="ed-sec ${meta.className || ""}">`
          + `<div class="sec-title ${meta.className || ""}">${esc(T(meta.titleKey))}</div>`
          + (meta.bannerKey ? `<div class="tavern-banner">${esc(T(meta.bannerKey))}</div>` : "")
          + `<div class="ed-sec-body">${items}</div>`
          + `</div>`;
      }).join("");
      $("#editorLeft").innerHTML = html;
      bindEditorFields();
      updateUndoRedo();
      setEditorSaveBlocked(false);
    } catch (error) {
      showEditorRenderError(error);
    }
  }

  function openEditor(uid) {
    const entry = state.entries.find((e) => String(e.uid) === String(uid));
    if (!entry) return;
    // 界面选中的书与已加载的条目必须属于同一本书，否则草稿归属不明。
    if (!state.book || state.book.id !== state.activeBookId) return toast(T("editor.switchBlocked"));
    editor.entry = entry;
    editor.isNew = false;
    editor.bookId = state.activeBookId;
    editor.saving = false;
    editor.draft = JSON.parse(JSON.stringify(entry));
    editor.initial = JSON.stringify(editor.draft);
    editor.history = [String(editor.draft.content || "")];
    editor.index = 0;
    // 每次打开都是全新编辑事务，不得继承上一条目的阻断状态。
    setEditorSaveBlocked(false);
    $("#editorMask").classList.add("open");
    renderEditor();
  }
  // 新条目的初始字段与以前「立即创建」时的默认值保持一致。
  function newEntryDraft() {
    return {
      comment: T("entries.newEntryDefault"),
      key: [T("entries.newKeyDefault")],
      keysecondary: [],
      content: "",
      constant: false,
      disable: false,
      order: 100,
      probability: 100,
    };
  }
  // 只有当用户点「保存」时才真正写入；关闭或不保存不会产生空条目。
  function openNewEntry() {
    if (!state.book) return toast(T("toast.pickBookFirst"));
    if (state.loading) return toast(T("entries.tipLoadingNew"));
    editor.entry = null;
    editor.isNew = true;
    editor.bookId = state.activeBookId;
    editor.saving = false;
    editor.draft = newEntryDraft();
    editor.initial = JSON.stringify(editor.draft);
    editor.history = [""];
    editor.index = 0;
    setEditorSaveBlocked(false);
    $("#editorMask").classList.add("open");
    renderEditor();
  }
  function closeEditor() {
    if (!editor.draft) return;
    // 请求飞行期间不允许关闭：否则 hideEditor() 会把 editor.saving 清掉，
    // 而请求回调还在路上，用户以为已取消但实际刚落盘。
    if (editor.saving) return toast(T("editor.saveBlocked"));
    // 未改动（含刚打开就关掉的新建草稿）直接关闭，不打扰用户。
    // 填了内容后 draft 与 initial 不同，才会进下面的三选一。
    const dirty = JSON.stringify(editor.draft) !== editor.initial;
    if (!dirty) return hideEditor();
    if (editor.renderBlocked) {
      // 左侧渲染失败时保存已被禁止；若仍只给「保存并关闭」，用户会被困在编辑器里。
      return askConfirm({
        title: T("confirm.unsavedTitle"), message: T("editor.renderFailedDiscard"),
        ok: T("common.discardAndClose"), danger: true, onOk: hideEditor
      });
    }
    // 三选一：取消＝留在这里继续改；放弃＝直接关掉不保存；保存并关闭＝先存再关。
    // 少了「放弃」，用户想丢弃改动就只剩「取消」这一条，点完又回到编辑器。
    askConfirm({
      title: T("confirm.unsavedTitle"), message: T("confirm.unsavedBody"),
      discard: T("common.discard"), onDiscard: hideEditor,
      ok: T("confirm.saveAndClose"), onOk: saveEditor
    });
  }
  function hideEditor() {
    // 必须清掉未到期的防抖：pushHistory() 的回调会写 editor.history /
    // editor.index，若在关闭后 400ms 内打开了另一条条目，旧正文就会被压进
    // 新条目的撤销栈，按 Ctrl+Z 会把新条目替换成上一条的内容。
    if (editor.timer) {
      clearTimeout(editor.timer);
      editor.timer = null;
    }
    $("#editorMask").classList.remove("open");
    editor.entry = null;
    editor.isNew = false;
    editor.bookId = null;
    editor.saving = false;
    editor.draft = null;
    editor.initial = "";
    editor.history = [];
    editor.index = -1;
    // 退出后不能让坏状态泄漏给下一条目
    setEditorSaveBlocked(false);
  }
  // 编辑器里是否有未保存改动；新建草稿一律算未保存。
  function editorIsDirty() {
    if (!editor.draft) return false;
    return !!editor.isNew || JSON.stringify(editor.draft) !== editor.initial;
  }
  // 保存按钮的禁用态 = 渲染阻断 或 请求进行中。两者语义不同：
  // renderBlocked 只在**渲染失败**时置真（持久，直到重新渲染成功）；
  // saving 只在请求飞行期间为真（短暂）。混用一个标志会让保存失败后
  // 永久置灰（0.4.1 及之前的 P0 缺陷）。
  function syncEditorSaveButton() {
    const btn = $("#editorSave");
    if (btn) btn.disabled = !!(editor.renderBlocked || editor.saving);
  }
  // 保存阻断只有一个入口：标志与按钮禁用必须同时更新，避免日后只改一半。
  function setEditorSaveBlocked(blocked) {
    editor.renderBlocked = !!blocked;
    syncEditorSaveButton();
  }
  function showEditorRenderError(error) {
    console.error("WorldInfo editor render failed", error);
    setEditorSaveBlocked(true);
    $("#editorLeft").textContent = T("editor.renderFailed");
    updateUndoRedo();
  }
  function updateEditorStatus() {
    if (!editor.draft) return;
    // 新建条目还没落盘，一律按未保存显示，不能让「已保存」误导用户。
    const dirty = editor.isNew || JSON.stringify(editor.draft) !== editor.initial;
    const st = $("#editorStatus");
    st.textContent = dirty ? T("editor.statusDirty") : T("editor.statusSaved");
    st.className = "status" + (dirty ? " dirty" : "");
  }
  function bindOneField(f, d, mark) {
    const el = document.getElementById(f.id);
    if (!el) return;
    if (f.kind === "switch") {
      el.onclick = () => {
        f.set(d, !f.get(d));
        const on = !!f.get(d);
        // 常驻使用蓝色三态，其余开关使用绿/灰
        const cls = f.id === "eConstant" && on ? "constant" : on ? "on" : "off";
        el.className = "switch " + cls;
        if (f.id === "eConstant") {
          const en = document.getElementById("eEnable");
          if (en) en.className = "switch " + (d.disable ? "off" : "on");
        }
        mark();
      };
      return;
    }
    if (f.kind === "number") {
      el.oninput = () => { f.set(d, Number(el.value) || 0); mark(); };
      return;
    }
    if (f.kind === "numberNull") {
      el.oninput = () => { f.set(d, el.value === "" ? null : Number(el.value)); mark(); };
      return;
    }
    if (f.kind === "tri" || f.kind === "select") {
      el.onchange = () => {
        f.set(d, el.value);
        mark();
        if (f.id === "ePosition") {
          // 只切「深度/角色」那一行的禁用态，不整区重绘：整区重绘会让左栏
          // 滚动位置回到顶部、右侧正文的光标也被重置（P2-18）。
          const depthRow = $("#eDepthRoleRow");
          if (depthRow) depthRow.classList.toggle("disabled", !isDepthPosition());
        }
      };
      return;
    }
    el.oninput = () => {
      f.set(d, el.value);
      // 备注清空后必须回退到正规标题（首关键词 / uid），否则顶栏会变成
      // 「世界书 · 」（尾部一个空）。复用 entryTitle() 保证与列表一致（L-10）。
      if (f.id === "eComment") {
        $("#editorTitle").textContent = T("editor.title", {
          book: state.book.name,
          entry: entryTitle({ ...d, comment: el.value }),
        });
      }
      mark();
    };
  }
  function bindEditorFields() {
    const d = editor.draft;
    const mark = () => updateEditorStatus();
    for (const f of ENTRY_FIELDS) {
      if (f.kind === "row") {
        f.fields.forEach((sub) => bindOneField(sub, d, mark));
      } else if (f.kind === "custom") {
        f.bind(d, mark);
      } else {
        bindOneField(f, d, mark);
      }
    }
  }
  function pushHistory(value) {
    clearTimeout(editor.timer);
    editor.timer = setTimeout(() => {
      editor.timer = null;
      if (editor.history[editor.index] === value) return;
      editor.history = editor.history.slice(0, editor.index + 1);
      editor.history.push(value);
      if (editor.history.length > 50) editor.history.shift();
      editor.index = editor.history.length - 1;
      updateUndoRedo();
    }, 400);
  }
  // 把未到期的防抖立即落定。
  // 不先 flush 就 undo 会跳过中间状态；且残留的定时器会在 400ms 后把
  // 撤销后的旧文本重新压到栈顶（P1-16）。
  function flushHistory() {
    if (!editor.timer) return;
    clearTimeout(editor.timer);
    editor.timer = null;
    const value = editor.draft ? String(editor.draft.content || "") : "";
    if (editor.history[editor.index] === value) return;
    editor.history = editor.history.slice(0, editor.index + 1);
    editor.history.push(value);
    if (editor.history.length > 50) editor.history.shift();
    editor.index = editor.history.length - 1;
  }
  function updateUndoRedo() {
    // 「有未落定的历史」也要算可撤回：pushHistory 是 400ms 防抖，窗口内
    // editor.index 还没动，但用户的输入已经生效。只看 index 会让工具栏按钮
    // 在刚打完字时是灰的（P2-13）。undo() 第一件事就是 flushHistory()，
    // 所以这里放行是安全的。
    const hasPending = Boolean(
      editor.timer
      && editor.draft
      && String(editor.draft.content || "") !== editor.history[editor.index],
    );
    const canUndo = editor.index > 0 || hasPending;
    const canRedo = editor.index < editor.history.length - 1;
    $("#undoBtn").disabled = !canUndo;
    $("#redoBtn").disabled = !canRedo;
    $("#undoBtn").style.opacity = canUndo ? 1 : 0.45;
    $("#redoBtn").style.opacity = canRedo ? 1 : 0.45;
  }
  function undo() {
    flushHistory();
    if (editor.index <= 0) { updateUndoRedo(); return; }
    editor.index--;
    editor.draft.content = editor.history[editor.index];
    $("#editorContent").value = editor.draft.content;
    $("#charCount").textContent = T("editor.charCount", { count: editor.draft.content.length });
    updateUndoRedo(); updateEditorStatus();
  }
  function redo() {
    // redo 前也要把挂起的防抖落定，否则继续按键时比较的基准是旧的。
    flushHistory();
    if (editor.index >= editor.history.length - 1) { updateUndoRedo(); return; }
    editor.index++;
    editor.draft.content = editor.history[editor.index];
    $("#editorContent").value = editor.draft.content;
    $("#charCount").textContent = T("editor.charCount", { count: editor.draft.content.length });
    updateUndoRedo(); updateEditorStatus();
  }
  async function saveEditor() {
    // 渲染失败时保存被阻断；Ctrl+S 直接调用本函数，不能只依赖按钮 disabled。
    if (!editor.draft || editor.renderBlocked) return;
    // 已在请求中：按钮已置灰，但 Ctrl+S 不走按钮，必须在这里再挡一次。
    if (editor.saving) return;
    // 一次保存必须绑定打开编辑器时的那本书，不能读可能已变化的全局状态。
    const bookId = editor.bookId;
    const draft = editor.draft;
    if (!bookId || bookId !== state.activeBookId) return toast(T("editor.switchBlocked"));

    editor.saving = true;
    // 保存序号：createEntry() 会先 hideEditor()（它把 editor.saving 清掉），
    // 用户在这之后立刻重开编辑器保存时，外层 finally 会把**新一轮**的 saving
    // 提前解锁（R2-1）。只有序号未变时才允许 finally 动 saving。
    const saveToken = ++editor.saveToken;
    syncEditorSaveButton();
    try {
      if (editor.isNew) {
        await createEntry(draft, bookId);
      } else {
        await postEntry(editor.entry.uid, draft, bookId);
        editor.initial = JSON.stringify(draft);
        hideEditor();
        if (state.drawerUid) renderDrawer();
        toast(T("toast.entrySaved"));
      }
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      toast(T("toast.entrySaveFailed", { error: err.message || err }));
    } finally {
      // 期间已经开始了另一轮保存：saving 属于新的那一轮，不能在这里清。
      if (saveToken === editor.saveToken) {
        editor.saving = false;
        // 失败后必须恢复按钮，但渲染阻断依旧有效；两者不能互相解锁。
        syncEditorSaveButton();
      }
    }
  }
  // 新条目只有走到这里才落盘；失败时保留草稿供用户修正后重试。
  async function createEntry(draft, bookId) {
    if (!bookId || bookId !== state.activeBookId) {
      toast(T("editor.switchBlocked"));
      return;
    }
    let res;
    try {
      res = await bridge.apiPost("entry/save", { book_id: bookId, uid: "", entry: draft });
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      toast(T("toast.createFailed", { error: err.message || err }));
      return;
    }
    editor.isNew = false;
    editor.initial = JSON.stringify(draft);
    hideEditor();
    // 创建成功但用户已切到别的书：只提示已创建，不刷新当前列表。
    if (bookId !== state.activeBookId) {
      toast(T("toast.entryCreated"));
      return;
    }
    if (res && res.revision) state.revision = res.revision;
    toast(T("toast.entryCreated"));
    try {
      await refreshBooks();
      // 拉全量页期间用户可能已经切到别的书：waitAll 结束后再校验一次，
      // 否则会把新书的页码改到末页（P1-11）。
      if (bookId !== state.activeBookId) return;
      renderLibrary();
      // 新增条目会改变分页结构（offsets 全部后移），必须重新取一次分页快照。
      // waitAll：默认 reloadBook 返回时只加载了首页，state.page=1e6 算出来的
      // 末页在只加载首页时会直接落空，大书新建完看不到刚加的条目（R2-1）。
      await reloadBook({ waitAll: true });
      if (bookId !== state.activeBookId) return;
      state.page = 1e6;
      renderEntries();
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      // 条目已经创建，不能把列表刷新失败说成创建失败。
      toast(T("toast.listRefreshFailed", { error: err.message || err }));
    }
  }

  /* ---------------- scope modal ---------------- */

  // 生效范围弹窗：会话维度 AND 人格维度。
  //
  // 结构：
  //   [分组专属] □ 继承本书  ← 勾选时下面两栏整体置灰
  //   ┌ 生效会话：○ 全部会话 / ○ 指定会话（展开会话列表）
  //   ┌ 生效人格：○ 全部人格 / ○ 指定人格（展开人格列表）
  //   底部提示：两栏是「且」关系
  //
  // 与旧版的关键差异：旧版把 inherit 当作第三个 radio 与会话模式并列，
  // 新版把它提成独立开关，因为它是**维度之上**的语义（继承 = 两栏都不生效）。
  async function openScope(kind, id) {
    const isGroup = kind === "group";
    const group = isGroup ? state.groups.find((g) => g.id === id) : null;
    const book = isGroup ? null : state.books.find((b) => b.id === id);
    if (isGroup && !group) return;
    if (!isGroup && !book) return;

    // 人格列表随时可能在 Dashboard 里被改，每次打开都重拉一次。
    // `/personas` 只读内存表，没有 DB 开销；不重拉会把新建的人格误标成「已不存在」。
    //
    // 令牌必须用前置自增（与 openMatchTest 一致）：
    //   · 用 `const seq = modalOpenSeq` 只能挡住「范围 → 设置」（后者真的
    //     调了 modal()，令牌会变），挡不住「书 A 范围 → 书 B 范围」——
    //     两次点击快照到同一个值，A 先返回时通过检查、打开弹窗并把令牌 +1，
    //     反而让用户最后点的 B 被丢掉。
    //   · 前置自增让后一次点击天然拿到更大的令牌，先发的请求必然过期。
    const seq = ++modalOpenSeq;
    await refreshPersonas();
    if (seq !== modalOpenSeq) return;

    const current = isGroup ? group.scope : (book.book_scope || book.scope || scopeDefault());
    const selected = new Set((current && current.target_umos) || []);
    const personaSelected = new Set((current && current.persona_ids) || []);
    let inherit = isGroup && !current;
    let chatMode = current && current.mode === "selected" ? "selected" : "global";
    let personaMode = current && current.persona_mode === "selected" ? "selected" : "all";

    const personaKnown = new Set((state.personas || []).map((p) => p.id));
    // 「已绑定但不存在」的人格取打开弹窗那一刻的快照。
    //
    // 不能用实时的 personaSelected 推导：用户取消勾选后该项就不在
    // personaSelected 里，下一次搜索重绘会把它从列表里彻底抹掉，
    // 保存前再也勾不回来（P2-11）。
    const initialMissing = [...personaSelected].filter((pid) => !personaKnown.has(pid));

    // 列表单独抽出来：添加目标 / 搜索时只重绘 #scopeList，不重建整个弹窗。
    // 整体重建会把「已添加」提示（scope.addedHint）立即抹掉，也会重置用户的
    // 搜索输入（S-3）。
    const targetKnown = new Set((state.targets || []).map((t) => t.umo));
    // 「已绑定但不在候选列表」的 UMO 取打开弹窗那一刻的快照。
    //
    // 为什么必须有它：用户可以给某本书绑一个 UMO，再从候选列表里点 ✕ 移除它
    // （或由原生配置 default_scope_umos 直接建书）。没有这个占位项时，重新打开
    // 「生效范围」完全看不到该 UMO —— 既看不见也无法取消勾选，但保存后它依旧
    // 生效。与人格维度的 initialMissing 是同一个坑，写法也保持一致。
    //
    // 同样不能用实时的 selected 推导：用户取消勾选后该项就不在 selected 里，
    // 下一次搜索重绘会把它彻底抹掉，保存前再也勾不回来（P2-11 同一个原因）。
    const initialMissingTargets = [...selected].filter((u) => !targetKnown.has(u));

    const listRows = (query) => {
      const q = (query || "").trim().toLowerCase();
      // 已通过手动输入框重新加回 state.targets 的 UMO 不再渲染红色缺失行（F-3）：
      // 快照里它仍是「缺失」，但实时列表里已经有了，两者同时渲染会出现两条
      // data-umo 相同的行，取消勾选一条时另一条视觉上仍勾着。
      const liveUmos = new Set((state.targets || []).map((t) => t.umo));
      const missing = initialMissingTargets.filter(
        (u) => !liveUmos.has(u) && (!q || u.toLowerCase().includes(q)),
      );
      const list = state.targets.filter((t) => !q || `${t.display_name} ${t.umo}`.toLowerCase().includes(q));
      const rows = [];
      for (const umo of missing) {
        rows.push(`
              <label class="scope-target-row scope-persona-missing">
                <input type="checkbox" data-umo="${esc(umo)}" ${selected.has(umo) ? "checked" : ""} ${chatMode === "selected" ? "" : "disabled"} />
                <span class="scope-target-copy"><b>${esc(umo)}</b><small>${esc(T("scope.targetMissing"))}</small></span>
              </label>`);
      }
      for (const t of list) {
        rows.push(`
              <label class="scope-target-row">
                <input type="checkbox" data-umo="${esc(t.umo)}" ${selected.has(t.umo) ? "checked" : ""} ${chatMode === "selected" ? "" : "disabled"} />
                <span class="scope-target-copy"><b>${esc(t.display_name || t.umo)}${t.source === "manual" ? `<i class="manual-tag">${esc(T("scope.manualTag"))}</i>` : ""}</b><small>${esc(t.umo)}</small></span>
                <button class="icon-btn scope-target-del" data-del-umo="${esc(t.umo)}" title="${esc(T("scope.removeTarget"))}">✕</button>
              </label>`);
      }
      return rows.length ? rows.join("") : `<div class="scope-empty">${esc(T("scope.noTargetsLong"))}</div>`;
    };

    // 人格勾选列表。已绑定但当前不存在的人格要置顶并以警告样式显示 ——
    // 否则用户只能看到一堆陌生 ID，无法知道自己绑定的人格已被改名/删除。
    const personaRows = (query) => {
      const q = (query || "").trim().toLowerCase();
      const known = (state.personas || []).filter(
        (p) => !q || `${p.name || ""} ${p.id}`.toLowerCase().includes(q),
      );
      const missing = initialMissing.filter((pid) => !q || pid.toLowerCase().includes(q));
      const rows = [];
      for (const pid of missing) {
        // 宿主没有 persona 接口时，“不存在”只是无法确认，不能标红吓人（P1-5）。
        const missCls = state.personasAvailable ? " scope-persona-missing" : "";
        rows.push(`
              <label class="scope-target-row${missCls}">
                <input type="checkbox" data-persona="${esc(pid)}" ${personaSelected.has(pid) ? "checked" : ""} ${personaMode === "selected" ? "" : "disabled"} />
                <span class="scope-target-copy"><b>${esc(personaDisplayLabel(pid))}</b></span>
              </label>`);
      }
      for (const p of known) {
        rows.push(`
              <label class="scope-target-row">
                <input type="checkbox" data-persona="${esc(p.id)}" ${personaSelected.has(p.id) ? "checked" : ""} ${personaMode === "selected" ? "" : "disabled"} />
                <span class="scope-target-copy"><b>${esc(p.name || p.id)}</b></span>
              </label>`);
      }
      if (rows.length) return rows.join("");
      // 「宿主不支持人格查询」与「还没创建过人格」是两件事，不能共用一句话。
      if (!state.personasAvailable) {
        return `<div class="scope-empty">${esc(T("scope.personasUnavailable"))}</div>`;
      }
      return `<div class="scope-empty">${esc(T("scope.noPersonas"))}</div>`;
    };

    const render = (query) => {
      const head = `
        <h3>${esc(T(isGroup ? "scope.groupTitle" : "scope.title", { name: isGroup ? group.name : book.name }))}</h3>
        <p>${esc(T(isGroup ? "scope.groupIntro" : "scope.bookIntro"))}</p>
        <div class="modal-body">
        ${isGroup ? `<div class="scope-inherit"><label><input type="checkbox" id="scopeInherit" ${inherit ? "checked" : ""}/> ${esc(T("lib.inherit"))}</label></div>` : ""}
        <div class="scope-section">
          <div class="scope-section-head">${esc(T("scope.chatSection"))}</div>
          <div class="scope-radios" id="scopeChatModes">
            <label><input type="radio" name="chatMode" value="global" ${chatMode === "global" ? "checked" : ""}/> ${esc(T("scope.modeGlobal"))}</label>
            <label><input type="radio" name="chatMode" value="selected" ${chatMode === "selected" ? "checked" : ""}/> ${esc(T("scope.modeSelected"))}</label>
          </div>
          <div id="scopeSelectedPane"${chatMode === "selected" ? "" : " hidden"}>
            <div style="padding:0 18px"><input class="field" id="scopeSearch" placeholder="${esc(T("scope.filterTargets"))}" value="${esc(query || "")}" /></div>
            <div class="scope-manual">
              <select class="field" id="scopeTargetKind" title="${esc(T("scope.targetKind"))}">
                <option value="GroupMessage">${esc(T("scope.kindGroup"))}</option>
                <option value="FriendMessage">${esc(T("scope.kindPrivate"))}</option>
              </select>
              <input class="field" id="scopePlatform" list="scopePlatformList" placeholder="${esc(T("scope.platformName"))}" title="${esc(T("scope.platformNameTitle"))}" />
              <datalist id="scopePlatformList"></datalist>
            </div>
            <div class="scope-manual">
              <input class="field" id="scopeManual" placeholder="${esc(T("scope.manualPlaceholder"))}" />
              <button class="btn" id="scopeAddBtn" ${chatMode === "selected" ? "" : "disabled"}>${esc(T("scope.add"))}</button>
            </div>
            <div class="scope-hint" id="scopeHint"></div>
            <div class="scope-target-list" id="scopeList" style="margin:10px 18px">
              ${listRows(query)}
            </div>
          </div>
        </div>
        <div class="scope-section">
          <div class="scope-section-head">${esc(T("scope.personaSection"))}</div>
          <div class="scope-radios" id="scopePersonaModes">
            <label><input type="radio" name="personaMode" value="all" ${personaMode === "all" ? "checked" : ""}/> ${esc(T("scope.personaAll"))}</label>
            <label><input type="radio" name="personaMode" value="selected" ${personaMode === "selected" ? "checked" : ""}/> ${esc(T("scope.personaSelected"))}</label>
          </div>
          <div id="scopePersonaPane"${personaMode === "selected" ? "" : " hidden"}>
            <div style="padding:0 18px"><input class="field" id="scopePersonaSearch" placeholder="${esc(T("scope.filterPersonas"))}" /></div>
            <div class="scope-target-list" id="scopePersonaList" style="margin:10px 18px">
              ${personaRows("")}
            </div>
          </div>
        </div>
        <div class="scope-hint scope-and-hint">${esc(T("scope.andHint"))}</div>
        </div>
        <div class="modal-foot"><button class="btn primary" data-act="save">${esc(T("common.save"))}</button></div>`;
      const handle = modal(head, (m) => {
        // 两栏的显隐与禁用必须一起算：只改一个 pane 的话，切到「全部人格」
        // 后人格列表仍可勾选，用户会以为设置生效了。
        const syncMode = () => {
          const disabledAll = !!inherit;
          const chatPane = document.getElementById("scopeSelectedPane");
          if (chatPane) chatPane.hidden = disabledAll || chatMode !== "selected";
          const personaPane = document.getElementById("scopePersonaPane");
          if (personaPane) personaPane.hidden = disabledAll || personaMode !== "selected";
          document.querySelectorAll("#scopeChatModes input").forEach((r) => { r.disabled = disabledAll; });
          document.querySelectorAll("#scopePersonaModes input").forEach((r) => { r.disabled = disabledAll; });
          document.querySelectorAll("#scopeList input[type=checkbox]").forEach((cb) => {
            cb.disabled = disabledAll || chatMode !== "selected";
          });
          document.querySelectorAll("#scopePersonaList input[type=checkbox]").forEach((cb) => {
            cb.disabled = disabledAll || personaMode !== "selected";
          });
          const addBtn = document.getElementById("scopeAddBtn");
          if (addBtn) addBtn.disabled = disabledAll || chatMode !== "selected";
          const search = document.getElementById("scopeSearch");
          if (search) search.disabled = disabledAll || chatMode !== "selected";
          const personaSearch = document.getElementById("scopePersonaSearch");
          if (personaSearch) personaSearch.disabled = disabledAll || personaMode !== "selected";
        };
        const inheritBox = document.getElementById("scopeInherit");
        if (inheritBox) inheritBox.onchange = () => { inherit = inheritBox.checked; syncMode(); };
        document.querySelectorAll("input[name=chatMode]").forEach((radio) => {
          radio.onchange = () => { chatMode = radio.value; syncMode(); };
        });
        document.querySelectorAll("input[name=personaMode]").forEach((radio) => {
          radio.onchange = () => { personaMode = radio.value; syncMode(); };
        });
        syncMode();

        // 只重绘列表（保留 hint 与搜索框内容）
        const refreshList = (query) => {
          const box = document.getElementById("scopeList");
          if (!box) return;
          box.innerHTML = listRows(query);
          syncMode();
        };
        const refreshPersonaList = () => {
          const box = document.getElementById("scopePersonaList");
          if (!box) return;
          box.innerHTML = personaRows(personaSearch ? personaSearch.value : "");
          syncMode();
        };
        const search = $("#scopeSearch");
        search.oninput = () => refreshList(search.value);
        const personaSearch = $("#scopePersonaSearch");
        if (personaSearch) personaSearch.oninput = () => refreshPersonaList();
        const manual = $("#scopeManual");
        const addBtn = $("#scopeAddBtn");
        const kindSel = $("#scopeTargetKind");
        const platformInput = $("#scopePlatform");
        const platformDatalist = $("#scopePlatformList");
        const fillPlatforms = (names) => {
          if (!platformDatalist) return;
          platformDatalist.innerHTML = names.map((n) => `<option value="${esc(n)}"></option>`).join("");
        };
        let platformNames = state.platformIds || [];
        fillPlatforms(platformNames);
        if (!platformNames.length) {
          bridge.apiGet("platforms").then((res) => {
            platformNames = (res && res.platforms) || [];
            state.platformIds = platformNames;
            fillPlatforms(platformNames);
            if (platformNames.length && platformInput && !platformInput.value) platformInput.value = platformNames[0];
          }).catch(() => {});
        } else if (platformNames.length && platformInput && !platformInput.value) {
          platformInput.value = platformNames[0];
        }
        const addTarget = async () => {
          const raw = manual.value.trim();
          const platform = platformInput.value.trim();
          if (!raw) return toast(T("toast.scopeNeedsChat"));
          // 完整 UMO 必须是「平台:消息类型:会话」三段且每段非空。
          // 旧判定写的是 >= 2，于是「GroupMessage:123456」会被当成完整 UMO，
          // 在平台留空时拼出以冒号开头的 ":GroupMessage:123456" 并落盘，
          // 运行时永远命中不了任何真实会话。
          const rawParts = raw.split(":");
          const isFullUmo = rawParts.length >= 3 && rawParts.every((p) => p.trim().length > 0);
          if (!isFullUmo && !platform) return toast(T("toast.scopeNeedsPlatform"));
          if (chatMode !== "selected") return toast(T("toast.scopeSelectModeFirst"));
          let umo = raw;
          if (!isFullUmo) {
            if (rawParts.length === 1) umo = `${platform}:${kindSel.value}:${raw}`;
            else if (rawParts.length === 2) umo = `${platform}:${raw}`;
            else return toast(T("toast.scopeNeedsFullUmo"));
          }
          const hint = document.getElementById("scopeHint");
          try {
            const res = await bridge.apiPost("target/save", { umo });
            const added = (res && res.target) || { umo, kind: "group", display_name: umo, source: "manual" };
            if (!state.targets.some((t) => t.umo === added.umo)) state.targets.unshift(added);
            selected.add(added.umo);
            manual.value = "";
            if (hint) hint.textContent = T("scope.addedHint", { umo: added.umo });
            // 局部刷新：直接 render("") 会把刚写的 hint 一并重建掉，
            // 用户看不到「已添加 xxx」的确认（S-3）。
            refreshList(search.value);
            // 背景也要重绘：新会话的 display_name 会被书库行与词条顶端的
            // 范围文案引用。只调 renderLibrary() + renderScopeBadge()，
            // 不用 syncBookViews() —— 后者会连带 renderDrawer()，
            // 把用户正在抽屉里输入的内容清掉。
            renderLibrary();
            renderScopeBadge();
            toast(T("toast.targetAdded"));
            refreshTargets().catch(() => {});
          } catch (err) {
            // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
            handleApiError(err);
            const message = T("toast.targetFailed", { error: err.message || err });
            if (hint) hint.textContent = message;
            toast(message);
          }
        };
        if (addBtn) addBtn.onclick = addTarget;
        if (manual) manual.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); addTarget(); } };
        $("#scopeList").onchange = (e) => {
          const cb = e.target.closest("input[data-umo]");
          if (!cb) return;
          cb.checked ? selected.add(cb.dataset.umo) : selected.delete(cb.dataset.umo);
        };
        $("#scopePersonaList").onchange = (e) => {
          const cb = e.target.closest("input[data-persona]");
          if (!cb) return;
          cb.checked ? personaSelected.add(cb.dataset.persona) : personaSelected.delete(cb.dataset.persona);
        };
        // 删除按钮改用事件委托：列表变局部重绘后，每次 innerHTML 替换都会
        // 丢掉之前逐个绑定的 onclick。
        $("#scopeList").addEventListener("click", async (e) => {
          const btn = e.target.closest("[data-del-umo]");
          if (!btn) return;
          e.preventDefault();
          e.stopPropagation();
          const umo = btn.dataset.delUmo;
          try {
            await bridge.apiPost("target/delete", { umo });
            state.targets = state.targets.filter((t) => t.umo !== umo);
            selected.delete(umo);
            refreshList(search.value);
            // 删掉已绑定会话后，书库行与词条顶端的徽章要跟着改：那里靠
            // state.targets 查 display_name，不重绘就会一直显示旧名字，
            // 直到下一次任意操作。同 addTarget：只重绘这两块，
            // 不走那个会连带重绘抽屉的整屏刷新。
            renderLibrary();
            renderScopeBadge();
            toast(T("toast.targetRemoved"));
          } catch (err) {
            // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
            handleApiError(err);
            toast(T("toast.removeFailed", { error: err.message || err }));
          }
        });
        $("#modal [data-act=save]").onclick = async (ev) => {
          const scopeSaveBtn = ev.currentTarget || $("#modal [data-act=save]");
          if (scopeSaveBtn.disabled) return;
          scopeSaveBtn.disabled = true;
          try {
            // 空选校验必须在前端先挡：后端会返回 400，但用户只看得到一个
            // 笼统的错误，不知道是哪一栏没选。
            if (!inherit && chatMode === "selected" && !selected.size) {
              return toast(T("toast.scopeEmptySelection"));
            }
            if (!inherit && personaMode === "selected" && !personaSelected.size) {
              return toast(T("toast.personaEmptySelection"));
            }
            // 「继承」用 null，不用 ""：后端两者同义，但 null 是本项目的规范写法。
            const scope = inherit ? null : {
              mode: chatMode,
              target_umos: chatMode === "selected" ? [...selected] : [],
              persona_mode: personaMode,
              persona_ids: personaMode === "selected" ? [...personaSelected] : [],
            };
            if (isGroup) {
              await bridge.apiPost("group/save", { id: group.id, name: group.name, scope });
            } else {
              await bridge.apiPost("book/scope", { id: book.id, scope });
            }
            m.close();
            await refreshGroups(); await refreshBooks();
            if (state.activeBookId) await reloadBook();
            // 改的是生效范围，抽屉里也显示范围：必须一起刷新（P1-9）。
            updateFilterUI(); syncBookViews();
            toast(T("toast.scopeSaved"));
          } catch (err) {
            // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
            handleApiError(err);
            toast(T("toast.scopeSaveFailed", { error: err.message || err }));
          } finally {
            scopeSaveBtn.disabled = false;
          }
        };
      }, { close: true });
      return handle;
    };
    render("");
  }

  function openGroupMenu(groupId) {
    const group = state.groups.find((g) => g.id === groupId);
    if (!group) return;
    const m = modal(
      `<h3>${esc(group.name)}</h3>
       <p>${esc(T("lib.currentScope", { scope: group.scope ? scopeTitle(group.scope) : T("scope.inheritPerBook") }))}</p>
       <div class="modal-foot" style="justify-content:flex-start">
         <button class="btn" data-act="scope">${esc(T("entries.scope"))}</button>
         <button class="btn" data-act="rename">${esc(T("lib.menu.rename"))}</button>
         <button class="btn danger" data-act="delete">${esc(T("lib.menu.delete"))}</button>
       </div>`,
      (h) => {
        $("#modal [data-act=scope]").onclick = () => { h.close(); openScope("group", groupId); };
        $("#modal [data-act=rename]").onclick = () => {
          h.close();
          askPrompt({ title: T("confirm.renameGroupTitle"), value: group.name, ok: T("common.save"), onOk: async (name) => {
            try { await bridge.apiPost("group/save", { id: group.id, name, scope: group.scope }); await refreshGroups(); updateFilterUI(); renderLibrary(); toast(T("toast.groupRenamed")); }
            catch (err) {
              // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
              handleApiError(err);
              toast(T("toast.renameFailed", { error: err.message || err }));
            }
          }});
        };
        $("#modal [data-act=delete]").onclick = () => {
          h.close();
          askConfirm({ title: T("confirm.deleteGroupTitle"), message: T("confirm.deleteGroupOnlyBody", { name: group.name }), ok: T("common.delete"), danger: true, onOk: async () => {
            try { await bridge.apiPost("group/delete", { id: group.id }); await refreshGroups(); await refreshBooks(); state.libFilters.delete(group.id); if (state.collapsedGroups.delete(group.id)) scheduleUiStateSave(); updateFilterUI(); syncBookViews(); toast(T("toast.groupDeleted")); }
            catch (err) {
              // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
              handleApiError(err);
              toast(T("toast.deleteFailed", { error: err.message || err }));
            }
          }});
        };
      },
      { close: true }
    );
    return m;
  }

  /* ---------------- events ---------------- */

  $("#collapseBtn").onclick = () => {
    state.libCollapsed = !state.libCollapsed;
    $("#library").classList.toggle("collapsed", state.libCollapsed);
    // 按钮形态始终是 ☰，只有 tooltip 需要跟着状态走，
    // 否则折叠后提示仍然写着「折叠书库」（P2-12）。
    syncCollapseBtnTitle();
    scheduleUiStateSave();
    renderLibrary();
  };
  // 把宿主（AstrBot Dashboard）的 locale / isDark 套用到当前界面。
  // bridge 会在 context 变化时自己把 <html data-theme> 改成 light|dark，
  // 这里只负责把语言与内部状态对齐。
  function applyHostContext(ctx) {
    if (!ctx || typeof ctx !== "object") return;
    // 语言和主题是两条独立的通道，不能共用一个 changed 标志：
    // 宿主题切换（用户点 Day/Night）只会改配色，若也走 applyLang() 就会
    // 重渲染书库/条目/抽屉，把正在编辑的草稿冲掉（P2-13）。
    let langChanged = false;
    let themeChanged = false;
    if (typeof ctx.locale === "string" && ctx.locale) {
      const next = ctx.locale.toLowerCase().startsWith("en") ? "en" : "zh";
      if (next !== state.lang) { state.lang = next; langChanged = true; }
    }
    if (typeof ctx.isDark === "boolean") {
      const next = ctx.isDark ? "dark" : "light";
      if (next !== state.theme) { state.theme = next; themeChanged = true; }
    }
    document.documentElement.dataset.theme = state.theme;
    if (themeChanged || langChanged) renderFollowBadge();
    if (langChanged) {
      applyLang();
      renderDamageWarning();
      if (editor.draft) renderEditor();
    }
  }
  function applyLang() {
    applyStaticI18n();
    syncLibMultiBtn();
    renderLibrary();
    renderEntries();
    renderLibFoot();
    renderLoadingBanner();
    // 过滤器弹窗里是手拼的按钮（data-filter）与「全部 / 已启用」标签，
    // 不走 data-i18n，换语言时必须主动重绘（S-4）。
    updateFilterUI();
    // 多选按钮的 title 不是 data-i18n-title 管得到的（它依赖状态），
    // 切换语言后必须重算，否则会停在旧语言（S-4）。
    const multiBtn = $("#entryMultiBtn");
    if (multiBtn) {
      multiBtn.title = state.entryMulti ? T("entries.multiExit") : T("entries.multiSelect");
    }
    if (state.drawerUid) renderDrawer();
    if (matchTest.open) renderMatchTest();
  }
  $("#libSearch").oninput = (e) => { state.libQuery = e.target.value; state.libPage = 1; renderLibrary(); };
  $("#filterBtn").onclick = (e) => {
    e.stopPropagation();
    const pop = $("#filterPop");
    pop.hidden = !pop.hidden;
    if (!pop.hidden) { renderFilterList(); updateFilterUI(); }
  };
  document.querySelectorAll("[data-filter]").forEach((btn) => {
    btn.onclick = (e) => {
      e.stopPropagation();
      if (btn.dataset.filter === "all") {
        const gids = filterGroups().map((g) => g.id);
        state.libFilters = new Set(["__top", ...gids]);
        // 与单个分组勾选同口径（renderFilterList 里那条）：全选时也展开被选中的
        // 折叠分组，否则分组头写着「N 本」而成员全隐藏，底部分页栏显示「0 本」。
        let unfolded = false;
        for (const gid of gids) {
          if (state.collapsedGroups.delete(gid)) unfolded = true;
        }
        if (unfolded) scheduleUiStateSave();
      } else {
        state.libFilters.clear();
      }
      state.libPage = 1;
      renderFilterList(); updateFilterUI(); renderLibrary();
    };
  });
  document.addEventListener("click", (e) => {
    const pop = $("#filterPop");
    if (!pop.hidden && !e.target.closest("#filterPop") && !e.target.closest("#filterBtn")) pop.hidden = true;
    // 全屏编辑器与匹配测试面板是叠在抽屉之上的浮层，点它们内部不该关掉底层抽屉：
    // 否则「抽屉 → 全屏编辑 → 保存」会在保存成功的瞬间把抽屉关掉（P2-15a）。
    if (
      state.drawerUid
      && !e.target.closest("#drawer")
      && !e.target.closest(".row")
      && !e.target.closest("#modalMask")
      && !e.target.closest("#editorMask")
      && !e.target.closest("#testMask")
    ) {
      state.drawerUid = null;
      renderDrawer();
    }
  });
  $("#libPageSize").onchange = (e) => {
    const value = e.target.value;
    state.libPageSizeMode = value === "auto" ? "auto" : Number(value);
    state.libPage = 1;
    renderLibrary();
  };
  $("#libPrev").onclick = () => { state.libPage = Math.max(1, state.libPage - 1); renderLibrary(); };
  $("#libNext").onclick = () => { state.libPage += 1; renderLibrary(); };
  // 全选只作用于当前页可见的书，不跨页累计。
  $("#libCheckAll").onchange = (e) => {
    const visible = state.visibleBooks || [];
    if (e.target.checked) visible.forEach((id) => state.libSelected.add(id));
    else visible.forEach((id) => state.libSelected.delete(id));
    renderLibrary();
    renderLibFoot();
  };
  $("#libMultiBtn").onclick = () => {
    state.libMulti = !state.libMulti;
    state.libSelected.clear();
    syncLibMultiBtn();
    renderLibrary(); renderLibFoot();
  };
  $("#libCancelBtn").onclick = () => {
    state.libMulti = false; state.libSelected.clear();
    syncLibMultiBtn();
    renderLibrary(); renderLibFoot();
  };
  // 书库多选的批量启用 / 禁用：一次请求改完所有选中书。
  // 逐本调 book/toggle 会在选 20 本时发 20 个请求，且中途失败只改了一半。
  async function bulkToggleBooks(enabled) {
    const ids = [...state.libSelected];
    if (!ids.length) return toast(T("toast.noBooksSelected"));
    if (state.libBulkBusy) return;
    state.libBulkBusy = true;
    renderLibFoot();
    try {
      const res = await bridge.apiPost("books/toggle", { ids, enabled });
      const changed = res && typeof res.changed === "number" ? res.changed : ids.length;
      // 后端对「已删除 / 文件损坏」的书返回 200 + skipped 列表而不是报错，
      // 只报「已启用 0 本」会让用户以为操作生效了。跳过的多半是损坏书，
      // 所以顺带刷新顶部损坏横幅（P1-4 / P2-15c）。
      const skipped = Array.isArray(res && res.skipped) ? res.skipped.length : 0;
      // 同样保留多选状态：启用完通常还要接着禁用别的书或继续删除。
      await refreshBooks();
      if (skipped > 0) await refreshDamaged();
      renderLibrary(); renderLibFoot(); renderEntries(); renderDrawer();
      if (skipped > 0) {
        toast(T(enabled ? "toast.booksEnabledPartial" : "toast.booksDisabledPartial",
          { count: changed, skipped }));
      } else {
        toast(T(enabled ? "toast.booksEnabled" : "toast.booksDisabled", { count: changed }));
      }
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      toast(T("toast.toggleFailed", { error: err.message || err }));
    } finally {
      state.libBulkBusy = false;
      renderLibFoot();
    }
  }
  $("#libEnable").onclick = () => bulkToggleBooks(true);
  $("#libDisable").onclick = () => bulkToggleBooks(false);
  $("#libMoveBtn").onclick = async () => {
    // 防重入（0.4.8 审核 P2-8）：连点会发两次迁移，且第一次返回后的
    // ``libSelected.clear()`` 会把「在途期间新勾的书」一并误清。
    if (state.libBulkBusy) return;
    const target = $("#libMoveTarget").value;
    const ids = [...state.libSelected];
    if (!ids.length) return toast(T("toast.noBooksSelected"));
    state.libBulkBusy = true;
    renderLibFoot();
    try {
      await bridge.apiPost("books/move", { ids, group_id: target === "__top" ? null : target });
      // 只清**本次真正移走**的 id，不能用无参 ``clear()`` —— 请求在途期间
      // 用户可能又勾了几本，那些书还在当前分组里，不能一并抹掉（P2-8）。
      for (const id of ids) state.libSelected.delete(id);
      syncLibMultiBtn();
      await refreshBooks();
      // 书移走后要从当前视图消失，所以必须重绘列表，不只是底栏。
      renderLibrary(); renderLibFoot(); syncBookViews();
      toast(T("toast.groupMoved"));
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      toast(T("toast.moveFailed", { error: err.message || err }));
    } finally {
      state.libBulkBusy = false;
      renderLibFoot();
    }
  };
  $("#newGroupBtn").onclick = () => askPrompt({ title: T("confirm.newGroupTitle"), value: T("confirm.newGroupValue"), ok: T("common.create"), onOk: async (name) => {
    try { await bridge.apiPost("group/save", { name }); await refreshGroups(); updateFilterUI(); renderLibrary(); toast(T("toast.groupCreated")); }
    catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      toast(T("toast.createFailed", { error: err.message || err }));
    }
  }});
  // bookTargets() 恰好 1 个时才返回那本书，否则 null。
  // 重命名 / 复制都必须是「单本」语义：多选下勾了 3 本还去改名，
  // 后端也没有批量改名接口，与其让用户猜不如直接禁用按钮（已禁用）+ 这里兜底。
  function soleBookTarget() {
    const ids = bookTargets();
    if (ids.length !== 1) return null;
    return state.books.find((b) => b.id === ids[0]) || null;
  }

  // 副本名的「根」：把尾部已有的副本后缀剥掉。
  // 为什么必须有：复制完会切到副本，用户接着再点一次复制，作用对象就是副本本身 ——
  // 不剥后缀会得到「A（副本）（副本）」（真机第一轮就撞上了）。
  // 后缀模板来自 i18n（中文「（副本 2）」/ 英文 “ (copy 2)”），所以不能硬编码括号，
  // 而是把 name 传空串、让模板自己生成后缀再比对。
  // 后端 ``save_book()`` 把书名截到 160 字（``core/storage.py`` 的 ``[:160]``）。
  // 前端必须用同一个数：前端算出的副本名如果超过 160，后端会把尾部「（副本）」
  // 砍掉，副本与原书**名字完全相同** —— ``uniqueCopyName()`` 的去重当场失效，
  // 复制两次后书库里 3 本同名（0.4.6 R-10 实测）。
  //
  // 两处必须同时改；``tests/test_book_actions.py`` 里有一条用例把两边钉在一起。
  const BOOK_NAME_MAX = 160;

  // 历史遗留：后缀被 160 字上限砍断时会留下「（副」这种半截尾巴，
  // ``endsWith(完整后缀)`` 匹配不上，根名会永久残留它。
  // 找 text 尾部最长的、长度 >= 2 且是模板**真前缀**的片段并剥掉。
  function stripPartialCopySuffix(text, template) {
    if (!template) return text;
    const limit = Math.min(template.length - 1, text.length);
    for (let len = limit; len >= 2; len--) {
      if (text.endsWith(template.slice(0, len))) {
        return text.slice(0, -len).trim();
      }
    }
    return text;
  }

  function copyRootName(name) {
    const original = String(name || "").trim();
    let current = original;
    const bare = T("lib.copyName", { name: "", n: "" });
    if (bare) {
      // while 而不是 if：修复前生成的「A（副本）（副本）」也能被归一回 A。
      for (let guard = 0; guard < 10 && current.endsWith(bare); guard++) {
        current = current.slice(0, -bare.length).trim();
      }
      current = stripPartialCopySuffix(current, bare);
    }
    // 上限与 uniqueCopyName() 保持一致（原来这里是 100、那边是 1000，
    // 于是第 100 本同名副本会算出「A（副本 100）（副本）」—— 0.4.6 R-11）。
    for (let n = 2; n < 1000; n++) {
      const suffix = T("lib.copyName", { name: "", n: ` ${n}` });
      if (!suffix) break;
      if (current.endsWith(suffix)) {
        current = current.slice(0, -suffix.length).trim();
        break;
      }
      // 「（副本 100）」这种被截断的半截尾巴也要剥。
      const partial = stripPartialCopySuffix(current, suffix);
      if (partial !== current) return partial || original;
    }
    return current || original;
  }

  // 拼副本名：先给后缀**留出位置**再截 base，否则后缀会被后端 160 字上限吃掉。
  // 必须先 copyRootName() 再截断：反过来会把「（副本）」砍成「（副」而榨不掉。
  //
  // **按 Unicode 码点切，不能用 `.length` / `.slice()`**（0.4.7 审核 P2-2）：
  // JS 的 `.length` 是 UTF-16 码元数，`slice` 按码元切 —— 名字里含 Emoji 或
  // 扩展汉字（代理对）时会在中间切开，留下一个孤立高代理项。后端
  // ``json.dumps(ensure_ascii=False).encode("utf-8")`` 对它直接抛
  // ``UnicodeEncodeError: surrogates not allowed``，整个复制变成 500。
  // 展开语法按码点算，同时与 Python ``len()`` / ``[:160]`` 的口径完全一致。
  function copyNameFor(base, suffixParam) {
    const suffix = T("lib.copyName", { name: "", n: suffixParam });
    const room = Math.max(0, BOOK_NAME_MAX - [...suffix].length);
    return [...String(base)].slice(0, room).join("") + suffix;
  }

  // 副本默认名：原名（副本）→ 原名（副本 2）→ 原名（副本 3）……
  // 为什么要前端算而不是后端自增：这一层只是「默认值」，用户看不到输入框，
  // 名字直接落库。后端不知道同分组里还有哪些名字（不同分组允许同名），
  // 前端手上有完整 state.books，算得准且不用多一次往返。
  function uniqueCopyName(baseName) {
    const base = copyRootName(baseName) || T("confirm.currentBook");
    const taken = new Set(state.books.map((b) => String(b.name || "").trim()));
    // n 传空串得到「（副本）」，插值实现见 i18n.js: `hasOwnProperty` 判断后再 String()，
    // 所以 "" 会成为真正的空串而不会回退到占位符本身。
    const first = copyNameFor(base, "");
    if (!taken.has(first)) return first;
    for (let n = 2; n < 1000; n++) {
      const candidate = copyNameFor(base, ` ${n}`);
      if (!taken.has(candidate)) return candidate;
    }
    // 1000 本同名副本几乎不可能；真出现时用时间戳保底，别让请求发不出去。
    return copyNameFor(base, ` ${Date.now()}`);
  }

  $("#renameBookBtn").onclick = () => {
    // 按钮 disabled 已经挡了一层，这里再判一次：disabled 只在 syncBookActionButtons()
    // 跑过之后才正确，键盘/程序化触发绕得过去。
    const book = soleBookTarget();
    if (!book) return toast(T("toast.pickBookFirst"));
    askPrompt({
      title: T("confirm.renameBookTitle"),
      value: book.name,
      ok: T("common.save"),
      onOk: async (name) => {
        // askPrompt 已经 trim 过且非空。名字没变就不发请求：省一次写盘 + revision 变化。
        if (name === String(book.name || "").trim()) return;
        try {
          const res = await bridge.apiPost("book/save", { id: book.id, name });
          // 后端会再 strip 一次并可能截断到 160 字，所以以返回值为准。
          const savedName = (res && res.book && res.book.name) || name;
          // 正在打开的就是这本时，顶栏书名要跟着变，否则界面显示旧名（P1-9 同类）。
          if (state.book && state.book.id === book.id) state.book.name = savedName;
          await refreshBooks();
          renderLibrary(); renderEntries(); syncBookActionButtons();
          toast(T("toast.bookRenamed", { name: savedName }));
        } catch (err) {
          // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
          handleApiError(err);
          toast(T("toast.renameFailed", { error: err.message || err }));
        }
      },
    });
  };

  $("#copyBookBtn").onclick = async () => {
    // 复制不弹输入框（与「复制词条」一致）。代价是双击会造两本同名副本，
    // 所以用 copyingBook 独占：按钮同步置灰 + handler 二次守卫。
    if (copyingBook) return;
    const book = soleBookTarget();
    if (!book) return toast(T("toast.pickBookFirst"));
    // 记录发起时的当前书。请求在途期间用户完全可能去点别的书或打开全屏编辑器，
    // 回来时若无条件切到副本，会把他刚做的导航撤销掉 / 让已打开的编辑器草稿
    // 因 editor.bookId !== state.activeBookId 保存不了（0.4.6 P2-8）。
    const originBookId = state.activeBookId;
    copyingBook = true;
    syncBookActionButtons();
    try {
      const res = await bridge.apiPost("book/copy", { id: book.id, name: uniqueCopyName(book.name) });
      await refreshBooks();
      // 多选模式下不切书：用户正在做的事是「批量整理」，抢走当前书会打断他。
      // 非多选时切到副本 —— 复制完通常就是要编辑副本，少点一次。
      // 三个额外条件缺一不可：用户没切走、没在编辑、也没在保存。
      if (
        !state.libMulti
        && state.activeBookId === originBookId
        && !editor.draft
        && !editor.saving
      ) {
        state.activeBookId = res.book.id;
        resetBookLocalState();
        await reloadBook();
        revealActiveBookGroup();
        scheduleUiStateSave();
      }
      renderLibrary(); renderLibFoot(); renderEntries(); renderDrawer();
      toast(T("toast.bookCopied", { name: res.book.name }));
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      toast(T("toast.copyFailed", { error: err.message || err }));
    } finally {
      // finally 而不是 try 末尾：请求失败也要解锁，否则复制按钮永久变灰。
      copyingBook = false;
      syncBookActionButtons();
    }
  };

  $("#deleteBookBtn").onclick = () => {
    if (deletingBooks) return;
    const ids = bookTargets();
    if (!ids.length) return toast(T("toast.pickBookFirst"));
    const single = !state.libMulti;
    const book = single ? state.books.find((b) => b.id === ids[0]) : null;
    askConfirm({
      title: T("confirm.deleteBookTitle"),
      message: single
        ? T("confirm.deleteBookBody", { name: book ? book.name : T("confirm.currentBook") })
        : T("confirm.deleteBooksBody", { count: ids.length }),
      ok: T("common.delete"),
      danger: true,
      onOk: async () => {
        // disabled 已经挡一层，这里再判一次：键盘 / 程序化触发绕得过去。
        if (deletingBooks) return;
        deletingBooks = true;
        syncBookActionButtons();
        // 半途失败时前面几本已经真的删掉了，必须照样刷新，否则界面还挂着
        // 已不存在的书（P1-12）。
        let deleted = 0;
        // 外层 try 只为了 finally 解锁：内层两处 try/catch 已经处理了业务失败，
        // 但 renderLibrary() 之类万一抛错，不解锁会让删除按钮永久变灰。
        try {
          try {
            for (const id of ids) {
              // 用服务端返回的 deleted 而不是无条件 +1：后端可能因为
              // 「书不存在 / 已损坏」返回 deleted:false，界面报「已删除 3 本」
              // 就不是真的（L-10）。
              const res = await bridge.apiPost("book/delete", { id });
              if (!res || res.deleted !== false) deleted++;
            }
          } catch (err) {
            // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
            handleApiError(err);
            toast(T("toast.deleteFailed", { error: err.message || err }));
          }
          // 只清「已选中的书」，**保留多选模式**：用户勾了 10 本删掉 3 本后
          // 通常还要继续删 / 启用剩下的，强制退出会让他重新进一次多选。
          // 单本删除（非多选）时本来就不在多选模式里，这两行等于无操作。
          // 已删除的 id 也顺带从选择集里摘掉，避免残留 id 让计数虚高。
          for (const id of ids) state.libSelected.delete(id);
          state.drawerUid = null;
          syncLibMultiBtn();
          try {
            await refreshBooks();
            // 刷新后可能还有别的途径让选中 id 失效（例如文件被外部删掉），
            // 只保留仍存在的书，否则「已选 N 本」会与列表对不上。
            const alive = new Set(state.books.map((b) => b.id));
            for (const id of [...state.libSelected]) {
              if (!alive.has(id)) state.libSelected.delete(id);
            }
            if (!state.books.some((b) => b.id === state.activeBookId)) {
              state.activeBookId = state.books.length ? state.books[0].id : null;
              resetBookLocalState();
              await reloadBook();
              // 自动切到位于折叠分组内的新书时同步展开该分组：否则主面板已经
              // 显示这本书，左侧书库却是 0 高亮（书被折起来），而刷新页面后
              // boot() 又会把它展开 —— 同一份状态两个结果。
              revealActiveBookGroup();
              // 删掉当前书后选中的那本（或全删光后的空）也要记住，
              // 否则刷新后会回到已不存在的书 → 再回退一次，白白闪一下。
              // revealActiveBookGroup() 自己也会写一次，两份合并不冲突。
              scheduleUiStateSave();
            }
          } catch (err) {
            // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
            handleApiError(err);
            toast(T("toast.refreshFailed", { error: err.message || err }));
          }
          renderLibrary(); renderLibFoot(); renderEntries(); renderDrawer();
          if (deleted) toast(T("toast.booksDeleted", { count: deleted }));
        } finally {
          // 失败也要解锁，否则删除按钮永久变灰（与 copyingBook 同款）。
          deletingBooks = false;
          syncBookActionButtons();
        }
      }
    });
  };
  $("#newBookBtn").onclick = () => askPrompt({ title: T("confirm.newBookTitle"), value: T("confirm.newBookValue"), ok: T("common.create"), onOk: async (name) => {
    // 与 #copyBookBtn 完全同款的守卫（0.4.8 审核 P2-5）。
    //
    // 弹窗一确认就关闭，而 ``book/save`` + ``refreshBooks`` 是异步的。
    // 这期间用户完全可能去点别的书、或双击某条条目打开全屏编辑器；
    // 回来时无条件把当前书改写成新书，会让 editor.bookId 与
    // state.activeBookId 脱钩，用户的草稿保存被 ``editor.switchBlocked``
    // 拒绝，而且没有任何补救入口。
    const originBookId = state.activeBookId;
    try {
      const res = await bridge.apiPost("book/save", { name });
      await refreshBooks();
      if (
        !state.libMulti
        && state.activeBookId === originBookId
        && !editor.draft
        && !editor.saving
      ) {
        state.activeBookId = res.book.id;
        // 切书必须清掉上一本的页码 / 多选 / 抽屉：不清的话工具栏会停在
        // 「已选 3 条」、页码也不归 1（P1-12）。
        resetBookLocalState();
        await reloadBook();
        revealActiveBookGroup();
        // 新建后自动切到新书，记下来。
        scheduleUiStateSave();
      }
      renderLibrary(); renderLibFoot(); renderEntries(); renderDrawer();
      toast(T("toast.bookCreated"));
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      toast(T("toast.createFailed", { error: err.message || err }));
    }
  }});
  $("#importBtn").onclick = () => $("#importFile").click();
  $("#importFile").onchange = async (e) => {
    const files = [...(e.target.files || [])];
    e.target.value = "";
    if (!files.length) return;
    // 大文件上传期间再点一次会并发上传同一批文件（P2-19）。
    if (state.importing) return;
    state.importing = true;
    $("#importBtn").disabled = true;
    let ok = 0, fail = 0;
    try {
      for (const file of files) {
        try { await bridge.upload("import", file); ok++; }
        catch (err) {
          // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
          handleApiError(err);
          fail++; toast(T("toast.importFailed", { name: file.name, error: err.message || err }));
        }
      }
      // 主导入已经逐个 try/catch 过了，但“刷新列表”失败不能被当成导入失败，
      // 更不能变成 Unhandled Rejection 把汇总提示吞掉（0.4.8 审核 P2-9）。
      try {
        await refreshBooks();
      } catch (err) {
        handleApiError(err);
        toast(T("toast.listRefreshFailed", { error: err.message || err }));
      }
      updateFilterUI(); renderLibrary();
      toast(T("toast.imported", { ok, fail }));
    } finally {
      state.importing = false;
      $("#importBtn").disabled = false;
    }
  };
  // 导出文件名里的非法字符在客户端也过滤一次，避免浏览器直接丢弃下载。
  function safeFileName(text) {
    return String(text || "worldbook").replace(/[<>:"/\\|?*\u0000-\u001f]/g, "_").replace(/\s+/g, " ").trim().slice(0, 80) || "worldbook";
  }
  function exportStamp() {
    const d = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}-${pad(d.getHours())}${pad(d.getMinutes())}`;
  }
  // 一本直接下载 JSON；多本打包成 ZIP，ZIP 内按分组建文件夹，顶层世界书放在根目录。
  $("#exportBtn").onclick = async () => {
    const ids = bookTargets();
    if (!ids.length) return toast(T("toast.pickBookFirst"));
    if (typeof bridge.download !== "function") return toast(T("toast.noExportBridge"));
    try {
      if (ids.length === 1) {
        const book = state.books.find((b) => b.id === ids[0]);
        const name = book ? book.name : "worldbook";
        await bridge.download("export", { id: ids[0] }, `${safeFileName(name)}.json`);
        toast(T("toast.exportedOne", { name }));
        return;
      }
      await bridge.download("export/batch", { ids: ids.join(",") }, `worldinfo-export-${exportStamp()}.zip`);
      toast(T("toast.exportedMany", { count: ids.length }));
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      toast(T("toast.exportFailed", { error: err.message || err }));
    }
  };
  // 向量服务商下拉的 `<option>` 列表。**两处**都要用它：
  //   1. `openSettings()` 初次渲染（同步，列表可能是上一次刷新后的旧数据）；
  //   2. `wireVectorPanel()` 异步刷新宿主列表后重绘。
  // 分成两份实现过一次，第二次漏了「失效服务商」项 —— 该项在弹窗打开几十
  // 毫秒后消失，用户点保存就把配置静默洗成空串（P2-1）。
  function buildProviderOptions(currentValue) {
    const current = String(currentValue || "");
    const list = state.embeddingProviders || [];
    // 已保存但当前列表里没有的服务商也要显示出来：否则用户看到「自动」，
    // 实际配置里还留着一个失效 ID，完全无从察觉。
    const missing = current && !list.some((p) => p.id === current);
    return [
      `<option value=""${current ? "" : " selected"}>${esc(T("settings.vectorProviderAuto"))}</option>`,
      ...list.map((p) => {
        const labelText = p.model ? `${p.model} (${p.id})` : p.id;
        return `<option value="${esc(p.id)}"${current === p.id ? " selected" : ""}>${esc(labelText)}</option>`;
      }),
      ...(missing
        ? [`<option value="${esc(current)}" selected>${esc(current)} · ${esc(T("vector.notFound"))}</option>`]
        : []),
    ].join("");
  }

  // 向量状态条：显示当前实际生效的服务商/模型/维度，以及已缓存 / 待索引条数。
  //
  // 为什么把「生效状态」和「下拉框选择」分开显示：下拉框是**用户意图**，
  // 状态条是**实际结果**。两者不一致恰恰是最需要排查的时刻（例如填了某个
  // provider 但它已被删除），合并显示会把这个差异藏起来。
  function renderVectorPanel(status) {
    if (!status) {
      return `<div class="vector-status muted">${esc(T("vector.statusIdle"))}</div>`;
    }
    const rows = [];
    if (status.error === "no_providers") {
      rows.push(`<div class="vector-warn">${esc(T("vector.noProviders"))}</div>`);
    } else if (status.error === "no_host_api") {
      rows.push(`<div class="vector-warn">${esc(T("vector.noHostApi"))}</div>`);
    } else if (status.error === "not_found") {
      rows.push(`<div class="vector-warn">${esc(T("vector.notFound"))}</div>`);
    } else if (status.provider) {
      const mode = status.auto ? T("vector.autoPicked") : T("vector.explicit");
      // 部分服务商不暴露 model（``get_model()`` 返回空），此时回退显示 ID，
      // 否则状态条会出现一个空白的「生效模型」。
      const providerLabel = status.provider.model || status.provider.id;
      rows.push(
        `<div class="vector-row"><span>${esc(T("vector.currentProvider"))}</span>`
        + `<b>${esc(providerLabel)}`
        + `<i class="vector-tag">${esc(mode)}</i></b></div>`
      );
      rows.push(
        `<div class="vector-row"><span>${esc(T("vector.currentProvider"))} ID</span>`
        + `<b>${esc(status.provider.id)}</b></div>`
      );
    }
    const dim = status.dim || (status.provider ? status.provider.dim : 0) || 0;
    if (dim) {
      rows.push(
        `<div class="vector-row"><span>${esc(T("vector.dim"))}</span><b>${dim}</b></div>`
      );
    }
    const unit = T("vector.entriesUnit");
    const indexed = Number(status.indexed || 0);
    const total = Number(status.total || 0);
    rows.push(
      `<div class="vector-row"><span>${esc(T("vector.indexed"))}</span>`
      + `<b>${indexed} / ${total} ${esc(unit)}</b></div>`
    );
    if (total && indexed < total) {
      rows.push(`<div class="vector-warn soft">${esc(T("vector.needBuild"))}</div>`);
    }
    if (!total) {
      // 0 条合格词条是最常见的「开了但没效果」原因：用户以为开关一开就自动
      // 全库向量化，实际必须逐条勾「向量化标记」。这里明确给出可操作提示，
      // 否则状态条只有一行「0 / 0」完全无法自查。
      rows.push(`<div class="vector-warn">${esc(T("vector.noEligible"))}</div>`);
    }
    // 构建进度：`done/total` 只统计**当前这本**，因为后端每切一本书就会把
    // 计数重置成该书的待算条数。所以必须同时显示书名 —— 否则用户只看到
    // 进度条从 100% 跳回 0%，会以为构建失败重来了。
    const build = status.build || {};
    if (build.running) {
      const done = Number(build.done || 0);
      const btotal = Number(build.total || 0);
      const pct = btotal ? Math.round((done / btotal) * 100) : 0;
      const currentBook = String(build.book_name || "");
      rows.push(
        `<div class="vector-progress"><div class="vector-progress-bar" style="width:${pct}%"></div>`
        + `<span>${esc(T("vector.building"))} ${done} / ${btotal}</span></div>`
      );
      if (currentBook) {
        rows.push(
          `<div class="vector-row"><span>${esc(T("vector.currentBook"))}</span>`
          + `<b>${esc(currentBook)}</b></div>`
        );
      }
    }
    const busy = !!build.running;
    rows.push(
      `<div class="vector-actions">`
      + `<button class="btn primary" id="vectorBuildBtn"${busy ? " disabled" : ""}>`
      + `${esc(busy ? T("vector.building") : (indexed ? T("vector.rebuild") : T("vector.build")))}</button>`
      + `<span class="vector-note">${esc(T("vector.buildNote"))}</span></div>`
    );
    return rows.join("");
  }

  function openSettings() {
    const cfg = state.settings || {};
    // ---------------- 版式：每个参数一张卡片 ----------------
    //
    // 与 AstrBot 原生配置页对齐：**标题加粗**，说明**单独一行、不加粗**。
    // （原生就是 `description` 加粗当标题、`hint` 与 `obvious_hint` 提供说明。）
    // 同时把每项包进带边框的框里，与「向量索引状态」块用同一套视觉语言。
    //
    // 所有标签一律 `esc()`：词条文件是可直接编辑的，漏转义等于把 i18n 当成
    // HTML 注入点（低危 8）。说明里的换行靠 CSS `white-space:pre-line` 生效。
    const card = (key, label, control, hint) =>
      `<div class="settings-card" data-key="${esc(key)}">`
      + `<div class="settings-card-head"><span class="settings-card-title">${esc(label)}</span>${control}</div>`
      + (hint ? `<div class="settings-card-hint">${esc(hint)}</div>` : "")
      + `</div>`;
    const ctlChk = (key) => `<input type="checkbox" id="set-${key}"${cfg[key] ? " checked" : ""} />`;
    // 整型框补 min/step：缺失时浏览器允许输入小数与负数，用户敲 `-5` 只会被
    // 后端的 `_safe_int` 静默夹回去，看起来像「保存不生效」（L-10）。
    const ctlNum = (key, min = 0, max = null, step = "1") =>
      `<input class="field" type="number" min="${min}"${max != null ? ` max="${max}"` : ""} step="${step}" id="set-${key}" value="${Number(cfg[key] ?? 0)}" />`;
    const ctlSel = (key, choices, current) =>
      `<select class="field" id="set-${key}">${choices.map(([value, text]) =>
        `<option value="${value}"${current === value ? " selected" : ""}>${esc(T(text))}</option>`).join("")}</select>`;
    const chk = (key, label, hint) => card(key, label, ctlChk(key), hint);
    const num = (key, label, min = 0, hint = "", max = null, step = "1") =>
      card(key, label, ctlNum(key, min, max, step), hint);
    const sel = (key, label, choices, current, hint) =>
      card(key, label, ctlSel(key, choices, current), hint);
    // 各类下拉的可选项集中在这里，网格里只按顺序调用。
    const namePrefixChoices = [
      ["auto", "settings.nameAuto"],
      ["name", "settings.nameOnly"],
      ["role", "settings.nameRole"],
      ["off", "settings.nameOff"],
    ];
    const delayPolicyChoices = [
      ["safe", "settings.delayPolicySafe"],
      ["st_release", "settings.delayPolicySt"],
    ];
    const strategyChoices = [
      ["evenly", "settings.insertionEvenly"],
      ["persona_first", "settings.insertionPersonaFirst"],
      ["global_first", "settings.insertionGlobalFirst"],
    ];
    const scopeChoices = [
      ["global", "settings.defaultScopeGlobal"],
      ["selected", "settings.defaultScopeSelected"],
    ];
    const vectorPanel = `<div class="vector-panel" id="vectorPanel">${renderVectorPanel(state.vectorStatus)}</div>`;
    // 新建世界书的默认生效范围（对应 _conf_schema.json 的 default_scope_mode /
    // default_scope_umos）。这两个键此前只存在于 AstrBot 原生配置页，WebUI 里
    // 完全看不到 —— 两边字段集合因此不一致。
    const scopeMode = String(cfg.default_scope_mode || "global");
    // 会话勾选：候选来自 state.targets（与书级「生效范围」弹窗同源）。
    // 已绑定但不在候选里的 UMO 也要渲染出来 —— 否则用户看不到它、也取消不掉，
    // 保存后却仍然生效（与 scope 编辑器的 initialMissingTargets 同一个坑）。
    const presetUmos = Array.isArray(cfg.default_scope_umos) ? cfg.default_scope_umos : [];
    const presetSet = new Set(presetUmos.map((u) => String(u)));
    const knownTargets = (state.targets || []).slice();
    const knownUmos = new Set(knownTargets.map((t) => String(t.umo)));
    const extraUmos = presetUmos.map((u) => String(u)).filter((u) => !knownUmos.has(u));
    const scopeRows = [
      ...extraUmos.map((umo) => ({ umo, label: umo, missing: true })),
      ...knownTargets.map((t) => ({ umo: String(t.umo), label: t.display_name || t.umo, missing: false })),
    ];
    // 副标题永远显示真实 UMO：同一会话在不同平台 / 前缀下会出现多条同名的
    // 「spica」，只显示 display_name 用户根本分不清勾的是哪一条。
    const scopeList = scopeRows.length
      ? `<div class="settings-umo-list" id="set-umo-list"${scopeMode === "selected" ? "" : ' data-off="1"'}>${
        scopeRows.map((row) => `<label class="settings-umo${row.missing ? " missing" : ""}">`
          + `<input type="checkbox" data-set-umo="${esc(row.umo)}"${presetSet.has(row.umo) ? " checked" : ""}${scopeMode === "selected" ? "" : " disabled"} />`
          + `<span>${esc(row.label)}<small>${esc(row.missing ? T("scope.targetMissing") : row.umo)}</small></span></label>`).join("")
      }</div>`
      : `<div class="settings-umo-list empty" id="set-umo-list"${scopeMode === "selected" ? "" : ' data-off="1"'}>`
        + `<div class="settings-umo-empty">${esc(T("settings.defaultScopeNoTargets"))}</div></div>`;
    // 会话勾选块单独成卡：标题「默认绑定的会话」+ 说明 + 列表本体
    // （列表自己有边框，避免框套框看起来两层描边）。
    const scopeListCard = `<div class="settings-card" data-key="default_scope_umos">`
      + `<div class="settings-card-head"><span class="settings-card-title">${esc(T("settings.defaultScopeTargets"))}</span></div>`
      + `<div class="settings-card-hint">${esc(T("settings.defaultScopeTargetsHint"))}</div>`
      + scopeList
      + `</div>`;
    modal(`<h3>${esc(T("settings.title"))}</h3><p>${esc(T("settings.intro"))}</p>
      <div class="modal-body">
      <div class="settings-grid">
        ${chk("enabled", T("settings.enabled"), T("settings.enabledHint"))}
        ${num("scan_depth", T("settings.scanDepth"), 0, T("settings.scanDepthHint"))}
        ${chk("recursive", T("settings.recursive"), T("settings.recursiveHint"))}
        ${num("max_recursion_steps", T("settings.maxRecursion"), 0, T("settings.maxRecursionHint"))}
        ${sel("delay_scan_policy", T("settings.delayPolicy"), delayPolicyChoices, String(cfg.delay_scan_policy || "safe"), T("settings.delayPolicyHint"))}
        ${num("budget_chars", T("settings.budget"), 0, T("settings.budgetHint"))}
        ${chk("prioritize_inclusion", T("settings.prioritize"), T("settings.prioritizeHint"))}
        ${chk("group_scoring", T("settings.groupScoring"), T("settings.groupScoringHint"))}
        ${chk("include_names", T("settings.includeNames"), T("settings.includeNamesHint"))}
        ${sel("name_prefix_mode", T("settings.namePrefix"), namePrefixChoices, String(cfg.name_prefix_mode || "auto"), T("settings.namePrefixHint"))}
        ${chk("respect_position_order", T("settings.positionOrder"), T("settings.positionHint"))}
        ${chk("case_sensitive_keys", T("settings.case"), T("settings.caseHint"))}
        ${chk("match_whole_words", T("settings.whole"), T("settings.wholeHint"))}
        ${chk("show_source_tags", T("settings.sourceTags"), T("settings.sourceTagsHint"))}
        ${sel("insertion_strategy", T("settings.insertionStrategy"), strategyChoices, String(cfg.insertion_strategy || "evenly"), T("settings.insertionHint"))}
        ${chk("alert_on_overflow", T("settings.alertOverflow"), T("settings.alertOverflowHint"))}
        ${num("min_activations", T("settings.minActivations"), 0, T("settings.minActivationsHint"))}
        ${num("min_activations_depth_max", T("settings.minActivationsDepthMax"), 0, T("settings.minActivationsDepthHint"))}
        ${chk("use_st_message_separator", T("settings.stSeparator"), T("settings.stSeparatorHint"))}
        ${chk("expand_basic_macros", T("settings.expandMacros"), T("settings.expandMacrosHint"))}
        ${chk("vector_enabled", T("settings.vectorEnabled"), T("settings.vectorEnabledHint"))}
        ${card("vector_provider_id", T("settings.vectorProvider"),
          `<select class="field" id="set-vector_provider_id">${buildProviderOptions(String(cfg.vector_provider_id || ""))}</select>`,
          T("settings.vectorProviderHint"))}
        ${num("vector_threshold", T("settings.vectorThreshold"), 0.05, T("settings.vectorThresholdHint"), 0.99, "0.01")}
        ${num("vector_max_hits", T("settings.vectorMaxHits"), 0, T("settings.vectorMaxHitsHint"))}
        ${vectorPanel}
        ${num("max_import_mb", T("settings.maxImport"), 1, T("settings.maxImportHint"))}
        ${num("regex_cache_size", T("settings.regexCache"), 512, T("settings.regexCacheHint"))}
        ${sel("default_scope_mode", T("settings.defaultScope"), scopeChoices, scopeMode, T("settings.defaultScopeHint"))}
        ${scopeListCard}
      </div>
      </div>
      <div class="modal-foot"><button class="btn primary" data-act="save">${esc(T("common.save"))}</button></div>`,
      (h) => {
        $("#modal [data-act=save]").onclick = async (ev) => {
          const settingsSaveBtn = ev.currentTarget || $("#modal [data-act=save]");
          if (settingsSaveBtn.disabled) return;
          settingsSaveBtn.disabled = true;
          const payload = { ...state.settings };
          ["enabled", "include_names", "respect_position_order", "recursive", "prioritize_inclusion", "match_whole_words", "case_sensitive_keys", "show_source_tags", "group_scoring", "alert_on_overflow", "use_st_message_separator", "expand_basic_macros", "vector_enabled"]
            .forEach((key) => { payload[key] = $("#set-" + key).checked; });
          // 统一取整：`Number("3.5") || 0` 会把小数发往后端，而后端要求
          // `isinstance(value, int)`，直接 400。不做 `Math.max` 夹紧：负数 / 越下界
          // 直接交给后端 `_validate_settings_payload()` 返回 400 明确提示（P1-3）。
          // 空输入保留原值；``regex_cache_size`` 单独处理（下界 512）。
          for (const key of [
            "scan_depth",
            "max_recursion_steps",
            "budget_chars",
            "max_import_mb",
            "min_activations",
            "min_activations_depth_max",
            "vector_max_hits",
          ]) {
            const raw = $("#set-" + key).value;
            const parsed = Number(raw);
            if (raw !== "" && Number.isFinite(parsed)) {
              payload[key] = Math.trunc(parsed);
            }
          }
          // regex_cache_size 的下界是 512，不能用 `|| 0` —— 空输入会被当成 0，
          // 后端再夹回 8192，用户会看到「填了没生效」。空串时保留原值。
          const regexRaw = $("#set-regex_cache_size").value;
          const regexParsed = Number(regexRaw);
          if (regexRaw !== "" && Number.isFinite(regexParsed)) {
            payload.regex_cache_size = Math.trunc(regexParsed);
          }
          payload.name_prefix_mode = $("#set-name_prefix_mode").value;
          payload.delay_scan_policy = $("#set-delay_scan_policy").value;
          payload.insertion_strategy = $("#set-insertion_strategy").value;
          payload.default_scope_mode = $("#set-default_scope_mode").value;
          // 向量服务商：下拉框永远存在（第一项是「自动」），直接取值即可。
          payload.vector_provider_id = $("#set-vector_provider_id").value || "";
          // 阈值是浮点：**不能** Math.trunc，否则 0.45 会变成 0 而被后端拒。
          // 空输入保留原值（与其它数字框同口径）。
          const thresholdRaw = $("#set-vector_threshold").value;
          const thresholdParsed = Number(thresholdRaw);
          if (thresholdRaw !== "" && Number.isFinite(thresholdParsed)) {
            payload.vector_threshold = thresholdParsed;
          }
          // 会话勾选**永远**从 DOM 读取：模式是 global 时它们被禁用，但禁用不代
          // 表该丢弃 —— 用户先选了会话、又临时切回 global 再保存，勾选应保留
          // （与原生配置页行为一致）。
          payload.default_scope_umos = [...document.querySelectorAll("#set-umo-list input[data-set-umo]")]
            .filter((box) => box.checked)
            .map((box) => box.dataset.setUmo);
          try {
            const res = await bridge.apiPost("settings/save", payload);
            state.settings = res.settings || payload;
            // 位置排序开关会改变「不生效 / 部分生效」徽章与书籍计数，重新拉取
            const fields = await bridge.apiGet("fields").catch(() => null);
            if (fields) {
              state.fieldSpecs = fields.fields || state.fieldSpecs;
              state.partialEnabled = fields.partialEnabled || {};
            }
            await refreshBooks();
            renderLibrary();
            // 位置排序开关会改变「不生效 / 部分生效」徽章，书库计数、条目表与
            // 抽屉都要一起重绘，否则会保持旧状态直到手动切书。
            renderEntries();
            if (state.drawerUid) renderDrawer();
            h.close();
            toast(T("toast.scopeSavedConfig"));
          } catch (err) {
            // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
            handleApiError(err);
            toast(T("toast.settingsSaveFailed", { error: err.message || err }));
          } finally {
            settingsSaveBtn.disabled = false;
          }
        };
        // 范围模式联动：切到 global 时勾选列表整体置灰（但保留勾选状态）。
        // 不置灰就会出现「选了 global，却看到一堆勾中的会话」这种自相矛盾的界面。
        const scopeModeBox = $("#set-default_scope_mode");
        if (scopeModeBox) {
          scopeModeBox.onchange = () => {
            const on = scopeModeBox.value === "selected";
            const list = $("#set-umo-list");
            if (list) list.dataset.off = on ? "0" : "1";
            for (const box of document.querySelectorAll("#set-umo-list input[data-set-umo]")) {
              box.disabled = !on;
            }
          };
        }
        // 来源前缀联动：`include_names` 关掉后前缀模式（auto/name/role/off）
        // 无论选哪个都不会生效，置灰以免用户以为「换了模式却没效果」。
        // 只置灰不隐藏 —— 隐藏会让用户以为选择丢失；值仍照常保存，
        // 重新打开「包含来源前缀」时恢复原选择。
        //
        // 现在每项是一张 `.settings-card`，`parentElement` 只是卡片头，
        // 所以用 `closest()` 拿到整张卡片再置灰。
        const includeNamesBox = $("#set-include_names");
        const namePrefixBox = $("#set-name_prefix_mode");
        if (includeNamesBox && namePrefixBox) {
          const syncNamePrefix = () => {
            namePrefixBox.disabled = !includeNamesBox.checked;
            const card = namePrefixBox.closest(".settings-card");
            if (card) card.dataset.off = includeNamesBox.checked ? "0" : "1";
          };
          includeNamesBox.onchange = syncNamePrefix;
          syncNamePrefix();
        }
        wireVectorPanel(h);
      },
      { close: true, wide: true }
    );
  }

  // 向量面板：构建按钮 + 进度轮询。
  //
  // 构建是**后台任务**（后端 create_task 后立即返回），所以这里必须轮询而不是
  // await 一个长请求：3,555 条 4096 维实测远超 120 秒，阻塞式请求必然超时。
  // 轮询在构建结束后自动停止；关掉弹窗也会停（见 modal() 的 close）。
  //
  // ``stopVectorPolling`` 定义在模块层而非 ``wireVectorPanel`` 局部：``modal()``
  // 的关闭回调也要能调它，而那时 `wireVectorPanel` 的闭包已经无从触及。
  function stopVectorPolling() {
    if (state.vectorPollTimer) {
      clearInterval(state.vectorPollTimer);
      state.vectorPollTimer = null;
    }
    state.vectorBuilding = false;
  }

  function wireVectorPanel(handle) {
    // 轮询定时器挂在闭包上：重复打开设置页时必须先清掉上一个，
    // 否则两个定时器同时刷同一个 state，进度会来回跳。
    if (state.vectorPollTimer) {
      clearInterval(state.vectorPollTimer);
      state.vectorPollTimer = null;
    }
    const bindBuild = () => {
      const btn = $("#vectorBuildBtn");
      if (!btn) return;
      btn.onclick = async () => {
        if (state.vectorBuilding) return;
        state.vectorBuilding = true;
        btn.disabled = true;
        btn.textContent = T("vector.building");
        try {
          await bridge.apiPost("vector/build", {});
        } catch (err) {
          // 失败分支同样要认存活守卫（r8 复审 P3）。`closeModalMask()` 关闭时
          // 会 `state.vectorBuilding = false`，用户随后立刻重开设置页时，
          // `wireVectorPanel` 若发现服务端仍在构建会把它置回 `true`；
          // 此时旧弹窗这个迟到的 catch 若继续无条件写 false，就把**新弹窗**
          // 的正确运行态盖掉了（表现为按钮显示可点、点了却 409）。
          // 需要「1 秒内关窗 + 重开 + 该请求恰好失败」三重巧合，属极窄竞态，
          // 但守卫成本只有一行，且与成功分支口径一致。
          if (!panelAlive()) return;
          handleApiError(err);
          toast(T("toast.vectorBuildFailed", { error: (err && err.message) || err }));
          state.vectorBuilding = false;
          // **必须立刻重绘**：本函数开头已经把按钮设成
          // `disabled = true` + 「正在构建」。早先这里没有 `return`，
          // 靠继续往下走 `startPolling()` 顺带刷新面板把按钮复原；加了守卫后
          // 直接 `return`，按钮就会停在灰掉的「正在构建」态 —— 用户看到失败
          // toast 却点不动按钮，只能关窗重开。
          // `repaintVectorPanel()` 会重建面板并 `bindBuild()`，`state.vectorBuilding`
          // 已是 false，按钮随之恢复可点。
          repaintVectorPanel();
          return;
        }
        if (panelAlive()) {
          toast(T("toast.vectorBuildStarted"));
        }
        // 请求在途期间用户可能已经关窗或换了弹窗（P2-4）。此时不能再
        // `startPolling()`：那会给一个已关闭的弹窗挂上 1 秒定时器（虽然下一拍
        // 会被 panelAlive 自愈，但白付一次状态请求，也让「关窗」这个动作留下尾巴）。
        //
        // **也绝不能再写 `state.vectorBuilding`**（r13 P3-2）：关窗时
        // `closeModalMask()` 已经把它复位，重开设置页时 `wireVectorPanel`
        // 会按服务端 `running` 重新置位；这个迟到的回调若无条件写 `false`，
        // 就会把**新弹窗**的正确运行态盖掉（按钮显示可点、点了却 409）。
        if (!panelAlive()) {
          return;
        }
        // 无论成功还是失败都开始轮询：成功要跟进度，失败立刻会被 running=false 停掉。
        startPolling();
      };
    };
    const repaintVectorPanel = () => {
      const panel = $("#vectorPanel");
      if (!panel) return false;
      panel.innerHTML = renderVectorPanel(state.vectorStatus);
      bindBuild();
      return true;
    };
    const stopPolling = stopVectorPolling;
    // **存活守卫**（P2-8）。关闭弹窗只移除 `#modalMask` 的 `.open` 类、**不清空**
    // `#modal`，所以 `#vectorPanel` 仍留在隐藏 DOM 里 —— 旧实现的
    // `if (!panel)` 恒为假，1 秒轮询在关窗后还会一直请求 `GET /vector/status`。
    // 同时 `Promise.all().then()` 也要认令牌：快开快关时，上一轮弹窗的异步回调
    // 可能在新弹窗已经挂载之后才返回，从而把新弹窗的面板/下拉框覆盖掉。
    const openedSeq = modalOpenSeq;
    const panelAlive = () =>
      openedSeq === modalOpenSeq
      && $("#modalMask") !== null
      && $("#modalMask").classList.contains("open")
      && !!$("#vectorPanel");
    const startPolling = () => {
      if (state.vectorPollTimer) return;
      state.vectorPollTimer = setInterval(async () => {
        if (!panelAlive()) {
          stopPolling();
          return;
        }
        const status = await refreshVectorStatus();
        // 请求期间用户可能关窗或换了弹窗：回来再判一次。
        if (!panelAlive() || !repaintVectorPanel()) {
          stopPolling();
          return;
        }
        const build = (status && status.build) || {};
        if (!build.running) {
          stopPolling();
          // 构建结束时给一次结果反馈：成功报数字，失败报原因。
          if (build.error) {
            toast(T("toast.vectorBuildFailed", { error: build.error }));
          } else if (build.summary) {
            const s = build.summary;
            toast(T("toast.vectorBuilt", {
              built: s.built ?? 0,
              reused: s.reused ?? 0,
            }));
          }
        }
      }, 1000);
    };

    // 打开时先拉一次状态（可能是上次构建后遗留的），并把服务商列表刷新一遍
    // —— 用户可能刚在 AstrBot 里加了模型。
    Promise.all([
      refreshEmbeddingProviders(),
      refreshVectorStatus(),
    ]).then(() => {
      // 令牌不符 = 这个弹窗已经被关掉/替换，整体放弃写 DOM。
      // `closeModalMask()` 现在也会递增令牌（P2-4），所以 Esc / 遮罩关窗
      // 同样能让这里失配，不再只有「被另一个弹窗替换」才挡得住。
      if (!panelAlive()) return;
      repaintVectorPanel();
      // 服务商列表变化后下拉框要重绘。必须复用 `buildProviderOptions()`：
      // 另写一份会漏掉「失效服务商」项，导致弹窗打开几十毫秒后该项消失，
      // 用户点保存就把配置静默洗成空串（P2-1）。
      const box = $("#set-vector_provider_id");
      if (box) {
        // **只用** box.value，不要 `|| 已保存值` 兜底：空串 "" 是「自动」这个
        // 合法选项的值，而 "" 是 falsy —— 兜底会把用户刚选的「自动」静默改回
        // 旧服务商（P1-4）。初始值在 openSettings() 渲染 select 时已用
        // `cfg.vector_provider_id || ""` 设好，box.value 始终是当前有效值。
        const picked = box.value;
        box.innerHTML = buildProviderOptions(picked);
        box.value = picked;
      }
      // 打开时若后台仍在构建，直接接着轮询。
      const build = (state.vectorStatus && state.vectorStatus.build) || {};
      if (build.running) {
        state.vectorBuilding = true;
        startPolling();
      }
    }).catch(() => {});
    bindBuild();
  }
  $("#settingsBtn").onclick = openSettings;
  $("#entrySearch").oninput = (e) => { state.entryQuery = e.target.value; state.page = 1; renderEntries(); };
  $("#entryFilter").onchange = (e) => { state.entryFilter = e.target.value; state.page = 1; renderEntries(); };
  $("#pageSize").onchange = (e) => {
    const value = e.target.value;
    if (value === "auto") {
      state.pageSizeMode = "auto";
      state.pageSize = computeEntriesPageSize();
    } else {
      state.pageSizeMode = Number(value);
      state.pageSize = Number(value);
    }
    state.page = 1;
    renderEntries();
  };
  $("#pageFirst").onclick = () => { state.page = 1; renderEntries(); };
  $("#pagePrev").onclick = () => { state.page = Math.max(1, state.page - 1); renderEntries(); };
  $("#pageNext").onclick = () => { state.page++; renderEntries(); };
  $("#pageLast").onclick = () => { state.page = 1e6; renderEntries(); };
  $("#entryMultiBtn").onclick = () => {
    state.entryMulti = !state.entryMulti;
    state.entrySelected.clear();
    $("#entryMultiBtn").classList.toggle("active", state.entryMulti);
    $("#entryMultiBtn").title = state.entryMulti ? T("entries.multiExit") : T("entries.multiSelect");
    $("#multiBar").hidden = !state.entryMulti;
    renderEntries();
  };
  // 「退出多选」与工具栏「多选」按钮是同一个 toggle：点它等于再点一次多选按钮。
  // 文案用「退出多选」而不是「取消」——「取消」在弹窗语境里意味着放弃操作，
  // 这里只是退出选择模式，已保存的条目不回滚。
  $("#multiCancel").onclick = () => $("#entryMultiBtn").click();
  $("#checkAll").onchange = (e) => {
    const list = filteredEntries();
    const start = (state.page - 1) * state.pageSize;
    const slice = list.slice(start, start + state.pageSize);
    if (e.target.checked) slice.forEach((x) => state.entrySelected.add(String(x.uid)));
    else slice.forEach((x) => state.entrySelected.delete(String(x.uid)));
    state.lastEntryUid = null;
    renderEntries();
  };
  // 一次性批量修改：单次请求 + 单次写盘，不再逐条 POST。
  async function patchSelected(patch, message) {
    const uids = [...state.entrySelected];
    if (!uids.length) return toast(T("toast.noSelection"));
    // 防重入：请求期间两个按钮仍可点，连点两下会发两次 `entries/bulk`。
    // 两次都基于同一份旧快照计算，后一次会把前一次的结果覆盖掉，而用户
    // 看到的是两条互相矛盾的 toast（L-7）。
    if (state.bulkBusy) return;
    state.bulkBusy = true;
    // 先重绘一次把三个批量按钮置灰，再发请求：否则慢网下按钮要等请求返回
    // 才变灰，用户会以为没点中而反复点击（逻辑上已有上面的 guard 拦住，
    // 这里只补视觉反馈）。与 `#multiDelete` 的处理保持一致。
    renderEntries();
    // 与行内开关同理：请求期间切书后不能把旧书的 updated/revision 写进新书。
    const bookId = state.activeBookId;
    try {
      const res = await bridge.apiPost("entries/bulk", {
        book_id: bookId, uids, patch,
      });
      if (state.activeBookId !== bookId) return;
      applyLocalEntries(res && res.updated);
      if (res && res.revision) state.revision = res.revision;
      if (res && res.missing && res.missing.length) {
        toast(T("toast.bulkDoneWithMissing", { message, count: res.missing.length }));
      } else {
        toast(message);
      }
      await refreshBooks();
      renderLibrary();
      renderEntries();
      if (state.drawerUid) renderDrawer();
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      if (state.activeBookId !== bookId) return;
      toast(T("toast.bulkFailed", { error: err.message || err }));
    } finally {
      // 必须放在 finally：失败路径也要解锁，否则一次网络错误会让批量按钮永久失效。
      state.bulkBusy = false;
      // 解锁后必须重绘：禁用态是 renderEntries() 算的，不重绘按钮会一直灰着。
      renderEntries();
    }
  }
  $("#multiEnable").onclick = () => patchSelected({ disable: false }, T("toast.entriesEnabled"));
  $("#multiDisable").onclick = () => patchSelected({ disable: true }, T("toast.entriesDisabled"));
  $("#multiDelete").onclick = () => {
    const count = state.entrySelected.size;
    if (!count) return toast(T("toast.noSelection"));
    if (state.loading) return toast(T("entries.loadingMissing"));
    askConfirm({ title: T("confirm.bulkDeleteTitle"), message: T("confirm.bulkDeleteBody", { count }), ok: T("common.delete"), danger: true, onOk: async () => {
      // 防重入（0.4.8 审核 P2-8）：确认框一关就能再点一次「删除」/「禁用」，
      // 两路请求拿同一份旧 uids 各自删一轮。``patchSelected()`` 早有这个锁，
      // 只有批量删除漏了 —— 三者共用同一个 ``state.bulkBusy``。
      if (state.bulkBusy) return;
      state.bulkBusy = true;
      // 请求前捕获书 ID：await 期间切书后不能把旧书的结果写到新书视图上。
      const bookId = state.activeBookId;
      const uids = [...state.entrySelected];
      // 先重绘一次把三个批量按钮置灰，再发请求。
      renderEntries();
      try {
        let res;
        try {
          res = await bridge.apiPost("entries/bulk_delete", { book_id: bookId, uids });
        } catch (err) {
          // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
          handleApiError(err);
          if (state.activeBookId !== bookId) return;
          toast(T("toast.bulkDeleteFailed", { error: err.message || err }));
          return;
        }
        if (state.activeBookId !== bookId) return;
        // 用服务端返回的 `deleted` 而不是请求前的 `count`：并发的另一个标签
        // 页 / 另一个人可能已经把部分 uid 删掉了（后端会把它们归入 missing），
        // 按 count 提示就会多报「已删除 5 条」而实际上只删了 2 条（A-4 / L-10）。
        const deleted = (res && typeof res.deleted === "number") ? res.deleted : uids.length;
        // 只清本次真正提交的这批：整份清空会把请求在途期间用户新勾选的条目
        // 一并抹掉，而它们根本没被删除（与书库批量移动同口径）。
        for (const uid of uids) state.entrySelected.delete(uid);
        state.drawerUid = null;
        await reloadBook();
        try {
          await refreshBooks();
        } catch (err) {
          handleApiError(err);
          toast(T("toast.listRefreshFailed", { error: err.message || err }));
        }
        renderEntries(); renderDrawer(); renderLibrary();
        toast(T("toast.entriesDeleted", { count: deleted }));
      } finally {
        // 失败 / 提前 return 都要解锁，否则三个批量按钮永久变灰。
        state.bulkBusy = false;
        renderEntries();
      }
    }});
  };
  // 新建条目只打开空白草稿，不发任何请求；真正的写入发生在 saveEditor()。
  $("#newEntryBtn").onclick = () => openNewEntry();
  $("#loadRetry").onclick = () => retryRemainingPages();
  $("#bookScopeBadge").onclick = () => { if (state.activeBookId) openScope("book", state.activeBookId); };
  $("#bookScopeBtn").onclick = () => { if (state.activeBookId) openScope("book", state.activeBookId); };

  $("#editorContent").addEventListener("input", (e) => {
    if (!editor.draft) return;
    editor.draft.content = e.target.value;
    $("#charCount").textContent = T("editor.charCount", { count: e.target.value.length });
    updateEditorStatus();
    pushHistory(e.target.value);
    // 防抖窗口内「撤回」也该可点：pushHistory 只是延后入栈，用户的改动
    // 已经生效了。不刷新按钮状态的话，刚打完字 400ms 内工具栏的撤回是灰的
    // （Ctrl+Z 却能work），看起来像功能坏了（P2-13）。
    updateUndoRedo();
  });
  $("#undoBtn").onclick = undo;
  $("#redoBtn").onclick = redo;
  $("#editorClose").onclick = closeEditor;
  $("#editorSave").onclick = saveEditor;
  document.addEventListener("keydown", (e) => {
    if (!$("#editorMask").classList.contains("open")) {
      // 编辑器没开时 Esc 也要能关掉叠在上面的层：设置 / 生效范围弹窗、
      // 匹配测试面板。原来这里直接 return，那两个面板按 Esc 毫无反应（P2-17）。
      if (e.key !== "Escape") return;
      const modalLayer = $("#modalMask");
      if (modalLayer && modalLayer.classList.contains("open")) {
        e.preventDefault();
        closeModalMask();
        return;
      }
      const testMask = $("#testMask");
      if (testMask && testMask.classList.contains("open")) {
        e.preventDefault();
        closeMatchTest();
      }
      return;
    }

    // 确认框（未保存提示等）叠在编辑器上层时，Esc 只应关掉确认框。
    // 否则第二次 Esc 会重新走一遍 closeEditor()，把确认框又建一遍。
    const modalMask = $("#modalMask");
    const modalOpen = !!modalMask && modalMask.classList.contains("open");
    if (e.key === "Escape") {
      e.preventDefault();
      if (modalOpen) {
        closeModalMask();
        return;
      }
      closeEditor();
      return;
    }
    // 确认框开着时不再响应编辑器快捷键，避免 Esc/Ctrl+S 落到下层。
    if (modalOpen) return;

    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
      e.preventDefault();
      saveEditor();
      return;
    }
    if ((e.ctrlKey || e.metaKey) && (e.key.toLowerCase() === "z" || e.key.toLowerCase() === "y")) {
      // 焦点在左侧字段（备注 / 关键词 / 数值输入框）时放行浏览器原生撤销，
      // 否则用户在那里按 Ctrl+Z 会看到右侧正文被改掉、自己输入的内容没变。
      const active = document.activeElement;
      const editingOther =
        active &&
        active !== $("#editorContent") &&
        (active.tagName === "INPUT" ||
          active.tagName === "TEXTAREA" ||
          active.tagName === "SELECT" ||
          active.isContentEditable);
      if (editingOther) return;
      e.preventDefault();
      const redoRequested = e.key.toLowerCase() === "y" || e.shiftKey;
      redoRequested ? redo() : undo();
    }
  });
  $("#modalMask").addEventListener("click", (e) => { if (e.target === $("#modalMask")) closeModalMask(); });

  /* ---------------- match test ---------------- */
  // 匹配测试面板。
  //
  // 隔离约定（docs/archive/DESIGN-0.3.9-match-test-final.md §7）：
  //   * 只读复用 state.books / state.groups 的数据与 sortedLibBooks() /
  //     filterGroups() 的排序口径；
  //   * 不复用 bookRow() / groupRowHtml() / renderLibRows() / renderLibrary() /
  //     bindLibrary()，因为它们会直接读写 state.libSelected / libMulti /
  //     collapsedGroups / libPage / visibleBooks；
  //   * 每次渲染现读数组，不缓存引用（refreshBooks() 是整体替换）；
  //   * 请求体只有去重后的 book_ids，分组只是批量勾选的 UI。
  const matchTest = {
    open: false,
    scopeMode: "all",       // all | current | books
    bookIds: new Set(),     // 面板私有，与 state.libSelected 无关
    currentBookId: null,    // 打开面板那一刻的快照
    includeDisabled: false,
    // 「模拟人格」：null = 不限。它只影响参与测试的书目（前端筛选），
    // 不改 api_test 后端契约。
    simPersona: null,
    text: "",
    overrides: {},          // 只存用户显式取消「跟随」的键
    // ``{{user}}`` / ``{{char}}`` 的取值。面板没有会话上下文，所以必须显式填；
    // 留空 = 不展开（与真实 Hook 拿不到人格时的行为一致）。
    macroUser: "",
    macroChar: "",
    seedFixed: true,
    query: "",
    result: null,
    running: false,
  };
  // 过期响应隔离：关闭面板或重新执行都会让在途请求作废。
  let matchTestRequestSeq = 0;
  // 面板打开序号：await refreshPersonas() 期间用户可能已经关掉面板，
  // 迟到的响应不能把面板重新弹出来（P1-6）。
  let matchTestOpenSeq = 0;
  const MT_SEED = 1234;
  const MT_BLOCKED_LIMIT = 50;
  const MT_MISS_REASONS = [
    "keywords", "selective", "disabled", "probability", "group",
    "budget", "budget_overflowed", "empty_content",
    "delay_initial", "delay_unreleased", "exclude_recursion",
    "invalid_regex"
  ];
  // 可临时覆盖的全局开关，默认一律「跟随当前设置」。
  //
  // ``fallback`` 必须与 core/storage.py 的 DEFAULT_SETTINGS 对齐：取消「跟随」
  // 时若 state.settings 还没加载 / 缺这个键，写入 ``undefined`` 会被
  // JSON.stringify 直接丢掉，请求体里少了这个键，后端就按自己的默认值执行 ——
  // 界面显示「开」而实际按「关」跑（P1-13）。
  const MT_OVERRIDES = [
    { key: "recursive", label: "settings.recursive", type: "bool", fallback: true },
    { key: "prioritize_inclusion", label: "settings.prioritize", type: "bool", fallback: false },
    { key: "group_scoring", label: "settings.groupScoring", type: "bool", fallback: false },
    { key: "case_sensitive_keys", label: "settings.case", type: "bool", fallback: false },
    { key: "match_whole_words", label: "settings.whole", type: "bool", fallback: true },
    { key: "respect_position_order", label: "settings.positionOrder", type: "bool", fallback: false },
    { key: "show_source_tags", label: "settings.sourceTags", type: "bool", fallback: true },
    // ST 的 ``\x01`` 消息分隔符。面板按单条消息模拟：输入的换行会被改写成
    // ``\x01`` 并补一个开头标记，所以 ``^\x01名字`` 这类锚定键在这里可验证。
    { key: "use_st_message_separator", label: "settings.stSeparator", type: "bool", fallback: false },
    // 宏展开。取值来自面板底部的两个输入框（macroUser / macroChar），
    // 不是设置项。
    { key: "expand_basic_macros", label: "settings.expandMacros", type: "bool", fallback: false },
    { key: "scan_depth", label: "settings.scanDepth", type: "number", min: 0, max: 100, fallback: 3 },
    { key: "max_recursion_steps", label: "settings.maxRecursion", type: "number", min: 0, max: 20, fallback: 5 },
    { key: "budget_chars", label: "settings.budget", type: "number", min: 0, max: 1000000, fallback: 24000 },
    {
      key: "delay_scan_policy", label: "settings.delayPolicy", type: "select", fallback: "safe",
      options: [["safe", "settings.delayPolicySafe"], ["st_release", "settings.delayPolicySt"]]
    },
    {
      key: "insertion_strategy", label: "settings.insertionStrategy", type: "select", fallback: "evenly",
      options: [["evenly", "settings.insertionEvenly"], ["persona_first", "settings.insertionPersonaFirst"], ["global_first", "settings.insertionGlobalFirst"]]
    },
    { key: "min_activations", label: "settings.minActivations", type: "number", min: 0, max: 1000, fallback: 0,
      // 面板只把测试文本作为**单段**输入（无多轮历史），补扫没有深度可扩，
      // 所以这里永远看不到补扫效果。不说明的话用户会以为功能坏了。
      hint: "matchTest.minActivationsNoHistory" },
    { key: "min_activations_depth_max", label: "settings.minActivationsDepthMax", type: "number", min: 0, max: 101, fallback: 0 }
  ];

  // 取某项「取消跟随」时的起始值：优先当前设置，缺失时用 fallback。
  function mtOverrideSeed(spec) {
    const current = state.settings ? state.settings[spec.key] : undefined;
    if (current !== undefined && current !== null) return current;
    return spec.fallback;
  }

  // 「模拟人格」下这本书是否参与测试。
  // 与后端 book_applies_to_target() 的人格维度同口径：persona_mode === "all"
  // 的书永远参与；指定人格的书只在列表里含当前模拟人格时参与。
  function mtPersonaMatches(book) {
    if (!matchTest.simPersona) return true;
    if (!book) return true;
    const scope = book.scope_effective || book.scope || {};
    if ((scope.persona_mode || "all") !== "selected") return true;
    return (scope.persona_ids || []).includes(matchTest.simPersona);
  }

  // 某个分组在「模拟人格」下真正可参与的书。
  //
  // 所有分组级别的判断（计数、空组跳过、三态复选框、点分组全选）都必须走
  // 这里，不能各写一遍 `state.books.filter(...)`：只要有一处忘了过滤，用户
  // 勾一下分组就会把当前人格看不见的书静默塞进请求 —— 树里没显示，结果却
  // 参与了测试，完全无法自查（P1-3）。
  function mtGroupMembers(groupId) {
    const raw = groupId === "__top"
      ? state.books.filter((book) => !book.group_id)
      : state.books.filter((book) => book.group_id === groupId);
    return sortedLibBooks(raw).filter(mtPersonaMatches);
  }

  function mtBookIdsInScope() {
    // 「全部」与「当前」也折算成 book_ids，后端只有一种范围语义。
    // 禁用书是否跳过、是否用只读书壳强制测试，全部由后端根据
    // include_disabled_books 决定；前端预过滤会让后端拿不到这些 ID，
    // 从而无法在 skipped_books 里告诉用户「这本书被跳过了」。
    let ids;
    if (matchTest.scopeMode === "all") {
      ids = state.books.map((book) => book.id);
    } else if (matchTest.scopeMode === "current") {
      ids = matchTest.currentBookId ? [matchTest.currentBookId] : [];
    } else {
      ids = [...matchTest.bookIds].filter((id) => state.books.some((book) => book.id === id));
    }
    // 人格筛选必须作用在**三个**分支上：只过滤「指定分组 / 世界书」那一支，
    // 会出现「下拉选了某人格，结果还是测了全部书」。
    if (!matchTest.simPersona) return ids;
    const byId = new Map(state.books.map((book) => [book.id, book]));
    return ids.filter((id) => mtPersonaMatches(byId.get(id)));
  }

  function renderMtTree() {
    const tree = $("#mtTree");
    if (!tree) return;
    // 每次渲染现读，避免持有已被 refreshBooks() 整体替换的旧数组。
    const query = matchTest.query.trim().toLowerCase();
    const matches = (book) => !query || String(book.name || "").toLowerCase().includes(query);
    const row = (book) => {
      const checked = matchTest.bookIds.has(book.id) ? " checked" : "";
      const off = book.enabled === false ? " off" : "";
      // 「模拟人格」下不匹配的书不进树：否则用户勾了却发现没被测试，
      // 完全无从理解为什么。
      if (!mtPersonaMatches(book)) return "";
      return `<label class="mt-book${off}"><input type="checkbox" data-mt-book="${esc(book.id)}"${checked} />`
        + `<span>${esc(book.name)}</span>`
        + `<i class="mt-count">${esc(T("lib.entryCount", { count: book.entry_count || 0 }))}</i></label>`;
    };
    let html = "";
    for (const group of filterGroups()) {
      // 成员先过人格过滤：计数 / 三态 / 全选都基于这个列表（P1-3）。
      const members = mtGroupMembers(group.id);
      if (!members.length) continue;
      const visible = members.filter(matches);
      if (query && !visible.length) continue;
      const chosen = members.filter((book) => matchTest.bookIds.has(book.id)).length;
      const allOff = members.every((book) => book.enabled === false);
      html += `<label class="mt-group${allOff ? " off" : ""}"><input type="checkbox" data-mt-group="${esc(group.id)}"`
        + `${members.length && chosen === members.length ? " checked" : ""} />`
        + `<span>${esc(group.name)}</span><i class="mt-count">${members.length}</i></label>`;
      for (const book of visible) html += row(book);
    }
    const tops = mtGroupMembers("__top");
    const visibleTops = tops.filter(matches);
    if (visibleTops.length) {
      const chosen = tops.filter((book) => matchTest.bookIds.has(book.id)).length;
      html += `<label class="mt-group"><input type="checkbox" data-mt-group="__top"`
        + `${tops.length && chosen === tops.length ? " checked" : ""} />`
        + `<span>${esc(T("matchTest.topLevel"))}</span><i class="mt-count">${tops.length}</i></label>`;
      for (const book of visibleTops) html += row(book);
    }
    tree.innerHTML = html || `<div class="mt-empty">${esc(T("entries.noMatch"))}</div>`;

    // 分组三态：全部选中 / 部分选中 / 全不选。成员同样按人格过滤，
    // 否则「当前人格下可见 1 本、全选 1 本」仍会显示半选（P1-3）。
    for (const box of tree.querySelectorAll("[data-mt-group]")) {
      const members = mtGroupMembers(box.dataset.mtGroup);
      const chosen = members.filter((book) => matchTest.bookIds.has(book.id)).length;
      box.checked = members.length > 0 && chosen === members.length;
      box.indeterminate = chosen > 0 && chosen < members.length;
    }
  }

  function renderMtOverrides() {
    const grid = $("#mtOverrides");
    if (!grid) return;
    grid.innerHTML = MT_OVERRIDES.map((spec) => {
      const following = !(spec.key in matchTest.overrides);
      const current = state.settings ? state.settings[spec.key] : undefined;
      const box = `<input type="checkbox" data-mt-follow="${spec.key}"${following ? " checked" : ""} title="${esc(T("matchTest.followSettings"))}" />`;
      let control = "";
      if (spec.type === "number") {
        const value = Number(matchTest.overrides[spec.key] ?? current ?? spec.fallback);
        // 带上 min/max 只挡住拖拽与上下箭头，手动键入仍然能敲进负数 ——
        // 真正的兜底在下面的 change 处理器里（与真实 Hook 的
        // storage._normalize_settings() 同口径）。
        const bounds = ` min="${spec.min ?? 0}"${spec.max != null ? ` max="${spec.max}"` : ""} step="1"`;
        control = `<input type="number" data-mt-value="${spec.key}"${bounds} value="${value}" />`;
      } else if (spec.type === "select") {
        const value = String(matchTest.overrides[spec.key] ?? current ?? spec.fallback);
        control = `<select data-mt-value="${spec.key}">${spec.options.map(([value2, label]) =>
          `<option value="${value2}"${value === value2 ? " selected" : ""}>${esc(T(label))}</option>`).join("")}</select>`;
      } else {
        // 布尔项用下拉而不是第二个复选框，避免「勾选=启用」与「勾选=跟随」混淆。
        const value = (matchTest.overrides[spec.key] ?? current ?? spec.fallback) ? "1" : "0";
        control = `<select data-mt-value="${spec.key}">`
          + `<option value="1"${value === "1" ? " selected" : ""}>${esc(T("common.on"))}</option>`
          + `<option value="0"${value === "0" ? " selected" : ""}>${esc(T("common.off"))}</option></select>`;
      }
      return `<div class="mt-override" data-follow="${following ? "1" : "0"}">${box}`
        + `<span>${esc(T(spec.label))}</span>${control}</div>`
        + (spec.hint ? `<div class="mt-override-note">${esc(T(spec.hint))}</div>` : "");
    }).join("");
  }

  function mtRunBlocked() {
    if (matchTest.running) return true;
    if (!matchTest.text.trim()) return true;
    return mtBookIdsInScope().length === 0;
  }

  function renderMatchTestControls() {
    const disabled = matchTest.scopeMode !== "books";
    const pick = $("#mtPick");
    if (pick) pick.hidden = disabled;
    for (const radio of document.querySelectorAll('input[name="mtScope"]')) {
      radio.checked = radio.value === matchTest.scopeMode;
    }
    const currentName = $("#mtCurrentName");
    if (currentName) {
      currentName.textContent = matchTest.currentBookId
        ? (state.books.find((book) => book.id === matchTest.currentBookId) || {}).name || ""
        : T("matchTest.scopeCurrentMissing");
    }
    const includeBox = $("#mtIncludeDisabled");
    if (includeBox) includeBox.checked = matchTest.includeDisabled;
    // 模拟人格下拉：选项来自 state.personas（打开面板时 refreshPersonas() 拉的）。
    // 重渲染时必须保留当前值，否则每次 renderMatchTestControls() 都会把用户的
    // 选择重置回「不限」。
    const simSel = $("#mtSimPersona");
    if (simSel) {
      const options = [`<option value="">${esc(T("matchTest.simPersonaAny"))}</option>`]
        .concat((state.personas || []).map(
          (p) => `<option value="${esc(p.id)}">${esc(p.name || p.id)}</option>`
        ));
      simSel.innerHTML = options.join("");
      simSel.value = matchTest.simPersona || "";
      // 选中的值若已不在列表里（人格被删），补一个占位项，避免静默变回「不限」；
      // 复用 personaDisplayLabel() 门控，personasAvailable === false 时不误标缺失（P2-15）。
      if (matchTest.simPersona && simSel.value !== matchTest.simPersona) {
        simSel.innerHTML += `<option value="${esc(matchTest.simPersona)}">${esc(
          personaDisplayLabel(matchTest.simPersona)
        )}</option>`;
        simSel.value = matchTest.simPersona;
      }
    }
    const scopeNote = $("#mtSelected");
    if (scopeNote) {
      const count = mtBookIdsInScope().length;
      scopeNote.textContent = count
        ? T("matchTest.selectedCount", { count })
        : T("matchTest.noSelection");
    }
    if (!disabled) renderMtTree();
    renderMtOverrides();
    const run = $("#mtRun");
    if (run) {
      run.disabled = mtRunBlocked();
      run.textContent = matchTest.running ? T("matchTest.running") : T("matchTest.run");
    }
    const running = $("#mtRunning");
    if (running) running.hidden = !matchTest.running;
  }

  function mtChips(summary) {
    const chips = [
      `<span class="mt-chip">${esc(T("matchTest.summaryBooks"))} ${summary.books_scanned} / ${summary.books_total}</span>`,
      `<span class="mt-chip">${esc(T("matchTest.summaryEntries"))} ${summary.entries_scanned} / ${summary.entries_total}</span>`,
      `<span class="mt-chip">${esc(T("matchTest.summaryPasses"))} ${summary.passes}</span>`,
      `<span class="mt-chip">${esc(T("matchTest.summaryBudget"))} ${summary.budget_chars_used} / ${summary.budget_chars_limit}</span>`,
      `<span class="mt-chip hot">${esc(T("matchTest.activated"))} ${summary.activated_count}</span>`,
      `<span class="mt-chip">${esc(T("matchTest.summaryBlocked"))} ${summary.blocked_count}</span>`
    ];
    if (summary.budget_overflowed) {
      chips.push(`<span class="mt-chip hot">${esc(T("matchTest.overflowed"))}</span>`);
    }
    return `<div class="mt-chips">${chips.join("")}</div>`;
  }

  function mtItemHtml(entry, kind) {
    const meta = [];
    if (kind === "activated") {
      if (entry.keys && entry.keys.length) {
        meta.push(`<span>${esc(T("matchTest.colPass"))} ${entry.pass_index + 1}</span>`);
      }
      meta.push(`<span>${esc(T("matchTest.colChars"))} ${entry.chars}</span>`);
    } else {
      meta.push(`<span>${esc(T("matchTest.colPass"))} ${entry.pass_index + 1}</span>`);
    }
    const keys = (entry.keys || []).length
      ? `<div class="mt-keys">${esc(entry.keys.join(" · "))}</div>`
      : "";
    // 「展开全部」的触发判据必须对应「真的会被裁掉」。``.mt-content`` 是
    // ``max-height:72px`` / ``line-height:17.6px``，恰好 4 行可见，所以显式行数
    // > 4 一定裁。只看字符数会漏掉「短但多行」的条目 —— 真实语料 9608 条里
    // 有 622 条（6.47%）属于这种，明明被裁了却没有展开按钮（F-13）。
    //
    // 字符阈值 200 保持不变（不降到 120 之类）：实测面板宽 804px、每行约 60
    // 字，4 行≈240 字，200 已经是偏保守的下界；再往下调只会给根本不会裁的
    // 条目凭空加一排按钮。
    const contentText = String(entry.content || "");
    const needsExpand = entry.chars > 200 || contentText.split("\n").length > 4;
    const body = kind === "activated"
      ? `<div class="mt-content">${esc(entry.content)}${entry.content_truncated ? esc(T("matchTest.truncated")) : ""}</div>`
        + (needsExpand ? `<button class="mt-more" data-mt-expand>${esc(T("matchTest.showMore"))}</button>` : "")
      : "";
    return `<div class="mt-item"><div class="mt-item-top">`
      + `<span class="mt-item-title">${esc(entry.title)}</span>`
      + `<span class="mt-item-book">${esc(entry.book || "")}</span>`
      + `<span class="mt-item-meta">${meta.join("")}</span></div>`
      + keys + body + "</div>";
  }

  function mtReasonLabel(reason) {
    return T(`miss.${reason}`);
  }
  function renderMtResult() {
    const box = $("#mtResult");
    if (!box) return;
    const result = matchTest.result;
    if (!result) {
      box.innerHTML = `<div class="mt-hint">${esc(T("matchTest.empty"))}<br>${esc(T("matchTest.notes"))}</div>`;
      return;
    }
    if (result.error || result.ok === false) {
      box.innerHTML = `<div class="mt-warn">${esc(T("matchTest.error", { error: result.error || "" }))}</div>`;
      return;
    }
    const summary = result.summary || {};
    let html = "";
    // 无会话定时模拟的固定说明，外加全局开关状态。这段文字很长，用整块
    // 而不是 chip，否则会被单行省略号截掉。
    html += `<div class="mt-note">${esc(T("matchTest.notes"))}</div>`;
    if (result.notes && result.notes.global_enabled === false) {
      html += `<div class="mt-warn">${esc(T("matchTest.globalDisabled"))}</div>`;
    }
    html += mtChips(summary);

    // 非法正则是「非阻塞警告」：坏正则会回退为字面量匹配，条目可能仍然生效，
    // 所以不能用未生效原因表达，单独列在最上面。
    if ((result.warnings || []).length) {
      html += `<div class="mt-sec"><b>${esc(T("matchTest.warnings"))}</b> ${result.warnings.length}</div>`;
      html += `<div class="mt-list">${result.warnings.map((item) =>
        `<div class="mt-item"><div class="mt-item-top">`
        + `<span class="mt-item-title">${esc(item.title)}</span>`
        + `<span class="mt-item-book">${esc(item.book || "")}</span>`
        + `<span class="mt-item-meta">${esc(T("matchTest.invalidRegex", { keyword: item.keyword, error: item.error }))}</span>`
        + `</div></div>`).join("")}</div>`;
    }

    if ((result.skipped_books || []).length) {
      html += `<div class="mt-sec"><b>${esc(T("matchTest.skippedBooks"))}</b></div><div class="mt-list">`;
      for (const book of result.skipped_books) {
        html += `<div class="mt-item"><div class="mt-item-top">`
          + `<span class="mt-item-title">${esc(book.name || book.id)}</span>`
          + `<span class="mt-item-meta">${esc(T(`matchTest.skipped.${book.reason}`))}</span></div></div>`;
      }
      html += "</div>";
    }

    html += `<div class="mt-sec"><b>${esc(T("matchTest.activated"))}</b> ${(result.activated || []).length}</div>`;
    if ((result.activated || []).length) {
      html += `<div class="mt-list">${result.activated.map((item) => mtItemHtml(item, "activated")).join("")}</div>`;
    } else {
      html += `<div class="mt-empty">${esc(T("matchTest.activatedEmpty"))}</div>`;
    }

    if ((result.render_skipped || []).length) {
      html += `<div class="mt-sec"><b>${esc(T("matchTest.renderSkipped"))}</b> ${result.render_skipped.length}</div>`;
      html += `<div class="mt-list">${result.render_skipped.map((item) =>
        `<div class="mt-item"><div class="mt-item-top">`
        + `<span class="mt-item-title">${esc(item.title)}</span>`
        + `<span class="mt-item-book">${esc(item.book || "")}</span>`
        + `<span class="mt-item-meta">${esc(T(`matchTest.render.${item.reason}`))}</span></div></div>`).join("")}</div>`;
    }

    const counts = result.blocked_summary || {};
    const reasons = MT_MISS_REASONS.filter((reason) => counts[reason]);
    html += `<div class="mt-sec"><b>${esc(T("matchTest.blocked"))}</b> ${summary.blocked_count || 0}</div>`;
    if (reasons.length) {
      // 明细按需渲染：展开才创建 DOM，1900 条未命中不会一次性铺开。
      html += `<div class="mt-reasons">${reasons.map((reason) =>
        `<details class="mt-reason" data-mt-reason="${reason}">`
        + `<summary><span>${esc(mtReasonLabel(reason))}</span><i class="mt-count">${counts[reason]}</i></summary>`
        + `<div data-mt-reason-body></div></details>`).join("")}</div>`;
    } else {
      html += `<div class="mt-empty">${esc(T("matchTest.blockedEmpty"))}</div>`;
    }

    const block = result.simulated_block || {};
    html += `<div class="mt-sec"><b>${esc(T("matchTest.simulatedBlock"))}</b> ${block.lines || 0} · ${block.chars || 0}</div>`;
    if (block.would_inject) {
      html += `<div class="mt-block-head"><button class="btn tiny" data-mt-copy>${esc(T("matchTest.copyBlock"))}</button></div>`
        + `<div class="mt-block">${esc(block.text)}</div>`;
    } else {
      html += `<div class="mt-empty">${esc(T("matchTest.activatedEmpty"))}</div>`;
    }
    box.innerHTML = html;
  }

  function renderMatchTest() {
    renderMatchTestControls();
    renderMtResult();
  }

  async function openMatchTest() {
    const seq = ++matchTestOpenSeq;
    matchTest.open = true;
    // 打开那一刻快照「当前世界书」，之后运行期间外部切书不影响测试目标。
    matchTest.currentBookId = state.activeBookId;
    if (matchTest.scopeMode === "current" && !matchTest.currentBookId) {
      matchTest.scopeMode = "all";
    }
    // 「模拟人格」下拉的选项来自 state.personas；每次打开都重拉一次，
    // 否则 Dashboard 里新建的人格不会出现在这里。
    await refreshPersonas();
    // 拉取期间面板可能已被关掉（或又被打开了一次）：此时不能再把遮罩加上去，
    // 否则用户点了关闭反而看到面板自己弹回来（P1-6）。
    if (seq !== matchTestOpenSeq || !matchTest.open) return;
    $("#testMask").classList.add("open");
    $("#mtText").value = matchTest.text;
    $("#mtSearch").value = matchTest.query;
    // 宏输入框同样要回填：面板重开时 DOM 是新的，不回填就会显示空、
    // 而 state 里还留着上次的值 —— 请求体与界面不一致。
    const macroUserBox = $("#mtMacroUser");
    if (macroUserBox) macroUserBox.value = matchTest.macroUser;
    const macroCharBox = $("#mtMacroChar");
    if (macroCharBox) macroCharBox.value = matchTest.macroChar;
    // DOM 必须与面板状态同步，否则重新打开时复选框显示与请求体不一致。
    const seedBox = $("#mtSeedFixed");
    if (seedBox) seedBox.checked = matchTest.seedFixed;
    renderMatchTest();
    $("#mtText").focus();
  }

  function closeMatchTest() {
    // 只作废在途响应，不宣称已取消后端线程（它可能仍在跑完）。
    matchTestRequestSeq += 1;
    matchTest.open = false;
    matchTest.running = false;
    matchTest.result = null;
    $("#testMask").classList.remove("open");
  }

  async function runMatchTest() {
    if (mtRunBlocked()) return;
    const requestId = ++matchTestRequestSeq;
    matchTest.running = true;
    matchTest.result = null;
    renderMatchTest();
    const payload = {
      text: matchTest.text,
      book_ids: [...new Set(mtBookIdsInScope())],
      include_disabled_books: matchTest.includeDisabled,
      overrides: { ...matchTest.overrides },
      // 宏取值永远显式传：后端拿不到就保留 ``{{user}}`` / ``{{char}}`` 原样。
      macro_user: matchTest.macroUser,
      macro_char: matchTest.macroChar,
      seed: matchTest.seedFixed ? MT_SEED : null,
      blocked_limit: MT_BLOCKED_LIMIT
    };
    try {
      const result = await bridge.apiPost("test", payload);
      if (requestId !== matchTestRequestSeq || !matchTest.open) return;
      matchTest.result = result;
      // 匹配测试遇到损坏书只会在 skipped_books 里标 "damaged"，接口本身是
      // 200。不刷新横幅的话，用户关掉面板回到书库看不到任何提示（P2-15c）。
      if ((result.skipped_books || []).some((item) => item && item.reason === "damaged")) {
        refreshDamaged();
      }
    } catch (err) {
      // 统一处理 409 DAMAGED_FILE：刷新书库顶部警告条（P2-15c）。
      handleApiError(err);
      if (requestId !== matchTestRequestSeq || !matchTest.open) return;
      matchTest.result = { ok: false, error: String((err && err.message) || err) };
    } finally {
      if (requestId === matchTestRequestSeq) {
        matchTest.running = false;
        renderMatchTest();
      }
    }
  }

  $("#testBtn").onclick = openMatchTest;
  $("#testClose").onclick = closeMatchTest;
  $("#mtRun").onclick = runMatchTest;
  $("#testMask").addEventListener("click", (e) => {
    if (e.target === $("#testMask")) closeMatchTest();
  });
  $("#mtText").addEventListener("input", (e) => {
    matchTest.text = e.target.value;
    const run = $("#mtRun");
    if (run) run.disabled = mtRunBlocked();
  });
  $("#mtSearch").addEventListener("input", (e) => {
    matchTest.query = e.target.value;
    renderMtTree();
  });
  $("#mtIncludeDisabled").addEventListener("change", (e) => {
    matchTest.includeDisabled = !!e.target.checked;
    if (matchTest.scopeMode === "books") renderMtTree();
    renderMatchTestControls();
  });
  // 模拟人格：改完必须重算整个控制区 —— 运行按钮禁用态、已选计数、
  // 书本树的可见性都依赖它。只改 matchTest.simPersona 会留下假状态
  // （按钮仍可点、计数还是旧值、树里还有不匹配的书）。
  $("#mtSimPersona").addEventListener("change", (e) => {
    matchTest.simPersona = e.target.value || null;
    renderMatchTestControls();
  });
  // 「固定随机种子」必须与请求体联动：取消勾选时发送 seed: null，
  // 由后端用请求私有随机源产生不可复现结果。少了这个绑定，复选框只是
  // 改 DOM，请求永远带 1234，界面文案就是假的。
  $("#mtSeedFixed").addEventListener("change", (e) => {
    matchTest.seedFixed = !!e.target.checked;
  });
  // 宏取值：直接写回 state，请求体在 runMatchTest() 里现读（不做防抖，
  // 因为它们不触发任何重渲染）。
  for (const [id, field] of [["mtMacroUser", "macroUser"], ["mtMacroChar", "macroChar"]]) {
    const box = $(`#${id}`);
    if (box) box.addEventListener("input", (e) => { matchTest[field] = e.target.value; });
  }
  for (const radio of document.querySelectorAll('input[name="mtScope"]')) {
    radio.addEventListener("change", (e) => {
      if (!e.target.checked) return;
      matchTest.scopeMode = e.target.value;
      if (e.target.value === "current") matchTest.currentBookId = state.activeBookId;
      renderMatchTestControls();
    });
  }
  $("#mtTree").addEventListener("change", (e) => {
    const bookId = e.target.dataset.mtBook;
    const groupId = e.target.dataset.mtGroup;
    if (bookId) {
      if (e.target.checked) matchTest.bookIds.add(bookId);
      else matchTest.bookIds.delete(bookId);
    } else if (groupId) {
      // 只动当前人格下可见的成员：否则勾一下分组就会把树里根本没显示的
      // 书塞进 bookIds，请求范围与界面不一致（P1-3）。
      for (const book of mtGroupMembers(groupId)) {
        if (e.target.checked) matchTest.bookIds.add(book.id);
        else matchTest.bookIds.delete(book.id);
      }
    } else {
      return;
    }
    renderMtTree();
    renderMatchTestControls();
  });
  $("#mtOverrides").addEventListener("change", (e) => {
    const followKey = e.target.dataset.mtFollow;
    const valueKey = e.target.dataset.mtValue;
    if (followKey) {
      if (e.target.checked) delete matchTest.overrides[followKey];
      else {
        // 取消「跟随」时以当前设置为起点，避免出现空值。
        // 必须用 mtOverrideSeed：settings 还没加载 / 缺键时写入 undefined 会被
        // JSON.stringify 丢掉，请求体里少这个键就按后端默认值跑，界面与实际
        // 不一致（P1-13）。
        const spec = MT_OVERRIDES.find((item) => item.key === followKey);
        if (spec) matchTest.overrides[followKey] = mtOverrideSeed(spec);
      }
      renderMtOverrides();
    } else if (valueKey) {
      const spec = MT_OVERRIDES.find((item) => item.key === valueKey);
      if (!spec) return;
      if (spec.type === "number") {
        const raw = e.target.value.trim();
        // 正在输入（清空 / 只敲了负号）时不要改内部值：否则用户想输 3 却被
        // 静默设成 0，而 max_recursion_steps 的 0 是「不限递归 21 轮」。
        //
        // 但 change 在**失焦**时也会触发，用户清空后直接点别处时框会停在
        // 空白、内部却仍是上一次的有效值 —— 看上去像「覆盖项被清掉了」。
        // 所以把当前生效值回显回去，取值链与 renderMtOverrides() 完全一致：
        //   override → 当前设置（mtOverrideSeed）→ fallback
        if (raw === "" || raw === "-" || raw === "+") {
          const shown = matchTest.overrides[valueKey] ?? mtOverrideSeed(spec);
          e.target.value = String(
            Number.isFinite(Number(shown)) ? Number(shown) : spec.fallback,
          );
          return;
        }
        const parsed = Number(raw);
        const min = spec.min ?? 0;
        const max = spec.max ?? Infinity;
        // 越下界回退 fallback（而不是夹到 min）：与 storage._normalize_settings()
        // 「负数回退默认值」同口径，保证面板模拟的就是真实行为。
        const normalized = !Number.isFinite(parsed) || parsed < min
          ? spec.fallback
          : Math.min(max, Math.trunc(parsed));
        matchTest.overrides[valueKey] = normalized;
        e.target.value = String(normalized);
      }
      else if (spec.type === "bool") matchTest.overrides[valueKey] = e.target.value === "1";
      else matchTest.overrides[valueKey] = e.target.value;
    }
  });
  $("#mtResult").addEventListener("click", (e) => {
    const expand = e.target.closest("[data-mt-expand]");
    if (expand) {
      const content = expand.previousElementSibling;
      if (content) {
        const opened = content.classList.toggle("open");
        expand.textContent = opened ? T("matchTest.showLess") : T("matchTest.showMore");
      }
      return;
    }
    if (e.target.closest("[data-mt-copy]")) {
      const block = $("#mtResult .mt-block");
      if (!block) return;
      const text = block.textContent || "";
      const done = () => toast(T("matchTest.copied"));
      // 失败时不能用成功文案：用户会以为剪贴板里已有完整注入块，
      // 而这个块正是用来逐字核对真实注入的。
      const failed = (err) => toast(T("matchTest.copyFailed", {
        error: String((err && err.message) || err || T("common.unknown"))
      }));
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done, failed);
      } else {
        // 走同一条失败路径：此前这里硬编码英文 "clipboard unavailable"，
        // 中文界面会突然冒出一句英文（P2-15f）。
        failed(new Error(T("matchTest.clipboardUnavailable")));
      }
    }
  });
  $("#mtResult").addEventListener("toggle", (e) => {
    const details = e.target.closest("[data-mt-reason]");
    if (!details || !details.open || !matchTest.result) return;
    const body = details.querySelector("[data-mt-reason-body]");
    if (!body || body.dataset.rendered === "1") return;
    const reason = details.dataset.mtReason;
    const items = (matchTest.result.blocked || []).filter((item) => item.reason === reason);
    body.dataset.rendered = "1";
    body.innerHTML = `<div class="mt-list">${items.map((item) => mtItemHtml(item, "blocked")).join("")}</div>`
      + (matchTest.result.blocked_truncated && matchTest.result.blocked_truncated[reason]
        ? `<div class="mt-empty">${esc(T("matchTest.blockedTruncated", { count: MT_BLOCKED_LIMIT }))}</div>` : "");
  }, true);

  /* ---------------- boot ---------------- */

  async function waitBridge() {
    for (let i = 0; i < 100 && !bridge; i++) {
      await new Promise((resolve) => setTimeout(resolve, 40));
      bridge = window.AstrBotPluginView;
    }
    if (!bridge) throw new Error(T("error.bridgeMissing"));
  }
  // 语言与明暗一律跟随宿主。
  // bridge-sdk 是普通脚本、app.js 是 defer 脚本，前者先执行且在末尾同步调用
  // __setInitialContext()，所以这里读 getContext() 就已经有值——不需要等
  // ready()，也就没有任何超时兜底需要。
  function readHostContext() {
    try {
      const ctx = bridge && typeof bridge.getContext === "function" ? bridge.getContext() : null;
      if (ctx && typeof ctx === "object") applyHostContext(ctx);
    } catch (_) { /* optional */ }
  }
  // 订阅宿主的语言 / 明暗变化。onContext(handler) 注册时若已有 context 会立刻
  // 回调一次，之后宿主切换语言或亮暗时再次回调，所以它同时承担首屏与后续更新。
  function subscribeHostContext() {
    if (!bridge || typeof bridge.onContext !== "function") return;
    try {
      bridge.onContext((ctx) => applyHostContext(ctx));
    } catch (_) { /* optional */ }
  }

  // 若当前打开的书藏在折叠的分组里，就把它所在的分组展开。
  //
  // 为什么让折叠让位：不展开的话书库会显示「0 个高亮」，用户完全看不出自己
  // 现在在哪本书上 —— 状态（标题、条目表）全对，但左侧定位不到，这是 bug 级
  // 的体验断裂。VS Code 的 "Reveal in Explorer" 同样会自动展开路径。
  //
  // **展开之后就写回文件（单集合 = 所见即所存）。**
  // 早期版本试过「只展开内存、不写回」，想保住用户的折叠设置 —— 但结果是
  // 界面显示展开、文件里记着折叠，于是：折叠 A → 刷新（看到 A 展开）→ 切一本书
  // → 刷新（A 莫名收起来了）。用户无法用任何心智模型解释，也违反「同样数据
  // 两次刷新结果相同」。丢掉一次折叠只是可见、可重做的小损失；状态跳变不可理解。
  function revealActiveBookGroup() {
    const book = state.activeBookId
      ? state.books.find((b) => b.id === state.activeBookId)
      : null;
    const groupId = book && book.group_id;
    if (groupId && state.collapsedGroups.has(groupId)) {
      state.collapsedGroups.delete(groupId);
      scheduleUiStateSave();
      return true;
    }
    return false;
  }

  async function boot() {
    await waitBridge();
    readHostContext();
    subscribeHostContext();
    // context 缺失（旧版宿主）时用默认值上色；applyStaticI18n 内部会重绘状态指示
    document.documentElement.dataset.theme = state.theme;
    applyStaticI18n();
    await refreshAll();
    // 恢复上次打开的书。列表里已经没有它就**直接忽略**，落到下面的
    // 「选第一本」—— 那本书可能被删了、数据目录换过，或者上次记录来自
    // 另一个部署。这正是「没了就恢复原逻辑」的要求。
    const rememberedBookId = state.pendingActiveBookId;
    state.pendingActiveBookId = null;
    if (rememberedBookId && state.books.some((b) => b.id === rememberedBookId)) {
      state.activeBookId = rememberedBookId;
      await reloadBook();
    }
    if (!state.activeBookId && state.books.length) {
      const first = state.books.slice().sort((a, b) => (a.order || 0) - (b.order || 0))[0];
      state.activeBookId = first.id;
      await reloadBook();
    }
    // 放在两处 reloadBook() 之后：`state.books` 已在 refreshAll() 里就绪，
    // 此时才知道当前书属于哪个分组。**故意不 return 任何保存动作** ——
    // 见 revealActiveBookGroup() 的注释。
    revealActiveBookGroup();
    updateFilterUI(); syncLibMultiBtn(); renderLibrary(); renderEntries(); renderLibFoot();
    setupAutoPaging();
  }
  function setupAutoPaging() {
    if (state.pageSizeMode === "auto") state.pageSize = computeEntriesPageSize();
    if (typeof ResizeObserver === "undefined") return;
    let timer = null;
    const ro = new ResizeObserver(() => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        const before = state.pageSize;
        if (state.pageSizeMode === "auto") state.pageSize = computeEntriesPageSize();
        if (state.pageSize !== before) {
          const total = Math.max(1, Math.ceil(filteredEntries().length / state.pageSize));
          state.page = Math.min(state.page, total);
          renderEntries();
        }
        renderLibrary();
      }, 120);
    });
    ro.observe($("#tbody"));
    ro.observe($("#libTree"));
  }
  boot().catch((err) => {
    // 启动阶段的失败前缀也要走 i18n：此时 applyStaticI18n() 可能还没跑过，
    // 但 T() 只依赖 state.lang，而 state.lang 已在模块初始化时按宿主设好（S-4）。
    // 用语义变量而不是硬编码色值：`--danger` 已在 style.css 里定义，暗色主题
    // 下会自动换成对比度合适的红，写死 #b3261e 在暗色下几乎看不清（L-10）。
    document.body.innerHTML = `<div style="padding:24px;font-size:13px;color:var(--danger)">${esc(T("toast.loadFailed", { error: String(err.message || err) }))}</div>`;
  });
})();
