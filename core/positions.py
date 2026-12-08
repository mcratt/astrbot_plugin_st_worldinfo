"""Position resolution and block ordering for the single injected text block.

AstrBot exposes one dynamic-context slot, so ST's eight insertion
points cannot be reproduced. What this module can do is keep the *relative*
order inside that one block faithful to the position values, which is what
``respect_position_order`` enables.

Important: this is not prompt-slot parity.

- ``position`` only reorders entries within the block;
- ``depth`` / ``role`` still do nothing;
- ``position=7`` (Outlet) entries are skipped, because the plugin never parses
  ``{{outlet::Name}}`` macros and ST does not inject those entries
  automatically either.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable

from .parser import (
    V2_BOOK_FORMATS,
    entry_uses_v2_vocabulary,
    numeric_position,
    safe_float as _safe_float,
    safe_int as _safe_int,
)

# ST ``world_info_position``.
POSITION_BEFORE = 0
POSITION_AFTER = 1
POSITION_AN_TOP = 2
POSITION_AN_BOTTOM = 3
POSITION_AT_DEPTH = 4
POSITION_EM_TOP = 5
POSITION_EM_BOTTOM = 6
POSITION_OUTLET = 7

# Linearisation used inside the single injected block. Each ST position keeps
# its own bucket so "before/after example messages" and "top/bottom of Author's
# Note" stay distinguishable instead of interleaving by order.
POSITION_BUCKETS: dict[int, int] = {
    POSITION_BEFORE: 0,
    POSITION_AFTER: 1,
    POSITION_EM_TOP: 2,
    POSITION_EM_BOTTOM: 3,
    POSITION_AN_TOP: 4,
    POSITION_AN_BOTTOM: 5,
    POSITION_AT_DEPTH: 6,
}

# Values outside the ST enum. ST's final ``switch`` has an
# empty ``default`` branch, so such entries never reach the prompt; the plugin
# mirrors that by dropping them when positional ordering is enabled.
UNKNOWN_POSITION_BUCKET = 7
OUTLET_BUCKET = 8

# ``convertCharacterBook()`` maps ``before_char`` to 0 and everything else to 1.
# ``before_system`` is not part of the V2 spec and falls into the ``after``
# branch, and a missing position also defaults to ``after``.
#
# 这里原本还有一张 ``V2_POSITION_MAP``（3 个字符串 → 0/1）。已删：
# ``numeric_position()`` 认得全部 3 个字符串与所有整数形态，任何能命中那张表
# 的值都会在它那里提前返回，所以表恒不可达（穷举 23 种取值：fallback 分支
# 产出非默认值 0 次）。留着它等于在 ``numeric_position()`` 之外维护第二份
# position 判据，正是 P2-3 要求消灭的东西。
V2_DEFAULT_POSITION = POSITION_AFTER


def entry_position(entry: dict[str, Any], character_book: bool = False) -> int:
    """Return the effective ST position for one entry.

    Character Book V2 entries prefer ``extensions.position`` over the top-level
    string ``position``, matching ``convertCharacterBook()`` in ST.

    判定口径必须与 :func:`core.parser.numeric_position` 一致（P2-3）：那个函数
    认得 ``"before_char"`` / ``"after_char"`` / ``"before_system"`` 这类字符串，
    而本函数旧写法只认数字（当时另有一个 ``_as_int`` 私有助手，已在 C-1 清理中
    删除），于是
    ``{"position": "after_char", "extensions": {"position": "before_char"}}``
    在编辑器里算 0、在匹配引擎里算 1。现在两处共用同一实现。
    """
    if not isinstance(entry, Mapping):
        return V2_DEFAULT_POSITION if character_book else POSITION_BEFORE

    # 判定口径统一走 :func:`core.parser.entry_uses_v2_vocabulary`（0.4.9 收口）。
    #
    # 旧写法只看书级声明，于是「ST 书 + V2 形态条目」在这里读不到
    # ``extensions.position``，而 ``normalize_entry()`` 读得到 —— 同一个条目在
    # 两处算出不同位置（前者 0、后者 4）。同一类缺陷已复发 6 次，本处是第 6 个
    # 也是最后一个消费方。真实语料 0 / 9608 命中，所以修的是口径而非现存故障。
    if entry_uses_v2_vocabulary(entry, character_book):
        extensions = entry.get("extensions")
        if isinstance(extensions, Mapping):
            extension_value = numeric_position(extensions.get("position"))
            if extension_value is not None:
                return extension_value
        raw = entry.get("position")
        numeric = numeric_position(raw)
        if numeric is not None:
            return numeric
        # 走到这里说明 ``numeric_position()`` 认不出。它已覆盖 ``before_char`` /
        # ``after_char`` / ``before_system`` 与全部整数形态，所以剩余取值
        # （``None`` / 空白 / 脏字符串 / 非整浮点 / 容器）一律按 V2 缺省。
        return V2_DEFAULT_POSITION

    numeric = numeric_position(entry.get("position"))
    return POSITION_BEFORE if numeric is None else numeric


def position_bucket(position: int) -> int:
    """Map a position value to its bucket inside the injected block."""
    if position == POSITION_OUTLET:
        return OUTLET_BUCKET
    return POSITION_BUCKETS.get(position, UNKNOWN_POSITION_BUCKET)


def order_block(
    activated: list[dict[str, Any]],
    book_formats: dict[str, str],
    *,
    enabled: bool,
    skip_outlets: bool = True,
    on_skip: Callable[[str, dict[str, Any], int], None] | None = None,
) -> list[dict[str, Any]]:
    """Reorder activated entries for presentation inside the block.

    ``enabled=False`` returns the input untouched so the historical output
    order stays byte-identical. When enabled, entries are sorted by
    ``(position bucket, order, -activation_index)``. Outlet entries and entries
    with a position outside ST's enum are dropped, matching the empty
    ``default`` branch of ST's final render switch.
    """
    if not enabled:
        return list(activated)

    # 这里拿到的是 ``{book_id: format_str}`` 映射而不是书本字典，所以只能用
    # 常量比对，不能调 ``is_v2_book()``。仍然是同一份事实源。
    character_book_ids = {
        # 统一 str()：调用方给的 key 可能是 int，而下面是用
        # ``str(item.get("book_id"))`` 去比的，不归一就永远匹配不上（S-6）。
        str(book_id)
        for book_id, fmt in (book_formats or {}).items()
        if str(fmt or "") in V2_BOOK_FORMATS
    }

    prepared: list[tuple[tuple[int, int, float, int], dict[str, Any]]] = []
    for item in activated:
        # ``entry`` 可能被外部构造成非 Mapping 的真值（如字符串），
        # 直接传进 `entry_position()` 之前要归位，否则 `.get()` 抛
        # AttributeError 把整轮排序搞崩（L-8）。
        raw_entry = item.get("entry")
        entry = raw_entry if isinstance(raw_entry, Mapping) else {}
        is_character_book = str(item.get("book_id")) in character_book_ids
        position = entry_position(entry, is_character_book)
        if skip_outlets and position == POSITION_OUTLET:
            if on_skip:
                on_skip("outlet", item, position)
            continue
        bucket = position_bucket(position)
        if bucket == UNKNOWN_POSITION_BUCKET:
            if on_skip:
                on_skip("unknown_position", item, position)
            continue
        # 0 是合法的 order（ST UI 可产生），只有缺省 / None / 空串才用默认值。
        # 非有限值（Infinity / NaN）同样回退：直接 ``float()`` 不抛错，但 ``inf``
        # 会把条目永久顶到最前，``nan`` 则让 ``sort`` 失去传递性（F-2）。
        order = _safe_float(entry.get("order", 100), 100.0)
        activation_index = _safe_int(item.get("activation_index", 0), 0)
        # ``source_rank`` 由 matcher 写入（insertion_strategy 的来源桶）。
        # 默认 ``evenly`` 下恒为 0，因此这里与加该字段前逐字一致。
        # 必须与 ``core/matcher.py::prompt_order_key`` 同口径，否则开关打开后
        # 块内顺序与预算竞争顺序会分叉。
        source_rank = _safe_int(item.get("source_rank", 0), 0)
        key = (bucket, source_rank, order, -activation_index)
        prepared.append((key, item))

    prepared.sort(key=lambda pair: pair[0])
    return [item for _key, item in prepared]
