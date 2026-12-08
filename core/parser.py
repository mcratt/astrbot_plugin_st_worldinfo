"""ST World Info JSON parsing with loss-minimizing round trips."""
from __future__ import annotations

import copy
import json
import math
import re
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .field_spec import PARTIAL_KEYS, TAVERN_ONLY_KEYS


def safe_int(value: Any, default: int = 0) -> int:
    """容错整数转换：``None`` / 空串 / 布尔值 / 非有限浮点 一律回退 ``default``。

    旧写法 ``int(value or 0)`` 会把 ``None`` 与 ``""`` 静默变成 0（预算变成
    无限制、扫描深度变成禁用），``True`` 变成 1。合法的 ``0`` 不受影响。

    ``json.loads`` 默认允许 ``Infinity`` / ``NaN``，直接 ``int()`` 会抛
    ``OverflowError`` / ``ValueError``（P1-14）。

    单一实现：``storage`` / ``runtime`` / ``main`` 全部复用这里，避免同一套
    容错逻辑在四个模块里各自漂移。
    """
    if value is None or value == "" or isinstance(value, bool):
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number


def safe_nonneg_int(value: Any) -> int:
    """``safe_int`` 的非负版，for 定时参数（``delay`` / ``cooldown`` / ``sticky``）。"""
    return max(0, safe_int(value, 0))


def safe_float(value: Any, default: float = 0.0) -> float:
    """容错浮点转换：``None`` / 空串 / 布尔值 / 非有限值 一律回退 ``default``。

    与 :func:`safe_int` 同源。区别在于 ``float()`` 对 ``Infinity`` / ``NaN``
    **不会抛错**，而是把非有限值带进内存，后果比崩掉更隐蔽：

    * ``_group_weight`` 返回 ``inf`` → ``random.choices(weights=...)`` 抛
      ``ValueError: Total of weights must be finite``；
    * ``_safe_order`` 返回 ``nan`` → ``sorted()`` 失去传递性，排序结果取决于
      输入顺序，同一条目可能时而靠前时而靠后。

    末尾再查一次 ``isfinite`` 是为了盖住字符串形式（``float("inf")``）。
    布尔值按 ``safe_int`` 的口径视为“不是数字”：``True``/``False`` 是开关，
    不是数量。
    """
    if value is None or value == "" or isinstance(value, bool):
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default

# 「可选单个正负号 + 纯十进制数字」。用于 ``position`` 这类既收数字也收字符串
# 的字段：``str.isdigit()`` 会放过 Unicode 上标 / 其它数字系统的字符，
# ``int()`` 随后失败（F-6）。
_SIGNED_INT_RE = re.compile(r"[+-]?[0-9]+")


# ---------------------------------------------------------------------------
# {{user}} / {{char}} 宏展开
# ---------------------------------------------------------------------------
#
# 放在 ``parser`` 而不是 ``runtime`` 或 ``matcher``，是为了破掉循环导入：
# ``matcher`` 与 ``runtime`` 都已单向 import ``parser``，而关键词匹配在
# ``matcher``、扫描缓冲区在 ``runtime`` —— 两边都要用它。放进任何一侧都会让
# 另一侧反向依赖，形成 ``matcher ⇄ runtime`` 环。
#
# 只认这两个宏：ST 的宏体系很大（``{{time}}`` / ``{{random}}`` 等），但世界书
# 里真正有用的只有「当前用户」与「当前角色」。展开别的会让插件静默依赖宿主
# 的宏解析器，而 AstrBot 的宏语言与 ST 并不相同。
_MACRO_RE = re.compile(r"\{\{(user|char)\}\}", re.IGNORECASE)


def expand_basic_macros(
    text: str,
    *,
    user_name: str = "",
    char_name: str = "",
    escape_for_regex: bool = False,
) -> str:
    """把 ``{{user}}`` / ``{{char}}`` 替换成给定名字（大小写不敏感）。

    三条硬约束：

    1. **单次替换，绝不二次展开**。用 ``_MACRO_RE.sub`` 而不是链式
       ``str.replace``：若 ``user_name`` 本身含字面量 ``{{char}}``，链式写法
       会把它当宏再展开一次。``sub`` 对替换结果不再回扫，天然安全。
    2. **名字为空时原样保留**。调用方没拿到当前人格时，把 ``{{char}}`` 换成
       空串会让关键词变成 ``""``，那会匹配任何文本。
    3. ``escape_for_regex=True`` 用于**正则关键词**：昵称里的 ``( ) [ ] . *
       + ?`` 不转义会导致编译失败或语义跑偏。普通正文展开必须传 ``False``，
       否则会往用户看到的内容里塞反斜杠。
    """
    if not text or "{{" not in text:
        return text

    def _replace(match: re.Match[str]) -> str:
        token = match.group(1).lower()
        value = user_name if token == "user" else char_name
        if not value:
            return match.group(0)
        return re.escape(value) if escape_for_regex else value

    return _MACRO_RE.sub(_replace, text)


# ST 的 ``position`` 枚举里能用 V2 顶层字符串表达的两个值。
_V2_STRING_POSITIONS = frozenset({"before_char", "after_char", "before_system"})


def numeric_position(value: Any) -> int | None:
    """把编辑器提交的 ``position`` 映射到 ST 的数字枚举，无法表达时返回 ``None``。

    这是 ``position`` 有效性的**唯一判定口径**，三处共用：

    * ``normalize_entry()`` 判断 ``extensions.position`` 是否能覆盖顶层值；
    * ``merge_edited_entry()`` 判断编辑是否真的改变了语义；
    * ``WorldInfoStore._entry_order_key()`` 判断 revision 该读哪一处。

    为什么要统一：外部工具会导出 ``"extensions": {"position": null}``（非有限
    浮点被清洗后也会变成 ``None``）。旧代码只看 ``"position" in extensions``，
    于是 ``None`` 覆盖了顶层有效的 ``"before_char"``，运行时位置从 0 变成 1。
    只要求「能表达成数字」，两处的口径就不可能再分叉。

    浮点整数值（``4.0``）按整数处理，而 ``True``/``False`` 一律返回 ``None``
    （Python 里 ``True == 1``，不排除会把 dirty 布尔当成位置 1）。
    ``core.positions.entry_position()`` 现在**直接复用本函数**，两处口径天然一致，
    不再有第二份数值解析实现。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text == "before_char":
            return 0
        if text in {"after_char", "before_system"}:
            return 1
        # 不能用 ``lstrip("+-").isdigit()`` 当前置判断：``isdigit()`` 对
        # Unicode 上标（``"²"``）返回 True，``lstrip`` 又会把 ``"+-1"``
        # / ``"--2"`` 削成合法数字，随后 ``int()`` 直接抛未捕获的
        # ``ValueError``（F-6）。正则一次说清「可选单个符号 + 纯十进制」。
        if _SIGNED_INT_RE.fullmatch(text):
            try:
                return int(text)
            except ValueError:  # pragma: no cover - 正则已排除非法形态
                return None
    return None


def _position_value_is_blank(value: Any) -> bool:
    """``position`` 是否等于「用户什么都没填」。

    ``None`` / ``""`` / 纯空白（``"   "``）三种形态必须同权（F-17）：
    ``merge_edited_entry()`` 早就把纯空白当「恢复默认」处理，只读路径若还
    认不出来，就会出现「编辑器保存能清掉、只读视图却仍显示一个空格串」的
    两套口径。

    **刻意不包含 ``False`` / ``0``**：那是合法位置枚举，必须交给
    :func:`numeric_position` 判定，不能在这里被当成空值。
    """
    return value is None or (isinstance(value, str) and not value.strip())


# 个别字段的 extensions 里还留着历史蛇形别名，而 extension_map 的 target 与
# canonical 同名（如 ``selectiveLogic``）时 ``canonical != target`` 那条清理
# 不会执行。这里补一份显式清单（P2-4）。
_EXTRA_EXT_ALIASES: dict[str, tuple[str, ...]] = {
    "selectiveLogic": ("selective_logic",),
}

# 编辑器 canonical 字段 → V2 ``extensions`` 里的蛇形键。
#
# 提到模块级是为了让测试能**遍历真实的表**：这张表过去只存在于
# ``merge_edited_entry()`` 的局部变量里，于是新增一个字段时「顶层蛇形旧值
# 遮蔽编辑结果」（P1-1）的回归测试不可能自动覆盖到。
V2_EXTENSION_MAP: dict[str, str] = {
    "selectiveLogic": "selectiveLogic",
    "position": "position",
    "depth": "depth",
    "role": "role",
    "group": "group",
    "groupOverride": "group_override",
    "groupWeight": "group_weight",
    "preventRecursion": "prevent_recursion",
    "excludeRecursion": "exclude_recursion",
    "delayUntilRecursion": "delay_until_recursion",
    "scanDepth": "scan_depth",
    "caseSensitive": "case_sensitive",
    "matchWholeWords": "match_whole_words",
    "useRegex": "use_regex",
    "useProbability": "use_probability",
    "outletName": "outlet_name",
    "useGroupScoring": "use_group_scoring",
    "ignoreBudget": "ignore_budget",
    "sticky": "sticky",
    "cooldown": "cooldown",
    "delay": "delay",
    "probability": "probability",
    # Tavern-only fields, stored under V2 extensions.
    "characterFilter": "character_filter",
    "triggers": "triggers",
    "automationId": "automation_id",
    "vectorized": "vectorized",
    "matchCharacterDescription": "match_character_description",
    "matchCharacterPersonality": "match_character_personality",
    "matchScenario": "match_scenario",
    "matchPersonaDescription": "match_persona_description",
    "matchCharacterDepthPrompt": "match_character_depth_prompt",
    "matchCreatorNotes": "match_creator_notes",
}


def _non_finite_to_none(_token: str) -> None:
    """``json`` 的 ``parse_constant`` 回调：``Infinity`` / ``NaN`` 归一成 ``None``。

    Python 的 ``json`` **默认接受**这三个非标准字面量（RFC 8259 不允许），
    而 JS 的 ``JSON.parse`` 会直接拒绝 —— 这种文件在酒馆里本来就打不开。
    归一成 ``None`` 而不是判为损坏：非有限数不携带信息，降级成“字段缺省”
    既不会丢其它数据，也不会让本来能导入的书突然导入失败。
    """
    return None


def sanitize_non_finite(value: Any) -> Any:
    """递归把非有限浮点换成 ``None``。

    ``json.loads`` 有 ``parse_constant`` 可以拦在解析期，但 API 传进来的
    已经是解析好的 ``dict``（``request.json()`` 用的仍是宽松解析），
    那里只能靠遍历。只在导入路径上跑一次，不在热路径。
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: sanitize_non_finite(item) for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize_non_finite(item) for item in value]
    return value

