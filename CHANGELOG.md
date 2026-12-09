# Changelog

## 0.6.3 — 2026-12-09

版本号提升到 0.6.3，无功能变更。

## 0.6.2 — 2026-12-08

### 修复：同书重复 UID 导致向量索引冲突

同一本书里出现重复 UID（第三方导出、或手工/外部工具直接写 `books/*.json`
而未经导入流程）时，向量缓存以 UID 为键，会出现三个问题：

- **向量静默丢失**：两条同 UID 条目建索引时**后者覆盖前者**，前者永远进不了索引，
  且内容一变 hash 就抖，导致它**每次构建都重算、仍然只存一份**。
- **假阳性激活**：召回时 `vector_hits[(书, uid)]` 被两条同 UID 条目共享，
  与查询毫无关系的那条也会被向量命中激活，白白占用上下文预算。
- **保存后缓存被误删**：保存世界书时的孤儿清理把 `7#2` 当成已删除条目清掉。

现在缓存键改为按**全书条目统一编号**（规则与导入期去重完全一致）：首次出现保持
原 UID，重复时追加 `#2` / `#3`。因此**正常书的已有缓存 100% 复用、零重算**，
只有真正重复的条目才会分到后缀键。建索引 / 状态条统计 / Hook 召回 / 匹配器查表 /
保存后清理五处共用同一套规则。

向量键在 `apply_timed_effects()` 里**计算一次并随条目下发**，两条路径（规范化缓存
快路径 / 逐条深拷贝回退路径）与建索引侧拿到的永远是同一个字符串 —— 避免「外层
`data` 键被剥掉」或「无 UID 条目被兜底成 `uid: 0`」造成的两侧键错位。

### 文档

- `README.md` 补充三处说明：向量命中在包含组评分中统一记基线 `1` 分（不把余弦
  小数混入关键词计数）；时间宏默认用**宿主机本地时区**，海外部署请显式写
  `{{time::UTC+8}}`；`{{char}}` 映射到当前会话绑定的 AstrBot 人格名。

### 测试

- 新增 `tests/test_audit_v0_6_2_duplicate_uid.py`（18 项）。
- 全量：**2154 passed / 787 subtests**（0.6.1 基线 2136 / 787，零回归）。

## 0.6.1 — 2026-12-02

### 行为扩展：`expand_basic_macros` 现在展开 16 个宏

开关名与默认值不变（仍为 `expand_basic_macros`，默认关闭），但打开后**注入正文**里
能改写的内容从 2 个宏扩到 16 个。若某本书正文里含有 `{{random::…}}` 这类**字面量**
（教程、正则示例），开启后注入结果会与 0.6.0 不同 —— 这是预期行为，值得提前知道。

**关键词匹配侧不变**：仍只展开 `{{user}}` / `{{char}}`。把随机 / 骰子宏引入关键词
匹配会让「同一句话的匹配结果随机」，因此刻意不支持。

| 分类 | 宏 |
| --- | --- |
| 身份 | `{{user}}`、`{{char}}` |
| 注释与排版 | `{{// 注释}}`、`{{trim}}`、`{{newline}}`、`{{space}}`、`{{noop}}` |
| 时间与日期 | `{{time}}`（含 `{{time::UTC+8}}`）、`{{date}}`、`{{weekday}}`、`{{isotime}}`、`{{isodate}}`、`{{datetimeformat::…}}` |
| 随机与骰子 | `{{random}}`、`{{pick}}`、`{{roll}}` |

- **注入安全**：`{{user}}` / `{{char}}` 永远在最后一步单次替换且不回扫，昵称写成
  `{{roll::100d100}}` 不会被当成宏执行；`{{// 注释}}` 整段丢弃，不把残渣漏给模型。
- **`{{roll}}` 扩展语法**（`kh` / `kl` / `dh` / `dl` / `adv` / `dis` / `!`）是本插件
  扩展，不是酒馆原生语法；修饰符互斥，非法表达式原样保留宏，且各项均有硬上限。
- **`{{datetimeformat}}`** 用确定性查表实现，不受 Windows `strftime` 与系统 locale
  影响；`{{time::UTC±N}}` 超出 ±14 小时视为非法。
- 变量宏（`{{getvar}}` 等）与角色卡宏（`{{description}}` 等）始终原样保留。
- 匹配测试面板新增 `{{user}}` / `{{char}}` 取值输入框（留空则原样保留）；面板里
  `{{pick}}` 的种子恒为 `book:uid:0`，跨轮变化请在真实会话里观察。
- 不新增配置项：仍为 28 项。

### 修复

- **Unicode 数字会让整轮注入归零**：`{{roll::²}}` / `{{newline::²}}` / `{{space::³}}`
  抛未捕获 `ValueError`，被 Hook 兜底成「已跳过本轮注入」，同一轮的**所有**条目因此
  都失效。数字参数改为只认 ASCII 十进制。**行为变更**：全角数字（`{{newline::１}}`）
  不再被宽松解析，而是视为非法、宏原样保留。
- **超长数字串**：`{{newline::` + 5000 位数字 `}}` 在 Python 3.11+ 抛
  `ValueError: Exceeds the limit (4300 digits)`。改为先去前导零、按长度判定。
- **孤立未闭合 `{{` 会中断整段扫描**：正文里写一句「模板以 `{{` 开头」曾让其后的
  注释、时间宏与 `{{trim}}` 全部失效，且作者注释原样进入 prompt。现在跳过该 `{{`
  继续扫描。
- **UTC 偏移分钟数不校验**：`{{time::UTC+5:99}}` 与 `{{time::UTC+5.999}}` 曾被静默
  进位成 `UTC+6:39` / `UTC+6:00`，输出一个用户根本没写的时刻。分钟 ≥ 60 现在视为非法。
- **`{{random}}` 旧逗号语法嵌套双冒号宏时不抽签**：`{{random:{{roll::1d6}},固定}}`
  曾恒定输出 `1,固定`。
- **带前导空格的宏名不生效**：`{{ time }}` / `{{ roll::1d6 }}` 现在与 `{{trim}}`
  一样容忍前导空白。
- **设置说明的排版噪音**：「展开宏」说明开头的空行与文案里裸露的 `**` 已去掉
  （说明行走纯文本渲染，不解析 Markdown）。
- **向量缓存可能误删临时损坏书**：书文件只是一时读不出来（JSON 语法错）时，其
  向量缓存曾被当成「已删除」清掉，修好书后被迫整本重算。现在磁盘上仍存在的书
  文件也算存活。
- **设置弹窗切换时的构建状态竞态**：旧弹窗迟到的构建回调会覆盖新弹窗的运行态，
  表现为构建按钮可点、点了却返回 409。打开新弹窗时会统一复位。
- **README 与实现对齐**：条目表列名、28 项配置的双向同步范围、数据目录补 `vectors/`。

### 测试

- 新增 `tests/test_macros_v0_6_1.py`、`tests/test_audit_v0_6_1_macro_input_safety.py`
  与 `tests/test_audit_v0_6_1_r13_fixes.py`。
- 全量：**2136 passed / 787 subtests**（0.6.0 基线 2029 / 755，零回归）。

## 0.6.0 — 2026-12-01

### 向量召回改为「按词条 `vectorized` 精准生效」

**语义变更（与 SillyTavern 对齐）**：`vector_enabled` 打开后，**只对**在词条
编辑器里勾选了「向量化标记」（`vectorized: true`）、且未禁用、非常驻
（`constant`）的词条建索引与召回。不再默认全库向量化。

- **零合格条目时 Hook 零请求**：在调用远端 Embedding API **之前**先统计本轮
  是否有合格词条；一条都没有就直接返回，省掉必然无用的网络请求与延迟。
- **`vectorized` 升为 `live` 字段**（`core/field_spec.py`）：词条编辑器里的那个
  开关现在真正生效，UI 上不再显示「不生效」徽章。
- **状态条口径对齐**：`已缓存 / 待索引` 只统计合格词条；为 0 时明确提示
  「请在词条编辑器里打开『向量化标记』」，而不是只显示一个 `0 / 0`。
- 取消勾选后重新构建会自动剔除该条目的旧向量。
- 资格判定收敛到**单一函数** `_is_entry_vector_eligible()`，建索引 / 状态统计 /
  Hook 召回三处共用，杜绝口径漂移。

### 新增：编辑词条后自动增量同步向量索引

以前勾选「向量化标记」后必须手动去设置页点「构建 / 更新向量索引」，忘了点就
等于该词条永远不参与语义召回。现在保存相关操作后会自动在后台补算。

- **7 个写接口挂上触发点**：`entry/save`、`entries/bulk`、`book/copy`、
  `import`、`book/toggle`、`books/toggle`，以及 `settings/save`（仅在「刚打开
  总开关」或「换了嵌入服务商」这两个状态转换时全库补算）——只对「被打开」的书
  补算。删除类接口刻意不挂：`core/storage.py` 已经同步清掉了对应向量缓存。
- **三层零开销前置门控**，任意一层不满足都立刻返回，不读书、不发请求：
  1. `vector_enabled` 为假；
  2. 找不到可用的嵌入服务商；
  3. 目标书既没有合格词条（未禁用 + 非常驻 + 勾了 `vectorized`），
     也没有旧缓存需要清理。
  第 3 条的「旧缓存」是必要的：用户刚取消某本书最后一条 `vectorized` 时合格
  词条数为 0，但磁盘上还留着上次的向量，必须让它进队列才能被 `prune_book`
  清掉。为避免每次保存都去 `json.loads` 整个缓存文件（含全部 base64 向量），
  这个判断写成短路表达式：有合格词条的常见路径一次都不碰它。
- **复用 `_run_vector_build()` 单飞机制**：已有构建在跑（无论手动还是自动）时
  不另起任务，只把 `book_id` 记进 `_vector_auto_pending`；当前任务**正常结束**
  后若有待办就补跑一次（合并连续编辑）。`CancelledError`（插件重载）时不补跑
  ——那个实例即将被丢弃。共用 `_vector_build_task`，所以 `terminate()` 能取消、
  设置页也能看到进度。
- **不打断用户操作**：调度过程中的任何异常只写 debug 日志，绝不把「保存成功」
  变成 500。词条文件的读写路径完全不变。

### 修复（r8 复审：向量召回在真实 Hook 路径下从未生效）

**P0 致命**

- **`_collect_vector_hits()` 读了已被剔除的 `"data"` 键**（`main.py`）：
  `apply_timed_effects()` 构造运行时条目时明确剔除了 `"data"`，归一化后的
  数据只存在于 `"_runtime_data"`。真实 Hook 路径传进来的正是它的输出，于是
  `item.get("data")` 恒为 `{}` → 资格判定恒假 → 本函数恒早退返回 `None` ——
  **线上向量召回 100% 静默失效，从未真正生效过**。
  现在优先读 `"_runtime_data"`，回退 `"data"` 兼容未经 `apply_timed_effects`
  的调用方（单测、匹配测试面板）。附带好处：`_runtime_data` 已应用过
  delay / cooldown / sticky 的禁用标记，被定时器禁掉的条目天然不进召回池。
  既有单测全部直接传原始 `book` 而绕过了这一层，所以一直是绿的 —— 本次补了
  真正走 `apply_timed_effects` → `_collect_vector_hits` 的端到端回归测试。

**P2**

- **取消书内最后一条 `vectorized` 后残留空缓存文件**（`main.py`）：`same_model`
  仍为真时 `dim = dim_guess`（非 0），旧实现只判 `if not dim` 就跳过 `prune_book`，
  反倒写出 `entries: {}` 的空文件并保留旧 `dim`。状态条此后显示「维度 4096 /
  0 条」的幽灵记录。改为 `if not dim or not kept`。
- **`/vector/status` 全局汇总未排除禁用书**（`main.py`）：建索引时跳过禁用书，
  但汇总把它们的合格条目算进 `total`，状态条永久显示一个建成不了的数字
  （如 `10 / 60`）。现在只在显式 `book_id` 查询时才返回禁用书。
- **Esc / 点遮罩关窗绕过 `stopVectorPolling()`**（`views/worldinfo/app.js`）：
  三条关窗路径只有右上角 X 会停轮询，另两条直接 `classList.remove("open")`。
  后果是 `state.vectorBuilding` 停在 `true` —— 重开设置页后构建按钮渲染为可点
  （`busy` 取服务端 `build.running`），点击却被本地标志永久吞掉，只能刷新页面
  才好。新增模块层 `closeModalMask()` 作为唯一出口：移除 `.open` + 停轮询 +
  递增 `modalOpenSeq`。递增令牌同时解决了「关窗后在途的 `Promise.all` /
  `POST vector/build` 回调继续写隐藏 DOM 并重启轮询」的问题。
- **`vector_enabled` 说明与自动同步行为矛盾**（`_conf_schema.json` /
  `i18n.js` 中英）：三处仍写「开启前必须先在设置页点构建」。已同步为
  「WebUI 内开启 / 切换服务商 / 编辑合格词条会自动后台增量同步，按钮用于手动
  预建或强制刷新」。
- **`README.md` 向量章节**：项数 3 → 4；补「逐条 `vectorized` 生效」与「自动
  后台增量同步」两段核心规则；把误留在本节的「已知限制」两条移回 `## 已知限制`。

**P3**

- 补扫排除局部 `scanDepth` 改用 `_safe_int(.., -1) >= 0`，与
  `_effective_scan_depth()` 同口径 —— 旧写裸 `is not None` 会把 `""` / `-1` /
  `"abc"` 这类脏值误当成「已按局部深度精确扫过」而跳过补扫（`core/matcher.py`）。
- `delay == 0` 且 `message_count` 为负时快慢路径结论相反（`core/runtime.py`）：
  慢路径补上 `delay and` 前置，与 `_fill_from_cache` 的
  `record.delay and message_count < record.delay` 对齐。
- UID 提取先判 `None` 再转串（`main.py` 两处）：`str(x or "")` 会吞掉整数
  `0`，而数组型世界书首项下标正是 `"0"`，那条条目永远进不了召回池。
  抽出 `_coerce_uid()` 统一处理。
- `prune_stale_entries()` 删空全部条目时改调 `prune_book()`，不再写空文件
  （`core/vector.py`）。
- `VectorStore.status()` 的 `int()` 解析包进 `try/except (TypeError, ValueError)`
  （`core/vector.py`）：`dim` / `built_at` 被写成 `"abc"` 或列表时，裸 `int()`
  会让每秒一次的轮询变成 500。
- `TAVERN_FALLBACK` 移除已升 `live` 的 `vectorized`（`app.js`），不再显示
  「刚勾了向量化，界面却说它不生效」的自相矛盾徽章。
- `CHANGELOG.md` 触发点计数 6 → 7（补上 `settings/save`）。

### 阈值与超时校准（基于修复后的真实 Hook 路径实测）

P0 修好之前，向量召回在线上从未真正运行过，所以此前所有「召回质量」的数字都不
作数。修复后用真实书库（9 本 / 3555 条，索引池 64 条）+ 真实 `Qwen3-Embedding-8B`
重跑，据此调整了两个默认值：

- **`vector_threshold` 0.45 → 0.40**（`core/vector.py`）：0.45 会挡掉真正正确的
  条目 —— 问「有没有东西能把声音和过去发生的事保存下来」时，`残响`（0.4442）与
  `回音`（0.4405）正是语义答案却都判为不够格。实测无关查询的噪声地板是 **0.3593**、
  相关条目在 0.40 档的最低有效分是 **0.4028**，0.40 落在窗口正中。下调后 6 条
  相关查询全部命中，4 条无关查询（QCD 物理、家常菜、排序算法、股票财务）仍全部 0 命中。
  另需注意 0.45 的余量会被索引池构成吃掉：换小一些的池重跑时，同一查询最高分
  曾掉到 0.4448（0.45 下直接零命中）。
- **`VECTOR_HOOK_TIMEOUT` 4.0s → 6.0s**（`main.py`）：热态中位 0.84s、最快 0.29s，
  正常路径远用不满；但冷启动含 TLS 握手时连续 4 次测得 2.61s → 3.38s → 1.04s →
  0.30s，4.0s 预算在抖动峰值下只差 0.6s，且实测中**确实出现过一次静默降级**
  （同一查询在 4s 下返回 0 命中、在 60s 下最高分 0.5371，手工复算确认评分逻辑
  本身无误）。调整后重跑，10 条查询中有 2 条耗时 3.68s / 4.48s —— 旧的 4.0s
  预算会让后一条直接降级。
- **消除阈值的双份定义**（`core/storage.py`）：`DEFAULT_SETTINGS["vector_threshold"]`
  原先另写了一份字面量 `0.45`，与 `core/vector.py` 的 `DEFAULT_SIMILARITY_THRESHOLD`
  各成一源 —— 只改一处会得到「界面文案与生效值不一致」，而单测因为只断言其中
  一份而保持绿色。现在改为直接引用该常量，并补了结构断言锁住同源关系。

### 修复（r8 复审残余 P3）

- **构建期间条目失去资格仍被写回缓存**（`main.py::_build_vector_index`）：构建用
  快照跑几十秒到几分钟，期间用户可能取消 `vectorized` 或改成禁用 / 常驻。原先落盘
  前只检查了书文件是否存在，`kept` 里那批**已不合格**的向量会被原样写回 ——
  白占磁盘（4096 维 ≈ 21.8 KB/条），`status()` 也会读到旧 `dim`。现在落盘前用
  `_vector_eligible_uids(book_id)` 收窄；期间被清空则直接 `prune_book`。
  （召回与 `indexed` 计数本来就被求交逻辑挡住了，所以此前危害仅限磁盘与状态条。）
- **UID 抽取口径还有两处漏网**（`main.py::_build_vector_index`、`core/storage.py::_prune_stale_vectors`）：
  `str(item.get("uid", data.get("uid", "")))` 在 `uid` 键存在但值为 `null` 时
  **不会**回退到 default，`str(None)` 得到字面量 `"None"` 并被当成真 UID ——
  白算一次 embedding、在缓存里留下永远匹配不上的 `"None"` 记录。两处均改用
  `_coerce_uid` / `_uid_str`（`_test_entry_titles` 一处同类写法也一并修正）。
  另补 `UidCoercionParityTests` 锁住这两个 helper 的语义一致，并禁止旧写法回潮。
- **构建回调的 `catch` 分支缺存活守卫**（`views/worldinfo/app.js`）：成功分支早已
  有 `panelAlive()` 守卫，失败分支却在无条件写 `state.vectorBuilding = false`。
  极端时序下（点构建后 1 秒内关窗 + 重开 + 该请求恰好失败）会盖掉新弹窗的运行态，
  表现为按钮显示可点、点击却拿 409。现在 `catch` 同样先判 `panelAlive()`；
  成功分支的 toast 也改为仅在面板存活时弹（否则会在已关窗后才跳出提示）。
- **`README.md` 重复的 `## 已知限制` 标题**：移回两条限制时新建了同名二级标题，
  目录锚点失效。已合并进原「已知限制」章节，并加了一条
  `test_readme_has_no_duplicate_section_headings` 防止再次发生。
- **`README.md` 把已实现的 `Max Depth` 列为「未实现」**：酒馆 Activation Settings
  里的 `Max Depth` 是 **`Min Activations` 的配套深度上限**（官方文档原话：
  「Maximum Depth to scan for when using the Min Activations setting」），
  并不是独立的全局扫描深度——它对应本插件的 `min_activations_depth_max`，
  0.5.1 就已实现。已从「未实现」清单移除，并注明对应设置。

### 修复（r8 复审：`vectorized` 被错留在「酒馆专用」折叠区）

- **`vectorized` 的 `section` 漏改**（`core/field_spec.py`）：0.6.0 把它的 `effect`
  从 `noop` 升为 `live`，`section` 却仍是 `tavern`。前端按 `section` 分组渲染，
  而 `tavern` 区顶部挂着「酒馆专用 · 可能不生效」的横幅 —— 结果是一个**真正控制
  向量索引与语义召回的核心开关**，藏在声明自己不生效的区域里。用户会以为勾了没用，
  于是永远建不出索引。现改为 `section: "live"`，并补了不变量断言
  （`tavern` 区不得出现任何 `live` 字段）。
- **`eVectorized` 与 `eAutomationId` 捆在同一行**（`views/worldinfo/app.js`）：
  `eAutomationRow` 把这两个语义完全无关的字段并排放进 `section: "tavern"`。
  现在 `eVectorized` 拆为 `live` 区的独立开关（紧跟 `eIgnoreBudget`），
  `eAutomationId` 单独留在 `tavern` 区（它是真的 noop 字段）。
  实机确认渲染顺序为 `… eDelay → eIgnoreBudget → eVectorized`，
  酒馆区字段列表以 `eAutomationId` 结尾。
- **「角色过滤器」缺少不生效说明**（`views/worldinfo/app.js` + `i18n.js`）：
  该控件让人以为能限定角色，实际本插件用**世界书级的「绑定人格」**替代条目级过滤。
  用户会白填一遍角色名。现在在控件下方加了一行说明（中英各一条
  `field.charFilterHint`），与「触发类型」的 `field.triggersHint` 同一渲染机制。
- **`vectorized` 补充生效条件说明**（`i18n.js`）：新增 `field.vectorizedHint`，
  写明「需未禁用、非常驻，且需先在设置页开启向量召回并配置嵌入服务商」，
  避免用户勾了却不知道还要开总开关。

### 界面：词条编辑器左栏改为分区卡片

纯视觉改造，不动任何控件 `id` 与事件绑定，左栏仍是 320px。

- **每个分区一张卡片**（`.ed-sec`）：基础 / 触发 / 高级·AstrBot 生效 / 酒馆专用
  各自成框，与设置页的 `.settings-card` 用同一套视觉语言（同
  `border-radius` / `--line` / `--panel-2`）。酒馆区沿用 `--warn-line` 暖色描边。
- **每条字段一格**（`.ed-item`）：字段之间 `1px` 淡分隔线，悬停整格提亮。
  关键是 `fieldHtml()` 的**整体**输出被包进 `.ed-item`，而不是只包控件 ——
  这样 `.field-hint` 与它的控件同格，分隔线落在说明**下面**；否则说明会被划到
  下一格，读起来像属于下一个字段。
- **卡片化后 `sec-title` 的旧样式需覆盖**：它原本带 `border-top` + `margin-top:18px`
  （为平铺布局设计），留在卡片里会多出一条横线。新规则 `.ed-sec > .sec-title`
  特异性相同且后定义，可正确覆盖，同时保留 `.sec-tavern` 的暖色标题。

### 日志：向量构建按「谁发起的」决定 INFO / DEBUG / 静默

自动增量同步会在每次保存词条后跑一遍，因此日志噪声与用户意图需要分开处理。
现在按**两个正交条件**决定：

| 条件 | 含义 | 处理 |
| --- | --- | --- |
| `built == 0` | 只核对了一遍 hash，零新算、零 API 请求 | **完全静默** |
| `built > 0` + `announce=False` | 保存词条 / 导入 / 复制 / 启停书触发的静默同步 | `DEBUG` |
| `built > 0` + `announce=True` | 手动点「构建」按钮，或设置页开启总开关 / 切换模型 | `INFO` |

实现上给 `_run_vector_build` 加 `announce: bool = True`（手动构建走默认值），
`_schedule_auto_vector_sync` / `_inner` 加 `announce: bool = False`
（静默同步走默认值）并逐层透传；只有 `api_settings_save` 里「开开关 / 换模型」
那个状态转换显式传 `announce=True` —— 那是用户主动执行且期待结果的配置变更。

```python
if self.logger and summary.get("built"):
    log_fn = self.logger.info if announce else self.logger.debug
    log_fn(...)
```

`DEBUG` 里仍保留 `built/reused/skipped/dim` 全部字段，需要排查复用情况时
打开 debug 日志即可。

> 若你的 AstrBot 全局日志级别就是 `DEBUG`，`DBUG` 行仍会出现在日志文件里。
> 要真正安静，需把插件配置里的「日志级别」设为 `INFO`。

### 修复（第二轮全量审核）

**P1 必修**

- **宏展开后的字面量键被二次解析为正则**（`core/matcher.py::match_keys`）：
  `macro_user` 在生产 Hook 里来自**不可信的群聊昵称**。旧实现判形态时键还是
  `{{user}}` 原文（不含 `/`，故 `is_regex=False`、不转义），展开成 `/.+/i` 后
  交给 `_matches_one()` 又被解析成正则 —— 昵称设成 `/(a+)+$/` 就能在**同步**
  Hook 里触发灾难性回溯（ReDoS）。现在字面量键展开后直接走 `_matches_literal()`。
  **这是有意偏离 ST 语义的安全取舍**（ST 是「展开后再解析」），代码里有长注释
  说明原因。
- **`api_vector_build` 单飞锁存在 `await` 竞态**：检查 `running` 与置位之间有
  多个 `await`，双击「构建」会创建两个后台任务，后一个覆盖 `_vector_build_task`，
  前一个既取消不到又在并发覆写缓存。现在所有 `await` 做完再检查+置位
  （与 `api_test` 同口径），并补上 `@_user_input_errors` 与 `book_ids` 上限校验。
- **`handle.dim == 0` 时远端换维度会死锁**：多数服务商不暴露静态维度，此时只
  比对 provider/model 无法判断远端是否换了输出维度。旧实现要么沿用旧维度缓存
  导致 Hook 侧签名永不命中（召回静默全失效），要么撞上
  `dimension changed mid-build` 抛错且旧缓存不清 —— 用户每次点重建都重复失败。
  现在：首个实测维度与旧缓存不符时**回滚已复用部分**（`kept` / `hashes` 清空、
  `reused` 计数退回）整本按新维度重算一次；全部条目都可复用时还会抽一条做
  **维度探测**，避免「循环不跑 → 维度没验」的盲区。另提供可选
  `force: bool = False` 供手动兜底。
- **异步重绘把用户刚选的「自动」静默覆盖回旧服务商**
  （`views/worldinfo/app.js`）：`box.value || 已保存值` 的兜底在 `box.value` 为
  空串（「自动」这个合法选项的值）时会回落 —— 现在直接读 `box.value`。
- **`_cfg_probe.txt` 会被打进发布包**：`tools/package.py` 原先只过滤根目录的
  `_*.py`，探针输出 `.txt` 一路进包。改为**白名单**：根目录单下划线文件默认
  全排除，只放行 `_conf_schema.json`（`__init__.py` 因双下划线不受影响）。

**P2 建议修复**

- **`-10**9` 哨兵导致超大 sticky/cooldown 首轮误触发**（`core/runtime.py`）：
  ST 用户常用 `sticky: 9999999999` 表示永久常驻，而从未激活条目的
  `elapsed = message_count - (-10**9)` ≈ 1e9 恰好落在窗口内 —— 未命中关键词
  却首轮被强制常驻。改用 `-1` 表示从未激活，且只有 `last_message >= 0` 才进
  窗口判断。两处路径（`apply_timed_effects` / `_fill_from_cache`）同口径。
- **补扫排除延迟条目漏掉布尔写法**（`core/matcher.py`）：`_safe_int(True, 0)`
  返回 0，而 ST 常用 `"delayUntilRecursion": true`。改用
  `normalize_recursion_delay()`，与主循环同口径。
- **递归缓冲写入未展开宏**（`core/matcher.py`）：条目 A 正文含
  `{{char}} leads the guild`，条目 B 的键 `{{char}} leads` 在下一轮无法命中
  未展开的缓冲。现在只对**写进缓冲的副本**展开，不动 `clean_content`。
- **V2 角色卡条目丢失全部关键词**（`main.py`）：建索引时只读 `key`，而
  Character Book V2 用 `keys`。新增 `_entry_keys_for_index()` 与
  `_entry_label` 同口径。
- **后台构建期间删书会复活缓存**（`main.py`）：落盘前加一次轻量的路径存在性
  检查（`_book_file_exists()`），不读整本书。
- **`VectorStore.status()` 解码全库向量入内存**（`core/vector.py`）：设置页每秒
  轮询该接口，旧实现走 `load()` 会把 3,555 条 4096 维（≈58 MB）全部解码并常驻。
  改为只读 JSON 顶层 `meta`，并用返回的 `uids` 键集合供调用方求交，不做逐条
  解码校验。
- **状态条 `已缓存 / 待索引` 两边口径不一致**（`main.py::api_vector_status`）：
  改成「只对勾了 `vectorized` 的条目生效」后，`total` 只数合格词条，而
  `indexed` 仍直接取缓存条目数 —— 旧缓存（全库向量化时代建的 3,555 条）会让
  状态条显示成自相矛盾的 `3555 / 0`。现在 `indexed` 改为
  `len(缓存 UID ∩ 合格 UID)`，与 `total` 同口径。过期向量由下次构建统一清理
  （`VectorStore.prune`），不额外暴露字段也不新增开关。
- **`os.replace` 缺 `PermissionError` 重试**（`core/vector.py`）：Windows 上杀软
  短暂占用会让整次 600 秒构建失败。复用 `core/storage.py` 同款 5 次退避重试。
- **关窗后向量轮询不停**（`views/worldinfo/app.js`）：`modal()` 的 `close()` 只
  移除 `.open` 类、不清空 `#modal`，`#vectorPanel` 仍在隐藏 DOM 里，于是
  `if (!panel)` 恒假、1 秒轮询永远不停。现在有 `panelAlive()` 统一存活守卫
  （校验 `modalOpenSeq` + 遮罩状态 + 面板存在），`close()` 也主动停轮询。
- **换维回滚顺带清空了内容 hash，永久失去增量复用**（`main.py`）：`hashes`
  在 while 循环**之前**就为全体可索引条目填好，循环内从不重写。原先回滚分支
  一起 `hashes.clear()`，导致这次落盘丢掉所有 `"h"` 字段，下次构建的
  `existing_hashes` 为空、所有条目又被判为「内容变了」整本重算 —— 只要远端
  换过一次输出维度，增量复用就再也要不回来。现在只回滚 `kept` 与 `reused` 计数。
- **关闭向量召回后不释放已解码的内存缓存**（`main.py::api_settings_save`）：
  `status()` 虽然已不再解码向量，但只要跑过对话，`_memory` 里仍驻留着整本书的
  float32 向量（上千条 × 4096 维可达数十 MB）。用户关掉开关就是明确的「不需要
  了」信号，现在保存设置后立即 `clear_memory()`。

**P3 顺手清理**

- 补扫命中计入 `evaluated_ids` 并写 `pass_index`，修复
  `scanned_count < len(activated)` 的恒等式破裂。
- `clamp_threshold()` 拦截 `bool`（`float(True)=1.0` 会被夹到 0.99，`False`
  会被夹到 0.05 等于全库召回）。
- 匹配测试面板两个宏输入框的 `placeholder` 走 i18n（`data-i18n-placeholder`）。
- `README.md` 项数文案与 schema 对齐（16 项 → 28 项，含 4 项向量设置）。
- 删除 2 组无引用的 i18n 死键（`vector.statusTitle` / `vector.pending`）；
  `.gitignore` 的 `*.png` 后补 `!logo.png` / `!ui_main.png` /
  `!views/worldinfo/assets/worldinfo-mark.png`，否则 clone 后既没有插件 Logo、
  README 的图也是坏链接。

### 修复（上一轮审核 P1/P2/P3）

- **换模型后重建索引会复用旧模型向量并伪造新签名**（P1-1）：`_build_vector_index()`
  此前只比对条目文本的 `content_hash`，没检查已有缓存的 `provider_id` / `model`
  是否等于当前服务商。于是换模型后重建时，条目内容没变的全部走 `reused`（跳过
  重算），然后用新模型的签名覆盖保存**旧模型的向量** —— 线上会拿新模型的查询
  向量跟旧模型的条目向量算分。现在先比对模型身份（`provider_id + model + 已知
  维度`），不匹配就整本重算。
- **向量命中提前返回，绕过辅助词与概率**（P1-2）：`entry_matches()` 在
  `if not primary` 里直接 `return True, 1, []`，跳过了 `selectiveLogic`
  （`NOT ANY` 屏蔽词 / `AND ALL` 辅助条件）与 `check_probability` 掷骰 ——
  带屏蔽词的条目只要向量命中就无视辅助词直接激活。现在只在「主键为空**且**无
  向量命中」时失败返回，向量命中继续跑完辅助词与概率，基线分改在算分处给。
- **失效服务商的下拉项在弹窗异步刷新后被抹掉**（P2-1）：`openSettings()`
  给「已保存但宿主列表里没有」的服务商补了一个选项，而 `wireVectorPanel()`
  异步刷新后重绘时另写了一份、漏掉该项。弹窗打开几十毫秒后该项消失，用户点
  保存就把 `vector_provider_id` 静默洗成 `""`。现在两处共用
  `buildProviderOptions()`，且重绘优先保留用户此刻选中的值。
- **`terminate()` 未取消后台构建任务**（P2-2）：600 秒构建中途重载插件时，
  旧任务会继续往 `vectors/` 写属于已被卸载实例的数据。现在 `terminate()` 会
  `cancel()` 该任务（不 `await`，避免拖慢每次重载）。
- **`summary["dim"]` 被末尾空书覆盖成 0**（P3）：多书构建时若最后一本全是
  禁用/空条目，会把前面几本的维度覆盖成 `0`。改用 `last_dim` 记录最后一本
  真正有向量的书。
- **构建进度条只在单本内计数**（P3）：后端每切一本书就把 `done/total` 重置
  成该书的待算条数，进度条会从 100% 跳回 0%。状态条现在同时显示当前书名。
- **`vectorized` 字段口径**（P3）：该字段仍标 `noop`（逐条目开关确实不被读），
  但在 `core/field_spec.py` 与 `_conf_schema.json` 里明确：本插件对所有「已启用」
  条目统一建索引，相当于酒馆的 "Enabled for all entries" 模式。

### 新增设置

- **向量语义召回**（`vector_enabled`）：与关键词匹配并行的语义召回通道。
  默认关闭；关闭时不向任何嵌入服务发请求、不占内存，现有行为逐字不变。

- **嵌入服务商**（`vector_provider_id`）：留空自动跟随 AstrBot 第一个可用的
  嵌入模型，填写服务商 ID 则精确绑定。**显式指定但服务商被删除或禁用时不会
  静默切换**——维度与语义空间都不同，静默换模型会让整库缓存失效、分数漂移。
  此时只走关键词匹配，并在 WebUI 状态条明确提示。

- **相似度阈值**（`vector_threshold`）：默认 **0.40**（初版为 0.45，经真实 Hook
  路径实测后下调，见下方「阈值与超时校准」）。允许区间 0.05~0.99。

- **单书召回上限**（`vector_max_hits`）：默认 0（不限）。低阈值下建议设小值，
  否则大量命中会挤占预算并让包含组的选择失去意义。

### 新增接口

- `GET /embedding/providers`：列出宿主已配置的嵌入服务商（ID / 模型 / 静态维度）。
- `GET /vector/status`：当前生效模型、实际向量维度、已缓存 / 待索引条目数、
  后台构建进度。
- `POST /vector/build`：启动后台构建，**立即返回**，进度通过 `/vector/status` 轮询。

### 实现要点

- **二进制缓存**：`float32` + `base64`。4096 维单条约 21.8 KB（纯 JSON 浮点
  列表约 90 KB），1,000 条约 21 MB 而非 88 MB。内存用 `array('f')`，
  按文件 `mtime` 失效。
- **维度靠实际返回发现**：不硬编码 4096，也不强求配置里写死。编码用
  `struct.pack("<{n}f", ...)`，解码校验 `len % 4 == 0` 且与元数据 `dim` 一致。
- **缓存键隔离**：`provider_id + model + dim` 三者任一变化都让旧缓存整体失效。
  另外按条目内容 `sha256` 前缀做增量重建，改一条标题不必重算整本。
- **L2 预归一化**：写入与加载时归一化，查询只算纯点积，省掉每轮整库开方。
- **点积前强校验**：长度不等返回 `0.0`（不让 `zip()` 悄悄截断算错分）；
  拦截全零向量、`NaN`、`Inf`。
- **双轨超时**：Hook 侧 6 秒超时，超时或异常静默降级回关键词匹配，
  **绝不卡聊天**；构建侧是后台任务，600 秒上限只防卡死。
- **J2 计分兜底**：向量命中时给非零基线分（有主键按主键数，无主键给 1），
  避免在 `useGroupScoring` 组竞争里以 0 分必败。
- **清理**：建索引与召回统一用 `entry_disabled()` 过滤禁用条目；删书时删
  整本缓存，改书时只删孤立 UID，保留其余条目的向量与 hash。
- **边界**：向量通道不绕过定时语义——`delayUntilRecursion` / `excludeRecursion`
  仍按原逻辑拦在最前面。

### 界面

- 设置页新增「向量语义召回」分区：服务商下拉（首项为「自动」）、阈值与上限
  输入框，以及**只读状态条**（生效模型 / 维度 / 已缓存 / 待索引）与
  「构建 / 更新向量索引」按钮。构建进度以 `N/M` 进度条实时刷新。
- 状态条区分「用户意图」（下拉框选择）与「实际结果」（生效模型），
  两者不一致时（例如指定的服务商已被删除）会显式警告。

### 内部

- 新增 `core/vector.py`，只依赖标准库。`matcher` 保持纯同步、零外部依赖：
  向量召回由 Hook 先算好 `{(book_id, uid): similarity}` 再传入，因此
  「默认关闭时零开销」是结构性成立的而非运行时分支保证。
- 测试：1819 → **1960 passed / 722 subtests**（含 10 个变异验证点，全部 KILLED）。

## 0.5.2 — 2026-11-30

### 新增设置

