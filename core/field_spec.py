"""Declarative field metadata for ST World Info entries.

This table is the single source of truth for two questions:

1. Which part of the editor a field belongs to (``section``).
2. Whether AstrBot actually executes the field (``effect``).

``effect="live"``    - the field changes activation, ordering, scope or output.
``effect="partial"`` - the field only has a reduced meaning. Currently used by
                       ``position``, which can only reorder entries inside the
                       single injected block when ``respect_position_order``
                       is enabled.
``effect="noop"``    - the field is preserved and exported verbatim, but this
                       plugin never executes it. The UI labels it 不生效 and
                       the entry/book gets a 酒馆专用 marker.

Signals are **derived from the effect**: every ``noop`` field counts, and
``partial`` fields opt in through ``respect_position_order`` inside
``tavern_only_signals(data, respect_position_order=...)``. There is no separate
per-field marker to keep in sync.

The table is exposed to the Plugin View through the ``fields`` Web API so the
frontend can derive its badges instead of hard-coding a second list. Flipping a
field between effects therefore only requires editing this file.
"""
from __future__ import annotations

from typing import Any

SECTIONS = ("basic", "trigger", "live", "tavern")
EFFECTS = ("live", "partial", "noop")

# ``default`` is the value that must be treated as "not configured" when the UI
# decides whether an entry really relies on a noop field.
FIELD_SPECS: tuple[dict[str, Any], ...] = (
    # --- basic ---------------------------------------------------------
    {"key": "comment", "section": "basic", "effect": "live", "type": "string",
     "default": "", "label": "备注 / 标题"},
    {"key": "key", "section": "basic", "effect": "live", "type": "list",
     "default": [], "label": "主关键词"},
    {"key": "keysecondary", "section": "basic", "effect": "live", "type": "list",
     "default": [], "label": "辅助关键词"},
    {"key": "constant", "section": "basic", "effect": "live", "type": "bool",
     "default": False, "label": "常驻"},
    {"key": "disable", "section": "basic", "effect": "live", "type": "bool",
     "default": False, "label": "启用"},
    {"key": "order", "section": "basic", "effect": "live", "type": "int",
     "default": 100, "label": "顺序"},
    {"key": "probability", "section": "basic", "effect": "live", "type": "int",
     "default": 100, "label": "概率"},
    # --- trigger -------------------------------------------------------
    {"key": "selectiveLogic", "section": "trigger", "effect": "live", "type": "int",
     "default": 0, "label": "触发逻辑"},
    {"key": "selective", "section": "trigger", "effect": "live", "type": "bool",
     "default": True, "label": "辅助关键词筛选"},
    {"key": "group", "section": "trigger", "effect": "live", "type": "string",
     "default": "", "label": "包含组"},
    {"key": "groupWeight", "section": "trigger", "effect": "live", "type": "int",
     "default": 100, "label": "组权重"},
    {"key": "groupOverride", "section": "trigger", "effect": "live", "type": "bool",
     "default": False, "label": "组内按顺序优先"},
    {"key": "useGroupScoring", "section": "trigger", "effect": "live", "type": "bool|null",
     "default": None, "label": "按命中数评分"},
    {"key": "useProbability", "section": "trigger", "effect": "live", "type": "bool",
     "default": True, "label": "使用概率"},
    {"key": "scanDepth", "section": "trigger", "effect": "live", "type": "int|null",
     "default": None, "label": "扫描深度"},
    {"key": "matchWholeWords", "section": "trigger", "effect": "live", "type": "bool|null",
     "default": None, "label": "整词匹配"},
    {"key": "caseSensitive", "section": "trigger", "effect": "live", "type": "bool|null",
     "default": None, "label": "区分大小写"},
    {"key": "useRegex", "section": "trigger", "effect": "live", "type": "bool",
     "default": False, "label": "正则匹配"},
    # --- live (advanced) ----------------------------------------------
    {"key": "preventRecursion", "section": "live", "effect": "live", "type": "bool",
     "default": False, "label": "禁止继续递归"},
    {"key": "excludeRecursion", "section": "live", "effect": "live", "type": "bool",
     "default": False, "label": "不可被递归触发"},
    {"key": "delayUntilRecursion", "section": "live", "effect": "live", "type": "int",
     "default": 0, "label": "延迟到递归层级"},
    {"key": "sticky", "section": "live", "effect": "live", "type": "int",
     "default": 0, "label": "Sticky"},
    {"key": "cooldown", "section": "live", "effect": "live", "type": "int",
     "default": 0, "label": "Cooldown"},
    {"key": "delay", "section": "live", "effect": "live", "type": "int",
     "default": 0, "label": "Delay"},
    {"key": "ignoreBudget", "section": "live", "effect": "live", "type": "bool",
     "default": False, "label": "忽略预算"},
    # --- tavern only (preserved, never executed) -----------------------
    {"key": "position", "section": "tavern", "effect": "partial", "type": "position",
     "default": 0, "v2": "position", "label": "插入位置"},
    {"key": "depth", "section": "tavern", "effect": "noop", "type": "int",
     "default": 4, "v2": "depth", "label": "深度"},
    {"key": "role", "section": "tavern", "effect": "noop", "type": "int",
     "default": 0, "v2": "role", "label": "角色"},
    {"key": "outletName", "section": "tavern", "effect": "noop", "type": "string",
     "default": "", "v2": "outlet_name", "label": "Outlet 名称"},
    {"key": "characterFilter", "section": "tavern", "effect": "noop", "type": "object",
     "default": None, "v2": "character_filter", "label": "角色过滤器"},
    {"key": "triggers", "section": "tavern", "effect": "noop", "type": "list",
     "default": [], "v2": "triggers", "label": "触发类型"},
    {"key": "automationId", "section": "tavern", "effect": "noop", "type": "string",
     "default": "", "v2": "automation_id", "label": "Automation ID"},
    # 0.6.0 起 `vectorized` 是**真实生效**的字段：只有勾选它的条目才会被
    # 建向量索引并参与语义召回（未禁用、非常驻为前提）。与 SillyTavern 的默认
    # 口径一致 —— 那里「按词条开关」也是默认模式，全库统一向量化要显式开。
    #
    # 它必须放在 `live` 区：`effect` 改成 `live` 只是不再显示「不生效」小标签，
    # 但若 `section` 仍为 `tavern`，它就会留在底部那个挂着「酒馆专用字段，
    # 不在 AstrBot 侧生效」横幅的折叠区里 —— 用户看到的是「一个真正生效的
    # 核心开关藏在声明不生效的区域」，比单纯缺标签更容易误导。
    {"key": "vectorized", "section": "live", "effect": "live", "type": "bool",
     "default": False, "v2": "vectorized", "label": "向量化标记"},
    {"key": "matchCharacterDescription", "section": "tavern", "effect": "noop", "type": "bool",
     "default": False, "v2": "match_character_description", "label": "匹配角色描述"},
    {"key": "matchCharacterPersonality", "section": "tavern", "effect": "noop", "type": "bool",
     "default": False, "v2": "match_character_personality", "label": "匹配角色性格"},
    {"key": "matchScenario", "section": "tavern", "effect": "noop", "type": "bool",
     "default": False, "v2": "match_scenario", "label": "匹配场景"},
    {"key": "matchPersonaDescription", "section": "tavern", "effect": "noop", "type": "bool",
     "default": False, "v2": "match_persona_description", "label": "匹配用户人设"},
    {"key": "matchCharacterDepthPrompt", "section": "tavern", "effect": "noop", "type": "bool",
     "default": False, "v2": "match_character_depth_prompt", "label": "匹配角色深度提示"},
    {"key": "matchCreatorNotes", "section": "tavern", "effect": "noop", "type": "bool",
     "default": False, "v2": "match_creator_notes", "label": "匹配作者注释"},
)