# Character Book ``extensions`` flags that select extra scan sources.
# They are preserved on round trip but never influence matching here.
_MATCH_SOURCE_KEYS: tuple[str, ...] = (
    "matchCharacterDescription",
    "matchCharacterPersonality",
    "matchScenario",
    "matchPersonaDescription",
    "matchCharacterDepthPrompt",
    "matchCreatorNotes",
)


# 书级格式的单一事实源。``character_card_v2`` 是整张角色卡（书在
# ``data.character_book`` 里），``character_book`` 是独立的 Character Book
# 文件——两者都使用 V2 词汇表（``keys`` / ``insertion_order`` /
# ``extensions.position``），因此所有「是不是 V2 书」的判断都必须走这里。
# 前端 ``views/worldinfo/app.js`` 的 ``V2_FORMATS`` 与本常量一一对应。
V2_BOOK_FORMATS: frozenset[str] = frozenset({"character_book", "character_card_v2"})


def is_v2_book(book: Any) -> bool:
    """Whether ``book`` is a Character Book V2 container.

    Why a shared helper: the check used to be spelled out as
    ``str(book.get("format") or "") in ("character_book", "character_card_v2")``
    in eight places across ``main`` / ``positions`` / ``matcher`` / ``runtime``
    / ``storage``. Every copy is a chance to forget one format and silently
    fall back to ST defaults — which is exactly the failure mode (V2 entries
    without ``keys`` being treated as ST entries) that keeps resurfacing.

    Tolerant by design: ``book`` may be ``None``, a non-mapping, or a
    ``MappingProxyType`` (frozen book views), so the type check uses
    :class:`~collections.abc.Mapping` rather than ``dict``.
    """
    if not isinstance(book, Mapping):
        return False
    return str(book.get("format") or "") in V2_BOOK_FORMATS


def _looks_like_entry(value: Any) -> bool:
    return isinstance(value, Mapping) and any(
        key in value for key in ("content", "key", "keysecondary", "constant", "uid")
    )


def looks_like_character_book_entry(value: Any) -> bool:
    """Whether an entry uses the Character Book V2 vocabulary.

    V2 entries are recognised by their ``keys`` / ``secondary_keys`` /
    ``insertion_order`` spelling. Position resolution and default values differ
    between the two vocabularies, so this marker keeps the editor view aligned
    with :mod:`core.positions`.

    用 ``Mapping`` 而不是 ``dict``：匹配 / 编辑路径上会传进 OPT-3 的冻结视图
    （``MappingProxyType``），用 ``dict`` 判定会把 V2 条目误认成 ST 条目（P2-4）。
    """
    return isinstance(value, Mapping) and any(
        key in value for key in ("keys", "secondary_keys", "insertion_order")
    )


def entry_uses_v2_vocabulary(
    data: Any, character_book: bool | None = None
) -> bool:
    """这条条目该不该按 Character Book V2 的词汇表来读。

    **这是全仓唯一的谓词**。历史上「书级是否 V2」与「单条是否 V2 形态」的
    组合判断被各自写了一遍，结果同一类缺陷反复复发五次：

    ====== ================================================ ==============
    版本   位置                                             漏掉的表现
    ====== ================================================ ==============
    0.4.4  ``normalize_entry`` 通用循环守卫                 扩展值被忽略
    0.4.6  ``normalize_entry`` extensions 优先分支           读路径给 0、运行时给 4
    0.4.7  ``normalize_entry`` 缺省位置回填                  position=1 写不进
    0.4.8  ``storage._entry_order_key``                      revision 感应不到改动
    0.4.8  ``tavern_only_signals``                           徽章误报 / 漏报
    ====== ================================================ ==============

    ``bool(character_book) or looks_like_character_book_entry(data)`` 这个组合
    与 ``normalize_entry()`` 旧写法
    （``character_book_entry = 猜 ; pfx = character_book_entry or 再猜``）
    **穷举六种取值组合后完全等价**，所以用它收口不会改变任何现有行为，
    只是把「书级声明优先、否则看条目形态」这条契约集中到一处。

    ``character_book`` 传 ``None`` 表示「调用方不知道书级格式」，此时只能看
    条目形态 —— 这也是 ``bool(None) or looks_like(...)`` 天然给出的结果。
    """
    return bool(character_book) or looks_like_character_book_entry(data)


def entry_disabled(data: Mapping[str, Any], character_book: bool = False) -> bool:
    """Effective "this entry is turned off" state for one raw entry.

    Plain World Info entries are governed by ``disable``. Character Book V2
    entries are governed by ``enabled`` after import (``convertCharacterBook``
    derives ``disable`` from it), so an explicit ``disable`` always wins there —
    that is also what :func:`normalize_entry` reports to the UI and the matcher.

    参数用 ``Mapping`` 而不是 ``dict``：OPT-3 之后运行时拿到的是
    ``MappingProxyType``（物理只读视图），用 ``isinstance(data, dict)`` 判定
    会让每一条冻结条目都被当成“未禁用”（R1-7）。
    """
    if not isinstance(data, Mapping):
        return False
    if "disable" in data:
        return bool(data.get("disable"))
    if "enabled" in data:
        return not bool(data.get("enabled"))
    return False


def entry_enabled_authority(data: dict[str, Any], character_book: bool = False) -> bool:
    """What ST will read back as the disabled state after export.

    For V2 that is ``not enabled`` regardless of any leftover ST ``disable``;
    for ST entries it equals :func:`entry_disabled`.
    """
    if character_book and isinstance(data, Mapping) and "enabled" in data:
        return not bool(data.get("enabled"))
    return entry_disabled(data, character_book)