- **ST 消息分隔符**（`use_st_message_separator`）：在扫描的每条消息前补上
  SillyTavern 使用的 `\x01` 标记，使以「消息开头」为锚点的关键词能够命中。
  AstrBot 交给插件的已经是切分好的消息列表，分隔符本身已丢失，所以只能在
  扫描时重建。默认关闭，开启后会略微改变现有世界书的激活结果。

- **宏展开**（`expand_basic_macros`）：把关键词与注入正文中的 `{{user}}` /
  `{{char}}` 替换成当前用户昵称与当前人格名。默认关闭，因为教程正文或正则
  示例里可能确实需要保留这两个字面量。展开只在扫描与渲染时临时生效，不会
  改写世界书数据；拿不到当前人格时 `{{char}}` 原样保留。

### 匹配测试

- 「本次临时覆盖」新增「模拟 ST 消息分隔符」与「展开宏」两项开关；面板没有
  真实会话上下文，`{{user}}` / `{{char}}` 的取值由新增的两个输入框显式填写，
  留空则两个宏原样保留。

### 修复

- **匹配测试面板关闭「展开宏」后关键词侧仍展开**：`macro_user` / `macro_char` 是
  面板的独立请求字段、不随开关走，`run_match_test_snapshot()` 之前直接无条件
  透传给 `run_activation()`。于是关掉开关时关键词仍按展开值命中，而正文渲染
  又不展开 —— 面板自相矛盾。现在先按 `expand_basic_macros` 门控再下传。
- **关闭「包含来源前缀」后 `{{user}}` 失效**：发言人名称的取值条件原先只看
  `include_names`，于是「关掉来源前缀、仍开着宏」时 `{{user}}` 永远拿到空串
  并原样保留，看起来像宏坏了。现在两个开关任一开启都会取名字；
  `build_scan_segments()` 内部走 `resolve_name_mode()`，`include_names=False`
  时返回 `"off"`，名字不会进扫描文本，所以放宽条件是零副作用。

### 界面修复

- **设置弹窗加宽**（420px → 760px，仅设置页，确认框保持窄幅）：两列网格每边
  只剩 ~185px 时长中文标签与控件必然互相挤压。
- **设置项控件右边界对齐**：每个设置项改为「标签 1fr / 控件 110px」的两列子
  网格，复选框与数字框落在同一列，不再出现复选框贴边、数字框 110px 的错位。
- **说明行独占整行**：两个新增开关的说明原先写成裸 `<div class="hint">`，该类
  在设置网格里没有样式，会占掉半格并把后续控件挤到右列 —— 这是「开关与说明
  不对齐」的直接原因。已统一为 `.field-hint` + `grid-column:1/-1`。
- **WebUI 补齐两个缺失字段**：`default_scope_mode` / `default_scope_umos` 此前
  只存在于 AstrBot 原生配置页，WebUI 设置面板完全没有，两边字段集合因此不一致。
  现在三处（`_conf_schema.json` / `DEFAULT_SETTINGS` / WebUI 设置网格）的字段
  集合与顺序完全一致，并有结构性测试锁住。会话勾选列表带真实 UMO 副标题，
  解决多条同名会话无法区分的问题。

### 内部

- `expand_basic_macros()` 放在 `core/parser.py`：`matcher` 与 `runtime` 都要用它，
  放进任何一侧都会形成循环导入。
- 宏展开只作用于匹配前的临时副本与渲染输出，**绝不回写**书缓存或激活条目。
- 正则关键词里的宏值会 `re.escape`，正文展开则不加反斜杠。
- 空名时宏原样保留（否则关键词会变成空串，匹配任何文本）。
- 宏值为 `{{char}}` 字面量时不会被二次展开（用 `re.sub` 而非链式 `replace`）。
- 面板的 `use_st_message_separator` 用**单段**字符串模拟，绝不 `splitlines()`：
  那会把一段输入伪装成多条消息，`segments[-depth:]` 随后静默截掉前面的行。
- 设置网格的选择器限定为直接子项（`.settings-grid > label`）：会话勾选列表里
  每一行也是 `<label>`，写成后代选择器会以更高特异性覆盖 `.settings-umo` 的
  flex，把复选框推到右列、文本压进 110px。
- 测试统一用 `from tests.match_test_support import ...`（与其余 26 个文件一致），
  `python -m unittest discover -s tests` 不再报 `ImportError`。
- 测试：1755 → **1819 passed / 723 subtests**（含 12 个变异验证点全 KILLED）。

## 0.5.1 — 2026-11-30

### 新增设置

- **来源优先级**（`insertion_strategy`）：多本世界书同时命中时的排序方式。
  `evenly` 全部按 Order 混排（默认，与 0.5.0 行为完全一致）；
  `persona_first` 绑定当前人格的书优先；`global_first` 全局书优先。
  只影响块内先后与预算竞争顺序，不改变哪些条目会被激活。

- **预算溢出日志**（`alert_on_overflow`）：开启后预算溢出时多打一条 warning
  日志，便于排查「为什么某些条目没注入」。仅影响日志，不改变激活结果，
  也不会向聊天发送提示。

- **最少激活条数**（`min_activations`）：常规扫描命中条数少于该值时，向更早的
  聊天历史扩大扫描深度再扫一次。0 = 关闭。开启后**仅暂停普通递归**，
  `delayUntilRecursion` 延迟层级仍正常释放，最大递归步数也照常限制延迟层轮数。

- **补扫深度上限**（`min_activations_depth_max`）：0 = 使用默认上限 20。
  不超过 20 时逐条精确探测；超过 20 后按 2 倍步进，为近似行为（可能多激活
  若干条目），且开销明显上升。

### 新增接口
- `GET /astrbot_plugin_st_worldinfo/status`：返回最近一次预算溢出的只读快照
  （`umo` / `used` / `budget` / `at`），不含聊天正文。与 `/fields`（纯字段
  元数据）、`/settings`（读写配置）分离。

### 匹配测试

- 「本次临时覆盖」新增「来源优先级」，可单次试算不同策略而**不写回设置**。
- 匹配测试面板同时接受 `persona_bound_ids`，与真实 Hook 使用同一份范围
  依据（`list_books()` 已合成分组覆盖），保证面板结论与线上一致。

### 内部

- `INSERTION_STRATEGY_*` 常量单一权威定义在 `core/matcher.py`，
  `core/storage.py` 反向导入，避免字面量复制漂移。
- `scan_worldbooks()` / `run_activation()` 新增参数均为 keyword-only 且有
  安全默认值，现有调用零改动。
- `order_block()` 的桶内排序键与 `prompt_order_key()` 对齐，确保打开
  「按插入位置排序」时块内顺序与预算竞争顺序不分叉。
- `scan_worldbooks()` 主循环里的「包含组 → 概率 → 预算 → 记录激活」抽成闭包
  `_accept_batch()`（纯重构，零行为变化），供后续「最少激活补扫」复用同一套
  管线。返回值是 3 态 `(selected, new_content, sweep_done)`：`sweep_done=False`
  表示批次在管线内部被清空，调用方据此执行 `advance_scan([])` + `continue`，
  从而保持原有 4 个逻辑出口与 `pass_index` 序列不变。
- 补扫与主循环**共用** `_accept_batch()`、`activated_ids` / `failed_probability` /
  `terminal_ids` / `activated_groups` 四张状态表，因此不会重复掷骰、不会二次
  抢预算、不会让同一包含组出现第二个赢家。
- 补扫跳过两类条目：显式设置了 `scanDepth` 的（局部约束不该被全局深度覆盖）、
  `delayUntilRecursion > 0` 的（`recursion_level=0` 会把正常原因覆写成
  `delay_initial`）。
- `activated_by` 只写在一次性包装字典上，且仅在面板请求诊断时写入，生产路径的
  candidate 字典保持逐字不变。
- 测试：1669 → **1755 passed / 723 subtests**。
- `MT_OVERRIDES` 的 fallback 断言由硬编码条数改为结构性判定
  （每个覆盖项一条 fallback），新增可覆盖设置时不再需要改测试。
- 新增三条**白名单一致性**断言，防止「前端有入口、后端不认」这类漂移：
  前端每个可覆盖项后端必须接受，后端白名单每一项前端必须有入口，
  且白名单里非布尔/非整型的项必须存在独立校验分支。

## 0.5.0 — 2026-11-26

### `v0.4.9` 全量审核修复（7 项）

审核原件与实施报告已归档至 `dev/docs/archive/`。过程记录见
`dev/docs/archive/IMPLEMENTATION-2026-11-26-ui-polish.md`。

报告 8 项，实际修复 7 项，**2 项明确不改**：

| 编号 | 内容 | 处置 |
|---|---|---|
| H-1 | `entry_position()` 未接入 `entry_uses_v2_vocabulary` | 已改，谓词 6/6 收口 |
| N-3 | `modal()` 的 `close()` 不校验弹窗序号 | 已改 |
| N-4 | 批量删除后用无参整份清空勾选 | 已改为按本次 `uids` 精确删除 |
| N-5 | `_entry_label()` 空首项 / 漏截断 | 已改（**行为变更**） |
| N-6 | `display_name` 回退到 `umo` 时未截断 | 已改 |
| N-7 | `required_scan_depth()` 漏两路别名 | 已改 |
| N-8 | `_entry_order_key()` 的 `order` 优先级相反 | 已改 |
| N-1 前半 | `patchSelected()` 加锁后未重绘 | 上一版已修，补测试锁住 |
| N-1 后半 | `#multiDelete` 入口未拦忙态 | **不改**：`disabled` 已含 `bulkBusy`，加 guard 是死代码 |
| N-2 | `[data-switch]` 未双向入链 | **不改**：需重写一段正在工作的 handler，风险大于收益 |

**行为变更**（真实数据 0 / 9608 命中）：

- `entry_position()` 对「V2 形态条目 + 无法解析 position」按 V2 缺省 1（原 0），
  `order_block()` 的桶随之从 BEFORE 移到 AFTER。
- `_entry_label()` 字符串分支全空白时，兜底改为 `条目 <uid>`（原为写死的中文串）。

### 界面

- **空态徽章**：未选世界书时，词条栏标题右侧会留下一个没有文字的空椭圆边框。
  改为按文本是否为空决定显隐。
- **顶栏分隔线**：「重命名 / 复制 / 删除」这组补上右侧分隔线，与左侧对称。
  未选书时整组隐藏，两条线一起消失。
- **生效范围徽章**：会话维度原只显示数量（`指定会话 · 2`），看不出绑的是哪几个；
  改为显示名字，并最多列 2 个（超出用省略号），完整名单在 tooltip 与「生效范围」弹窗。
- **分组下的书**：徽章只写「跟随分组」，具体范围由分组行展示、tooltip 补充。
- **生效范围弹窗**：增删会话后，书库行与词条顶端的范围文案立即刷新。

### 文档

- README 新增「界面预览」一节（`ui_main.png`），位于功能概览之前。
- `tools/package.py` 的根目录图片白名单加入 `ui_main.png`，使随包 README 的图片可用。

### 测试

1612 → **1669 passed / 634 subtests**。新增 `tests/test_audit_v0_4_9_fixes.py` 44 项
及 UI 回归 13 条。变异验证 10/10 + 5/5 + 10/10 + 4/4 全部 KILLED。

## 0.4.9 — 2026-11-26

### `v0.4.8` 全量审核修复（12 项：2 谓词收口 + 5 前端并发 + 2 匹配器 + 3 校验）

审核原件已归档：`dev/docs/archive/audit_report_v0_4_8_full.md`，实施报告
`dev/docs/archive/IMPLEMENTATION-2026-11-26-audit-v0_4_8.md`（含谓词等价性证明与真机实测数据）。
报告 21 项建议中实际落地 **12 处改动**，其余按历史裁定维持不改。
基线 1578 → **1612 passed / 619 subtests**，**16/16 变异 KILLED**。

> **报告里 6 项是旧账重提**，与历史归档裁定重复且未标注：
> P2-1(=0.4.7 R-2)、P2-3(=0.4.6 R-3)、P2-4(=0.4.6 R-2)、P3-2(=0.4.6 R-5)、
> P3-4(=0.4.6 R-8)、P3-8 的 `.pager`(=0.4.7 R-7)。
> 经复核，**没有出现足以推翻原权衡的新前提**，这 5.5 项维持「不改」。
>
> 报告的复现代码另有 4 处笔误：`WorldInfoPlugin`（实为 `Main`）、
> `_sticky_active` / `sticky_until`（实为 `_runtime_data["_worldinfo_sticky_forced"]`
> 与 `last_activated_message_count`）、`#ePosDepth` 在 `app.js` 而非 `index.html`、
> 「全仓无 `role="dialog"`」（`.mt-panel` 已有）。结论仍成立，只是照抄跑不通。

#### 谓词家族收口（P2-1 + P2-2）—— 同一缺陷的第 5、6 次复发

新增 `core/parser.py::entry_uses_v2_vocabulary(data, character_book=None)`，
语义是 `bool(character_book) or looks_like_character_book_entry(data)`。

**为什么值得改（真实数据 0/9608 命中）**：同一个「书级声明 vs 条目形态」的组合
判断被各自写了一遍，五次复发：

| 版本 | 位置 | 漏掉的表现 |
|---|---|---|
| 0.4.4 F-10 | `normalize_entry` 通用循环守卫 | 扩展值被忽略 |
| 0.4.6 P2-5 | `normalize_entry` extensions 优先分支 | 读路径给 0、运行时给 4 |
| 0.4.7 P2-4 | `normalize_entry` 缺省位置回填 | `position=1` 写不进 |
| 0.4.8 P2-2 | `storage._entry_order_key` | revision 感应不到改动 |
| 0.4.8 P2-1 | `tavern_only_signals` | 徽章误报 / 漏报 |

改的是**维护成本**，不是「它现在会出错」——每轮审计都要重新论证「这是不是同一项」，
本身已在消耗时间。收口后全仓只剩一个谓词、5 处消费方全用它。

**P2-1 的具体根因**（这次定位到一行）：
```python
view = normalize_entry(data, character_book=is_v2)      # 内部 or 形态判断 → position=1
... _field_is_default(key, view, character_book=is_v2)  # 这里仍用 is_v2=False → 期望 0
                                                        # 1 != 0 → 误报「position 不生效」
```

**P2-2 的伤害范围要收窄**（报告说的比实际严重）：
```python
def sorted_entry_indices(self, book):      # 分页页边界只看 ui_order 与条目数
    if not isinstance(ui_order, list) or not ui_order:
        return list(range(len(entries)))
```
所以**不会丢条目或串页**，只是另一个正在翻页的客户端收不到 409、它的
「顺序 / 位置」列显示陈旧值。与 P2-1 同级：都是「显示陈旧」。

**行为变更**：无。`character_book_entry or 再猜` 与 `bool(character_book) or 猜`
穷举 6 种取值组合完全等价，所以收口不改变任何既有输出（有 6 条回归用例守着：
F-10 反向保护、0.4.6 P2-5、0.4.7 P2-4、写路径 0..7、F-6 书级优先、无形态条目）。

#### P2-5 新建世界书缺切书守卫

弹窗一确认就关闭，而 `book/save` + `refreshBooks` 是异步的。期间用户若点了别的书
或打开全屏编辑器，回来后无条件改写 `activeBookId` 会让 `editor.bookId` 脱钩，
草稿保存被 `editor.switchBlocked` 拒绝且**没有任何补救入口**。
修法：与 `#copyBookBtn` 完全同款四条件守卫（`!libMulti && activeBookId === originBookId && !editor.draft && !editor.saving`）。

#### P2-6 条目行内开关未串联 `drawerSaveChain`

抽屉输入框 `blur` 会排一条 `entry/save`（拿着含旧 `disable` 的整条快照）。
若它晚于行内开关的 `entries/bulk` 落盘，就把开关状态**覆写回原状** ——
用户看到的是「点了没反应」。同时无防重入禁用，慢网双击发两次请求。
修法：`await drawerSaveChain.catch(() => {})` + `btn.disabled` + await 后重新取快照。

#### P2-7 `runAfterDrawerSave` 提前解锁 → 双击造双份副本

`finally` 在 `await drawerSaveChain` 结束后立刻恢复 `btn.disabled`，而 `fn()`
排在 `finally` 之后且**没有 await**。`copyEntry` 还在飞行时按钮已可再点。
修法：`await fn()` 移进 `try`，`disabled` 恢复放进外层 `finally`（抛错也解锁）。

#### P2-8 批量移动 / 批量删除缺防重入

- `renderLibFoot()` 旧写法是 `state.libBulkBusy && id !== "libMoveBtn"` ——
  **显式把移动按钮排除在忙禁用之外**（0.4.4 起就这样）。批量启停在途时还能点移动，
  两路并发写同一批书的 `group_id` / `order`。
- `#libMoveBtn` 成功后 `state.libSelected.clear()` 会把**在途期间新勾的书**一并误清。
  改为按发起时的 `ids` 精确 `delete`。
- `#multiDelete` 完全没有 `state.bulkBusy` 锁（对照：`patchSelected()` 早有）。

#### P2-9 批量导入末尾 `refreshBooks()` 缺 catch

失败时变成 Unhandled Rejection 并跳过 `toast.imported` 汇总提示 ——
用户不知道导入了几个。

#### P3-1 禁用条目每轮重复拼扫描文本

实测：`_candidate_text` 调用 3 次，**其中 2 次是禁用条目**，它们随后在
`entry_matches()` 内部被同一个判断请出去。
修法：循环内提前 `terminal_ids.add(token)` 早退，并**补记 `MISS_DISABLED`**
（否则匹配测试面板会凭空少一整类原因）。
同时把 `fold_cache`（按文本内容）换成 `text_cache`（按有效 depth 缓存
「拼接后文本 + 折叠结果」）—— 省掉 `"\n".join` 与 `casefold()` 两次全串扫描。
`_effective_scan_depth()` 抽成独立函数，保证缓存与 `_candidate_text` 用同一个 depth。

> 收益措辞修正：`entry_matches()` 内部已有禁用早退，所以省的是「每轮重复拼接 +
> 折叠」，不是整个匹配循环（报告原话偏大）。

#### P3-3 `_source_index` / `_activation_index` 裸 `int()` 漏捕 `OverflowError`

`float("inf")` 会让裸 `int()` 抛 `OverflowError`（只捕了 TypeError/ValueError），
一个脏 `source_index` 就能让整轮扫描 500。改用 `_safe_int`。

#### P3-6 前两条 + P3-7

- `api_books_move` 的 `group_id`：旧写法 `payload.get("group_id") or None`，
  传 `false` / `0` 会被当成「没给」而**静默移到顶层**。加字符串类型校验，
  `None` / `""` 仍表示顶层。
- `api_target_save` 的 `display_name`：旧写法 `str(payload.get(...) or "")`，
  传 `["x"]` 会把字面量 `"['x']"` 写进 targets.json。加字符串类型校验。
- `tools/package.py --output`：显式给值时按**当前工作目录**解析（旧写法拼在
  `ROOT /` 后面，`cd /tmp && ... --output release.zip` 会落回仓库根）。
  未指定时仍按 `ROOT` 解析。注意该脚本**确实随包分发**（`tools/` 是刻意的
  分发内容），所以这条不是"dev 工具无所谓"。

#### 维持历史「不改」（5.5 项）

`P2-3`(=0.4.6 R-3，`to_thread` 仍争 `store.lock`)、`P2-4`(=0.4.6 R-2，
宽限期与 512 MiB 硬上限冲突)、`P3-2`(=0.4.6 R-5)、`P3-4`(=0.4.6 R-8)、
`P3-8` 的 `.pager`(=0.4.7 R-7)。理由与当时一致，无新前提。

#### 本轮不做的其余项

`P3-5`（`needs_persona` 优化，收益随书库增长才显现）、`P3-6` 第 3 条
（18 位 UID 自动分配撞车，极端边界）、`P3-8` 其余（纯 A11y 打磨）、
`RV-1~5`（报告自己判「风险大于价值」，认同）。

#### 两条测试的强化

- `test_f6_v2_book_flag_is_still_explicitly_passed` 原本锁字面量
  `if character_book is None else bool(character_book)`；收口后字面量消失但契约未变，
  改为**行为断言**（书级 True 优先 / False 仍按形态兜底 / None 只看形态 / 纯 ST）。
- `test_move_keeps_multi_mode` 原本要求 `state.libSelected.clear()`；P2-8 起
  **刻意不用 clear()**（会误清在途新勾的书），改为断言按 `ids` 精确 `delete`。

> 本轮踩了 2 次同一个坑：新写的注释里出现 `id !== "libMoveBtn"` 和
> `state.activeBookId = res.book.id` 字面量，被结构断言当成代码计数。
> 已改注释措辞。**结构断言与注释共处一个文件时，注释不能写被测字面量。**

**测试 1578 → 1612**（新增 `tests/test_audit_v0_4_8_fixes.py` 33 项 / 18 subtests）。
**16/16 变异 KILLED**。

#### 归档前追加的两处小修（用户审阅提出）

1. **`patchSelected()` 加锁后没有立刻 `renderEntries()`。** `if (state.bulkBusy) return;`
   只拦逻辑，慢网下三个批量按钮要等请求返回才变灰，用户会以为没点中而连点。
   `#multiDelete` 已有这一步，`patchSelected` 漏了 → 补齐，视觉行为保持一致。
2. **报告自身 2 处笔误**：§六 `PostScalarValidationTests` 写成 5 项（实为 4，
   5+4+3+5+3+6+4+3 = 33）；§七 只写了「见 §八（待补）」。**报告一旦归档，占位符就
   永远补不上** → 已在归档前补齐真机实测数据（见下）。

#### 真机验证（AstrBot 4.29.4 本机 / 39 本 / 9608 条真实数据）

| 检查点 | 实测 |
|---|---|
| `books/move` 的 `group_id` = `False` / `0` / `1.5` / `True` / `["g"]` / `{}` | 全部 **400**（`False`/`True` 是关键：`isinstance(False, int)` 为真，必须真走 `isinstance(raw, str)` 分支） |
| `group_id` = `null` / `""` | 200（取消分组） |
| `target/save` 的 `display_name` = `["x"]` / `[]` / `5` / `1.5` / `True` / `{}` | 全部 **400** |
| `display_name` = `"探测名"` | 200，回读一致 |
| `display_name` 省略 | 200，回读 = `umo`（回退正确） |
| `package.py --output rel-out.zip`（cwd 为临时目录） | 落在 cwd，**未**写回仓库 `dist/` |
| 真实数据 V2 形态条目 | **0 / 9608**（书级 `character_book` 也是 0 本）→ 谓词收口确实「无行为变更」 |
| 包内条目数 / 临时文件 | 82 / 无 |
| 脱敏检查 | 79 个文本文件，命中 0 |

> **两个踩到的坑，值得记住：**
> 1. **插件重载只挂在 `/api/v1/plugins/<name>/reload`。** 业务接口走
>    `/api/v1/plugins/extensions/<name>/...`，但把 `reload` 套进 `extensions/` 前缀会返回
>    **HTTP 200 + `{"status":"error","message":"未找到该路由"}`**。「200 即成功」在这里不成立，
>    脚本化验证必须以 body 里的 `status` 为准。
> 2. **临时/凭据文件绝不能写在仓库根。** 打包时条目数从 82 变成 83 才发现 —— 我在根目录
>    写了一个存 JWT 的临时文件，而 `tools/package.py` 的排除表只有
>    `.DS_Store` / `Thumbs.db` / `.gitignore` 与 dev 目录，**不排除 `_*.py` / `_*.txt`**；
>    `dev/tools/check_private_names.py` 只查真实书/人格名，**不是「包是干净的」检查器**。
>    处置：删文件 → 重打包核对条目数（干净基线 **82**）→ 包内 grep 临时文件名 → 重新部署。

## 0.4.8 — 2026-11-25

### `v0.4.7` 全量复测与回归审核修复（4 小 P2 + 1 优化 + 1 顺手 Low）

审核原件 `dev/docs/archive/audit_report_v0_4_7_full.md`，实施报告
`dev/docs/archive/IMPLEMENTATION-2026-11-25-audit-v0_4_7.md`。
基线 1561 → **1578 passed / 601 subtests**，**8/8 变异 KILLED**。

> **报告审的是修复前的构建**（基线写 1561 前那一版：891,332 B / 1560 passed）。
> 当前是 892,262 B，所以报告里 **R-5「`api_export` 的 `OSError` 分支未记日志」
> 已在上一轮修完**，本轮划掉。其余项的复现步骤在真实代码上依然成立。

#### P2-1 `reorder_books()` 的内容 id 校验是不可达死代码（**我上一轮引入的回归**）

```python
store = WorldInfoStore(root)                    # logger=None
store.reorder_books([b2["id"], b1["id"]])
# changed=2，磁盘 id 被覆写回 b2["id"] —— 跳过分支从没执行过
```

根因：`_read_book()` 无条件 `book["id"] = safe_id(path.stem)`，而 `reorder_books`
的 `book_id` 同样来自 `safe_id(raw_id)` + 同一个文件名 → **两边恒相等**。

更糟的是死分支里 `self.logger.debug(...)` **没判 `None`**，而
`WorldInfoStore.__init__` 默认 `logger=None`（全文件其余 5 处都判了）——
一旦分支可达就 `AttributeError`。

而且我上一轮那条 `test_file_with_mismatched_content_id_is_skipped` 是**假阳性**：
只建 1 本书（`order` 一开始就是 0），`book["order"] != next_order` 为 False，
所以巧合返回 0 —— 既没走到跳过分支，也没验证任何东西。

**修法（方案 A，采纳报告推荐）**：删除不可达分支，只保留
`_read_book()`「文件名 stem 为权威 ID、失配时自己 warning、下次保存自愈」的
单一契约，不在 `reorder_books` 里维护第二套判据。
用例改写为**用 2 本书真实打乱顺序**，才能分辨「跳过」与「重排」。

#### P2-2 `copyNameFor()` 按 UTF-16 截断会切碎 Emoji 代理对 → 后端 500

前端 `.length` / `.slice()` 是 UTF-16 码元，名字含 Emoji 时会在中间切开，
留下孤立高代理项：

```
原名 .length=160、码点=81
copyNameFor 结果：孤立代理项 1 个 -> [{"i":155,"code":"d83d"}]
后端：UnicodeEncodeError: '\ud83d' ... surrogates not allowed   → HTTP 500
```

**修法**：改用展开语法 `[...str]` 按**码点**切片，顺带让 JS 与 Python 的
`len()` / `[:160]` 口径完全统一。
端到端验证：修复前产出名含孤立代理项且落盘抛 `UnicodeEncodeError`；
修复后 85 码点、无孤立代理项、后端落盘成功。

#### P2-3 4px 滚动条滑块在 WebKit / Chromium<121 下高度归零

文件底部的全局 `*::-webkit-scrollbar-thumb` 带
`border:2px solid transparent; background-clip:content-box`，而
`.top-actions` 的 4px 轨道没有重置它 → 内容盒 `4−2−2 = 0px`，**滑块完全不可见**。

现代 Chromium 因 `scrollbar-width:thin` 优先命中而不受影响（真机测过没问题），
只有 Safari / Chromium<121 走 webkit 路径才露馅 —— 所以最难发现。
**修法**：`.top-actions::-webkit-scrollbar-thumb` 补 `border:0;background-clip:border-box`。

#### P2-4 `position_from_extensions` 的**第四处**漏项（含行为变更）

```python
orig = {"keys": ["foo"], "content": "bar"}          # ST 书里的 V2 形态条目、没写 position
normalize_entry(orig, character_book=False)["position"]  → 0
merge_edited_entry(orig, {"position": 1})                → 完全没有变化
```

`parser.py` 的缺省位置回填用的是 `character_book_entry`，而
`merge_edited_entry()` 用 `is_v2_entry=True` 算原值得 1 → 提交 1 被判「未变」，
磁盘一个字节都不写。这与 0.4.4 F-10 / 0.4.6 P2-5 是**同一个变量的第四处漏项**。

> **⚠ 行为变更（已按要求单独写明）**：ST 书内混合 V2 形态且缺省 `position` 的条目，
> **默认位置从 `0` 对齐为 `1`**（与 V2 及写路径一致）。真实数据 **0 / 9608** 命中，
> 但一旦命中会同时改变 `order_block()` 的桶（`POSITION_BEFORE` → `POSITION_AFTER`），
> 即注入块内的相对顺序会变。

#### P2-5 `_next_book_order()` 在锁内无缓存全库解析

新建 / 复制 / 导入 / 移动一本书，都要在 `self.lock` 内对**整个书库**执行
`json.load`，而它只需要 `group_id` 与 `order` —— 这两个字段 `list_books()`
早已算好并缓存在 `_meta_cache`。

**修法**：优先复用 `_meta_cache`（`(st_mtime_ns, st_size)` 三元组校验，元数据在
`cached[2]`），持锁耗时从 O(整库 JSON 解析) 降到 O(目录 stat)；未命中回退
`_read_book()`，且**不往缓存里塞半成品**（value 是 `list_books()` 直接使用的
完整 base 字典，塞只有两个键的 dict 会让它抛 `KeyError`）。

> 报告给的修复代码有 3 处错：`_cache_key` 不存在（应为 `_cache_path_key`）、
> `cached[0] == stat_key` 拿 int 比 tuple（**恒 False**）、元数据在 `cached[2]`
> 而非 `cached[1]`。照抄不崩但缓存永不命中 —— 等于零收益。已按仓内既有范式
> （`storage.py` 的 `list_books()`）重写。

#### L-1 `scan_depth < 0` 未回退（与 `budget_chars` 不对称）

```
scan_depth=-5 → 0 条命中；=0 → 0 条；缺省 → 1 条
```

负值穿透到 `_candidate_text()` 被 `max(0, ...)` 钳成 0，**初始扫描整个关掉** ——
表现为「世界书突然完全不生效」，而设置页面上还显示着用户填的 `-5`。
**修法**：与 `budget_chars` 对称回退默认 `3`；`0` 仍是合法值（只扫本轮）。

#### 报告建议不做的 6 项

`R-1`（底层 `scan_worldbooks` 不该硬编码业务默认预算）、`R-2`（运行时消费的
已是规范化后的 `_runtime_data`）、`R-3`（强拒非 `str` 有兼容风险，且不会
fail-open 越权）、`R-4`（删组必须写盘解绑，直读更稳妥）、`R-6`（书名以未闭合
`" ("` 结尾极罕见，且不会重名）、`R-7`（`.pager` 仅极窄视口 + 渐进加载并发时
短暂出现）—— 全部保持现状。

> R-6 补一个实测细节：`stripPartialCopySuffix()` 有 `len >= 2` 下限，所以
> 英文 `"My Book ("` 会被剥成 `"My Book"`，而中文 `"我的书（"` 不会（`（` 只有
> 1 个字符，被下限挡住）。中英不对称，但两者都不会造成重名或数据损坏。

**测试 1561 → 1578**（`tests/test_audit_v0_4_6_fixes.py` 新增 16 项：
`NextBookOrderCacheTests` 4 / `ScanDepthSanitisingTests` 3 /
`MissingPositionDefaultTests` 5 / `CopyNameCodePointTests` 2 / `ScrollbarThumbTests` 2）。
**8/8 变异 KILLED**，含「缓存用二元组形状」「元数据读错下标」这两种
**不崩但零收益**的变异。

## 0.4.7 — 2026-11-25

### `v0.4.6` 全量代码审核修复（1 P1 + 10 P2 + 2 Low）

审核原件 `dev/docs/archive/audit_report_v0_4_6_full.md`，实施报告
`dev/docs/archive/IMPLEMENTATION-2026-11-25-audit-v0_4_6.md`。
基线 1507 → **1561 passed / 601 subtests**，**24/24 变异 KILLED**。

> 为什么单独发 0.4.7 而不是并回 0.4.6：0.4.6 的安装包已经交付验收，
> 两个内容不同的 ZIP 同名会让「验收的是哪一版」无法追溯。

#### 审核报告里我**修正过**的 5 条（不是照抄）

| 报告 | 修正 |
|---|---|
| **P1-1** 定 P1 | **降 P2**：只影响「折叠书库 + 新建/改名/复制」，展开书库即恢复 |
| **P2-5** 只说「读路径口径分叉」 | **伤害描述不全**：实测 `编辑器显示 0 → 用户改成 4 → 磁盘一个字节都不写`，即 2/3/4/5/6/7 **永远设不进去**（只有 0↔1 能改）。真实数据触发率 **0 / 9608** |
| **P2-1** 给了整段新 `validate_scope` | **一半是重复劳动**：`selected` + 空列表的两条拒绝**本来就存在**。实际只补 3 处：非 Mapping 拒绝、`mode`/`persona_mode` 白名单、`save_group` 的纯空白串 |
| **R-10** 定 Low、称「美观度」 | **提为 P2**：实测满长书名复制后**副本与原名完全相同**（3 本不同名数 1/3），前端的去重集合当场失效 —— 是静默数据问题 |
| **P2-10** `.pager` 直接加 thin 滚动条 | `.pager` 是 44px 高行，thin 滚动条会吃掉可视高度。`.top-actions` 用 4px thin，`.pager` 按实机测结果处理 |

#### P1-1 → P2：折叠态新建书后顶栏按钮停在旧状态

`renderLibrary()` 在 `state.libCollapsed` 处提前 `return`，跳过
`renderLibFoot() → syncBookActionButtons()`。于是折叠态新建一本书后主面板已打开
新书，顶栏「重命名/复制/删除」整组仍隐藏、「导出」仍置灰。
修法：折叠早退分支补一行 `syncBookActionButtons()`。

#### P2-5：`extensions.position` 的第三处口径（并入 0.4.4 F-10 收尾）

0.4.4 引入 `position_from_extensions` 时只把**通用循环**的守卫换成它，
**`extensions.position` 优先分支**漏改。于是「ST 书 + V2 形态条目 + 顶层与扩展
都有 position」时，`normalize_entry()` 给 `"before_char"`、`entry_position()` 给 4。

后果比「显示错」严重：`merge_edited_entry()` 用
`normalize_entry(original, character_book=True)` 算原值得 4，用户提交 4 判「未变」→
不写盘；提交 3 又与视图不符。实测 **2/3/4/5/6/7 全部设不进去**。
修法：那一行改用 `position_from_extensions`（读 / 写两条路径同时闭合）。
F-10 的反向保护（纯 ST 条目忽略扩展值）有专门用例守着，未回退。

#### P2-1：scope 写路径 fail-closed

只读路径 `normalize_scope()` 保持容错（历史数据不能读崩），写入路径 `validate_scope()`
新增：非 `Mapping` 拒绝、`mode` / `persona_mode` 白名单。另外
`normalize_scope()` 的 `mode` / `persona_mode` 补 `.strip()` —— 否则
`" SELECTED "` 会被静默降级成 `global`，与写路径校验打架。
`save_group()` 的纯空白 `"   "` 与 `""` 同权（都表示「继承」），否则会从
「继承」变成强制全局、覆盖组内所有书本的 scope。

#### P2-2：500 脱敏缺口 + 假 500

- `_user_input_errors` 补 `except OSError`：一处兜底覆盖全部写路由，
  `str(OSError)` 里的宿主机绝对路径不再回给浏览器。
- `api_import` / `api_export` / `api_export_batch` 的 `mkdir()` / `_prune_exports()`
  移进 `try`（原先在 `try` 外，溢出即绕过脱敏分支）。
- 新增 `_clear_state_best_effort()`：主书已落盘后清理 `sessions/*.json` 失败只记
  `warning`。原先会返回 500 假失败，用户重试一次 —— 而真正的数据早就变了。

#### P2-3：`reorder_books()` 不再全库读入

旧写法在持锁期间 `glob("*.json")` 把**全部**书读进 `by_id`，而后只用到其中几本。
改为按 `deduped` 逐本 `books_dir / f"{safe_id(id)}.json"`，并校验文件里的
`book["id"]` 与请求 id 相符。
**已知取舍**：`文件名 ≠ 内容 id` 的书不再能被拖动排序（只可能来自手改数据目录；
`save_book()` 一律按 id 命名，任何一次保存都会自愈），只记 `logger.debug`。

#### P2-4：去掉两次冗余全量深拷

- `parse_worldbook()` 返回时不再对私有局部 `document` 再深拷一次（`entries` 每项
  已各自深拷，两者不共享可变结构）。
- `add_book()` 新增 `owned: bool = False`（与 `save_book(..., owned=True)` 同约定），
  导入 / 新建 / 复制三条路径都传 `owned=True`。
  复制路径的深拷次数 **3 → 1**。隔离性有专门用例守着。

#### P2-6：settings 脏值

`run_activation()` 对负数 `budget_chars` 回退 24000（原先负数等于「无限制」），
布尔配置项用 `_bool_setting()` 判 `is None` 后回落默认值
（原先显式 `None` 会把默认 `True` 的整体词匹配翻成 `False`，`cat` 误命中 `concatenate`）。

#### P2-7：`savePatch` 的 `|| entry` 让已删条目复活

排队期间条目被删 → `state.entries.find()` 返回 `undefined` → 回退闭包旧快照 →
`api_entry_save` 查无该 uid 按「新建」写回磁盘。改为直接早退。

#### P2-8：`book/copy` 在途期间强切当前书

复制成功后无条件 `state.activeBookId = res.book.id`。请求在途期间用户
**点了另一本书**（比报告举的「打开编辑器」更常见）时，导航被撤销；
打开了全屏编辑器时草稿因 `editor.bookId !== state.activeBookId` 存不了。
改为四条件守卫：`!libMulti && activeBookId === originBookId && !editor.draft && !editor.saving`。

#### P2-9：批量删书缺防重入锁

