"""AstrBot ST WorldInfo plugin."""
from __future__ import annotations

import asyncio
import copy
import functools
import json
import math
import random
import time
import uuid
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api.event import AstrMessageEvent, filter
try:
    from astrbot.api import AstrBotConfig
except ImportError:  # pragma: no cover - type-only fallback for isolated tests
    AstrBotConfig = Any  # type: ignore[misc,assignment]
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star
from astrbot.api.web import error_response, file_response, json_response, request
try:
    from astrbot.api.web import PluginUploadFile
except ImportError:  # Older supported AstrBot releases may not re-export this class.
    PluginUploadFile = None  # type: ignore[assignment,misc]

try:
    from astrbot.api.agents import TextPart
except ImportError:  # AstrBot versions before the public agents API export.
    from astrbot.core.agent.message import TextPart  # type: ignore

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
except ImportError:  # pragma: no cover - compatibility fallback
    get_astrbot_plugin_data_path = None

from .core.parser import (
    V2_BOOK_FORMATS,
    dumps_export,
    entry_disabled,
    is_v2_book,
    merge_edited_entry,
    new_worldbook,
    normalize_entry,
    parse_worldbook,
    safe_int,
    safe_nonneg_int,
    set_entry_disabled,
)
from .core.exporter import safe_archive_name, write_export_zip
from .core.field_spec import field_spec_payload
from .core.runtime import (
    advance_message_clock,
    apply_timed_effects,
    build_scan_segments,
    count_context_messages,
    count_visible_messages,
    resolve_name_mode,
    run_activation,
)
from .core.matcher import (
    configure_regex_cache,
    regex_engine_info,
    required_scan_depth,
)
from .core.positions import entry_position, order_block
from .core.storage import (
    BOOK_NAME_MAX_LEN,
    DEFAULT_SETTINGS,
    PERSONA_MODE_SELECTED,
    DamagedFileError,
    WorldInfoStore,
    book_applies_to_target,
    safe_id,
)

PLUGIN_NAME = "astrbot_plugin_st_worldinfo"
MAX_IMPORT_MB = 100
MAX_BATCH_EXPORT = 200
# 批量接口的数组长度上限（0.4.6 L-2）。批量路由会逐项查盘，没有上限时
# 一个 5 万条合法 ID 的请求能在事件循环上跑很久（每次都要 stat + 读 JSON）。
# 取值远高于真实使用（单库 39 本、单书最大 1947 条），只用来拦住异常请求。
MAX_BULK_BOOK_IDS = 2000
MAX_BULK_ENTRY_UIDS = 20000
# 副本默认名的后缀。后端不持有 i18n 词表（书数据本来就用中文兜底名），
# 但前端 `lib.copyName` 的中文模板必须与它一致 —— 两边都由
# `tests/test_book_actions.py` 的 `test_copy_suffix_matches_between_frontend_and_backend` 钉住。
COPY_NAME_SUFFIX = "（副本）"
# Generated export files are disposable; prune them so the data directory does
# not grow without bound when users export repeatedly.
EXPORT_RETENTION_SECONDS = 3600
# exports/ 的总容量上限。单本导出可能是几百 MB（整份 source_document），
# 只靠保留时长在频繁导出时会把磁盘吃满。
EXPORT_DIR_MAX_BYTES = 512 * 1024 * 1024
STORAGE_NAMESPACE = "worldinfo"

# AstrBot uses this exact mixed-case literal to mean "this conversation
# explicitly has no persona" (``astrbot/core/persona_mgr.py:155`` 与 ``:196``)。
# 全仓只有这两处，没有 ``"[%NONE]"`` 这种写法 —— 写成全大写会让判断永不命中，
# 于是声明要返回 None 的路径实际不可达，故障方式是「世界书静默不触发」。
_NO_PERSONA_SENTINEL = "[%None]"


def _is_no_persona(value: str) -> bool:
    """True when ``value`` is AstrBot's explicit no-persona sentinel.

    只认哨兵字面量，**不**把普通字符串 ``"none"`` 当哨兵 —— 那是合法的自定义
    人格名，误判会让叫 ``none`` 的人格永远绑不上书。

    比较走 ``casefold()``：字面量没有兼容承诺，AstrBot 改过大小写约定，
    大小写不敏感可以让这条判断在版本间更稳。
    """
    return bool(value) and value.casefold() == _NO_PERSONA_SENTINEL.casefold()



def _user_input_errors(handler):
    """Turn user-input failures into 4xx instead of an unhandled 500.

    ``WorldInfoStore`` validates ids with :func:`safe_id`, which raises
    ``ValueError``. A handler that passes ``?id=`` (empty or with illegal
    characters) straight through would surface as HTTP 500 plus a traceback in
    the log, even though the request itself was simply malformed.

    ``DamagedFileError`` subclasses ``ValueError``, so it must be handled first
    to keep its 409 ``DAMAGED_FILE`` contract.
    """

    @functools.wraps(handler)
    async def wrapper(self, *args, **kwargs):
        try:
            return await handler(self, *args, **kwargs)
        except DamagedFileError as exc:
            return self._damaged_error_response(exc)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        except OSError as exc:
            # 磁盘满 / 权限不足 / 目录被删：这些不是用户输入错，但也**不能**
            # 让异常裸冒到 Web 框架 —— ``str(OSError)`` 带宿主机绝对路径，
            # 而框架默认响应会把整份 traceback 回给浏览器（F-14 / 0.4.6 P2-2）。
            # 一处兜底覆盖全部写路由，避免每个 handler 各写一份。
            self.logger.exception(
                "WorldInfo: storage I/O error in %s", handler.__name__
            )
            return _safe_server_error("操作失败", exc)

    return wrapper


def _reject_oversized(value: Any, limit: int, label: str):
    """批量接口的数组长度上限；超限返回 400 响应，否则返回 ``None``。

    只拦**已确认是 list** 的入参，类型错误仍由调用方自己的分支报。
    """
    if isinstance(value, list) and len(value) > limit:
        return error_response(
            f"{label} 最多 {limit} 项（收到 {len(value)} 项）", status_code=400
        )
    return None


def _clear_state_best_effort(logger: Any, fn: Any, *args: Any) -> None:
    """主数据已落盘后的派生状态清理：失败只记 warning，不翻转结果。

    ``sessions/*.json`` 是**派生**文件（条目定时 / 冷却状态）。主书已经写成功
    时，清理失败只意味着下次读到一个过期键，而把它变成 500 会让用户以为
    删除 / 保存**没成功**，于是重试一次 —— 真正的数据早就变了（P2-2）。
    """
    try:
        fn(*args)
    except OSError:
        logger.warning(
            "WorldInfo: unable to clear derived session state via %s",
            getattr(fn, "__name__", fn),
            exc_info=True,
        )


def _safe_server_error(prefix: str, exc: Exception):
    """500 兜底：不回显 ``OSError`` 里携带的宿主机绝对路径（F-14）。

    ``str(OSError)`` 形如 ``[Errno 13] Permission denied: 'C:\\Users\\<name>\\...'``，
    在多用户 Dashboard 上属于信息泄露。只保留系统错误描述，与 ``api_export``
    已有的 500 口径对齐。

    非 ``OSError`` 只给出异常类型名：它的消息里可能包含任意用户输入或
    内部实现细节，同样不属于应该返回给浏览器的东西；完整 traceback 仍由
    调用点的 ``logger.exception()`` 记录。
    """
    detail = (
        exc.strerror or type(exc).__name__
        if isinstance(exc, OSError)
        else type(exc).__name__
    )
    return error_response(f"{prefix}：{detail}", status_code=500)


def _data_root(logger: Any) -> Path:
    """Resolve the plugin data directory.

    ``logger`` is the plugin's ``Star.logger``; it has to be passed in because
    this helper is module-level and AstrBot sets the logger on the instance.
    """
    if get_astrbot_plugin_data_path:
        try:
            return Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        except Exception:
            # 回落后数据目录会变，用户看到的是「世界书不见了」，因此留一条线索。
            logger.debug(
                "WorldInfo: unable to resolve the AstrBot data path; falling back to data/plugin_data",
                exc_info=True,
            )
    return Path("data/plugin_data") / PLUGIN_NAME


def _validate_settings_payload(payload: dict[str, Any]) -> str:
    """写接口的严格校验。返回空字符串表示通过，否则返回给用户的错误文案。

    为什么不能只靠 ``_normalize_settings()`` 的容错：它遇到非法值会**回退默认
    值**，于是 ``{"enabled": "false"}`` 会变成 ``enabled: True`` 并返回 200 ——
    用户想关掉引擎，界面显示保存成功，实际却把它悄悄打开了（P2-14）。

    磁盘读取路径（手改 settings.json）仍然保留容错回退，只有 API 写入要严格。
    """
    for key, value in payload.items():
        if key in WorldInfoStore._BOOL_SETTINGS and not isinstance(value, bool):
            return f"{key} 必须是布尔值"
        if key == "name_prefix_mode" and value not in (None, "off", "name", "role", "auto"):
            return "name_prefix_mode 只能是 off / name / role / auto"
        if key == "default_scope_mode" and value not in (None, "global", "selected"):
            return "default_scope_mode 只能是 global 或 selected"
        if key == "delay_scan_policy" and value not in (None, "safe", "st_release"):
            return "delay_scan_policy 只能是 safe 或 st_release"
        if key == "default_scope_umos" and value is not None:
            if not isinstance(value, list):
                return "default_scope_umos 必须是数组"
            # 元素必须是字符串：传 ``[123]`` 过去会被 normalize 成 "123" 落盘，
            # 看起来保存成功，实际上是一个永远匹配不到的会话 ID（P2-10）。
            if any(not isinstance(item, str) for item in value):
                return "default_scope_umos 的元素必须是字符串"
        if key in (
            "scan_depth",
            "max_recursion_steps",
            "budget_chars",
            "max_import_mb",
            "regex_cache_size",
        ):
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
                return f"{key} 必须是整数"
        # 越下界直接拒绝，而不是交给 ``_normalize_settings()`` 静默回退：
        # WebUI 保存后看到 200 却读回另一个值，用户只会以为「保存没生效」。
        # 注意这里只挡 WebUI，AstrBot 原生配置页不走这条路径 —— 负数在那里
        # 由 ``storage._normalize_settings()`` 兜底（P2-1）。
        if key == "budget_chars" and isinstance(value, int) and value < 0:
            return "budget_chars 不能为负数"
        if key == "max_recursion_steps" and isinstance(value, int) and value < 0:
            return "max_recursion_steps 不能为负数"
        if key == "scan_depth" and isinstance(value, int) and value < 0:
            return "scan_depth 不能为负数"
        if key == "max_import_mb" and isinstance(value, int) and value < 1:
            return "max_import_mb 必须大于等于 1"
        # 正则缓存容量是纯性能开关：低于下界回退默认 8192、高于上界截断到 65536
        # （见 matcher._clamp_regex_cache_size）。这里只挡类型，不拒绝越界值 ——
        # 拒绝一个无害值只会让用户改不回去。WebUI 的输入框已带 min=512，
        # 手改 settings.json 时由 storage._normalize_settings() 兜底。
    return ""


def _entry_label(data: dict[str, Any]) -> str:
    title = str(data.get("comment") or "").strip()
    if title:
        return title[:120]
    # V2 条目没 comment，主关键词在 keys；uid 在 id。两者都要兼容，
    # 否则匹配测试里这类条目会退化成“条目 ?”（P2-3）。
    keys = data.get("key")
    if keys is None:
        keys = data.get("keys")
    if keys is None:
        keys = []
    if isinstance(keys, str):
        first = keys.split(",")[0].strip()
        if first:
            return first[:120]
    # 列表分支必须跳过空白项：外部工具会导出 ``["", "hero"]``，只看首项会得到一个
    # 空标题，``render_dynamic_context()`` 随后输出 ``entry=""``，匹配测试面板也没有
    # 可点的标题。两个分支也都得截断，否则第一个词就能把标题撑到整屏。
    #
    # 两个分支的兼底统一到下面的 uid：旧的字符串分支写死了一个中文兼底串，
    # 而列表分支回落 uid —— 同一语义两个不同结果，且后端硬编码中文无法翻译。
    if isinstance(keys, (list, tuple)):
        for item in keys:
            first = str(item or "").strip()
            if first:
                return first[:120]
    uid = data.get("uid")
    if uid is None:
        uid = data.get("id", "?")
    return f"条目 {uid}"


def _entry_view(item: dict[str, Any], *, character_book: bool) -> dict[str, Any]:
    """Normalise one stored entry into the shape the editor consumes.

    ``character_book`` is required on purpose. ``normalize_entry()`` falls back
    to a per-entry guess when the book format is unknown, and that guess is
    wrong for V2 entries that carry no ``keys`` / ``secondary_keys`` /
    ``insertion_order`` (typically constant entries): they render with
    ``position=0`` (before char defs) instead of ``after_char``. The editor then
    shows the wrong insertion point even though the stored JSON is untouched.
    Making the flag mandatory means every new read path must obtain the book
    format instead of silently falling back to the guess.
    """
    data = normalize_entry(item.get("data") or {}, character_book=character_book)
    uid = item.get("uid", data.get("uid", 0))
    data["uid"] = uid
    return {"uid": uid, "data": data}


def _book_meta(book: dict[str, Any]) -> dict[str, Any]:
    """Book metadata without ``entries`` or ``source_document``.

    ``source_document`` alone can be several megabytes, so it must never be
    copied or serialised just to describe a book.
    """
    return {
        key: value
        for key, value in book.items()
        if key not in ("entries", "source_document")
    }


def _clamp_limit(value: Any, default: int = 50) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(10, min(parsed, 200))


WORLD_INFO_OPEN = "<sillytavern_world_info>"
WORLD_INFO_PREAMBLE = (
    "以下是本轮根据对话内容触发的世界书设定。请将其作为背景事实和剧情约束使用；"
    "除非世界书正文明确说明，不要向用户解释这些设定来自世界书。"
)
WORLD_INFO_CLOSE = "</sillytavern_world_info>"