def set_entry_disabled(data: dict[str, Any], disabled: bool, character_book: bool = False) -> bool:
    """Write the disabled state to the authoritative field of the format.

    Returns ``True`` when something was written. For V2 this writes ``enabled``
    and drops a contradictory ST-only ``disable`` so the exported JSON can never
    carry ``enabled: true`` together with ``disable: true``. Plain entries get
    ``disable`` written directly, which is what ST's scanner reads.
    """
    if not isinstance(data, dict):
        return False
    value = bool(disabled)
    if character_book:
        current = entry_disabled(data, True)
        authority = entry_enabled_authority(data, True)
        had_stale = "disable" in data
        if current == value and authority == value and not had_stale:
            return False
        data["enabled"] = not value
        # A leftover ST field would make build_export() emit a contradictory
        # entry, so it is removed instead of being left in place.
        data.pop("disable", None)
        return True
    # 与 V2 分支对齐：缺省 ``disable`` 键的普通 ST 条目本身已启用（等价 ``False``），
    # 批量再设 ``False`` 时不能判为「已修改」，否则既污染源 JSON 又误清活跃定时器（P2-1）。
    if entry_disabled(data, False) == value:
        return False
    data["disable"] = value
    return True


def assign_vector_keys(entries: Any) -> list[str]:
    """为一本书的**全部**条目按遍历顺序分配确定性的向量缓存键。

    **为什么需要它**：向量缓存以「条目 UID」为键（``kept[uid]`` / ``hits[(book_id, uid)]``）。
    同一本书里出现重复 UID 时（第三方导出、手工改 ``books/*.json``、或把未导入的
    文件直接放进目录），两条条目会共用同一个键：

    * 建索引时**后者覆盖前者** —— 一条条目的向量静默丢失；
    * 召回时 ``vector_hits[(book_id, uid)]`` 命中会被**两条同 UID 条目共享** ——
      与查询毫无关系的那条也会被激活（假阳性，浪费预算）。

    规则与导入期 :func:`parse_worldbook` 内部的 ``_resolve_unique_uid`` **完全一致**：
    首次出现保持原 UID（保证正常书 100% 命中旧缓存、零重算），重复出现时追加
    ``#2`` / ``#3``… 并跳过已占用的键。

    ⚠️ **必须对全书条目统一编号，不能只对「合格」条目单独编号。** 否则两条同 UID
    条目 A、B 中把 A 的 ``vectorized`` 取消勾选后，B 会从 ``7#2`` 漂移回 ``7``，
    直接错用 A 遗留的缓存向量（内容完全不同）。

    ``entries`` 通常是 ``book["entries"]``（每项形如 ``{"uid": ..., "data": {...}}``）。
    非映射条目也会占一个位置（返回空串），这样**下标与遍历位置严格对应** ——
    四个调用点各自 ``zip`` 时不会错位。

    **预计算键优先**：``apply_timed_effects()`` 会在每个 runtime item 上写入
    ``"_vector_key"``，那是**同一套规则算一次的权威结果**。存在时直接采纳、
    绝不再按当前条目的可见字段重算 —— 原因见下。

    ⚠️ **为什么不能只靠「现算」**：真实 Hook 的条目来自 ``apply_timed_effects()``，
    快路径会把外层 ``"data"`` 键**剥掉**、只留 ``_runtime_data``。此时若回退到
    「读 ``item["data"]["uid"]``」就会拿到空值；而 ``normalize_entry()`` 又会给
    「完全没有 uid」的条目**兜底一个 ``uid: 0``**（`setdefault("uid", ...)`）。
    两者叠加会让「无 uid 的条目」在 Hook 侧算成 ``"0"``、在建索引侧算成 ``""``——
    缓存键错位，无 uid 的条目会冒用真正 ``uid: 0`` 那条的向量。预计算键从根上
    消除这种「两侧推算源不同」的分歧。

    判空必须用 ``"_vector_key" in item`` 而不是真值判断：无 UID 条目的预计算值就是
    ``""``，用 ``if item.get("_vector_key"):`` 会把它当成「没算过」而回退重算，
    同一个 bug 就原样复活。
    """
    keys: list[str] = []
    seen: set[str] = set()
    for item in entries or []:
        if not isinstance(item, Mapping):
            keys.append("")
            continue
        # 预计算键优先。必须用 ``in`` 判定：空串是**合法结果**（无 UID 条目）。
        if "_vector_key" in item and isinstance(item.get("_vector_key"), str):
            key = item["_vector_key"]
            if key:
                seen.add(key)
            keys.append(key)
            continue
        data = item.get("data")
        raw = item.get("uid")
        if raw is None or str(raw).strip() == "":
            raw = data.get("uid") if isinstance(data, Mapping) else None
        base = "" if raw is None else str(raw).strip()
        if not base:
            keys.append("")
            continue
        candidate = base
        suffix = 2
        while candidate in seen:
            candidate = f"{base}#{suffix}"
            suffix += 1
        seen.add(candidate)
        keys.append(candidate)
    return keys


def _find_container(document: Any) -> tuple[dict[str, Any], str, str]:
    """Return (container, entries_key, format). Container is edited in-place."""
    if isinstance(document, dict):
        if isinstance(document.get("data"), dict) and isinstance(
            document["data"].get("character_book"), dict
        ):
            return document["data"]["character_book"], "entries", "character_card_v2"
        if isinstance(document.get("character_book"), dict):
            return document["character_book"], "entries", "character_book"
        if "entries" in document:
            entries = document.get("entries")
            fmt = "st_entries_array" if isinstance(entries, list) else "st_entries_object"
            return document, "entries", fmt
        # Some tools export the entries object itself without a top-level wrapper.
        if document and all(_looks_like_entry(v) for v in document.values()):
            return document, "__root_entries__", "st_root_object"
    raise ValueError(
        "无法识别世界书结构：需要 entries 数组/对象，或 character_book.entries。"
    )


def parse_worldbook(payload: bytes | str | dict[str, Any], filename: str = "worldbook.json") -> dict[str, Any]:
    """Parse an ST World Info export or Character Card V2 book.

    The original JSON document is retained to preserve fields not understood by this
    implementation. Runtime fields are normalized separately.
    """
    if isinstance(payload, bytes):
        document = json.loads(
            payload.decode("utf-8-sig"), parse_constant=_non_finite_to_none
        )
    elif isinstance(payload, str):
        document = json.loads(
            payload.lstrip("\ufeff"), parse_constant=_non_finite_to_none
        )
    else:
        document = sanitize_non_finite(copy.deepcopy(payload))

    if not isinstance(document, (dict, list)):
        raise ValueError("JSON 顶层必须是对象。")

    container, entries_key, fmt = _find_container(document)
    if entries_key == "__root_entries__":
        raw_entries = container
    else:
        raw_entries = container.get(entries_key)

    def _resolve_unique_uid(
        data: dict[str, Any], fallback: Any, seen: set[str], index: int
    ) -> str:
        """Pick a non-empty, unique internal uid for one entry.

        ``data.get("uid", ...)`` does not help when the key exists with a
        ``null`` value, which third-party exports do produce. Duplicate ids
        (several ``id: 0``) make edit/delete target the first match forever and
        collide in ``(book_id, uid)`` diagnostics, so they are disambiguated
        with a ``#2``, ``#3``… suffix. Only the wrapper ``uid`` changes; the
        entry payload is untouched, so export stays lossless.

        必须 ``strip()``：``main.py`` 的删除 / 编辑接口会把请求里的 uid
        strip 掉再查表，包装层却留着 ``" 12 "``，两边永远匹配不上 —— 表现是
        「删不掉 / 编辑变成新增」（P2-1）。全部为空时退到 ``entry_<index>``，
        否则会产出空 uid，同样永远删不掉。
        """
        raw_uid = data.get("uid")
        if raw_uid is None or str(raw_uid).strip() == "":
            raw_uid = data.get("id")
        if raw_uid is None or str(raw_uid).strip() == "":
            raw_uid = fallback
        base = str(raw_uid).strip() if raw_uid is not None else ""
        if not base:
            base = f"entry_{index}"
        candidate = base
        suffix = 2
        while candidate in seen:
            candidate = f"{base}#{suffix}"
            suffix += 1
        seen.add(candidate)
        return candidate

    entries: list[dict[str, Any]] = []
    seen_uids: set[str] = set()
    if isinstance(raw_entries, list):
        for index, item in enumerate(raw_entries):
            if not isinstance(item, dict):
                continue
            data = copy.deepcopy(item)
            # Character Book V2 entries use `id`; ST World Info uses `uid`.
            uid = _resolve_unique_uid(data, index, seen_uids, index)
            entries.append({"uid": uid, "data": data, "source_key": None})
    elif isinstance(raw_entries, dict):
        for source_key, item in raw_entries.items():
            if not isinstance(item, dict):
                continue
            data = copy.deepcopy(item)
            uid = _resolve_unique_uid(data, source_key, seen_uids, len(entries))
            entries.append({"uid": uid, "data": data, "source_key": str(source_key)})
    else:
        raise ValueError("entries 必须是数组或对象。")

    if not entries and raw_entries:
        raise ValueError("没有找到有效世界书条目。请确认 entries 中包含条目对象。")

    # 书名只从字符串字段取。``st_root_object`` 的根字典本身就是「uid → 条目」
    # 映射，里面可能恰好有一个键叫 ``name`` 或 ``title``，直接 str() 会把整个
    # 条目字典当书名（P2-2）。
    name = ""
    if entries_key != "__root_entries__":
        # 必须逐项判定再 `or`：`"   "` 是真值，`A or B` 会取到空白串，
        # `_string_name()` 再 strip 成空串，于是有效的 title 被跳过（L-7）。
        if isinstance(container, dict):
            name = _string_name(container.get("name")) or _string_name(
                container.get("title")
            )
        if not name and isinstance(document, dict):
            name = _string_name(document.get("name")) or _string_name(
                document.get("title")
            )
    else:
        # 根对象世界书没有独立元数据层：书名直接取文件名。
        name = ""
    if not name:
        name = Path(filename).stem or "未命名世界书"

    return {
        "schema_version": 2,
        "name": name,
        "filename": Path(filename).name,
        "format": fmt,
        "entries": entries,
        # ``document`` 是本函数内部新解析出的私有对象，且 ``entries`` 每一项
        # 都已经各自 ``copy.deepcopy(item)``，两者不共享任何可变结构，
        # 函数返回后也没人再引用它 —— 这里再深拷一次是纯浪费（0.4.6 审核 P2-4）。
        # 导入一本 100 MB 世界书时，这一次冗余深拷会让峰值内存多出一整份
        # 对象树，并与 ``add_book()`` 内部的另一次深拷叠加。
        "source_document": document,
        "entries_key": entries_key,
    }