与 `copyingBook` 同款加 `deletingBooks`：按钮置灰 + handler 二次守卫 +
`finally` 解锁（否则任一处抛错会让删除按钮永久变灰）。

#### L-1：导出对冻结视图 / 非 Mapping 条目

- `build_export()` 的**数组与对象两个分支**都加 `isinstance(item, Mapping)` 守卫，
  并用新增的 `_clone_mutable()`（`deepcopy` 失败退化到 `_thaw`）兜住
  `MappingProxyType`（旧写法直接抛 `TypeError: cannot pickle 'mappingproxy' object`）。
- `write_export_zip()` / `group_folder_names()` 的 `isinstance(..., dict)` 改为 `Mapping`
  —— 冻结视图不是 `dict` 子类，旧写法会让整批书被当成脏元素**静默跳过**（返回 count=0）。

#### L-2：`enabled` 分支不一致 + 批量数组无上限

- `enabled` 的类型校验提到分支之前：原先只在「更新」分支校验，于是
  `{"name":"A","enabled":false}` 建出的书仍是 `enabled=True`（参数被静默丢弃），
  `{"enabled":"bad"}` 也不报 400。现在两个分支同口径，且 `null` 仍表示「没给」。
- 新增 `MAX_BULK_BOOK_IDS = 2000` / `MAX_BULK_ENTRY_UIDS = 20000` 与
  `_reject_oversized()`，接到 7 个批量路由上（取值远高于真实使用：
  单库 39 本、单书最大 1947 条）。

#### R-10 / R-11：满长书名复制后同名

`save_book()` 把书名截到 160 字。前端 `uniqueCopyName()` 拼好 164 字的
`原名（副本）` 传下去，后端把后缀整段砍掉 → **副本与原名完全相同**，
去重集合失效（实测 3 本不同名数 1/3）。

两边一起修：
- 前端抽出 `copyNameFor(base, n)`：先给后缀留位置再截 `base`。
- 后端兜底名同样留位置：`base_name[:160 - len("（副本）")] + "（副本）"`。
- 160 抽成共享常量 `BOOK_NAME_MAX_LEN`（`core/storage.py`），
  前端 `BOOK_NAME_MAX` 必须与之相等 —— 有测试把两边钉在一起防漂移。
- `copyRootName()` 的上限从 100 改成 1000（与 `uniqueCopyName()` 一致）：
  原先第 100 本同名副本会算出 `A（副本 100）（副本）`。
- 新增 `stripPartialCopySuffix()`：0.4.7 之前若产生过「后缀被截成 `（副`」的名字，
  `endsWith(完整后缀)` 匹配不上，根名会永久残留半截尾巴。

#### P2-10：窄视口下顶栏与分页条不可达

`.top-actions` 原来用 `scrollbar-width:none` + `::-webkit-scrollbar{height:0}`，
没有横向滚轮的桌面鼠标根本无从拖动。改为 **4px 极细滚动条**
（`scrollbar-width:thin` + `::-webkit-scrollbar{height:4px}`），
宽度足够时不出现、视觉零变化。`.pager` 补 `min-width:0;overflow-x:auto`，
避免渐进加载时右侧 `»` 按钮被裁出视口。

#### 明确不改的 10 项

`R-1`（chunked 上传先落盘）、`R-2`（`_prune_exports` 竞态）、`R-3`（事件循环上同步执行）、
`R-4`（`re.DEBUG` 位碰撞）、`R-5`（诊断计数竞态）、`R-6`（`/a/b,c/i` 是 ST 契约）、
`R-7`（`add_book(scope=None)` 生产不可达）、`R-8`（含空白 `uid` 生产不可达）、
`R-9`（ST 生态 `uid` 本就整数与字符串混用）、`R-12`（折叠时清空多选反而更破坏体验）、
`R-13`（`dev/` 不随包分发）。理由见实施报告 §五。

**测试 1507 → 1561**（新增 `tests/test_audit_v0_4_6_fixes.py` 54 项，其中 4 项用
node 真跑 `uniqueCopyName()`，i18n 走真实词表）。**24/24 变异 KILLED** ——
其中 3 条第一版没被杀死（P2-4 只断言「不是同一对象」、L-1 只测了对象分支没测数组分支），
已分别补强为「数 deepcopy 次数」与「两个分支各一条用例」。

### 补充项：`api_export` 的 `OSError` 分支补日志

审核意见认为「仅少一行 `self.logger.exception(...)`，无安全影响，可忽略」。
实测该分支 logger 调用数 **0**（exception / warning / debug 全 0）：用户看到 500
「导出失败：…」，管理员翻日志找不到任何记录。**P2-2 的诉求就是「不要静默」**，
只脱敏不记录等于半个静默，磁盘满 / 目录被占时无从定位。补 1 行 + 1 条用例（M24）。

## 0.4.6 — 2026-11-25

### 顶部工具栏补齐「重命名 / 复制」

设计文档 `dev/docs/archive/DESIGN-2026-11-25-book-actions.md`（四轮修订）。
实施报告 `dev/docs/archive/IMPLEMENTATION-2026-11-25-book-actions.md`。

之前改名要**双击书名**（没有任何提示，用户基本发现不了），复制要先导出再导入。
这次把三个「作用于单本书」的动作收进顶部工具栏同一组。

- **可见性只有一条规则**：`actions.hidden = !(state.libMulti || state.activeBookId)`。
  进多选就整组显示（哪怕一本都没勾），否则看有没有打开的书。**不按「有没有目标」
  隐藏** —— 多选下三个按钮全灰也比突然消失更容易发现。

- **可点性只看目标数，不看是否多选**：

  | 目标 | 重命名 | 复制 | 删除 |
  |---|---|---|---|
  | 0 本 | ⛔ | ⛔ | ⛔ |
  | **1 本**（含「多选但只勾 1 本」） | ✅ | ✅ | ✅ |
  | N≥2 本 | ⛔ | ⛔ | ✅ |

  删除支持批量所以 N≥2 仍可点；改名 / 复制没有批量语义，一律置灰。
  `#deleteBookBtn` **保留原 id**，既有事件绑定与测试不受影响。

- **复制不弹输入框**（与「复制词条」一致），默认名 `原名（副本）`，
  再复制递增为 `（副本 2）`、`（副本 3）`…… 已占用的号会跳过。
  *之所以不弹框*：词条复制本来就不弹，世界书这里弹一次会让「复制」这个动作
  在两个地方有不同手感。代价是双击会造两本同名副本，因此加了 `copyingBook`
  在途锁 —— 按钮同步置灰 + handler 二次守卫 + `finally` 解锁（失败也解锁）。

- **多选态下复制不抢当前书**：用户正在做的是「批量整理」，抢走当前书会打断他。
  非多选时切到副本 —— 复制完通常就是要编辑副本。

- **后端也做约束**（不只靠前端置灰）：新增 `POST /book/copy`，与
  `POST /book/save` 一致地拒绝 `ids` 字段；`id` / `name` 必须是字符串，
  不再 `str()` 静默强转 —— 旧写法传 `123` 会变成 `"123"`、传 `["a"]` 会变成
  `"['a']"`，两者都得到一本读不出来的书，最后报成「世界书不存在」，
  **把用户的类型错误伪装成数据丢失**。

- **复制的 10 条字段语义**：`entries`（含 uid）全量深拷、`id` 换新、
  `order` 重新分配（留着不摘会让两本书排序相同、列表顺序不稳定）、
  `updated_at` 重新盖时间戳、`group_id` / `scope` / `enabled` /
  `source_document` / `ui_order` / `format` / `entries_key` **原样保留**。
  只回元数据，不回 `source_document`（可能和整本世界书一样大）。

- **一次低级但真实的踩坑**：`index.html` 里的注释原本字面写了 `</div>`，
  而 `tests/test_ui_assets.py` 用「第一个 `</div>`」截取顶栏 —— 注释把切分点
  提前，`test_match_test_button_sits_between_delete_and_settings` 当场变红。
  已改写注释，并在测试里锁住「包裹元素必须是 `<span>`」。

### 真机验证（AstrBot 4.29.4，39 本 / 9608 条真实数据）发现并修掉的两处

这两处**都不是单元测试能发现的**，是按要求在真实实例上按「新建 → 改名 → 复制 → 再复制」
走一遍才暴露的：

- **复制副本会得到「A（副本）（副本）」**（P1，设计缺口）。复制完会自动切到副本，
  用户接着再点一次复制，作用对象就是副本本身 —— 而 `uniqueCopyName()` 只把
  当前书名当根名，于是后缀层层叠加。
  修法：新增 `copyRootName()`，先用 `lib.copyName` 模板（`name` 传空串）生成
  「（副本）」「（副本 N）」后缀再比对着剥掉，**不硬编码中文括号**（否则切英文
  界面后 “ (copy 2)” 认不出来）。旧版本已经产生的「（副本）（副本）」也能归一回根名。
  修复后真机连续复制依次得到 `A` → `A（副本）` → `A（副本 2）`。

- **书库折叠后顶栏横向溢出**（P2，既有问题被放大）。iframe 内容宽 627px 时，
  顶栏内容 796px（0.4.5 是 672px，本来就已溢出），而 `.top-actions` 是
  `overflow-x: visible` 且不可收缩 —— 右侧品牌区被挤出视口，「设置」点不到，
  没有任何提示。新增两个按钮把溢出阈值从 672 推到 796。
  修法：`.top-actions{min-width:0;overflow-x:auto;scrollbar-width:none}`，
  宽度够时内容不溢出、不出现滚动条，视觉零变化；窄到放不下时这一条自己横向
  滚动，`.top-right` 不再被挤出去。实测 780px 视口：顶栏 `clientWidth == scrollWidth == 780`，
  品牌区完整可见，高度仍是 56px（不换行）。

真机验证清单（全部实测通过，验证后数据复原为 39 本）：
新建 → 改名（弹框预填旧名、保存后顶栏书名与列表同步）→ 复制（切到副本）→ 再复制
（`（副本 2）`）→ 多选态下 0 勾 / 1 勾 / 2 勾 三种按钮状态与 tooltip → 后端 400/404
约束 → 删除。三个视口宽度（1280 / 1024 / 860）下 `.topbar` 均单行不换行、
`#bookActions` 185px 宽、`#testBtn` / `#settingsBtn` 均可见。

**测试 1452 → 1507**（`tests/test_book_actions.py` 55 项，其中 18 项用 node
**真跑** `syncBookActionButtons()` 与 `uniqueCopyName()`，i18n 走真实词表）。
12/12 变异 KILLED（注入清单：可见性退化 / 改名可点性退化 / 去掉复制在途锁 /
多选抢切书 / 删除跟着灰掉 / 副本名不递增 / 不摘 order / 不拒 ids / 恢复 id 强转 /
复制不落盘 / 不剥副本后缀 / 后缀只剥一层）。

## 0.4.5 — 2026-11-25

### 全量红队审核收尾（8 项）

审核原件 `dev/docs/audit_and_fix_v0_4_5_final.md`，实施报告
`dev/docs/archive/IMPLEMENTATION-2026-11-25-audit-v0_4_5.md`。
基线 1417 → **1443 passed**，10/10 变异 KILLED。与下方 F-9 修复**并入同一版本**。

- **F-2 未收尾（P1，0.4.4 的修复不彻底）**：0.4.4 只改了 `#drawerEdit`，
  另外三个读 `state.entries` **渲染期快照**的入口照旧会被抽屉改动静默覆盖 ——
  条目表行尾铅笔、行尾复制、抽屉里的复制。实测仍在：抽屉里把 `order` 改 100 → 250，
  直接点行尾铅笔开编辑器，保存后 `order` 被覆盖回 100。
  现统一收口到 `runAfterDrawerSave(btn, fn)`（等队列 + 注入按钮禁用 + 切书守卫），
  四个入口共用；测试断言「恰好 1 个定义 + 4 个调用点」。
  **`del` 刻意不走包装**：删除自带确认弹框，且队列里的保存后到会把已删条目
  以新 uid 重新添回去（`api_entry_save()` 的 `not found` 分支会新建）。

- **F-14 漏网 1 处（P2）**：`api_test` 的 500 兜底用的是裸 `f"匹配测试失败：{err}"`，
  比 `{type(exc).__name__}: {exc}` **泄露更多**（连类型名都省了，直接甩完整 message，
  `OSError` 时含宿主机绝对路径）。改走 `_safe_server_error()`，5 处 500 兜底口径一致。
  *这项我上一轮（0.4.4 tier-2 评审）误判为「已做安全处理」，是核到 4 处就收工的疏漏。*

- **F-3 边角（P2）**：手动把已缺失的 UMO 重新加回候选列表后，**快照行与实时行
  同时渲染** —— 同一条 UMO 出现两个 `data-umo` 相同的 checkbox，取消勾选一条时
  另一条视觉上仍勾着。`initialMissingTargets` 是打开弹窗那一刻的快照（不能用实时
  `selected` 推导，否则取消勾选后该项被彻底抹掉、保存前勾不回来，P2-11），
  现在再过一层 `liveUmos` 过滤。

- **`ui_state` 边角两处（P2）**：
  - 删当前书自动切下一本时补 `revealActiveBookGroup()`。原先若新书在折叠分组内，
    主面板已显示该书但书库 0 高亮，刷新后 `boot()` 又突然展开 —— 同一份状态两个结果。
  - 筛选「全选」补展开折叠分组（与单选分组同口径），否则分组头写「N 本」而成员
    全隐藏、底部分页栏写「0 本」。

- **`ui_state` ID 上限对齐（Low）**：`UI_STATE_GROUP_ID_MAX_LEN` /
  `UI_STATE_BOOK_ID_MAX_LEN` 从 64 改到 **80**。`safe_id()` 的上限是 `{1,80}`，
  卡在 64 会让 65~80 字的合法 id **能建书、能打开，却记不住「上次选的是它」**
  （实测 70 字 id 存进去被静默清空）。

- **删分组清理 + README（Low）**：删分组时同步 `collapsedGroups.delete()` 并持久化
  （原先只在删除当下不影响渲染，但 `ui_state.json` 里留着一个永不存在的分组 id）；
  `README.md` 修正导入结果描述（实际是逐文件失败弹错 + 全部结束后汇总一次，
  不是逐文件结果表）、数据目录树补 `ui_state.json`。

- **`_message_parts()` 判 `Mapping` 而非 `dict`（Low，报告建议不做，经评估采纳）**：
  `MappingProxyType` 没有 `.role` 属性，旧写法会 `getattr` 到空字符串 —— **整条消息
  被当成空片段静默丢掉，不报错也不留日志**。`dict` 及其子类本来就命中
  `isinstance(..., dict)`，改动对现有行为零影响。

**按报告建议不做的 1 项**：`saveUiState()` 加串行队列（本机写盘 <5ms ≪ 500ms 防抖）。
由 `RejectedItemsTests::test_save_ui_state_still_has_no_serial_queue` 锁住理由。

**测试 1417 → 1443**（`tests/test_audit_v0_4_5_final.py` 24 项，其中 4 项
**用 node 真跑 `app.js` 里的 `listRows()`**）。10 条变异全部 KILLED。

> 本仓第一处「真跑前端函数」的测试。起因是结构断言骗了我一次：第一版
> `ScopeMissingRowDedupeTests` 只检查「源码里 `liveUmos` 出现在过滤之前」，
> 而变异「去掉过滤、留着未使用的 `liveUmos` 变量」**没被杀死** ——
> 结构断言恰好漏掉「变量存在但不参与计算」。

### `advance_message_clock` 压缩摘要 + 纯图片轮后漏判 `/reset`（F-9）

设计 `dev/docs/archive/design_f9_reset_detection_v0_4_5.md`，实施报告
`dev/docs/archive/IMPLEMENTATION-2026-11-24-fix-v0_4_5.md`。
（待办原件 `dev/docs/archive/TODO-F-9-reset-detection.md` 已在 0.4.4 收尾时从计划原件拆出，本轮兑现并归档。）

**触发需要四个条件同时成立**：① 会话已进行多轮且启用了 `sticky` / `cooldown` /
`delay`；② `llm_compress` 把历史压到只剩 **1 条摘要**（`context_count == 1`）；
③ 就在这一轮用户发**纯图片 / 语音 / 空文本**（`prompt == ""` → `visible == 1`），
落盘 `last_visible_count = 1`；④ **紧接着下一轮** `/reset`（`context_count == 0`）。

此时旧判据 `raw_context_count == 0 and prev_visible > 1` 看 `1 > 1` 为假，
**漏判清空**，旧会话时钟被新对话整个继承。实测（`last_activated = 21`、旧时钟 23）：

| 字段 | 表现 | 可恢复性 |
|---|---|---|
| `delay` | 新对话第 1 轮 `clock = 23 >= 20`，**开局立刻解锁** | ❌ **不可逆** |
| `sticky` / `cooldown` | 多存活 / 多压制 2 轮后自然过期 | ✅ 可恢复 |

> 顺带修正 `COMPATIBILITY.md` §5.2 的一处**不准确表述**：原注写「多存活一轮，
> 下一轮自然收敛」，方向对但轮数估少了（实测 sticky 多活 2 轮），且**完全漏了
> `delay` 视角** —— `delay` 不是收敛，是一次性跃迁后不可逆。

**修复**：`sessions/<sha256>.json` 新增**可选**整数字段 `last_context_count`
（原始 `len(contexts)`，不折本轮 prompt），判定改为：

```
prev_ctx >= 0  →  is_reset = (context_count == 0 and prev_ctx >= 1)
prev_ctx <  0  →  is_reset = (context_count == 0 and prev_visible > 1)   # 老文件回退
```

- **不升 `schema_version`、无迁移脚本**：0.4.5 之前的 session 文件没有该键，
  读不到时退回旧判据，行为与升级前完全一致。`save_session_state()` 本就没有
  字段白名单（直接 `_write_json(state)`），写入侧只需多一行。
- **`max_turns=0` 无历史模式不被误伤**：该模式 `prev_ctx` 恒为 0，`0 >= 1` 为假，
  时钟继续 `1 → 3 → 5` 递增。这正是**不能**用 `prev_clock > 1` 代替的原因 ——
  那会让无历史模式从第 2 轮起每轮都误判成清空，定时效果全部失效。
- **脏值安全**：`last_context_count` 是字符串 / `NaN` / `Infinity` / 负数时，
  `safe_int()` 统一归 `-1`，退回旧判据，不抛异常。
- **恢复分支（字段被写坏的兜底）刻意不引入 `prev_ctx`**：那条路径用
  `floor = max(prev_clock, last_visible_count, max_last_activated)` 判 `floor > 1`，
  本身就比 `prev_visible` 稳。F-9 场景下即使某字段坏了，只要 `prev_clock`（23）或
  `max_last`（21）任一合法 `floor` 仍 `> 1`，复位照常触发；唯一能让 `floor == 1`
  的组合是「`message_clock` 也坏了 且 `entries` 里没有任何 `> 1` 的旧计时记录 且
  `prev_visible == 1`」—— 到那一步已不存在可泄漏的旧时钟。再叠一个可能同样不可信
  的 `prev_ctx` 只增加分支，不增加正确性。

**仍未覆盖的残余边界**：会话只产生过 `1` 条可见消息就立即 `/reset`、且 session
文件是 0.4.5 之前写的（缺 `last_context_count`）—— 仍走旧判据、仍漏判一次，
定时器多存活一轮后自然收敛。已写进 `COMPATIBILITY.md` §5.2。

**测试 1409 → 1417**（`tests/test_bug10_monotonic_clock.py` 新增 8 项：6 条纯函数
边界 + 2 条 Hook 端到端）。**5 条变异全部 KILLED**：

| 变异 | 被杀的测试 |
|---|---|
| M1 读侧禁用新逻辑（回到 0.4.4 判据） | `test_reset_detected_after_single_summary_plus_image_turn` |
| M2 门槛 `>= 1` 写成 `>= 0`（误伤无历史模式） | 2 条 `max_turns=0` 测试 |
| M3 改用 `prev_clock > 1`（设计文档警告的错误改法） | 2 条 `max_turns=0` 测试 |
| M4 写侧漏掉 `last_context_count` | 2 条 Hook 端到端测试 |
| M5 删掉老 session 回退分支 | `test_legacy_session_without_last_context_count_keeps_compat` |

> 变异验证时的一个坑：设计文档原始给的 4 条测试里，**只有第 1 条是有效判据**。
> 后 3 条我用**改前代码**跑就已经是绿的（`prev_visible = 1` 时旧判据 `1 > 1` 本就是
> False，新旧结论恰好相同），它们只能防回归、不能证明修复生效。所以额外补了
> `test_max_turns_zero_mode_is_distinguishable_from_real_reset` —— 这是**新旧两套
> 逻辑结论相反**的唯一场景：同样 `context_count = 0` + `visible = 1`，上一轮
> `last_context_count == 0` 判否、`== 1` 判是。

## 0.4.4 — 2026-11-24

### 红队终审计划第二 / 第三梯队修复（9 项，按真实触发率重排）

实施报告 `dev/docs/archive/IMPLEMENTATION-2026-11-24-fix-plan-v0_4_4-tier2.md`。

**执行顺序不是按改动行数排的**，而是先用 39 本真实世界书、9608 个条目跑了
触发率探针，再按「真实命中数」排：

| 项 | 真实触发（9608 条目） | 原计划排序 |
|---|---|---|
| **F-13** | **622 条 = 6.47%** | 第 6 |
| F-14 | 不适用（安全加固） | 第 5 |
| F-10 / F-17 / F-5 | **0 条 = 0%** | 第 1 / 2 / 7 |

计划原件把三个零触发项排在最前、把唯一有真实命中的 F-13 排在第 6，
按行数排序会让「最有价值的修复」最后才落地。以下按重排后的顺序。

- **匹配测试「展开全部」按钮按真实裁切判据出现（F-13，真实命中 6.47%）**：
  `.mt-content` 是 `max-height:72px` / `line-height:17.6px`，恰好 4 行可见，
  但旧判据只看 `chars > 200`。真实语料里 9608 条有 **622 条（6.47%）**属于
  「短但多行」——明明被裁掉第 5 行却没有展开按钮。补上
  `|| content.split("\n").length > 4`。

  真机实测（43 个生效条目，匹配一段含专有名词的历史消息）：
  **`clipped=true` 却 `hasBtn=false` 的条目 0 个，反向误报也是 0 个**。
  被修复的典型样本：`变量列表` 137 字 / 6 行、`TavernDB-ACU-*` 60 字 / 6 行。
  点击验证：`展开全部 → 收起`，内容高度 72px → 106px，再点回到 72px。

  字符阈值**保持 200 不变**。实测面板宽 804px、每行约 60 字，4 行≈240 字，
  200 已经是偏保守的下界；原评审里我提过的「降到 120」是错的，会让根本
  不会裁的条目凭空多一排按钮。

- **500 兜底不再回显宿主机绝对路径（F-14）**：`str(OSError)` 形如
  `[Errno 13] Permission denied: 'C:\Users\<name>\...'`，多用户 Dashboard 上
  属信息泄露。原报告说 5 处，实测 **4 处**（`main.py` 保存 / 删除 / 导入 /
  导出），`api_export` 早已自行处理。抽公共 `_safe_server_error()`：
  `OSError` 只取 `strerror`，其余只给异常类型名，完整 traceback 仍进日志。

- **`settings.json` 运行期损坏时退回最后一次成功落盘值（F-4）**：
  `set_damaged_settings_fallback()` 全仓只在启动损坏分支被调用一次，
  `save_settings()` 从不刷新它 —— 于是运行期手滑改坏文件后 `get_settings()`
  退回模块默认值，**用户关掉的 `enabled` 会静默变回 `True`**。
  改为落盘成功后 `self._settings_fallback = copy.deepcopy(merged)`，
  同时把该方法的 docstring 从「仅在损坏期间生效」改成「最后一次已知有效
  的配置」——只改代码不改注释，下一个人读到的就是错的。

- **`group_damaged` 时主视图文案不再自相矛盾（F-11）**：徽章已显示
  「分组文件损坏（已停用）」，但 `#bookMeta` 仍按 `scope_source === "group"`
  二元判断，写「范围由本书设置 · 全局」。

  真机实测（临时把 `groups.json` 写成非法 JSON 后重载）：修复前
  `123 条目 · 范围由本书设置 · 全局`，修复后
  `123 条目 · 范围由分组决定 · 分组文件损坏（已停用）`，与徽章一致。
  测试后已按 SHA256 校验还原 `groups.json`。

- **`blocked_truncated` 使用独立词条（F-19）**：它复用了
  `matchTest.truncated`（「内容过长，已截断」），而真实含义是
  「未生效明细条数过多，只显示前 N 条」——两件不同的事。新增
  `matchTest.blockedTruncated`（中英各一条），渲染时带上 `MT_BLOCKED_LIMIT`。

- **空书状态一并禁用 `#bookScopeBtn` / `#entryMultiBtn`（F-20）**：
  这两个按钮读 `state.activeBookId`、操作当前书的条目选择集，没有书时仍可点，
  只会弹空弹窗或点亮多选栏却没东西可选。「有书 / 无书」两态改用同一份
  id 清单（`newEntryBtn` / `bookScopeBtn` / `entryMultiBtn`）维护。

- **普通 ST 条目不再回退读 `extensions.position`（F-10，真实触发 0%）**：
  第三方工具常在扩展字典里留无意义的 `position` 残留值，回退读它会把完全
  正常的条目误标成「position 不生效」。这与 0.4.3 P2-9② 修的
  `tavern_only_signals()` 是**两处独立口径**，那边守住了这边没守。

  守卫不能直接用 `character_book_entry`：书级声明为 ST、但单条条目长得像 V2
  （有 `keys` / `secondary_keys` / `insertion_order`）时，运行时
  `entry_position()` 仍然读扩展值。我第一版就写成 `not character_book_entry`，
  当场把 `test_v2_position_and_scan_depth_survive_freezing` 打红
  （V2 的 `position: 4` 掉成 ST 默认的 0）。最终守卫是
  `not (character_book_entry or looks_like_character_book_entry(data))`。

- **顶层 `position` 是纯空白时按空值归一（F-17，真实触发 0%）**：
  `None` / `""` / `"   "` 三者都是「用户什么都没填」，只认前两者是纯粹的
  不一致；而且 `merge_edited_entry()` 早已把纯空白当「恢复默认」，两边口径
  必须一致。新增 `_position_value_is_blank()`，`normalize_entry()` 与
  `_field_is_default()` 共用。**刻意不包含 `0` / `False`** —— 那是合法枚举。

- **非法 `extensions.position` 现在能被编辑器保存清掉（F-5，真实触发 0%）**：
  原书 `extensions.position = "garbage"` 时，`normalize_entry()` 把它归一成
  默认值，`original_numeric` 也是默认值，用户提交同一个数字就落进
  `elif unchanged: pass` ——**编辑器里看着改好了，磁盘上没动**。改为检测
  原始扩展值是脏值时一律不算「未变」，走写入分支覆盖掉它。

#### 明确不做的 4 项（理由已写进计划原件）

- **F-6**（独立 V2 书口径）：真实数据 **0/39 本**触发；要改四个核心函数
  （0.4.2~0.4.3 五轮修复的主战场），并拆掉「书级格式必须由调用方显式传入」
  这条刻意建立的契约。
- **F-15**（多行关键词跨行吞并）：**报告方向与真实数据相反**。真实数据里
  `\n` 位于 `[...]` 字符类内部、是正则语义的一部分，当前被误切成 3 段而失效；
  按报告「遇 `\n` 就切分」改会**加重**问题。
- **F-16**（纯空白口径统一）：会改变 `count_visible_messages()` → 影响
  sticky / cooldown / delay 的 `elapsed` 计算，属**行为变更**而非纯 bugfix。
- **F-18**（`save_book()` 自愈）：WebUI 写接口全部先经 `get_book()`，
  绕过 API 直调 `save_book()` 只有测试才会做；`need_probe` 逻辑已存在。

`tests/test_fix_plan_v0_4_4_tier2.py::RejectedItemsTests` 锁住这 4 项的
依据没有失效，防止将来因为「代码没动」被误当成漏做。

**测试 1382 → 1409（新增 `tests/test_fix_plan_v0_4_4_tier2.py` 25 项 +
`tests/test_main_api.py` 2 项），10 条变异全部变红。**

#### 发布前清理

- **版本号补齐**：`README.md` 的「当前版本」与安装包文件名仍是 `0.4.3`，
  `dev/docs/COMPATIBILITY.md` 开头也从 0.4.3 改到 0.4.4 —— 源码 `metadata.yaml`
  与 `DEVELOPMENT_STATUS.md` 早已是 0.4.4，只有文档没跟上。
  文件内其余 `0.4.3` 均为「0.4.3 起」的历史变更标记，**刻意保留**。
- **`tests/test_fix_plan_v0_4_4_tier2.py` 的 5 处未关闭文件句柄**：
  `io.open(...).read()` 把文件对象交给 GC，`unittest` 下会刷 5 条
  `ResourceWarning: unclosed file`。改为 `Path.read_text(encoding="utf-8")`，
  顺带移除因此不再使用的 `import io` / `import json`。
  验证：`python -W always::ResourceWarning -m pytest -q` → 零警告，1409 passed。

### 红队终审计划第一梯队修复（7 项）

计划原件 `dev/docs/archive/fix_plan_v0_4_4.md`，实施报告
`dev/docs/archive/IMPLEMENTATION-2026-11-24-fix-plan-v0_4_4-tier1.md`。
计划基于 1322 项测试基线，而实际基线已是 1359 项 —— 21 项**逐条用可执行探针复现**后确认
**全部仍成立**（无一条误报），再按风险分梯队实施。

- **弹窗在矮视口下完全无法操作（F-1）**：`.modal` 只有 `overflow:hidden`，
  内容高 789px 而 1080p Dashboard 的 iframe 可用高仅 712px —— 真机实测弹窗**上下各溢出
  39px**，且 `scrollHeight == clientHeight` 意味着**根本滚不了**，顶部标题与底部「保存」
  同时不可见。改为纵向 flex + `max-height:90vh`，新增 `.modal-body` 让主体自己滚，
  标题与底栏固定（`min-height:0` 是让它真能滚的必要条件）。
- **抽屉改动被全屏编辑静默覆盖（F-2）**：抽屉的「顺序 / 概率」由 blur / change 排进
  `drawerSaveChain` 串行队列，用户改完直接点「全屏编辑」时那笔保存还没落盘，而
  `openEditor()` 用的是 `state.entries` 里的旧快照 —— 编辑器保存后把抽屉改动静默覆盖回旧值
  （实测：顺序 100 → 250，改完正文保存后又变 100）。现在先 `await drawerSaveChain` 再开编辑器，
  附切书守卫与 `finally` 复位按钮。
- **已绑定但不在候选列表的 UMO 看不见也取消不掉（F-3）**：人格维度早有 `initialMissing`
  占位机制，会话维度漏做了（实测 `initialMissingTargets` 计数 0 而 `initialMissing` 计数 2）。
  现在同样在打开弹窗时快照、在已知列表之前渲染可勾选的占位行（标红 + 「已不在候选列表，仍生效」），
  新增 `scope.targetMissing` 中英词条。
- **分组菜单按钮被长人格名挤出可视区（F-7）**：`.group-meta` 无任何宽度约束，绑定 2 个长人格名
  就撑破 `.group-row`，右侧 `⋯` 被 `.lib-tree` 裁切 → **分组菜单再也打不开**。
  改为 `min-width:0;max-width:65%;flex:0 1 auto` + 菜单按钮 `flex:0 0 auto`，
  徽章被截断后完整范围改由 `title` 给出。
- **`excludeRecursion` 死条目抢走延迟层级（F-8，数据级漏激活）**：这种条目永远不可能被递归
  触发，但它声明的 `delayUntilRecursion` 会占掉一个 pending level，活条目就少扫一轮。
  实测死条目 `=1` + 活条目 `=2` 时，活条目**直接漏激活**（`activated` 只有 `['0']`）。
- **折叠分组下搜索命中显示「0 本」（F-12）**：`filteredLibRows()` 无条件跳过折叠分组，
  搜索命中时书被藏起来，底部分页栏写「0 本」而分组行里的命中数写着 N 本，两边自相矛盾。
  改为只有「纯筛选、无搜索词」时才尊重折叠。*这是 0.4.4 折叠功能自己引入的新交互缺陷。*
- **README 的 32K 预算档位是孤例（F-21）**：README 写 `12000~16000`，
  而 `i18n.js` / `_conf_schema.json` / `COMPATIBILITY.md` 三处都是 `8000~12000`。3:1 改正。

#### 明确不做的 3 项

- **F-6（独立 V2 书口径分裂）**：真实数据 **0/39 本**触发；修复要改
  `normalize_entry` / `tavern_only_signals` / `set_entry_disabled` / `entry_enabled_authority`
  四个核心函数，而它们正是 0.4.2~0.4.3 五轮修复的主战场，还会拆掉「书级格式必须由调用方
  显式传入」这条刻意建立的契约。**收益 0 × 拆契约 = 不做**（论证已写进计划原件 §F-6）。
- **F-15（多行关键词跨行吞并）**：**报告方向与真实数据相反**。真实数据里 2 个命中都是
  「`\n` 位于 `[...]` 字符类内部、是正则语义的一部分」，当前被误切成 3 段而失效；
  按报告「遇 `\n` 就切分」改会**加重**问题。且即使不切分该正则本身也不匹配。
- **F-16（纯空白口径统一）**：会改变 `count_visible_messages()` → 影响 sticky / cooldown / delay
  的 `elapsed` 计算，属**行为变更**而非纯 bugfix，需单独立项。

**测试 1359 → 1382（新增 `tests/test_fix_plan_v0_4_4_tier1.py` 23 项），16 条变异全部变红。**

> 第二 / 第三梯队 13 项的逐条实测、判断与可直接落地的修复代码见
> `dev/docs/archive/PLAN-REVIEW-2026-11-24-v0_4_4-tier2-3.md`（已归档）。
> 其中 9 项已实施（见上方「第二 / 第三梯队修复」段），**仅 `F-9` 未做**，
> 其完整待办已拆到 `dev/docs/archive/TODO-F-9-reset-detection.md`（**0.4.5 已完成并归档**）。
> F-9 要注意：报告写「若 `session_state` 存在 `last_context_count` 则优先用它」，
> 但实测该字段**全仓不存在** —— 它不是补一个分支，而是新增持久化字段 + 两处写入 + 老 session 迁移。

### 分组折叠 / 书库面板折叠状态现在跨刷新保留

以前每次刷新都会回到「全展开」。原因是插件 View 跑在
`sandbox="allow-scripts allow-forms allow-downloads"` 的 iframe 里，**没有
`allow-same-origin`** → `window.origin === "null"`（不透明源），于是六种浏览器端
存储全部抛 `SecurityError`：

| 方式 | 实测结果 |
|---|---|
| `localStorage` / `sessionStorage` | `SecurityError` |
| `document.cookie` | `SecurityError` |
| `indexedDB` / `caches` | `SecurityError` |
| `window.name` | 可写，但 **F5 与「切菜单再回来」后都被清空**（iframe 被销毁重建）|

宿主的 `AstrBotPluginView` 也没有任何存储 API（成员只有
`apiGet` / `apiPost` / `upload` / `download` / `get/onContext` / `subscribeSSE` 等）。
所以唯一的跨刷新途径就是服务端文件。

- **新增 `ui_state.json`**（`plugin_data/<插件>/worldinfo/` 下），存
  `collapsed_groups` 与 `lib_collapsed`。启动后懒读一次，之后全在内存。
- **新增 `GET /ui_state` + `POST /ui_state/save`**。写入是**整份替换 + 立即原子
  落盘**（几百字节，`mkstemp` → `fsync` → `os.replace`），所以内存与磁盘永远一致，
  插件重载与进程崩溃都不会丢已确认的状态。
- **前端抖动 500 ms**：连折 5 个分组只发 1 个请求。抖动放在前端而不是后端，
  是因为 `Main.terminate()` 刻意不阻塞卸载（见其 docstring），后端计时器在重载时
  无处 flush，反而会丢一整批。
- **`ui_state.json` 刻意不进 `_PROTECTED_ROOT_FILES`**：它是纯展示偏好，不是用户
  数据。不在保护列表里意味着损坏时自动**静默重来**（不进 `damaged_files()`、
  不打 warning、写入不抛 409、下次写入自愈）。放进保护列表会让「点一下折叠」
  收到「分组数据损坏」的 409，语义彻底错位；因此也不能塞进 `groups.json`。
- **写盘失败只把 `persisted` 置 false**，不抛异常也不弹提示 —— 内存已是运行时真源，
  UI 偏好写不进去不值得打断用户，但字段诚实。
- **字段白名单**：只接受 `version` / `collapsed_groups` / `lib_collapsed`，未知键返回 400，
  避免客户端把文件当永久垃圾桶。
- **已删除分组的 id 在发送前剔除**（前端用 `state.groups` 过滤），否则
  「建组 → 折叠 → 删组」会让文件无限增长。
- **筛选器优先于折叠记忆**：勾筛选器时该分组自动展开，并把这个「展开」也持久化 ——
  否则取消筛选后它又收回去，用户会觉得折叠状态在乱跳。
- 顺手把 `bindRail` 里两处「从导轨展开书库」也纳入持久化（原先只改了内存）。

### 记住上次打开的世界书（含分组折叠的冲突处理）

刷新后回到上次打开的那本书；那本书已经不在了就**静默回退**到「选列表里第一本」
（原逻辑），不报错、不弹提示。

