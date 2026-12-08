"""Atomic JSON storage for worldbooks, target sessions, and runtime state.

Every worldbook, session state file and settings file lives under one plugin
data directory; writes go through a temp file plus ``os.replace``.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, NamedTuple

from .parser import (
    assign_vector_keys,
    entry_disabled,
    entry_uses_v2_vocabulary,
    is_v2_book,
    normalize_entry_frozen,
    numeric_position,
    safe_int as _safe_int,
    safe_nonneg_int,
    tavern_only_signals,
)
# 策略枚举必须**单一权威定义**：字符串常量复制一份到两处无法被测试锁住，
# 改名时静默后退默认值（本仓同类缺陷已复发多次）。
# 依赖方向 storage → matcher → parser → field_spec 无环，且 matcher 已在
# main 的导入链上，不引入额外启动开销。
# （对比：REGEX_CACHE_* 是数值且仅有 3 行夹取逻辑，重复复制可接受；语义不同。）
from .matcher import (
    DEFAULT_MIN_ACTIVATIONS_DEPTH_MAX,
    INSERTION_STRATEGIES,
    INSERTION_STRATEGY_EVENLY,
)
from .vector import DEFAULT_SIMILARITY_THRESHOLD, VectorStore, clamp_threshold


def _sanitize_json_constant(token: str) -> None:
    """把 JSON 里的 ``Infinity`` / ``-Infinity`` / ``NaN`` 归一成 ``None``。

    Python 的 ``json`` 模块**默认接受**这三个非标准字面量（RFC 8259 不允许），
    而 JavaScript 的 ``JSON.parse`` 会直接拒绝 —— 也就是说这种文件在酒馆里
    本来就打不开。它们是 ``inf`` / ``nan`` 进入内存的唯一入口，一旦漏进去，
    下游随便一个 ``int()`` 都会抛 ``OverflowError``。

    这里选择**归一成 None** 而不是把整个文件判为损坏：

    * 非有限数在语义上没有信息量，降级成"字段缺省"不会丢用户数据；
    * 若判为损坏，升级后原本能打开的书会突然打不开，这是更重的回归；
    * 下游所有读数值的地方都已经把 ``None`` 当默认值处理。
    """
    return None


DEFAULT_SETTINGS: dict[str, Any] = {
    # 键顺序必须与 ``_conf_schema.json`` 和 WebUI 设置面板一致：
    # AstrBot 原生配置页按 schema 的键顺序渲染，WebUI 按这里的顺序渲染，
    # 三处漂移会让「同一个设置项在两个页面位置不同」，排查时极易看漏。
    "enabled": True,
    "scan_depth": 3,
    "recursive": True,
    "max_recursion_steps": 5,
    "delay_scan_policy": "safe",
    "budget_chars": 24000,
    "prioritize_inclusion": False,
    "group_scoring": False,
    "include_names": True,
    "name_prefix_mode": "auto",
    "respect_position_order": False,
    "case_sensitive_keys": False,
    "match_whole_words": True,
    "show_source_tags": True,
    # 多本书同时命中时的来源优先级（见 core/matcher.py 的 INSERTION_STRATEGY_*）。
    # 默认 ``evenly`` 与 0.5.0 行为逐字一致。
    "insertion_strategy": INSERTION_STRATEGY_EVENLY,
    # 预算溢出时是否额外打一条 warning 日志（观测开关，不影响激活结果）。
    "alert_on_overflow": False,
    # 最少激活条数：常规扫描命中不足时向更早历史补扫。0 = 关闭。
    "min_activations": 0,
    # 补扫深度上限。0 表示采用 DEFAULT_MIN_ACTIVATIONS_DEPTH_MAX（20）。
    "min_activations_depth_max": 0,
    # ST 的 ``\x01`` 消息分隔符：给每个非空扫描段前加一个前缀标记，
    # 让 ``^\x01名字`` 这类锚定到消息开头的关键词能命中。
    #
    # 默认 False = 不改变现有世界书的激活结果。AstrBot 交给钩子的已经是
    # 切分好的消息列表，标记本身已经丢失，所以只能在扫描时重建。
    "use_st_message_separator": False,
    # ``{{user}}`` / ``{{char}}`` 宏展开（关键词比较 + 注入正文）。
    #
    # 默认 False：未经用户同意改写字面量是不可接受的 —— 教程正文、
    # 正则示例里真的会有 ``{{char}}`` 字样。
    "expand_basic_macros": False,
    # --- 向量召回（0.6.0）-------------------------------------------
    # 默认 False：关闭时零 provider 请求、零内存占用，现有测试与关键词路径
    # 逐字不变。开启前必须先手动「构建向量索引」，否则没有缓存可召回。
    "vector_enabled": False,
    # 显式指定嵌入服务商 ID。空串 = 自动选用 AstrBot 里第一个可用的嵌入模型。
    #
    # 为什么不用 ``_special: select_provider``：AstrBot 的那个选择器面向
    # **对话模型**，会把 chat provider 混进来。纯字符串配合默认空串最稳。
    "vector_provider_id": "",
    # 相似度阈值。**引用 `core/vector.py` 的单一常量**，不再在这里另写一个字面量
    # —— 两处各写一份时，改一处就会出现「界面显示 A、实际生效 B」的分裂
    # （r8 复核时真实踩到：只改了 vector.py，而此处仍是旧值，且单测因断言
    # 本字典而误报「未生效」）。允许区间 0.05~0.99，越界由 _normalize_settings 夹取。
    "vector_threshold": DEFAULT_SIMILARITY_THRESHOLD,
    # 单本书最多注入多少条向量命中。0 = 不限（不建议：与 useGroupScoring 冲突）。
    "vector_max_hits": 0,
    "max_import_mb": 100,
    # 正则编译缓存容量（仅是性能开关，不影响任何匹配结果）。
    # 实测每个编译后的 pattern 约 2 KB；默认 8192 ≈ 16 MB。
    "regex_cache_size": 8192,
    "default_scope_mode": "global",
    "default_scope_umos": [],
}


class DamagedFileError(ValueError):
    """Raised when a write targets a protected data file marked as damaged.

    独立异常类型的作用是让调用方分流：WebUI 写接口返回 409，而 LLM Hook
    里的后台写路径可以静默跳过，不会把异常抛进对话流程。
    """

    def __init__(self, file_key: str, reason: str):
        self.file_key = file_key
        self.reason = reason
        super().__init__(
            f"数据文件 {file_key} 已损坏（{reason}），已阻止覆盖；请先备份并手动修复原文件"
        )


# 书名落盘时的字符上限。抽成常量是因为**三处**用了同一个数，而其中两处是
# 「先把 base 截短，再拼「（副本）」后缀」的拼接逻辑（0.4.6 R-10）：任何一处
# 忘了留出后缀的位置，都会得到「副本与原书同名」。
# 前端 `views/worldinfo/app.js` 的 ``BOOK_NAME_MAX`` 必须与之相同，
# `tests/test_book_actions.py` 里有用例把两边钉住。
BOOK_NAME_MAX_LEN = 160

# 用 ``\A`` / ``\Z`` 而不是 ``^`` / ``$``：Python 的 ``$`` 默认也匹配末尾
# ``\n`` 之前，``"book1\n"`` 会因此穿透校验；而它会被原样拼进文件名，
# 等于绕过了字符集与 Windows 保留名校验（R1-4）。
_SAFE_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,80}\Z")
# Windows 保留设备名：即使符合上面的字符集也不能当文件名。
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def safe_id(value: str) -> str:
    """校验一个 ID 是否可直接用作文件名。

    必须**严格拒绝**而不是静默剥离非法字符：`re.sub` 会把 `"../book1"`
    变成 `"book1"`（静默命中另一本真实存在的书）、把 `"my book"` 变成
    `"mybook"`（与磁盘文件名不一致，后续前缀清理对不上），`"CON"` 这类
    Windows 保留名更是直接导致建文件失败（P1-7）。
    """
    raw = str(value or "")
    if not _SAFE_ID_RE.match(raw) or raw.upper() in _WIN_RESERVED_NAMES:
        raise ValueError("无效 ID")
    return raw


def _uid_str(value: Any) -> str:
    """条目 UID / 展示序号的安全字符串化。

    不能用 ``str(value or "")``：SillyTavern 条目 UID 常从整数 ``0`` 起算，
    ``0 or ""`` 会静默变成空串，导致整数 0 号条目的定时状态永远清不掉、
    ``ui_order`` 里的 0 号条目被丢弃（P1-6）。
    """
    return "" if value is None else str(value).strip()


PERSONA_MODE_ALL = "all"
PERSONA_MODE_SELECTED = "selected"
PERSONA_ID_MAX_LEN = 255
"""``Persona.persona_id`` 在 AstrBot 数据库里是 ``max_length=255``（po.py:163）。"""


def normalize_scope(scope: Any) -> dict[str, Any]:
    """Normalize book/group scope: chat dimension AND persona dimension.

    两个维度**同时**生效（交集）。``mode`` 决定会话维度，``persona_mode``
    决定人格维度，两者互不覆盖。旧数据没有 ``persona_mode`` / ``persona_ids``
    时自动补齐为 ``"all"`` / ``[]``，因此零迁移。

    返回的对象**始终**包含四个键。``main.py`` 的 ``needs_persona`` 门控直接读
    ``scope["persona_mode"]``，缺键会让绑定人格的书静默不生效，
    所以这条不变量有专门的测试（``test_normalize_scope_always_returns_all_four_keys``）。

    入参兼容 OPT-3 冻结后的 ``MappingProxyType`` 与 ``tuple``：只写 ``dict`` /
    ``list`` 会让冻结视图静默降级成「全局 + 全部人格」（fail-open），把一本只该在
    某个人格下生效的书变成到处生效（P2-6）。
    """
    if not isinstance(scope, Mapping):
        scope = {}
    # ``.strip()`` 不能省：只 ``.lower()`` 时 ``" SELECTED "`` 会变成
    # ``" selected "`` 不在白名单里 → 静默降级为 ``global``。而 ``validate_scope()``
    # 已经用 ``strip().lower()`` 判过了，两处必须同口径（0.4.6 P2-1）。
    mode = str(scope.get("mode") or "global").strip().lower()
    if mode not in {"global", "selected"}:
        mode = "global"
    targets = scope.get("target_umos") or scope.get("targets") or []
    if isinstance(targets, str):
        targets = [targets]
    # 不用 ``list`` 限定：冻结视图里是 ``tuple``。
    if not isinstance(targets, (list, tuple)):
        targets = []
    cleaned = []
    seen = set()
    for value in targets:
        umo = str(value or "").strip()
        if umo and len(umo) <= 1024 and umo not in seen:
            seen.add(umo)
            cleaned.append(umo)
    if mode == "global":
        cleaned = []

    persona_mode = str(scope.get("persona_mode") or PERSONA_MODE_ALL).strip().lower()
    if persona_mode not in {PERSONA_MODE_ALL, PERSONA_MODE_SELECTED}:
        persona_mode = PERSONA_MODE_ALL
    raw_personas = scope.get("persona_ids") or []
    if isinstance(raw_personas, str):
        raw_personas = [raw_personas]
    if not isinstance(raw_personas, (list, tuple)):
        raw_personas = []
    cleaned_personas: list[str] = []
    seen_personas: set[str] = set()
    for value in raw_personas:
        pid = str(value or "").strip()
        if (
            pid
            and len(pid) <= PERSONA_ID_MAX_LEN
            and pid not in seen_personas
        ):
            seen_personas.add(pid)
            cleaned_personas.append(pid)
    if persona_mode == PERSONA_MODE_ALL:
        cleaned_personas = []

    return {
        "mode": mode,
        "target_umos": cleaned,
        "persona_mode": persona_mode,
        "persona_ids": cleaned_personas,
    }


def validate_scope(scope: Any) -> dict[str, Any]:
    """Normalize, then reject empty lists for the ``selected`` modes.

    API write paths must surface these as 400 instead of silently saving a
    scope that can never match: ``mode == "selected"`` with no chats (or
    ``persona_mode == "selected"`` with no personas) makes the book
    permanently inert and the user has no way to notice.

    **写路径必须 fail-closed**（0.4.6 审核 P2-1）：只读路径靠
    :func:`normalize_scope` 容错，脏数据不能让历史书读不出来；但写入时
    把 ``"select"``（拼错）静默降级成 ``global`` 会让一本只该在某个群里
    生效的书变成到处生效，而界面上看起来完全正常。所以这里额外拒绝
    非对象以及不在白名单里的枚举值。
    """
    if not isinstance(scope, Mapping):
        raise ValueError("scope 必须是 JSON 对象")
    raw_mode = scope.get("mode")
    if raw_mode is not None and (
        not isinstance(raw_mode, str)
        or raw_mode.strip().lower() not in {"global", "selected"}
    ):
        raise ValueError("scope.mode 仅支持 global 或 selected")
    raw_persona_mode = scope.get("persona_mode")
    if raw_persona_mode is not None and (
        not isinstance(raw_persona_mode, str)
        or raw_persona_mode.strip().lower()
        not in {PERSONA_MODE_ALL, PERSONA_MODE_SELECTED}
    ):
        raise ValueError("scope.persona_mode 仅支持 all 或 selected")
    normalized = normalize_scope(scope)
    if normalized["mode"] == "selected" and not normalized["target_umos"]:
        raise ValueError("指定会话模式至少选择一个群聊或私聊")
    if (
        normalized["persona_mode"] == PERSONA_MODE_SELECTED
        and not normalized["persona_ids"]
    ):
        raise ValueError("指定人格模式至少选择一个人格")
    return normalized


# ---------------------------------------------------------------------------
# WebUI display state (``ui_state.json``)
# ---------------------------------------------------------------------------
#
# 折叠状态这类偏好**必须**落在服务端：插件 View 跑在
# ``sandbox="allow-scripts allow-forms allow-downloads"`` 的 iframe 里
# （无 ``allow-same-origin`` → 不透明源），``localStorage`` / ``sessionStorage`` /
# cookie / ``indexedDB`` / ``caches`` 全部抛 ``SecurityError``；``window.name``
# 能写，但 F5 与「切菜单再回来」都会重建 iframe，实测都被清空。
# 宿主 bridge 也没有任何存储 API。所以唯一的跨刷新途径就是服务端文件。
#
# 刻意**不**把 ``ui_state.json`` 放进 ``_PROTECTED_ROOT_FILES``：它不是用户数据，
# 损坏时只该静默重来。放进保护列表会让「点一下折叠」收到「分组数据损坏」的
# 409，语义彻底错位（而且用户完全不知道该修什么）。
UI_STATE_VERSION = 1
UI_STATE_MAX_COLLAPSED_GROUPS = 500
# 必须 >= ``_SAFE_ID_RE`` 的上限（80）：书 id / 分组 id 都是由 ``safe_id()``
# 校验过的，卡在 64 会让 65~80 字的合法 id 在保存展示状态时被静默丢弃 ——
# 书本身能建、能打开，却永远记不住「上次选的是它」和「这个分组折叠了」（F-10）。
UI_STATE_GROUP_ID_MAX_LEN = 80
UI_STATE_BOOK_ID_MAX_LEN = 80
UI_STATE_FIELDS: frozenset[str] = frozenset(
    {"version", "collapsed_groups", "lib_collapsed", "active_book_id"}
)


def normalize_ui_state(raw: Any) -> dict[str, Any]:
    """Coerce arbitrary JSON into the one shape the WebUI expects.

    永不抛异常：``ui_state.json`` 是纯展示偏好，任何脏值都只该退回默认值 ——
    不能因为一个多写的字符就让整页打不开。这与 ``normalize_scope()`` 的策略
    不同：那个有安全含义（范围泄漏），必须对写入方报 400。
    """
    if not isinstance(raw, Mapping):
        raw = {}
    values = raw.get("collapsed_groups")
    # 不用 ``list`` 限定：冻结视图里是 ``tuple``。字符串也不当集合用 ——
    # ``"abc"`` 会变成三个分组 id。
    if isinstance(values, (list, tuple)):
        candidates: Any = values
    else:
        candidates = []
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in candidates:
        if not isinstance(value, str):
            continue
        group_id = value.strip()
        if not group_id or len(group_id) > UI_STATE_GROUP_ID_MAX_LEN:
            continue
        if group_id in seen:
            continue
        seen.add(group_id)
        cleaned.append(group_id)
        if len(cleaned) >= UI_STATE_MAX_COLLAPSED_GROUPS:
            break
    # ``lib_collapsed`` 只认真正的布尔：``"false"`` / ``0`` / ``1`` 都是客户端
    # bug，把它们当成 True 会让用户一打开就看到折叠的书库且不知道为什么。
    # ``is True`` 而不是 ``== True``：Python 里 ``1 == True``，用 ``is`` 才能把
    # 数字筛掉。
    #
    # ``active_book_id`` 是「上次打开的书」，**故意不校验书是否存在**：那个判断
    # 归前端（它手里有 books 列表）。在这里查 books/ 目录会让两个文件耦合，
    # 而且读到一本正在被外部删除的书时会把整份 UI 状态判成无效。
    # 前端拿到一个不存在的 id 时直接忽略（正好是用户要的「没了就恢复默认」）。
    raw_book_id = raw.get("active_book_id")
    book_id = raw_book_id.strip() if isinstance(raw_book_id, str) else ""
    if len(book_id) > UI_STATE_BOOK_ID_MAX_LEN:
        book_id = ""
    return {
        "version": UI_STATE_VERSION,
        "collapsed_groups": cleaned,
        "lib_collapsed": raw.get("lib_collapsed") is True,
        "active_book_id": book_id,
    }


def resolve_book_scope(
    book: dict[str, Any],
    groups_by_id: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], str]:
    """Return the effective scope and where it came from.

    A group scope, when present, always wins over the book's own scope. A group
    without a scope deliberately falls back to the book so that merely filing a
    book into a group never changes where it takes effect.
    """
    if groups_by_id:
        group = groups_by_id.get(str(book.get("group_id") or ""))
        if group and group.get("scope"):
            return normalize_scope(group["scope"]), "group"
    return normalize_scope(book.get("scope")), "book"


def book_applies_to_target(
    book: dict[str, Any],
    umo: str,
    groups_by_id: dict[str, dict[str, Any]] | None = None,
    *,
    persona_id: str | None = None,
) -> bool:
    """Evaluate the chat scope AND the persona scope in one boolean check.

    ``persona_id`` is keyword-only on purpose: the ten existing call sites pass
    two or three positional arguments, and a bare fourth positional parameter
    would silently turn ``groups_by_id`` calls into persona lookups.

    When ``persona_mode == "all"`` the persona argument is ignored entirely, so
    callers that never enabled the feature keep the exact pre-0.4.3 behaviour
    without paying for anything.

    ``persona_id`` being ``None`` / empty makes persona-restricted books
    **not** apply (fail-closed): AstrBot could not tell us which persona is
    active, and guessing "match everything" would leak one persona's lore into
    another's conversation and instantly exhaust the budget.
    """
    scope, _source = resolve_book_scope(book, groups_by_id)
    # umo 先 strip 再比：调用方偶尔会带着首尾空白传进来（前端输入框 / 配置
    # 里手写的 UMO），不清掉会把一条合法绑定判成不匹配，表现为「书没生效」
    # 而范围面板里明明勾着（L-2）。
    clean_umo = str(umo or "").strip()
    chat_ok = scope["mode"] == "global" or (
        bool(clean_umo) and clean_umo in scope["target_umos"]
    )
    if not chat_ok:
        return False
    if scope["persona_mode"] == PERSONA_MODE_ALL:
        return True
    pid = str(persona_id or "").strip()
    return bool(pid) and pid in scope["persona_ids"]


class FrozenEntryRecord(NamedTuple):
    """一条条目的只读规范化模板（OPT-3 方案 3B）。

    ``data`` 的外层与内层均为 ``MappingProxyType`` / ``tuple``，物理只读；
    使用方必须 ``dict(record.data)`` 取一份请求私有的外层可写字典。
    ``delay`` / ``cooldown`` / ``sticky`` / ``disabled`` 在构建时预解析，
    快路径因此不需要再做任何字典查表或正则。
    """

    uid: str
    data: Mapping[str, Any]
    delay: int
    cooldown: int
    sticky: int
    disabled: bool


class NormalizedBookCache(NamedTuple):
    """一本书的全部冻结条目 + 书级「是否存在定时条目」标记。"""

    records: tuple[FrozenEntryRecord, ...]
    has_timed_effects: bool


class WorldInfoStore:
    # 用户数据：读取失败要登记、要拒写。派生状态（sessions / imports / exports）
    # 不在其中——它们是可重建的，坏了应当直接重新生成。
    _PROTECTED_ROOT_FILES = frozenset({"settings.json", "targets.json", "groups.json"})

    def __init__(self, root: str | Path, logger: Any = None):
        self.root = Path(root)
        self.logger = logger
        self.books_dir = self.root / "books"
        self.sessions_dir = self.root / "sessions"
        # 向量召回缓存（每本书一个 JSON）。派生数据：损坏/缺失时静默重建，
        # **不**进 ``_PROTECTED_ROOT_FILES``。目录不在 ``__init__`` 里建，
        # 避免「从未开启向量功能」的用户凭空多一个空目录。
        self.vector_store = VectorStore(self.root / "vectors")
        self.settings_path = self.root / "settings.json"
        self.targets_path = self.root / "targets.json"
        self.groups_path = self.root / "groups.json"
        # WebUI 展示偏好（分组折叠 / 书库折叠）。**不**在 `_PROTECTED_ROOT_FILES`
        # 里：它损坏时只该静默重来，不能弹「数据损坏」或拒写。
        self.ui_state_path = self.root / "ui_state.json"
        # ``None`` = 还没读过磁盘。采用懒读而不是 ``__init__`` 里读：
        # 整套测试会构造上千个 store，凭空多一次文件 IO 既慢又会把
        # 「文件不存在」变成构造期噪声。首读之后全在内存，
        # 语义与「启动读一次」等价。
        self._ui_state: dict[str, Any] | None = None
        # 损坏登记必须在任何 _read_json / _write_json 之前就位
        self._damaged: dict[str, dict[str, str]] = {}
        # 「id 与文件名不一致」只提示一次；进程内内存集合，规模与书的数量同阶
        self._id_mismatch_logged: set[tuple[str, str]] = set()
        # settings.json 损坏期间的内存运行值（来自 AstrBot 原生配置），绝不写盘
        self._settings_fallback: dict[str, Any] | None = None
        # 书单只需要元数据，缓存按文件 mtime/大小失效，避免每次刷新都解析整本世界书
        self._meta_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}
        # LLM Hook 只读整本书；独立缓存避免每轮请求重复解析大 JSON
        self._book_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}
        # 结构版本与展示排序索引：只随 entries 集合或展示顺序变化而失效，
        # 修改 disable / constant 这类不影响分页的字段不会让它们作废。
        self._structure_cache: dict[str, tuple[dict[str, Any], str, list[int]]] = {}
        # OPT-3 方案 3B：与书籍对象身份绑定的全层只读规范化缓存。
        # 键为 book_id，值里的第一项必须是 _book_cache 里的同一个对象，
        # 通过 `cached[0] is book` 校验；本缓存**不会**向 book 本体写入任何键。
        self._normalized_cache: dict[str, tuple[dict[str, Any], NormalizedBookCache]] = {}
        # targets.json 解析结果缓存：(mtime_ns, size, records)|None。
        # 每轮 Hook 都会 register_target()，不缓存就要每轮解析几百 KB JSON。
        self._targets_cache: tuple[int, int, dict[str, dict[str, Any]]] | None = None
        self.lock = threading.RLock()
        self.books_dir.mkdir(parents=True, exist_ok=True)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        if not self.settings_path.exists():
            self._write_json(self.settings_path, DEFAULT_SETTINGS)
        if not self.targets_path.exists():
            self._write_json(self.targets_path, {})
        if not self.groups_path.exists():
            self._write_json(self.groups_path, [])

    # ------------------------------------------------------------------
    # Damaged-file bookkeeping
    # ------------------------------------------------------------------
    def _file_key(self, path: Path) -> str:
        """Stable, non-absolute identifier used in logs and in the WebUI."""
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:
            return path.name

    def _cache_path_key(self, path: Path) -> str:
        """Case-insensitive filesystem key for ``_meta_cache`` / ``_book_cache``.

        On Windows ``books/Bad.JSON`` and ``books/bad.json`` are the **same
        file**, but their ``str(path)`` differ. Keying the caches on the raw
        string therefore splits one file into two entries: two meta-cache rows,
        two damage records, and a stale lowercase key that survives after the
        user fixes the uppercase file — which makes ``save_book()`` raise
        ``DamagedFileError`` forever (P1-6).
        """
        return os.path.normcase(str(path))

    @staticmethod
    def _book_cache_key(book_id: Any) -> str:
        """``_structure_cache`` / ``_normalized_cache`` 的键。

        这两层缓存以 ``book_id`` 为键，而 ``book_id`` 来自文件名（Windows 上
        ``Bad.JSON`` 与 ``bad.json`` 是同一个文件，``stem`` 却不同）。外部删书
        或大小写混用时，未归一的键会残留内存强引用，读写两侧也会彼此找不到
        （L-1）。统一走 ``os.path.normcase``。
        """
        return os.path.normcase(str(book_id))

    def _damaged_key(self, path: Path) -> str:
        """``_damaged`` 的查找键：同样大小写不敏感。

        展示用的原始大小写保留在 ``item["file"]`` 里，不影响 WebUI 显示。
        """
        return os.path.normcase(self._file_key(path))

    def _is_protected_path(self, path: Path) -> bool:
        """Only user data is protected; derived state stays overwritable."""
        key = self._file_key(path)
        if key in self._PROTECTED_ROOT_FILES:
            return True
        # 大小写不敏感：Windows 上 books/bad.JSON 依旧是用户数据，
        # 用 `suffix == ".json"` 会把它排除在保护之外。
        return path.parent == self.books_dir and path.suffix.lower() == ".json"

    def _mark_damaged(self, path: Path, reason: str) -> None:
        # 本方法可能在 self.lock 内被调用：只做内存比较，绝不执行磁盘 IO
        if not self._is_protected_path(path):
            return
        key = self._damaged_key(path)
        # ``file`` 保留原始大小写，前端警告条按它展示；内部查找一律用 normcase 键。
        item = {"file": self._file_key(path), "reason": reason}
        previous = self._damaged.get(key)
        self._damaged[key] = item
        if previous != item and self.logger is not None:
            self.logger.warning(
                "WorldInfo data file is damaged: %s (%s)", item["file"], reason
            )

    def _clear_damaged(self, path: Path) -> None:
        self._damaged.pop(self._damaged_key(path), None)

    def _invalidate_book_caches(self, path: Path, book_id: str | None = None) -> None:
        """Drop every cache that can hold data from ``path``.

        There are four caches and they are populated on different read paths,
        so a write that only clears one of them leaves the others serving stale
        data. ``(st_mtime_ns, st_size)`` cannot be trusted to notice an edit on
        coarse filesystems (and never notices a same-length rewrite such as
        ``order: 1 -> 2`` or a one-character title change), so invalidation must
        be explicit at every write site.
        """
        key = self._cache_path_key(path)
        self._meta_cache.pop(key, None)
        self._book_cache.pop(key, None)
        self._structure_cache.pop(self._book_cache_key(book_id or path.stem), None)
        self._normalized_cache.pop(self._book_cache_key(book_id or path.stem), None)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Hold the store lock across a whole read-modify-write sequence.

        A Web API handler typically does ``get_book`` → edit in memory →
        ``save_book``. Each of those takes the lock on its own, so two
        concurrent requests can both read the same snapshot and the later write
        silently discards the earlier one. Wrapping the sequence makes it
        atomic. ``self.lock`` is an ``RLock``, so the nested store calls inside
        the block stay reentrant.

        The block must never ``await``: it would block the event loop while the
        lock is held.
        """
        with self.lock:
            yield

    def is_damaged(self, path: Path) -> bool:
        with self.lock:
            return self._damaged_key(path) in self._damaged

    def damaged_files(self) -> list[dict[str, str]]:
        with self.lock:
            return [copy.deepcopy(self._damaged[key]) for key in sorted(self._damaged)]

    def is_book_damaged(self, book_id: str) -> dict[str, str] | None:
        """Return the damage record for one book id, or ``None``.

        调用方据此区分「书不存在」(404) 与「书存在但读不出来」(409)。
        """
        try:
            book_id = safe_id(book_id)
        except ValueError:
            return None
        key = self._damaged_key(self.books_dir / f"{book_id}.json")
        with self.lock:
            item = self._damaged.get(key)
            return copy.deepcopy(item) if item is not None else None

    def is_damaged_settings(self) -> bool:
        return self.is_damaged(self.settings_path)

    def _handle_read_failure(self, path: Path, reason: str) -> None:
        if self._is_protected_path(path):
            self._mark_damaged(path, reason)
        elif self.logger is not None:
            self.logger.debug(
                "WorldInfo ephemeral state reset (%s): %s", self._file_key(path), reason
            )

    # ------------------------------------------------------------------
    # Low-level JSON IO
    # ------------------------------------------------------------------
    def _write_json(self, path: Path, data: Any, *, compact: bool = False) -> None:
        if self._is_protected_path(path):
            key = self._damaged_key(path)
            damaged = self._damaged.get(key)
            if damaged is not None:
                raise DamagedFileError(damaged["file"], damaged["reason"])
        path.parent.mkdir(parents=True, exist_ok=True)
        # mkstemp 生成唯一临时名：固定 `.tmp` 在并发写同一文件时会互相踩踏，
        # 且写入中途失败会永久残留半截文件（P1-9）。
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
        )
        temporary = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                if compact:
                    # 仅派生运行时文件（sessions/*.json）使用：省掉缩进约 28% 体积，
                    # 用户数据文件必须保持 indent=2，方便手写修复与走查。
                    #
                    # allow_nan=False：万一有非有限值逃过上游守卫，宁可当场报错，
                    # 也不能写出 `Infinity` —— 那是非法 JSON，酒馆/其它工具都读不了。
                    json.dump(
                        data,
                        handle,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    )
                else:
                    json.dump(
                        data, handle, ensure_ascii=False, indent=2, allow_nan=False
                    )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            # Windows 上杀软/索引器会短暂占用目标文件，os.replace 会抛
            # PermissionError；重试几次即可，不能直接让整次保存失败。
            last_error: BaseException | None = None
            for attempt in range(5):
                try:
                    os.replace(temporary, path)
                    return
                except PermissionError as exc:
                    last_error = exc
                    if attempt == 4:
                        raise
                    time.sleep(0.02 * (attempt + 1))
            if last_error is not None:  # pragma: no cover - 防御性兜底
                raise last_error
        except BaseException:
            # 任何失败路径都不能留下 .tmp 残骸
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _read_json(
        self,
        path: Path,
        default: Any = None,
        *,
        expected_type: type | None = None,
        type_label: str = "",
        clear_on_success: bool = True,
    ) -> Any:
        """读一个 JSON 文件并做顶层类型校验。

        ``clear_on_success=False`` 供“读完还要继续校验”的调用方使用：默认会在
        返回前清掉损坏标记，而结构校验（``entries`` 必须是数组等）发生在
        这个函数**之外**。那种情况下先清会把刚登记的损坏抹掉一半，导致
        每轮读盘都重复打 WARNING（P1-5）。
        """
        try:
            # utf-8-sig 而不是 utf-8：Windows 记事本保存会带 BOM，用 utf-8 读会让
            # ``json.load`` 在第一个字符就报错，用户手工修好文件反而变成「持续损坏」（S-1）。
            with path.open("r", encoding="utf-8-sig") as handle:
                # parse_constant 是 Infinity / -Infinity / NaN 的**唯一**入口拦截点：
                # 不在这里归一，下游每个 int()/float() 都得各自防一遍（F-2）。
                value = json.load(handle, parse_constant=_sanitize_json_constant)
        except FileNotFoundError:
            self._clear_damaged(path)
            return copy.deepcopy(default)
        except json.JSONDecodeError as exc:
            self._handle_read_failure(path, f"JSON 解析失败：第 {exc.lineno} 行第 {exc.colno} 列")
            return copy.deepcopy(default)
        except UnicodeDecodeError:
            self._handle_read_failure(path, "文件不是有效的 UTF-8 文本")
            return copy.deepcopy(default)
        except OSError as exc:
            # 不把 OSError 里的本机绝对路径暴露给前端
            self._handle_read_failure(path, f"读取失败：{exc.strerror or type(exc).__name__}")
            return copy.deepcopy(default)

        if expected_type is not None and not isinstance(value, expected_type):
            label = type_label or expected_type.__name__
            self._handle_read_failure(path, f"顶层结构必须是 JSON {label}")
            return copy.deepcopy(default)

        if clear_on_success:
            self._clear_damaged(path)
        return value

    def get_settings(self) -> dict[str, Any]:
        with self.lock:
            settings = self._read_json(
                self.settings_path,
                DEFAULT_SETTINGS,
                expected_type=dict,
                type_label="对象",
            )
            # settings.json 损坏期间，运行值回退到 AstrBot 原生配置，
            # 否则用户在 AstrBot 面板里设置的扫描深度、预算等会静默失效。
            if self._damaged.get(self._damaged_key(self.settings_path)) and self._settings_fallback is not None:
                return copy.deepcopy(self._settings_fallback)
            merged = copy.deepcopy(DEFAULT_SETTINGS)
            if isinstance(settings, dict):
                merged.update(settings)
            # 必须归一化后再交给调用方：手改 settings.json 写入
            # {"scan_depth": "bad"} 时，Hook 里的 int() 会当场抛 ValueError
            # 并中断整轮对话（P1-1）；max_import_mb: 5000 也会绕过钳制（P2-6）。
            return self._normalize_settings(merged)

    def set_damaged_settings_fallback(self, settings: dict[str, Any] | None) -> None:
        """内存兜底：仅在 settings.json 损坏期间生效，绝不写盘。

        注意：``save_settings()`` 每次成功落盘后也会刷新这里（为了运行期
        损坏能退回最后一次有效值，F-4），所以本属性在正常运行期**并非** ``None``
        —— 它的含义是「最后一次已知有效的配置」，不只是「启动期损坏兜底」。
        """
        with self.lock:
            self._settings_fallback = (
                self._normalize_settings(settings) if isinstance(settings, dict) else None
            )

    # 布尔型配置项：非布尔值一律按 DEFAULT_SETTINGS 回退。
    # 不能依赖运行期的 bool()：手写 "false" 字符串会被判成 True（P2-4）。
    _BOOL_SETTINGS = (
        "enabled",
        "recursive",
        "prioritize_inclusion",
        "group_scoring",
        "include_names",
        "respect_position_order",
        "case_sensitive_keys",
        "match_whole_words",
        "show_source_tags",
        "alert_on_overflow",
        "use_st_message_separator",
        "expand_basic_macros",
        "vector_enabled",
    )

    @classmethod
    def _normalize_settings(cls, raw: dict[str, Any]) -> dict[str, Any]:
        merged = copy.deepcopy(DEFAULT_SETTINGS)
        allowed = set(DEFAULT_SETTINGS)
        for key, value in (raw or {}).items():
            if key in allowed:
                merged[key] = value
        # 四个数值配置统一口径：**越下界回退默认值，越上界截断上限**。
        #
        # 为什么不能只用 ``max(下界, ...)``：那会把手误的负数静默升级成
        # **另一个合法但语义完全不同**的值，用户看不出任何异常：
        #   · ``scan_depth: -2``  → 0  = 关闭聊天扫描（关键词条目不触发了）
        #   · ``max_recursion_steps: -3`` → 0 = 不限递归，硬上限 21 轮
        #   · ``budget_chars: -10`` → 0 = 完全不限预算
        #   · ``max_import_mb: -5`` → 1 MB（比默认 100 MB 小 100 倍）
        #
        # 而 AstrBot 原生配置页渲染的数字框**没有 min 约束**
        # （``astrbot_config.check_config_integrity()`` 只做「缺键补默认 /
        # None 补默认 / 类型不匹配补默认」，根本不看 min/max），所以用户能
        # 直接输负数。这里就是唯一能拦住的地方。
        #
        # 显式 ``0`` 仍然是合法语义（关闭扫描 / 不限递归 / 不限预算），只有
        # 负数才是脏值 —— 与 ``core/matcher.py:normalize_recursion_steps()`` 同口径。
        raw_depth = _safe_int(merged.get("scan_depth"), 3)
        merged["scan_depth"] = 3 if raw_depth < 0 else min(100, raw_depth)
        raw_steps = _safe_int(merged.get("max_recursion_steps"), 5)
        merged["max_recursion_steps"] = 5 if raw_steps < 0 else min(20, raw_steps)
        raw_budget = _safe_int(merged.get("budget_chars"), 24000)
        merged["budget_chars"] = 24000 if raw_budget < 0 else min(1_000_000, raw_budget)
        # ``max_import_mb`` 的下界是 1（0 MB 无法导入任何文件，属于配置错误）。
        raw_mb = _safe_int(merged.get("max_import_mb"), 100)
        merged["max_import_mb"] = 100 if raw_mb < 1 else min(1024, raw_mb)
        # 正则缓存容量：纯性能开关，夹取规则与 matcher 保持一致。
        # 这里只做取值归一，真正生效靠 ``save_settings()`` 之后的
        # ``configure_regex_cache()``（装在 main.py 的保存路径上）。
        #
        # 不 ``from .matcher import _clamp_regex_cache_size``：storage 是
        # matcher 的下层（matcher 不依赖 storage，反之亦然），为了一个三行
        # 的夹取函数引入跨层依赖不值得。数值必须与
        # ``core/matcher.py`` 的 ``REGEX_CACHE_*`` 常量保持一致。
        raw_cache = merged.get("regex_cache_size")
        if (
            isinstance(raw_cache, bool)
            or not isinstance(raw_cache, (int, float))
            or (isinstance(raw_cache, float) and not math.isfinite(raw_cache))
        ):
            merged["regex_cache_size"] = 8192
        else:
            parsed_cache = int(raw_cache)
            merged["regex_cache_size"] = (
                8192 if parsed_cache < 512 else min(65536, parsed_cache)
            )
        for key in cls._BOOL_SETTINGS:
            if not isinstance(merged.get(key), bool):
                merged[key] = DEFAULT_SETTINGS[key]
        # 枚举型配置统一先判类型再比集合：非字符串（如数组）放进 set
        # 做成员测试会抛 TypeError，导致整次保存失败。
        name_mode = merged.get("name_prefix_mode")
        if not isinstance(name_mode, str) or name_mode not in {"off", "name", "role", "auto"}:
            merged["name_prefix_mode"] = "auto"
        scope_mode = merged.get("default_scope_mode")
        if not isinstance(scope_mode, str) or scope_mode not in {"global", "selected"}:
            merged["default_scope_mode"] = "global"
        # 延迟扫描策略只接受两个已知值；未知值一律回退到安全模式，
        # 不能因为配置写错就让用户意外进入更宽松的扫描行为。
        delay_policy = merged.get("delay_scan_policy")
        if not isinstance(delay_policy, str) or delay_policy not in {"safe", "st_release"}:
            merged["delay_scan_policy"] = "safe"
        # 来源优先级同样只接受已知枚举：拼错（如 "persona-first"）必须回退默认
        # ``evenly``，否则会静默变成「不认识 → source_rank 恒 0」，用户以为改了。
        # 集合来自 core.matcher 的单一权威定义，不在这里重复写字面量。
        insertion_strategy = merged.get("insertion_strategy")
        if (
            not isinstance(insertion_strategy, str)
            or insertion_strategy not in INSERTION_STRATEGIES
        ):
            merged["insertion_strategy"] = INSERTION_STRATEGY_EVENLY
        # 最少激活（M6）：``0 < depth_max <= scan_depth`` 时补扫会在
        # ``_build_sweep_depths`` 里直接返回空列表，功能静默不生效。
        # 钳到 ``scan_depth + 1`` 保证至少能多扫一条；上限 101 = scan_depth 上限
        # 100（见上面 ``min(100, raw_depth)``）+ 1。
        # 下限 1：用户填 0 表示「用默认上限」，填负数按 0 处理。
        min_activations = merged.get("min_activations")
        merged["min_activations"] = max(0, _safe_int(min_activations, 0))
        raw_depth_max = max(0, _safe_int(merged.get("min_activations_depth_max"), 0))
        if raw_depth_max > 0 and raw_depth_max <= merged["scan_depth"]:
            raw_depth_max = min(merged["scan_depth"] + 1, 101)
        merged["min_activations_depth_max"] = raw_depth_max
        merged["default_scope_umos"] = normalize_scope({
            "mode": "selected", "target_umos": merged.get("default_scope_umos", [])
        })["target_umos"]
        # 向量召回：服务商 ID 只接受字符串（``None`` / 数字会让下游 ``.strip()``
        # 抛 AttributeError）；阈值与上限夹到安全区间，非法值回退默认。
        provider = merged.get("vector_provider_id")
        merged["vector_provider_id"] = (
            provider.strip() if isinstance(provider, str) else ""
        )
        merged["vector_threshold"] = clamp_threshold(merged.get("vector_threshold"))
        # 上限 0 = 不限；负数按 0（不限）处理，与 budget_chars 同口径。
        merged["vector_max_hits"] = max(0, _safe_int(merged.get("vector_max_hits"), 0))
        return merged

    def save_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        # 读与写必须在同一把锁内完成，否则两次并发保存会互相覆盖。
        with self.lock:
            merged = self.get_settings()
            allowed = set(DEFAULT_SETTINGS)
            for key, value in (settings or {}).items():
                if key in allowed:
                    merged[key] = value
            merged = self._normalize_settings(merged)
            self._write_json(self.settings_path, merged)
            # 记住最后一次成功落盘的值：运行期文件被改坏后，``get_settings()``
            # 走损坏分支时退回这份快照，而不是模块默认值。否则用户关掉的引擎
            # 会因为一次手滑编辑被静默重新打开（F-4）。
            self._settings_fallback = copy.deepcopy(merged)
            return merged

    def get_ui_state(self) -> dict[str, Any]:
        """Return the WebUI display state, reading the file once on first use.

        ``ui_state.json`` is intentionally **not** a protected user-data file:
        a corrupt or missing file must degrade to defaults silently, never raise
        ``DamagedFileError`` and never show up in ``damaged_files()``.
        """
        with self.lock:
            if self._ui_state is None:
                raw = self._read_json(
                    self.ui_state_path, {}, expected_type=dict, type_label="对象"
                )
                self._ui_state = normalize_ui_state(raw)
            return copy.deepcopy(self._ui_state)

    def save_ui_state(self, payload: Any) -> tuple[dict[str, Any], bool]:
        """Replace the display state and persist it. Returns ``(state, persisted)``.

        内存是运行时真源，磁盘是尽力而为：写失败只把 ``persisted`` 置 False，
        不抛异常。UI 偏好丢了不影响任何数据操作，为此弹一个错误框、甚至让
        折叠动作失败，都是错误的优先级。

        整份替换（不是部分合并）：前端每次发的都是全量状态，合并语义会让
        “取消折叠”变成不可能。
        """
        if not isinstance(payload, Mapping):
            raise ValueError("请求体必须是 JSON 对象")
        unknown = [str(key) for key in payload if key not in UI_STATE_FIELDS]
        if unknown:
            # 白名单：不做的话客户端可以把它当永久垃圾桶，任意键堆在磁盘上。
            raise ValueError(f"不支持的字段：{', '.join(sorted(unknown))}")
        state = normalize_ui_state(payload)
        with self.lock:
            self._ui_state = copy.deepcopy(state)
            try:
                self._write_json(self.ui_state_path, state)
            except OSError:
                # 磁盘满 / 只读 / 杀软长期占用：保留内存值，下次写入会重试。
                if self.logger is not None:
                    self.logger.debug(
                        "WorldInfo ui_state not persisted (%s)",
                        self._file_key(self.ui_state_path),
                    )
                return state, False
            return state, True

    def default_scope(self) -> dict[str, Any]:
        settings = self.get_settings()
        scope = normalize_scope({
            "mode": settings.get("default_scope_mode", "global"),
            "target_umos": settings.get("default_scope_umos", []),
        })
        # A selected-scope default without any selected sessions would silently
        # make every newly imported book inert. Fall back to global instead.
        # 回退必须重新过 normalize_scope()：手写两键字典会破坏「恒定四键」
        # 不变量，调用方（main.py 的 needs_persona 门控）直接索引
        # persona_mode 时会 KeyError 或静默不生效（P2-5）。
        if scope["mode"] == "selected" and not scope["target_umos"]:
            return normalize_scope({"mode": "global", "target_umos": []})
        return scope

    def list_groups(self) -> list[dict[str, Any]]:
        with self.lock:
            raw = self._read_json(
                self.groups_path, [], expected_type=list, type_label="数组"
            )
        groups: list[dict[str, Any]] = []
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                try:
                    group_id = safe_id(item.get("id"))
                except ValueError:
                    continue
                scope = item.get("scope")
                groups.append({
                    "id": group_id,
                    "name": str(item.get("name") or "未命名分组")[:80],
                    # 单个分组 order 写坏只回退为 0，不该让整份分组列表读不出来
                    "order": _safe_int(item.get("order"), 0),
                    # 判据用 Mapping 而不是 dict：`""` / `null` 都表示整套继承，
                    # 其余映射（含冻结视图）交给 normalize_scope() 归一（P2-6）。
                    "scope": normalize_scope(scope) if isinstance(scope, Mapping) else None,
                })
        groups.sort(key=lambda item: (item["order"], item["name"]))
        return groups

    def _groups_by_id(self) -> dict[str, dict[str, Any]]:
        return {group["id"]: group for group in self.list_groups()}

    def save_group(self, group: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            groups = self.list_groups()
            group_id = safe_id(str(group.get("id") or uuid.uuid4().hex[:12]))
            existing = next((item for item in groups if item["id"] == group_id), None)
            # 传纯空白 ``"   "`` 时必须保留原名：`str(x or y)` 里 `"   "` 是真值，
            # 直接 `.strip()` 后会得到空串并回退到 `"新分组"`，反而把用户
            # 原来的分组名抹了（L-3）。
            raw_candidate = group.get("name")
            if not (isinstance(raw_candidate, str) and raw_candidate.strip()):
                raw_candidate = None
            name = str(
                raw_candidate
                or (existing or {}).get("name")
                or "新分组"
            ).strip()[:80] or "新分组"
            raw_scope = group["scope"] if "scope" in group else (existing or {}).get("scope")
            # ``null`` 与 ``""`` 都表示「继承书本」的既有契约。不能简化成
            # ``raw_scope is not None``：前端虽然只发 ``null``，但手改
            # groups.json 或更早版本遗留数据里出现 ``""`` 时，若流进
            # normalize_scope() 会变成 {mode:"global"}，让分组从「继承」静默
            # 变成「强制全局」，组内所有书本自己的 scope 当场失效。
            #
            # 纯空白串 ``"   "`` 必须走同一条路（0.4.6 审核 P2-1）：它同样是
            # 真值，会绕过 ``== ""`` 的判定落进 validate_scope()，而后者现在
            # 对非 Mapping 抛 ValueError —— 不在这里拦住就会把一次「继承」
            # 变成 400，而用户根本没改过 scope。
            scope = (
                None
                if raw_scope is None
                or (isinstance(raw_scope, str) and not raw_scope.strip())
                else validate_scope(raw_scope)
            )
            # ``"order": null`` / 非数字都会让 int() 抛 TypeError/ValueError，
            # 整个新建分组请求变成 500。标量脏值只回退默认，不升级为错误。
            #
            # 默认值必须取「该分组原本的 order」而不是新建位置：
            # 编辑已有分组时 payload 若带 ``"order": null``（客户端序列化常见），
            # 用算出来的新位置会把原本排第一的分组直接踢到末尾。
            #
            # 新建时用 ``max(order) + 1`` 而不是 ``len(groups)``：删过组之后
            # ``len`` 会小于现有最大 order，新组就会插到中间而不是末尾（低危 4）。
            if existing is not None:
                default_order = existing.get("order", len(groups))
            else:
                default_order = max(
                    (_safe_int(entry.get("order"), 0) for entry in groups), default=-1
                ) + 1
            order = _safe_int(group.get("order", default_order), default_order)
            item = {"id": group_id, "name": name, "order": order, "scope": scope}
            groups = [entry for entry in groups if entry["id"] != group_id] + [item]
            groups.sort(key=lambda entry: (entry["order"], entry["name"]))
            self._write_json(self.groups_path, groups)
            return item

    def delete_group(self, group_id: str) -> bool:
        group_id = safe_id(group_id)
        with self.lock:
            groups = self.list_groups()
            # groups.json 读不出来时 list_groups() 会返回 []，于是下面
            # 「没有变化」的早退会让 API 回 HTTP 200 deleted=false，
            # 用户以为组不存在。这里按损坏处理，与 unregister_target 一致。
            if self._damaged.get(self._damaged_key(self.groups_path)):
                damaged = self._damaged[self._damaged_key(self.groups_path)]
                raise DamagedFileError(damaged["file"], damaged["reason"])
            kept = [item for item in groups if item["id"] != group_id]
            if len(kept) == len(groups):
                return False
            self._write_json(self.groups_path, kept)
            # Deleting a group only dissolves it; member books return to the top
            # level and keep their previous order.
            for path in sorted(self.books_dir.glob("*.json")):
                # 损坏书跳过：_write_json 会拒写，强行处理只会把异常抛给用户。
                # 它的 group_id 会暂时悬空，但 list_books() 不展示已删除的分组，
                # 且 resolve_book_scope() 会回落到书自身范围，功能上无影响。
                book = self._read_book(path)
                if book is None:
                    if self.logger is not None:
                        self.logger.debug(
                            "WorldInfo: skipped rebinding group_id for damaged book %s",
                            self._file_key(path),
                        )
                    continue
                if str(book.get("group_id") or "") == group_id:
                    book["group_id"] = None
                    self._write_json(path, book)
                    self._invalidate_book_caches(path, book["id"])
            return True

    def reorder_groups(self, ordered_ids: list[str]) -> list[dict[str, Any]]:
        with self.lock:
            groups = self.list_groups()
            by_id = {item["id"]: item for item in groups}
            result: list[dict[str, Any]] = []
            for raw_id in ordered_ids:
                try:
                    group_id = safe_id(raw_id)
                except ValueError:
                    continue
                item = by_id.pop(group_id, None)
                if item is None:
                    continue
                # 用 len(result) 而不是 enumerate 的下标：未知/非法 id 被跳过时
                # 下标会出现空洞，序号就不再连续。
                item["order"] = len(result)
                result.append(item)
            # 未出现在 ordered_ids 里的分组接在后面，序号必须连续。
            # 旧写法用 len(result) + offset，而 result 在循环中变长，
            # 于是序号按 2、4、6 递增，留下空洞。
            base = len(result)
            for offset, item in enumerate(sorted(by_id.values(), key=lambda entry: entry["order"])):
                item["order"] = base + offset
                result.append(item)
            self._write_json(self.groups_path, result)
            return result

    def _read_book(self, path: Path) -> dict[str, Any] | None:
        """Read and validate one worldbook; ``None`` means unreadable/damaged.

        这是所有 ``books/*.json`` 读取的唯一入口。结构不合格时整本跳过，
        不做部分容忍：只读进一部分条目，下一次保存就会把丢掉的部分真的从
        磁盘上抹掉。
        """
        # clear_on_success=False：结构校验在本函数里继续做，提前清标记会让
        # 「JSON 能解析但结构不合格」的书每轮读盘都重打一遍 WARNING（P1-5）。
        book = self._read_json(
            path,
            None,
            expected_type=dict,
            type_label="对象",
            clear_on_success=False,
        )
        if not isinstance(book, dict):
            # 四层缓存必须同步清掉：`delete_group` / `_next_book_order` /
            # `reorder_books` 直接调本函数，失败时若不清理，之前读出的旧对象
            # 会继续留在 `_book_cache` / `_structure_cache` 里成为悬空强引用
            # （L-2）。
            self._invalidate_book_caches(path)
            return None

        def invalid(reason: str) -> None:
            self._mark_damaged(path, reason)
            self._invalidate_book_caches(path)
            return None

        try:
            canonical_id = safe_id(path.stem)
        except ValueError:
            return invalid("文件名只能包含字母、数字、下划线或连字符（最长 80 字符）")

        entries = book.get("entries")
        if entries is None:
            entries = []
        elif not isinstance(entries, list):
            return invalid("entries 必须是数组")

        for index, item in enumerate(entries):
            if not isinstance(item, dict):
                return invalid(f"entries[{index}] 必须是对象")
            if "data" in item and not isinstance(item["data"], dict):
                return invalid(f"entries[{index}].data 必须是对象")

        # 以文件名为权威 ID：用户手动重命名文件后，内容仍然可读、可导出，
        # 下次保存自然把 id 写回一致，不需要用户去改 JSON。
        raw_id = book.get("id")
        if raw_id != canonical_id:
            notice_key = (self._file_key(path), repr(raw_id))
            if notice_key not in self._id_mismatch_logged:
                self._id_mismatch_logged.add(notice_key)
                if self.logger is not None:
                    self.logger.warning(
                        "WorldInfo book id %r does not match filename %s; using %r in memory",
                        raw_id, self._file_key(path), canonical_id,
                    )
        book["id"] = canonical_id
        book["entries"] = entries

        raw_name = book.get("name")
        if isinstance(raw_name, str) and raw_name.strip():
            book["name"] = raw_name
        elif raw_name is not None and str(raw_name).strip():
            book["name"] = str(raw_name)
        else:
            book["name"] = canonical_id

        book["order"] = _safe_int(book.get("order"), 0)
        # 全部结构校验都过了才清损坏标记：用户手工修好文件后这里自愈，
        # 而结构仍然不合格的书会保留标记，WARNING 只打一次（P1-5）。
        self._clear_damaged(path)
        return book

    def _next_book_order(self, group_id: str | None) -> int:
        """Return the next free ``order`` inside ``group_id``.

        **优先复用 ``_meta_cache``（0.4.7 审核 P2-5）**：旧写法对 ``books/*.json``
        逐本 ``_read_book()``，即每次新建 / 复制 / 导入 / 移动一本都要在
        ``self.lock`` 内重新 ``json.load`` 解析**整个书库** —— 而它只需要
        ``group_id`` 与 ``order`` 两个字段，这两个字段 ``list_books()`` 早已
        算好并缓存。

        校验口径与 ``list_books()`` 完全一致（``(st_mtime_ns, st_size)`` 三元组，
        元数据在 ``cached[2]``）：写成二元组或读错下标会让缓存**永不命中**，
        等于零收益 —— 而零收益正是本项要解决的问题。

        未命中时回退 ``_read_book()``，且**不往缓存里塞半成品**：``_meta_cache``
        的 value 是 ``list_books()`` 要直接用的完整 base 字典（含 ``entry_count``
        等），塞一个只有两个键的 dict 会让 list_books 抛 KeyError。
        """
        highest = -1
        for path in self.books_dir.glob("*.json"):
            try:
                stat = path.stat()
            except OSError:
                continue
            cached = self._meta_cache.get(self._cache_path_key(path))
            if (
                cached is not None
                and cached[0] == stat.st_mtime_ns
                and cached[1] == stat.st_size
            ):
                meta = cached[2]
                book_group = str(meta.get("group_id") or "") or None
                book_order = _safe_int(meta.get("order"), 0)
            else:
                book = self._read_book(path)
                if book is None:
                    continue
                book_group = str(book.get("group_id") or "") or None
                book_order = book["order"]
            if book_group != group_id:
                continue
            highest = max(highest, book_order)
        return highest + 1

    def reorder_books(self, ordered_ids: list[str]) -> int:
        """Persist the display order of books (across the given id list).

        **按 id 逐本读取，不再全库 glob（0.4.6 审核 P2-3）**：旧写法在
        ``with self.lock:`` 里遍历 ``books_dir.glob("*.json")`` 并把**全部**
        书读进一个 ``by_id`` 字典，而后面只用到 ``deduped`` 里的那几本 ——
        拖拽 2 本书也要在持锁期间解析整个书库（20 本 10~50 MB 的书就是几百 MB），
        既抬高内存峰值，也拉长持锁时间阻塞并发 LLM Hook。

        定位口径与 ``get_book()`` / ``delete_book()`` / ``set_book_scope()``
        一致（``f"{safe_id(book_id)}.json"``）。

        这里**不再校验文件内容里的 ``id``**（0.4.7 审核 P2-1）：
        ``_read_book()`` 已经把 ``book["id"] = safe_id(path.stem)`` 无条件覆写，
        而本函数的 ``book_id`` 同样来自 ``safe_id(raw_id)`` + 同一个文件名 ——
        两边恒相等，那个校验分支是**永不执行的死代码**。而且它里面的
        ``self.logger.debug(...)`` 没判 ``None``（``WorldInfoStore.__init__``
        默认 ``logger=None``），一旦分支可达就会 ``AttributeError``。

        统一维持 ``_read_book()`` 的单一契约：**文件名 stem 为权威 ID**，
        失配时它自己打一次 warning，下次保存即自愈。在这里维护第二套判据
        只会让两处口径分叉。
        """
        deduped = list(dict.fromkeys(str(book_id) for book_id in (ordered_ids or [])))
        changed = 0
        with self.lock:
            next_order = 0
            for raw_id in deduped:
                try:
                    book_id = safe_id(raw_id)
                except ValueError:
                    continue
                path = self.books_dir / f"{book_id}.json"
                if not path.exists():
                    continue
                book = self._read_book(path)
                if book is None:
                    continue
                if book["order"] != next_order:
                    book["order"] = next_order
                    self._write_json(path, book)
                    self._invalidate_book_caches(path, book_id)
                    changed += 1
                next_order += 1
        return changed

    def move_books(self, book_ids: list[str], group_id: str | None) -> int:
        target = safe_id(group_id) if group_id else None
        # 去重：同一本书传两遍会白写两次盘、白清四层缓存，返回的 moved 也
        # 比实际移动的书数大（L-2）。保持首次出现的顺序，方便调用方对照。
        ordered_ids = list(dict.fromkeys(str(bid) for bid in (book_ids or [])))
        book_ids = ordered_ids
        moved = 0
        with self.lock:
            # 分组存在性校验必须在锁内：留在锁外时，并发的 delete_group 可以
            # 在「校验通过」与「进锁写入」之间把分组删掉，于是书的 group_id
            # 指向一个已经不存在的分组，形成孤儿引用。
            if target and target not in self._groups_by_id():
                # groups.json 读不出来时 _groups_by_id() 返回空表，看起来就像
                # 「分组不存在」。必须按损坏处理（409），否则用户会以为自己的
                # 分组被删了，而真正的问题是一份坏 JSON（R2-10）。
                damaged = self._damaged.get(self._damaged_key(self.groups_path))
                if damaged is not None:
                    raise DamagedFileError(damaged["file"], damaged["reason"])
                raise ValueError("分组不存在")
            next_order = self._next_book_order(target)
            for raw_id in book_ids:
                try:
                    book = self.get_book(str(raw_id))
                except ValueError:
                    continue
                if not book:
                    continue
                book["group_id"] = target
                book["order"] = next_order
                next_order += 1
                # get_book() 返回的已是私有副本，不必再深拷贝一次整本书。
                self.save_book(book, owned=True)
                moved += 1
        return moved

    def list_books(self) -> list[dict[str, Any]]:
        result = []
        settings = self.get_settings()
        respect_position_order = bool(settings.get("respect_position_order", False))
        with self.lock:
            groups = self._groups_by_id()
            groups_damaged = self._damaged_key(self.groups_path) in self._damaged
            paths = sorted(self.books_dir.glob("*.json"), key=lambda p: p.name.lower())
            alive = set()
            for path in paths:
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    # 外面把文件删了：四层缓存都得清，否则 _structure_cache /
                    # _normalized_cache 会一直持有已不存在的书（R2-8）。
                    self._invalidate_book_caches(path)
                    self._clear_damaged(path)
                    continue
                except OSError as exc:
                    # 权限 / 设备错误也要登记：只 continue 会让这本书从书单里
                    # 静默消失，damaged_files() 又为空，用户完全查不到线索（P2-12）。
                    self._invalidate_book_caches(path)
                    self._mark_damaged(
                        path, f"读取失败：{exc.strerror or type(exc).__name__}"
                    )
                    continue
                key = self._cache_path_key(path)
                alive.add(key)
                cached = self._meta_cache.get(key)
                if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
                    base = cached[2]
                else:
                    book = self._read_book(path)
                    if book is None:
                        # 损坏书不进缓存，也不出现在书单里；警告条单独提示。
                        # 必须清全部四层：只清 _meta_cache/_book_cache 时，
                        # 旧 _normalized_cache 会继续强引用这本书（R2-8）。
                        self._invalidate_book_caches(path)
                        continue
                    entries = book.get("entries") or []
                    enabled_count = sum(
                        1 for item in entries
                        if not entry_disabled(item.get("data") or {})
                    )
                    # 酒馆专用字段只做界面提示，绝不写回书籍文件。
                    # 同时缓存「position 排序开启 / 关闭」两种计数，避免开关变化时失效整本缓存。
                    #
                    # 判定基准必须用 respect_position_order=False 取超集（包含 position）：
                    # 写成 True 会把 position 从信号集合里摘掉，于是下面
                    # 「只剩 position 的条目」会被 if not signals_all 直接跳过，
                    # 两种计数永远相等，位置排序关闭时纯 position 条目全部漏统计。
                    count_position_noop = 0    # position 不生效（排序关闭）时的酒馆专用条目数
                    count_position_effective = 0  # position 生效（排序开启）时的酒馆专用条目数
                    # 书级格式必须透传：V2 里没有 keys 的常驻条目单看自身认不出形态，
                    # 会被当成 ST 条目、默认位置算成 0（before），于是「position 不生效」
                    # 的假阳性计数虚高（P2-2）。
                    is_character_book = is_v2_book(book)
                    for item in entries:
                        if not isinstance(item.get("data"), dict):
                            continue
                        signals_all = tavern_only_signals(
                            item["data"],
                            respect_position_order=False,
                            character_book=is_character_book,
                        )
                        if not signals_all:
                            continue
                        count_position_noop += 1
                        # 只剩 position 一条信号时，position 生效就没有酒馆专用字段了
                        if len(signals_all) > 1 or "position" not in signals_all:
                            count_position_effective += 1
                    base = {
                        "id": book["id"],
                        "name": book["name"],
                        "filename": book.get("filename", ""),
                        "format": book.get("format", "unknown"),
                        "entry_count": len(entries),
                        "enabled_count": enabled_count,
                        "tavern_only_count": count_position_effective,
                        "tavern_only_count_with_position": count_position_noop,
                        "enabled": bool(book.get("enabled", True)),
                        "book_scope": normalize_scope(book.get("scope")),
                        "group_id": str(book.get("group_id") or "") or None,
                        "order": book["order"],
                        "updated_at": book.get("updated_at", ""),
                    }
                    # 必须写回缓存：漏掉这行不会改变任何功能输出，但每轮 Hook 调
                    # list_books() 都会全盘重读解析所有世界书 JSON 并重算
                    # tavern_only_signals()，把 0.4.1 压下来的热缓存延迟重新打回
                    # 冷启动水平（实测 _meta_cache 恒为空）。
                    self._meta_cache[key] = (stat.st_mtime_ns, stat.st_size, base)
                raw_group_id = base["group_id"]
                group_id = raw_group_id
                # 分组被删掉时，组内每本书的 group_id 都会被清空 —— 但如果那本书
                # 当时正损坏、连带清理跳过了它，文件里会留下一个悬空的 group_id。
                # 这里做展示层纠正：分组已经不存在就不显示它，避免界面挂着一个
                # 「幽灵分组」。（不改写文件，功能上 resolve_book_scope 本就会回落。）
                if group_id and group_id not in groups:
                    group_id = None
                if groups_damaged and raw_group_id:
                    # groups.json 损坏时无法确认分组是否设有限域：用数据本身保证 fail-closed
                    # （mode="selected" + 空列表永不匹配任何会话），不依赖展示字段 scope_source 特判（P1-1）。
                    scope = {
                        "mode": "selected",
                        "target_umos": [],
                        "persona_mode": PERSONA_MODE_ALL,
                        "persona_ids": [],
                    }
                    source = "group_damaged"
                else:
                    probe = {"group_id": group_id, "scope": base["book_scope"]}
                    scope, source = resolve_book_scope(probe, groups)
                group = groups.get(group_id) or {}
                base_label = (
                    "分组文件损坏（已停用）"
                    if source == "group_damaged"
                    else ("全局" if scope["mode"] == "global" else f"指定会话 · {len(scope['target_umos'])}")
                )
                result.append({
                    **base,
                    # 嵌套的 scope / book_scope 必须深拷贝：`{**base}` 只是浅拷贝，
                    # 前端 `item.book_scope.target_umos.push(...)` 会直接改到
                    # `_meta_cache` 里的那一份，下次读到的就是被污染的缓存（R2-7）。
                    "book_scope": copy.deepcopy(base["book_scope"]),
                    "scope": copy.deepcopy(scope),
                    # 必须用纠正后的值覆盖：前端用 `b.group_id === g.id` 找组、
                    # `!b.group_id` 判断顶层，悬空 id 会让这本书两边都不匹配，
                    # 直接从书库里消失。
                    "group_id": group_id,
                    # 位置排序开启 → position 真的生效，不计入「酒馆专用」；
                    # 关闭 → position 也不生效，用包含 position 的计数。
                    "tavern_only_count": (
                        base["tavern_only_count"]
                        if respect_position_order
                        else base["tavern_only_count_with_position"]
                    ),
                    "scope_source": source,
                    "scope_label": base_label,
                    "group_name": group.get("name", ""),
                })
            for stale in [key for key in self._meta_cache if key not in alive]:
                self._meta_cache.pop(stale, None)
            # 外部删除的 books/*.json：另外三层缓存也要一起清，否则
            # _book_cache / _structure_cache / _normalized_cache 会永久
            # 强引用已删除的整本书（P2-8）。
            stale_paths = [Path(key) for key in self._book_cache if key not in alive]
            for stale_path in stale_paths:
                self._invalidate_book_caches(stale_path)
            # 外部删除的 books/*.json：旧损坏记录也要一并清掉，否则警告条会永久停留
            alive_keys = {self._damaged_key(path) for path in paths}
            for stale in [
                key for key in self._damaged
                if key.startswith("books" + os.sep) and key not in alive_keys
            ]:
                self._damaged.pop(stale, None)
        return result

    def _book_entry(self, path: Path) -> dict[str, Any] | None:
        """Return the cached book object for a path, refreshing on file change."""
        try:
            stat = path.stat()
        except FileNotFoundError:
            self._invalidate_book_caches(path)
            self._clear_damaged(path)
            return None
        except OSError as exc:
            self._invalidate_book_caches(path)
            self._mark_damaged(path, f"读取失败：{exc.strerror or type(exc).__name__}")
            return None
        key = self._cache_path_key(path)
        cached = self._book_cache.get(key)
        if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
            return cached[2]
        book = self._read_book(path)
        if book is None:
            self._invalidate_book_caches(path)
            return None
        book["scope"] = normalize_scope(book.get("scope"))
        self._book_cache[key] = (stat.st_mtime_ns, stat.st_size, book)
        # 外部改写后重新读出了**新对象**，旧对象必须从另外两层缓存里摘掉：
        # _structure_cache / _normalized_cache 都以「书对象身份」为键，不摘
        # 就会永久强引用旧对象（P2-9）。旧对象的 id() 可能被新对象复用，
        # 所以不能指望身份比较自动失效。
        self._structure_cache.pop(self._book_cache_key(book["id"]), None)
        self._normalized_cache.pop(self._book_cache_key(book["id"]), None)
        return book

    def get_book_view(self, book_id: str) -> dict[str, Any] | None:
        """Return a cached book for read-only runtime use.

        The returned mapping is shared with the cache; callers must not mutate
        it. Use :meth:`get_book` when the result will be edited and saved.
        """
        book_id = safe_id(book_id)
        with self.lock:
            return self._book_entry(self.books_dir / f"{book_id}.json")

    def get_book(self, book_id: str) -> dict[str, Any] | None:
        book = self.get_book_view(book_id)
        return copy.deepcopy(book) if book is not None else None

    def get_normalized_book(self, book: dict[str, Any]) -> NormalizedBookCache | None:
        """返回与该 ``book`` 对象身份绑定的全层只读规范化缓存（OPT-3 方案 3B）。

        首次调用会为整本书构建窗口（每本 ≈ 7 ms / 3,000 条），之后零开销。
        构建在锁外完成，避免长时间持有 ``self.lock`` 阻塞 WebUI 等其它线程；
        **但本方法本身是同步的**，在事件循环上调用时仍是同步阻塞。

        身份绑定保证了正确性：``save_book()`` 等写路径会失效 ``_book_cache``，
        于是下一轮 ``get_book_view()`` 产出的是全新对象，与这里缓存的旧对象
        ``is`` 不相等，绝不会命中过期快照。
        """
        book_id = str(book.get("id") or "")
        if not book_id:
            return None
        with self.lock:
            cached = self._normalized_cache.get(self._book_cache_key(book_id))
            if cached is not None and cached[0] is book:
                return cached[1]

        records: list[FrozenEntryRecord] = []
        has_timed = False
        # 把书籍格式传给 normalize_entry：V2 书里没 `keys` 的条目（典型是常驻
        # 条目）光看自身认不出形态，默认位置会错落成 ST 的 0 而不是 1（R2-11）。
        is_character_book = is_v2_book(book)
        for item in book.get("entries") or []:
            if not isinstance(item, dict):
                continue
            raw_data = item.get("data")
            frozen = normalize_entry_frozen(
                raw_data if isinstance(raw_data, dict) else {},
                character_book=is_character_book,
            )
            delay = safe_nonneg_int(frozen.get("delay"))
            cooldown = safe_nonneg_int(frozen.get("cooldown"))
            sticky = safe_nonneg_int(frozen.get("sticky"))
            disabled = entry_disabled(frozen)
            # 已禁用的条目永远不会走定时分支（``apply_timed_effects()`` 第一条
            # 就 continue），所以不能让它把整本书标记成「有定时条目」——否则
            # BUG-10 的单调时钟会为它无条件每轮写盘，却永远不产生任何效果。
            if not disabled and (delay > 0 or cooldown > 0 or sticky > 0):
                has_timed = True
            records.append(
                FrozenEntryRecord(
                    uid=_uid_str(item.get("uid")),
                    data=frozen,
                    delay=delay,
                    cooldown=cooldown,
                    sticky=sticky,
                    disabled=disabled,
                )
            )
        built = NormalizedBookCache(records=tuple(records), has_timed_effects=has_timed)

        with self.lock:
            existing = self._normalized_cache.get(self._book_cache_key(book_id))
            if existing is not None and existing[0] is book:
                return existing[1]
            # 锁外构建期间这本书可能已被删除 / 覆盖：只有它仍是 _book_cache
            # 里的当前对象时才回写，否则会永久强引用一本已删的书（P1-8）。
            cached = self._book_cache.get(self._cache_path_key(self.books_dir / f"{book_id}.json"))
            if cached is not None and cached[2] is book:
                self._normalized_cache[self._book_cache_key(book_id)] = (book, built)
            else:
                # 只有「缓存里那份已经失效」时才驱逐。匹配测试会给禁用书造
                # 只读壳 ``{**book_view, "enabled": True}``，它的身份与缓存
                # 对象不同，但缓存本身**仍然有效** —— 无条件 pop 会把线上
                # Hook 正在用的热缓存打掉，下一轮又要重建整本书（R1-6）。
                if cached is None or existing is None or existing[0] is not cached[2]:
                    self._normalized_cache.pop(self._book_cache_key(book_id), None)
        return built

    # ------------------------------------------------------------------
    # Pagination support
    # ------------------------------------------------------------------

    @staticmethod
    def _entry_order_key(item: dict[str, Any], *, character_book: bool) -> str:
        """Structural parts of one entry used by the revision hash.

        Character Book V2 stores its sort key in ``insertion_order`` and may put
        the position inside ``extensions``, so reading only ``order`` /
        ``position`` would make the revision blind to real V2 edits. The
        precedence mirrors :func:`core.positions.entry_position` — extension
        position wins over the top-level string.

        ``character_book`` 是**必填的关键字参数**，故意不给默认值：V2 里没有
        ``keys`` 的常驻条目单看自身猜不出形态，猜错就会让它的
        ``extensions.position`` 修改被 revision 盲视（P1-6）。旧版本允许省略
        并回退到「单条猜测」，于是新写的调用点很容易静悄悄退回错误分支——
        现在漏传会立刻抛 ``TypeError``，在测试阶段就暴露。

        **判据走 :func:`core.parser.entry_uses_v2_vocabulary`**（0.4.8 审核
        P2-2）。旧写法只看 ``if character_book:``，于是「ST 书 + V2 形态条目」
        改了 ``insertion_order`` / ``extensions.position`` 后 revision **完全
        不变**，另一个正在翻页的客户端收不到 409，它的「顺序 / 位置」列会
        一直显示陈旧值。

        注意伤害范围：分页页边界由 ``sorted_entry_indices()`` 按 ``ui_order``
        与条目数决定，与 ``order`` / ``position`` 无关，所以**不会丢条目或
        串页**；与 P2-1 同类，都是「显示陈旧」而非分页错误。
        """
        data = item.get("data")
        if not isinstance(data, dict):
            data = {}
        if entry_uses_v2_vocabulary(data, character_book):
            # 与 ``parser.normalize_entry()`` 同一口径、同一优先级。
            #
            # order：顶层 ``order`` 优先，``insertion_order`` 只是它的 V2 拼写。
            # 反过来读（旧写法）会让「同时带两个字段且不等」的混合条目在用户改完
            # ``order`` 之后 revision 原地不动 —— 另一个正在翻页的客户端收不到
            # 409，它的「顺序」列一直显示陈旧值。
            # 判定用 ``in`` 而非 ``is None``：那边是「键存在就保留」，显式写 null
            # 也算占位，两边必须同义。
            extensions = data.get("extensions")
            ext_dict = extensions if isinstance(extensions, dict) else {}
            if "order" in data:
                order = data["order"]
            elif "insertion_order" in data:
                order = data["insertion_order"]
            else:
                order = ext_dict.get("insertion_order")
            # position：只有能表达成数字的 ``extensions.position`` 才是权威值。
            # 旧的 ``"position" in extensions`` 会让 ``{"position": null}`` 遮住
            # 顶层变更，revision 因此察觉不到顶层 ``before_char → after_char``
            # 的修改，续页也就不会回 409（P2-11）。
            if numeric_position(ext_dict.get("position")) is not None:
                position = ext_dict.get("position")
            else:
                position = data.get("position")
        else:
            order = data.get("order")
            position = data.get("position")
        return f"{item.get('uid')}\x1f{order!r}\x1f{position!r}"

    def structure_revision(self, book: dict[str, Any]) -> str:
        """Revision covering only what can change pagination results.

        ``disable`` / ``constant`` edits deliberately do not affect the value so
        that toggling an entry never invalidates an in-flight page walk. Changes
        to the entry set, to ``order`` / ``position``, or to ``ui_order`` do.
        """
        entries = book.get("entries") or []
        digest = hashlib.sha1()
        digest.update(str(len(entries)).encode("utf-8"))
        is_character_book = is_v2_book(book)
        for item in entries:
            if isinstance(item, dict):
                digest.update(b"\x1e")
                digest.update(
                    self._entry_order_key(
                        item, character_book=is_character_book
                    ).encode("utf-8")
                )
        digest.update(b"\x1d")
        ui_order = book.get("ui_order")
        if isinstance(ui_order, list):
            # 分隔符必须与条目哈希一致用 \x1f：`,` 能让 ["1,2", "3"] 与
            # ["1", "2,3"] 拼出同一个串，两次不同的顺序会算出同一 revision（低危 7）。
            digest.update("\x1f".join(str(value) for value in ui_order).encode("utf-8"))
        return digest.hexdigest()[:16]

    def sorted_entry_indices(self, book: dict[str, Any]) -> list[int]:
        """Entry indices in display order, matching the legacy UI sort exactly.

        The browser used to sort ``ui_order`` ranks on the client. That logic is
        reproduced here so paging can slice a single, stable ordering: entries
        present in ``ui_order`` come first in that order, everything else keeps
        its original array position (V8's stable ``Array#sort`` behaviour).
        """
        entries = book.get("entries") or []
        ui_order = book.get("ui_order")
        if not isinstance(ui_order, list) or not ui_order:
            return list(range(len(entries)))
        rank: dict[str, int] = {}
        for index, value in enumerate(ui_order):
            uid = _uid_str(value)
            if uid and uid not in rank:
                rank[uid] = index
        missing = len(ui_order) + 1
        keyed = []
        for index, item in enumerate(entries):
            # 必须走 _uid_str：`str(None)` 会得到字面量 "None"，与 ui_order 里
            # 用 _uid_str 归一后的 "" 对不上，排序会错位（S-2）。
            uid = _uid_str(item.get("uid")) if isinstance(item, dict) else ""
            keyed.append((rank.get(uid, missing), index))
        keyed.sort()
        return [index for _rank, index in keyed]

    def _structure_state(self, book: dict[str, Any]) -> tuple[str, list[int]]:
        """Return ``(revision, sorted_indices)``, cached per cached book object.

        The cache holds a strong reference to the book so an ``id()`` value can
        never be recycled by a different object, and it is dropped whenever the
        book is saved or deleted. Recomputing only happens when the underlying
        file changed, which also means no stale ordering can survive an edit.
        """
        book_id = str(book.get("id") or "")
        cached = self._structure_cache.get(self._book_cache_key(book_id))
        if cached and cached[0] is book:
            return cached[1], cached[2]
        revision = self.structure_revision(book)
        indices = self.sorted_entry_indices(book)
        if book_id:
            self._structure_cache[self._book_cache_key(book_id)] = (book, revision, indices)
        return revision, indices

    def get_book_page(
        self,
        book_id: str,
        *,
        offset: int = 0,
        limit: int | None = None,
        expected_revision: str | None = None,
    ) -> dict[str, Any] | None:
        """Read one page of a worldbook without copying the whole document.

        ``book`` in the result is the shared cache object restricted to metadata
        keys only — the ``entries`` and ``source_document`` members are never
        copied or handed out. Only the requested page is deep-copied.
        """
        book_id = safe_id(book_id)
        with self.lock:
            book = self._book_entry(self.books_dir / f"{book_id}.json")
            if book is None:
                return None
            revision, indices = self._structure_state(book)
            if expected_revision and str(expected_revision) != revision:
                return {"conflict": True, "revision": revision}
            total = len(indices)
            # 分页参数来自 query string 或直接调用方，脏值（'bad' / inf）会让
            # ``int()`` 抛 ValueError / OverflowError（P2-11）。
            start = max(0, _safe_int(offset, 0))
            if limit is None:
                end = total
            else:
                end = start + max(0, _safe_int(limit, 0))
            selected = indices[start:end]
            entries = book.get("entries") or []
            page: list[dict[str, Any]] = []
            for index in selected:
                if 0 <= index < len(entries):
                    # The only deepcopy on this path: one page, not the document.
                    page.append(copy.deepcopy(entries[index]))
            return {
                "conflict": False,
                # 只交出元数据副本，不交出 _book_cache 里的共享对象：
                # 否则调用方一旦原地改字段，缓存里的书就被悄悄改掉了（F-5）。
                # entries / source_document 尤其不能外泄 —— 前者是本函数刻意
                # 分页的对象，后者可能有几 MB。
                #
                # 且必须是 deepcopy 而不是 `{k: v}`：`scope` / `ui_order` 这类
                # 嵌套值是引用，`page["book"]["scope"]["target_umos"].append(...)`
                # 会直接改到缓存（R2-7）。元数据都很小，深拷贝代价可忽略。
                "book": {
                    key: copy.deepcopy(value)
                    for key, value in book.items()
                    if key not in ("entries", "source_document")
                },
                "revision": revision,
                "offset": start,
                "limit": None if limit is None else max(0, _safe_int(limit, 0)),
                "total": total,
                "entries": page,
            }

    def clear_entries_state(self, book_id: str, uids: Any) -> int:
        """Remove session-state keys for several entries in a single pass.

        Each session file is read at most once and only rewritten when something
        actually changed, so cleaning 50 entries costs one directory walk instead
        of 50.
        """
        wanted = {_uid_str(uid) for uid in (uids or []) if _uid_str(uid)}
        if not wanted:
            return 0
        prefixes = {f"{book_id}:{uid}": uid for uid in wanted}
        cleared = 0
        with self.lock:
            for path in self.sessions_dir.glob("*.json"):
                try:
                    state = self._read_json(path, {})
                except (ValueError, OSError):
                    # A damaged session file must never block cleanup for the rest.
                    continue
                if not isinstance(state, dict):
                    continue
                entries = state.get("entries")
                if not isinstance(entries, dict):
                    continue
                # 按 prefixes 遍历而不是按 entries 遍历：一个会话文件里可能有
                # 上千条状态，而待清理的 uid 通常只有个位数，O(M) 远优于 O(N)。
                stale = [key for key in prefixes if key in entries]
                if not stale:
                    continue
                for key in stale:
                    entries.pop(key, None)
                    cleared += 1
                self._write_json(path, state, compact=True)
        return cleared

    def save_book(self, book: dict[str, Any], *, owned: bool = False) -> dict[str, Any]:
        """Persist a book.

        ``owned=True`` tells the store the caller already holds a private copy
        (typically from :meth:`get_book`) and no longer needs it, so the
        defensive deepcopy can be skipped. That copy costs ~120 ms on a 2000
        entry book, which matters for single-entry saves.
        """
        with self.lock:
            book = book if owned else copy.deepcopy(book)
            book_id = safe_id(book.get("id") or uuid.uuid4().hex[:16])
            book["id"] = book_id
            # 先 strip 再判空：`"   "` 是**真值**，直接 `or` 会原样落盘，
            # 下次 `_read_book()` 判空后替换成随机的 16 位 hex id，用户会
            # 看到一本书的名字莫名其妙变成一串乱码（P2-7）。
            raw_name = str(book.get("name") or "").strip()
            book["name"] = (raw_name or "未命名世界书")[:BOOK_NAME_MAX_LEN]
            book["enabled"] = bool(book.get("enabled", True))
            book["scope"] = normalize_scope(book.get("scope"))
            raw_group = str(book.get("group_id") or "") or None
            if raw_group:
                try:
                    raw_group = safe_id(raw_group)
                except ValueError:
                    raw_group = None
            book["group_id"] = raw_group
            # 视图顺序只用于 UI 排序，不进入导出，也不影响触发优先级
            raw_ui_order = book.get("ui_order")
            if isinstance(raw_ui_order, list):
                cleaned: list[str] = []
                seen: set[str] = set()
                for value in raw_ui_order:
                    uid = _uid_str(value)
                    if uid and uid not in seen:
                        seen.add(uid)
                        cleaned.append(uid)
                book["ui_order"] = cleaned
            else:
                book.pop("ui_order", None)
            # ``Infinity`` 会让 ``int()`` 抛 ``OverflowError``（F-2）—— 而书的
            # ``order`` 完全来自用户导入的 JSON，因此不能假设它是有限整数。
            book["order"] = _safe_int(book.get("order", 0), 0)
            book["schema_version"] = 2
            book["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            path = self.books_dir / f"{book_id}.json"
            # 冷启动与外部修改保护：若未读过这本书，或命中缓存但磁盘文件已被外部改坏
            # （mtime/size 变化），先读一遍触发损坏检测，避免 _write_json 直接覆掉坏文件（P2-2）。
            if path.exists() and self._damaged_key(path) not in self._damaged:
                cached = self._book_cache.get(self._cache_path_key(path))
                need_probe = cached is None
                if not need_probe:
                    try:
                        st = path.stat()
                        need_probe = (st.st_mtime_ns, st.st_size) != cached[:2]
                    except OSError:
                        need_probe = True
                if need_probe:
                    self._read_book(path)
            self._write_json(path, book)
            self._invalidate_book_caches(path, book_id)
            # 只清**孤立**向量（UID 已不在书里的那些），不整本作废：
            # 改一条标题就丢弃整本 4096 维向量（1000 条要重算 60~120 秒）
            # 是不可接受的。内容变了的条目会在下次构建时按 hash 增量更新。
            self._prune_stale_vectors(book_id, book)
            return book

    def _prune_stale_vectors(self, book_id: str, book: dict[str, Any]) -> None:
        """删掉向量缓存里 UID 已不存在的记录（M4 / M9-4）。

        任何异常都吞掉：向量缓存是派生数据，清理失败最多留几个孤儿条目，
        绝不能让「保存世界书」因为向量清理出错而失败。

        ⚠️ 有效键必须走 :func:`core.parser.assign_vector_keys`（0.6.2）。
        传裸 UID 会有两个方向的反向伤害：

        * 同书有重复 UID 时，缓存里第二个键是 ``7#2``，裸 UID 集合里只有
          ``7`` —— 每次保存都会把 ``7#2`` 当成孤儿删掉，白算一次 embedding；
        * 反过来，若缓存里残留了 ``7`` 而书里已重排，裸 UID 会让它留下。
        """
        try:
            # 必须走 `_uid_str`（None → ""），不能用带默认值参数的
            # ``item.get("uid", ...)``：**键存在但值为 null 时不走 default**，
            # `str(None)` 得到字面量 "None" 并混进 valid，等于宣称「有个 UID
            # 叫 None」——不仅让缓存里的假 "None" 记录永远清不掉，还会让真实
            # 名为 "None" 的条目与它混为一谈。
            #
            # 反过来，**不要**在这里额外 `discard("None")`：`_uid_str` 已经不产生
            # 它了，所以书里没有该 UID 时它天然不在 valid 里 —— 缓存中的历史
            # "None" 记录会被正常清除；而若用户真有条目 UID 就是 "None"，
            # 它应当被保留。
            #
            # ``assign_vector_keys`` 内部同样先判 None 再转串，且会为重复 UID
            # 追加 ``#2`` / ``#3``，与建索引 / 召回两侧完全同口径。
            valid = {
                key for key in assign_vector_keys(book.get("entries")) if key
            }
            removed = self.vector_store.prune_stale_entries(book_id, valid)
            if removed and self.logger:
                self.logger.debug(
                    "WorldInfo: pruned %d stale vectors for book %s", removed, book_id
                )
        except Exception:
            if self.logger:
                self.logger.debug(
                    "WorldInfo: vector prune skipped for book %s", book_id, exc_info=True
                )

    def add_book(self, book: dict[str, Any], *, owned: bool = False) -> dict[str, Any]:
        """Persist a brand-new book with a fresh id and order.

        ``owned=True`` 告诉 store「调用方已经交出一份可以随便改的私有对象」，
        于是省掉这里的全量 deepcopy —— 与 :meth:`save_book` 的 ``owned`` 同一约定。
        导入 / 新建 / 复制三条路径的入参分别是解析结果、新建构造结果、
        ``get_book()`` 的返回值，全部是私有对象，可以安全标记（0.4.6 审核 P2-4）。
        """
        book = book if owned else copy.deepcopy(book)
        book["id"] = uuid.uuid4().hex[:16]
        # 「算下一个 order」与「落盘」必须在同一临界区：否则两个并发新建会拿到
        # 相同的 order，书库排序就会打结。
        with self.lock:
            book.setdefault("scope", self.default_scope())
            if "order" not in book:
                book["order"] = self._next_book_order(str(book.get("group_id") or "") or None)
            return self.save_book(book, owned=True)

    def set_book_scope(self, book_id: str, scope: dict[str, Any]) -> dict[str, Any] | None:
        # 读-改-写整体加锁，避免与并发的条目保存互相覆盖。
        with self.lock:
            book = self.get_book(book_id)
            if not book:
                return None
            book["scope"] = validate_scope(scope)
            return self.save_book(book, owned=True)

    def delete_book(self, book_id: str) -> bool:
        book_id = safe_id(book_id)
        with self.lock:
            path = self.books_dir / f"{book_id}.json"
            if not path.exists():
                # 文件已被外部删掉：缓存与 _damaged 里的残留也必须清。
                # 直接 return False 会把整本书永久留在 _book_cache 里（P2-10）。
                self._invalidate_book_caches(path, book_id)
                self._clear_damaged(path)
                self.vector_store.prune_book(book_id)
                return False
            path.unlink()
            self._invalidate_book_caches(path, book_id)
            # 显式删除后损坏记录一并清除（这是作者主动操作，不是自动修复）
            self._clear_damaged(path)
            # 向量缓存必须同步清理：书删了但向量还在，同名重建会读到过期数据
            # （M4 / M9-4）。清理失败不影响删书结果，只是留一份孤儿文件。
            self.vector_store.prune_book(book_id)
            return True

    # ------------------------------------------------------------------
    # Session registry (targets.json)
    #
    # 每轮 LLM Hook 都会调用 register_target()，因此这里既不能每轮 fsync，
    # 也不能每轮解析 400 KB JSON。缓存以 (mtime_ns, size) 校验，并且**永远**
    # 服从损坏文件契约：一旦登记损坏就绕过缓存走完整读检。
    # ------------------------------------------------------------------

    def _read_targets_from_disk_locked(
        self, *, raise_on_damaged: bool = False
    ) -> dict[str, dict[str, Any]]:
        """在 ``self.lock`` 内直接从磁盘读取 targets.json。

        ``raise_on_damaged`` 区分两类调用方：写接口（register / unregister）
        必须抛 ``DamagedFileError`` 让 WebUI 回 409，绝不能拿空表覆盖坏文件；
        只读接口（``list_targets``）则登记损坏后返回空表。
        """
        records = self._read_json(
            self.targets_path, {}, expected_type=dict, type_label="对象"
        )
        damaged = self._damaged.get(self._damaged_key(self.targets_path))
        if damaged is not None:
            self._targets_cache = None
            if raise_on_damaged:
                raise DamagedFileError(damaged["file"], damaged["reason"])
            return {}
        return records if isinstance(records, dict) else {}

    def _load_targets_locked(
        self, *, raise_on_damaged: bool = False
    ) -> dict[str, dict[str, Any]]:
        """在 ``self.lock`` 内加载 targets.json；损坏或外部改动时绕过缓存。"""
        key = self._damaged_key(self.targets_path)
        # pre_stat 必须在**读盘之前**取：旧实现是「读盘 → 再 stat」，中间若被
        # 外部改写，就会把读到的旧内容绑定到新文件的 (mtime_ns, size) 上，
        # 此后一直命中陈旧缓存（F-5）。
        pre_stat: os.stat_result | None = None
        if key not in self._damaged:
            try:
                pre_stat = self.targets_path.stat()
            except FileNotFoundError:
                self._targets_cache = None
                return {}
            except OSError:
                # stat 本身失败：不猜测，读完也不回填缓存，下次重新判断。
                pre_stat = None
            else:
                cached = self._targets_cache
                if (
                    cached is not None
                    and cached[0] == pre_stat.st_mtime_ns
                    and cached[1] == pre_stat.st_size
                ):
                    return cached[2]

        records = self._read_targets_from_disk_locked(
            raise_on_damaged=raise_on_damaged
        )
        # 用户手工修好坏文件后会走到这里：清掉损坏标记的同时回填缓存。
        # 回填用 pre_stat；拿不到 pre_stat 时宁可不缓存，也不要绑定一个猜来的状态。
        if pre_stat is not None and self._damaged_key(self.targets_path) not in self._damaged:
            self._targets_cache = (pre_stat.st_mtime_ns, pre_stat.st_size, records)
        else:
            self._targets_cache = None
        return records

    def _write_targets_locked(self, next_records: dict[str, dict[str, Any]]) -> None:
        """先原子落盘，成功后才刷新内存缓存；失败立即作废缓存。"""
        try:
            self._write_json(self.targets_path, next_records)
        except Exception:
            self._targets_cache = None
            raise
        try:
            stat = self.targets_path.stat()
        except (FileNotFoundError, OSError):
            self._targets_cache = None
        else:
            self._targets_cache = (stat.st_mtime_ns, stat.st_size, next_records)

    def register_target(self, target: dict[str, Any]) -> None:
        """Remember an LLM chat by exact UMO without fsyncing on every message."""
        umo = str(target.get("umo") or "").strip()
        if not umo or len(umo) > 1024:
            return
        item = copy.deepcopy(target)
        item["umo"] = umo
        # 不能在这里就把 kind / display_name 填成兜底值：否则后面的
        # 「保留已有描述性名字」分支拿到的已经是 `群聊 12345` 这种泛化名，
        # 用户手工命名的内容会被直接覆盖掉（P2-7）。
        #
        # kind 同理，而且更隐蔽：旧代码把空值提前写成 "private"，让下面
        # `if not item.get(field) and existing.get(field)` 对 kind 永远失效，
        # 群里后续任何一条消息都会把 "group" 降级成 "private"（F-4）。
        # 现在只规范化合法的两个值，其余一律留空交给 existing 继承。
        raw_kind = item.get("kind")
        item["kind"] = raw_kind if raw_kind in ("group", "private") else ""
        raw_display = str(item.get("display_name") or "").strip()
        item["display_name"] = raw_display[:160]
        key = hashlib.sha256(umo.encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc)
        now_text = now.isoformat(timespec="seconds")
        with self.lock:
            # targets.json 损坏时拒写，不能拿只剩当前会话的字典覆盖原文件。
            # 直接把异常上抛：WebUI 需要 409，Hook 调用方自行跳过。
            records = self._load_targets_locked(raise_on_damaged=True)
            existing = records.get(key)
            if isinstance(existing, dict):
                for field in ("display_name", "kind", "platform_id", "session_id", "group_id", "sender_id", "bot_id"):
                    if not item.get(field) and existing.get(field):
                        item[field] = existing[field]
                # Group / private names may not be present in every later
                # message event; avoid replacing a descriptive saved name with
                # a generic fallback.
                #
                # 必须两种兜底名都算上：私聊同样会传进来 ``私聊 {sender_id}``，
                # 只保护群聊就会把 WebUI 里手工写的备注名覆写掉（P2-13）；空 ID 时
                # 兜底名可能退化为裸 ``"群聊"`` / ``"私聊"``，同样不能覆写手工名（P2-3）。
                generic_fallbacks = {"群聊", "私聊"}
                if item["kind"] == "group" and item.get("group_id"):
                    generic_fallbacks.add(f"群聊 {item.get('group_id')}")
                elif item["kind"] == "private" and item.get("sender_id"):
                    generic_fallbacks.add(f"私聊 {item.get('sender_id')}")
                if item.get("display_name") in generic_fallbacks and existing.get("display_name"):
                    item["display_name"] = existing["display_name"]
                old_seen = str(existing.get("last_seen") or "")
                try:
                    old_dt = datetime.fromisoformat(old_seen)
                    if old_dt.tzinfo is None:
                        old_dt = old_dt.replace(tzinfo=timezone.utc)
                    refresh_activity = (now - old_dt).total_seconds() >= 300
                except (TypeError, ValueError):
                    refresh_activity = True
                fields = ("display_name", "kind", "platform_id", "session_id", "group_id", "sender_id", "bot_id")
                metadata_changed = any(item.get(field) != existing.get(field) for field in fields)
                # WebUI 手工添加（source=manual）必须落盘，否则同元数据在 300 秒
                # 冷却期内会被下面的早退吞掉（曾经是不可达的死代码）。
                if not metadata_changed and item.get("source") == "manual" and existing.get("source") != "manual":
                    metadata_changed = True
                if not metadata_changed and not refresh_activity:
                    return
                item["last_seen"] = now_text if refresh_activity else old_seen
            else:
                item["last_seen"] = now_text
            # 绝不原地修改缓存里的 records：先浅拷贝再改，写成功后才换缓存。
            # 以 existing 为基底合并，避免 Hook 后续登记抹掉 source="manual" 这类
            # 仅由 WebUI 写入的字段；若调用方显式传了 source=None/""，同样保留旧标记。
            next_records = dict(records)
            if isinstance(existing, dict):
                merged = {**existing, **item}
                if existing.get("source") == "manual" and not merged.get("source"):
                    merged["source"] = "manual"
                next_records[key] = merged
            else:
                next_records[key] = item
            # 兜底必须在合并之后：此时才拿得到 existing 里的名字（P2-7）。
            final = next_records[key]
            # kind 的兜底也放在合并后：合并前继承会让空值被提前定性（F-4）。
            final["kind"] = "group" if final.get("kind") == "group" else "private"
            final["display_name"] = str(
                final.get("display_name")
                or final.get("group_id")
                or final.get("sender_id")
                or umo
            )[:160]
            # Bound registry growth; retain the most recently seen 2,000 sessions.
            if len(next_records) > 2000:
                newest = sorted(
                    ((k, v) for k, v in next_records.items() if isinstance(v, dict)),
                    key=lambda pair: str(pair[1].get("last_seen", "")),
                    reverse=True,
                )[:2000]
                next_records = dict(newest)
            self._write_targets_locked(next_records)

    def unregister_target(self, umo: str) -> bool:
        """Remove a session from the registry (manual entries stay gone)."""
        # 必须 strip：WebUI 传 " umo " 时删不掉，而记录本身是按 strip 后的 UMO 存的。
        key = hashlib.sha256(str(umo or "").strip().encode("utf-8")).hexdigest()
        with self.lock:
            records = self._load_targets_locked(raise_on_damaged=True)
            if key not in records:
                return False
            next_records = dict(records)
            next_records.pop(key, None)
            self._write_targets_locked(next_records)
            return True

    def list_targets(self, query: str = "", kind: str = "all", limit: int = 2000) -> list[dict[str, Any]]:
        q = str(query or "").strip().casefold()
        kind = kind if kind in {"group", "private"} else "all"
        with self.lock:
            records = self._load_targets_locked()
        # 深拷贝而不是浅拷贝：``_load_targets_locked()`` 命中的是
        # ``self._targets_cache`` 里的同一批对象，浅拷贝只隔离了顶层键，
        # 嵌套值（未来加的 extra / 数组字段）仍与缓存共享引用，调用方一改
        # 就把缓存污染了（L-2）。此函数只走 API，2000 条小字典的深拷贝
        # 是微秒级开销。
        items = [copy.deepcopy(item) for item in records.values() if isinstance(item, dict)]
        if kind != "all":
            items = [item for item in items if item.get("kind") == kind]
        if q:
            items = [item for item in items if q in " ".join(str(item.get(k, "")) for k in ("display_name", "umo", "platform_id", "group_id", "sender_id")).casefold()]
        items.sort(key=lambda item: str(item.get("last_seen", "")), reverse=True)
        return items[:max(1, min(_safe_int(limit, 2000), 2000))]

    def get_session_state(self, umo: str) -> dict[str, Any]:
        key = hashlib.sha256(str(umo).encode("utf-8")).hexdigest()
        with self.lock:
            state = self._read_json(self.sessions_dir / f"{key}.json", {})
            return state if isinstance(state, dict) else {}

    def save_session_state(self, umo: str, state: dict[str, Any]) -> None:
        # 派生运行时文件：用紧凑格式（无缩进），比 indent=2 小约 28%。
        key = hashlib.sha256(str(umo).encode("utf-8")).hexdigest()
        with self.lock:
            self._write_json(self.sessions_dir / f"{key}.json", state, compact=True)

    def clear_entry_state(self, book_id: str, uid: str) -> None:
        # Kept for existing callers; delegates to the single-pass batch version.
        self.clear_entries_state(book_id, [uid])

    def clear_book_state(self, book_id: str) -> None:
        prefix = f"{book_id}:"
        with self.lock:
            for path in self.sessions_dir.glob("*.json"):
                state = self._read_json(path, {})
                if not isinstance(state, dict):
                    continue
                entries = state.get("entries")
                if not isinstance(entries, dict):
                    continue
                stale = [key for key in entries if str(key).startswith(prefix)]
                if stale:
                    for key in stale:
                        entries.pop(key, None)
                    self._write_json(path, state, compact=True)