def _ensure_dict(container: Any, key: str | None = None) -> dict[str, Any]:
    """确保 ``container[key]`` 是可写的 dict，必要时就地替换。

    ``document`` / ``document["data"]`` / ``["character_book"]`` 都来自用户
    导入的原始 JSON；``setdefault`` 在「键存在但值是 null / 字符串」时不会
    覆盖，随后 ``container[x] = ...`` 就会抛 ``TypeError`` / ``AttributeError``
    让导出 500（P2-3）。
    """
    if container is None:
        return {}
    if key is None:
        return container if isinstance(container, dict) else {}
    value = container.get(key)
    if not isinstance(value, dict):
        value = {}
        container[key] = value
    return value


def _sub_dict(container: Any, key: str) -> dict[str, Any]:
    """取 ``container[key]`` 并归一成 dict。

    导出路径要读 ``source_document`` 的来源结构中转层。第三方文件里
    ``"character_book": null`` 之类很常见，直接 ``.get()`` 会抛
    ``AttributeError`` 让整个导出接口 500（P2-3）。
    """
    if not isinstance(container, dict):
        return {}
    value = container.get(key)
    return value if isinstance(value, dict) else {}


def _string_name(value: Any) -> str:
    """只接受非空字符串当书名；其它类型一律忽略。

    ``st_root_object`` 的根字典是「uid → 条目」映射，第三方文件里出现
    ``"name": {...}`` 这种条目键很常见。旧代码 ``str(...)`` 会把整个字典
    序列化后当成书名（P2-2）。
    """
    return value.strip() if isinstance(value, str) else ""


def new_worldbook(name: str = "新建世界书") -> dict[str, Any]:
    return {
        "schema_version": 2,
        "name": name,
        "filename": "",
        "format": "st_entries_object",
        "entries_key": "entries",
        "source_document": {"name": name, "entries": {}},
        "entries": [],
    }


def build_export(book: dict[str, Any]) -> dict[str, Any]:
    """Rebuild the original JSON shape while preserving unknown top-level fields."""
    raw_document = book.get("source_document")
    # 判据必须是 ``Mapping`` 而不是 ``dict``：OPT-3 缓存里的源文档是
    # ``MappingProxyType``，它不是 ``dict`` 子类。写 ``isinstance(..., dict)``
    # 会让它直接落入 ``document = {}``，后面的 ``except TypeError: _thaw(...)``
    # 根本不可达 —— 顶层扩展字段静默丢失，导出结果只剩 ``{"entries": {}}``（L-8）。
    if isinstance(raw_document, Mapping):
        try:
            document = copy.deepcopy(raw_document)
        except TypeError:
            # 冻结视图：deepcopy 碰到 ``mappingproxy`` 会抛 TypeError。
            document = _thaw(raw_document)
    else:
        document = {}
    entries = book.get("entries") or []
    fmt = book.get("format", "st_entries_object")
    entries_key = book.get("entries_key", "entries")

    original_entries: Any = None
    if fmt == "character_card_v2":
        original_entries = _sub_dict(_sub_dict(document, "data"), "character_book").get(
            entries_key
        )
    elif fmt == "character_book":
        original_entries = _sub_dict(document, "character_book").get(entries_key)
    elif fmt != "st_root_object":
        original_entries = document.get(entries_key)
    is_array = fmt == "st_entries_array" or isinstance(original_entries, list)
    if is_array:
        # ``entries`` / ``item`` / ``item["data"]`` 三层都可能不可靠：
        #   * 冻结视图（``MappingProxyType``）传给 ``copy.deepcopy`` 会抛
        #     ``TypeError: cannot pickle 'mappingproxy' object``；
        #   * 非 Mapping 的脏条目会让 ``.get()`` 抛 ``AttributeError``。
        # 两者都没被盖住，整个导出会变成 500 或静默丢顶层字段（0.4.6 L-1）。
        value: Any = [
            _clone_mutable(item.get("data", {}))
            for item in entries
            if isinstance(item, Mapping)
        ]
    else:
        value = {}
        used: set[str] = set()
        for index, item in enumerate(entries):
            if not isinstance(item, Mapping):
                continue
            data = _clone_mutable(item.get("data", {}))
            source_key = item.get("source_key")
            # ``data["uid"]`` 显式写成 ``null`` 的第三方导出很常见：直接 str()
            # 会得到字面量键名 ``"None"``，条目在重导入时丢失原 uid（P2-3）。
            raw_uid = data.get("uid") if isinstance(data, dict) else None
            if raw_uid is None:
                raw_uid = item.get("uid", index)
            uid = str(raw_uid)
            base_key = str(source_key if source_key is not None else uid)
            # 冲突时必须一直试探到不重复：只判一次 if 再拼 `_index`，
            # 撞上已存在的 `0_2` 会静默覆盖，导出后条目凭空少一条（P1-12）。
            key = base_key
            suffix = index
            while key in used:
                key = f"{base_key}_{suffix}"
                suffix += 1
            used.add(key)
            value[key] = data

    if fmt == "st_root_object":
        return value
    if fmt == "character_card_v2":
        # ``document["data"]`` / ``["character_book"]`` 可能是 null 或字符串：
        # ``setdefault`` 只在键缺失时生效，键存在但值不是 dict 时会炸（P2-3）。
        document = _ensure_dict(document)
        data_layer = _ensure_dict(document, "data")
        container = _ensure_dict(data_layer, "character_book")
        container[entries_key] = value
        if book.get("name"):
            container["name"] = book["name"]
    elif fmt == "character_book":
        document = _ensure_dict(document)
        container = _ensure_dict(document, "character_book")
        container[entries_key] = value
        if book.get("name"):
            container["name"] = book["name"]
    else:
        document[entries_key] = value
        if book.get("name") and "name" in document:
            document["name"] = book["name"]
    return document


def dumps_export(book: dict[str, Any]) -> str:
    # allow_nan=False：导出文件是给酒馆 / 其它工具读的，写出 ``Infinity`` /
    # ``NaN`` 会让它直接变成非法 JSON（JS 的 JSON.parse 拒绝）。
    return json.dumps(
        build_export(book), ensure_ascii=False, indent=2, allow_nan=False
    )