`ui_state.json` 新增 `active_book_id` 字段。后端**不校验书是否存在** ——
那会让 `ui_state.json` 与 `books/` 两个文件耦合，而且外部删书期间会把整份 UI 状态
判成无效。「这本书还在不在」归前端（它手里有 `books` 列表），不在就忽略。

**与分组折叠的冲突**：如果上次打开的书藏在折叠的分组里，只看折叠会得到「书库 0 个
高亮」—— 标题与条目表全对，但左侧定位不到当前书。最终选定：

- **展开当前书所在的分组**（让折叠让位）。用户上次打开的就是这个组里的书，说明他
  在意它；折叠多半只是浏览时的临时动作（VS Code 的 "Reveal in Explorer" 同样会
  自动展开路径）。
- **但只展开内存，不回写文件**。于是两者能共存：下次打开别的书时该分组照旧折叠
  （用户的设置一直有效）；下次还是打开这个组里的书，就再展开一次。

> **实施中抓到一个我自己犯的错**：第一版 `revealActiveBookGroup()` 确实没在函数内
> 写盘，但它改的是 `state.collapsedGroups` —— 而保存 payload 读的正是这个集合。
> 于是用户切一本书就触发保存，把「临时展开」永久写进文件，折叠设置被吃掉。
> 真机实测确认：`collapsed_groups` 从 `["dd32..."]` 变成 `[]`。
> **修法**：把「用户真实折叠意图」(`userCollapsed`) 与「当前渲染状态」
> (`collapsedGroups`) 分离，只有用户主动操作（点分组行 / 点导轨 / 勾筛选器）才
> 同步两个集合，payload 只读 `userCollapsed`。

四个真机场景已逐项验证：组内书 + 折叠 → 刷新后展开且高亮 1、文件仍记折叠；
切到顶层书后折叠记录不丢；再刷新 456 恢复折叠且新书高亮可见。

**测试 1348 → 1359（新增 11 项），17 条变异全部变红。**

> 折叠状态是**安装级全局**的（`ui_state.json` 不区分用户）。影响面极小：折叠只是
> 视觉状态，不隐藏任何数据，别人点一下就展开。

**测试 1318 → 1348（新增 `tests/test_ui_state.py` 30 项 / 17 subtests），8 条变异全部变红。**

## 0.4.3 — 2026-11-23

> **本节只记 `0.4.3` 这一版的改动。** 之前那一轮开发（`metadata.yaml` 还写着
> `0.4.2` 时做的三轮外部审核、BUG-10 单调消息时钟、V2 书级格式单一事实源、
> 设置默认值复核）单独记在下面的「0.4.2」段，不再混进本节。
>
> `0.4.2` **从未单独发版**：它的全部内容随 `0.4.3` 第一次出货，所以两段的改动
> 出现在同一个安装包里。分两段写只是为了各自可读、可追溯。
>
> 各段的「测试 X → Y」是**该段自己的增量**，X 不一定等于上一段的 Y。
> 这个版本出货时的总数见本节末尾「测试（0.4.3 最终）」：
> **1318 passed / 4 skipped**。
>
> **本版已封版。** 后续改动请升到 `0.4.4`，不要继续往本节追加。

### 仓库结构：`docs/` + `testdata/` 合并为 `dev/`

两者本质同类 —— **只在本机、不进 git、不进 zip**，合并后仓库规则简化为两句：

- `tools/` —— 随包发货的只读脚本；
- `dev/` —— 不发货的本地资料（文档 + 世界书 + 复现脚本）。

```text
dev/
├── README.md        # 目录说明、世界书使用约定、BUG-10 复现用法
├── docs/            # 原 docs/ 整体下移（AI_HANDOFF / COMPATIBILITY / DESIGN / …）
│   ├── archive/     # 历史快照，路径不随本次调整改写
│   └── assets/
├── worldbooks/      # 原 testdata/worldbooks（第三方同人内容，禁止分发）
└── repro/bug10_repro.py
```

收益：`.gitignore` 与 `tools/package.py` 各少一条排除项；`dev/` 一个名字就能说明
「这是不发货的本地资料」。

`.gitignore` 仍拆三条是有意的：

```gitignore
dev/worldbooks/   # 永久排除：第三方版权内容
dev/repro/        # 永久排除
dev/docs/         # 单独一条：将来想把交接文档纳入版本控制，只删这一行
```

避免出现「想提交 docs 结果把 38 MB 世界书一起提交」。

**不改写 `dev/docs/archive/` 里出现的 `docs/...` 路径** —— 那是历史审核记录，
改路径等于篡改快照。活文档（`dev/docs/*.md`）、`README.md`、`CHANGELOG.md`、
`core/`、`main.py`、`tests/`、`tools/` 里的引用已同步更新。

同时调整：`tests/test_packaging.py` 与 `tests/test_audit_2026_11_23_v0_4_2.py`
的排除断言由 `docs` / `Docs` 改为 `dev` / `Dev`（大小写折叠用例同步）。

### 第三方全量审计修复（P1×7 / P2×15 / Low×8 / 文档×6）

审核原件 `dev/docs/archive/audit_report_v0_4_3.md`，实施报告
`dev/docs/archive/IMPLEMENTATION-2026-11-24-audit-v0_4_3.md`。**每一条都先用可执行探针复现**，
36 项全部成立（无误报），然后按「同文件 / 强关联」配对实施，避免同一段代码
改两遍。

#### 并发与引擎

- **`regex` 兜底探测的竞态**：`_REGEX_FALLBACK_PROBED` 原先在 `import regex`
  **之前**就置位。`import` 会释放 GIL，此时匹配测试的工作线程若能进来，会看到
  「已探测」却拿到 `None`，它那次编译失败随即被 `lru_cache` **永久缓存** ——
  此后同一条 pattern 永远编译失败。现在改为双检锁，且**引擎赋值完成后**才置位
  `PROBED`。计数 `_REGEX_FALLBACK_RESCUED` 的 `+=` 与 `configure_regex_cache()`
  共用同一把锁，重建缓存时同步清零（否则会报出 `rescued > misses` 这种不可能的
  诊断数据）。
- **正则字符类内的 `/`**：`/[a/,]/i` 原先会在字符类里的 `/` 处提前闭合，被逗号
  切成两段无效字面量。两个扫描函数都补了字符类跟踪。

#### 契约与数据正确性

- **人格取值 fail-closed**：第三方 runner（`req.conversation is None`）回查会话
  人格时，若数据库报错，原先吞错后继续取默认人格 —— 等于把一个**未知归属**的
  会话按默认人格处理，默认人格的专属世界书会被注入进去。现在直接放弃本轮人格
  绑定。
- **`scope` 两处不变量**：`default_scope()` 的回退分支原手写两键字典，破坏
  「恒定四键」；`normalize_scope()` 只认 `dict` / `list`，冻结视图会被静默降级成
  「全局 + 全部人格」（fail-open）。两处都改走 `normalize_scope()` 与
  `Mapping` / `(list, tuple)`。
- **同 uid 条目互相干扰**：扫描内部状态原以 `(book_id, uid)` 为键，同一本书里
  两条同 uid（第三方导出常见）会互相覆盖 —— 首条激活后收尾清理会连带删掉第二条
  的未命中记录，候选 / 激活 / 未命中三者恒等式不成立，递归里还会错误跳过第二条。
  内部改以 `source_index`（位置，天然唯一）为键，`miss_report` 对外键不变。
- **消息时钟的 `/reset`**：旧会话升级或时钟字段损坏时走恢复分支，原先绕过
  `/reset` 判定，清空对话后旧定时器会串进新会话。现在补上判定，但**只在拿到
  真实 `context_count == 0` 时才判清空** —— 该分支的历史计数本身不可信，
  `visible <= 1` 区分不了「截断」与「清空」。
- **书名 / 位置 / 标识**：纯空白书名不再退化成随机 16 位 hex；改
  `extensions.position` 时顶层旧字符串同步更新；编辑已有条目不再把包装层的
  `0#2` 这类去重后缀写回源 JSON；前导零 UID（`"01"`）保持字符串，不再 `int()`
  成 1 与已有的 `"1"` 撞车。

#### 静默吞错与前后端半对齐

- **批量启停的「假成功」**：后端对已删除 / 文件损坏的书返回 200 + `skipped`，
  前端只读 `changed`，于是全跳过时也弹「已启用 0 本」且不刷新损坏横幅。现在
  按 `skipped` 出准确文案并刷新横幅。匹配测试遇到损坏书时同样刷新。
- **匹配测试的人格过滤只做了一半**：逐行渲染过滤了，但分组计数、三态复选框、
  点分组全选仍遍历全部成员 —— 勾一下分组就会把当前人格看不见的书静默塞进请求。
  现在抽成 `mtGroupMembers()` 作为唯一来源。
- **设置项口径**：`max_import_mb` 缺 `min=1`、四个整型项未取整（输 `3.5` 直接
  400）；`books/toggle` 不幂等（已是目标状态的书也写盘、清缓存、虚报 `changed`）；
  `default_scope_umos` 不校验元素类型；schema 说「越界夹到边界」而实现是「低于
  下界回退默认」。四处统一。
- **弹窗与抽屉**：宿主不提供人格接口时，已绑定人格被误标红且空态文案与实际原因
  不符；已删除人格取消勾选后经搜索重绘就再也勾不回来；慢网下先开 A 再开 B，
  A 迟到的响应会把 B 替换掉；抽屉「启用 / 常驻」的「已保存」闪在「顺序 / 关键词」
  旁；键入后 400ms 内撤回按钮是灰的；条目已落盘但列表刷新失败被报成「保存失败」；
  拖拽失败且刷新也失败时界面停在服务端并不存在的状态；单本开关写的是已被
  `refreshBooks()` 替换掉的旧对象。

#### 低危与文档

- `"entries": null` 三处兜底、禁用书 / 禁用条目不参与扫描深度、`move_books()` 去重、
  `book_applies_to_target()` 先 strip UMO、`list_targets()` 深拷贝、清 2 处未使用
  导入、**导出 ZIP 改原子写**（原先直接写会先截断用户上一次的导出）、
  `merge_edited_entry()` / `build_export()` 兼容冻结视图。
- **清理 33 对未引用的 i18n 死键**，并新增 5 条（批量启停的部分成功文案 2 对、
  人格接口不可用 1 对）。独立静态扫描复算得到同一份 33 条清单，逐条一致。
- 书库 `.book-sub` 改 `nowrap`：行高被分页装箱写死为 50px，折行会让算出来的
  每页条数溢出（原先只挡住了「单个长徽章」，挡不住「人格徽章 + 酒馆徽章」同时出现）。
- **打包器顺手加固**：实施过程中曾把一次性验证脚本 `_race.py` 误打进 ZIP。`tools/package.py` 现在排除**根目录** `_` 开头且非 `__` 开头的 `.py`（`_conf_schema.json` / `__init__.py` 不受影响，子目录里的正常代码也不动），`tests/test_packaging.py` 有断言锁住。
- 文档漂移 6 处：README 补本版三项用户可见特性；`DESIGN.md` 补两条漏记路由、
  区分 Hook 主线程与匹配测试工作线程的并发语义、修正测试文件数、补 `regex` 兜底、
  删掉一行重复；`DEVELOPMENT_STATUS.md` 同步打包排除清单与 UMO 状态。

#### 用户复核发现的 2 处半修补 + 4 项遗漏

上一版交付后用户自行复核，确认两项**只修了一半**、四项宣称已修但实际未动或口径不准。
全部成立，已补完。

- **P1-6 半修补**：`openScope()` 写的是 `const seq = modalOpenSeq`（快照），
  而 `openMatchTest()` 用 `++matchTestOpenSeq`。快照写法能挡住「点范围 → 点设置」，
  但挡不住「点书 A 范围 → 点书 B 范围」：两次点击拿到同一个令牌，A 先返回时通过
  检查、打开弹窗并把令牌 +1，反而让用户最后点的 B 被丢掉。改为前置自增。
- **L-8 半修补**：`build_export()` 外层判据仍是 `isinstance(raw_document, dict)`，
  而 `MappingProxyType` 不是 `dict` 子类 —— 冻结视图源文档直接落进 `else: {}`，
  我上一版加的 `except TypeError: _thaw(...)` 成了**不可达的死代码**。
  实测 `source_document=MappingProxyType({"extra": 1, "entries": {}})` 导出为
  `{"entries": {}}`，顶层字段丢失。判据改为 `Mapping`。
- **L-7 后半**：`copyEntry` / `deleteEntry` 的 loading 守卫做了，但**条目批量按钮的
  防重入没做**。`patchSelected()` 连点两下发两次 `entries/bulk`，两次都基于同一份
  旧快照，后一次覆盖前一次。新增 `state.bulkBusy` 标志 + `finally` 复位
  （放 `finally` 是必须的：失败路径不解锁会让按钮在一次网络错误后永久失效）。
- **L-8 后半**：`core/field_spec.py` 的 `position.defaults` 零消费者，未删。
  它只有 ST 默认值（`0` / `before_char`），留着会让读到的人误以为 V2 的
  `after_char` 也算默认。已删除。
- **P2-4 边界（承认，不改代码）**：两条同 `(book_id, uid)` **都未命中**时
  `miss_report` 仍会覆盖。因为 `parse_worldbook()` 的 `_resolve_unique_uid()`
  会给重复 uid 加 `#N` 后缀（实测 `['1', '1#2']`），生产路径不会出现；
  彻底修需把 `miss_report` 公开键改成 `source_index`，会破坏匹配测试面板的返回体结构，
  收益与代价不成比例。已在报告里记为已知边界。
- **两处文本**：`core/parser.py` 新注释插入后旧注释没删（连续出现两遍）；
  `DESIGN.md` 测试文件数 44 → 45。

**测试 1231 → 1289（新增 58 项）。**

#### 分诊定案补修（`dev/docs/archive/fix_plan_v0_4_3_triage.md` & 异议裁决）

针对二审分诊单 22 项逐条实测与异议裁决后，落地真实可达缺陷与零风险加固，不触碰生产不可达或会破坏既有契约的第三梯队边界：

- **P2-9（3 子项全修，含回归消除）**：① 消除上一轮 P2-8 引入的普通 ST 书 `extensions.position` 误报回归（限定 `is_v2`）；② `_field_is_default()` 与前端 `fieldIsDefault()` 统一改用 `numeric_position()` 数值比对，消除 V2 `before_system` / `" 1 "` / `"+1"` 假阳性；③ 覆盖 `True` / `False` / `3.5` / `[]` / `{}` 等非字符串脏 `extensions.position`，同时保留 `None` / 空串 / 纯空白作为未配置（维持 F-3 顶层回退契约）。
- **P1-1（`groups.json` 损坏数据级 fail-closed）**：`groups.json` 处于损坏态时，原挂有分组的书籍不再静默回落到 `book_scope`（避免限域书泄漏到全局），而是直接产出 `mode="selected"` + 空 `target_umos` 的数据级 fail-closed 范围并标注 `分组文件损坏（已停用）`，不把安全兜底挂在展示字段上。
- **P1-2（V2 `position` 合并清理）**：`merge_edited_entry()` 将 V2 位置写入 `extensions.position`（2..7 或无法解析值）时同步弹出顶层旧字符串/数字，避免导出自相矛盾或旧值复活；纯空白字符串按恢复默认清空两处存储。
- **P1-3（恢复设置负数 400 校验）**：移除设置弹窗整型项的 `Math.max(floor, ...)` 前端夹紧，保留 `Math.trunc()` 取整，让误输负数直达后端 `_validate_settings_payload()` 返回明确 400 提示。
- **P1-4（收窄版拖拽失败回滚）**：补齐 `moveBookNear()` 与 `reorderGroup()` 的前置快照及 `try/catch` 兜底，并在 4 处跨组/排序回滚分支统一恢复当前打开书 `state.book` 的分组与生效范围。
- **P2-1 / P2-2 / P2-3 / P2-4 / P2-7**：`set_entry_disabled()` 与 `entries/bulk` 按有效布尔语义判定无变化（不污染缺省键 ST 源 JSON、不误清活跃定时器）；`save_book()` 命中 `_book_cache` 时补做 `(mtime_ns, size)` 探测，防止覆盖外部改坏的文件；空 `group_id` / `sender_id` 不再生成裸 `"群聊"` / `"私聊"` 覆盖手工备注名；`reorder_books()` 去重并紧凑重排为连续序号；`_content_to_text()` 对全空白多模态片段返回 `""`（消除 `"user: \n"` 误触发），同时对含非空片段的列表保持原 `"\n".join` 拼接不变。
- **前端细节与文档对齐（P2-12 ~ P2-16 / Low-5 / Low-8）**：`field_spec.V2_EXTENSION_KEYS` 补真子集说明注释；`multiDelete` 补 `refreshBooks()` 异常隔离；匹配测试 `renderMtOverrides()` 改用 `?? spec.fallback`、模拟人格占位项复用 `personaDisplayLabel()`；范围保存、设置保存、书库批量启停补防连点；修正 `README.md` / `i18n.js` / `DESIGN.md` / `COMPATIBILITY.md` / `AI_HANDOFF.md` 文案小漂移。

**测试 1289 → 1318（新增 30 项 / 25 subtests，`tests/test_triage_v0_4_3_resolution.py`），24 条变异全部变红。**

#### 复核补修：一项阻断级性能回归（我自己的）

用户复核发现 **实施 P1-1 时误删了 `list_books()` 里的 `_meta_cache` 写回**。

这一行不改变任何功能输出 —— 1313 项测试与 18 条变异全绿，因为所有断言都只看返回值；
但实测（真机数据副本：39 本 / 61.5 MB）：

| 状态 | `list_books()` p50 |
|---|---|
| 缓存命中（修复后） | **3.55 ms** |
| 缓存恒丢失（回归状态） | **618.09 ms** |

**174 倍**。对照 0.4.1 真机基线（Hook `total p50=34.8 ms`、`prep=5.7 ms`），
这会让每轮 LLM Hook 多付 ~615 ms —— 比冷启动还慢。已补回，并新增
`test_list_books_populates_meta_cache`：不只断言缓存非空，还断言**命中时返回同一份
`base` 对象**（单看「非空」抓不住「写了缓存但每次读都 miss」的实现）。

另修 2 处小瑕疵：`lib.groupDamaged` 被后端中文 `scope_label` 恒常遮蔽（`||` 永远
短路到中文真值，英文界面永不生效，新增词条形同虚设）；`core/parser.py` 一处注释缩进。

#### 历史遗留死代码清理（紧随封版前的最后一步）

| 项 | 处置 | 净减 |
|---|---|---|
| `core/positions.py` 的 `V2_POSITION_MAP` 与死分支 | 删（穷举 23 种取值：fallback 分支产出非默认值 0 次） | 生产 −9 |
| `core/matcher.py` 的 `_ASCII_WORD_BEFORE/_AFTER` | 搬进 `tests/test_audit_p1_fixes.py` 作旧正则 oracle | 生产 −2 / 测试 +2 |
| `core/runtime.py` 的 `build_scan_buffer()` | 删（`git log -S` 证明全历史从无生产调用者） | 生产 −8 / 测试 −12 |
| `core/parser.py` 的 `is_v2_entry` 恒真判断 | **驳回**（它管着 11 处条件，改硬编码 `True` 会把「语义答案」换成「依赖 20 行外前置条件」） | 0 |

`_ASCII_WORD_BEFORE` / `_AFTER` 归档里曾有一条「刻意保留、不要误删」的裁决，
理由是「被测试引用」—— 本轮判定**该理由不成立**：那 2 个常量在测试里的角色是
「旧正则 oracle」，把字面量搬进测试文件后断言语义一字不变（3000 例随机对拍照跑）。
反过来，留在生产模块里是负资产 —— 后人 grep「整词匹配怎么做的」很容易拿它们拼正则，
从而重新引入 0.3.9 已优化掉的慢路径（实测慢 47×）。

同时新增 `DeadSymbolGuardTests`（4 条静态防线）：锁住上述三处不得回来，并用
**通用扫描**兜底「`core/*.py` 每个顶层公开函数必须至少有一个消费者」。
通用扫描第一版是**假锁** —— 消费者范围用 `ROOT.glob("*.py")` 把根目录的变异脚本也
算进去了，脚本源码含被测符号名，于是注入的孤儿函数被判成「有消费者」，断言从不上锁。
已改为显式列举 `core/` + `main.py` + `tests/` + `tools/`。

### 正则：变长 look-behind 改用可选 `regex` 引擎兜底

匹配测试面板会对全库关键词做一次编译检查，`Stellaris_System_V3.5_Information_Age`
一书会报出 **52 条** `look-behind requires fixed-width pattern`。这不是 bug，
而是 `re` 与 JavaScript 的真实差异：V8 允许变长 look-behind，Python 标准库
硬性要求固定宽度。

```
(?<!Deep\s+Space\s+)Citadel          ← \s+ 长度不定
(?<!(?:分子|灵能|生体灵能|相位))裂解炮    ← 2~4 字不等长
```

后果比想象严重：编译失败后回退为「拿 `/.../i` 整个原串当纯文本搜」，中文对话里
永远不会出现这种字面量，因此这 52 条等于**死条目** —— 而同一份世界书在酒馆里
是正常的。实测该书 5345 个斜杠关键词中占 **0.97%**。

改为**可选增强**（`requirements.txt` 不硬依赖）：

- `re` 编译失败时才用第三方 `regex`（`re` 的超集）重试；
- **能编译的 pattern 全部仍走 `re`，行为逐字不变** —— 实测两边
  `IGNORECASE` / `MULTILINE` / `DOTALL` 位值一致（2 / 8 / 16），可直接透传；
- 没装 `regex` 时保持原有行为，但警告文案改为说清楚原因与解法；
- 实测同一本书同一个输入：**告警 52 → 0，救回 52 / 52**，否定后顾语义正确
  （`Citadel` 命中、`Deep Space Citadel` 与 `Deep  Space  Citadel` 均正确排除）。

同时：`regex_engine_info()` 暴露引擎状态，`regex_cache_info()` 增加 `engine`
字段，匹配测试返回体的 `notes.regex_fallback` 带同一份信息。**测试 1077 →
1101（新增 24 项），9 条变异全部变红。**

### 世界书绑定人格（会话范围 × 人格范围 双维度交集）

新增第三种生效依据：除「全局 / 指定会话」外，还可以按 **AstrBot 人格** 限定范围。
两个维度是**交集（AND）**关系，一次覆盖「全局 / 仅会话 / 仅人格 / 指定群 + 指定人格」
四种组合，且旧数据零迁移。

```jsonc
"scope": {
  "mode": "global",            // 会话维度：global | selected
  "target_umos": [],
  "persona_mode": "selected",  // 人格维度：all | selected（新增，缺省 = all）
  "persona_ids": ["大肥鱼"]      // 新增
}
```

**后端**

- `normalize_scope()` 恒定返回四个键。这是硬契约：`main.py` 的 `needs_persona`
  门控直接读 `persona_mode`，缺键会让绑定人格的书静默不生效。
- `validate_scope()`：`mode == "selected"` 与 `persona_mode == "selected"` 都必须
  至少选一项，否则抛 `ValueError` → API 返回 400。避免存进去一个「永不匹配」的范围。
- `book_applies_to_target()` 新增 **keyword-only** 的 `persona_id` 参数。现有 10 处
  调用（2~3 个位置参数）不受影响；写成位置参数会让 `groups_by_id` 被当成人格 ID。
- 分组语义沿用既有契约：`scope` 为 `null` **或 `""`** 都表示「整套继承书本」，
  非空对象整套覆盖。**不能简化成 `is not None`** —— 那会让 `""` 流进
  `normalize_scope()` 变成「强制全局」，组内书本自己的范围当场失效。
- 新增 `GET /personas` 只读代理：宿主没有 `persona_manager` 或查询失败时返回
  `available: false`，前端据此避免误报「人格已不存在」。

**运行时取值：三层链路**

| 层 | 来源 | 成本 | 覆盖场景 |
|---|---|---|---|
| 1 | `req.conversation.persona_id` | 0 | 本地 runner（`_decorate_llm_request()` 已把 Conversation 挂到 req 上） |
| 2 | `conversation_manager` | 1 次 DB | 仅当 `req.conversation is None`（第三方 runner 裸构造 `ProviderRequest()`） |
| 3 | `persona_manager.get_default_persona_v3()` | 0 | 会话没显式设人格、首轮对话 |

**Tier 1 拿到空 `persona_id` 时直接跳到 Tier 3，不经过 Tier 2** ——
本地 runner 的 `req.conversation` 就是 Tier 2 要查的那一行，而
`get_conversation()` 每次都查 DB 无缓存。不跳过的话，「用默认人格」这个最常见
场景每轮都白多一次 SQLite 查询。

**`needs_persona` 门控**：只有存在**已启用**且 `persona_mode == "selected"` 的书
时才解析人格。未使用本功能的用户完全不碰 persona / conversation manager，
Hook 保持原有的零 IO 快路径。

**fail-closed**：拿不到人格时，绑定人格的书**不生效**。选「放行」会让一个角色的
专属世界书在异常场景下串进别的角色，并瞬间打满预算。（Tier 3 几乎总能给出
`"default"`，所以真正的 `None` 极少出现。）

**前端**

- 生效范围弹窗重构成「会话栏 + 人格栏」两段，分组的「继承本书」从第三个 radio
  提成独立开关（继承是维度**之上**的语义，勾选时两栏整体置灰）。
- 标签渲染新增人格维度，并区分「跟随分组 · 会话 2 · 人格 1」的组合文案。
- `scope.titleChats` 文案由裸名字列表改为 `会话：{list}`（配套 `人格：{list}`）。
  **这是有意的 UI 文案微调**，用于区分数值相同的两个列表。
- 人格删除/改名后，弹窗与抽屉标题显示 `⚠ {id}（已不存在）` 并可一键取消勾选；
  **书库列表徽章有意只显示数量**（加警告会让列表噪杂）。
- 匹配测试面板新增「模拟人格」下拉，用于验证某人格下的真实参与范围。

**`[%None]` 哨兵**：AstrBot 用这个**混合大小写**字面量表示「本会话显式无人格」
（`persona_mgr.py:155` / `:196`，全仓仅此两处）。写成全大写会让判断永不命中 ——
而故障方式是「世界书静默不触发」，极难自查。比较走 `casefold()`；不把普通字符串
`"none"` 当哨兵，那是合法的自定义人格名。

**测试 1101 → 1194（新增 93 项 / 426 subtests），35 条变异全部变红。**

### 收尾修复（打包后发现）

- **未装 `regex` 时的错误后缀过宽**：`_compile_regex_impl()` 原先把「该语法需要
  变长 look-behind…安装 `regex` 模块后可自动支持」拼到**所有** `re.error` 后面，
  于是普通语法错误（`/[abc/i` 括号未闭合、`/(?P<1>x)/i` 非法组名、`/*/i` 裸量词）
  也被挂上「装个模块就能修」的提示。新增 `_is_variable_lookbehind_error()`，
  只在 error 确实提到 look-behind 时才追加后缀，其余原样返回 `re` 的原始信息。
- **前端只显示人格一半**：`scopeText()` / `scopeTitle()` 原本在「全局 + 指定人格」
  时只渲染人格维度，用户看不出会话维度到底是全局还是指定会话。改为两个维度
  各自成段拼接：徽章 `全局 · 指定人格 · 1`、抽屉 `全局 · 人格：大肥鱼`。
  `lib.chatAndPersona` 因此成为死键，已从两张词典删除（词条 16 → 15）。
- **书库徽章显示人格名字**：`指定人格 · 1` 看不出绑的是谁，改为
  `人格 · 大肥鱼`（多个用「、」连接）。`.book-sub` 是 `flex-wrap:wrap`，
  徽章吃满整行会被整个换到第二行（行高 19px → 36px），因此加
  `.book-sub .badge{flex:0 1 auto;min-width:0;max-width:calc(100% - 72px)}`，
  超长用省略号收尾、完整内容在 `title` 里。

**测试 1194 → 1197（新增 3 项），6 条变异全部变红。**

### 书库多选：批量启用 / 禁用 + 保留多选状态

- **书库多选栏新增「启用 / 禁用 / 删除世界书」**，顺序即此。此前书库多选只能
  「移动」和「删除」，改启用状态必须逐本点行内开关 —— 选 20 本要点 20 次。
  新增 `POST /books/toggle` 批量接口（`changed` / `skipped` 两个计数，
  与 `entries/bulk_delete` 同契约），一次请求改完。
- **任何批量操作后都保留多选模式**：以前删除 / 批量改状态 / 移动都会
  `libMulti = false`，用户勾了 10 本删 3 本后想继续处理剩下的，得重新进一次
  多选。现在四种操作（删除 / 启用 / 禁用 / 移动）统一只清失效的选中项
  （含刷新后从别处消失的书），模式本身保留。
- **分组改名后「移动」下拉框不刷新**：`renderLibFoot()`（其中含
  `renderLibMoveOptions()`）原先只在少数路径被显式调用，而重命名 / 新建 /
  删除分组都只调 `renderLibrary()`。于是下拉框仍显示旧分组名 —— value 是 id
  所以移动本身能成功，但用户看到的是一个已经不存在的名字。现在统一由
  `renderLibrary()` → `renderLibRows()` 结尾调用 `renderLibFoot()`，即所有
  「列表重绘」路径自动带上下拉刷新，不必逐个补。
- **两处退出按钮统一改名为「退出多选」**：原文案是「取消多选」/「取消」。
  「取消」在弹窗语境里意味着放弃本次操作，而这里只是退出选择模式，
  已生效的启用 / 禁用 / 删除都不回滚。`entries.multiCancel` 词条随之删除。

- **「已选 N 本」移到翻页栏左侧**：`lib-foot` 在多选时要装 4 个按钮，再带一行
  计数会把书库树挤矮。翻页栏左边本来有空位，移过去后 `lib-foot` 从 108px 降到
  **85px**（省 23px）。非多选时整条隐藏，分页控件自动回到居中。

**测试 1199 → 1225（本段新增 26 项）。**

### 0.4.3 收尾（打包后真机实测）

- **人格命中结果打到 DEBUG 日志**：`WorldInfo: persona='大肥鱼' selected 2/3 books: [...]`。
  人格绑定失败时整条 selection 都是静默的 —— 用户只看到「书没注入」，日志里什么
  都没有。有了这行，排查时一眼能区分「人格没解析到」和「绑定写错」。只在
  `needs_persona` 为真时输出，DEBUG 级别以下 loguru 不格式化参数，开销可忽略。
- **多选栏的分组下拉与按钮对齐**：`#libMoveTarget` 上挂着行内
  `style="width:120px;height:26px"`（照搬翻页栏 58×26 的尺寸），比同排 `.btn` 的
  30px 矮 4px，于是 top 727 / bottom 753 对 725 / 755，上下各错位 2px。删掉整个
  行内尺寸，高度交给 CSS 单一规则。测试**不硬编码 30px**，而是分别解析 `.btn` 与
  下拉规则的 height 再比对 —— 日后改按钮高度忘了改下拉会直接变红。
- **书禁用时词条全蓝灯也不注入（补测试）**：`大肥鱼的养成计划` 34 条词条全是启用
  状态、书本身禁用，用户担心「书没激活却能触发蓝灯词条」。补一条断言：书级
  `enabled=False` 时 Hook **压根不会调 `get_book_view()`**（比「注入内容为空」更
  严，后者也可能是关键词没命中）。变异（删掉 `enabled_meta` 过滤）会让它变红。

**测试 1225 → 1231（新增 6 项）。**

#### 人格绑定真机验证（2026-11-24，webchat 真实对话）

`dev/docs/archive/IMPLEMENTATION-2026-11-23-persona-binding.md` §8 列了 7 项「需要真机确认」，
本次用**真实消息**（不是模拟请求）验证了前 3 项。

方法：改 `conversations.persona_id` → `POST /api/chat/send` 发一条真消息
（走完整 pipeline，会消耗 LLM token）→ 读 Hook 日志。

现场 3 本启用：`大肥鱼的养成计划`（未绑人格）、`大肥鱼的养成计划 2`（绑 `测试`）、
`大肥鱼的养成计划 3`（绑 `大肥鱼`）。三轮实测：

```text
persona='大肥鱼'  selected 2/3 books: ['大肥鱼的养成计划', '大肥鱼的养成计划 3']
persona='测试'    selected 2/3 books: ['大肥鱼的养成计划', '大肥鱼的养成计划 2']
persona=None      selected 1/3 books: ['大肥鱼的养成计划']
```

人格隔离 ✅ / AND 交集（未绑人格的书不受影响）✅ / `[%None]` fail-closed ✅ /
Tier 3 默认人格 ✅。同时源码核实：`ProviderRequest.conversation` 是真 ORM 对象且
`_decorate_llm_request()` 在 Hook 前挂好（Tier 1 零 DB 成立）；`Personality` 是
`TypedDict`、运行时即 dict 且 `name` 与 personas 表的 `persona_id` 同值（Tier 3 不会
静默失效）。

仍未真机验证（仅自动化覆盖）：第三方 runner（Dify / Coze）、全书
`persona_mode="all"` 的向后兼容、前端「模拟人格」下拉、分组「继承书本」写盘。

### 测试（0.4.3 最终）

**1318 passed / 4 skipped / 488 subtests**（`python -m pytest -q`，项目 venv，
Python 3.12.12）。4 项 skip 是 `tests/test_regex_engine_fallback.py` 里需要真实
`regex` 模块的语义用例；项目 venv 不装 `regex`（插件不硬依赖它）。

新增的测试文件（0.4.3 周期）：`test_persona_binding.py`（59 项）、
`test_persona_binding_ui.py`（41 项）、`test_regex_engine_fallback.py`（23 项 +
4 skip）、`test_books_bulk_toggle.py`（31 项）、`test_audit_v0_4_3_fixes.py`（56 项）、
`test_triage_v0_4_3_resolution.py`（30 项，含 4 项死符号静态防线）、`test_regex_cache_settings.py` 等。
每个关键断言都做过**变异测试** —— 把修复回退后对应测试必须变红；0.4.3 周期累计
约 129 条变异全部按预期变红。

## 0.4.2 — 2026-11-23（未发布，内容并入 0.4.3）

> 这一段是 `metadata.yaml` 还写着 `0.4.2` 时完成的开发内容：三轮外部审核及其
> 全部修复、BUG-10 单调消息时钟、V2 书级格式单一事实源、设置默认值复核。
>
> **`0.4.2` 从未单独发版**，这些改动随 `0.4.3` 一起出货。段内的「首轮审核 /
> 二轮审核 / 上线前终审」是**审核轮次名**，对应 `dev/docs/archive/` 里各自的
> `audit_report_v0_4_2_*.md`，与版本号无关。
>
> 本段终止于 `设置默认值复核` 之后的 **1077 passed**，此后转入 `0.4.3`。

### 结构加固：V2 书级格式的单一事实源

「这本书是不是 Character Book V2」原先写成
`str(book.get("format") or "") in ("character_book", "character_card_v2")`，
在 `main` / `positions` / `matcher` / `runtime` / `storage` 里散落 **8 份拷贝**。
每多一份拷贝，就多一次「漏掉一种格式 → 静默退回 ST 默认位置」的机会 ——
P1-1 / R2-11 / P1-6 全是同一个根因的不同表现。

- **新增单一事实源**：`core/parser.py` 的 `V2_BOOK_FORMATS`（`frozenset`）与
  `is_v2_book(book)`。判定用 `collections.abc.Mapping`，因此 `None`、脏数据、
  以及冻结视图（`MappingProxyType`）都不会崩。
- **8 份拷贝全部清零**，只留 `core/parser.py` 一处定义；
  `positions.order_block()` 拿到的是 `{book_id: format_str}` 映射而不是书本字典，
  改为比对常量，同样共用这份事实源。
- **内部调用路径改成必填关键字参数**（故意不给默认值）：
  - `WorldInfoStore._entry_order_key(item, *, character_book: bool)`
  - `main._entry_view(item, *, character_book: bool)`

  新写的调用点漏传会立刻 `TypeError`，单测阶段就暴露，不可能悄悄退回「按单条形态猜」。
- **`normalize_entry()` 仍保留 `character_book=None`**：它在 `entry_matches()` /
  `merge_edited_entry()` 那一层被调用时书级格式**确实不可知**，「按单条形态猜」
  是正确语义。分层次处理，不为一刀切的一致性牺牲正确性。

### 修复：编辑器显示的 V2 常驻条目插入位置错误

`_entry_view()` 原先不把书级格式传给 `normalize_entry()`。于是 V2 书里
**没有 `keys` / `secondary_keys` / `insertion_order`** 的条目（典型是常驻条目）
单看自身认不出形态，被算出 `position = 0`（角色定义之前），而正确值是
`after_char`（角色定义之后）。

受影响的是**四条读路径的编辑器显示**：`api_book`、`api_book_entries`、
`api_entry_save` 的响应、`api_entries_bulk` 的返回。存储的 JSON 一直是完整的
（保存走 `merge_edited_entry(..., character_book=True)`，那条路径本来是对的），
所以数据没坏，只是用户看到的插入位置是错的。这是 P1-1 的**第 5 个漏点**，
之前四轮审核都没抓到。把 `_entry_view()` 的参数改成必填后，5 个调用点被强制传参，
该缺陷一并修掉。

### 修复 BUG-10：长对话下 Sticky / Cooldown / Delay 全部错乱

**症状**（真机复现，见 `dev/docs/archive/BUG10-REPRO-2026-11-22.md`）：