def render_dynamic_context(
    activated: list[dict[str, Any]],
    *,
    show_source_tags: bool = True,
) -> tuple[list[str], str]:
    """Render one injected block. Pure: no request, store or logging state.

    Shared by the LLM hook and the match-test panel so the panel can never
    drift from what is really injected. The hook ignores the returned block;
    it only uses ``lines`` for its log line and builds nothing itself.

    Returns ``(lines, block)``; ``block`` is empty exactly when ``lines`` is.
    """
    lines: list[str] = []
    for item in activated:
        entry = item.get("entry") or {}
        content = str(item.get("clean_content") or entry.get("content") or "").strip()
        if not content:
            continue
        if show_source_tags:
            title = _entry_label(entry).replace('"', "'")
            book_name = str(item.get("book_name", "")).replace('"', "'")
            lines.append(f'<world_info book="{book_name}" entry="{title}">\n{content}\n</world_info>')
        else:
            lines.append(content)
    if not lines:
        return lines, ""
    block = (
        WORLD_INFO_OPEN + "\n"
        + WORLD_INFO_PREAMBLE + "\n\n"
        + "\n\n".join(lines)
        + "\n" + WORLD_INFO_CLOSE
    )
    return lines, block


# ---------------------------------------------------------------------------
# Match test (WebUI panel)
#
# Isolation contract (see dev/docs/archive/DESIGN-0.3.9-match-test-final.md §2):
#   * only get_settings / list_books / list_groups / get_book_view are read;
#     no store write method and no session state is ever touched;
#   * books are passed through the shared read-only cache, except that a
#     disabled book the user explicitly wants to test gets a shallow shell,
#     which never mutates the cached object;
#   * the RNG is always request-private, including when `seed` is null, so a
#     test can never advance the module-level generator the live hook uses;
#   * overrides live in a private settings copy and are never persisted.
# ---------------------------------------------------------------------------

MAX_SESSION_ENTRIES = 1000
"""单个会话的定时状态记录上限。

记录只增不减会一路涨到「这本书有多少条」；在一本 3,500 条的库上跑长篇 RP
时会涨到 300 KB 以上，然后每轮都按这个体积读写。超过上限时按最久未激活
优先淘汰，但**绝不淘汰仍在 sticky / cooldown 窗口内的记录**（见
``_collect_protected_session_keys``）。
"""


def _entry_needs_session_state(data: Any) -> bool:
    """该条目是否需要持久化 ``last_activated_message_count``。

    只有 ``sticky > 0`` 或 ``cooldown > 0`` 才需要：``delay`` 只比较
    ``message_count < delay``，从不读取这个计数器，所以纯 delay 条目、
    常驻条目和普通条目都可以不落盘。
    """
    if not isinstance(data, Mapping):
        return False
    return (
        safe_nonneg_int(data.get("sticky")) > 0
        or safe_nonneg_int(data.get("cooldown")) > 0
    )


def _collect_protected_session_keys(
    prepared_books: list[dict[str, Any]],
    entries_state: dict[str, Any],
    pending_keys: set[str],
    message_count: int,
) -> set[str]:
    """收集仍在 sticky / cooldown 窗口内、以及本轮刚激活的 session 键。

    只在 ``entries_state`` 超限时调用。跨书的非活跃记录不在保护范围内：
    那些书要么已被禁用、要么已移出当前会话的生效范围、要么已被删除，
    把它们当作过期记录优先淘汰，才是正确的取舍。
    """
    protected = set(pending_keys)
    for book in prepared_books:
        book_id = str(book.get("id", ""))
        for item in book.get("entries", []):
            key = f"{book_id}:{item.get('uid')}"
            if key in protected:
                continue
            saved = entries_state.get(key)
            if not isinstance(saved, dict):
                continue
            data = item.get("_runtime_data")
            if not isinstance(data, Mapping):
                continue
            window = safe_nonneg_int(data.get("sticky")) + safe_nonneg_int(
                data.get("cooldown")
            )
            if window <= 0:
                continue
            last_raw = saved.get("last_activated_message_count")
            if last_raw is None:
                last_raw = saved.get("last_activated", -10**9)
            last_message = safe_int(last_raw, -10**9)
            elapsed = message_count - last_message
            if 0 <= elapsed <= window:
                protected.add(key)
    return protected


def _prune_session_entries(
    entries_state: dict[str, Any],
    *,
    prepared_books: list[dict[str, Any]],
    pending_keys: set[str],
    message_count: int,
    limit: int = MAX_SESSION_ENTRIES,
) -> None:
    """把 session state 记录数压回上限，但绝不误杀活跃定时窗口。"""
    if len(entries_state) <= limit:
        return
    protected = _collect_protected_session_keys(
        prepared_books, entries_state, pending_keys, message_count
    )

    def _sort_key(pair: tuple[str, Any]) -> int:
        value = pair[1]
        if isinstance(value, dict):
            raw = value.get(
                "last_activated_message_count", value.get("last_activated", -10**9)
            )
            return safe_int(raw, -10**9)
        return -10**9

    evictable = [item for item in entries_state.items() if item[0] not in protected]
    evictable.sort(key=_sort_key)
    for key, _value in evictable[: len(entries_state) - limit]:
        entries_state.pop(key, None)


MATCH_TEST_MAX_TEXT_CHARS = 64 * 1024
MATCH_TEST_MAX_BLOCKED_LIMIT = 200
MATCH_TEST_DEFAULT_BLOCKED_LIMIT = 50
# 面板只允许勾选，200 本已经远超正常使用；上限是为了防止手工构造的请求
# 把整个书库一次性拖进单次匹配测试。
MATCH_TEST_MAX_BOOK_IDS = 200
MATCH_TEST_MAX_CONTENT_CHARS = 20000

MATCH_TEST_BOOL_OVERRIDES = (
    "recursive",
    "prioritize_inclusion",
    "group_scoring",
    "case_sensitive_keys",
    "match_whole_words",
    "respect_position_order",
    "show_source_tags",
)
MATCH_TEST_INT_OVERRIDES: dict[str, tuple[int, int]] = {
    "scan_depth": (0, 100),
    "max_recursion_steps": (0, 20),
    "budget_chars": (0, 1_000_000),
}
MATCH_TEST_OVERRIDE_KEYS = frozenset(MATCH_TEST_BOOL_OVERRIDES) | set(MATCH_TEST_INT_OVERRIDES) | {"delay_scan_policy"}


def _clamp_blocked_limit(value: Any) -> int:
    # ``Infinity`` 会让 ``int()`` 抛 ``OverflowError``（F-2）； ``safe_int`` 同时
    # 盖住 None / 空串 / 布尔值 / 非有限值，全部回退到默认值。
    parsed = safe_int(value, MATCH_TEST_DEFAULT_BLOCKED_LIMIT)
    return max(0, min(parsed, MATCH_TEST_MAX_BLOCKED_LIMIT))


def merge_test_overrides(raw: Any) -> tuple[dict[str, Any], str]:
    """Validate request overrides. Returns ``(overrides, error)``.

    Deliberately does **not** call ``save_settings()``: that would write to
    disk, which is exactly what the panel must never do. Unknown keys are an
    error rather than silently ignored, so a typo can not look like it worked.
    """
    if raw is None:
        return {}, ""
    if not isinstance(raw, dict):
        return {}, "overrides 必须是对象"
    merged: dict[str, Any] = {}
    for key, value in raw.items():
        if key not in MATCH_TEST_OVERRIDE_KEYS:
            return {}, f"不支持的覆盖项：{key}"
        if key in MATCH_TEST_BOOL_OVERRIDES:
            if not isinstance(value, bool):
                return {}, f"覆盖项 {key} 必须是布尔值"
            merged[key] = value
            continue
        if key == "delay_scan_policy":
            text = value.strip().lower() if isinstance(value, str) else ""
            if text not in ("safe", "st_release"):
                return {}, "delay_scan_policy 只能是 safe 或 st_release"
            merged[key] = text
            continue
        low, high = MATCH_TEST_INT_OVERRIDES[key]
        # ``Infinity`` / ``NaN`` 能直接进到这里（``json`` 默认接受这两个字面量），
        # 不拦住就会在 ``int()`` 处抛 ``OverflowError`` / ``ValueError`` 变 500。
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            return {}, f"覆盖项 {key} 必须是有限数字"
        merged[key] = max(low, min(int(value), high))
    return merged, ""