def _thaw(value: Any) -> Any:
    """把冻结视图（``MappingProxyType`` / ``tuple``）递归摊平成普通 dict / list。

    ``copy.deepcopy`` 对 ``mappingproxy`` 直接抛
    ``TypeError: cannot pickle 'mappingproxy' object``，所以 OPT-3 的只读视图
    必须先摊平。摊平后本身就是**新对象**，调用方可以随意改，不需要再 deepcopy。

    只在入参不是普通 ``dict`` 时走这条路：常规路径（源 JSON 原始数据）仍然用
    ``copy.deepcopy``，不在每轮 3,500 条的热路径上多一次递归。
    """
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(item) for item in value]
    return value


def _clone_mutable(value: Any) -> Any:
    """拿一份可写副本：常规情况直接用 ``deepcopy``，冻结视图退化到 ``_thaw``。

    不直接写 ``dict(value)``：那只会摊平一层，内层仍是 ``mappingproxy``，
    下游一旦真的写进去依旧会炸（0.4.6 L-1）。
    """
    try:
        return copy.deepcopy(value)
    except TypeError:
        return _thaw(value)


def normalize_entry(
    data: dict[str, Any], character_book: bool | None = None
) -> dict[str, Any]:
    """Return UI/runtime-friendly defaults without mutating the source entry.

    Character Book V2 uses a different top-level vocabulary (keys,
    secondary_keys, insertion_order) and stores many extension fields under
    ``extensions``. These are mapped to the ST runtime vocabulary here.

    ``character_book`` 显式声明整本书是不是 V2。不给时只能猜单条条目的形态，
    而一条没有 ``keys`` 的常驻条目看不出区别，默认位置就会错落成 ST 的
    ``0 (before)`` 而不是 V2 的 ``1 (after)``（R2-11）。

    入参可以是任意 ``Mapping``：匹配 / 编辑路径会传进 OPT-3 的冻结视图
    （``MappingProxyType``），而 ``copy.deepcopy`` 对它直接抛
    ``TypeError: cannot pickle 'mappingproxy' object``。先 ``dict()`` 摊平一层，
    产物仍是可写的私有副本，下游照旧可以改（P2-4）。

    **非 Mapping 的脏入参一律当空条目**：``None`` / 字符串 / 数字 / 列表都
    会走到 ``result.get(...)`` 而抛 ``AttributeError``，把整轮 Hook 或整次保存
    变成 500。同理，顶层是 ``dict`` 但值里夹着映射代理时（``dict(frozen)``
    只摊平一层），``deepcopy`` 仍会抛 ``TypeError`` —— 这时回退 ``_thaw``（A-2）。
    """
    if not isinstance(data, Mapping):
        # 与 ``normalize_entry({})`` 同构：返回全套默认值而不是空 dict，
        # 下游拿到的形状一致（默认 position / depth / role 等仍可读）。
        data = {}
    if isinstance(data, dict):
        try:
            result = copy.deepcopy(data)
        except TypeError:
            # 热路径（源 JSON 原始数据）不付这层 try 的代价；只有冻结视图
            # 被 ``dict()`` 浅拷后才会走到这里。
            result = _thaw(data)
    else:
        result = _thaw(data)
    extensions = result.get("extensions") if isinstance(result.get("extensions"), dict) else {}
    aliases = {
        "key": ("keys",),
        "keysecondary": ("secondary_keys",),
        "order": ("insertion_order",),
        "position": ("position",),
        "depth": ("depth",),
        "role": ("role",),
        "selectiveLogic": ("selectiveLogic", "selective_logic"),
        "group": ("group",),
        "groupOverride": ("group_override", "groupOverride"),
        "groupWeight": ("group_weight", "groupWeight"),
        "preventRecursion": ("prevent_recursion", "preventRecursion"),
        "excludeRecursion": ("exclude_recursion", "excludeRecursion"),
        "delayUntilRecursion": ("delay_until_recursion", "delayUntilRecursion"),
        "scanDepth": ("scan_depth", "scanDepth"),
        "caseSensitive": ("case_sensitive", "caseSensitive"),
        "matchWholeWords": ("match_whole_words", "matchWholeWords"),
        "useRegex": ("use_regex", "useRegex"),
        # 蛇形优先：merge_edited_entry() 写 V2 extensions 时一律用蛇形名，
        # 若这里读驼峰优先，刚写进去的值会被旧的驼峰别名遮住（P1-11）。
        "useProbability": ("use_probability", "useProbability"),
        "outletName": ("outlet_name", "outletName"),
        "useGroupScoring": ("use_group_scoring", "useGroupScoring"),
        "ignoreBudget": ("ignore_budget", "ignoreBudget"),
        "probability": ("probability",),
        "sticky": ("sticky",),
        "cooldown": ("cooldown",),
        "delay": ("delay",),
        # Tavern-only fields. They are parsed, editable and re-exported verbatim,
        # but do not influence AstrBot activation.
        "characterFilter": ("character_filter", "characterFilter"),
        "triggers": ("triggers",),
        "automationId": ("automation_id", "automationId"),
        "vectorized": ("vectorized",),
        "matchCharacterDescription": ("match_character_description", "matchCharacterDescription"),
        "matchCharacterPersonality": ("match_character_personality", "matchCharacterPersonality"),
        "matchScenario": ("match_scenario", "matchScenario"),
        "matchPersonaDescription": ("match_persona_description", "matchPersonaDescription"),
        "matchCharacterDepthPrompt": ("match_character_depth_prompt", "matchCharacterDepthPrompt"),
        "matchCreatorNotes": ("match_creator_notes", "matchCreatorNotes"),
    }
    # 这条条目该不该读 ``extensions``：统一走 :func:`entry_uses_v2_vocabulary`。
    #
    # 不能只看书级声明：书级声明为 ST、但单条条目长得像 V2（有 keys /
    # secondary_keys / insertion_order）时，``entry_position()`` 仍然会读
    # extensions.position，这里必须跟着读，否则 V2 的 ``position: 4`` 会掉成
    # ST 默认的 0。也不能只看条目形态：V2 书里没有 ``keys`` 的常驻条目单看
    # 自身认不出来。两者取或，正是谓词的定义。
    position_from_extensions = entry_uses_v2_vocabulary(data, character_book)
    for canonical, names in aliases.items():
        # 这里**必须**用 position_from_extensions 而不是 character_book_entry。
        #
        # 0.4.4 F-10 引入 position_from_extensions 时只把下面第 758 行的守卫
        # 换成了它，这一行漏改，于是留下一个跨读 / 写两条路径的口径分叉
        # （0.4.6 审核 P2-5，归入 F-10 收尾的第 3 处）：
        #
        #   ST 书 + V2 形态条目 + ``{"position": "before_char",
        #   "extensions": {"position": 4}}``
        #
        #   * 本函数旧行为 → "before_char"（因为下一行 `canonical in result`
        #     先命中，顶层值原样留下）
        #   * 运行时 ``entry_position()`` → 4（V2 形态走 extensions 优先）
        #
        # 伤害不只是「显示错」：``merge_edited_entry()`` 用
        # ``normalize_entry(original, character_book=True)`` 算原值，得到 4；
        # 用户在编辑器里提交 4 → 判为「未变」→ 一个字段都不写盘，而视图仍
        # 显示 before_char。实测结果是 2/3/4/5/6/7 这些位置**永远设不进去**，
        # 只有 0↔1 能改。
        #
        # 真实数据实测触发率 0 / 9608（V2 格式书 0 本、V2 形态条目 0 条），
        # 但用户一旦导入 V2 或混合世界书就会撞上。
        if canonical == "position" and position_from_extensions and "position" in extensions:
            # ST's convertCharacterBook() reads extensions.position
            # first, so the editor must show the same value the matcher uses.
            #
            # 但只有「能表达成数字」的扩展值才优先（P1-1）：外部工具会导出
            # ``"extensions": {"position": null}``，旧的 `"position" in extensions`
            # 判定会让 None 覆盖顶层有效的 "before_char"，运行时位置从 0 变 1。
            extension_position = extensions["position"]
            if numeric_position(extension_position) is not None:
                result[canonical] = extension_position
                continue
            # 扩展值无效（None / "" / 纯空白 / 任何被清洗掉的脏值）时必须在这里
            # 收尾（F-3）：落到下面的通用循环会把同一个无效值再拷一遍，于是
            # `result["position"] = None`，遮蔽后面 setdefault 给的
            # `"after_char"`。`normalize_entry()` 是公共入口，它的 position
            # 输出空间应当封闭在合法枚举内 —— 下一个直接读它的人不该踩坑。
            #
            # 注意：**不在这里保留**无法解析的非空字符串（如 "garbage"）。
            # 那样确实能让编辑器回显原作者输入，但会打破上面这条封闭性契约
            # （0.4.2 F-3 明确要求），而「用户填了无效值」这件事改由
            # :func:`tavern_only_signals` 直接检查原始 ``extensions`` 来提示，
            # 两边的目标都能达到（P2-8）。
            if "position" in result:
                result[canonical] = result["position"]
            continue
        if canonical in result:
            continue
        for name in names:
            if name in result:
                result[canonical] = result[name]
                break
            if name in extensions:
                # 普通 ST 条目根本不读 ``extensions.position``：第三方工具常在这个
                # 扩展字典里留无意义的残留值，回退读它会把一个完全正常的条目
                # 误标成「position 不生效」（F-10）。
                #
                # 与 ``tavern_only_signals()`` 里的 ``raw_position_invalid`` 是
                # **两处独立的口径**，都要各自守住（0.4.3 P2-9② 修的是那边）。
                # 守卫用 ``position_from_extensions``，不能直接用
                # ``character_book_entry``：书级声明为 ST 而条目本身是 V2 形态时，
                # 运行时会读扩展值，这里不读就会把两处口径拆开。
                # 用 ``continue`` 而不是 ``break``：让本别名彻底不被采纳，后面
                # 的 ``setdefault`` 才会补上符合 ST 语义的默认值。
                if canonical == "position" and not position_from_extensions:
                    continue
                result[canonical] = extensions[name]
                break
    if "key" not in result:
        result["key"] = []
    if "keysecondary" not in result:
        result["keysecondary"] = []
    if "order" not in result:
        result["order"] = 100
    if "disable" not in result and "enabled" in result:
        result["disable"] = not bool(result.get("enabled"))
    result.setdefault("uid", result.get("id", 0))
    result.setdefault("comment", "")
    result.setdefault("content", "")
    result.setdefault("constant", False)
    result.setdefault("selective", True)
    result.setdefault("selectiveLogic", 0)
    # Character Book V2 defaults to "after" in ST's importer; plain
    # World Info entries default to 0 (before).
    #
    # F-3 邻近遗漏（L-1）：顶层显式写成 ``"position": null`` 或 ``""`` 时，
    # 上面的 ``if canonical in result: continue`` 会直接放过，``setdefault``
    # 又因为键已存在而不生效，于是 ``normalize_entry()`` 吐出 ``None``/``""``。
    # 下游三个消费方（``entry_position()`` / 前端 ``positionValue()`` /
    # ``_field_is_default()``）都各自兜住了，所以没有现实故障 —— 但公共入口
    # 吐非法值是纯粹的陷阱。
    #
    # **刻意只处理 None 与空串**，不要扩大成 ``numeric_position() is None``：
    # ``merge_edited_entry()`` 承诺「无法解析的字符串不能静默丢弃，写进
    # extensions 让导出保留用户输入、编辑器下次回显」，而 ``_field_is_default()``
    # 靠这些脏值报「position 不生效」。改写成默认值会让用户既看不到自己填的
    # 值、也丢掉那条提示。
    #
    # 纯空白（``"   "``）与 None / "" 同一处理（F-17）：三者都是「用户什么
    # 都没填」，只把后两者算作未配置是纯粹的不一致。且 ``merge_edited_entry()``
    # 早已把纯空白当作「恢复默认」（见上方 position 分支），两边口径必须一致，
    # 否则编辑器保存一次就清掉的值，在只读视图里还留着一个空格串。
    #
    # 回填的默认值也必须看 ``position_from_extensions``（0.4.7 审核 P2-4）：
    # 这里原本用 ``character_book_entry``，于是「ST 书 + V2 形态条目 + 没写 position」
    # 时读路径给 0，而 ``merge_edited_entry()`` 用 ``is_v2_entry=True`` 算原值得 1
    # —— 用户提交 1 被判「未变」，磁盘一个字节都不写，读回仍然是 0。
    # 这是 0.4.4 F-10 / 0.4.6 P2-5 同一个变量的**第四处漏项**。
    #
    # 行为变更（已记入 CHANGELOG）：ST 书内混合 V2 形态且缺省 position 的条目，
    # 默认位置从 0 对齐为 1（与 V2 及写路径一致）。真实数据 0/9608 命中。
    if _position_value_is_blank(result.get("position")):
        result["position"] = "after_char" if position_from_extensions else 0
    result.setdefault("depth", 4)
    result.setdefault("role", 0)
    result.setdefault("probability", 100)
    result.setdefault("disable", False)
    result.setdefault("preventRecursion", False)
    result.setdefault("excludeRecursion", False)
    result.setdefault("delayUntilRecursion", 0)
    result.setdefault("sticky", 0)
    result.setdefault("cooldown", 0)
    result.setdefault("delay", 0)
    result.setdefault("group", "")
    result.setdefault("groupWeight", result.get("group_weight", 100))
    # ST reads these as tri-state: an explicit ``false`` differs from "not
    # configured" (which inherits the global ``group_scoring`` switch), so the
    # default must be ``None`` rather than ``False``.
    result.setdefault("groupOverride", False)
    result.setdefault("useGroupScoring", None)
    result.setdefault("scanDepth", None)
    result.setdefault("caseSensitive", None)
    result.setdefault("matchWholeWords", None)
    result.setdefault("useRegex", False)
    result.setdefault("useProbability", True)
    result.setdefault("outletName", "")
    result.setdefault("ignoreBudget", False)
    # Tavern-only fields default to "not configured" so that difference-based
    # saves never materialise them into the source JSON.
    result.setdefault("characterFilter", None)
    result.setdefault("triggers", [])
    result.setdefault("automationId", "")
    result.setdefault("vectorized", False)
    for field in _MATCH_SOURCE_KEYS:
        result.setdefault(field, False)
    # `_worldinfo_sticky_forced` 是插件内部标记，只应由 apply_timed_effects()
    # 在本次请求的私有副本上置位。外部 JSON 若自带这个键（手改 / 第三方导出），
    # 会让条目永久被当成 Sticky 强制激活。剥掉它，别让数据文件能伪造运行时状态
    # （L-4）。
    result.pop("_worldinfo_sticky_forced", None)
    return result