| 症状 | 表现 |
|---|---|
| ① Sticky 永不失效 | 条目被永久强制注入，用户在编辑器里关不掉 |
| ② `elapsed` 变负 | Sticky 提前失效；同一 `elif` 分支的 Cooldown 一起失效，冷却期被跳过 |
| ③ Cooldown 死锁 | 压制 → 不激活 → 不写 `last` → `elapsed` 不变 → **永远压制**，用户只会觉得「这条世界书坏了」 |
| ④ Delay 永不解锁 | 时钟冻结在 `delay` 之下 |

**根因**：Sticky / Cooldown / Delay 用 `message_count = len(req.contexts) + 1` 当时间基准，
但 AstrBot 的 `on_llm_request` Hook 位于上下文裁剪**之前**，而裁剪 / `llm_compress` 后的
短历史会被写回数据库。于是这个值**不单调**：

- 默认 `TruncateByTurnsCompressor(truncate_turns=1)` 每轮丢 1 轮又加 1 轮 → `count` **永久冻结**；
- 按轮数截断时 → `count` 在 3/5 之间**锯齿**，`elapsed` 只在 2/4 振荡。

`0 < elapsed <= window` 这个判据在负数或停滞时静默失效，没有任何日志。

**修复**：`core/runtime.py` 新增 `advance_message_clock()`，用会话级**单调**消息时钟替代裸计数。

- 正常增长时按 `visible - prev_visible` 推进 → 与未截断时**逐条 1:1**（`sticky=4` 仍是 4 条消息 / 2 轮对话，语义零漂移）
- 截断 / 压缩导致条数回落或持平时按一步对话（+2 条）推进 → `elapsed` 严格递增
- 用户清空对话（`visible` 从 >1 掉到 1）时重置时钟并清空旧条目计时器
- 0.4.1 旧 session 文件（只有 `last_activated_message_count`）升级后不会产生负 `elapsed`

`apply_timed_effects()` 的签名与内部逻辑**一行未改**，时钟只是作为 `message_count` 传入。

**落盘策略**：`need_clock_write = 本轮有新激活定时条目 or 会话时钟已建立 or 生效书库存在定时条目`。
累加型时钟不允许选择性停写 —— 漏写一轮会让下一轮算出的时钟比上一轮更小（倒退）或直接冻结。
代价是纯 `delay` 书也会每轮写一次（~0.2 ms，占真机 `p50≈35 ms` 的 0.6%），已评估可接受。
**完全不含定时字段的书库仍然 0 写盘**，OPT-4 优化不受影响。

**顺带修**：`NormalizedBookCache.has_timed_effects` 现在排除已禁用条目 —— 已禁用条目永远不会走
定时分支（`apply_timed_effects()` 第一条就 `continue`），不该让它把整本书标记成「有定时效果」
从而无条件每轮写盘。这个字段是 0.4.1 就建好但一直没人读取的预留标记，本次首次启用。

**验证**：
- `dev/repro/bug10_repro.py` 用 AstrBot 自己的 `ContextTruncator` /
  `resolve_context_compression_config` 驱动，对同一序列做**修复前 / 修复后对照**：
  - 截断场景：修复前 sticky 强制轮次 `[2,3,4,5,6,7,8]`（永不过期）→ 修复后 `[2,3]`（正常过期）
  - `elapsed` 变负轮次：修复前 `[4,6]` → 修复后 `[]`
  - **未截断对照组修复前后逐轮完全一致**，证明 1:1 语义没有漂移

### 上线前全量审核（P0×2 / P1×10 / P2×15 / 低危×8）

审核原件 `dev/docs/archive/audit_report_v0_4_2_prerelease.md`、异议 `dev/docs/archive/OBJECTIONS-2026-11-23-audit-v0_4_2.md`、
最终定案 `dev/docs/archive/resolution_2026_11_23_audit_v0_4_2.md`。**P1 10/10、P2 15/15 全部修复**，
2 条严重度上调为 P0，2 条明确不做。测试 878 → **939**（新增 61 项）。

#### P0（升级自 P1）

- **`tools/deploy_local.py` 缺少目标目录归属校验**：误传 `--dest ~/.astrbot/data/plugins`
  （漏写末尾插件目录名）会把该目录下**所有其他插件**算进 stale 并 `unlink()` 删除。
  实机 `--dry-run` 已复现（`other_plugin/main.py` 出现在清理清单）。现在加三道守卫：
  目标存在但不是目录 → 拒绝；目录名不是本插件 → 拒绝；目录非空但缺本插件
  `metadata.yaml` → 拒绝。另加 `--force` 开关（**只跳过目录名检查**，见下方低危段）。
- **Windows 大小写不敏感文件系统下 `_damaged` 与缓存键分裂**：`_file_key()` 保留原始
  大小写，而按 `book_id` 访问时永远拼小写。于是 `books/bad.JSON` 损坏后：
  `is_book_damaged("bad")` 查不到（API 误回 404 而非 409）、`get_book("bad")` 额外登记
  一条重复记录、用户手工修好文件后残留的 `books/bad.json` 让 `save_book()` **永久抛
  `DamagedFileError`**。新增 `_cache_path_key()` / `_damaged_key()`（`os.path.normcase`），
  展示用的原始路径保留在 `item["file"]` 里。

#### P1

- **`extensions.position: null` 覆写顶层有效位置**：`normalize_entry()` 原先只判
  `"position" in extensions`，外部工具导出的 `null`（非有限浮点清洗后也是 `None`）
  会覆盖顶层 `"before_char"`，运行时位置从 0 变 1。现在统一用新增的
  `numeric_position()` 判定「能否表达成数字」，`normalize_entry()` /
  `merge_edited_entry()` / `_entry_order_key()` 三处共用同一口径。
- **`merge_edited_entry()` 的 V2 `position` 编辑**：不再向 `extensions` 物化 `null`、
  不再残留顶层旧值、等价默认值（原始 `after_char` vs 提交 `1`）不再被写进源 JSON。
- **混合 V2 条目的 `caseSensitive` 顶层遮蔽**：顶层驼峰 `caseSensitive` 优先级最高，
  任一写入分支都必须清掉；传 `None`（继承全局）时 `extensions.case_sensitive` 也要清，
  否则旧值复活。
- **`advance_message_clock()` 脏值恢复**：旧写法 `max(0, _safe_int(x, 0))` 会把被写坏的
  字段静默归零，`clock` 从 20 掉到 2 → `elapsed` 立刻为负，**BUG-10 以新形态复活**。
  现在取 `max(合法旧 clock, 合法旧 visible, 条目里记过的最大基准)` 作下界再前进一步；
  完全无历史（全新会话）时返回 `visible` 本身，不加步长（否则首轮 `visible=1` 变 2，
  `delay=2` 提前解锁）。
- **纯图片消息误判 `/reset`**：`visible` 把本轮 prompt 折了进去，`llm_compress` 压到
  1 条摘要后用户发一张图（`prompt == ""`）会让 `visible` 从 2 掉到 1，命中
  `visible <= 1 and prev_visible > 1` → **整个会话的定时器被清空**，`delay` 条目重新锁死。
  新增可选参数 `context_count`（`main.py` 传真实 `len(contexts)`），判定改为
  `context_count == 0`。
- **旧 session 的 `last_activated_message_count: null` 遮蔽 `last_activated`**：改为与
  `apply_timed_effects()` 一致的两步判空，两处基准不再错位。
- **前端切书漏调 `resetBookLocalState()`**：多选模式下切书会让操作栏滞留在屏幕上；
  且清空 `state.loading` 后没有立刻重绘加载条，新书返回前底栏还挂着上一本的进度/红条。
- **`refreshBooks()` 未作废在途的渐进加载**：当前书被外部删除后，`loadRemainingPages()`
  的下一轮请求会拼出 `id=null` 被后端 400。现在递增 `loadToken` 并显式接收 / 锁定
  `bookId`。
- **书籍行 `ondrop` 缺拖拽类型守卫**：跨类型 drop 会把分组 id 当书 id 传给
  `moveBookNear()`，且 `state.drag` 未清空。

#### P2

- `parse_worldbook()` 的 `_resolve_unique_uid()` 补 `.strip()`，全空时回退 `entry_<index>`
  —— 否则 `" 12 "` 与主接口 strip 后的 `"12"` 永远匹配不上（删不掉 / 编辑变新增）。
- `st_root_object` 里恰好名为 `name` / `title` 的**条目**不再被字符串化成书名。
- `build_export()` 对 `source_document` 的空 / 非 dict 子容器做保护（原先抛
  `AttributeError`）；`data["uid"] = None` 不再导成字面量键名 `"None"`。
- `looks_like_character_book_entry()` / `entry_enabled_authority()` / `tavern_only_signals()`
  改判 `Mapping`；`normalize_entry()` 对 `MappingProxyType` 用 `_thaw()` 摊平（
  `copy.deepcopy` 对 `mappingproxy` 直接抛 `TypeError`）。
- `merge_edited_entry()` 入口清洗 `NaN` / `Infinity` —— 否则要漂到 `dumps_export()`
  才抛 `ValueError`。
- **`entry_matches()` 在 `selective=False` 时不再扫辅助词**：既省热路径开销
  （`scan_worldbooks` 占真机 Hook 82%），也不再把已关闭的辅助词泄漏进 `hit_keys`
  被匹配测试面板展示。**这是行为修正**，面板「命中词」内容会相应变化。
- `_entry_groups()` 改用普通 `,` / `\n` 切分（组名不是正则，`"/faction, other"` 不该被
  当成未闭合正则整串吞下）；`_split_key_string()` 的反斜杠只在正则内转义，且只有同行
  后面确实存在合法收尾 `/flags` 时才进入正则（`/help, /reset` 现在能正确切成两条）。
- **负数 `budget_chars` 回退默认 24000**（`0` 保持「不限制」语义）。修在
  `_normalize_settings()` —— `runtime.py` 拿到的永远已 ≥0，改那里是死代码。
- `list_books()` 删除重复的 `"scope"` 键（后者原本覆盖前者的深拷贝）。
- `list_books()` 的 `stat()` 遇非 `FileNotFoundError` 的 `OSError` 也登记 `_damaged`。
- **私聊兜底名不再覆盖手工备注**：`register_target()` 的兜底名保护原先只覆盖群聊，
  `main.py` 传入的 `私聊 {sender_id}` 会把 WebUI 里手工写的备注名覆写掉。现在群聊 /
  私聊对称处理，且新建私聊记录仍显示「私聊 12345」而不是降级成裸 id。
- `api_settings_save()` 增加严格字段校验：`{"enabled": "false"}` 原先被
  `_normalize_settings()` 回退成 `True` 并返回 200（想关掉引擎却悄悄打开）。
- `api_export()` 捕获非 `OSError` 并返回 500（原先 `dumps_export` 的 `ValueError`
  被外层转成 400，与批量导出不一致）。
- `api_target_save()` 校验 `umo` 类型：`str(["a:b:c"])` 会得到 `"['a:b:c']"` 并绕过三段校验。
- 前端 6 处：抽屉在点全屏编辑器 / 匹配测试内部时不再关闭；三处拖拽成功 toast 移到
  `await` 之后；新增 `handleApiError()`，33 个 `catch` 块统一在 409 `DAMAGED_FILE` 时
  刷新书库顶部警告条；删书刷新失败改用通用 `toast.refreshFailed` 文案；常驻开关初始
  即为蓝色三态；`index.html` 两处硬编码中文补 `data-i18n`、剪贴板失败文案 i18n 化。

#### 低危

- `delayUntilRecursion` 的 `normalize_entry()` 默认值由 `False` 改为 `0`，与
  `FIELD_SPECS` 对齐。**同时补类型断言**：`assertEqual(False, 0)` 在 Python 里为真，
  原有防漂移测试对 `bool ↔ 0/1` 完全失明。
- `_commit_state()` 内部隔离写盘异常并记 warning：调用点已在 `parts.append(part)` 之后，
  异常冒到外层会被打印成「本轮注入已跳过」，实际内容已进 prompt。
- 新建分组未传 `order` 时改用 `max(order) + 1`（原先 `len(groups)`，删过组后新组会
  插到中间）。
- 批量导出只给本次真的引用到的分组分配目录名，避免未选中的空分组抢占无序号目录名。
- `_content_to_text()` 兼容 `tuple`；`count_visible_messages()` / `build_scan_segments()` /
  `count_context_messages()` 共用 `_context_items()`，`contexts` 为 `str` / `bytes` /
  `Mapping` 时当成空（`list("abc")` 会造出 3 条假消息）。
- `numeric_position()` 接受整数浮点（`4.0`），与 `positions._as_int()` 对齐；
  `ui_order` 的 revision 分隔符由 `,` 改为 `\x1f`（`["1,2","3"]` 与 `["1","2,3"]`
  原先算出同一哈希）。**升级后每本书的 revision 会变一次**，只影响升级那一轮。
- `tools/package.py` / `tools/deploy_local.py` 的排除目录名改大小写不敏感；
  `tools/package.py` 新增排除 `data/`（在仓库根跑 AstrBot 自带 python 会生成它，
  原先会被打进发布包）。
- 前端：`.group-row` 的 `ondragover` 补 `find()` 空值守卫；`openSettings()` 的标签统一
  `esc()`。

#### 明确不做

- **禁用条目零拷贝**（低危 6 后半段）：那层 `dict()` 不是为了性能，而是为了拿可写副本
  改 `disable`（`record.data` 是全层 `MappingProxyType`）。省掉它必须把 `disable=True`
  烘进缓存构建，会让同一份缓存无法同时服务启用/禁用两种视图，触碰 OPT-3 物理只读契约。
- **`COMPATIBILITY.md` 版本号同步**（低危 1）：已是 `0.4.3`，无需处理。

### 第二轮全量复审（P1×4 / P2×10 / 低危×11 / 异议 O-1~O-6）

审核原件 `dev/docs/archive/audit_report_v0_4_2_full_review.md`，逐条复现记录
`dev/docs/archive/REVIEW-2026-11-23-full-review-verify.md`，异议与最终裁决
`dev/docs/archive/OBJECTIONS-2026-11-23-full-review.md`。**测试 939 → 981（新增 42 项）**，
15 条关键断言全部通过变异验证（撤掉修复后必定变红）。

#### P1

- **`scanDepth` 口径由「最近 N 条有文本消息」改为「最近 N 个消息槽位」**
  （P1-2 / 异议 O-1）。旧实现把空文本消息整个丢掉，槽位整体前移：只要库里有别的条目
  把 `scan_depth` 拉大，`scan_depth=1` 的条目就会看到上一轮内容并误触发。现在空消息
  保留 `""` 占位，顺序固定为**历史在前、本轮在尾**。⚠️ **这是行为修正**：纯文本对话无
  差别，图片 / 语音穿插的会话中相同 `scanDepth` 的扫描范围会略微收窄。
- **混合 V2 条目顶层蛇形扩展字段遮蔽编辑结果**（P1-1 / 异议 O-4）。`normalize_entry()`
  的读取顺序是「顶层优先、再回退 `extensions`」，因此只清 `extensions` 里的旧键不够：
  第三方导出把 ST 键写在条目顶层时，用户改完保存、读回来还是旧值。现在同时清理顶层
  `canonical`、`target` 与额外别名，**覆盖 `extension_map` 中 21 个 snake 目标字段**；
  回归测试改为遍历 `V2_EXTENSION_MAP` 的参数化用例，新增字段自动纳入覆盖。
- **前端拖拽排序失败后条目列表与后端不一致**（P1-3）：`reorderEntryNear()` 无回滚快照，
  请求失败后本地顺序已改、服务端未改。现在先存 `prevEntries`，`catch` 里还原。
- **仅改大小写的重命名会把目标文件删掉**（P1-4 / 异议 O-6）。`stale` 集合原先按原始
  大小写比较，在 Windows 上 `Books/A.json` → `books/a.json` 会先被判定为 stale 删除，
  再被 copytree 覆盖。现在全部走 `_norm_rel()`（`os.path.normcase`），且大小写变更用
  **同目录临时中转名两步 `os.replace`** 完成；顺带拒绝 `--dest` 等于其父目录。

#### P2

- **P2-1**：`entry_matches()` 的 forced 分支同样遵守 `selective` —— `selective=False`
  时不再扫辅助词。
- **P2-2 / 异议 O-2**：`advance_message_clock()` 的 `context_count` 统一过 `_safe_int`，
  脏值不再让复位判定异常。
- **P2-3**：`positions.entry_position()` 复用 `numeric_position()`，`extensions.position`
  的 `True` / `4.0` / `"4"` 与顶层走同一口径。
- **P2-4**：三处写路径的脏数据（非 `Mapping` 的 `data` / `extensions`）归位后再落盘。
- **P2-5 / P2-6 / P2-7**：`build_export()` 容忍非 dict `source_document`；空串 position
  视为「恢复默认」；导出时过滤未被任何书引用的分组目录。
- **P2-8**：`group-row` 与 `topZone` 的 `ondrop` 补拖拽类型守卫，并先快照再 `await`。
- **P2-9**：`loadRemainingPages()` 支持 `waitAll`，冲突重试时等待续页完成。
- **P2-10**：`tools/package.py` 排除 `data/` 旁路目录、大小写折叠匹配、剪掉联接/符号链。

#### 性能

- **sticky 强制条目的 `delayUntilRecursion` 不再撑出额外的延时扫描层**（异议 O-2 / L-5）。
  Sticky 复活的条目已因窗口在注入，`delayUntilRecursion` 对它没有意义，却会撑出一个
  真实层级让**所有**条目多跑一整轮 `scan_worldbooks`。实测用例（普通 / delay=1 /
  delay=2 且 sticky 强制）`passes` 由 4 降到 3，真机上是每轮白扫一次全库。
- **`reloadBook()` 不再重复请求 `/damaged`**（异议 O-5）。这是上一轮批量补
  `handleApiError()` 时由我引入的回归：`handleApiError()` 内部已刷新损坏横幅，本节原有的
  `refreshDamaged()` 那句没被删掉，一次 409 会打两次 `GET damaged`。

#### 低危

- **L-1**：`_structure_cache` / `_normalized_cache` 的键统一 `os.path.normcase`
  （`_book_cache_key()`），否则 `Bad.JSON` 与 `bad.json` 会分裂成两份缓存。
- **L-2**：`_read_book()` 的两条 `return None` 路径都作废该书缓存。
- **L-3**：`save_group()` 提交纯空白名称时保留原名（原来会回退成「新分组」）；
  新建分组 `order = max + 1`。
- **L-4**：`normalize_entry()` 剥掉内部标记 `_worldinfo_sticky_forced`，不再漏进导出 JSON；
  `entry_matches()` 改从原始条目读该标记，直接调用方的语义不受影响。
- **L-6**：改 `caseSensitive` 时同时清掉顶层驼峰、顶层蛇形与 `extensions` 里的旧值，
  导出的文件里不再出现互相矛盾的两份开关。
- **L-7**：`name` 为空白时回退 `title`，两者都空白时用文件名。
- **L-8**：`order_block()` 对非 `Mapping` 的 `entry` 兜底，一条脏数据不再让整轮排序抛
  `AttributeError`。
- **L-9**：导出文件名黑名单补 `\x7f`（`\x00-\x1f` 只盖到 C0 控制符）。
- **L-10**（前端）：清空备注后标题回退 `entryTitle()`；设置页整型框补 `min="0" step="1"`；
  批量删除提示改用服务端返回的 `deleted`；错误页颜色改用 `var(--danger)`（暗色主题可读）。
- **L-11**：`deploy_local.py` 目录名比对改 `casefold()`；空目录清理跳过联接/符号链；
  补 `.astrbot-plugin/i18n/en-US.json`。
- **`--force` 收窄为「只跳过目录名检查」**（追加修复）。旧实现是
  `if force: return ""`，把目录名检查与归属检查一起短路，于是 `--force` 对任意非空
  目录都能放行 —— 实测在临时目录里会把 `我的论文.docx` / `照片/a.jpg` 列进待删清单，
  `--dest D:\ --force` 也只剩「根目录自指」一道关。现在归属检查（非空目录必须有
  本插件的 `metadata.yaml`）**任何开关都不跳过**；`--force` 仅服务于 GitHub zip
  解压目录（`astrbot_plugin_st_worldinfo-main`）、多版本临时改名这类「名字不符但
  确实是我们的地盘」的场景。文件系统根目录硬拒同时前移到归属校验之前。
  测试 981 → **985**。

#### 验收抓出的 4 项（A-1 ~ A-4）

- **A-1（P1，新引入）· `tools/package.py` 的联接拦截与 cwd 绑定**：父链检查把
  `path.relative_to(root).parents` 产出的**相对路径**（`Path('sub/nested')`）直接
  传给 `os.lstat`，解析基准是 cwd 而非 root。调用方不在 root 下时查的是不存在
  的位置，`OSError` 被吞成 `False` —— 拦截静默失效。实测：`cwd=仓库根` 时
  `linked/secret.txt` **真的被打进了包**，`cwd=root` 才拦住。改为
  `_is_link_or_junction(root / parent)`。
- **A-2（P2，遗漏）· `normalize_entry()` 的脏 / 冻结入参**：上一轮 P2-4 只修了
  `runtime.py` / `matcher.py` 的「跳过脏条目」，`normalize_entry()` 本身仍会在
  `None` / 字符串 / 数字 / 列表上抛 `AttributeError`，在 `dict()` 浅拷过的冻结视图
  （值里夹 `mappingproxy`）上抛 `TypeError: cannot pickle 'mappingproxy' object`。
  现在非 `Mapping` 入参一律当空条目（返回全套默认值，与 `normalize_entry({})` 同构），
  `deepcopy` 抛 `TypeError` 时回退 `_thaw()`。
- **A-3（P2，跨平台）· 两条 L-1 测试写死了 Windows 行为**：POSIX 上
  `os.path.normcase` 是恒等函数，`_book_cache_key("Bad.JSON") == _book_cache_key("bad.json")`
  在 Linux/macOS 上必然不成立，跑全量会 FAIL。改为用
  `mock.patch("core.storage.os.path.normcase", side_effect=str.lower)` 验证
  「`normcase` 确实被调用」与「归一后装入同一格」这两个语义本身，三平台均可通过。
- **A-4（P2，遗漏）· 批量删**条目**的提示仍用请求前计数**：L-10 只改了删**书**的
  `deleteBookBtn`（`book/delete`），`entries/bulk_delete` 仍在用 `count`。并发下部分
  uid 已被别人删除时后端把它们归入 `missing`，界面却照样报「已删除 N 条」。
  改为 `const deleted = (res && typeof res.deleted === "number") ? res.deleted : uids.length;`。
- **追加 · `casefix` 两步重命名的回滚**：第二步 `os.replace(staging, wanted)` 失败时
  文件停在 `.casefix-tmp` 上，目标目录会残留临时名（看起来像「文件丢了」）。
  现在 `except` 里先尝试 `os.replace(staging, current)` 还原，再报错退出。
  测试 985 → **995**（新增 10 项，5 条变异全部变红，POSIX 语义模拟 53 项全过）。

#### 移除 `tools/deploy_local.py`

**该脚本已彻底删除**，本地开发流程改为 `tools/package.py` 打包 → WebUI 上传 → 重载。

理由：它在 5 轮安全审核里每轮都被抓出新的边界缺陷，而它做的事是**在本机磁盘上不可逆地删除文件**（`unlink()` + `rmtree()`）：

| 轮次 | 级别 | 缺陷 |
|---|---|---|
| 0.4.1 封版审核 | P0 | 先 `resolve()` 再判 `is_symlink()`，联接保护完全失效；无「目标 == 仓库」拦截，`--dest .` 会删掉 `dev/docs/` `.vscode/` `.gitignore` |
| 0.4.1 红队 | P1 | `--dest ..` 把父目录**所有非本项目文件**当 stale 删；`--dest sub` 递归自拷贝 |
| 0.4.2 首轮审核 | P0 | 缺归属校验，`--dest ~/.astrbot/data/plugins` 会把**该目录下所有其他插件**删掉 |
| 0.4.2 二轮审核 | 低危 | 目录名比对未 casefold；空目录清理不跳联接 |
| 本轮收尾 | P1 | `--force` 同时跳过「目录名」与「归属」检查 |
| 本轮收尾 | P1 | `_ignore()` / `_relative_files()` 只用 `is_symlink()`，Windows 目录联接穿透 → 外部文件被判 stale 并 `unlink()` |

「自己判断这块目录是不是我的」这个前提无法靠打补丁收敛；同时该脚本随 `tools/` 进发布包，而普通用户没有源码仓库，对它**零用途**，是纯风险面。

配套：
- `tools/` 现在只允许只读脚本，新增 `test_no_other_distributed_tool_deletes_files` 拦截 `unlink(` / `rmtree(` / `os.remove(` / `os.rmdir(`；
- 新增断言锁住「脚本不存在 / 不进包」，防止重新引入；
- 原先依赖它的 `DeployGuardTests`（21 处）整类移除，`DeployLocalTests` 改测 `package.py` 的 `_excluded_name()`（**发布包**侧口径，比本机目录更重要）；
- 缺陷史与替代流程记入 `dev/docs/DEVELOPMENT.md` §「为什么删掉本地同步脚本」。

#### 收尾审核抓出的 4 项（F-2 ~ F-5）

- **F-2（P2）· V2 `position` 传空串没走「恢复默认」**：`value == ""` 分支被嵌在
  `elif isinstance(result.get("position"), str)` 里、排在 `elif "position" in ext:` 之后。实测三种输入都写反：
  `extensions.position=4` → 改写成 `""`；干净 V2 条目 → 凭空写出 `extensions.position=""`；
  顶层 `position=1` → 旧值 1 留在原地。现在 `None` 与 `""` 合并成同一条
  `if value is None or value == "":`，两处存储都清干净。
- **F-3（低危，实为潜在陷阱）· `normalize_entry()` 可能吐出非法 `position`**：
  `extensions.position` 为 `None` / `""` / 垃圾字符串时，`aliases` 循环里的
  `numeric_position()` 判空后没有收尾，落到通用循环把同一个无效值再拷一遍，
  于是 `normalize_entry()["position"] is None`，遮蔽后面 `setdefault` 的 `"after_char"`。
  实测**没有现实故障**（`entry_position()` / 前端 `positionValue()` / `_field_is_default()`
  三处都各自兜住了 `None`），但公共入口吐非法值是陷阱，已修。
- **F-4（低危）· 续页请求重复处理 409**：`loadRemainingPages()` 内层 `catch` 调完
  `handleApiError()` 后又 `throw err`，外层 `catch` 再调一次 → 一次 409 打两次
  `GET damaged`（与 O-5 同类）。现在 `handleApiError()` 只保留在**冲突 if 块内部**
  （那条路不经过外层）与外层各一次。
- **F-5（低危）· `refreshDamaged()` 自递归**：它自身的 `catch` 调
  `handleApiError()`，而后者在识别 409 时又调 `refreshDamaged()`。只要
  `GET damaged` 失败且错误文本含 `DAMAGED_FILE` / `损坏`，就形成无限请求循环
  （不是同步爆栈，因为该调用不 `await`）。现在不再转发错误，并改成返回共享
  Promise：并发调用复用同一轮请求，`await` 的调用方也不会提前继续。

测试 995 → **1005**（新增 14 项，5 条变异全部变红）。

### 上线前终审（P2×2 / 低危×5 / 清理 / 测试体量）

审核原件 `dev/docs/archive/audit_report_v0_4_2_prelaunch_fixes.md`、异议
`dev/docs/archive/OBJECTIONS-2026-11-23-prelaunch-fixes.md`、
裁决 `dev/docs/archive/resolution_2026_11_23_prelaunch_fixes.md`。
**测试 1005 → 1035（新增 30 项），13 条变异全部变红。**

#### P2

- **负数数值配置被静默升级成另一个合法语义**（P2-1）。旧写法
  `max(下界, ...)` 会把脏值夹成边界值，而边界值的语义完全不同：

  | 输入 | 旧结果 | 实际含义 | 新结果 |
  |---|---|---|---|
  | `scan_depth: -2` | `0` | **关闭聊天扫描**（关键词条目全不触发） | `3` |
  | `max_recursion_steps: -3` | `0` | **不限递归**（硬上限 21 轮） | `5` |
  | `budget_chars: -10` | `0` | 完全不限预算 | `24000` |
  | `max_import_mb: -5` | `1` | 只允许 1 MB 导入 | `100` |

  `_normalize_settings()` 四个字段统一改为「越下界回退默认、越上界截断」，与
  `core/matcher.py:normalize_recursion_steps()` 同口径；显式 `0` 仍保留原语义。
  `_validate_settings_payload()` 同步拦截负数与非法下界（WebUI 走严格拒绝；
  AstrBot 原生配置页不走 API，由 storage 兜底）。**刻意不动
  `merge_test_overrides()`** —— 匹配测试面板的 `-3 → 0` 是既有接口契约。
- **`entry_matches()` 对非 `Mapping` 入参抛 `AttributeError`**（P2-2）。A-2 让
  `normalize_entry()` 容忍 `None` / 字符串 / 数字 / 列表，但紧接着的
  `entry_raw.get("_worldinfo_sticky_forced")` 没有类型守卫，两层待遇不一致。
  补 `isinstance(entry_raw, Mapping)`。

#### 低危

- **L-1**：顶层显式 `"position": null` / `""` 时 `normalize_entry()` 仍吐出非法值
  （`aliases` 循环的 `if canonical in result: continue` 放过了它，`setdefault`
  因键已存在而不生效）。这是 F-3 的邻近遗漏，改为
  `if result.get("position") in (None, ""): …`。**刻意不扩大成
  `numeric_position() is None`**：`merge_edited_entry()` 承诺保留无法解析的字符串
  让编辑器回显，`_field_is_default()` 也靠这些脏值报「position 不生效」。
- **L-2**：矛盾 V2 条目 `{disable: false, enabled: false}` 前后端启停判定分叉。
  后端有两个口径 —— `entry_disabled()`（运行时是否注入）以 `disable` 优先，
  `entry_enabled_authority()`（导出后酒馆读到什么）以 `enabled` 优先；前端原先
  跟的是后者。新增 `entryIsDisabled()` 与**运行时**逐字对齐（含
  `disable: null` 算「存在」，即 `"disable" in e` → `!!null` = false），
  替换 5 处调用点。任意一次保存后 `merge_edited_entry()` 会清掉冗余 `disable`
  使三方统一，故定级低危。
- **L-3**：`api_import` 对 `upload.size` 裸调 `int()`，适配器返回 `""` 或非数字时
  抛 `ValueError` 变 500 并暴露英文异常原文。改用 `safe_int(declared_size, 0)`，
  真实大小仍由随后的 `stat().st_size` 检查。
- **L-4**：`api_book` 的无 `limit` 旧全量分支没走 `sorted_entry_indices()`，与分页
  分支排序口径不同。WebUI 全部传 `limit`，仅影响外部直接调用旧接口。
- **L-5**：`tools/bench_hook.py` 文件首字节含 UTF-8 BOM，`ast.parse` 直接抛
  `invalid non-printable character U+FEFF`。已去除（全仓唯一一处）。

#### 匹配测试面板：越界输入兜底

`MT_OVERRIDES` 的数值框原先没有 `min`/`max`，`Number(value) || 0` 会把用户
手敲的 `-3` 原样送出，后端再夹成 `0`。P2-1 修复后 storage 改回退默认 `5`，若面板
仍夹成 `0`，面板就不再模拟真实行为（显示「21 轮扫描命中什么」，真实只跑 5 轮）。
现在：`MT_OVERRIDES` 补 `min`/`max`、渲染时带上、`change` 处理器越界回退
`spec.fallback`（与 storage 同口径），并跳过「正在输入」状态（清空或只敲负号时
不回写，否则 `max_recursion_steps` 的 `0` 会静默变成「不限递归」）。
**未动 `merge_test_overrides()` 的既有契约。**

#### 死代码清理（C-1）

| 位置 | 内容 |
|---|---|
| `main.py` | `import re` |
| `core/matcher.py` | `import copy`、`LOGIC_NAMES` |
| `core/runtime.py` | `import copy` |
| `core/storage.py` | `new_worldbook` import、重复粘贴的 `order` 默认值注释 |
| `core/positions.py` | `_as_int`（P2-3 起已被 `numeric_position()` 取代）、`entry_uses_outlet`、`_SIGNED_INT_RE` import |
| `views/worldinfo/app.js` | `controlHtml()` 里第二处不可达的 `custom` 分支（首行已 return）、`mtGroupOf()`（0 业务调用） |

联动测试改动：`tests/test_redteam_v041_fixes.py` 的 `PositionsAsIntTests` 改测公共
单一事实源 `numeric_position()`；`test_match_test_interaction.py` 与
`test_ui_assets.py` 里拿 `"function mtGroupOf"` 当切分定界符的两处改为
`"function renderMtTree"`。

#### 延后到 0.4.3

- 清理 `i18n.js` 中 29 对未使用的词条（已逐条核实无静态引用）。
- 抽取 `tests/_helpers.py` 并把 11 个按审核日期命名的测试文件按模块归并
  （5,673 行 / 14,393 行 = **39.4%**，423 项 / 42.1%），用大括号配对提取替代
  脆弱的 `split("function xxx")` 断言。
- 评估「导入时归一矛盾 V2 条目」的 `disable`（默认推荐不做，保持源文件无损）。

#### 归档后补修（2 处）

- **过期文档引用**：`core/parser.py::numeric_position()` 的 docstring 仍写着
  `:func:`core.positions._as_int``，而该函数已在 C-1 清理中删除。改为说明
  `entry_position()` 现在直接复用 `numeric_position()`；`core/positions.py` 里那处
  历史说明也补上「已删除」，避免后来者去找一个不存在的函数。
- **匹配测试面板：清空后失焦不回显**：`change` 在失焦时也会触发。早退分支原先
  只 `return`，于是框停在空白而 `matchTest.overrides` 仍是上一次的有效值 ——
  用户会以为「覆盖项被清掉了」，下一轮测试却仍按旧值跑。现在按
  `override → mtOverrideSeed() → fallback` 回显当前生效值（取值链与
  `renderMtOverrides()` 完全一致）。

测试 1035 → **1036**。

#### 文档同步

- **`README.md`**：新增「安装包内容」与「已知限制」两节（明确 `tests/` / `tools/`
  随包分发、`tools/` 只有只读脚本、不含 `dev/`（本地开发资料与第三方测试世界书）；列出 `position` /
  `depth` / `role` / 预算单位 / 正则近似 / 未实现字段 / Dashboard 空白页处理）；
  「引擎与配置」补充三条**用户可感知**的行为说明 —— `constant` 不参与预算排序
  （与酒馆**源码**一致、文档写错了）、`scanDepth` 按消息槽位计数、定时效果以会话级
  单调时钟驱动；测试命令从 `compileall -q .` 改为明确目录（原写法会把 `dev/`
  一起扫）。
- **`dev/docs/DESIGN.md`**：目录结构补齐 `core/positions.py` / `core/exporter.py` /
  `core/field_spec.py` / `.astrbot-plugin/i18n/en-US.json` / `tools/` / `tests/`
  （原先只列 3 个测试文件）；`core/runtime.py` 章节按单调时钟重写（补
  `count_context_messages` / `advance_message_clock`，并说明为什么不能用裸
  `len(contexts)`）；新增 `positions.py` / `exporter.py` / `field_spec.py` 三个模块
  小节；`core/storage.py` 章节的写盘策略从「只在状态变化时写」更新为
  `need_clock_write = pending or had_session_data or any_timed_book` 并说明原因；
  数据流图补上 `advance_message_clock` 节点。
- **`dev/docs/AI_HANDOFF.md`**：删除过时的「Sticky/Cooldown/Delay 依可见消息数量近似」，
  改为指向单调时钟；补 `constant` 不参与预算排序的约束；验证命令同步；注明
  `tools/` 只读约定；`dev/docs/archive/` 的禁读规则加了例外 —— 判断「是否偏离酒馆」
  时必须查归档里的源码摘录。
- **`dev/docs/DEVELOPMENT.md`**：验证命令改为明确目录并说明为什么不用 `compileall -q .`；
  「主要修改入口」表补 5 行（消息时钟 / 位置枚举 / 字段结论 / 导出 / 定时效果）；
  维护规则新增两条（不要按酒馆文档改 `constant` 预算优先级、`tools/` 只允许只读脚本）。

### 设置默认值复核与 `regex_cache_size`（默认值口径 / 性能开关 / 提示文案）

对每一项与酒馆不同的默认值做了实测复核，结论写进
`dev/docs/COMPATIBILITY.md` §5.3 / §5.6 / §5.8 与设置页提示。**测试 1036 → 1077
（新增 41 项），22 条变异全部变红。**

#### 新增：`regex_cache_size`（可配置正则编译缓存）

旧实现写死 `@functools.lru_cache(maxsize=4096)`。实测 38 本中文世界书共 9018 条、
**5254 个去重 pattern**，4096 装不下工作集，缓存反复抖动：

| `maxsize` | 扫描耗时 | misses | hits | 命中率 |
|---:|---:|---:|---:|---:|
| 4096 | 3109.6 ms | 10398 | 195 | 1.8% |
| **8192** | **1632.1 ms** | 5254 | 5339 | 50.4% |
| 16384 | 1594.3 ms | 5254 | 5339 | 50.4% |

默认提到 **8192（−48% 耗时）**，并暴露为可配项：有效范围 512~65536（32768×2），
脏值 / 低于下界回退 8192，高于上界截断到 65536。每个编译后的 pattern 实测约
2 KB（tracemalloc），所以 8192 ≈ 16 MB、65536 ≈ 131 MB。

- `configure_regex_cache()` 重新装饰并重绑定模块级名字（`lru_cache` 的 `maxsize`
  创建后不可变），调用点靠运行时解析 → **热更新立即生效**；