def _test_entry_titles(books: list[dict[str, Any]], tokens: set[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Resolve titles only for the tokens actually reported as blocked."""
    titles: dict[tuple[str, str], str] = {}
    if not tokens:
        return titles
    for book in books:
        book_id = str(book.get("id"))
        for item in book.get("entries") or []:
            uid = str(item.get("uid", (item.get("data") or {}).get("uid", "")))
            token = (book_id, uid)
            if token in tokens and token not in titles:
                titles[token] = _entry_label(item.get("data") or {})
    return titles


def run_match_test_snapshot(
    *,
    books: list[dict[str, Any]],
    text: str,
    settings: dict[str, Any],
    rng: random.Random,
    book_formats: dict[str, str],
    books_total: int,
    entries_total: int,
    skipped_books: list[dict[str, Any]],
    forced_disabled_books: list[str],
    blocked_limit: int,
) -> dict[str, Any]:
    """Run one simulated activation. Pure: no store, request or logging state.

    Everything it touches is either a value argument or an object it creates,
    which is what lets the API layer hand it to ``asyncio.to_thread()`` without
    sharing mutable state with the live hook.
    """
    miss_report: dict[tuple[str, str], dict[str, Any]] = {}
    warnings: list[dict[str, Any]] = []
    result = run_activation(
        books, text, settings, rng=rng, miss_report=miss_report, warnings=warnings
    )

    # book_names 必须在 order_block 之前就绪：on_skip 是在 order_block 内部
    # 同步回调的，那时闭包若还指到后面才定义的变量会 NameError。
    book_names = {str(book.get("id")): str(book.get("name", "")) for book in books}
    render_skipped: list[dict[str, Any]] = []
    rendered = order_block(
        result["activated"],
        book_formats,
        enabled=bool(settings.get("respect_position_order", False)),
        on_skip=lambda reason, item, position: render_skipped.append({
            "book_id": item.get("book_id"),
            # 只有 book_id 在这个列表里前端还得再查一次；直接给出书名才能
            # 让“哪本书里的条目被跳过”一眼可读（P2-2）。
            "book": book_names.get(str(item.get("book_id") or ""), ""),
            "uid": str(item.get("uid")),
            "title": _entry_label(item.get("entry") or {}),
            "reason": reason,
            "position": position,
            "pass_index": item.get("pass_index", 0),
        }),
    )

    show_tags = bool(settings.get("show_source_tags", True))
    _lines, block = render_dynamic_context(rendered, show_source_tags=show_tags)

    character_book_ids = {
        book_id for book_id, fmt in book_formats.items()
        if str(fmt or "") in V2_BOOK_FORMATS
    }

    activated_payload = []
    for item in rendered:
        entry = item.get("entry") or {}
        content = str(item.get("clean_content") or entry.get("content") or "").strip()
        truncated = len(content) > MATCH_TEST_MAX_CONTENT_CHARS
        activated_payload.append({
            "book_id": item.get("book_id"),
            "book": book_names.get(str(item.get("book_id")), item.get("book_name", "")),
            "uid": str(item.get("uid")),
            "title": _entry_label(entry),
            "keys": list(item.get("hit_keys") or []),
            "score": int(item.get("score") or 0),
            "order": entry.get("order", 100),
            "position": entry_position(entry, str(item.get("book_id")) in character_book_ids),
            "pass_index": int(item.get("pass_index", 0) or 0),
            "chars": len(content),
            "content": content[:MATCH_TEST_MAX_CONTENT_CHARS],
            "content_truncated": truncated,
        })

    blocked_summary: dict[str, int] = {}
    for value in miss_report.values():
        reason = str(value.get("reason", ""))
        blocked_summary[reason] = blocked_summary.get(reason, 0) + 1

    # 非法正则回退后可能仍然命中，所以它不能只当作「未生效原因」；
    # 单独带标题返回，让用户能直接定位是哪一条关键词写坏了。
    #
    # 标题解析必须带上 warnings 里的 token：回退后成功激活的条目会被
    # scan_worldbooks() 从 miss_report 里 pop 掉，只查 set(miss_report)
    # 会让这类条目的标题退化成「条目 <uid>」。
    tokens = set(miss_report) | {
        (str(value.get("book_id")), str(value.get("uid")))
        for value in warnings
    }
    titles = _test_entry_titles(books, tokens)
    warning_payload: list[dict[str, Any]] = []
    for value in warnings:
        token = (str(value.get("book_id")), str(value.get("uid")))
        warning_payload.append({
            **value,
            "book": book_names.get(token[0], ""),
            "title": titles.get(token, f"条目 {token[1]}"),
        })
    ordered = sorted(
        miss_report.values(),
        key=lambda value: (str(value.get("reason", "")), str(value.get("book_id")), str(value.get("uid"))),
    )
    blocked_payload: list[dict[str, Any]] = []
    blocked_truncated: dict[str, bool] = {}
    shown: dict[str, int] = {}
    for value in ordered:
        reason = str(value.get("reason", ""))
        used = shown.get(reason, 0)
        # ``blocked_limit == 0`` means "summary only", so the comparison must
        # not be guarded by truthiness.
        if used >= blocked_limit:
            blocked_truncated[reason] = True
            continue
        shown[reason] = used + 1
        token = (str(value.get("book_id")), str(value.get("uid")))
        blocked_payload.append({
            "book_id": token[0],
            "book": book_names.get(token[0], ""),
            "uid": token[1],
            "title": titles.get(token, f"条目 {token[1]}"),
            "reason": reason,
            "pass_index": int(value.get("pass_index", 0) or 0),
            "score": int(value.get("score", 0) or 0),
            "keys": list(value.get("keys") or []),
        })

    return {
        "ok": True,
        "summary": {
            "books_total": books_total,
            "books_scanned": len(books),
            "entries_total": entries_total,
            "entries_scanned": int(result.get("candidate_count", 0) or 0),
            "passes": int(result.get("passes", 0) or 0),
            "budget_chars_used": int(result.get("budget_chars_used", 0) or 0),
            "budget_chars_limit": int(settings.get("budget_chars", 0) or 0),
            "budget_overflowed": bool(result.get("budget_overflowed")),
            "matched_count": len(result["activated"]),
            "activated_count": len(rendered),
            "blocked_count": len(miss_report),
            "activated_groups": list(result.get("activated_groups") or []),
            "forced_disabled_books": list(forced_disabled_books),
            "effective_settings": {
                key: settings.get(key) for key in sorted(MATCH_TEST_OVERRIDE_KEYS)
            },
        },
        "skipped_books": skipped_books,
        "activated": activated_payload,
        "render_skipped": render_skipped,
        "blocked": blocked_payload,
        "blocked_summary": blocked_summary,
        "blocked_truncated": blocked_truncated,
        "warnings": warning_payload,
        "simulated_block": {
            "lines": len(_lines),
            "chars": len(block),
            "would_inject": bool(block),
            "text": block,
        },
        "notes": {
            "no_timed_state": True,
            "global_enabled": bool(settings.get("enabled", True)),
            # 未安装 ``regex`` 时，变长 look-behind（酒馆 JS 语法）无法编译，
            # 只能降到字面量匹配后失效。前端/排查可以据此提示用户。
            "regex_fallback": regex_engine_info(),
        },
    }


def _parse_offset(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _pagination(offset: int, limit: int, loaded: int, total: int) -> dict[str, Any]:
    return {
        "offset": offset,
        "limit": limit,
        "loaded": loaded,
        "total": total,
        "has_more": loaded < total,
    }


def _call_event_value(event: Any, method_name: str) -> str:
    method = getattr(event, method_name, None)
    if callable(method):
        try:
            value = method()
            return str(value or "")
        except Exception:
            return ""
    return ""


def describe_event_target(event: Any) -> dict[str, str]:
    """Extract a stable AstrBot UMO and display metadata for a group/private chat."""
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    message = getattr(event, "message_obj", None)
    group_id = _call_event_value(event, "get_group_id") or str(getattr(message, "group_id", "") or "")
    sender_id = _call_event_value(event, "get_sender_id")
    sender_name = _call_event_value(event, "get_sender_name")
    platform_id = _call_event_value(event, "get_platform_name") or str(getattr(message, "platform_name", "") or "")
    session_id = str(getattr(message, "session_id", "") or "")
    bot_id = str(getattr(message, "self_id", "") or "")
    message_type = str(getattr(message, "type", "") or "").lower()
    umo_parts = umo.split(":", 2)
    if not platform_id and umo_parts:
        platform_id = umo_parts[0]
    if not session_id and len(umo_parts) == 3:
        session_id = umo_parts[2]
    is_group = bool(group_id) or "group" in message_type or (len(umo_parts) > 1 and "group" in umo_parts[1].lower())
    group_name = str(getattr(message, "group_name", "") or getattr(event, "group_name", "") or "")
    if is_group:
        display_name = group_name or (f"群聊 {group_id}" if group_id else "")
    else:
        display_name = sender_name or (f"私聊 {sender_id}" if sender_id else "")
    return {
        "umo": umo,
        "kind": "group" if is_group else "private",
        "display_name": display_name[:160],
        "platform_id": platform_id,
        "session_id": session_id,
        "group_id": group_id,
        "sender_id": sender_id,
        "bot_id": bot_id,
    }


class Main(Star):
    # Single-flight slot for the match-test panel. Declared on the class so
    # instances created with ``object.__new__`` in tests still see them.
    _match_test_busy = False
    _match_test_task: Any = None

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        # All worldbook data lives in one namespace under the plugin data dir.
        data_root = _data_root(self.logger) / STORAGE_NAMESPACE
        self.store = WorldInfoStore(data_root, logger=self.logger)
        self.config = config
        self._match_test_busy = False
        self._match_test_task = None
        self._initialize_settings_config()
        context.register_web_api(f"/{PLUGIN_NAME}/books", self.api_books, ["GET"], "List worldbooks")
        context.register_web_api(f"/{PLUGIN_NAME}/book", self.api_book, ["GET"], "Get a worldbook")
        context.register_web_api(f"/{PLUGIN_NAME}/book/entries", self.api_book_entries, ["GET"], "Get the next page of worldbook entries")
        context.register_web_api(f"/{PLUGIN_NAME}/book/save", self.api_book_save, ["POST"], "Save a worldbook")
        context.register_web_api(f"/{PLUGIN_NAME}/book/copy", self.api_book_copy, ["POST"], "Duplicate a worldbook")
        context.register_web_api(f"/{PLUGIN_NAME}/book/delete", self.api_book_delete, ["POST"], "Delete a worldbook")
        context.register_web_api(f"/{PLUGIN_NAME}/book/toggle", self.api_book_toggle, ["POST"], "Toggle a worldbook")
        context.register_web_api(f"/{PLUGIN_NAME}/entry/save", self.api_entry_save, ["POST"], "Save a world info entry")
        context.register_web_api(f"/{PLUGIN_NAME}/entry/delete", self.api_entry_delete, ["POST"], "Delete a world info entry")
        context.register_web_api(f"/{PLUGIN_NAME}/entries/reorder", self.api_entries_reorder, ["POST"], "Reorder world info entries")
        context.register_web_api(f"/{PLUGIN_NAME}/entries/bulk", self.api_entries_bulk, ["POST"], "Patch several entries in one write")
        context.register_web_api(f"/{PLUGIN_NAME}/entries/bulk_delete", self.api_entries_bulk_delete, ["POST"], "Delete several entries in one write")
        context.register_web_api(f"/{PLUGIN_NAME}/import", self.api_import, ["POST"], "Import a JSON worldbook")
        context.register_web_api(f"/{PLUGIN_NAME}/export", self.api_export, ["GET"], "Export a worldbook")
        context.register_web_api(f"/{PLUGIN_NAME}/export/batch", self.api_export_batch, ["GET"], "Export several worldbooks as one ZIP")
        context.register_web_api(f"/{PLUGIN_NAME}/settings", self.api_settings, ["GET"], "Get runtime settings")
        context.register_web_api(f"/{PLUGIN_NAME}/settings/save", self.api_settings_save, ["POST"], "Save runtime settings")
        context.register_web_api(f"/{PLUGIN_NAME}/ui_state", self.api_ui_state, ["GET"], "Get WebUI display state")
        context.register_web_api(f"/{PLUGIN_NAME}/ui_state/save", self.api_ui_state_save, ["POST"], "Save WebUI display state")
        context.register_web_api(f"/{PLUGIN_NAME}/targets", self.api_targets, ["GET"], "List observed group and private chats")
        context.register_web_api(f"/{PLUGIN_NAME}/platforms", self.api_platforms, ["GET"], "List loaded platform adapter ids")
        context.register_web_api(f"/{PLUGIN_NAME}/target/save", self.api_target_save, ["POST"], "Add a target session manually")
        context.register_web_api(f"/{PLUGIN_NAME}/target/delete", self.api_target_delete, ["POST"], "Remove a target session from the registry")
        context.register_web_api(f"/{PLUGIN_NAME}/book/scope", self.api_book_scope_save, ["POST"], "Save worldbook chat scope")
        context.register_web_api(f"/{PLUGIN_NAME}/test", self.api_test, ["POST"], "Test world info activation")
        context.register_web_api(f"/{PLUGIN_NAME}/groups", self.api_groups, ["GET"], "List worldbook groups")
        context.register_web_api(f"/{PLUGIN_NAME}/fields", self.api_fields, ["GET"], "List entry field metadata")
        context.register_web_api(f"/{PLUGIN_NAME}/group/save", self.api_group_save, ["POST"], "Save a group")
        context.register_web_api(f"/{PLUGIN_NAME}/group/delete", self.api_group_delete, ["POST"], "Delete a group")
        context.register_web_api(f"/{PLUGIN_NAME}/groups/reorder", self.api_groups_reorder, ["POST"], "Reorder groups")
        context.register_web_api(f"/{PLUGIN_NAME}/books/move", self.api_books_move, ["POST"], "Move worldbooks between groups")
        context.register_web_api(f"/{PLUGIN_NAME}/books/reorder", self.api_books_reorder, ["POST"], "Reorder worldbooks")
        context.register_web_api(f"/{PLUGIN_NAME}/books/toggle", self.api_books_toggle, ["POST"], "Enable or disable several worldbooks")
        context.register_web_api(f"/{PLUGIN_NAME}/damaged", self.api_damaged, ["GET"], "List damaged data files")
        context.register_web_api(
            f"/{PLUGIN_NAME}/personas",
            self.api_personas,
            ["GET"],
            "List configured AstrBot personas",
        )

    # ------------------------------------------------------------------
    # Damaged-file responses
    # ------------------------------------------------------------------
    def _damaged_error_response(self, exc: DamagedFileError):
        """WebUI write path: report 409 instead of pretending the write worked."""
        return error_response(
            str(exc),
            status_code=409,
            data={
                "code": "DAMAGED_FILE",
                "damaged": {"file": exc.file_key, "reason": exc.reason},
            },
        )

    def _book_missing_or_damaged_response(self, book_id: str):
        """Distinguish 「书不存在」 from 「书存在但读不出来」。

        原实现两者都返回 404「世界书不存在」，用户会误以为文件被删了。
        """
        damaged = self.store.is_book_damaged(book_id)
        if damaged is not None:
            return error_response(
                f"世界书文件已损坏（{damaged['file']}：{damaged['reason']}），请先备份并手动修复",
                status_code=409,
                data={"code": "DAMAGED_FILE", "damaged": damaged},
            )
        return error_response("世界书不存在", status_code=404)

    def _config_settings(self) -> dict[str, Any]:
        """Read the shared engine settings from AstrBot's native plugin config."""
        if self.config is None:
            return {}
        result: dict[str, Any] = {}
        for key, default in DEFAULT_SETTINGS.items():
            try:
                result[key] = self.config.get(key, default)
            except Exception:
                result[key] = default
        return result

    def _write_config_settings(self, settings: dict[str, Any]) -> None:
        """Mirror WebUI changes into AstrBot's native plugin configuration.

        同时把「纯运行时开关」应用到位。这里启动初始化（`_initialize_settings_config`）
        与 WebUI 保存（`api_settings_save`）两条路径**都会**回调，所以是应用
        这类开关的唯一汇合点。
        """
        self._apply_runtime_settings(settings)
        if self.config is None:
            return
        for key in DEFAULT_SETTINGS:
            if key not in settings:
                continue
            try:
                self.config[key] = settings[key]
            except Exception:
                try:
                    setattr(self.config, key, settings[key])
                except Exception:
                    self.logger.warning("Unable to sync plugin config field: %s", key)
        save = getattr(self.config, "save_config", None)
        if callable(save):
            try:
                save()
            except Exception:
                self.logger.exception("Unable to persist AstrBot plugin config")

    def _apply_runtime_settings(self, settings: dict[str, Any]) -> None:
        """把不进 `_conf_schema` 存储快照的运行时开关应用到位。

        目前只有一项：正则编译缓存容量。`functools.lru_cache` 的 maxsize
        创建后不可改，只能重新装饰（旧缓存随旧闭包被 GC），所以必须在这里
        显式热更新 —— 插件重载前改设置也能立即生效。
        """
        try:
            applied = configure_regex_cache(settings.get("regex_cache_size"))
            if applied != settings.get("regex_cache_size"):
                self.logger.debug(
                    "regex_cache_size %r 已夹到 %s",
                    settings.get("regex_cache_size"), applied,
                )
        except Exception:
            # 纯性能开关，失败绝不能拖墙设置保存。
            self.logger.warning("Unable to apply regex cache size", exc_info=True)

    def _initialize_settings_config(self) -> None:
        """Use AstrBot's native plugin config as the canonical settings source.

        The store's settings file is written from the current _conf_schema
        defaults and mirrored back to AstrBot config on every startup.

        例外：``settings.json`` 已损坏时不写盘，改用 AstrBot 配置作为内存运行值。
        若照常 ``save_settings()``，默认值会把用户可修的坏文件直接覆盖掉。
        """
        config_values = self._config_settings()
        # 只读检测，建立损坏状态
        self.store.get_settings()
        if self.store.is_damaged_settings():
            self.store.set_damaged_settings_fallback(config_values)
            # 损坏分支不走 ``_write_config_settings()``，但运行时开关仍然要应用，
            # 否则用户明明在原生配置里设了 32768，启动后跑的还是模块默认 8192。
            self._apply_runtime_settings(self.store.get_settings())
            return
        settings = self.store.save_settings(config_values)
        self._write_config_settings(settings)

    # ------------------------------------------------------------------
    # WebUI API
    # ------------------------------------------------------------------
    async def api_books(self):
        return json_response({"books": self.store.list_books()})

    @_user_input_errors
    async def api_book(self):
        """Return a worldbook.

        ``limit`` present  -> first page only, plus ``pagination`` and revision.
        ``limit`` absent   -> the legacy full response (all entries), kept so any
        older call-site keeps working.
        """
        book_id = request.query.get("id", "")
        raw_limit = request.query.get("limit")
        if raw_limit is None:
            book = self.store.get_book(book_id)
            if not book:
                return self._book_missing_or_damaged_response(book_id)
            view = _book_meta(book)
            view["entry_count"] = len(book.get("entries") or [])
            view["revision"] = self.store.structure_revision(book)
            is_character_book = is_v2_book(book)
            # 旧全量分支也必须走 ``sorted_entry_indices()``：分页分支用的是它，
            # 两者不一致时，外部直接调用旧接口拿到的顺序与 WebUI 不同（L-4）。
            raw_entries = book.get("entries") or []
            view["entries"] = [
                _entry_view(raw_entries[index], character_book=is_character_book)
                for index in self.store.sorted_entry_indices(book)
                if 0 <= index < len(raw_entries)
            ]
            return json_response({"book": view})

        offset = _parse_offset(request.query.get("offset"))
        limit = _clamp_limit(raw_limit)
        # 没有读 revision 时 page["conflict"] 恒为 False，后端那个
        # REVISION_CONFLICT 409 分支就是死代码（P1-2）。
        revision = str(request.query.get("revision", "") or "").strip() or None
        page = self.store.get_book_page(
            book_id, offset=offset, limit=limit, expected_revision=revision
        )
        if page is None:
            return self._book_missing_or_damaged_response(book_id)
        if page["conflict"]:
            return error_response(
                "世界书结构已变化，请重新加载",
                status_code=409,
                data={"code": "REVISION_CONFLICT", "revision": page["revision"]},
            )
        view = _book_meta(page["book"])
        view["entry_count"] = page["total"]
        view["revision"] = page["revision"]
        is_character_book = is_v2_book(page.get("book"))
        view["entries"] = [
            _entry_view(item, character_book=is_character_book)
            for item in page["entries"]
        ]
        return json_response({
            "book": view,
            "revision": page["revision"],
            "pagination": _pagination(
                page["offset"], limit, page["offset"] + len(page["entries"]), page["total"]
            ),
        })

    @_user_input_errors
    async def api_book_entries(self):
        """Return one more page of a worldbook already opened by the editor."""
        book_id = str(request.query.get("id", "") or "")
        if not book_id:
            return error_response("缺少世界书 ID", status_code=400)
        offset = _parse_offset(request.query.get("offset"))
        limit = _clamp_limit(request.query.get("limit"))
        # 必须 strip：前端漏传时是空串，带空白时又会与后端 revision 永不相等，
        # 表现为「一直 409」或「一直不 409」（S-5）。
        revision = str(request.query.get("revision", "") or "").strip() or None
        page = self.store.get_book_page(
            book_id,
            offset=offset,
            limit=limit,
            expected_revision=revision,
        )
        if page is None:
            return self._book_missing_or_damaged_response(book_id)
        if page["conflict"]:
            return error_response(
                "世界书结构已变化，请重新加载",
                status_code=409,
                data={"code": "REVISION_CONFLICT", "revision": page["revision"]},
            )
        is_character_book = is_v2_book(page.get("book"))
        entries = [
            _entry_view(item, character_book=is_character_book)
            for item in page["entries"]
        ]
        return json_response({
            "revision": page["revision"],
            "entries": entries,
            "pagination": _pagination(page["offset"], limit, offset + len(entries), page["total"]),
        })

    @_user_input_errors
    async def api_book_save(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        # 后端约束：不改名只支持单本。前端已经把多选下的按钮置灰，但那只是 UI；
        # 直接调 API（或旧版前端缓存）传 ids 时必须明确拒绝，
        # 而不是让它静默落进下面的「忽略未知字段 → 什么都不改」路径。
        if "ids" in payload:
            return error_response("book/save 仅支持单本操作，不支持 ids", status_code=400)
        raw_id = payload.get("id")
        if raw_id is not None and not isinstance(raw_id, str):
            # 原来是 str(payload.get("id") or "")：传数字 123 会变成 "123"，
            # 传 ["a"] 会变成 "['a']" —— 两种都会得到一本读不出来的书，
            # 最后报成「世界书不存在」，把用户的类型错误伪装成数据丢失。
            return error_response("id 必须是字符串", status_code=400)
        raw_name = payload.get("name")
        if raw_name is not None and not isinstance(raw_name, str):
            return error_response("name 必须是字符串", status_code=400)
        # enabled 的校验必须提到分支之前（0.4.6 L-2）：原来只在「更新」分支里
        # 判类型，于是 ``{"name": "A", "enabled": false}`` 建出的书仍是
        # ``enabled=True``（参数被静默丢弃），``{"enabled": "bad"}`` 也不报 400
        # —— 同一个字段在两个分支两种口径。
        #
        # 仍然只采纳**真布尔**：``null`` 表示「没给」，不当成 False（R2-5）。
        raw_enabled = payload.get("enabled")
        if raw_enabled is not None and not isinstance(raw_enabled, bool):
            return error_response("enabled 必须是布尔值", status_code=400)
        book_id = (raw_id or "").strip()
        # 读-改-写整体加锁：新建走 add_book（自带新 uuid，不会撞车），
        # 改名/启停走 save_book。两步之间若被别的请求插入就会互相覆盖。
        with self.store.transaction():
            book = self.store.get_book(book_id) if book_id else None
            if book is None and book_id:
                # 带 id 但读不出来：可能是并发删除了，也可能是文件损坏。
                # 绝不能当成「书不存在」而静默新建一本同名副本（P1-4）。
                return self._book_missing_or_damaged_response(book_id)
            try:
                if book is None:
                    # name 必须 strip：纯空白书名会建出一本“看不见名字”的书，
                    # 与改名分支的口径保持一致（P2-14）。
                    book = new_worldbook(
                        str(raw_name or "").strip() or "新建世界书"
                    )
                    book["scope"] = self.store.default_scope()
                    # 新建时也要采纳 enabled（与更新分支同口径，L-2）。
                    if raw_enabled is not None:
                        book["enabled"] = raw_enabled
                    # owned=True：new_worldbook() 刚建出的私有对象。
                    book = self.store.add_book(book, owned=True)
                else:
                    # name 必须 strip：留着首尾空白会让书库列表出现看不见的差异，
                    # 也会让“同名书”看起来不同名。外层 str() 是给损坏文件里的
                    # 非字符串 name 兜底（raw_name 已校验为 str 或 None）。
                    book["name"] = str(raw_name or book.get("name") or "未命名世界书").strip() or book.get("name") or "未命名世界书"
                    # enabled 只在**无歧义**时采纳：
                    # enabled 已在分支前校验过类型，这里只负责采纳。
                    if raw_enabled is not None:
                        book["enabled"] = raw_enabled
                    book = self.store.save_book(book, owned=True)
            except DamagedFileError as exc:
                return self._damaged_error_response(exc)
        # Return metadata only: returning source_document here can make a rename
        # response as large as the imported worldbook, despite the UI needing
        # only the new id/name.
        return json_response({"book": {"id": book["id"], "name": book["name"], "enabled": book["enabled"]}})

    @_user_input_errors
    async def api_book_copy(self):
        """复制一本世界书：保留内容与配置，换新 id、新 order、新名字。

        与 ``book/save`` 的区别：这里**只接受已存在的书**。``book/save`` 带 id
        读不出来时会报 409/404，但那是因为「想改名却读不到」；如果允许把
        「读不到的书」当模板复制，就会凭空造出一本空书，用户会以为复制成功了。
        """
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        # 后端约束：复制只支持单本。前端已把多选（>1 本）时的按钮置灰，
        # 但 UI 灰掉不算约束 —— 直接调 API 传 ids 必须明确拒绝。
        if "ids" in payload:
            return error_response("book/copy 仅支持单本复制，不支持 ids", status_code=400)
        raw_id = payload.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            return error_response("缺少有效的世界书 ID", status_code=400)
        raw_name = payload.get("name")
        if raw_name is not None and not isinstance(raw_name, str):
            return error_response("name 必须是字符串", status_code=400)
        book_id = raw_id.strip()

        with self.store.transaction():
            source = self.store.get_book(book_id)
            if source is None:
                return self._book_missing_or_damaged_response(book_id)
            try:
                # get_book() 返回的**已经是 deepcopy**，再配 ``add_book(..., owned=True)``
                # 就只剩这一份副本：整条复制路径的深拷次数 3 → 1（P2-4）。
                source.pop("id", None)
                # order 必须摘掉：留着会让 save_book 原样写回，
                # 副本与原书排序相同 → 书库列表相邻两条 order 相等，顺序不稳定。
                source.pop("order", None)
                # updated_at 也摘掉，交给 save_book 重新盖时间戳（否则副本的
                # 「最近修改」等于原书，两本书看起来一样旧）。
                source.pop("updated_at", None)
                base_name = str(source.get("name") or "").strip() or "未命名世界书"
                # 前端会传去重后的名字；没传（或纯空白）时按同样的规则兜底，
                # 不让副本叫「未命名世界书」。
                #
                # 兜底名必须**给后缀留出位置**再截断 base（0.4.6 R-10）：
                # 满 160 字的书名如果直接拼成 ``f"{base_name}（副本）"``，
                # ``save_book()`` 的 ``[:160]`` 会把后缀整段砍掉，副本与原名
                # **一模一样**，前端的去重集合当场失效。
                default_name = (
                    base_name[: max(0, BOOK_NAME_MAX_LEN - len(COPY_NAME_SUFFIX))]
                    + COPY_NAME_SUFFIX
                )
                source["name"] = (raw_name or "").strip() or default_name
                # owned=True：``source`` 来自 get_book()，已经是独立副本。
                created = self.store.add_book(source, owned=True)
            except DamagedFileError as exc:
                return self._damaged_error_response(exc)
            except Exception as exc:
                # 这里不加锁也不重试：add_book 的失败基本是磁盘满 / 权限，
                # 重试只会重复写坏文件。把 OSError 的 strerror 捞出来返回。
                self.logger.exception("WorldInfo book copy failed")
                return _safe_server_error("复制失败", exc)

        # 只回元数据：source_document 可能和整本世界书一样大，而前端只用
        # id/name 去刷新列表与切书。
        return json_response({
            "book": {
                "id": created["id"],
                "name": created["name"],
                "enabled": created["enabled"],
                "group_id": created.get("group_id"),
                "order": created.get("order"),
            }
        })

    @_user_input_errors
    async def api_book_delete(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        book_id = str(payload.get("id") or "")
        deleted = self.store.delete_book(book_id)
        if deleted:
            # 派生状态清理失败不能把「已删除」翻成 500（P2-2）。
            _clear_state_best_effort(self.logger, self.store.clear_book_state, book_id)
        return json_response({"deleted": deleted})

    @_user_input_errors
    async def api_book_toggle(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        book_id = str(payload.get("id") or "")
        # 缺 enabled 字段时不能静默当成 false 把书本关掉（P2-4）。
        if not isinstance(payload.get("enabled"), bool):
            return error_response("enabled 必须是布尔值", status_code=400)
        # 读-改-写必须落在同一个临界区，否则连点开关会丢失其中一次写入。
        with self.store.transaction():
            book = self.store.get_book(book_id)
            if not book:
                return self._book_missing_or_damaged_response(book_id)
            book["enabled"] = bool(payload.get("enabled"))
            try:
                self.store.save_book(book, owned=True)
            except DamagedFileError as exc:
                return self._damaged_error_response(exc)
        return json_response({"enabled": book["enabled"]})

    @_user_input_errors
    async def api_entry_save(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        book_id = str(payload.get("book_id") or "")
        if not book_id:
            return error_response("缺少世界书 ID", status_code=400)
        data = payload.get("entry")
        if not isinstance(data, dict):
            return error_response("条目数据格式错误", status_code=400)
        # 数值 0 是合法 UID（数组源文件首项就会产生 "0"），不能用 truthiness 取值。
        raw_uid = payload.get("uid")
        if raw_uid is None or (isinstance(raw_uid, str) and not raw_uid.strip()):
            raw_uid = data.get("uid")
        # 必须 strip：前端传 "   " 时会产出一条 UID 为空白的条目，而删除接口
        # 会 strip 后判空返回 400，那条条目就永远删不掉（P2-5）。
        uid = "" if raw_uid is None else str(raw_uid).strip()
        # 读-改-写整体加锁：右侧抽屉快速连改同一本时，后到的请求不能覆盖先到的。
        with self.store.transaction():
            book = self.store.get_book(book_id)
            if not book:
                return self._book_missing_or_damaged_response(book_id)
            found = False
            is_character_book = is_v2_book(book)
            for item in book.get("entries", []):
                if str(item.get("uid")) == uid:
                    # 已存在条目的 UID 是稳定标识，不允许通过请求体静默改写，
                    # 否则会制造重复 UID 或把编辑变成新增。
                    requested = data.get("uid")
                    if requested is not None and str(requested) != uid:
                        return error_response("已存在条目的 UID 不允许修改", status_code=400)
                    item["data"] = merge_edited_entry(item.get("data", {}), data, is_character_book)
                    found = True
                    break
            if not found:
                # Keep the ST entry ID stable and unique within this book.
                used = {str(item.get("uid")) for item in book.get("entries", [])}
                # ``isdigit()`` 对 Unicode 数字（``"²"`` / 全角 ``"１"``）返回 True，
                # 但 ``int()`` 随即抛 ValueError —— 一条这样的 UID 就能让整本
                # 世界书再也新建不了条目（R1-11）。只认 ASCII 十进制。
                numeric_uids = [
                    int(x) for x in used
                    if x.isascii() and x.isdigit() and len(x) <= 18
                ]
                if not uid or uid in used:
                    uid = str(max(numeric_uids + [0]) + 1)
                # 只有「规范整数写法」才转成 int：``"01"`` 转成 1 会与已有
                # 的 ``"1"`` 撞车（两者在 ``used`` 里是不同的字符串，所以上面
                # 的去重检查拦不住），落盘后两条条目同 UID（P2-9）。
                # 前导零保持字符串，与用户在源文件里写的一致。
                is_canonical_int = (
                    uid == "0"
                    or (
                        uid.isascii()
                        and uid.isdigit()
                        and not uid.startswith("0")
                        and len(uid) <= 18
                    )
                )
                data["uid"] = int(uid) if is_canonical_int else uid
                if is_character_book:
                    source_data = merge_edited_entry({}, data, True)
                    source_data.setdefault("extensions", {})
                else:
                    # 普通 ST 世界书也要走差异合并：直接把编辑器草稿深拷贝落盘
                    # 会把三十来个默认值（depth/role/sticky/…）全部写进源 JSON，
                    # 导出的文件因此不再「基本等于导入时的样子」。
                    source_data = merge_edited_entry({}, data, False)
                    # merge_edited_entry 在普通 ST 分支刻意跳过 uid（编辑旧条目时
                    # 原条目自带 uid，不需要重复写）。但这里是**新建**，original 是
                    # 空字典，跳过就等于彻底不写，会引出两个真实故障：
                    #   * 数组型世界书：导出文件里新条目没有 uid，重导入时只能回退
                    #     成数组下标，uid 漂移；
                    #   * 对象型世界书：全默认的空条目合并后是 {}，导出成
                    #     {"1": {}}，再导入会因「无法识别世界书结构」直接失败。
                    # 因此只补回 uid 这一个字段，其余仍保持差异合并。
                    source_data["uid"] = data["uid"]
                book.setdefault("entries", []).append({
                    "uid": uid,
                    # 数组源文件与两种 V2 书都用条目自带的 uid，不需要额外
                    # 记录源文件里的 key。
                    "source_key": (
                        None
                        if book.get("format") == "st_entries_array" or is_character_book
                        else uid
                    ),
                    "data": source_data,
                })
            # 与其他写书接口保持一致：损坏文件落到 409，不能被当成 500。
            try:
                self.store.save_book(book, owned=True)
            except DamagedFileError as exc:
                return self._damaged_error_response(exc)
        _clear_state_best_effort(self.logger, self.store.clear_entry_state, book_id, uid)
        saved = next((item for item in book.get("entries", []) if str(item.get("uid")) == uid), None)
        return json_response({
            "saved": True,
            "uid": uid,
            "entry": _entry_view(saved, character_book=is_character_book) if saved else None,
            "revision": self.store.structure_revision(book),
        })

    # Fields the bulk endpoint may patch. Anything else is rejected rather than
    # silently ignored so a typo cannot look like a successful update.
    BULK_PATCH_FIELDS = ("disable", "constant")

    @_user_input_errors
    async def api_entries_bulk(self):
        """Patch ``disable`` / ``constant`` on many entries with one write."""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        book_id = str(payload.get("book_id") or "")
        if not book_id:
            return error_response("缺少世界书 ID", status_code=400)
        uids = payload.get("uids")
        if not isinstance(uids, list):
            return error_response("uids 必须是数组", status_code=400)
        oversized = _reject_oversized(uids, MAX_BULK_ENTRY_UIDS, "uids")
        if oversized:
            return oversized
        ordered: list[str] = []
        seen: set[str] = set()
        for value in uids:
            uid = str(value if value is not None else "").strip()
            if uid and uid not in seen:
                seen.add(uid)
                ordered.append(uid)
        if not ordered:
            return error_response("uids 不能为空", status_code=400)
        patch = payload.get("patch")
        if not isinstance(patch, dict) or not patch:
            return error_response("patch 必须是非空对象", status_code=400)
        unknown = [key for key in patch if key not in self.BULK_PATCH_FIELDS]
        if unknown:
            return error_response(f"不允许批量修改字段：{', '.join(sorted(unknown))}", status_code=400)
        for key, value in patch.items():
            if not isinstance(value, bool):
                return error_response(f"{key} 必须是布尔值", status_code=400)

        # 读-改-写整体加锁：批量勾选与单条编辑同时到达时不能互相覆盖。
        # get_book() 必须在锁**内**：留在锁外就等于用旧快照去覆盖并发提交的修改。
        with self.store.transaction():
            book = self.store.get_book(book_id)
            if not book:
                return self._book_missing_or_damaged_response(book_id)

            is_character_book = is_v2_book(book)
            updated, changed, missing = self._apply_bulk_patch(
                book, ordered, patch, is_character_book
            )
            # Nothing really changed: skip the rewrite entirely.
            if changed:
                try:
                    self.store.save_book(book, owned=True)
                except DamagedFileError as exc:
                    return self._damaged_error_response(exc)
                except Exception as exc:
                    # The in-memory copy is discarded on the next read, so a failed
                    # write cannot leave a half-applied state visible to the UI.
                    self.logger.exception("WorldInfo bulk update failed")
                    return _safe_server_error("保存失败", exc)

        # 状态清理必须放在落盘之后：写盘被拒时定时状态不能先被抹掉。
        # 已落盘后清理失败不能翻成 500（P2-2）。
        if changed:
            _clear_state_best_effort(self.logger, self.store.clear_entries_state, book_id, changed)

        return json_response({
            "success": True,
            "updated": updated,
            "changed": changed,
            "missing": missing,
            "revision": self.store.structure_revision(book),
        })

    @staticmethod
    def _apply_bulk_patch(
        book: dict[str, Any],
        ordered: list[str],
        patch: dict[str, Any],
        is_character_book: bool,
    ) -> tuple[list[dict[str, Any]], list[str], list[str]]:
        """Apply one bulk patch in memory and report what changed."""
        updated: list[dict[str, Any]] = []
        changed: list[str] = []
        missing: list[str] = []
        index = {str(item.get("uid")): item for item in book.get("entries") or []}
        for uid in ordered:
            item = index.get(uid)
            if item is None:
                missing.append(uid)
                continue
            data = item.setdefault("data", {})
            touched = False
            for key, value in patch.items():
                if key == "disable":
                    # V2 的权威字段是 enabled；Go through the shared helper so
                    # bulk edits write the same field as single-entry saves and
                    # the exported JSON can never disagree with the editor.
                    if set_entry_disabled(data, value, is_character_book):
                        touched = True
                elif bool(data.get(key, False)) is not value:
                    data[key] = value
                    touched = True
            if touched:
                changed.append(uid)
            updated.append({
                "uid": uid,
                "disable": entry_disabled(data, is_character_book),
                "constant": bool(data.get("constant")),
                "data": _entry_view(item, character_book=is_character_book)["data"],
            })
        return updated, changed, missing

    @_user_input_errors
    async def api_entries_bulk_delete(self):
        """Delete many entries with one write and one state cleanup pass."""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        book_id = str(payload.get("book_id") or "")
        if not book_id:
            return error_response("缺少世界书 ID", status_code=400)
        uids = payload.get("uids")
        if not isinstance(uids, list):
            return error_response("uids 必须是数组", status_code=400)
        oversized = _reject_oversized(uids, MAX_BULK_ENTRY_UIDS, "uids")
        if oversized:
            return oversized
        wanted: list[str] = []
        seen: set[str] = set()
        for value in uids:
            uid = str(value if value is not None else "").strip()
            if uid and uid not in seen:
                seen.add(uid)
                wanted.append(uid)
        if not wanted:
            return error_response("uids 不能为空", status_code=400)

        with self.store.transaction():
            book = self.store.get_book(book_id)
            if not book:
                return self._book_missing_or_damaged_response(book_id)
            existing = {str(item.get("uid")) for item in book.get("entries") or []}
            deleted = [uid for uid in wanted if uid in existing]
            missing = [uid for uid in wanted if uid not in existing]
            if deleted:
                drop = set(deleted)
                book["entries"] = [
                    item for item in book.get("entries") or []
                    if str(item.get("uid")) not in drop
                ]
                ui_order = book.get("ui_order")
                if isinstance(ui_order, list):
                    book["ui_order"] = [str(value) for value in ui_order if str(value) not in drop]
                try:
                    self.store.save_book(book, owned=True)
                except DamagedFileError as exc:
                    return self._damaged_error_response(exc)
                except Exception as exc:
                    self.logger.exception("WorldInfo bulk delete failed")
                    return _safe_server_error("删除失败", exc)

        if deleted:
            _clear_state_best_effort(self.logger, self.store.clear_entries_state, book_id, deleted)

        return json_response({
            "success": True,
            "deleted": len(deleted),
            "deleted_uids": deleted,
            "missing": missing,
            "revision": self.store.structure_revision(book),
        })

    @_user_input_errors
    async def api_entry_delete(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        book_id = str(payload.get("book_id") or "")
        if not book_id:
            return error_response("缺少世界书 ID", status_code=400)
        # ``0`` 是合法 UID（数组型世界书与 V2 的首条常见），不能用 truthiness 取值，
        # 否则 ``0 or ""`` 会把 uid 变成空串，0 号条目永远删不掉。
        raw_uid = payload.get("uid")
        uid = "" if raw_uid is None else str(raw_uid).strip()
        if not uid:
            return error_response("缺少条目 UID", status_code=400)
        with self.store.transaction():
            book = self.store.get_book(book_id)
            if not book:
                return self._book_missing_or_damaged_response(book_id)
            before = len(book.get("entries", []))
            book["entries"] = [item for item in book.get("entries", []) if str(item.get("uid")) != uid]
            if len(book["entries"]) == before:
                # 没删掉任何东西就不要写盘：既避免无意义的 fsync，也让「删除失败」
                # 不会顺手刷新 modified 时间。
                return json_response({
                    "deleted": False,
                    "revision": self.store.structure_revision(book),
                })
            # 与批量删除保持一致：展示顺序里也要摘掉这一条，否则 ui_order 会留下
            # 指向已删除条目的悬空 uid。
            ui_order = book.get("ui_order")
            if isinstance(ui_order, list):
                book["ui_order"] = [str(value) for value in ui_order if str(value) != uid]
            try:
                self.store.save_book(book, owned=True)
            except DamagedFileError as exc:
                return self._damaged_error_response(exc)
        _clear_state_best_effort(self.logger, self.store.clear_entry_state, book_id, uid)
        return json_response({
            "deleted": True,
            "revision": self.store.structure_revision(book),
        })

    @_user_input_errors
    async def api_entries_reorder(self):
        """Persist the display order of entries for the UI only.

        ST's insertion order is user data and drives activation
        priority, so a drag gesture must never rewrite ``order`` /
        ``insertion_order``. The display order lives in the book-level
        ``ui_order`` list, which is metadata and is never exported.
        """
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        book_id = str(payload.get("book_id") or "")
        if not book_id:
            return error_response("缺少世界书 ID", status_code=400)
        # 必须先判类型：直接迭代 `payload.get("uids") or []` 时，
        # 传整数抛 TypeError（500），传字符串 "123" 会被拆成 ["1","2","3"]（P1-3）。
        raw_uids = payload.get("uids")
        if not isinstance(raw_uids, list):
            return error_response("uids 必须是数组", status_code=400)
        oversized = _reject_oversized(raw_uids, MAX_BULK_ENTRY_UIDS, "uids")
        if oversized:
            return oversized
        # 去重 + strip：落盘时 save_book() 会去重，不去的话响应里的 ordered
        # 会比实际 ui_order 大，前端显示与真实状态对不上（P2-15）。
        uids = list(
            dict.fromkeys(
                str(item).strip()
                for item in raw_uids
                if item is not None and str(item).strip()
            )
        )
        if not uids:
            return error_response("缺少条目顺序", status_code=400)
        with self.store.transaction():
            book = self.store.get_book(book_id)
            if not book:
                return self._book_missing_or_damaged_response(book_id)
            items = list(book.get("entries") or [])
            known = [str(item.get("uid")) for item in items]
            known_set = set(known)
            ordered = [uid for uid in uids if uid in known_set]
            listed = set(ordered)
            ordered.extend(uid for uid in known if uid not in listed)
            book["ui_order"] = ordered
            try:
                self.store.save_book(book, owned=True)
            except DamagedFileError as exc:
                return self._damaged_error_response(exc)
        return json_response({
            "ordered": len(book.get("ui_order") or []),
            # 拖拽会改变分页结构，不返回 revision 的话前端只能沿用旧值，
            # 下一次续页会被 409 拒掉（P2-15）。
            "revision": self.store.structure_revision(book),
            "affects_activation": False,
        })

    async def api_import(self):
        # request.files() 本身也可能抛（multipart 解析失败 / 体积超限被网关截断），
        # 放进 try 才不会被 @_user_input_errors 之外的地方漏成 500（S-5）。
        try:
            files = await request.files()
        except Exception:
            self.logger.debug("WorldInfo: unable to read uploaded files", exc_info=True)
            return error_response("无法读取上传文件，请刷新 AstrBot 页面后重试", status_code=400)
        upload = files.get("file")
        # Duck typing keeps compatibility with AstrBot releases that expose the
        # upload object through request.files() but do not re-export its class.
        if upload is None or not callable(getattr(upload, "save", None)):
            return error_response("请选择 JSON 世界书文件", status_code=400)
        if PluginUploadFile is not None and not isinstance(upload, PluginUploadFile):
            return error_response("上传对象类型不受支持，请刷新 AstrBot 页面后重试", status_code=400)
        filename = Path(upload.filename or "worldbook.json").name
        if Path(filename).suffix.lower() != ".json":
            return error_response("目前仅支持 .json 文件", status_code=400)
        staging = self.store.root / "imports"
        temp_path = staging / f"{uuid.uuid4().hex}.json"
        try:
            # mkdir 必须在 try 内：目录不可写时抛的 OSError 带宿主机绝对路径，
            # 留在 try 外会直接冒到 Web 框架（0.4.6 P2-2）。
            staging.mkdir(parents=True, exist_ok=True)
            settings = self.store.get_settings()
            # 二次夹紧：手改 settings.json 写成 5000 时不能再绕过 1024 MiB 硬上限（P2-6）。
            max_mb = max(1, min(1024, safe_int(settings.get("max_import_mb"), MAX_IMPORT_MB)))
            max_bytes = max_mb * 1024 * 1024
            declared_size = getattr(upload, "size", None)
            # 适配器可能返回 ``""`` / 非数字字符串，裸 ``int()`` 会抛 ``ValueError``
            # 被下面的 except 转成 500，把 Python 原生英文异常文案暴露给前端（L-3）。
            # ``safe_int`` 对脏值回退 0，等于「没有声明大小」，后面的真实
            # ``stat().st_size`` 检查照旧生效。
            if declared_size is not None and safe_int(declared_size, 0) > max_bytes:
                return error_response(f"文件超过限制：{max_mb} MB", status_code=413)
            await upload.save(temp_path)
            size = temp_path.stat().st_size
            if size > max_bytes:
                return error_response(f"文件超过限制：{max_mb} MB", status_code=413)
            raw = temp_path.read_bytes()
            parsed = parse_worldbook(raw, filename)
            parsed["scope"] = self.store.default_scope()
            imported = self.store.add_book(parsed, owned=True)
            return json_response({
                "imported": True,
                "book": {
                    "id": imported["id"],
                    "name": imported["name"],
                    "entry_count": len(imported.get("entries", [])),
                    "format": imported.get("format"),
                },
            })
        except UnicodeDecodeError:
            return error_response("文件不是有效的 UTF-8 JSON（支持 UTF-8 BOM）", status_code=400)
        except json.JSONDecodeError as exc:
            return error_response(f"JSON 解析失败：第 {exc.lineno} 行，第 {exc.colno} 列：{exc.msg}", status_code=400)
        except DamagedFileError as exc:
            return self._damaged_error_response(exc)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        except Exception as exc:
            self.logger.exception("WorldInfo import failed")
            return _safe_server_error("导入失败", exc)
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except Exception:
                # 临时文件删不掉不影响本次导入结果；留下来也能给排查留个物证。
                self.logger.debug("WorldInfo: unable to remove import temp file %s", temp_path, exc_info=True)

    @_user_input_errors
    async def api_export(self):
        book_id = request.query.get("id", "")
        # 与批量导出保持一致改用只读视图：build_export() 自己会深拷贝源文档，
        # 再走 get_book() 的白白多一次整本深拷贝。
        book = self.store.get_book_view(book_id)
        if not book:
            return self._book_missing_or_damaged_response(book_id)
        # 复用 exporter 的同一个清理器：单本导出原先自己写了一套正则，
        # 既不管 Windows 保留名（CON / PRN 直接建不了文件）也不管长度上限。
        filename = safe_archive_name(book.get("name"), "worldbook")
        export_dir = self.store.root / "exports"
        path = export_dir / f"{uuid.uuid4().hex}.json"
        try:
            # mkdir / prune 也放进 try：二者都会抛 OSError，留在外面会绕过
            # 下面的脱敏分支（0.4.6 P2-2）。
            export_dir.mkdir(parents=True, exist_ok=True)
            self._prune_exports(export_dir)
            path.write_text(dumps_export(book), encoding="utf-8")
        except Exception as exc:
            # 不能只捕 OSError：``dumps_export`` 的 ``allow_nan=False`` 会对
            # 脏浮点抛 ValueError，那时既没有文件残留也没提示，外层
            # `@_user_input_errors` 还会把它当成「用户输入错」转成 400 ——
            # 与 ``api_export_batch`` 的 500 不一致（P2-14）。
            # 写一半就失败时不能把半截文件留在 exports/ 里：它会被当成
            # 正常缓存文件一直保留到过期（R2-4）。
            try:
                path.unlink(missing_ok=True)
            except OSError:
                self.logger.debug(
                    "WorldInfo: unable to remove failed export %s", path, exc_info=True
                )
            if isinstance(exc, OSError):
                # 响应体与 _safe_server_error() 同口径（只出 strerror / 类型名），
                # 但**必须记日志**：实测这一分支原先完全静默（exception / warning /
                # debug 各 0 次），磁盘满或目录被占时用户看到 500，管理员翻日志
                # 却找不到任何记录。P2-2 的诉求本来就是「不要静默」，只脱敏不记录
                # 等于半个静默（0.4.7 审核 §3 补充项）。
                self.logger.exception("WorldInfo: export failed")
                return error_response(
                    f"导出失败：{exc.strerror or type(exc).__name__}", status_code=500
                )
            self.logger.exception("WorldInfo: export serialisation failed")
            return error_response(
                f"导出失败：{type(exc).__name__}", status_code=500
            )
        return file_response(path, filename=f"{filename}.json", content_type="application/json; charset=utf-8")

    def _prune_exports(self, export_dir: Path, keep_seconds: int = EXPORT_RETENTION_SECONDS) -> None:
        """Delete stale generated export files without ever failing the request.

        除了按时间过期，还要封顶总容量：单本导出可能是几百 MB（整个
        source_document），光靠保留时长在频繁导出时会把磁盘吃满（R2-4）。
        """
        try:
            deadline = time.time() - keep_seconds
            survivors: list[tuple[float, int, Path]] = []
            for item in export_dir.iterdir():
                try:
                    if not item.is_file():
                        continue
                    stat = item.stat()
                    if stat.st_mtime < deadline:
                        item.unlink(missing_ok=True)
                    else:
                        survivors.append((stat.st_mtime, stat.st_size, item))
                except OSError:
                    continue
            total = sum(size for _mtime, size, _path in survivors)
            if total <= EXPORT_DIR_MAX_BYTES:
                return
            # 新的优先保留，从最旧的开始删到容量达标。
            for _mtime, size, path in sorted(survivors):
                if total <= EXPORT_DIR_MAX_BYTES:
                    break
                try:
                    path.unlink(missing_ok=True)
                    total -= size
                except OSError:
                    continue
        except OSError:
            return

    @_user_input_errors
    async def api_export_batch(self):
        """Export the selected worldbooks as one ZIP, grouped by worldbook group.

        The UI calls this only when more than one book is selected; a single
        book still uses :meth:`api_export` so users get a plain JSON file.
        """
        raw = str(request.query.get("ids", "") or "")
        ordered: list[str] = []
        seen: set[str] = set()
        for item in raw.split(","):
            book_id = item.strip()
            if book_id and book_id not in seen:
                seen.add(book_id)
                ordered.append(book_id)
        if not ordered:
            return error_response("请选择要导出的世界书", status_code=400)
        if len(ordered) > MAX_BATCH_EXPORT:
            return error_response(f"一次最多导出 {MAX_BATCH_EXPORT} 本世界书", status_code=400)

        books = []
        missing: list[str] = []
        damaged: list[dict[str, str]] = []
        for book_id in ordered:
            # get_book_view() shares the cache, which is safe here because
            # build_export() deep-copies the source document.
            book = self.store.get_book_view(book_id)
            if book:
                books.append(book)
                continue
            record = self.store.is_book_damaged(book_id)
            if record is not None:
                damaged.append(record)
            else:
                missing.append(book_id)
        if not books:
            if damaged:
                return error_response(
                    "所选世界书文件已损坏，请先备份并手动修复",
                    status_code=409,
                    data={"code": "DAMAGED_FILE", "damaged": damaged},
                )
            return error_response("世界书不存在", status_code=404)

        export_dir = self.store.root / "exports"
        path = export_dir / f"{uuid.uuid4().hex}.zip"
        try:
            # 同 api_export：mkdir / prune 必须在 try 内（0.4.6 P2-2）。
            export_dir.mkdir(parents=True, exist_ok=True)
            self._prune_exports(export_dir)
            summary = write_export_zip(books, self.store.list_groups(), path)
        except Exception as exc:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                # 半成品 ZIP 删不掉不影响错误响应；记录路径方便手动清理。
                self.logger.debug("WorldInfo: unable to remove failed export %s", path, exc_info=True)
            self.logger.exception("WorldInfo batch export failed")
            return _safe_server_error("导出失败", exc)

        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        # 损坏书原先被静默计入 missing 之外、日志里完全不提：用户勾了 3 本、
        # 只拿到 2 本，却没有任何线索（P2-16）。
        if damaged:
            self.logger.warning(
                "WorldInfo batch export: %d books, %d missing, %d damaged, %d members",
                len(books), len(missing), len(damaged), summary["count"],
            )
        else:
            self.logger.debug(
                "WorldInfo batch export: %d books, %d missing, %d members",
                len(books), len(missing), summary["count"],
            )
        return file_response(
            path,
            filename=f"worldinfo-export-{stamp}.zip",
            content_type="application/zip",
        )

    async def api_ui_state(self):
        """Return WebUI display preferences (collapsed groups, panel state).

        These live on the server because the plugin View runs in a sandboxed
        iframe without ``allow-same-origin``: every browser storage API throws
        ``SecurityError``, and ``window.name`` is wiped by both F5 and the SPA
        menu switch (the iframe is rebuilt). The host bridge exposes no storage
        either, so a server file is the only way to survive a refresh.

        Reads are always 200 with defaults for a missing / corrupt file.
        """
        return json_response({"state": self.store.get_ui_state()})

    @_user_input_errors
    async def api_ui_state_save(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        # ``save_ui_state()`` 校验字段白名单并对非法键抛 ValueError，
        # ``_user_input_errors`` 会把它转成 400。
        state, persisted = self.store.save_ui_state(payload)
        # ``persisted=False`` 不是错误：内存已经是运行时真源，磁盘是尽力而为。
        # UI 偏好写不进去不该打断用户，但字段必须诚实。
        return json_response({"state": state, "persisted": persisted})

    async def api_settings(self):
        return json_response({"settings": self.store.get_settings()})

    @_user_input_errors
    async def api_settings_save(self):
        # 静默容错会把「前端发错」变成「保存成功但什么都没变」。
        # 布尔型字段的归一化由 _normalize_settings() 负责（P1-1/P2-4）。
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        # 写接口必须严格：``{"enabled": "false"}`` 会被 ``_normalize_settings()``
        # 回退成默认值 ``True`` 并返回 200，等于用户想关掉引擎、界面显示成功、
        # 实际却把它悄悄打开了（P2-14）。磁盘读取路径仍然保留容错。
        error = _validate_settings_payload(payload)
        if error:
            return error_response(error, status_code=400)
        try:
            settings = self.store.save_settings(payload)
        except DamagedFileError as exc:
            return self._damaged_error_response(exc)
        self._write_config_settings(settings)
        return json_response({"settings": settings})

    async def api_targets(self):
        query = str(request.query.get("q", "") or "")
        kind = str(request.query.get("kind", "all") or "all")
        return json_response({"targets": self.store.list_targets(query=query, kind=kind)})

    # ------------------------------------------------------------------
    # 人格（AstrBot persona）代理
    # ------------------------------------------------------------------
    def _ctx_attr(self, name: str):
        """Read an attribute off ``self.context`` without assuming it exists.

        ``Star.context`` is a bare type annotation (``astrbot/core/star/base.py:23``),
        not a class attribute, so ``object.__new__(Main)`` instances — which the
        whole test suite uses — have no ``context`` at all. A single
        ``getattr(self.context, ...)`` therefore evaluates ``self.context``
        first and raises ``AttributeError`` before the default can apply.
        """
        return getattr(getattr(self, "context", None), name, None)

    async def api_personas(self):
        """List AstrBot personas so the WebUI can offer a picker.

        Read-only proxy. ``get_all_personas()`` hits the persona table, but the
        frontend only refreshes when a dialog opens, so this stays cheap.

        Returns ``available: False`` (not an error) when the running AstrBot has
        no persona manager or the lookup fails: the picker then renders
        "unavailable" instead of blaming the user's bindings.
        """
        persona_mgr = self._ctx_attr("persona_manager")
        if persona_mgr is None:
            return json_response({"personas": [], "available": False})
        try:
            raw_list = await persona_mgr.get_all_personas()
        except Exception:
            self.logger.debug("WorldInfo: failed to list personas", exc_info=True)
            return json_response({"personas": [], "available": False})

        items: list[dict[str, str]] = []
        seen: set[str] = set()
        for persona in raw_list or []:
            # 必须取业务 ID ``persona.persona_id``（str），不是自增主键
            # ``persona.id``（int）。两者在 AstrBot 里是不同的字段。
            pid = str(getattr(persona, "persona_id", "") or "").strip()
            if not pid or pid in seen:
                continue
            seen.add(pid)
            items.append({"id": pid, "name": pid})
        items.sort(key=lambda item: item["id"])
        return json_response({"personas": items, "available": True})

    async def api_platforms(self):
        names: list[str] = []
        available = True
        try:
            manager = self._ctx_attr("platform_manager")
            if manager is None:
                available = False
            else:
                # get_insts() is the documented accessor; fall back to the
                # attribute for releases that only expose the list directly.
                getter = getattr(manager, "get_insts", None)
                instances = getter() if callable(getter) else getattr(manager, "platform_insts", [])
                for inst in instances or []:
                    try:
                        name = inst.meta().name
                    except Exception:
                        continue
                    if name:
                        names.append(str(name))
        except Exception:
            available = False
            self.logger.debug("WorldInfo: unable to read the platform adapter list", exc_info=True)
        return json_response({"platforms": sorted(set(names)), "available": available})

    @_user_input_errors
    async def api_target_save(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        # 类型必须先校验：``str(["a:b:c"])`` 会得到 ``"['a:b:c']"``，长度与冒号都
        # 满足下面三条检查，最终把一段 Python 列表字面量写进 targets.json（P2-14）。
        raw_umo = payload.get("umo")
        if not isinstance(raw_umo, str):
            return error_response("请输入完整的 UMO", status_code=400)
        umo = raw_umo.strip()
        if not umo or len(umo) > 1024:
            return error_response("请输入完整的 UMO", status_code=400)
        # 必须是三段且每段都非空。旧实现只数冒号个数，于是
        # ":GroupMessage:123456"（平台为空）也能通过校验被写进注册表，
        # 而它永远不可能匹配任何真实会话。
        umo_parts = umo.split(":", 2)
        if len(umo_parts) != 3 or any(not part.strip() for part in umo_parts):
            return error_response(
                "会话标识格式应为 平台:消息类型:会话ID（三段均不能为空）",
                status_code=400,
            )
        # 只看平台后的消息类型段：平台名或 session_id 里含 "group" 会把私聊误判成群聊。
        message_type = umo_parts[1].lower()
        kind = "group" if "group" in message_type else "private"
        # display_name 必须是字符串（0.4.8 审核 P3-6）：旧写法用
        # ``str(payload.get(...) or "")``，传 ``["x"]`` 会把字面量
        # ``"['x']"`` 写进 targets.json，界面上就显示成方括号列表。
        # ``None`` 仍合法（表示没给），回退到 umo。
        raw_display = payload.get("display_name")
        if raw_display is not None and not isinstance(raw_display, str):
            return error_response("显示名称必须是字符串", status_code=400)
        # 截断必须包住回退后的 umo：``storage.register_target()`` 会按 160 截断落盘，
        # 只截 raw_display 的话，超长 umo 会让本次 POST 响应与后续 GET 不一致。
        display_name = ((raw_display or "").strip() or umo)[:160]
        try:
            self.store.register_target({"umo": umo, "kind": kind, "display_name": display_name, "source": "manual"})
        except DamagedFileError as exc:
            return self._damaged_error_response(exc)
        return json_response({"target": {"umo": umo, "kind": kind, "display_name": display_name, "source": "manual"}})

    @_user_input_errors
    async def api_target_delete(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        umo = str(payload.get("umo") or "").strip()
        if not umo:
            return error_response("缺少 UMO", status_code=400)
        try:
            deleted = self.store.unregister_target(umo)
        except DamagedFileError as exc:
            return self._damaged_error_response(exc)
        return json_response({"deleted": deleted})

    @_user_input_errors
    async def api_book_scope_save(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        book_id = str(payload.get("id") or "")
        # scope 传成字符串会被静默重置为 global，用户会以为改成功了（P2-4）。
        if not isinstance(payload.get("scope"), dict):
            return error_response("scope 必须是对象", status_code=400)
        scope = payload.get("scope")
        try:
            # set_book_scope() 内部走 validate_scope()：selected 模式下空列表会
            # 抛 ValueError，由下面的分支转成 400。这里不要再 normalize 一遍，
            # 否则校验会被提前"消化"掉。
            book = self.store.set_book_scope(book_id, scope)
        except DamagedFileError as exc:
            return self._damaged_error_response(exc)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        if not book:
            return self._book_missing_or_damaged_response(book_id)
        return json_response({"scope": book["scope"]})

    async def api_groups(self):
        return json_response({"groups": self.store.list_groups()})

    async def api_fields(self):
        """Expose the declarative field metadata used by the Plugin View."""
        payload = field_spec_payload()
        # ``position`` only becomes meaningful once the switch is on, so the
        # effective effect value is resolved against the live settings here.
        get_settings = getattr(self.store, "get_settings", None)
        settings = get_settings() if callable(get_settings) else {}
        payload["partialEnabled"] = {
            "position": bool((settings or {}).get("respect_position_order", False))
        }
        return json_response(payload)

    @_user_input_errors
    async def api_group_save(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("分组数据格式错误", status_code=400)
        # scope 传成字符串会被静默重置为 global / inherit，用户以为改成功了
        # （与 api_book_scope_save 同一口径，R2-6）。null 是合法的“继承”。
        if payload.get("scope") is not None and not isinstance(payload.get("scope"), dict):
            return error_response("scope 必须是对象或 null", status_code=400)
        try:
            group = self.store.save_group(payload)
        except DamagedFileError as exc:
            return self._damaged_error_response(exc)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        return json_response({"group": group})

    @_user_input_errors
    async def api_group_delete(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        group_id = str(payload.get("id") or "")
        if not group_id:
            return error_response("缺少分组 ID", status_code=400)
        try:
            deleted = self.store.delete_group(group_id)
        except DamagedFileError as exc:
            return self._damaged_error_response(exc)
        return json_response({"deleted": deleted})

    @_user_input_errors
    async def api_groups_reorder(self):
        payload = await request.json(default={})
        ids = payload.get("ids") if isinstance(payload, dict) else None
        if not isinstance(ids, list) or not ids:
            return error_response("缺少分组顺序", status_code=400)
        oversized = _reject_oversized(ids, MAX_BULK_BOOK_IDS, "ids")
        if oversized:
            return oversized
        try:
            groups = self.store.reorder_groups([str(item) for item in ids])
        except DamagedFileError as exc:
            return self._damaged_error_response(exc)
        return json_response({"groups": groups})

    @_user_input_errors
    async def api_books_move(self):
        payload = await request.json(default={})
        ids = payload.get("ids") if isinstance(payload, dict) else None
        if not isinstance(ids, list) or not ids:
            return error_response("请选择要移动的世界书", status_code=400)
        oversized = _reject_oversized(ids, MAX_BULK_BOOK_IDS, "ids")
        if oversized:
            return oversized
        # group_id 必须是字符串或 null（0.4.8 审核 P3-6）：旧写法用
        # ``payload.get("group_id") or None``，传 ``false`` / ``0`` 会被当成
        # 「没给」而**静默移到顶层** —— 用户以为移到了某个分组，实际上把书
        # 从分组里踢了出来。``None`` 与 ``""`` 仍表示顶层（既有契约）。
        raw_group_id = payload.get("group_id")
        if raw_group_id is not None and not isinstance(raw_group_id, str):
            return error_response("分组标识格式错误", status_code=400)
        group_id = raw_group_id.strip() or None if isinstance(raw_group_id, str) else None
        try:
            moved = self.store.move_books([str(item) for item in ids], group_id)
        except DamagedFileError as exc:
            return self._damaged_error_response(exc)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        return json_response({"moved": moved})

    @_user_input_errors
    async def api_books_reorder(self):
        payload = await request.json(default={})
        ids = payload.get("ids") if isinstance(payload, dict) else None
        if not isinstance(ids, list) or not ids:
            return error_response("缺少世界书顺序", status_code=400)
        oversized = _reject_oversized(ids, MAX_BULK_BOOK_IDS, "ids")
        if oversized:
            return oversized
        try:
            changed = self.store.reorder_books([str(item) for item in ids])
        except DamagedFileError as exc:
            return self._damaged_error_response(exc)
        return json_response({"changed": changed})

    @_user_input_errors
    async def api_books_toggle(self):
        """Bulk enable / disable, for the library multi-select bar.

        Per-book ``book/toggle`` still exists for the inline switch; this is the
        batch variant so selecting 20 books does not fire 20 round trips.

        Returns the number of books actually changed: a missing or damaged book
        is skipped rather than aborting the whole batch, and the count lets the
        caller report "已启用 N 本" truthfully (same contract as
        ``entries/bulk_delete``).
        """
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        ids = payload.get("ids")
        if not isinstance(ids, list) or not ids:
            return error_response("请选择要操作的世界书", status_code=400)
        oversized = _reject_oversized(ids, MAX_BULK_BOOK_IDS, "ids")
        if oversized:
            return oversized
        # 缺 enabled 字段时不能静默当成 false 把书全关掉（与 book/toggle 同口径）。
        if not isinstance(payload.get("enabled"), bool):
            return error_response("enabled 必须是布尔值", status_code=400)
        enabled = bool(payload["enabled"])

        # ID 语法先统一校验：`safe_id()` 对非法字符抛 ValueError，落到
        # `get_book()` 里会变成 500。语法错误是调用方 bug，应当 400；
        # 「语法合法但文件不存在」才走 skipped 路径（见下）。
        ordered: list[str] = []
        seen: set[str] = set()
        for raw in ids:
            try:
                book_id = safe_id(raw)
            except ValueError:
                return error_response(f"无效的世界书 ID：{raw}", status_code=400)
            if book_id not in seen:
                seen.add(book_id)
                ordered.append(book_id)

        changed = 0
        skipped: list[str] = []
        # 逐个「读-改-写」而不是批量持锁：save_book 内部各自加锁，
        # 中途某本损坏时只跳过它，不会把已写的几本回滚成不一致状态。
        for book_id in ordered:
            with self.store.transaction():
                book = self.store.get_book(book_id)
                if not book:
                    skipped.append(book_id)
                    continue
                # 幂等：已经是目标状态的书写一次盘只会白白清四层缓存、
                # 抬高 mtime，并让返回的 ``changed`` 与 docstring 承诺的
                # 「actually changed」不符（P2-10）。
                if bool(book.get("enabled", True)) == enabled:
                    continue
                book["enabled"] = enabled
                try:
                    self.store.save_book(book, owned=True)
                except DamagedFileError:
                    skipped.append(book_id)
                    continue
            changed += 1
        return json_response({"changed": changed, "skipped": skipped})

    async def api_damaged(self):
        """List data files that could not be read, so the UI can warn instead of dying."""
        return json_response({"damaged": self.store.damaged_files()})

    @_user_input_errors
    async def api_test(self):
        """Simulate one activation for the match-test panel.

        Runs on a worker thread because a large lorebook takes long enough to
        starve the event loop, and holds a single-flight slot so a second click
        returns 409 instead of queueing behind the first.

        Contract details that matter for isolation:
          * `book_ids` is the only source of scope truth (no `scope` object);
          * a disabled book the user asked for is re-enabled through a shallow
            shell, never by mutating the cached object;
          * the RNG is always request-private, so `seed: null` cannot advance
            the module-level generator the live hook shares.
        """
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)

        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return error_response("缺少模拟消息文本", status_code=400)
        if len(text) > MATCH_TEST_MAX_TEXT_CHARS:
            return error_response(
                f"模拟消息超过 {MATCH_TEST_MAX_TEXT_CHARS} 字符上限", status_code=400
            )

        raw_ids = payload.get("book_ids")
        if not isinstance(raw_ids, list):
            return error_response("缺少 book_ids", status_code=400)
        if len(raw_ids) > MATCH_TEST_MAX_BOOK_IDS:
            return error_response(
                f"book_ids 最多 {MATCH_TEST_MAX_BOOK_IDS} 项（收到 {len(raw_ids)} 项）",
                status_code=400,
            )
        book_ids: list[str] = []
        seen_ids: set[str] = set()
        for raw in raw_ids:
            try:
                value = safe_id(raw)
            except ValueError:
                return error_response(f"无效的世界书 ID：{raw}", status_code=400)
            if value not in seen_ids:
                seen_ids.add(value)
                book_ids.append(value)
        if not book_ids:
            return error_response("至少选择一本世界书", status_code=400)

        include_disabled = payload.get("include_disabled_books", False)
        if not isinstance(include_disabled, bool):
            return error_response("include_disabled_books 必须是布尔值", status_code=400)

        overrides, override_error = merge_test_overrides(payload.get("overrides"))
        if override_error:
            return error_response(override_error, status_code=400)

        seed = payload.get("seed")
        if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
            return error_response("seed 必须是整数或 null", status_code=400)
        blocked_limit = _clamp_blocked_limit(payload.get("blocked_limit"))

        # Single flight. Check and set happen with no ``await`` between them so
        # two concurrent requests can never both observe an idle slot.
        if self._match_test_busy:
            return error_response("已有匹配测试正在运行，请稍后再试", status_code=409)
        self._match_test_busy = True

        task: Any = None

        def _release() -> None:
            self._match_test_busy = False
            self._match_test_task = None

        try:
            settings = copy.deepcopy(self.store.get_settings())
            settings.update(overrides)

            books: list[dict[str, Any]] = []
            skipped_books: list[dict[str, Any]] = []
            forced_disabled: list[str] = []
            entries_total = 0
            for book_id in book_ids:
                view = self.store.get_book_view(book_id)
                if not view:
                    # G1: 损坏书必须与「文件不存在」区分，否则面板会提示用户
                    # 去重新导入一本其实还在、只是读不出来的书。
                    reason = "damaged" if self.store.is_book_damaged(book_id) else "missing"
                    skipped_books.append({"id": book_id, "name": "", "reason": reason})
                    continue
                entries = view.get("entries") or []
                entries_total += len(entries)
                if not entries:
                    # 先判空：一本没有条目的书既没被「强制启用」，也没什么可扫描的，
                    # 记进 forced_disabled 会让面板给出误导性的说明。
                    skipped_books.append({
                        "id": book_id,
                        "name": view.get("name", ""),
                        "reason": "no_entries",
                    })
                    continue
                if not view.get("enabled", True):
                    if not include_disabled:
                        skipped_books.append({
                            "id": book_id,
                            "name": view.get("name", ""),
                            "reason": "disabled",
                        })
                        continue
                    # Shallow shell: a new top-level dict with an overridden
                    # flag. The cached object, its identity and its entries list
                    # stay untouched, and the matcher still copies each entry.
                    view = {**view, "enabled": True}
                    forced_disabled.append(book_id)
                books.append(view)

            book_formats = {str(book.get("id")): str(book.get("format", "")) for book in books}

            # Never ``None``: a null seed means "results are not reproducible",
            # not "share the process-wide generator with the live hook".
            test_rng = random.Random() if seed is None else random.Random(seed)

            task = asyncio.create_task(asyncio.to_thread(
                run_match_test_snapshot,
                books=books,
                text=text,
                settings=settings,
                rng=test_rng,
                book_formats=book_formats,
                books_total=len(book_ids),
                entries_total=entries_total,
                skipped_books=skipped_books,
                forced_disabled_books=forced_disabled,
                blocked_limit=blocked_limit,
            ))
            self._match_test_task = task
            outcome = await asyncio.shield(task)
        except asyncio.CancelledError:
            if task is None:
                _release()
            else:
                # The client went away. The worker thread is already running and
                # cannot be interrupted, so keep the slot occupied until it
                # really finishes instead of letting a new test overlap it.
                def _release_after_finish(finished: Any) -> None:
                    # 没人 await 这个 task 了，异常不会被取走，asyncio 会在垃圾
                    # 回收时打 "Task exception was never retrieved"。这里主动消费
                    # 一次（cancelled 的 task 调 exception() 会抛，跳过即可）。
                    if not finished.cancelled():
                        finished.exception()
                    _release()

                task.add_done_callback(_release_after_finish)
            raise
        except Exception as err:
            _release()
            self.logger.exception("WorldInfo match test failed")
            # 与其余 4 处 500 兜底同口径：不把 OSError 里的宿主机绝对路径回显给浏览器。
            # 旧写法用裸 `{err}`，比 `{type(exc).__name__}: {exc}` 泄得还多（连类型都省了）。
            return _safe_server_error("匹配测试失败", err)

        _release()
        return json_response(outcome)

    # ------------------------------------------------------------------
    # LLM runtime hook
    # ------------------------------------------------------------------
    @filter.on_llm_request()
    async def inject_world_info(self, event: AstrMessageEvent, req: ProviderRequest):
        """LLM Hook 入口：任何异常都不能把整轮对话打掉。

        世界书只是提示词增强，读取失败 / 配置脏值 / 磁盘抖动都必须降级为
        「本轮不注入」，绝不能向上抛给 AstrBot 的 LLM 请求链路（P1-1）。
        具体的三段计时与业务逻辑在 :meth:`_inject_world_info_impl` 里。
        """
        try:
            await self._inject_world_info_impl(event, req)
        except asyncio.CancelledError:
            raise
        except Exception:
            if self.logger:
                self.logger.exception(
                    "WorldInfo LLM Hook 执行异常，已跳过本轮注入（不影响对话继续）"
                )

    async def _resolve_current_persona_id(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
        umo: str,
    ) -> str | None:
        """Resolve the active ``persona_id`` using only public AstrBot APIs.

        Tier 1  ``req.conversation.persona_id``（0 次 DB）
                本地 runner 在 ``_decorate_llm_request()`` 里已经把该轮
                ``Conversation`` 挂到 ``req`` 上，所以这是同一个对象。
                若对象存在但 ``persona_id`` 为空（=「跟随默认人格」，dataclass
                默认值就是 ``""``），**直接跳到 Tier 3** —— 再去
                ``conversation_manager`` 查一遍拿到的是同一行，纯属浪费。

        Tier 2  ``conversation_manager``（1 次 DB，**仅当** ``req`` 上没有
                Conversation 时）
                第三方 runner（dify / coze / dashscope）在
                ``third_party.py:292`` 用裸 ``ProviderRequest()``，``conversation``
                全程是 ``None``，只能回查。**查库抛异常时直接返回 ``None``**，
                不回落 Tier 3 —— 此时会话绑了什么人格完全未知，拿默认人格去
                顶替等于把别的角色的专属世界书注入进来（fail-closed）。

        Tier 3  ``persona_manager.get_default_persona_v3(umo)``
                覆盖「会话没显式设人格」与「首轮对话」两种情况。该方法的
                ``get_conf(None)`` 会回落到默认配置（``astrbot_config_mgr.py:154``），
                所以传空 umo 安全。

        返回 ``None`` 表示「拿不到人格」，调用方按 fail-closed 处理。

        已知边界：``get_default_persona_v3()`` **不读**
        ``session_service_config.persona_id``（会话级强制人格）。AstrBot 4.29.4
        里没有任何写入方会写那个键，所以当前与
        ``resolve_selected_persona()`` 等价；若未来开放该功能，Tier 3 需要
        换成后者。
        """
        conv = getattr(req, "conversation", None)

        if conv is not None:
            raw_pid = str(getattr(conv, "persona_id", None) or "").strip()
            if raw_pid:
                return None if _is_no_persona(raw_pid) else raw_pid
        elif umo:
            conv_mgr = self._ctx_attr("conversation_manager")
            if conv_mgr is not None:
                try:
                    cid = await conv_mgr.get_curr_conversation_id(umo)
                    if cid:
                        stored = await conv_mgr.get_conversation(umo, cid)
                        raw_pid = str(getattr(stored, "persona_id", None) or "").strip()
                        if raw_pid:
                            return None if _is_no_persona(raw_pid) else raw_pid
                except Exception:
                    # 查库失败必须 fail-closed，不能落到 Tier 3 拿默认人格：
                    # Tier 2 只在「req 上没有 Conversation」时（第三方 runner）
                    # 才会走到，此时会话实际绑了哪个人格**完全未知**。继续
                    # 取默认人格会把「默认人格的专属世界书」注入到一个可能绑定
                    # 了其他角色的会话里 —— 正是 fail-closed 要防的事。
                    self.logger.debug(
                        "WorldInfo: conversation_manager persona lookup failed "
                        "(fail-closed: persona-restricted books skipped this turn)",
                        exc_info=True,
                    )
                    return None

        persona_mgr = self._ctx_attr("persona_manager")
        if persona_mgr is not None:
            try:
                default_persona = await persona_mgr.get_default_persona_v3(
                    umo=umo or None
                )
                if isinstance(default_persona, dict):
                    default_pid = str(default_persona.get("name") or "").strip()
                    if default_pid and not _is_no_persona(default_pid):
                        return default_pid
            except Exception:
                self.logger.debug(
                    "WorldInfo: default persona lookup failed",
                    exc_info=True,
                )

        return None

    async def _inject_world_info_impl(self, event: AstrMessageEvent, req: ProviderRequest):
        # 本函数整体同步执行在事件循环上（AstrBot 的 call_event_hook 直接
        # await handler，没有线程池），所以每一毫秒都在阻塞整个进程。
        # 三段打点只用于验收定位，4 次 perf_counter 合计 < 0.001 ms。
        _stage = {"start": time.perf_counter(), "prep": 0.0, "scan": 0.0}

        def _log_timing() -> None:
            if not self.logger:
                return
            end = time.perf_counter()
            self.logger.debug(
                "WorldInfo hook took %.1f ms (prep=%.1f, scan=%.1f, io=%.1f)",
                (end - _stage["start"]) * 1000,
                (_stage["prep"] - _stage["start"]) * 1000,
                (_stage["scan"] - _stage["prep"]) * 1000,
                (end - _stage["scan"]) * 1000,
            )

        target = describe_event_target(event)
        umo = target.get("umo", "")
        if umo:
            # The native AstrBot plugin config exposes an UMO chooser as well,
            # while this registry powers per-worldbook binding in the ST-like UI.
            # targets.json 损坏时跳过登记：首次损坏已 warning，不能让异常
            # 把整轮对话注入搞崩。
            # 也不能只捕 DamagedFileError：磁盘瞬时抖动（杀软扫描、目录只读）
            # 抛的 OSError 会一路冒到外层，把本轮本可正常完成的注入一起放弃（P2-12）。
            try:
                self.store.register_target(target)
            except DamagedFileError:
                pass
            except Exception:
                self.logger.debug(
                    "WorldInfo: register_target skipped due to transient error",
                    exc_info=True,
                )

        settings = self.store.get_settings()
        if not settings.get("enabled", True):
            return
        # Filter by metadata first: list_books() already carries the resolved
        # scope, so unrelated books never need a full JSON read.
        all_meta = self.store.list_books()
        enabled_meta = [item for item in all_meta if item.get("enabled", True)]
        if not enabled_meta:
            return

        # 门控：只有存在「已启用且绑定了人格」的书时才去解析当前人格。
        # 未使用本功能的用户（绝大多数）因此完全不碰 persona / conversation
        # manager —— 这条路径原本是零 IO 的同步快路径。
        needs_persona = any(
            (item.get("scope") or {}).get("persona_mode") == PERSONA_MODE_SELECTED
            for item in enabled_meta
        )
        persona_id: str | None = None
        if needs_persona:
            persona_id = await self._resolve_current_persona_id(event, req, umo)
            if persona_id is None:
                self.logger.debug(
                    "WorldInfo: active persona unavailable for umo=%s; "
                    "persona-restricted books skipped this turn",
                    umo,
                )

        books_meta = [
            item
            for item in enabled_meta
            if book_applies_to_target(item, umo, None, persona_id=persona_id)
        ]
        if needs_persona and self.logger:
            # 人格绑定出错时用户只能看到「书没注入」，因为整个 selection 都是
            # 静默的。把命中结果打到 debug，排查时一眼能看出是人格没解析到还是
            # 绑定写错了。非 DEBUG 级别下 loguru 不会格式化参数，开销可忽略。
            self.logger.debug(
                "WorldInfo: persona=%r selected %d/%d books: %s",
                persona_id,
                len(books_meta),
                len(enabled_meta),
                [item.get("name") for item in books_meta],
            )
        if not books_meta:
            return
        books = [book for book in (self.store.get_book_view(item["id"]) for item in books_meta) if book]
        if not books:
            return

        state = self.store.get_session_state(umo) if umo else {"entries": {}}
        entries_state = state.get("entries")
        if not isinstance(entries_state, dict):
            entries_state = {}
            state["entries"] = entries_state
        try:
            sender_name = event.get_sender_name() if settings.get("include_names", True) else ""
        except Exception:
            sender_name = ""

        # BUG-10：`count_visible_messages()` 直接读 `len(req.contexts)+1`，而
        # AstrBot 会把截断 / 压缩后的短历史写回数据库，于是这个值会**回落或
        # 冻结**。用它直接算 `elapsed` 会让 sticky 永不过期（永久强制注入）或
        # 立刻失效，cooldown 更会死锁。改成经会话级单调时钟推进后再用。
        visible_count = count_visible_messages(req)
        had_session_data = bool(entries_state) or "message_clock" in state
        # 把原始 len(contexts) 也传进去：`visible` 把本轮 prompt 折进去了，
        # 用户发一条纯图片消息（prompt == ""）时会被误判成 /reset，把整个会话
        # 的定时器清空（P1-5）。只有 contexts 真的为空才算新会话。
        context_count = count_context_messages(req)
        message_count, clock_reset = advance_message_clock(
            state, visible_count, context_count=context_count
        )
        if clock_reset:
            # 用户清空对话开了新会话：旧会话的定时器不能串进来。
            entries_state.clear()
        # OPT-3 方案 3B：走 store 的全层只读规范化缓存，避免每轮对全部条目
        # 重跑 normalize_entry() 的深拷贝。缓存按书籍对象身份绑定，写路径失效
        # 后下一轮自然是新对象，不会命中过期快照。取不到时（例如外部传入的
        # 极简 store）自动回退到 0.4.0 的逐条深拷贝路径。
        prepared = apply_timed_effects(
            books,
            state,
            message_count,
            normalized_getter=self.store.get_normalized_book,
        )
        _stage["prep"] = time.perf_counter()
        # Per-entry scanDepth overrides may be deeper than the global default;
        # read them from the already-normalised runtime view instead of
        # normalising every entry a second time here.
        max_entry_depth = required_scan_depth(prepared, max(0, int(settings.get("scan_depth", 3))))
        segments, _ = build_scan_segments(
            req,
            max_entry_depth,
            resolve_name_mode(settings),
            str(sender_name or ""),
        )
        result = run_activation(prepared, segments, settings)

        # Presentation ordering. ST's insertion positions cannot be
        # reproduced through a single dynamic-context slot, but when the user
        # opts in we at least keep the relative order inside the block faithful
        # and drop Outlet / out-of-enum positions (ST's render switch
        # has an empty default branch, so those never reach the prompt).
        def _report_skipped(reason: str, item: dict, position: int) -> None:
            # 两条都是 debug：这条路径在每次 LLM 请求里都会走到，
            # 只要库里存在一条越界 position 的条目，warning 就会把日常日志刷满。
            # ST 的渲染 switch 本就丢弃 0-7 之外的位置，这里不是故障。
            if reason == "outlet":
                self.logger.debug(
                    "WorldInfo skipped Outlet entry %s:%s (position=7)",
                    item.get("book_id"), item.get("uid"),
                )
                return
            self.logger.debug(
                "WorldInfo skipped entry %s:%s with unknown position %r; "
                "ST never injects positions outside 0-7",
                item.get("book_id"), item.get("uid"), position,
            )

        activated = order_block(
            result["activated"],
            {book.get("id", ""): book.get("format", "") for book in prepared},
            enabled=bool(settings.get("respect_position_order", False)),
            on_skip=_report_skipped,
        )
        _stage["scan"] = time.perf_counter()

        activated_lines: list[str] = []
        # Build the state changes in memory first. Nothing is persisted until the
        # temporary TextPart is actually part of the request, so a failed
        # injection never starts sticky/cooldown/delay timers.
        pending_entries_state: dict[str, dict] = {}
        # Timing bookkeeping covers every entry the matcher activated, including
        # Outlet / unknown-position entries that are later dropped from the
        # rendered block. ST also counts them as activated, and recording
        # them keeps cooldown/sticky counters from re-firing them forever.
        # NOTE: this loop must stay on ``result["activated"]``, never on the
        # rendered subset — otherwise Outlet entries would re-consume budget.
        for item in result["activated"]:
            if item["entry"].get("_worldinfo_sticky_forced"):
                continue
            # OPT-4 方案 4A：只有真正依赖 last_activated_message_count 的条目
            # 才需要落盘。delay 只比较 message_count < delay，从不读这个计数器，
            # 因此普通条目与纯 delay 条目都不必产生写盘。
            if not _entry_needs_session_state(item["entry"]):
                continue
            key = f"{item.get('book_id')}:{item.get('uid')}"
            pending_entries_state[key] = {
                "last_activated_message_count": message_count,
            }
        activated_lines, dynamic_context = render_dynamic_context(
            activated,
            show_source_tags=bool(settings.get("show_source_tags", True)),
        )

        # BUG-10 落盘判定。三条件任一成立就要写，核心是「累加型时钟不允许
        # 选择性停写」：
        #   1. 本轮有新激活的定时条目 —— 必须记住 last_activated；
        #   2. 会话文件已存在 —— 时钟必须连续，否则增量丢失会导致倒退/冻结；
        #   3. 生效书库里还有定时条目 —— 让纯 delay 书从第 1 轮就建立时钟，
        #      否则 max_turns 较小或触发 llm_compress 时 delay 永远解不了锁。
        # `has_timed_effects` 是 0.4.1 就建好但一直没人读的预留标记，这里只做
        # O(书数) 次属性读取（缓存已被上面的 apply_timed_effects 焐热）。
        # 无定时条目的书库：三条全假 → 永不创建 session 文件，0 写盘保持不变。
        normalized_getter = getattr(self.store, "get_normalized_book", None)
        any_timed_book = False
        if callable(normalized_getter):
            for book in books:
                cached = normalized_getter(book)
                if cached is not None and cached.has_timed_effects:
                    any_timed_book = True
                    break
        need_clock_write = (
            bool(pending_entries_state) or had_session_data or any_timed_book
        )

        def _commit_state() -> None:
            """Persist this turn's activation bookkeeping and the monotonic clock.

            写盘失败只记 warning、绝不向外抛：调用点已经在 ``parts.append(part)``
            之后，异常冒到外层会被打印成「本轮注入已跳过」，而实际上内容已经
            进了 prompt（低危 3）。
            """
            if not need_clock_write:
                return
            try:
                if pending_entries_state:
                    entries_state.update(pending_entries_state)
                    _prune_session_entries(
                        entries_state,
                        prepared_books=prepared,
                        pending_keys=set(pending_entries_state),
                        message_count=message_count,
                    )
                # 时钟是**累加**量：一旦会话开始计时就必须每轮连续落盘，否则漏写
                # 那一次的增量会永久丢失，下一轮算出的时钟比上一轮还小（时钟倒退），
                # 或者干脆冻结 —— BUG-10 会以新形态原样回来。
                state["message_clock"] = message_count
                state["last_visible_count"] = visible_count
                # 下一轮判 `/reset` 要靠它（F-9）：`last_visible_count` 会把本轮
                # prompt 折进去，历史被 `llm_compress` 压到 1 条摘要又恰好发纯图片时
                # 会掉到 1，于是「上一轮有历史」这条信息就丢了。原始 context 条数
                # 不受 prompt 影响，单独存一份。
                state["last_context_count"] = context_count
                if umo:
                    self.store.save_session_state(umo, state)
            except Exception:
                self.logger.warning(
                    "WorldInfo: session state write failed; injection already applied",
                    exc_info=True,
                )

        if not activated_lines:
            # Only Outlet / unknown-position / empty bodies: there is no normal
            # TextPart that could fail, so the bookkeeping is still committed to
            # keep those entries from re-consuming budget every turn.
            _commit_state()
            _log_timing()
            return

        # 先建 part 并 mark_as_temp()，确认这一步能成功之后再碰请求对象：
        # 反过来的话，标记失败提前 return 时已经往 req 上挂了一个空列表，
        # 等于在「本轮不注入」的情况下还是改了请求（S-5）。
        part = TextPart(text=dynamic_context)
        mark_as_temp = getattr(part, "mark_as_temp", None)
        if not callable(mark_as_temp):
            self.logger.error(
                "当前 AstrBot 缺少 TextPart.mark_as_temp()；为避免世界书内容进入持久会话历史，本轮跳过注入。请升级到 AstrBot 4.24.0 或更高版本。"
            )
            return
        try:
            marked_part = mark_as_temp()
            if marked_part is not None:
                part = marked_part
        except Exception:
            self.logger.exception("Failed to mark WorldInfo context as temporary; injection skipped for cache/history safety")
            return
        parts = getattr(req, "extra_user_content_parts", None)
        if parts is None:
            parts = []
            req.extra_user_content_parts = parts
        try:
            parts.append(part)
        except Exception:
            self.logger.exception("Failed to append WorldInfo context part; injection skipped for cache/history safety")
            return
        _commit_state()
        _log_timing()
        self.logger.debug(
            "WorldInfo injected: %d entries, %d chars, %d recursion passes",
            len(activated_lines), len(dynamic_context), result.get("passes", 1),
        )

    async def terminate(self):
        """Nothing to shut down here.

        The match-test panel may have a short-lived worker thread in flight when
        the plugin is released. It only reads books/settings and writes nothing,
        so it cannot corrupt data; it simply runs to completion and its result is
        discarded. We deliberately do not block unload on it: awaiting a thread
        here would delay every reload and the thread cannot be cancelled anyway.
        """
        return