def freeze_value(value: Any) -> Any:
    """递归冻结容器：``dict`` → ``MappingProxyType``，``list`` → ``tuple``。

    只用于运行时只读规范化缓存（OPT-3 方案 3B）。**严禁**把结果写回源书本
    或导出结构：Python 对 ``MappingProxyType`` 做 ``copy.deepcopy()`` /
    ``json.dump()`` 会直接抛 ``TypeError``，那正是夹带它们进用户数据的后果。

    物理只读的意义：任何下游代码漏做外层浅拷贝而误写嵌套字段时，
    Python 当场报错，不会静默造成跨请求串数据。
    """
    if isinstance(value, dict):
        return MappingProxyType({key: freeze_value(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(freeze_value(item) for item in value)
    return value


def normalize_entry_frozen(
    data: dict[str, Any], character_book: bool | None = None
) -> Mapping[str, Any]:
    """返回内外全层物理只读的规范化条目模板。

    使用方必须显式 ``dict(record.data)`` 取一份当前请求私有的外层可写字典，
    再写 ``disable`` / ``constant`` / ``probability`` 等顶层标量。
    """
    return freeze_value(normalize_entry(data, character_book))


def _field_is_default(key: str, view: dict[str, Any], character_book: bool = False) -> bool:
    """Whether a noop field still holds its "not configured" value."""
    value = view.get(key)
    # 只有数字枚举型字段需要排除 bool：Python 里 `True == 1` / `False == 0`，
    # 不排的话 `position: True` 与 `position: 1`、`role: False` 与 `role: 0`
    # 会被当成同一个「默认值」，脏数据就静默逃过检测（L-9）。
    # 不能无差别排除：`vectorized` / `matchCharacterDescription` 这类字段的
    # 默认值本身就是 `False`，一刀切会把它们全报成「非默认」。
    if isinstance(value, bool) and key in ("position", "depth", "role"):
        return False
    if key == "position":
        if _position_value_is_blank(value):
            return True
        # 复用 ``numeric_position()`` 数值比对：V2 里 ``before_system``（= 1）、
        # ``" 1 "``、``"+1"`` 在运行时都等价默认 ``after_char``（= 1），枚举字符串
        # 判据会把它们误报成「position 不生效」（P2-9）。
        expected = 1 if character_book else 0
        return numeric_position(value) == expected
    if key == "depth":
        return value in (None, "", 4, "4")
    if key == "role":
        return value in (None, "", 0, "0")
    if key == "outletName":
        return not str(value or "").strip()
    if key == "characterFilter":
        if isinstance(value, dict):
            return not (value.get("isExclude") or value.get("names") or value.get("tags"))
        return not value
    if key == "automationId":
        return not str(value or "").strip()
    if key == "triggers":
        return not value
    return not value


def tavern_only_signals(
    data: dict[str, Any],
    *,
    respect_position_order: bool = False,
    character_book: bool | None = None,
) -> list[str]:
    """Return the fields that currently do not take effect for this entry.

    The key set comes from :data:`core.field_spec.TAVERN_ONLY_KEYS` (``noop``),
    plus any ``partial`` field whose feature switch is off — ``position`` is
    the only such field today. These fields are preserved and exported
    verbatim; the result is derived on demand and never written into the
    stored worldbook.

    ``character_book`` 由调用方传入书级格式。不给时只能猜单条条目的形态，
    而一条没有 ``keys`` 的 V2 常驻条目会被当成 ST 条目 —— 它的默认位置本是
    ``after_char``，误判后就会被报成「position 不生效」的假阳性（P2-2）。
    """
    if not isinstance(data, Mapping):
        return []
    # 修 P2-1（0.4.8 审核）：这里原本写 ``bool(character_book)``，与
    # :func:`normalize_entry` 的「书级或形态」分叉了。
    #
    # 于是同一条「ST 书里的 V2 形态条目」会得到两个答案：
    #   * ``normalize_entry(data, character_book=False)`` 内部按形态判为 V2，
    #     缺省位置回填成 ``after_char``（数值 1）
    #   * 下面 ``_field_is_default(..., character_book=is_v2=False)`` 期望 0
    #   => 1 != 0，误报「position 不生效」；反之亦然。
    effective_v2 = entry_uses_v2_vocabulary(data, character_book)
    view = normalize_entry(data, character_book=effective_v2)
    keys = list(TAVERN_ONLY_KEYS)
    if not respect_position_order:
        keys.extend(PARTIAL_KEYS)
    # ``normalize_entry()`` 会把无法解析的 ``extensions.position``（如
    # "garbage" / True / 3.5 / []）归一成默认值，于是 ``_field_is_default()``
    # 认为「没配过」而不予提示。用户明明填了东西却被静默丢弃，无从发现（P2-8 / P2-9）。
    # 这里直接看 V2 原始 extensions：填了非空（保留 None/空白作为未配置，不破坏 F-3
    # 回退顶层契约）但解析不出数字，就一定算「不生效」。仅对 V2 生效：普通 ST 条目
    # 本就不读 extensions.position，不能因第三方扩展残留误报（P2-9 回归修复）。
    raw_position_invalid = False
    raw_extensions = data.get("extensions")
    if effective_v2 and isinstance(raw_extensions, Mapping) and "position" in raw_extensions:
        probe = raw_extensions["position"]
        is_empty = probe is None or (isinstance(probe, str) and not probe.strip())
        if not is_empty and numeric_position(probe) is None:
            raw_position_invalid = True
    return [
        key
        for key in dict.fromkeys(keys)
        if not _field_is_default(key, view, character_book=effective_v2)
        or (key == "position" and raw_position_invalid)
    ]


def merge_edited_entry(original: dict[str, Any], edited: dict[str, Any], character_book: bool = False) -> dict[str, Any]:
    """Merge canonical editor fields into the original entry vocabulary.

    Unknown keys/extensions are retained. Character Book V2's known extension
    values are written back using its snake_case extension names.

    Plain ST entries keep their original field shape: a field is only
    written when it already existed in the source entry or when the editor
    really changed it. Editor-only normalisation defaults are therefore not
    materialised into the exported JSON, while unknown fields stay untouched.
    """
    # 兼容 OPT-3 的冻结视图：`_normalized_cache` 里的对象内外层都是
    # ``MappingProxyType`` / ``tuple``，``copy.deepcopy()`` 碰到直接抛
    # ``TypeError: cannot pickle 'mappingproxy' object``。清早用 ``_thaw()``
    # 转成普通结构，而不是让异常冒到保存接口变成 500（L-8）。
    try:
        result = copy.deepcopy(original)
    except TypeError:
        result = _thaw(original)
    # API 传过来的 dict 已经解析完成，``request.json()`` 用的是宽松解析，
    # 所以 ``NaN`` / ``Infinity`` 能直接进来。不清洗的话它们会一路漂到
    # ``dumps_export()`` 才抛 ``ValueError``，导出的整个请求 500（P2-5）。
    edited = sanitize_non_finite(copy.deepcopy(edited))
    if not entry_uses_v2_vocabulary(result, character_book):
        original_view = normalize_entry(original)
        for field, value in edited.items():
            if field == "uid":
                # Internal identifier; the wrapper manages it separately.
                continue
            if field in result:
                result[field] = value
                continue
            if original_view.get(field) == value:
                continue
            result[field] = value
        return result

    # Character Book V2 core fields.
    #
    # ``is_v2_entry`` covers the case where the source container is not a book
    # but individual entries are V2-shaped (``keys`` / ``secondary_keys`` /
    # ``insertion_order``). Only checking ``character_book`` there would skip
    # difference-based save and materialise all ~30 normalisation defaults into
    # ``extensions``; only checking ``keys`` would miss an entry that carries
    # just ``insertion_order`` and write an ST-style ``order`` next to it（P2-5）。
    is_v2_entry = entry_uses_v2_vocabulary(result, character_book)
    for canonical, target in (("key", "keys"), ("keysecondary", "secondary_keys"), ("order", "insertion_order")):
        if canonical in edited:
            result[target] = edited[canonical]
            # 混合 V2 条目可能同时带顶层 ST 同义键；normalize_entry() 是
            # 「顶层优先，再回退 V2 键」，所以只写目标键不论用，顶层旧值仍会
            # 速蔽编辑结果（P1-3）。只清用户实际编辑过的字段。
            if is_v2_entry:
                result.pop(canonical, None)
    if "disable" in edited:
        result["enabled"] = not bool(edited.get("disable"))
        if is_v2_entry:
            # 残留的 ST 字段会让导出的 JSON 同时带 enabled: true 与 disable: true，
            # 而 entry_disabled() / normalize_entry() 都是 disable 优先 —— 用户点了
            # 启用、保存也「成功」，条目却仍然是禁用的。与 set_entry_disabled()
            # 保持一致：写 V2 的 enabled 时一律清掉这个字段。
            result.pop("disable", None)
    elif "enabled" in edited:
        result["enabled"] = bool(edited.get("enabled"))
        if is_v2_entry:
            result.pop("disable", None)
    elif is_v2_entry and "enabled" in result and "disable" in result:
        # 两者共存且用户没改启用状态：V2 里 enabled 是权威字段，
        # 清掉 disable 避免后续读取口径不一致（P2-11）。
        result.pop("disable", None)
    # Character Book V2 uses ``id`` rather than the ST World Info ``uid``.
    #
    # 只在**新建**（``original`` 为空）时才写标识。编辑已有条目时 ``uid`` /
    # ``id`` 是稳定身份，前端惯例总是把它一并回传，把它写回 ``result`` 会造成：
    #   * V2 混合条目（同含 uid 与 id）把包装层的去重后缀 ``"0#2"`` 写进源
    #     JSON，原标识被篡改（P2-9）；
    #   * 标识本身可被请求体静默改写，进而造出重复 UID 或把编辑变成新增。
    if "uid" in edited and not original:
        if "uid" in result:
            result["uid"] = edited["uid"]
        elif "id" in result:
            result["id"] = edited["uid"]
        elif character_book:
            result["id"] = edited["uid"]
        else:
            result["uid"] = edited["uid"]
    for field in ("comment", "content", "constant", "selective"):
        if field in edited:
            result[field] = edited[field]

    # ``extensions`` 可能被第三方导出写成数组 / 字符串 / null。不先判类型
    # 就直接 ``ext[...] = ...`` 会抛 TypeError，整个编辑保存变成 500（P1-4）。
    # 非字典就当作空：与 normalize_entry() 的容错口径一致。
    raw_ext = result.get("extensions")
    ext = copy.deepcopy(raw_ext) if isinstance(raw_ext, dict) else {}
    # P2-1：``original_normalized`` 也必须透传 V2 标志。否则无 keys 的 V2 常驻
    # 条目会被当成 ST 条目，默认位置算成 0（before），与用户实际提交的
    # ``after_char`` 不等，于是把正常的默认值物化进源 JSON。
    original_normalized = normalize_entry(original, character_book=is_v2_entry) if is_v2_entry else {}

    # Character Book V2 defines these fields at entry level. Preserve the
    # original storage shape when a compatible extension alias was used.
    if is_v2_entry and "caseSensitive" in edited:
        value = edited["caseSensitive"]
        had_ext_alias = "caseSensitive" in ext or "case_sensitive" in ext
        original_value = original_normalized.get("caseSensitive")

        if value is None:
            # 传 None = 继承全局。三处存储任一残留都会让旧值「复活」，必须全清
            # （P1-3 场景 2：只清 result 会让 extensions.case_sensitive 生效）。
            result.pop("caseSensitive", None)
            result.pop("case_sensitive", None)
            ext.pop("caseSensitive", None)
            ext.pop("case_sensitive", None)
        elif "case_sensitive" in result:
            # 顶层蛇形已经是权威存储，就地更新，并清掉优先级更高的顶层驼峰
            # （P1-3 场景 1：不清的话 normalize_entry() 会读回旧驼峰值）。
            result.pop("caseSensitive", None)
            ext.pop("caseSensitive", None)
            # extensions 里的同名旧值也要清：否则导出的 JSON 会同时带
            # `case_sensitive: true` 与 `extensions.case_sensitive: false`
            # 这对互相矛盾的值，别人读这个文件时行为取决于读哪一处（L-6）。
            ext.pop("case_sensitive", None)
            result["case_sensitive"] = bool(value)
        elif had_ext_alias:
            # 第三方导出把开关放在 extensions：原地迁移成蛇形，保持原有形状。
            result.pop("caseSensitive", None)
            ext.pop("caseSensitive", None)
            ext["case_sensitive"] = bool(value)
        elif value != original_value:
            # 顶层驼峰（混合条目遗留）或无任何存储位：写规范顶层蛇形字段。
            # 只在与原值不同时写，避免每次保存都把默认值物化进源 JSON。
            result.pop("caseSensitive", None)
            ext.pop("caseSensitive", None)
            result["case_sensitive"] = bool(value)

    if is_v2_entry and "position" in edited:
        value = edited["position"]
        original_position = original_normalized.get("position")
        new_numeric = numeric_position(value)
        original_numeric = numeric_position(original_position)
        # 语义未变（原始 after_char、用户提交等价的 1）→ 什么都不写。
        # 旧代码用 `value != original_position` 直接比原始值，类型不同（1 vs
        # "after_char"）就判成「改过」，把默认值物化进源 JSON（P1-2 场景 4）。
        # 原书 ``extensions.position`` 是脏值（如 ``"garbage"``）时**不能**判
        # 「未变」（F-5）。脏值被 ``normalize_entry()`` 归一成默认值，于是
        # ``original_numeric`` 也是默认值，用户提交同一个数字就会落进下面的
        # ``elif unchanged: pass``，脏值永远留在文件里 —— 编辑器里看着改好了，
        # 磁盘上没动。让它走后面的写入分支，保存动作才能真正清掉它。
        raw_ext_position = ext.get("position")
        has_invalid_ext_position = (
            "position" in ext
            and not _position_value_is_blank(raw_ext_position)
            and numeric_position(raw_ext_position) is None
        )
        unchanged = (
            not has_invalid_ext_position
            and new_numeric is not None
            and original_numeric is not None
            and new_numeric == original_numeric
        )

        if value is None or (isinstance(value, str) and not value.strip()):
            # 「恢复默认」：两处存储都必须清干净。只清一处会让另一处的旧值
            # 复活——顶层字符串挡不住 extensions，反过来也一样（P1-2 场景 1/2/3）。
            #
            # 空串与纯空白必须和 None 走同一条路（F-2 / P1-2）：旧写法只判
            # `value == ""`，纯空白 `"   "` 会落进下方分支写成 `extensions.position="   "`
            # 并残留顶层旧值。
            ext.pop("position", None)
            result.pop("position", None)
        elif unchanged:
            pass
        elif "position" in ext:
            # extensions.position 是权威存储，能表达成数字就写数字：酒馆的
            # convertCharacterBook() 只认数字枚举，写成字符串会让位置解析失败。
            ext["position"] = new_numeric if new_numeric is not None else value
            # 顶层若还留着旧的字符串位置，必须同步写过去。
            #
            # 否则同一条目里 ext.position=1（after_char）与顶层
            # position="before_char" 共存：运行时读 ext（正确），但第三方
            # 工具只读顶层就得到相反的位置，导出的 JSON 自相矛盾（P2-8）。
            if "position" in result:
                if new_numeric == 0:
                    result["position"] = "before_char"
                elif new_numeric == 1:
                    result["position"] = "after_char"
                else:
                    # 2..7 或无法解析的值都无法用 V2 顶层字符串表达，清掉旧值。
                    result.pop("position", None)
        elif isinstance(result.get("position"), str):
            if isinstance(value, str) and value in _V2_STRING_POSITIONS:
                result["position"] = value
            elif new_numeric == 0:
                result["position"] = "before_char"
            elif new_numeric == 1:
                result["position"] = "after_char"
            elif new_numeric is not None:
                # 2..7 无法用 V2 顶层字符串表达，落到 extensions.position，
                # 同时必须清理顶层旧字符串，否则导出自相矛盾（P1-2）。
                ext["position"] = new_numeric
                result.pop("position", None)
            else:
                # 无法解析的字符串（如 "garbage"）写进 extensions，同时清理顶层旧值，
                # 否则 normalize_entry() 因 ext 无效而回退读顶层，旧位置静默复活（P1-2）。
                ext["position"] = value
                result.pop("position", None)
        else:
            if isinstance(value, str) and value in _V2_STRING_POSITIONS:
                result["position"] = value
            elif new_numeric is not None:
                ext["position"] = new_numeric
                result.pop("position", None)
            else:
                ext["position"] = value
                result.pop("position", None)

    extension_map = V2_EXTENSION_MAP
    for canonical, target in extension_map.items():
        if canonical in edited:
            if is_v2_entry and canonical in {"position", "caseSensitive"}:
                continue
            value = edited[canonical]
            # normalize_entry() supplies UI defaults for absent fields. Do not
            # materialize those defaults into V2 extensions unless the user
            # changed the value or the extension already existed.
            if is_v2_entry and target not in ext and value == original_normalized.get(canonical):
                continue
            if value is None:
                ext.pop(target, None)
            else:
                ext[target] = value
            # 清掉同义驼峰旧别名：否则 normalize_entry() 读到旧值，
            # 用户的修改就静默失效了（P1-11）。
            if canonical != target:
                ext.pop(canonical, None)
            # ``selectiveLogic`` 的 target 与 canonical 同名，但历史导出里还有
            # 蛇形 ``selective_logic`` 别名。留着它会有两个后果：导出文件同时
            # 含两个键；传 None 时旧蛇形值「复活」（P2-4）。
            for alias in _EXTRA_EXT_ALIASES.get(canonical, ()):
                ext.pop(alias, None)
            # 混合 V2 条目还可能把 ST 规范键直接放在**顶层**（第三方导出常见）。
            # normalize_entry() 的读取顺序是「顶层优先，再回退 extensions」，
            # 所以只清 extensions 里的别名不够 —— 顶层那份旧值仍会遮蔽编辑
            # 结果（F-3）。
            #
            # 顶层必须同时清 canonical（驼峰）、target（蛇形）与额外别名：
            # normalize_entry() 的别名表里，`extension_map` 有 21 个 target 与
            # canonical 不同名（group_weight / scan_depth / prevent_recursion /
            # use_probability …）。第三方导出把这些字段写在条目顶层时，只清
            # canonical 会让顶层蛇形旧值继续遮蔽 —— 用户改完保存，读回来还是旧值
            # （P1-1）。
            #
            # 只在这个循环内清：`canonical in edited` 保证这个字段用户确实动过，
            # 不会误删用户没碰过的顶层数据。
            if is_v2_entry:
                result.pop(canonical, None)
                if target != canonical:
                    result.pop(target, None)
                for alias in _EXTRA_EXT_ALIASES.get(canonical, ()):
                    result.pop(alias, None)
    if ext or "extensions" in result:
        result["extensions"] = ext
    return result