- `regex_cache_info()` 暴露 `maxsize / size / hits / misses` 供排查；
- 应用点放在 `main._write_config_settings()`——启动初始化与 WebUI 保存都会经过；
- `storage._normalize_settings()` 自己再夹一遍，**不反向 import matcher**（分层方向
  是 `main → storage / matcher`）；
- 该配置**纯性能**，不参与任何匹配判断，因此不进匹配测试面板的 `MT_OVERRIDES`。

热更新对既有缓存的影响（已实测，见 `dev/docs/DESIGN.md`）：值没变时是 no-op，缓存
完整保留；只有真的改值才整块丢弃并重新编译（2000 个去重 pattern 约多 22 ms，
一次性）；`scan_worldbooks()` 全链路无 `await`，不会出现「扫描中途缓存被换掉」；
旧缓存对象被 GC 回收，不泄漏。

#### 未改动但补齐依据的默认值

- **`scan_depth=3` 保持不变**。本插件按消息条数计：2 = 〔上一轮 assistant，本轮〕
  只有半轮，3 = 完整一轮。实测 2 相对 3 在四类场景分别漏到 2/76、2/76、3/44、
  2/43，是数量级差异。酒馆的 2 是它自己的槽位定义，不能直接抄。
- **`budget_chars=24000` 保持不变**。中文约 1 字 ≈ 1~1.5 token，24000 约合
  24k~36k token，适配 64k 以上模型；实测 24000 时激活 145 条 / 注入 23479 字，
  不限预算才 277 条 / 57357 字，既没明显浪费也没明显截断。设置页与 schema 现在
  都写明它对应的模型上下文档位。
- **`match_whole_words=true` 保持不变**。中文关键词不受 ASCII 边界影响，不必为此
  关闭；已补「关键词紧邻数字 / 字母 / 下划线时会失配（与酒馆一致）」的说明。
- **不做「相对上下文预算」**：`ProviderRequest` 没有上下文长度字段，只能经
  `context.get_using_provider(umo)` 读 `provider_config["max_context_tokens"]`，
  且在 `OnLLMRequestEvent` 阶段的可用性无法静态验证；字符→token 的比例又在
  1.0~1.5（中文）到 3~4（英文）之间浮动，自动折算的误差比固定值更大。

#### 设置页提示

`scan_depth` / `budget_chars` / `regex_cache_size` 三项在 WebUI 设置面板各加一行
说明（中英双语），`_conf_schema.json` 的 `description` 同步补范围、内存换算与
推荐档位。整型输入框的 `min` 改为参数化，`regex_cache_size` 用 512 而不是 0，
避免用户一路减到 0 再被后端夹回去——看起来像「填了没生效」。

`budget_chars` 的推荐范围按模型上下文分档给出：32K → 8000~12000、64K →
16000~24000、128K → 24000~40000、256K → 40000~60000、1M → 60000~100000，
默认 24000 适合 64K~128K。

**设置文案里不写实测环境数据。** 「本机语料 12 本 / 145 条 / 23479 字」和
「38 本 / 5254 个去重关键词 / 3110 ms → 1632 ms」这类数字只对本机那份语料成立，
写进配置页会让别人误以为是自己的预期值，因此从设置里移除；实测记录保留在
`CHANGELOG.md` 与 `dev/docs/COMPATIBILITY.md`，并加 `assertNotIn` 断言防止回流。

另修：`settings.json` 损坏时初始化会提前 return，不走
`_write_config_settings()`，运行时开关跟着漏掉（原生配置里设了 32768，启动后
跑的仍是默认 8192）。损坏分支现在单独应用一次。

### 测试（0.4.2 阶段快照）

> 本段数字是 BUG-10 与 V2 格式落地时的快照（878）。0.4.3 出货时的最终
> 总数见上面 0.4.3 段末尾「测试（0.4.3 最终）」。

- 自动化测试：**878 passed**（含 85 subtests），0.4.1 的 843 → +35 项
- 新增 `tests/test_bug10_monotonic_clock.py`（25 项）：
  - `advance_message_clock()` 状态转移表：正常增长 / 回绕 / 持平 / 重置 /`max_turns=0` / 脏值 / 三种旧文件升级路径
  - **核心不变量**：20 轮含多次回绕，断言时钟**逐轮严格递增**（绝不倒退、绝不冻结）
  - **有截断与无截断两条轨迹逐轮一致**（复现报告 §4 的对照组）
  - 症状 ①②③④ 各自的端到端断言（sticky 到期 / 无负 elapsed / cooldown 不死锁 / delay 冻结下仍解锁）
  - `has_timed_effects` 口径：三种定时字段各自置位、已禁用条目不计入、混合书按「是否有生效定时条目」判定
  - Hook 级：0 写盘保持、时钟跨截断持续落盘且单调、`/reset` 清空旧计时器、注入失败不推进时钟
- 全部新断言做过**变异测试**：把修复逐个回退（时钟冻结 / 回绕不推进 / 不再排除 disabled / 落盘退回选择性写 / 落盘全关），5 个变异全部按预期变红。
- 新增 `tests/test_audit_2026_11_22_prerelease.py::V2BookFlagSourceTests`：
  - `is_v2_book()` 真值表（含 `None` / 空串 / 非映射 / 脏数据）与 `MappingProxyType`
  - `V2_BOOK_FORMATS` 与 `is_v2_book()` 口径一致
  - **源码级防回归**：`main.py` 与 `core/*.py`（除 `parser.py`）不许再出现
    手写的 `("character_book", "character_card_v2")` 元组判断
  - `order_block()` 在两种 V2 格式下的排序行为
  - `_entry_order_key()` / `_entry_view()` 省略书级标志必须抛 `TypeError`
  - `_entry_view()` 对 V2 无 `keys` 常驻条目给出 `after_char`，对 ST 条目给出 `0`
- 全部新断言都做过**变异测试**：把修复逐个回退，对应测试确实变红。

## 0.4.1 — 2026-11-22

本轮是性能优化，不改任何用户可见行为：单轮 LLM Hook 在真实 12 本 / 3,547 条数据集上从 **~117 ms 降到 ~22 ms**。设计依据见 `dev/docs/archive/DESIGN_OPT3_3B_OPT4_4A_0.4.1.md` 与 `dev/docs/archive/ADDENDUM_OPT3_OPT4_N1_N9_0.4.1.md`。

### 性能：OPT-3（方案 3B）—— 规范化只读缓存

- **问题**：每轮 LLM 请求都对全书条目逐条 `normalize_entry()`，它内部第一行就是 `copy.deepcopy()`。真实数据集 3,547 条里**没有一条**带 `delay` / `sticky` / `cooldown`，也没有一条被禁用 —— 这 95 ms 的深拷贝 100% 是无用功。
- **做法**：`WorldInfoStore` 新增 `_normalized_cache`，按 `book_id` 缓存「已规范化 + 内外全层物理只读」的条目模板（`dict` → `MappingProxyType`，`list` → `tuple`）。缓存通过 `cached[0] is book` 与书籍对象身份绑定，写路径失效后绝不可能命中旧快照。
- `apply_timed_effects()` 新增 `normalized_getter` 参数：不需要改写的条目**共享**冻结视图（零拷贝），需要改写的才 `dict()` 浅拷贝一层。未传该参数时完整保留旧行为，测试与直接调用方零影响。
- 物理只读的意义：任何下游代码漏做浅拷贝而误写嵌套字段时，Python 当场抛 `TypeError`，不会静默造成跨请求串数据。

### 性能：OPT-4（方案 4A）—— session 状态与 targets 缓存

- **只有 `sticky > 0` 或 `cooldown > 0` 的条目才写 `sessions/*.json`**。`delay` 只比较 `message_count < delay`，从不读 `last_activated_message_count`，所以普通条目与纯 delay 条目根本不需要落盘。
- **session 写入改用紧凑格式**（无缩进），体积降约 28%。用户数据文件（`books/*.json`、`groups.json`、`settings.json`、`targets.json`）仍是 `indent=2`，方便手写修复。
- **单会话定时状态上限 1,000 条**，并带活跃窗口保护：超限裁剪时跳过仍在 `sticky + cooldown` 窗口内的记录，绝不因为裁剪让正在生效的 Sticky 突然失效。未参选书籍的旧记录视为已过期，优先淘汰。
- **`targets.json` 改为 `(mtime_ns, size)` 校验的内存缓存**：每轮 Hook 都要 `register_target()`，原先要解析几百 KB JSON。损坏保护契约不变：一旦登记损坏就强制绕过缓存走完整读检，写接口仍抛 `DamagedFileError`（409），只读接口仍返回空表。

### 清理

- **删除 alpha 阶段的 `legacy_state` / `turn_index` 过渡机制**（写侧）。读侧 `last_activated` 回退保留，旧 state 文件仍可正常解析。
- `safe_int` / `safe_nonneg_int` 上提到 `core/parser.py` 作为唯一实现，消除 `storage` / `runtime` / `main` 里的重复定义。
- Hook 新增三段耗时 debug 日志（`prep` / `scan` / `io`），用于验收定位真实抖动源。
- `views/worldinfo/app.js` 最后一处硬编码中文提示改为 i18n 词条 `scope.addedHint`。

### 测试

- 自动化测试：**843 passed**（0.4.0 的 677 项 + OPT-3/OPT-4 的 35 项 + 封版审核 的 2 项 + 验收补修的 38 项 + 终审红队的 46 项 + UI 修正的 1 项 + 上线前审核 的 44 项）。
- 8 个 Hook 集成测试从手写 `RuntimeStore` 替身改为真实 `WorldInfoStore`，净减 57 行，以后 store 新增方法不必再改 8 处。

### 验收收尾

- **手工添加的会话「手动」标签被 Hook 抹掉**：`targets.json` 单条记录只用 7 个字段做“变更”判定，而写盘是整体替换，导致用户在 WebUI 手工添加的会话只要群里再说一句话就会丢掉 `source="manual"`，前端的「手动」徽章随之消失。现改为以 `existing` 为基底合并（`{**existing, **item}`），并额外保障「显式传 `source=None`/`""` 不清除既有标记」。
- **`register_target()` 冷却期内的 `source="manual"` 判定是不可达死代码**：判定写在早退 `return` 之后，300 秒内同元数据重复手工添加永远落不了盘。已将判定提前到早退之前。
- **session 清理回写格式不一致**：`clear_entries_state()` / `clear_book_state()` 未传 `compact=True`，会把压缩后的 `sessions/*.json` 翻回 `indent=2`。已统一。

### 实测（12 本 / 3,547 条 / 652,331 字，本地基准）

| 阶段 | 0.4.0 | 0.4.1 |
|---|---|---|
| `apply_timed_effects` | 95 ms | **1.3 ms** |
| `required_scan_depth` | 0.7 ms | 2.7 ms |
| `scan_worldbooks` | 16.5 ms | 18.2 ms |
| 纯内存合计 | 113 ms | **22.2 ms** |
| `save_session_state` | 2.9 ms | 0 ms（无定时条目不写盘） |
| `register_target` | 0.4 ms | ~0 ms（缓存命中） |

### 实测（真机 AstrBot 4.29.4 / 12 本 / 3,552 条 / webchat 通路 / 30 轮热缓存）

| 阶段 | p50 | p95 | 备注 |
|---|---|---|---|
| `total` | 34.8 ms | 44.0 ms | 定稿红线 p50 ≤ 40 / p95 ≤ 50 → **PASS** |
| `prep` | 5.7 ms | 7.6 ms | 含 `register_target` / `get_settings` / `list_books` / `get_book_view ×12` / `apply_timed_effects` |
| `scan` | 28.6 ms | 38.0 ms | 唯一大头 |
| `io` | 0.2 ms | 0.3 ms | 基本为 0 |
| 冷启动首轮 | 577.7 ms | — | `prep=555.9`（12 个 JSON 解析 + 首次构建 `_normalized_cache`） |

真机 `p50` 高于本地基准的原因已逐项核实，**不是性能退化**：本地用同一份数据 + 同一份 settings + 34 条真实对话历史跑出 `total p50=23.6 ms`，真机多出的 ~11 ms 来自事件循环竞争（Dashboard / scheduler / logger I/O）。原 30 ms 红线是基于不含这些开销的本地 bench 定的。

### 封版前全量审核（P0×2 / P1×16 / P2×13 / 文档漂移×4）

审计原件 `dev/docs/archive/audit_report_v0_4_1.md`、复核 `dev/docs/archive/REVIEW-2026-11-22-audit-v0_4_1.md`、实施报告 `dev/docs/archive/IMPLEMENTATION-2026-11-22-audit-v0_4_1.md`。32 项中 **31 项修复、1 项驳回**（P1-5 主体）。

**P0（上线必修）**

- **全屏编辑器保存失败后永久死锁**：把「渲染阻塞」和「正在保存」两个语义混在一个 `editor.renderBlocked` 标志里，保存失败后按钮永远 disabled 且连关掉面板都不行。已拆出 `editor.saving`，`syncEditorSaveButton()` 按 `renderBlocked || saving` 双条件算，`closeEditor()` 仅在保存中拦截。
- **`tools/deploy_local.py` 联接/符号链接保护完全失效**：先 `.resolve()` 再判 `is_symlink()`，解引用后必然为 `False`；而且**根本没有**「目标 == 源码仓库」的拦截。判断移到 `resolve()` 之前，并补 ROOT 守卫 —— `--dest .` 现在返回 exit 2，而不是删掉 `dev/docs/`、`.vscode/`、`.workbuddy/`、`.gitignore`。

**P1（高优先级，15 项修复 + 1 项驳回）**

- **LLM Hook 缺顶层异常隔离**：`inject_world_info` 拆成薄包装 + 真实现，脏配置或磁盘异常不再拖垮整个请求（`CancelledError` 照原样透传）。
- **API 输入校验**：`entries/reorder` 校验 `uids` 为列表、`book/save` 对不存在的 `id` 返回 404 而非静默新建、`GET /book` 补传 `revision` 让 `REVISION_CONFLICT` 409 分支不再是死代码、4 个 POST 接口补 `isinstance` 守卫。
- **`str(uid or "")` 吞掉整数 UID `0`**：新增 `_uid_str()`，定时状态清理与 `ui_order` 不再漏条目。
- **`safe_id()` 从静默剥离改为严格拒绝**：`^[A-Za-z0-9_-]{1,80}$` + Windows 保留名黑名单，杜绝幽灵/冲突 ID。
- **损坏文件契约两处缺口**：`.suffix` 改 `.suffix.lower()`（大写 `.JSON` 曾可绕过保护）、`save_book` 补冷启动探测（书未进缓存时先走一次损坏检测，不再覆写坏文件）。
- **并发与原子写**：`get_normalized_book()` 锁内复核书籍身份后才回写缓存；`_write_json()` 改 `mkstemp` + `os.replace` 5 次 `PermissionError` 重试 + 任何异常都清理 `.tmp`。
- **V2 条目编辑静默失效**：别名表改 snake-first，`extension_map` 循环末尾清掉陈旧 camelCase；`merge_edited_entry` 只在用户真的改了 `disable`/`enabled` 时才双向映射，不再复活禁用条目。
- **导出丢内容**：`build_export` 对象分支键去重改 `while` 循环；批量 ZIP 的 `used` 集合预置目录名，文件与目录不再撞名。
- **`Infinity`/`NaN` 穿透** 触发 `OverflowError` / `ValueError`：`safe_int` 增加 `math.isfinite` 判断；同步正则补 `MAX_REGEX_PATTERN_LEN = 2000` 长度上限。
- **前端分页/撤销/切书**：`reloadBook()` 锁住 `expectedRevision` 且不再阻塞首屏；`flushHistory()` 在 `undo()`/`redo()` 前强制提交挂起值；4 处条目写操作补 `state.activeBookId` 切书守卫。
- **驳回 P1-5**：`tests/` 与 `tools/` 出现在安装包内是**刻意决定**（`dev/docs/TESTING.md:86`、`dev/docs/archive/SUPPLEMENT-0.3.7-packaging-and-revision.md:18,151`），只采纳子项 —— `.env` 一类密钥/覆盖配置改由 `EXCLUDE_PREFIXES` 拦掉，`.pyc` 由既有的 `__pycache__` 规则覆盖。

**P2（边界、契约与体验，13 项全部修复）**

- 匹配测试 `render_skipped` 补 `book` 字段（书名不再永远空白）；V2 条目在 `blocked`/`warnings` 中的标题不再退化为 `"条目 ?"`。
- `register_target()` 不再预填 `kind`/`display_name`（自定义名逻辑从死代码变活）、2000 条裁剪加类型过滤、`unregister_target` 用 SHA-256 摘要。
- `list_books()` 对已消失的书补 4 层缓存清理；session 批量清理从 O(N) 降到 O(M)。
- Windows CRLF 导致多行正则关键词合并失效已修；`_group_weight` 不再把空值折成 `0.0`。
- `disable`/`enabled` 共存条目统一走 `entry_disabled()`；runtime 慢路径补 `isinstance(dict)` 判断。
- **i18n**：`prioritize_inclusion` 误译（「优先包含常驻」→「包含组冲突时按 Order 选择」）、补 `field.depth`/`field.outletName`（英文界面徽章 tooltip 不再泄漏中文）、`#collapseBtn` tooltip 随折叠状态切换、损坏行全角冒号改 i18n 模板。
- **宿主上下文**：`applyHostContext()` 拆分 `langChanged` / `themeChanged`。宿主只换明暗时不再整套 `applyLang()`（会冲掉未提交输入）；换语言时补刷损坏警告条与已打开的全屏编辑器。
- 匹配测试取消回调主动消费 task 异常（消除 `Task exception was never retrieved` 告警），`book_ids` 增加 200 项上限。

**文档漂移**

- `COMPATIBILITY.md`：越界 `position` 改为「记入跳过列表，不写运行日志」（原写 warning）；未生效原因 **11 → 12 类**（补 `MISS_INVALID_REGEX`）。
- `_conf_schema.json`：整词匹配说明改为「词边界只认 ASCII，中文/日文不受影响，不必关闭」。
- `DESIGN.md`：`style.css` 由「三态（含复古羊皮纸）」改为两态。

### 验收补修（F-1 ~ F-6）

验收发现上一轮 31 项修复里有 6 项只改了一半。清单 `dev/docs/archive/acceptance_followup_v0_4_1.md`，实施报告 `dev/docs/archive/IMPLEMENTATION-2026-11-22-acceptance-followup-v0_4_1.md`。测试 714 → **752**。

- **F-1 拖拽重排的切书守卫漏了成功路径**：`reorderEntryNear()` 的守卫只写在 `catch` 里，请求**成功**返回时会继续 `reloadBook()`，把用户刚切到的书 B 的加载打断并多打一次 `GET book`。
- **F-2 `Infinity` / `NaN` 只堵住了一个入口**：上一轮只加固了 `parser.safe_int()`，另有 7 处仍会崩或静默污染 —— `normalize_recursion_delay`（`OverflowError`）、`_group_weight`（返回 `inf`，`random.choices` 随后抛 `ValueError: Total of weights must be finite`）、`_safe_order`（返回 `nan`，`sorted()` 失去传递性）、`selectiveLogic`、条目 `scanDepth`、`positions.order_block`（`order` 与 `activation_index`）、`_clamp_blocked_limit`、`merge_test_overrides`、书的 `order`。根因是 Python 的 `json` **默认接受** `Infinity`/`NaN` 字面量，现在在 `json.load(parse_constant=...)` 一处归一，`json.dump(allow_nan=False)` 反向禁止写出非法 JSON，并新增 `safe_float()` 作为与 `safe_int()` 同源的单一实现。
- **F-3 混合 V2 条目的顶层旧键仍遮蔽编辑结果**：`normalize_entry()` 是「顶层优先，再回退 extensions」，上一轮只清了 extensions 内的驼峰别名。现在对用户实际编辑过的字段同时清掉顶层旧值。
- **F-4 `register_target()` 会把群聊降级成私聊**：空 `kind` 在合并 `existing` **之前**就被写成 `"private"`，导致「继承已有值」的分支对 `kind` 永远失效，群里后续任何一条消息都会改写类型。
- **F-5 `targets.json` 缓存仍可能绑定陈旧内容**：`_load_targets_locked()` 是「读盘 → 再 `stat`」，中间若被外部改写，旧内容会被绑定到新文件的 `(mtime_ns, size)`，此后持续命中陈旧缓存。改为读盘**之前**取 `stat`。另 `get_book_page()` 不再交出 `_book_cache` 的共享对象（与 docstring 承诺一致）。
- **F-6 `_to_numeric_position()` 遇到畸形数字串抛未捕获异常**：`"+-1".lstrip("+-").isdigit()` 为 `True`，`"²".isdigit()` 也为 `True`，随后 `int()` 抛 `ValueError`。改用 `[+-]?[0-9]+` 全串匹配。
- **新增 `tests/test_audit_v041_fixes.py`（38 项）**：上一轮 31 项修复只配了 2 条测试，这正是 6 项半成品能漏过验收的直接原因。本次按「一个断言点锁一条边界」补齐，含 JSON 读写层的根因测试。
- **修正一条锁住了错误行为的旧测试**：`test_storage_pagination.py::test_page_does_not_copy_source_document` 原来断言 `page["book"] is store.get_book_view(...)`，即要求把共享缓存对象交出去 —— 与 docstring 相反。已改为断言只交元数据浅拷贝。

### 终审红队（R1 / R2 / S）

清单 `dev/docs/archive/redteam_audit_v0_4_1_final.md`，实施报告 `dev/docs/archive/IMPLEMENTATION-2026-11-22-redteam-v0_4_1.md`。测试 752 → **798**。P1 修 10/11、P2 修 14/15、低危建议 6/6。

**先修两处我自己引入的问题**

- **R1-7.1 是我上轮加 `allow_nan=False` 造成的导入回归**：`_write_json` 拒绝写出非有限值是对的，但 `parse_worldbook` 没挂 `parse_constant`，含 `NaN` 的第三方世界书因此**导入直接 500**（改动前能导入）。现三个分支全部归一，`dumps_export` 也加 `allow_nan=False`。
- **R2-7 是我上轮 F-5a 只修一半**：`get_book_page` 的 `"book"` 从共享对象改成了浅拷贝，但嵌套的 `scope` 仍是同一引用，`page["book"]["scope"]["target_umos"].append(...)` 会污染缓存。`get_book_page` 与 `list_books` 两处改 `deepcopy`。

**P1（10 项）**

- **抽屉快速编辑并发覆盖**（R1-2）：所有 `savePatch` 调用点传的是渲染期 `entry` 快照，「顺序」失焦与「启用」点击几乎同时触发时，后到的会用旧 `order` 覆盖先到的。改为串行化链 + 用 `state.entries` 里的最新快照 + 失败分支补切书守卫。
- **续页重试绕过 409**（R1-1）：`retryRemainingPages()` 漏传 `expectedRevision`，后端跳过校验后把两个版本的分页直接 `concat`。
- **移书后范围徐章残留**（R1-3）：`applyLocalMove` / `moveBookNear` 只改 `group_id` / `order`，不重算 `scope` / `scope_source`；批量移书与删分组也不同步 `state.book`。**（追加修复）** 验收方后补指出两处残留，均已复现并修复：`book.scope` 是后端算好的**有效范围**、书自身范围在 `book.book_scope`，拿前者当后者会让“从带范围的分组拖回顶层”的徐章停在旧分组的「指定会话 · N」；且 `applyBookMeta()` 叫在 `state.book.group_id` 同步之前、`renderEntries()` 也没调。另修同源的第三处：`refreshBooks()` 曾把有效范围写进 `state.book.scope`。
- **`get_normalized_book` 误逐存活热缓存**（R1-6）：匹配测试给禁用书造的只读壳身份与缓存对象不同，旧实现无条件 `pop`，把线上 Hook 正在用的热缓存打掉。改为只在缓存真失效时驱逐。
- **`entry_disabled` 不认 `MappingProxyType`**（R1-7.2）：OPT-3 之后运行时拿到的是冻结视图，`isinstance(data, dict)` 恒为 False，每条冻结条目都被当成"未禁用"。改收 `Mapping`，`runtime` / `storage` 三处同义判断统一走它。
- **V2 条目 `id` 被包装 `uid` 覆写**（R1-9）：导入含两条 `id: 0` 的书时，第二条包装 `uid="0#2"`，编辑后 `id` 被篡改。
- **脏配置拖垮 Hook**（R1-10）：`run_activation(scan_depth=None)` 抛 `TypeError`、`apply_timed_effects(session="corrupt")` 抛 `AttributeError`、条目 `scanDepth: inf` 抛 `OverflowError`。
- **Unicode UID 让整本书再也建不了条目**（R1-11）：`"²".isdigit()` 为 True 但 `int()` 抛 `ValueError`，新建条目直接 400。只认 ASCII 十进制。
- **`safe_id` 尾部换行**（R1-4）：Python 的 `$` 也匹配末尾 `\n`，`"book1\n"` / `"CON\n"` 能穿透字符集与保留名校验。改 `\A...\Z`。
- **tools 脚本路径绕过**（R1-8）：`deploy_local.py --dest ..` 会把父目录里**所有非本项目文件**当 stale 删掉；`--dest sub` 会往仓库里递归自拷贝。补「互相包含」守卫 + 可靠的联接检测（Python < 3.12 的 `isjunction` 回退）；`package.py` 的 `.env` 过滤改 casefold 并补 `.pyc` / `.pyo` / 符号链接。

**P2（14 项）**

- **编辑器保存序号**（R2-1）：`createEntry` 先 `hideEditor()` 会清掉 `saving`，外层 `finally` 于是把**新一轮**的保存提前解锁；新建后 `reloadBook()` 只加载首页，`state.page = 1e6` 在大书上跳不到末页。加 `editor.saveToken` + `reloadBook({ waitAll: true })`。
- **范围弹窗局部刷新**（S-3）：抽 `listRows()`，添 / 搜 / 删只重绘 `#scopeList`，不再重建整个弹窗（原来会立刻擦掉「已添加」提示、重置搜索框）。
- **`regression`：`list_books` / `_book_entry` 的损坏与消失分支统一 `_invalidate_book_caches()`**（R2-8）：只清两层会让 `_normalized_cache` 继续强引用已删 / 已坏的书。
- **`move_books` 在 `groups.json` 损坏时报 400 而非 409**（R2-10）：`_groups_by_id()` 返回空表看起来就像"分组不存在"。
- **`enabled` 传 `null` / `"false"` 静默改错语义**（R2-5）：`bool(None)` 是 False 会静默关书，`bool("false")` 是 True 会反向生效。改为只在"字段存在且非 null 且为 bool"时采纳。
- **3 个接口缺 `@_user_input_errors`**（R2-6）；`api_group_save` 的 `scope` 传字符串会被静默重置为继承。
- **`pending_delay_levels` 含已禁用条目**（R2-15）：`st_release` + `recursive=False` 下会被撑出额外延迟轮。
- **`st_release` 重复重评**（R2-14）：空正文与预算溢出的条目逐轮重评，多消耗 RNG 并把已记录的原因覆写成别的。新增终结集合。
- **负 `max_recursion_steps` 被钳成 0**（R2-13）：本引擎里 `0` 是"一直扫到 21 轮"，负数反而比任何正数跑得久。抽出 `normalize_recursion_steps()`；`_probability_passes` 也改 `_safe_float`（`False` / `-inf` 曾折成 0，等于永久不触发）。
- **组名重复刷高权重**（R2-12）：`"g, g, g"` 不去重会让该条目权重成倍放大。
- **无 `keys` 的 V2 常驻条目默认位置错落**（R2-11）：`normalize_entry` 看不出形态时默认 `0 (before)`，应是 V2 的 `1 (after)`。加 `character_book` 参数并由书籍格式透传。
- **`exports/` 无容量上限**（R2-4）：`api_export` 复用 `safe_archive_name`（Windows 保留名 / 超长名）、写失败清理半截文件；`_prune_exports` 加 512 MiB 上限。
- **宿主换语言时过滤器与多选按钮不更新**（S-4）；损坏行之外还有启动失败前缀走 i18n。
- **`read_json` 不认 BOM**（S-1）：Windows 记事本手工修好的文件会持续报损坏。

**不实施（2 项）**

- **R1-5 前半（`_mark_damaged` 不清书缓存 → 僵尸损坏锁死）**：所有 `_mark_damaged` 调用点的上层已经清过缓存，且 `_book_entry` / `list_books` 在锁内串行，构造不出交错窗口。后半（手工修好后 `save_book` 不自愈）成立但**用户不可达** —— 所有 HTTP 写接口都先 `get_book()`。按"不为不可达路径加守卫"的原则跳过。
- **R2-9（`None != ""` 反复写盘）**：实测同元数据第二次登记不写盘。三个调用方送进来的字段类型已一致（`describe_event_target` 缺省是 `""` 不是 `None`）。已留一条测试锁住"同元数据不重复写盘"，将来改坏了会在那里报警。

### UI：长正则关键词在表格里换行

第三方世界书（如 Stellaris V3.5）的主关键词常用上百字符的正则，`/(?:工程学)[^。！？!?；;\n\x01]{0,26}(?:研究(?:有哪些|什么)|看看|翻一翻…)/i` 这类整串里没有空格可断，而 `.key` 是 `white-space:nowrap` —— 实测 672px 的列里内容宽 877px，文字顶到列边界后被裁断。

- `.key` 改 `white-space:normal` + `overflow-wrap:anywhere`：既能在任意位置断行，也参与 `min-content` 计算，避免 flex 子项因 `min-width:auto` 拒绝收缩；加 `max-width:100%` 兜住单条超长键。
- `.keys` 加 `flex-wrap:wrap`，多条关键词横向排满后自动换到下一行。
- `.row` 从 `height:38px` 改 `min-height:38px` + 纵向 3px 内边距：单行仍是 38px 的密度，换行时行高自己长高（否则第二行会被裁掉）。
- 表格里单条关键词最多 3 行（`-webkit-line-clamp:3`），完整 pattern 放在 `title` 里悬停查看 —— 否则一条 2000 字符的上限长度正则会占满整屏。
- 抽屉的关键词编辑区（`.keys-edit`）两项都不做：不截断、允许换行，编辑时得看全。

### 上线前全量审核（P1×13 / P2×19 / 文档漂移×2）

审计原件 `dev/docs/archive/audit_2026_11_22_v0_4_1_prerelease.md`，实施报告
`dev/docs/archive/IMPLEMENTATION-2026-11-22-prerelease-v0_4_1.md`。**P1 13/13、P2 19/19、文档漂移 2/2 全部修复**；测试 798 → **843**。

**共性根因：Character Book V2 里没有 `keys` 的常驻条目认不出形态**

一条 `{constant: true, content: "..."}` 在没有 `keys` / `secondary_keys` / `insertion_order` 时，任何“看单条条目猜格式”的函数都会把它当成 ST 条目，于是默认 `position` 算成 `0 (before)` 而不是 V2 的 `1 (after)`。本轮把这个“书级格式”显式透传到所有需要它的地方：

- `scan_worldbooks()` 的 fallback 分支（P1-1）—— **匹配测试与真实 Hook 的块内顺序不一致**，它是我上一轮 R2-11 只修一半造成的；
- `structure_revision()` 的 `_entry_order_key()`（P1-6）—— 改 `extensions.position` 不会让分页 `revision` 变化，续页因此不报 409；
- `tavern_only_signals()`（P2-2）—— 把这类条目误报成「酒馆专用」；
- `merge_edited_entry()` 的 `original_normalized`（P2-1）—— 把默认值物化进源 JSON。

**解析器：别名与残留键**

- `extensions.caseSensitive` 驼峰旧别名传 `None` 时会「复活」（P1-2）；`selectiveLogic` 的蛇形旧别名同理（P2-4）。
- 混合 V2 条目同时带顶层 ST 同义键（`key` / `order`）时，`normalize_entry()` 的「顶层优先」会让编辑结果被旧值遮蔽（P1-3）。
- `insertion_order` 单独出现时原先不算 V2 形态（P2-5）。
- `extensions` 被写成数组 / 字符串时 `ext[...] = ...` 抛 `TypeError`，整个编辑保存变 500（P1-4）。
- 顶层字符串 `position` 无法用 `None` 清除（P2-3）。

**存储：损坏标记与缓存**

- **结构非法书的 WARNING 每轮刷屏**（P1-5）：`_read_json()` 成功返回时会清掉损坏标记，而结构校验在它之后——于是刚登记的标记被抹掉一半。实测「结构非法」5 次读打 5 条、「JSON 语法错」打 2 条；修后都是 1 条。
- 外部改写文件触发重读后，`_structure_cache` / `_normalized_cache` 仍强引用旧书对象（P2-9）。
- 磁盘已删再调 `delete_book()` 返回 `False` 但缓存残留（P2-10）。
- `list_targets(limit)` / `get_book_page(offset/limit)` 遇到 `"bad"` / `inf` 抛 `ValueError` / `OverflowError`（P2-11）。

**匹配器**

- **`order: None` 在 `groupOverride` 组竞争里按 `0.0` 算，而渲染 / 预算里按 `100.0`** —— 界面上优先级更高的条目会在组里输掉（P2-6，我按 P1 处理）。
- 关键词列表里的 `None` 被转成字面量 `"None"`，消息里提到 `None` 就误触发（P2-7）。
- 多条 `groupWeight: 1e308` 相加溢出成 `inf`，`random.choices` 抛 `ValueError`（P2-8）；`required_scan_depth()` 的 `global_depth` 也未容错。

**主入口与工具**

- Hook 的 `register_target()` 只捕 `DamagedFileError`，瞬时 `OSError` 会把本轮本可完成的注入一起放弃（P2-12）。
- 新建世界书未 `.strip()`，纯空白书名能建出一本“看不见名字”的书（P2-14）。
- `entries/reorder` 未去重，响应里的 `ordered` 比实际 `ui_order` 大且不返回 `revision`（P2-15）。
- 批量导出的日志把损坏书算进 `missing`，`damaged` 完全没提（P2-16）。
- `deploy_local.py` 的 `_skip_name()` 区分大小写（Windows 上 `.ENV` 与 `.env` 是同一个文件），`_ignore()` 也不拦符号链接（P1-7）。

**前端**

- **渐进加载重试绕过 409**（P1-8）：编辑条目会覆写 `state.revision`，重试按钮读全局值就带上了新版本号。现在 `state.loading` 全程携带本轮锁定的 `revision`。
- **移书 / 删组 / 改范围只刷书库**（P1-9）：抽 `syncBookViews()`（书库 + 主视图 + 抽屉），6 个调用点。
- **抽屉快速编辑仍是渲染期快照**（P1-10）：`savePatch()` 支持 `(latest) => patch` 工厂，删关键词改为按**值**删。
- **`createEntry()` 的 `waitAll` 期间切书**（P1-11）：返回后会把新书页码改到末页。
- **批量删书半途失败不刷新**（P1-12）：改 `try/catch` 后强制刷新，切书时 `resetBookLocalState()`（含多选按钮与 `#multiBar` 的 DOM 同步）。
- **取消“跟随”写入 `undefined`**（P1-13）：`JSON.stringify` 会丢掉它，请求体少这个键就按后端默认值跑。`MT_OVERRIDES` 每项加 `fallback`。
- **Esc 关不掉弹窗与匹配测试面板**（P2-17）：`keydown` handler 的**第一行**就是「编辑器没开就 return」，Esc 处理必须提到它之前。
- **空书状态残留控件状态**、**改插入位置导致左栏跳顶**（P2-18），**导入无防重入**、**拖拽移书失败弹出矛盾 toast**、**暗色下硬编码橙色对比度不足**（P2-19）。

**文档漂移**

- `README.md`：未生效原因「11 类」→「12 类」。
- `dev/docs/DEVELOPMENT.md`：删「两个页面的脚本」；`await bridge.ready()` 改为「`defer` 脚本已保证 bridge 就绪」。

**留待后续版本**

- `settings.json` / `groups.json` 的 `(mtime_ns, size)` 缓存：Hook `prep` 段确实每轮读盘，但收益 < 1 ms（`scan` 段 28 ms），而要在 5 条写路径上全部失效——漏一条的表现是「改了设置不生效」，比慢更难查。
- 大文件解析 / ZIP 写入移入 `asyncio.to_thread()`。

## 0.4.0 — 2026-11-21

本轮来自第三份外部审核（`astrbot_plugin_st_worldinfo_v0_3_9-v3`）。9 项问题全部复现并修复，另修 3 项顺手发现的问题。

### 安全：属性注入（XSS）

- 条目表、书库行、分组、左侧导轨、过滤器列表原先直接把 `uid` / `order` / `book.id` / `g.id` 拼进 `data-*` 属性，**未转义**。世界书 JSON 可以由用户导入，`uid` 写成 `1" onmouseover="...` 就能在插件页执行脚本。已实测可利用（Playwright 注入后 `window.__xss_hit === true`）。
- 现在所有 `data-*` 属性值统一走 `esc(String(...))`，文本节点同时保留原有转义。

### 修复