SPEC_BY_KEY: dict[str, dict[str, Any]] = {spec["key"]: spec for spec in FIELD_SPECS}

TAVERN_ONLY_KEYS: tuple[str, ...] = tuple(
    spec["key"] for spec in FIELD_SPECS if spec["effect"] == "noop"
)

# Fields that only work when a feature switch is enabled.
PARTIAL_KEYS: tuple[str, ...] = tuple(
    spec["key"] for spec in FIELD_SPECS if spec["effect"] == "partial"
)

# Field name used inside a Character Book V2 ``extensions`` object.
# 由 FIELD_SPECS 自动派生，仅覆盖编辑器展示用的 tavern 专用字段（真子集，非独立维护表）；
# 完整运行时字段的 V2 扩展别名映射见 core/parser.py 的 V2_EXTENSION_MAP。
V2_EXTENSION_KEYS: dict[str, str] = {
    spec["key"]: spec["v2"] for spec in FIELD_SPECS if spec.get("v2")
}


def field_spec_payload() -> dict[str, Any]:
    """Serialisable metadata for the Plugin View."""
    return {
        "sections": list(SECTIONS),
        "effects": list(EFFECTS),
        "partialKeys": list(PARTIAL_KEYS),
        "fields": [
            {
                "key": spec["key"],
                "section": spec["section"],
                "effect": spec["effect"],
                "type": spec["type"],
                "label": spec["label"],
            }
            for spec in FIELD_SPECS
        ],
    }