- **`probability: 0` 的条目概率徽章丢失**：`e.probability || 100` 把 `0` 当成空值，显示成 100%。改为 `Number(e.probability ?? 100)` + `Number.isFinite` 判定。
- **会话 UMO 校验太松**：`aiocqhttp::123456`、`aiocqhttp:GroupMessage:`、`:GroupMessage:1` 都能存进去，之后永远匹配不到任何消息。前后端都改为「三段均非空」校验，前端新增 `toast.scopeNeedsFullUmo`。
- **前端 / 后端 `position` 默认值口径不一致**：V2 世界书的默认位置是 `after_char`（数值 `1`），但前端 `fieldIsDefault()` 把 `0` / `before_char` 也算成默认，导致「已修改」标记与「恢复默认」判断错位。现在与后端 `_field_is_default()` 完全同构。
- **全屏编辑器三处交互缺陷**：① 焦点在其它输入框时按 Ctrl+Z 会撤销条目内容而不是输入框内容；② 确认弹窗打开时按 Esc 会关掉整个编辑器而不是先关弹窗；③ `hideEditor()` 未清理 `pushHistory()` 的撤销栈防抖（400ms），关闭编辑器后仍会多推一条历史并调用 `updateUndoRedo()`，操作已隐藏的按钮（此条描述在 0.4.1 修正，原文误写为「自动保存的防抖定时器」）。
- **切书竞态**：行内启用开关与批量启用接口在 `await` 期间如果用户切换了世界书，回调会把旧书的结果写到新书界面上。已加 `state.activeBookId` 快照守卫。
- **设置保存后界面不刷新**：修改「延迟扫描策略」等全局设置并保存后，条目表和抽屉里仍然是旧值，需要手动刷新。
- **错误提示张冠李戴**：条目开关 / 设置保存 / 范围保存失败时统一报「保存失败」，无法判断是哪一步出错。现在分别是 `entryToggleFailed` / `settingsSaveFailed` / `scopeSaveFailed`。

### 稳定性

- **18 个 JSON POST 接口统一 `isinstance(payload, dict)` 校验**：请求体是数组、字符串或数字时，原先会在 `payload.get(...)` 处抛 `AttributeError` 变成 HTTP 500；现在返回 400。
- **新建条目的 `uid` 丢失（0.3.9 引入的回归）**：为避免给新条目灌入 30 多个默认字段，新建走的是 diff-merge，但 `merge_edited_entry()` 对纯 ST 条目刻意跳过 `uid`。结果数组格式的世界书再导入时 `uid` 漂移（`['5','6']` → `['5','1']`），根对象格式的会变成 `{"1": {}}`，再导入直接报「无法识别世界书结构」。现在只把 `uid` 单独写回，其余默认值仍然不落盘。
- **`toast` 硬编码中文清零**：`app.js` 里 6 处 `toast(\`中文\`)` 与 `entryTitle` 的中文兜底全部改为 i18n 词条。
- **`i18n.js` 重复键**：`toast.exportedOne` / `toast.exportedMany` / `toast.entriesDeleted` 在 zh 段各出现两次（后者覆盖前者）。已清理，并新增「`app.js` 用到的每个键必须在 zh/en 各出现一次」的断言。

### 文档

- 修正 `dev/docs/DEVELOPMENT_STATUS.md` 的性能口径：此前「p50 约 28 ms」是 `tools/bench_match_test.py` 的**合成**数据集（12 本 × 162 条 = 1944 条）。真实 `dev/worldbooks`（12 本 / 3547 条 / 11928 关键词）实测 **中位数 108.2 ms**。第三方报告里的 392.6 ms 是 cProfile 带捕获开销的数字，不能当基准。

### 测试

- 自动化测试：**677 passed**（0.3.9 的 650 项 + 本轮新增 27 项：`tests/test_audit_final_polish.py`）。

## 0.3.9 — 2026-11-20

### 语言与明暗改为跟随 AstrBot

- 顶栏不再提供语言切换和主题切换按钮。插件视图运行在 Dashboard 的受限 iframe 里，属于不透明源，`localStorage` 会直接抛 `SecurityError`，所以「自己记住偏好」这条路本来就走不通——表现为切换后当场生效、重开又变回默认。
- 现在通过插件桥接读取宿主的语言与明暗（`getContext()` 拿当前值，`onContext()` 跟随变化），切换 AstrBot WebUI 的语言或亮暗，插件页会一起变。
- 原来两个按钮的位置改为一个**不可点击的状态指示**：地球带右下角 `A`（Auto ＝ 跟随而非手动）表示语言，太阳 / 月亮表示明暗。具体值放在鼠标悬停提示里。
- 移除复古羊皮纸主题（宿主只提供亮 / 暗两态，多出的第三态没有来源）；品牌副标题「仿酒馆世界书 / ST Lorebook」一并去掉，顶栏只保留 `WORLD INFO`。

### 关于手动切换语言 / 明暗：以后不再提供

本插件**不会**再添加手动切换语言或明暗的功能，这不是遗漏，是刻意的决定。两个原因：

1. **技术上存不住**：插件视图在受限 iframe 里属于不透明源，浏览器禁用 `localStorage`，玩家手动选择的结果无法跨会话保留，只能变成「当下有效、重开复原」的假功能。
2. **不想引入全局副作用**：另一个方案是把偏好写进插件的 `settings.json`，但那是**插件级全局配置**——多用户环境下 A 用户切英文，B 用户也会跟着变。为一个界面偏好牺牲多用户隔离、还要往原生配置里塞两项与引擎无关的字段，不值得。

所以语言与明暗只有一条路径：**跟随 AstrBot 宿主**。需要改就去 Dashboard 设置里改。

### 新增：匹配测试面板

- 顶栏新增「匹配测试」按钮（删除世界书与设置之间）。输入一段模拟消息，即可看到**哪些条目会生效、其余条目卡在哪一步**。
- 结果分三块：生效条目（按真实注入顺序，含命中词、触发轮次、字数与正文）、匹配成功但未注入（`position` 为 Outlet 或越界时）、未生效条目（按原因分组，展开才加载明细）。
- 未生效原因共 11 类：条目已禁用、禁止递归、延迟层级未释放、延迟条目不参与首轮、关键词未命中、辅助关键词条件不满足、概率未通过、包含组竞争落败、正文为空、本条超出预算、前面的条目已超出预算。被整本跳过的世界书单独列出（已禁用 / 文件不存在 / 没有条目），不会伪装成条目级原因。
- 另有「本次模拟注入块」：与真实注入使用**同一个渲染函数**，内容逐字一致，可直接复制核对。
- 范围可选全部世界书、当前世界书或指定分组 / 世界书。分组勾选只是批量选择，请求里只有去重后的书籍列表。
- 递归、扫描深度、预算、延迟策略、大小写与整词匹配等开关可在面板里**临时覆盖**，默认「跟随当前设置」。覆盖只对这一次测试生效，不写回设置、不改任何条目、不改配置文件。
- 测试结果与真实注入的差异已在面板上写明：不读取会话历史，不模拟 sticky / cooldown / delay 的时序状态，因此不代表某一真实会话在这些状态下的最终请求；`delayUntilRecursion` 仍按匹配规则参与。

### 修复：匹配测试面板的三处行为缺陷

- **「固定随机种子」复选框无效**：取消勾选后请求仍带固定种子，界面却说「关闭则每次不同」。现在勾选状态会真正影响请求，重开面板也会保持与上次一致。
- **复制失败仍提示「已复制」**：剪贴板被拒时改为如实提示「复制失败」，不再让用户以为剪贴板里已有内容。
- **禁用书被静默丢弃**：全部 / 指定书范围下，禁用的世界书原本直接被前端滤掉，用户看不到「这本被跳过了」。现在改为后端统一判定，默认在「跳过的世界书」里列出，勾选「包含已禁用的世界书」后参与测试。
- 保留「生效条目」明细的 20000 字符上限（超出时有截断标记），**本次模拟注入块始终完整**。

### 统一关闭按钮

- 设置、新建 / 重命名分组、分组菜单、生效范围、匹配测试这些弹窗的关闭动作统一为**右上角的 ×**，底部不再单独占一个「取消 / 关闭」按钮；底部只保留保存、创建这类主动作。
- 条目编辑器底部那个与右上角 × 完全重复的「取消」也去掉了（两者本来就绑定同一个关闭函数），底部只剩「保存」。
- 危险操作确认框（删除条目、删除世界书、删除分组等）仍保留底部文字的「取消」：它表达的是「否定这个操作」而不是「关闭窗口」，两个明确按钮能降低误触删除的概率。
- 书库与词条多选栏的「取消 / 取消多选」保留：它们是退出多选模式的操作按钮，与「移动 / 删除」并列，不是关闭弹窗。
- 只是外观变化：点 × 的行为与原「取消」完全一致（仅关闭，不提交任何写入）。

### 修复：编辑器有未保存改动时无法「放弃」退出

- 点 × 后来原来只有「取消 / 保存并关闭」两个选择。但「取消」只是关掉确认框、回到编辑器，所以想丢弃改动的用户被卡住——要么保存，要么留在编辑器里。新建条目同样如此。
- 现在确认框有三个按钮：**取消**（回到编辑器继续改）、**放弃改动**（红色，直接关闭不保存）、**保存并关闭**。编辑已有条目与新建条目走同一个关闭入口，两种情况都能直接放弃退出。
- 点「放弃改动」不会发出任何保存请求，草稿与撤销历史一并清空；之后重新打开条目看到的是原始内容。

### 修复：编辑器左栏的分隔线与角色过滤器对齐

- 左栏每个小项下方都画分隔线，分类标题（基础信息 / 触发条件 / 实时生效 / 酒馆专用）上方也有一条，两者相接就成了双线。现在分隔线只留在分类标题上，标题内部的小项之间不再画线。
- 角色过滤器的三个子控件标签原本是空 span：「排除模式」的开关没有同排文字，被挤到单独一行；「限定角色名」「标签」两个输入框也没有任何标签。对应词条其实早在 `i18n.js` 里，这次接上了，开关与「排除模式」回到同一行。
- 顺带修掉一个隐患：自带多个子控件的自定义字段（角色过滤器）不再包在 `<label>` 里。`<label>` 会把第一个可标注控件当成点击目标，点分组标题「角色过滤器」会误拨「排除模式」开关。

### 修复：发布包里混进了调试截图

- 打包器原来会把项目根目录的所有文件都收进 ZIP，调试 UI 时随手截的 `_cf.png` 之类也跟着进去了。现在根目录的图片只保留 `logo.png`，其他一律排除（`views/` 等子目录下的真实图标不受影响）。

### 修复：日常日志降噪

- 插件本身**不输出 INFO 级日志**，也不自己造 logger，全部跟随 AstrBot 的 `Star.logger` 与它的日志级别。
  （0.6.1 起有一个例外：每轮真的注入时会打一条 INFO 汇总，便于不开 DEBUG 也能确认是否触发。）
- 原本会在**每次 LLM 请求**里对越界 `position` 的条目写一条 `warning`。只要库里存在一条这类条目，日志就会被同一句话刷满。ST 的渲染 switch 本来就丢弃 0-7 之外的位置，这属于数据现状而非故障，现在降为 `debug`（只在 DEBUG 模式可见）。
- 保留在默认级别可见的日志只剩真正需要人看一眼的：写盘失败、导入 / 导出失败、配置持久化失败、缺少 `mark_as_temp()`、临时内容标记或追加失败。
- 三处原本无声的降级路径补上 `debug` 痕迹（不影响任何行为）：AstrBot 数据目录解析失败后回落 `data/plugin_data`、导入临时文件删不掉、导出失败后的半成品 ZIP 删不掉。它们都不会让用户操作失败，但会留下“为什么数据不在原位 / 为什么磁盘上多了一个文件”的线索。

### 修复：数据文件损坏时整页不可用

- 以前只要有一本世界书的 JSON 语法坏掉，书库、条目、设置、导出全部打不开：前端 `refreshAll()` 用 `Promise.all` 并发拉取，任一请求失败就让整页变成一行红字，用户连其他完好的书都看不到，界面上也没有任何自救入口。
- 现在逐文件隔离：解析失败或结构不合格的文件被登记后跳过，其余世界书照常列出、打开、编辑、导出。`settings.json` / `groups.json` / `targets.json` 损坏时回落到默认值或 AstrBot 原生配置，不再连锁失败。
- **损坏文件绝不自动修改、自动修复或删除**：对它们的所有写入都会被拒绝（HTTP 409 `DAMAGED_FILE`），原文件字节保持原样，等用户备份后自己修。会话状态 `sessions/*.json` 属于可重建的派生数据，损坏时直接重置为合法文件，不进警告清单。
- 书库新增常驻警告条，列出「相对路径：原因」，例如 `books/broken.json：JSON 解析失败：第 1 行第 1 列`。只提示，不提供删除或自动修复按钮，也不显示本机绝对路径。用户外部修好或删掉文件后，下一次刷新警告自动消失。
- 读/改/导损坏书时返回 409 而不是 404「世界书不存在」，避免用户误以为文件被删了；`api_book_save` 也不会再把损坏书当成「新书」创建出一个同名副本。
- 同一损坏状态只写一条 `warning`，不会每次请求刷屏。
- 结构契约：顶层必须是对象；`entries` 缺省视为空数组，存在则必须是数组且每个元素是对象，条目的 `data` 若存在必须是对象。**不合格就整本跳过**，不做部分容忍——只读进一部分条目后一旦保存，会把丢掉的内容真的从磁盘抹掉。
- 书内 `id` 与文件名不一致时以文件名为准并在内存中修正（内容完好、可正常打开与导出，下次保存自然写回一致）；只有文件名本身含非法字符才判为损坏。`name` 非字符串、`order` 非整数这类标量噪声只做内存容错。

### 修复：非法正则静默失效且与酒馆语义不一致

- 关键词写成 `/pattern/flags`（酒馆约定）或条目勾选「使用正则」时，正则编译失败原本直接返回「不匹配」，条目于是永久静默失效，匹配测试只会显示「关键词未命中」，看不出真实原因。
- 现在与酒馆对齐：**编译失败回退为完整原串的字面量匹配**，并继续遵守该条目的大小写与整词设置。因此 `/[/i` 这类写坏的键仍能像酒馆里一样命中字面量文本。
- 正则识别改为与酒馆完全一致的形式，`pattern` 内允许出现未转义的 `/`。由此修正了两处偏差：`/a/b/i`、`/api/v1/i` 现在按正则处理（以前被当成字面量），`/abc/def` 现在按字面量处理（以前被误当成正则并静默丢弃 `def` 这个非法标志）。
- 匹配测试新增第 12 类未生效原因「正则无效（已按文本匹配）」，并单独列出「非法正则」警告：因为回退后可能仍然命中，它不能只当成未生效原因。
- 生产 Hook 不收集诊断，行为与开销不变（不传诊断参数时代码路径与旧版逐字节一致）。

### 修复：复审发现的 5 处细节问题

- **配置里的 `null` 不再被当成 0**：数值配置的容错函数旧写成 `int(value or 0)`，于是 `None` 和 `""` 被 `or` 吃掉变成 0、`True` 变成 1。后果不是数字难看，而是行为默默变了：`scan_depth: null` 会让扫描深度变成 0（等于关掉提示词扫描）、`budget_chars: null` 会让预算变成无限制、`max_import_mb: null` 会把导入上限压到 1 MB。现在 `null` / 空串 / 布尔值一律回退到真实默认值，合法的 `0` 仍是 `0`。
- **匹配测试里的非法正则警告现在带真实标题**：坏正则回退为字面量后有可能成功激活，而成功条目的未生效记录会被清掉，于是警告标题退化成「条目 3」。现在标题解析把警告里的条目也纳入，能正确显示「龙族设定」这类备注名。
- **保存条目接口补上损坏文件处理**：`api_entry_save` 是唯一没捕获「损坏文件拒写」的写接口，与其他 15 个写接口不一致。正常流程下它不会走到那里（前面的读取已失败），但补齐才能保证将来改动不会冒出 500。
- **警告条不会被网络抖动清除**：健康检查请求失败时，注释写「保留上一次的提示」、代码却把清单清空，一次抖动就会让用户以为坏文件自己修好了。现在真的保留了。
- **删除分组在 `groups.json` 损坏时不再谎报成功**：删除分组要先读分组列表，损坏时列表为空 → 看起来「组不存在」→ 返回 200 `deleted: false`。现在与删除会话登记一致，返回 409 并提示先修文件。

### 修复：已删除分组残留的书不会被藏起来

- 删除分组时，组内每本书的分组字段都会被清空；但如果那本书当时正损坏、读不出来，连带清理只能跳过它，文件里就留下一个指向已删除分组的值。
- 这个悬空值本身不影响生效范围（找不到分组会回落到书自身的设置），但会让书在书库里**直接消失**：界面用「分组等于某组」找成员、「没有分组」判断顶层，悬空值两边都不匹配。
- 现在列表会做展示纠正：分组已经不存在就不显示它，书回到顶层；**不改写文件**，用户修好书后自己能看见它已经回到顶层。删除分组跳过损坏书时也会留一条 `debug` 痕迹。

### 修复：全量代码审核提出的 19 项问题

- **V2 条目重新启用后仍是禁用**：编辑器保存时会写 `enabled`，但源 JSON 里残留的 ST 字段 `disable` 没被清掉，而读取侧一律 `disable` 优先。于是「点了启用、提示保存成功、条目还是灰的」，导出文件还同时带着 `enabled: true` 与 `disable: true`。现在写 V2 的启用状态时同步清掉这个字段，与批量开关走同一条路径。
- **导入时 `uid: null` 与重复 uid 让条目无法操作**：第三方导出的条目里 `"uid": null` 很常见，旧实现会让它们的内部 uid 全变成 `"None"`；同一本书里出现多个 `id: 0` 时，编辑和删除永远只命中第一条。现在 uid 缺失回退到 `id` / 下标，重复值加 `#2`、`#3` 后缀消歧，**条目本体不改**，导出仍然无损。
- **酒馆专用条目数统计错位**：检测函数传反了参数，`position` 从未进入统计集合，于是「位置排序关闭时有 N 条不生效」这个数字永远是错的。修好后该计数会跟随位置排序开关正确变化。
- **0 号条目删不掉**：删除接口用 `uid or ""` 取参数，整数 `0` 被当成空串。现在按 `None` 判断；顺带在删除后同步修剪 `ui_order`，并在「没删掉任何条目」时不再无意义写盘。
- **写路径缓存失效不全**：保存、排序、删组只清了部分缓存，而缓存键是「修改时间 + 文件大小」。改一个字母的同长度编辑、`order: 1 → 2` 这类改写可能命中旧缓存。现在统一走一个失效方法。
- **并发读-改-写会丢更新**：所有写接口都是「读出来 → 内存里改 → 写回去」，两步之间没有锁，连点开关或快速改顺序时后一个请求会覆盖前一个。现在读改写落在同一个事务上下文里；新建书籍的「算下一个序号 + 落盘」也一并原子化。
- **非法 ID 返回 500**：缺 `?id=` 或 ID 含非法字符时，`safe_id()` 抛出的异常没被捕获，变成未处理错误 + 日志 traceback。现在统一转 400，且「文件损坏」仍然是 409（不会被误判成 400）。
- **书库拖拽会重排全库**：同组内拖一本书会把**所有分组**的书一起重编号，并向服务端提交一次全库重排；同组拖动还多调了一次「移动」。现在只重排目标分组，同组时不发移动请求。分组排序里「未列出的分组」序号会按 2、4、6 递增留下空洞，已改为连续。
- **`useGroupScoring` 被当成二态**：字段元数据声明成 `bool / false`，但酒馆的语义是三态（`true` 启用、`false` 显式豁免、未配置继承全局）。未配置时现在明确为 `None`，元数据表同步。
- **前端抽屉与编辑器 5 处**：抽屉里的「辅助关键词逻辑」原本直接显示 `1`/`2`/`3`，`0` 还硬编码英文 `AND ANY`，现在走中英文词条；取消常驻不再顺手把已禁用的条目重新启用；普通 ST 世界书的启用开关不再往源 JSON 写 V2 才有的 `enabled`；开启常驻会同步上方启用开关的视觉状态；启用世界书、抽屉修改、全屏保存失败不再都提示「保存顺序失败」。
- **普通 ST 新建条目灌满默认值**：新建条目原本把编辑器草稿整份深拷贝落盘，三十来个默认字段（depth/role/sticky/cooldown…）全部写进源 JSON。现在与编辑路径一样走差异合并，只写用户真正填了的字段。
- **批量导出目录名错切**：两个都叫「示例 3.4」的分组，去重时把 `.4` 当成扩展名，生成 `示例 3 (2).4`。目录名现在不按点号切分。另外文件名截断到 80 字符后可能重新出现结尾的 `.` 或空格（Windows 非法），已补一次清理。
- **含逗号的正则被切碎**：关键词字符串里写 `/foo/bar,baz/i` 时，中间那个 `/` 被误当成正则收尾，逗号于是把它切成两段。现在只有当 `/` 后面到分隔符为止确实是合法 flags 时才闭合。
- **其他边界**：`required_scan_depth` 补读 `extensions.scan_depth`（未规范化的 V2 书）；手动登记会话时只看消息类型段判断群聊/私聊（平台名或会话 id 含 `group` 不再误判）；匹配测试里「禁用且没有条目」的书不再被记成「已被强制启用」；单本导出改用只读视图，少一次整本深拷贝；`deploy_local.py` 不再依赖 Python 3.12 才有的 `os.path.isjunction`。

### 修复：复审第二轮指出的 5 项与 1 处文档勘误

- **新建条目丢失条目编号（回归，最要紧）**：上一轮为避免新建条目灌满默认值，改成了差异合并；而差异合并对「普通酒馆格式」刻意跳过 `uid`（编辑旧条目时原条目自带，不必重写）。新建时原条目是空的，跳过就等于彻底不写，引出两个真实故障：数组型世界书导出后条目体内没有编号，**重新导入时编号会漂移**；对象型世界书里全默认的空条目合并结果是 `{}`，导出成 `{"1": {}}`，**再导入会直接报「无法识别世界书结构」**——自己导出的文件自己导不回来。现在新建后只补回 `uid` 这一个字段，其余仍保持差异合并。
- **批量启用/禁用会用旧数据覆盖并发修改**：该接口是唯一一个把「读取」放在事务外的写接口。已改为与其余七个写接口一致，读取也落在同一临界区。
- **正则与逗号之间的空格导致整行失效**：关键词写成 `/a,b/i , /c,d/m`（逗号前带空格，很常见的书写习惯）时，正则的收尾判定没跳过空格，整行被当成一个无效关键词，两个正则都不生效。现在判定前先跳过水平空白。
- **编辑分组时分组会跳到列表末尾**：`group/save` 收到 `"order": null` 时，回退值取的是「分组总数」而不是该分组原来的位置，于是改名或改生效范围会把分组踢到最后。现在回退到该分组原有的顺序值。
- **移动世界书到分组存在竞态**：分组存在性校验原本在锁外，并发的删除分组可以在这之间把分组删掉，书的 `group_id` 就指向一个已不存在的分组。现在校验移进锁内；同时补上 `owned=True`，移动大世界书时少一次整本深拷贝。
- 文档勘误：上一轮报告把「定时字段连带清零」记为「未能复现、属防御性修复」，这个判断是错的 —— 旧实现清的是局部变量而非字典值，我查字典看不出问题，但 `delay` 的激活拦截确实被绕过了。已在报告里更正为真实缺陷。

### 性能：整词匹配不再逐关键词编译正则

- 默认开启整词匹配时，每个不含空格的普通关键词都会拼一条 `(?<!…)…(?!…)` 再 `re.search`。一本大世界书动辄上万个关键词，每轮请求都会把标准库仅 512 条的正则缓存冲掉，退化成上万次重新编译。
- 现在整词边界改成纯 `str.find` 扫描（与旧正则**逐例等价**，已用 2 万条随机样本对拍验证），并加了一个 4096 条的自有正则缓存给真正的 `/pattern/flags` 关键词用。
- 实测（4000 个关键词 × 3000 字符文本）：**248 ms → 5.3 ms（约 47×）**，命中结果完全一致。同时一轮扫描里同一段文本只做一次大小写折叠，不再每个关键词折一遍。
- 真实数据集（12 本 / 1944 条 / `dev/worldbooks`）端到端单次扫描 p50 从文档记录的 32–58 ms 区间降到 **约 28 ms**。

### 匹配测试的隔离保证

- 测试全程只读：不修改世界书、不写入设置、不读写会话状态、不接触真实请求对象。
- **随机数完全隔离**：每次测试都使用独立的随机源（包括「不固定种子」的场合），不会推进真实运行共用的随机序列，因此测试不会改变后续真实注入的结果。
- 禁用书默认跳过；勾选「包含已禁用的世界书」时会用只读书壳临时参与测试，磁盘与内存缓存均不受影响。
- 后台执行 + 单飞行：测试在工作线程运行，运行期间第二次点击直接返回「已有匹配测试正在运行」而不是排队；关闭面板不会提前释放占用，避免与仍在运行的扫描重叠。

### 修复：匹配测试端点行为

- 旧的测试接口只接受单本世界书，且**传了不存在的 ID 会退化成扫描全部世界书**。现在必须给出明确的书籍列表，找不到的 ID 会以「文件不存在」单独报告，不会静默扩大范围。
- 模拟消息超过上限会被拒绝而不是悄悄截断；`blocked_limit` 只截断明细，不影响各原因的合计数量。

### 重构

- 动态上下文渲染抽成单一函数，LLM 注入与匹配测试共用；抽取前后输出逐字节一致，避免两处实现漂移。

### 测试

- 自动化测试：**650 passed**（上一轮 632 项 + 本轮新增 18 项：新建条目 uid 往返 4、批量接口锁范围 1、正则空格切分 5、移动世界书锁与顺序 4、分组保序 4）。
- 新增断言：越界 `position` 的跳过日志必须走 `debug`、不得写 `warning`（该路径每次请求都会走到）；角色过滤器的三个子控件必须有 i18n 标签（不得留空 span），自定义字段的渲染分支必须用 `<div>` 分组而不是 `<label>`；`seed=null` 与固定种子都不改变全局随机状态（概率与权重分组两条路径各一例）；13 个 Store 写方法与 `get_session_state` 一旦被调用即失败；缓存书对象身份与内容不变；`settings.json` 的 mtime / 大小 / 哈希不变；12 个诊断原因各一例且全部可达；带 / 不带诊断的激活序列、轮次、预算、溢出与包含组完全一致；两条计数恒等式（`匹配数 + 未生效数 = 已扫描条目数`、`匹配数 - 注入数 = 渲染丢弃数`）；并发第二个请求返回 409 且慢任务结束前不释放；渲染 helper 与旧内联实现逐字节相同。
- 新增断言（损坏文件）：一本坏书不影响好书列表与逐本读取；`entries` 为字符串 / 对象 / 字符串数组 / 条目 `data` 非对象时既不抛异常也不返回伪条目；标量噪声只做内存容错；`id` 与文件名不一致时以文件名为准且只提示一次；文件名非法才判损坏；外部修复或删除后警告清除；损坏文件写入被拒且原字节不变；显式删除仍可用；`settings` / `groups` / `targets` 的语法错误与顶层类型错误都落入拒写；`groups.json` 内单个 `order: "abc"` 不会拖垮列表；损坏 `targets.json` 不被单条记录覆盖；损坏 session 重置后自愈且不进警告清单；启动同步不覆盖损坏的 `settings.json`，同时运行值仍以 AstrBot 配置为准；损坏书 / 损坏 `targets.json` 下 LLM Hook 仍能正常注入；同一损坏只 `warning` 一次，原因变化可再报。
- 新增断言（正则）：`/a{1,3}b/i` 行为不变；`/a/b/i`、`/api/v1/i` 按正则命中；`/abc/def` 按字面量处理；`//`、`//i`、`a/b` 不是正则；`/[/i` 与「使用正则」+ `[` 回退字面量并按文本命中的位置（首 / 中 / 尾 / 紧贴 ASCII 单词字符）表现正确；回退遵守大小写与整词；回退后命中时警告仍存在且不出现在未生效列表；递归多轮只报一条警告；不传诊断参数时返回结构不变。
- 新增断言（复审修复）：数值容错的 6 种输入（`None` / 空串 / `True` / `False` / `0` / 不可解析）各回退到正确默认值，且 `_normalize_settings` 对 `null` 不再产出 0；删除分组在损坏时抛异常、正常时清空成员、跳过损坏书时留 `debug` 痕迹；悬空分组 id 在列表里被纠正且文件不被改写；匹配测试里「坏正则回退后成功激活」的条目警告标题是真实备注名；损坏书在跳过列表里报 `damaged` 而不是 `missing`；`api_entry_save` 在写阶段遇到损坏文件返回 409；健康检查失败时不清空已有警告。

## 0.3.8 — 2026-11-19

### 仓库与分发范围

- `CHANGELOG.md` 从 `dev/docs/` 移到仓库根目录，与 `README.md` 同级。
- `dev/docs/` 整个目录改为**本地开发资料**：不再进入版本库（`.gitignore`），也不再进入安装包（`tools/package.py`）与本机部署目录（`tools/deploy_local.py`）。
- 已完成材料归档到 `dev/docs/archive/`：`IMPLEMENTATION-0.3.7.md`、`IMPLEMENTATION-0.3.8.md`、`SUPPLEMENT-0.3.7-packaging-and-revision.md`。

### 书库「全选本页」

- 世界书多选模式开启后，**搜索框左侧**出现一个无边框的全选复选框，与词条表头的全选行为一致：只覆盖**当前页可见**的书，不跨页累计；部分选中时显示半选态；退出多选后自动隐藏。

### 插件元信息 

- `display_name` 改为 `世界书`（原 `AstrBot ST WorldInfo`）。

### 复古羊皮纸主题

- 主题按钮从「浅色 ⇄ 深色」改为三态循环：**浅色 → 深色 → 复古羊皮纸 → 浅色**，按钮图标与 tooltip 跟随下一态变化。
- 复古主题使用暖色纸底（`#e8dcc2`）+ 褐色墨迹（`#3d3225`）、叠加纸纹渐变，标题与正文切换为衬线字体；不改变任何布局尺寸。
- 主题与语言都写入 `localStorage`，下次打开保持；首次访问时跟随宿主页面的明暗与语言。

### 多语言（中文 / English）

- 新增 `views/worldinfo/i18n.js`：365 条词条，zh / en 键集完全一致。
- 顶栏新增语言按钮（在主题按钮左侧），与主题按钮同形，是**纯图标**（地球）而不是带文字的按钮，点击在中文 / English 之间切换。
- 英文品牌副标题改为 `ST Lorebook`。
- 静态标签用 `data-i18n` / `data-i18n-title` / `data-i18n-placeholder` 驱动；动态列表（书库、词条表、抽屉、编辑器、设置与范围弹窗、toast、确认框）在各自渲染函数里走 `T()`。
- 切换语言会完整重绘：书库、词条表、分页信息、抽屉、补齐进度、按钮 tooltip 全部同步，不需要刷新页面。
- 世界书数据与酒馆字段名保持原样，不做翻译，避免影响导出语义。

### 顶栏图标位置

- 修复切主题时顶栏图标位置抖动：品牌 wordmark 在复古主题下换了衬线字体，宽度从 95.5px 变成 104.6px，把右侧两个图标向左推了 9px。现在品牌不再参与换字体。
- 品牌块移到两个图标之前，图标固定靠在顶栏最右侧。品牌宽度会随语言变化（中文 205.5px / 英文 246.2px），放在图标右侧时切语言会推动图标，现在不会再动。实测三种主题、两种语言下 `themeBtn` 与 `langBtn` 的 `left` 均恒定。

### 修复：全屏编辑器左栏空白与「创建失败」误报

- 打开全屏编辑器时左侧字段区整块空白：触发逻辑下拉的选项字段名写错，渲染时抛异常中断了整块左栏。已修正。
- 新建条目误报「创建失败」：编辑器渲染失败被当成了创建失败。现在**点「新建条目」只打开空白草稿，点保存才真正创建**，关闭或不保存不会产生空条目。
- 渲染异常时不再静默：左栏显示提示并禁用保存（Ctrl+S 同样拒绝），且不会被「保存并关闭」死循环困住，可「放弃改动并关闭」。
- 触发类型与匹配来源写错值：勾选「扮演」会写成 `triggers: ["i"]`，勾选匹配来源会写成 `m: true`。现在写入完整的枚举与字段名。
- 匹配来源复选框、角色下拉的中英文标签已修正。

### 修复：切换世界书时可能把条目写进另一本书

- 切换世界书时先改选中 ID 再异步加载，等待期间旧条目仍可点击；此时保存会把旧书的条目写进新书。现在切书会**先清空条目列表再发请求**，并让编辑器记住草稿属于哪本书，保存时按那本书提交。
- 有未保存修改时切书会提示先保存或关闭，不静默丢弃草稿；正在保存时也不允许切走。
- 抽屉内行内修改（开关 / order）同样受约束。
- **重复保存只提交一次**：网络慢时连点保存或按 Ctrl+S 不会产生重复条目。

### 修复：酒馆徽章提示文字异常

- 「酒馆专用」徽章的鼠标提示曾显示成函数源码（`() => (state.lang === "en" ? ...)`），原因是数组拼接时分隔符写成了函数本身；英文界面下还会混入中文字段名。均已修正。

### 修复：Order 填 0 的条目被当成默认优先级

- 条目「顺序」填 0 时曾被当成“未配置”而回退到 100，导致预算紧张时低优先级内容挤掉真正的高优先级内容，包含组选定与块内排序也会出错。现在 0 是正常优先级，只有缺省 / 空值才用默认值。

### 修复：编号为 0 的条目编辑后会变成新增

- 数组格式的世界书首条可能拿到内部编号 `0`；该值曾被当成“未提供”而把编辑变成新增，导致条目重复。现在编号 0 能正常更新原条目。
- 已存在条目的编号被当作稳定标识，不接受通过保存请求改写；尝试改写会返回错误而不是产生重复编号。

### 优化：大书的每轮匹配开销

- 以前每轮匹配会把整本书（含原始 JSON 存档）完整复制一遍，再对每个条目重复复制与规范化。现在书级字段只读共享，每个条目每轮只规范化一次。
- 1947 条 / 7.5 MB 样本的单轮无命中开销：**430 ms → 193 ms**（`apply_timed_effects` 173 ms → 50 ms）。

### 修复：两处界面计数与标记

- Character Book V2 条目的默认插入位置曾被误标为「酒馆专用」，与后端判断不一致；现在前后端同口径。
- 大书渐进加载期间保存单条，标题区的全书条数会被改成「已加载条数」（如 1947 显示成 50）；现在不再覆盖。

### 新增：延迟扫描策略开关

- 新增高级设置「延迟扫描策略」，控制 `delayUntilRecursion` 的剩余层级何时释放。**默认值 `safe`，行为与之前完全一致**，不配置就不变。
- `safe`（默认）：延迟层级受递归开关与预算溢出限制；溢出后不再开新轮。
- `st_release`：按酒馆 release 的状态转换顺序，普通递归优先，剩余延迟层级在「没有安排下一步」时释放——即使关闭递归或预算已溢出。溢出后的那些轮次里普通条目仍被预算过滤，只有忽略预算的条目能进入。
- 两个容易误读的点已在设置说明与兼容性文档里写清：最低层级在初始化时就被取走（所以只有一个层级、且关闭递归时两种模式都不扫描它）；层级是「阈值」而不是精确匹配（释放到 2 级时 1 级条目同样满足）。
- 非法或缺失的配置值一律回退 `safe`，不会因为配置写错而意外启用更宽松的扫描。
- 同时修掉一个配置校验缺陷：非字符串的枚举配置（如数组）会让保存抛 `TypeError`。

### 移除：桥接 `ready()` 的超时兜底

- 0.3.8 曾给 `bridge.ready()` 加过 3 秒超时上限，理由是一条理论上的路径：如果父窗口在 bridge 发出 ready 消息之前还没注册监听，`ready()` 可能永远不返回，`boot()` 会卡在 `await` 上。
- **该场景从未被实际观测到，现在也不再有存在必要**，因此整段删除，代码回到直白的写法。原因是语言与明暗已改为跟随宿主：`bridge-sdk` 是普通脚本、`app.js` 是 defer 脚本，前者先执行且末尾会同步调用 `__setInitialContext()`，所以 `getContext()` 在 `app.js` 运行时就有值；后续变化由 `onContext()` 订阅。两者都不需要 `ready()`。
- 已验证三种情形都能正确上色：① `ready()` 永不 resolve 且 `getContext()` 有值；② `ready()` 永不 resolve 且 `getContext()` 为 null、`onContext()` 迟到回调；③ 常规路径。
- 保留 `waitBridge()`：bridge-sdk 确实可能加载失败（例如 token 无效返回 401），那时需要明确报错「桥接脚本未加载」而不是静默白屏。

### 文档

- 补声明扫描深度上限（酒馆 1000 / 插件 100）、两项未实现的酒馆语法（`@@activate` / `@@dont_activate` decorators、`substituteParams()` 宏），以及新增的延迟扫描策略差异（兼容矩阵 5.12）。
- 修正保存语义、拖拽接口、兼容矩阵版本号等与当前代码不一致的描述。

### 测试

- 自动化测试：**344 passed**（0.3.7 的 294 项 + 书库全选 / 主题三态 / i18n 键集 / 语言按钮形态 / 打包范围 5 项 + 编辑器与跨书回归 13 项 + order / UID / 性能 / UI 15 项 + 延迟扫描策略 15 项 + 桥接超时 1 项 + 折叠书库标签与标题 1 项）。
- 覆盖调整：分区标题、`position` 选项、拖拽提示文案的断言改为「app.js 引用词条 key + i18n.js 保存中文文案」。
- 新增断言：`kind:"select"` 字段必须带 `options` / `optionsFor`；枚举常量不得被二维解构；枚举标签必须能查到词条；渲染失败必须阻断保存且保留可退出路径；新建阶段与错误提示必须分开；V2 / ST 两种格式的 `matchScenario` 与 `triggers` 写回路径；`order=0` 的四个使用点；UID `0` 的三种传法与不可变性；去重复制后的数据不变性与行为等价；V2 默认位置不加酒馆标记；渐进保存不改全书总数；两种延迟扫描策略的 `passes` / `activated` / 溢出组合；非法策略回退；折叠状态 rail 标签不带省略号且标题不被隐藏。

### 折叠书库（锁起来）的两个细节

- 折叠后书库头部仍显示「书库」标题，不再整块留空；标题单独居中，因折叠态的筛选 / 多选 / 新建按钮本来就已经隐藏。
- 折叠栏里的分组与书名标签不再带省略号：竖排宽度只够 3 个字，省略号本身也占一格，现在直接按可见字数显示，完整名称仍在鼠标提示里。
- 修复展开书库时「书库」二字先竖排再转回横排的闪动：禁止换行原本只写在折叠分支上，展开瞬间该分支已失效，宽度过渡期间标题逐字换行。现在改为始终不换行。

### 词条补齐进度改版

- 打开大书时的补齐进度从标题区下移到**词条翻页栏**（分页信息之后、翻页按钮之前），形态简化为「细进度条 + `已加载 / 总数`」，不再占一整行、不再改变表格高度。
- 进度条 56×4，填充宽度按 `loaded / total` 计算；计数使用等宽数字避免宽度抖动。
- 原来那句完整说明改为 `title`（tooltip），失败时进度条转红并出现 `↻` 重试图标。

## 0.3.7 — 2026-11-19

本版修复 `dev/docs/archive/REVIEW-2026-11-19.md` 复现的三项缺陷。详细过程见 `dev/docs/archive/IMPLEMENTATION-0.3.7.md`。

### 修复：V2 批量启用/禁用写错字段（P1）

- 此前 `POST /entries/bulk` 对所有格式都写 `disable`。Character Book V2 的权威字段是 `enabled`（酒馆 `convertCharacterBook()` 用 `disable: !entry.enabled` 派生），导致导出后同时存在 `enabled:true` 与 `disable:true`，**导入酒馆后仍是启用**。
- 新增 `core/parser.entry_disabled` / `entry_enabled_authority` / `set_entry_disabled`：V2 写 `enabled` 并移除矛盾的 ST `disable`；ST 格式仍写 `disable`。批量接口改走这套共享语义，与单条保存一致。
- 顺带修掉一个报告未覆盖的边界：已有 `enabled:true, disable:true` 的矛盾数据，两个方向都能被批量 patch 修正（报告建议的比较基准在该数据上会误判为「无变化」）。
- `extensions`、未知字段、`insertion_order`、`constant` 全部原样保留。

### 修复：预算溢出后仍会递归（P2）

- 此前 `budget_overflowed` 只用于跳过当前轮的后续普通候选，循环收尾仍会进入下一轮递归或下一个 `delayUntilRecursion` 层级，让 `ignoreBudget` 条目额外激活更多内容。
- 现在溢出是全轮停止条件（对齐酒馆 `!token_budget_overflowed`）；溢出轮内已合法接受的条目（含 `ignoreBudget`）保留。
- 两处收尾都加判断：有选中项时在记录完之后停，无选中项时不再落到下一个延迟层级。

### 修复：V2 的 order/position 不影响 revision（P2）

- `structure_revision` 的条目键此前只读 `data.order` / `data.position`。V2 存的是 `insertion_order` 与 `extensions.position`，两个顶层键都不存在，所以改这两项不会让 revision 变化，分页期间无法察觉结构改动。
- 现在按格式解析：V2 读 `insertion_order`（缺失回退 `order`），position 优先 `extensions.position`，与 `core/positions.entry_position()` 的优先级严格一致。仍是纯字符串构造，不 deepcopy。

### 文档与 UI 一致性

- `dev/docs/DESIGN.md`：流水线改为「Sticky → `order` 降序 → `source_index`」、预算改为「首次 `>=` 溢出」、渲染改为「`order` 升序 + `-activation_index`」，删除已废弃的 `scanned_ids` 永久跳过描述。
- `dev/docs/TESTING.md`：同桶排序与未知位置处理改为当前实现。
- `dev/docs/COMPATIBILITY.md`：修正重复的「## 4」（现为 1–7 连续）；5.3 补充「溢出是全轮停止条件」。
- 补齐期间 `新建条目` 与 `批量删除` 按钮同步置灰（此前只有点击处理器拦截）。

### 测试

- 自动化测试：**294 passed**（0.3.6 的 261 项 + `tests/test_review_fixes.py` 33 项）。
- 覆盖：V2 启停写回与导出一致性、矛盾数据双向修复、`character_book` 与 `character_card_v2` 双容器、批量启停不影响 revision、溢出停止递归且不释放延迟层级、V2 三种 position 来源与 revision。

## 0.3.6 — 2026-11-19

本版只做**性能优化**：Storage、HTTP API、前端编辑器。世界书匹配、递归、包含组、位置排序与注入语义**未改动**（`core/matcher.py` / `core/positions.py` / `core/field_spec.py` / `core/runtime.py` 零 diff）。

### 批量操作接口

- 新增 `POST /entries/bulk`：一次请求批量修改多条条目的 `disable` / `constant`。白名单之外的字段直接拒绝（不静默忽略），值必须是真正的布尔；重复 UID 去重，不存在的 UID 进 `missing`；**没有任何实际变化时不写盘**；只调用一次 `save_book`。
- 新增 `POST /entries/bulk_delete`：一次请求批量删除，只写一次盘、只清一次 Session State，并同步修剪 `ui_order`。
- `Storage.clear_entries_state(book_id, uids)`：一次遍历 sessions 目录，每个文件最多读一次、只在内容真的变化时写回；损坏的会话文件不再中断清理。`clear_entry_state` 保留并改为委托新方法。
- 前端 `multiEnable` / `multiDisable` / `multiDelete` 从「N 次请求」改为「1 次请求」；单条开关也走批量接口。

### 保存后不再重载整本

- `postEntry()` 删除了无条件的 `reloadBook()`：`entry/save` 现在返回保存后的完整条目，前端就地替换那一项并重新应用 `ui_order` 显示排序。
- 只有真正改变分页结构的操作（新建条目、删除、拖拽排序）才重新取一次分页快照。

### 世界书渐进分页加载

- `GET /book` 支持 `offset` / `limit`：返回书本元数据 + 第一页 + `pagination` + `revision`。**不带 `limit` 时保持原有全量返回**，老调用点不受影响。
- 新增 `GET /book/entries?id=&offset=&limit=&revision=` 用于后续分页。
- `Storage.get_book_page()` 是真正的分页读取：不 deepcopy 整本、不复制 `source_document`，只复制返回的那一页；`book` 元数据直接从共享缓存取。
- 排序移到后端（`Storage.sorted_entry_indices()`），规则与原来的前端 `ui_order` 排序完全一致：出现在 `ui_order` 的条目按该顺序在前，其余保持原数组顺序；第一页始终是完整排序结果的前 N 项。
- `limit` 由后端 clamp 到 `[10, 200]`，默认 50。
- 首屏只渲染第一页，剩余条目在后台按固定页大小顺序补齐，不阻塞交互。

### revision 一致性

- 新增 `structure_revision`：只覆盖「能改变分页结果」的内容——条目集合、每条的 `order` / `position`、`ui_order`。**修改 `disable` / `constant` 不会让它失效**，因此开关操作不会打断正在进行的补齐。
- 后续分页携带首屏 revision，不匹配时返回 409 + `REVISION_CONFLICT`；前端丢弃本轮分页并重新加载，绝不把两个版本的页面拼接。
- `requestToken` 递增：切换世界书或重新加载时旧响应一律丢弃。
- 补齐期间禁用拖拽排序、新建与批量删除（这些操作会改变分页偏移）；已有条目的编辑、开关与搜索照常可用。

### 补齐期间的界面

- 新增提示条：`正在加载世界书条目（已加载 / 总数）`，明确说明搜索结果只覆盖已加载部分；全部加载完成后自动隐藏。（0.3.8 已改为翻页栏内的细进度条 + tooltip 说明）
- 加载失败时保留已加载数据、显示错误并给出「重试」按钮，界面不会永久停在加载态。
- 每页抓取大小在一次加载内固定（`max(页大小, 50)`），避免提示条出现导致表格高度变化、进而算出不一致的翻页跨度。

### 其他优化

- `save_book(book, owned=True)`：调用方已持有私有副本（来自 `get_book`）时跳过防御性 deepcopy，单次保存省约 130 ms。
- 分页响应不再附带从未被前端使用的 `label` 字段。
- 新增 `tools/bench_perf.py` 用于复现性能对比。

### 实测（1947 条 / 11.39 MB）

| 操作 | 0.3.5 | 0.3.6 | 备注 |
|---|---:|---:|---|
| 首屏加载（后端构建） | 207 ms | **1.5 ms** | 139× |
| 首屏 HTTP（暖缓存） | 374–544 ms | **9.5 ms** | 浏览器实测 |
| 首屏载荷 | 2279 KB | **55 KB** | |
| 50 条逐条禁用 | 28 823 ms | **581 ms** | 49.6×（后端） |
| 50 条批量禁用（HTTP 端到端） | ≈39 s | **465 ms** | |
| 单条开关（HTTP 端到端） | ≈1.35 s | **399 ms** | |
| 完整分页遍历 1947 条 | — | 129 ms（39 页，3.3 ms/页） | |

### 测试

- 自动化测试：**261 passed**（0.3.5 的 193 项 + `tests/test_storage_pagination.py` 30 项 + `tests/test_api_perf.py` 37 项 + UI 静态断言 1 项）。
- 覆盖：批量修改 / 删除的各种参数校验、单次 `save_book` 与单次 `clear_entries_state`、无变化不写盘、保存失败不产生内存/磁盘不一致、分页边界（空书 / 最后一页 / offset 越界 / clamp）、分页不复制整本与 `source_document`、后端排序与 `ui_order` 一致、同 Order 稳定性、多页不重不漏、revision 冲突与 `disable` 不失效、Session State 一次扫描清理多个 UID 且不影响其他书。

## 0.3.5 — 2026-11-18

本版处理 `REVIEW-0.3.4-CODE-AUDIT-2026-11-18.md` 的复审结论，目标是让包含组、预算与排序进一步对齐 ST `release` 分支的 `world-info.js`。

### 包含组（P1）

- **多个 Sticky 成员全部保留**：此前同组多个 Sticky 只会留下一个。现在与 `filterGroupsByTimedEffects()` 一致——保留全部 Sticky、移除非 Sticky，并让该组跳过评分、`groupOverride` 与权重随机。
- **跨递归轮次锁定已激活组**：只有真正激活的条目才锁定其包含组。后续递归层的候选只要与该条目**任意一个**组重合就不再激活（多组字段拆成集合取交集）。
- **组败者不再永久出局**：此前所有匹配到的候选一进批次就被记入永久扫描集合，导致组败者在任何后续递归层都无法重新竞争。现在只排除「已激活」与「概率失败」两类，其余候选每层重新参与——与酒馆只跳过 `allActivatedEntries` / `failedProbabilityChecks` 的行为一致。
- **`groupOverride` 只在标记成员内选胜者**：先筛出 `groupOverride=true` 的成员，再在其中按 `order` 选最高者；未标记的高 order 条目不再能靠 order 击败标记条目。
- **`useGroupScoring` 改为三态**：`true` 显式开启、`false` 显式豁免、未设置继承全局。评分只淘汰「有效评分为 true 且低于组内最高分」的成员，显式 `false` 的成员不会被评分淘汰。编辑器对应控件从开关改为「继承全局 / 开启 / 关闭」下拉。

### 预算

- **首次溢出即停止普通条目**：此前超预算只是跳过当前条目、继续尝试后续更短的条目。现在与酒馆一致——首个普通条目使累计长度 `>=` 预算时进入溢出状态，其后的普通条目不再注入。
- **边界改为 `>=`**：内容长度恰好等于预算时按酒馆规则被拒绝。
- **`ignoreBudget` 在溢出后仍可注入**，且不占用计数。
- 预算单位仍是字符数，**不是 tokenizer token**，文档已明确标注该差异。

### 排序

- **删除 UID 字符串作为排序依据**（`"10"` 曾排在 `"9"` 之前）。
- 预算竞争：`(-sticky, -order, source_index)`，`source_index` 是候选在源扫描列表中的稳定序号，等价于酒馆的 `sortedEntriesIndex`。
- 最终展示：`(order, -activation_index)`，与酒馆「按 `order` 降序排序 + 逐个 `unshift`」的结果一致——`order` 相同时后激活的排在前面。位置排序开启时在前面再加 `position_bucket`。
- 受此影响，递归链在 `order` 相同时的呈现顺序变为「后激活的在前」（与酒馆相同）。

### 插入位置

- **未知 `position` 在开启位置排序时跳过**：酒馆渲染 `switch` 的 `default` 分支为空，这类条目同样不会进入提示词。跳过的同时写 warning 日志，便于排查导入数据。
- 关闭位置排序时保持原有行为（未知值照常作为普通内容注入）。

### 注入状态

- **状态只在注入成功后才提交**：`last_activated_message_count` 现在先在内存中构造，只有临时 `TextPart` 成功 `mark_as_temp()` 并成功 append 到请求后才写入 Session State。`mark_as_temp` 缺失、抛异常、`append` 失败三条路径都不再推进 Sticky / Cooldown / Delay 计时。
- Outlet、未知位置、空白正文等不产生 TextPart 的情况仍会记录状态，避免这些条目每轮重复占用预算。

### 有意修正的酒馆缺陷

| 位置 | 酒馆 | 插件 |
|---|---|---|
| 跨轮组锁 | `x.group === key` 整串比较，多组条目永远锁不上 | 拆成集合并取交集 |
| 组败者移除 | `splice(indexOf(entry), 1)`，条目不在数组时误删最后一个元素 | 幂等标记后统一过滤 |

### 导出（新增前端入口）

此前 `GET /export` 后端接口一直存在，但 WebUI 没有任何调用点，属于不可达功能。

- **单本导出**：新增工具栏「导出」按钮；只选中一本时直接下载 `书名.json`。
- **批量导出**：多选多本时打包成一个 ZIP（新增 `GET /export/batch?ids=`），只触发一次下载。ZIP 内按世界书分组创建文件夹（`分组名/书名.json`），顶层世界书放在压缩包根目录。
- 文件名安全：非法字符替换、Windows 保留名（`CON` / `LPT1` 等）加前缀、重名自动追加 ` (2)`、长度上限 80。
- 单次上限 200 本；`worldinfo/exports/` 下的临时文件 1 小时后自动清理。
- 按钮状态与「删除世界书」共用同一套选择逻辑（多选时跟随多选，单选时跟随当前书）。

### 测试

- 自动化测试：**192 passed**（0.3.4 的 139 项 + `tests/test_matcher_parity.py` 24 项 + Session State 提交 4 项 + `tests/test_export.py` 24 项 + 调整 1 项）。
- 新增回归覆盖：多 Sticky 保留、跨轮锁组、组败者重试、`groupOverride` 选择范围、三态评分（全局/条目/继承三组组合）、多组锁组、预算溢出与 `>=` 边界、未知 position 跳过、`source_index` / `activation_index` 排序、UID `"9"`/`"10"` 字典序、三种注入失败路径的状态提交、ZIP 分组文件夹与文件名安全。

## 0.3.4 — 2026-11-18

本版处理 `REVIEW-0.3.3-AND-INJECTION-POSITION-2026-11-18.md` 的复审结论。

### 排序与酒馆一致

- **预算竞争去掉 `constant` 优先级**：现在只保留「Sticky 优先 → 较高 `order` 优先」，与 `checkWorldInfo()` 的 `newEntries` 排序一致。
- **最终输出去掉 `constant` 优先级**：`prompt_order_key` 只按 `order` 升序，符合酒馆「降序排序 + unshift」的实际渲染结果。
- **Sticky 在包含组内强制胜出**：含 Sticky 成员的组直接由 Sticky 获胜，并跳过组评分（对齐 `filterGroupsByTimedEffects` / `filterGroupsByScoring`）。

### 插入位置（方案 A）

- 新增 **`respect_position_order`** 开关（默认关闭）。关闭时输出与 0.3.3 逐字一致。
- 开启后新增 `core/positions.py`：
  - 位置解析区分 ST 数字与 Character Book V2 字符串；
  - V2 **`extensions.position` 优先于顶层字符串**；
  - V2 缺省 `position` 归入 `after`（1），`before_system` 也归入 1，与 `convertCharacterBook()` 一致；
  - 块内线性化为 `0 → 1 → 5 → 6 → 2 → 3 → 4 → 未知 → 7`，5/6 与 2/3 各自独立成桶；
  - `position=7`（Outlet）在该开关开启时跳过注入。
- `position` 的字段元数据从 `noop` 改为 **`partial`**：开关关闭时徽章显示「不生效」，开启后显示「部分生效」。`depth` / `role` 仍为 `noop`。
- 注入仍只向 `extra_user_content_parts` 追加一个临时 `TextPart`，不改 `system_prompt` / `contexts`。

### 默认值与文档

- `tests/test_storage.py` 的 `test_global_matching_defaults_follow_sillytavern_baseline` 改名为 `test_project_matching_defaults`，不再把插件默认值当作酒馆 baseline。
- `dev/docs/COMPATIBILITY.md` 新增 5.8 节，区分「酒馆随包 `settings.json`」与「模块初始变量」两套默认值，并说明插件真正的差异只有 `scan_depth` 与 `max_recursion_steps`。
- `COMPATIBILITY.md` 版本号从 `0.3.0-alpha.3` 更新为 `0.3.4`。

### 收尾审核修复

- **Outlet 条目不再「吃预算却不计时」**：此前开启位置排序后，被跳过的 Outlet 条目不记录激活状态，`cooldown` / `delay` 永远不推进，每轮重新占用预算。现在状态记账遍历匹配层真正激活的全集，渲染层单独过滤。
- **Character Book V2 的位置视图与运行值对齐**：`normalize_entry()` 对 V2 词表优先取 `extensions.position`；V2 缺省位置改为 `"after_char"`（对齐酒馆导入器）；写回时同样优先写 `extensions.position` 并把字符串枚举转回数字。
- `_field_is_default()` 增加 `character_book` 参数，V2 缺省位置不会被当成「已配置」，也不会被差异合并物化进源 JSON。
- 前端「酒馆专用」计数改为与后端同口径：`noop` 始终计入，`partial` 只在对应开关关闭时计入。
- 前端 V2 位置下拉不再因数字值显示空白。
- 清理死代码：`parser._MATCH_SOURCE_KEYS` 提前定义并被复用，删除未使用的 `field_spec.PARTIAL_ENABLED_EFFECT`。

### 测试

- 自动化测试：**139 passed**（0.3.3 的 116 项 + 位置解析与块内排序 13 项 + 排序 / 组优先 4 项 + 开关默认值 1 项 + Outlet 状态记账 1 项 + V2 位置 2 项 + 调整 2 项）。

## 0.3.3 — 2026-11-18

### 拖拽变为纯显示顺序（不再改写 Order）

- **拖拽条目不再修改任何 `order` / `insertion_order` 值。** 此前一次拖拽会把全书条目的顺序字段重编为 `0..N-1`，改变实际触发优先级；现改为写入书级元数据 `ui_order`，仅影响列表显示。
- `entries/reorder` 接口更名为语义明确的「保存显示顺序」，响应增加 `affects_activation: false`。`ui_order` 不会进入导出，也不参与匹配。
- 拖拽提示改为「拖动调整显示顺序（不影响触发顺序）」，保存后提示「显示顺序已更新（不影响触发顺序）」。
- 触发优先级仍由「顺序」字段与常驻状态决定，两者在界面上分开表达。

### 字段元数据改为单一来源

- 新增 `core/field_spec.py`：用一张声明式表定义每个条目的 `section`（basic / trigger / live / tavern）与 `effect`（`live` 生效 / `noop` 仅导出）。
- 新增 `GET /fields` Web API，把该表下发给 Plugin View；前端的「不生效」徽章与「酒馆专用」标记改为查询该元数据，不再维护第二份字段名单。
- `core/parser.py::tavern_only_signals()` 改为遍历 `TAVERN_ONLY_KEYS`，与前端共用同一分类。
- 将某个字段从「不生效」改为「生效」现在只需改 `field_spec.py` 中一行 `effect`，界面分区、徽章与 API 会自动跟随。

### 文档归档

- `dev/docs/AUDIT-2026-11-18.md`、`dev/docs/AUDIT-REVIEW-2026-11-18.md` 与根目录 `REVIEW-AND-FIX-PLAN-2026-11-18.md` 移入 `dev/docs/archive/`，并各自标注归档说明与落地结果。
- `README.md` 移除这三份链接，保留 `dev/docs/INJECTION-POSITION-OPTIONS.md` 为待评估项。

### 测试

- 自动化测试：**112 passed**（0.3.2 的 102 项 + 字段元数据 6 项 + 显示顺序 3 项 + 输出隔离 1 项）。

## 0.3.2 — 2026-11-18

### 条目编辑器：字段分区与完整的酒馆字段支持

- 全屏编辑左栏改为 **四段式**：基本 / 触发 / 高级 · AstrBot 生效 / 酒馆专用 · AstrBot 不生效。字段由 `views/worldinfo/app.js` 里的 `ENTRY_FIELDS` 元数据表驱动，渲染、绑定与分区来自同一份定义。
- **补齐此前缺少 UI、但确实生效的字段**：`excludeRecursion`、`delayUntilRecursion`、`groupWeight`、`groupOverride`、`useGroupScoring`、`ignoreBudget`、`useProbability`、`selective`。
- **新增酒馆专用字段编辑**：`position`、`depth`、`role`、`outletName`、`characterFilter`（排除模式 / 角色名 / 标签）、`triggers`（6 种触发类型）、`automationId`、`vectorized`、6 项附加匹配来源。这些字段可编辑并原样导出，但不参与 AstrBot 触发。
- **酒馆专用区带黄色警告横幅**，每个字段标签后跟 `不生效` 徽章；鼠标悬停可看到原因。
- **格式感知控件**：`position` 在酒馆 ST 格式下为数字位置（0–7），在 Character Book V2 下为字符串位置（`before_char` / `after_char` / `before_system`）；`depth` 与 `role` 仅在「@ 深度」时解禁，其余位置置灰。
- 三态字段（`matchWholeWords` / `caseSensitive`）改为「继承全局 / 开启 / 关闭」，不再把 `null`（继承）误显示为关闭；选择继承不会写回源 JSON。

### 界面标记（仅显示，不入库）

- 条目行、书库行与右侧抽屉会显示 **「酒馆专用」** 标记，提示该书 / 条目含有 AstrBot 不执行的字段。
- 标记完全由前端按条目字段实时计算；书库行计数由 `list_books()` 派生返回 `tavern_only_count`，**不会写入任何世界书文件**。
- 默认值（`position=0` / `before_char`、`depth=4`、`role=0`）不计为酒馆专用，避免全库误报。

### 后端

- `core/parser.py` 新增 `tavern_only_signals()`；`normalize_entry()` 与 `merge_edited_entry()` 支持上述字段；V2 书以 `extensions` 的 snake_case 键写回（`character_filter` / `triggers` / `automation_id` / `vectorized` / `match_*`）。
- 保存仍走差异合并：未修改的酒馆字段不会被写入源 JSON。

### 测试与文档

- 自动化测试：**102 passed**（0.3.1 的 96 项 + 6 项字段分区 / 标记 / 格式感知断言）。
- `metadata.yaml` 版本更新为 `0.3.2`。

## 0.3.1 — 2026-11-18

本版本按 `dev/docs/AUDIT-2026-11-18.md`、`REVIEW-AND-FIX-PLAN-2026-11-18.md` 与 `dev/docs/AUDIT-REVIEW-2026-11-18.md` 的结论修复运行语义，注入架构与数据格式保持不变。

### 匹配

- **整词匹配改为与酒馆一致的 ASCII 边界**。Python 的 `\w` 包含汉字，导致中文关键词在默认设置下无法命中（`雪原` 匹配不到 `我在雪原城`）。现在使用 `(?<![A-Za-z0-9_])…(?![A-Za-z0-9_])`，与 JavaScript `\W` 语义一致。
- **多词关键词退化为子串匹配**：`black cat` 可以命中 `black cats`，与酒馆行为一致。
- **And Any 计分修正**：每个命中的次要关键词各计 1 分（3 主 + 2 辅全中得 5 分），此前只加 1 分。
- **字符串关键词按正则感知拆分**：`/a{1,3}b/i, other` 不再被逗号拆坏。

### 激活时序

- **Constant / Sticky 短路关键词判断**：常驻与 Sticky 生效条目直接进入候选，不再被辅助关键词逻辑（如 `NOT ANY`）否决；同时保留真实命中数，包含组评分不再被清零。
- **禁用优先**：Sticky 窗口不再复活被禁用的条目。
- **概率检查后置到包含组竞争之后**：组赢家概率失败时不会错误回退到组内败者；失败条目在同一轮扫描内不再重复掷骰。
- **`delayUntilRecursion` 改为数值层级**：`true` 视为 1，数字按层级逐级放行；普通递归没有新内容时仍可推进到下一个延迟层级。
- **预算消耗顺序与渲染顺序分离**：预算不足时由 Sticky → 常驻 → 较高 `order` 优先竞争；最终文本仍按常驻优先 + `order` 升序排列。

### 编辑与导出

- **酒馆 ST 格式条目保存改为差异合并**：只有原本存在的字段或用户真正修改的字段才写回源 JSON，不再把 `position`、`depth`、`sticky`、`scanDepth` 等编辑器默认值整批写入。

### 运行时与配置

- **扫描前缀可配置**：新增 `name_prefix_mode`（`auto` / `name` / `role` / `off`）。`auto` 优先使用真实发言人名称，取不到时退回角色；`role` 模式明确使用 `user:` 等角色标签。`include_names=false` 仍然等于 `off`。
- **空白正文统一跳过**：`""`、纯空格、纯换行不再占预算，也不会启动 Sticky/Cooldown 计时。
- **Hook 性能**：先按 `list_books()` 的生效范围元数据过滤，再读取整本书；新增 `get_book_view()` 只读缓存，`get_book()` 仍返回副本；`scanDepth` 预扫描改读已规范化的运行时视图，省去一次全量 `normalize_entry`。
- **会话状态写盘收敛**：仅在条目状态实际变化时保存；旧版只有 `last_activated` 的状态继续兼容递增 `turn_index`，迁移完成后自动停止增长。
- **`api_platforms`** 改用 `platform_manager.get_insts()`，回退到 `platform_insts`，并在接口不可用时返回 `available: false` 而不是静默空列表。

### 测试与文档

- 自动化测试：**96 passed**（原 66 项 + 30 项新增回归）。
- 新增 `dev/docs/AUDIT-2026-11-18.md`、`dev/docs/AUDIT-REVIEW-2026-11-18.md`、`dev/docs/INJECTION-POSITION-OPTIONS.md`。
- `dev/docs/COMPATIBILITY.md` 修正 `delayUntilRecursion`、`matchWholeWords` 状态并补充 5.6 中文边界说明。

### 已知限制

- 预算竞争的具体排序键（Sticky 与常驻的先后）尚未与目标酒馆版本逐行核对，只保证「高 `order` 优先于低 `order`」。
- `position` / `depth` / `role` / `outletName` 仍只保留数据，不改变注入位置。

## 0.3.0-alpha.3 — 2026-11-17

### 前端改版：新版世界书面板（`views/worldinfo/`）

- 新增 Plugin View `views/worldinfo/`（菜单名「世界书」）作为**唯一**页面；旧版 `views/worldinfo/` 下线，插件在页面列表里只暴露一个入口。
- 版式确定为「可折叠书库 + 加宽条目表格 + 右侧抽屉 + 全屏弹层」：抽屉负责查看与轻改小字段并即时保存，全屏弹层负责长正文与全部字段，含自建撤回 / 重做、`Ctrl+S` 快捷键与 `Esc` 关闭确认。
- 行首改为酒馆式三态开关（灰 = 禁用、绿 = 触发、蓝 = 常驻），行尾三图标「编辑 / 复制 / 删除」。
- 抽屉点击外部自动关闭；书库与条目在多选模式下点整行即可勾选，支持 Shift 连选。
- 修复新版页面在 AstrBot 内报 `Cannot read properties of undefined (reading 'ready')`：AstrBot 把 bridge SDK 注入在 `</body>` 前，普通脚本先执行导致 `AstrBotPluginView` 未定义。改为 `defer` 加载并增加 `waitBridge()` 轮询兜底。
- 配色跟随宿主明暗主题（插件内日月图标切换），旧版深色皮革金主题仅保留在旧页面。

### 分组与生效范围

- 后端新增一级分组：`groups.json` 存储、分组 CRUD、分组排序、批量移动与书序持久化；分组可设 `scope`，**分组范围优先于书自身范围**，分组未设范围时回落到书。
- 新增 Web API：`groups` / `group/save` / `group/delete` / `groups/reorder` / `books/move` / `books/reorder`；`inject_world_info` 改为按分组解析生效范围。
- 生效范围面板支持**手动添加会话**：插件还没观察到任何会话时，可直接填写完整 UMO（如 `qq:GroupMessage:123456`）点「添加」，写入 `targets.json` 并自动勾选；列表每项可点 ✕ 移除，避免候选列表无限累积。新增 API `target/save` 与 `target/delete`。
- 删除分组只删组，成员书回顶层并保留原顺序；一本书只能属于一个分组；分组可折叠，折叠时显示书数。

### 分页

- 条目表与书库改为按容器高度自适应每页条数，默认「自动」，`ResizeObserver` 随窗口与折叠状态重算；手动 20 / 50 / 100（条目另有 200）时固定条数并允许滚动。
- 书库按视觉行装箱：分组整块不拆页，放不下就在当前页滚动显示，而不是把整个分组推到下一页。
- 分页按钮改为图标 `« ‹ › »`，书库分页条常驻并新增每页数量下拉；尺寸变化保持当前页码，仅当页码超出新总页数时回落。
- 修复 Plugin View 在 iframe 内高度失控：`.app-shell` 由 `min-height: 100vh` 改为 `height: 100vh`，书库 / 条目列表恢复内部滚动条，底部分页条不再被裁掉。

### 交互与性能

- 新增「删除世界书」：未多选时删除当前打开的世界书，多选时删除勾选的若干本；未选中时按钮置灰并在 tooltip 说明原因。
- 拖放改为本地乐观更新：立即重渲染、请求后台提交、失败回滚刷新；拖拽提示文案去重，`dragover` 不再反复写 DOM。
- `WorldInfoStore.list_books()` 增加按文件 `mtime_ns + size` 失效的元数据缓存：13 本书首次解析 160ms，之后约 1ms。
- 书库工具栏压缩：分组筛选与多选改为图标并入书库标题行，搜索独占一行；顶栏操作按钮左移、品牌靠右。
- 右上角设置面板通过 `settings/save` 写回 AstrBot 插件配置，与原生配置页保持一致。

### 样式与图标

- 控件样式统一：清除全部无边框按钮，计数改为纯文本；圆角 7px（控件）/ 8px（浮层）/ 12px（弹窗）；紧凑控件高度统一 26px。
- 插件 Logo 换成复古图鉴书图标（皮革封面 + 地球纹章，透明底），源图 `dev/docs/assets/logo-source.png`，256×256 `logo.png` 由其缩放生成；旧 `book-atlas.svg` 已删除。

### 工程与文档

- 建立本机开发环境：使用 AstrBot 4.29.4 便携版内置 Python 3.12 创建 `.venv`，仅安装 pytest；Python 编译、JS 语法、`_conf_schema.json` 解析全部通过。
- **修正安装方式**：AstrBot 4.29.4 的插件页面发现会 `resolve()` 插件目录并校验其位于 `data/plugins` 内，Junction 指向项目目录时校验失败，页面被静默忽略（插件能加载、配置正常，但没有世界书 WebUI）。改为真实目录安装，新增 `tools/deploy_local.py` 负责同步（排除 `.venv` / `dev/worldbooks` / `dist` / `__pycache__` / `design` / `prototype` / `dev/docs/archive`）。
- 测试世界书统一移入 `dev/worldbooks/`，并加入 `.gitignore` 与 `tools/package.py` 的打包排除列表，避免第三方同人内容进入版本库或安装包。
- 用 AstrBot 4.29.4 真实运行时冒烟验证：插件模块可导入，`TextPart.mark_as_temp()`、`PluginUploadFile`、`ProviderRequest.extra_user_content_parts` 均可用；该版本没有 `astrbot.api.agents`，按设计走 `astrbot.core.agent.message` 回退路径。
- 文档结构整理：已完成的设计备忘录与旧状态快照移入 `dev/docs/archive/`（不进版本库、不进安装包、不要读进上下文）；README、交接文档、状态检查点、兼容性矩阵与测试指南按 alpha.3 更新。
- 自动化测试：**57 passed**（新增 8 项分组与生效范围测试）。

### 已知问题（未修复）

- 拖拽排序（书与书之间、分组与分组之间）尚未经自动化验证；拖放移动世界书进分组已手工验证可用。

## 0.2.0-alpha.2 — 2026-11-16

- 产品方向收敛为 ST World Info 原生思路，不以其他 AstrBot 世界书插件作为功能架构 / UI 蓝本；仍保持 AstrBot Plugin View，不另开端口。
- WebUI 改为酒馆 Lorebook 风格的深色皮革 / 羊皮纸金色主题，新增统一插件图标；根目录 `logo.png` 为 256×256。
- 书籍列表新增分页（每页 30 本）；条目列表新增 20 / 50 / 100 / 200 每页选项、首页 / 上页 / 下页 / 末页控制。
- 为书库、条目列表、编辑器、弹窗和会话列表添加稳定可见滚动条。
- 文件选择器支持 `multiple`；多个 JSON 通过 AstrBot bridge 逐个上传，单个文件失败不会阻断其他文件，并显示逐文件导入报告。
- 每本书新增 `global` / `selected` 生效范围；支持群聊 / 私聊 UMO 自动登记、搜索、类型筛选和手动输入 UMO。Global 规范化时清空无意义的目标列表。
- `_conf_schema.json` 补齐原生插件配置，并添加默认范围及 UMO 多选器；WebUI 保存后同步 AstrBotConfig，插件初始化时由原生配置初始化运行设置。
- V2 使用独立 `worldinfo_v2` 存储命名空间；明确不迁移 alpha.4 / alpha.5 的内部数据，旧数据保留不删除，用户重新导入酒馆 JSON。
- 为保护会话历史和提示词缓存，注入逻辑不修改 `req.system_prompt` / `req.contexts`；必须通过 `extra_user_content_parts` + `mark_as_temp()` 注入。若 API 不可用则跳过注入并记录错误。最低 AstrBot 版本提升至 4.24.0（同时满足插件 Logo 与临时标记 API 要求）。
- 优化目标会话登记，避免每条消息都触发同步磁盘写入；普通活跃会话最多每 5 分钟刷新一次 last_seen。
- 新增范围、目标登记、API scope、NativeConfig 同步、缓存安全和 UI 静态验收测试；总计 49 项通过。
- 当前仍待用户的真实 AstrBot 主机与模型供应商缓存指标验收。

## 0.1.0-alpha.4 — 2026-11-16

- 修复 Web API 保存条目、删除条目时清理定时触发状态所引用的未定义 `book_id`；缺失世界书 ID 时返回明确的 400 错误。
- 新增无需安装 AstrBot 主机即可执行的 Web API handler mock 测试，覆盖保存、删除和缺少 ID 的错误路径。
- 自动化测试增至 29 项；安装 ZIP 已生成，并在解压副本中重复通过全部检查。真实 AstrBot 主机集成仍待目标环境验收。

## 0.1.0-alpha.3 — 2026-11-16

- 增加全局大小写敏感与整词匹配设置；条目可继承全局默认或单独覆盖。全局整词匹配默认开启，以对齐 ST 默认值。
- 修复 Character Book V2 顶层 `case_sensitive` / `position` 字段的编辑写回；支持 V2 字符串位置值。
- 修复编辑 Character Book V2 条目时把规范化默认值批量写入 `extensions` 的问题；仅写入实际改动值或原本存在的扩展值。
- 增加合成酒馆世界书 fixture、AI 交接文档和可重复构建 ZIP 的打包脚本。
- 回归测试增至 26 项。

## 0.1.0-alpha.2 — 2026-11-16

- 补齐中文 README、架构设计、兼容矩阵、开发维护指南、测试清单和开发检查点。
- 修正 Character Book V2 的 `id` 作为稳定内部 UID，避免编辑时将条目 ID 改为数组序号。
- 修正单条目 `scanDepth` 可以高于全局默认深度的扫描流程。
- 明确递归步数按总扫描轮数处理：1 代表仅初始扫描，2 代表增加一轮递归；0 为预算受限模式并有 21 轮硬上限。
- 恢复常驻条目优先输出、随后按 insertion order 排序的处理。
- UI 增加 `selective` 开关，编辑时不再强制把关闭的辅助关键词筛选打开。
- Character Book V2 `use_probability` 扩展字段按 snake_case 写回。
- 上传时在可用情况下先检查文件声明大小，保存后再检查一次。
- 新增扫描深度、递归边界、概率关闭、选择性筛选、V2 ID 和存储状态测试。

## 0.1.0-alpha.1 — 初始开发检查点

- 建立 AstrBot Star 插件、Plugin View 和基础世界书引擎。
- 支持酒馆 JSON 与 Character Book V2 基础解析、编辑和导出。
- 加入关键词、辅助关键词、递归、包含组、概率与定时效果初步实现。
