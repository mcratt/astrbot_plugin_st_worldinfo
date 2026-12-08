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
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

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
    assign_vector_keys,
    dumps_export,
    entry_disabled,
    expand_basic_macros,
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
from .core.macros import expand_render_macros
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
    DEFAULT_MIN_ACTIVATIONS_DEPTH_MAX,
    INSERTION_STRATEGIES,
    as_list,
    configure_regex_cache,
    regex_engine_info,
    required_scan_depth,
)
from .core.positions import entry_position, order_block
from .core.vector import (
    MAX_SIMILARITY_THRESHOLD,
    MIN_SIMILARITY_THRESHOLD,
    cache_signature,
    clamp_threshold,
    content_hash,
    entry_index_text,
    l2_normalize,
    recall,
)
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
        # 来源优先级：未知值必须明确报错，不能交给 _normalize_settings() 静默
        # 回退 evenly —— 用户选了 persona_first 却读回 evenly 会以为「改了没用」。
        if key == "insertion_strategy" and value is not None:
            if not isinstance(value, str) or value not in INSERTION_STRATEGIES:
                return "insertion_strategy 只能是 evenly / persona_first / global_first"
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
            "min_activations",
            "min_activations_depth_max",
            "vector_max_hits",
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
        if key == "min_activations" and isinstance(value, int) and value < 0:
            return "min_activations 不能为负数"
        if key == "min_activations_depth_max" and isinstance(value, int) and value < 0:
            return "min_activations_depth_max 不能为负数"
        if key == "max_import_mb" and isinstance(value, int) and value < 1:
            return "max_import_mb 必须大于等于 1"
        # 向量服务商 ID：必须是字符串。传数字会让下游 ``.strip()`` 抛
        # AttributeError，返回 500 而不是可读的 400。
        if key == "vector_provider_id" and value is not None and not isinstance(value, str):
            return "vector_provider_id 必须是字符串"
        if key == "vector_max_hits" and isinstance(value, int) and value < 0:
            return "vector_max_hits 不能为负数"
        # 阈值是浮点，不能走上面的整数分支：单独判类型与范围。
        if key == "vector_threshold" and value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return "vector_threshold 必须是数字"
            if not math.isfinite(float(value)):
                return "vector_threshold 必须是有限数字"
            if not (MIN_SIMILARITY_THRESHOLD <= float(value) <= MAX_SIMILARITY_THRESHOLD):
                return (
                    f"vector_threshold 必须在 {MIN_SIMILARITY_THRESHOLD}~"
                    f"{MAX_SIMILARITY_THRESHOLD} 之间"
                )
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


def _estimate_tokens(text: str) -> int:
    """粗略估算一段文本的 token 数，**仅用于日志**。

    按中英混排的常见经验值加权：非 ASCII（中日韩）字符约 0.7 token/字，
    ASCII 字符约 0.25 token/字。纯标准库、不加载 tokenizer —— 这里只需要一个
    量级判断（「这一轮是不是塞太多了」），精确值由模型自己的 tokenizer 决定，
    为此引入 `tiktoken` 这类依赖不值得。

    空串返回 0；非空至少返回 1，避免短文本显示成「约 0 tokens」。
    """
    if not text:
        return 0
    ascii_len = sum(1 for ch in text if ch.isascii())
    non_ascii_len = len(text) - ascii_len
    return max(1, round(non_ascii_len * 0.7 + ascii_len * 0.25))


def render_dynamic_context(
    activated: list[dict[str, Any]],
    *,
    show_source_tags: bool = True,
    expand_macros: bool = False,
    macro_user: str = "",
    macro_char: str = "",
    rng: random.Random | None = None,
    now: datetime | None = None,
    message_count: int = 0,
) -> tuple[list[str], str]:
    """Render one injected block. Pure: no request, store or logging state.

    Shared by the LLM hook and the match-test panel so the panel can never
    drift from what is really injected. The hook ignores the returned block;
    it only uses ``lines`` for its log line and builds nothing itself.

    ``expand_macros`` 打开后展开正文里的无状态宏（见 ``core/macros.py``）：

    * 身份类：``{{user}}`` / ``{{char}}``
    * 注释与排版：``{{// ...}}``、``{{trim}}``、``{{newline}}``、``{{space}}``、``{{noop}}``
    * 时间日期：``{{time}}``、``{{date}}``、``{{weekday}}``、``{{isotime}}``、
      ``{{isodate}}``、``{{datetimeformat::...}}``
    * 随机与骰子：``{{random}}``、``{{pick}}``、``{{roll}}``

    默认 ``False`` 且**逐字保留原正文**：未经用户同意改写字面量是不可接受的
    （正则示例、教程正文里真的有 ``{{char}}`` 字样）。

    三个可选参数都有安全默认值，现有调用零改动：

    * ``rng`` —— 让匹配测试面板的 ``seed`` 对 ``{{random}}`` / ``{{roll}}`` 可复现；
    * ``now`` —— 让时间宏在单测里可钉死；
    * ``message_count`` —— 进 ``{{pick}}`` 的确定性种子，使同一轮稳定、跳轮变化。

    只作用于渲染出的副本，``item`` / ``entry`` 里的正文永不被回写。

    Returns ``(lines, block)``; ``block`` is empty exactly when ``lines`` is.
    """
    lines: list[str] = []
    for item in activated:
        entry = item.get("entry") or {}
        content = str(item.get("clean_content") or entry.get("content") or "").strip()
        if not content:
            continue
        if expand_macros and "{{" in content:
            # 必须用渲染专用的 ``expand_render_macros`` 而不是
            # ``expand_basic_macros``：后者只认 ``{{user}}`` / ``{{char}}``。
            # 两者都保证不可信昵称永远在**最后一步**单次替换，零二次注入。
            book_id = str(item.get("book_id") or "")
            uid = _coerce_uid(item.get("uid")) or _coerce_uid(entry.get("uid"))
            content = expand_render_macros(
                content,
                user_name=macro_user,
                char_name=macro_char,
                rng=rng,
                now=now,
                pick_seed=f"{book_id}:{uid}:{message_count}",
            ).strip()
            # 只含 ``{{// 注释}}`` 的条目展开后会变成空串。此时必须跳过，
            # 否则会输出一个空的 ``<world_info>`` 标签（看起来像注入了空条目）。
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
MATCH_TEST_DEFAULT_BLOCKED_LIMIT = 50# 面板只允许勾选，200 本已经远超正常使用；上限是为了防止手工构造的请求
# 把整个书库一次性拖进单次匹配测试。
MATCH_TEST_MAX_BOOK_IDS = 200
MATCH_TEST_MAX_CONTENT_CHARS = 20000
# 面板里 ``{{user}}`` / ``{{char}}`` 的取值长度上限。人格名与群昵称都远短于
# 这个数；上限只用来拦住把整段正文塞进宏里的异常请求。
MATCH_TEST_MAX_MACRO_CHARS = 256

# ---------------------------------------------------------------------------
# 向量召回（0.6.0）
# ---------------------------------------------------------------------------
#
# Hook 路径必须**绝不卡聊天**：世界书注入发生在每轮对话的关键路径上，
# 一个慢的 embedding 服务（云端 500ms+、超时 30s）会把整个回复拖死。
# 因此线上只给几秒，超时立刻降级回关键词匹配 —— 关键词路径本来就是完整的
# 召回手段，向量只是增强。首次全量建库放在 WebUI 手动按钮里用长超时跑。
#
# 6.0s 而不是 4.0s：实测热态中位 0.84s、最快 0.29s，正常路径远用不满；
# 但冷启动含 TLS 握手时连续 4 次测得 2.61s → 3.38s → 1.04s → 0.30s，
# 4.0s 预算在抖动峰值下只差 0.6s，且实测中确实出现过一次静默降级
# （同一查询在 4s 下返回 0 命中、在 60s 下最高分 0.5371，手工复算确认
# 评分逻辑本身无误）。多给 2 秒只在极端抖动时兜底，不影响正常延迟。
VECTOR_HOOK_TIMEOUT = 6.0
"""Hook 内单次 query embedding 的超时（秒）。"""

VECTOR_BUILD_TIMEOUT = 600.0
"""后台构建的总超时（秒）。

从 120s 提到 600s 是实机测出来的：3,555 条 4096 维在 Qwen3-Embedding-8B 上
远超 120 秒，首次实现就因单请求阻塞而超时。现在构建是后台任务（HTTP 请求
立即返回），所以这个上限只是防卡死，不再受浏览器请求超时限制。
"""

VECTOR_BUILD_BATCH = 16
"""每批送去 embedding 的条目数。分批是为了让进度条动起来、也让失败可重试。"""

VECTOR_INDEX_MAX_CHARS = 4000
"""单条索引文本的字符上限。embedding 模型通常有 token 上限，正文过长会被
服务端静默截断甚至报错；关键词在前，所以截断只影响正文尾部。"""


def _coerce_uid(value: Any) -> str:
    """把条目 UID 统一成字符串，``0`` 视作合法值。

    ``str(x or "")`` 这种写法会吞掉**整数 0** —— 而数组型世界书（
    ``st_entries_array``）的首项下标正是 ``"0"``。被吞掉的那条条目就永远进不了
    召回池，表现为「勾了向量化却一直显示待索引」（P3-3）。

    同理不能用 ``item.get("uid", default)``：**键存在但值为 null 时不走 default**，
    ``str(None)`` 会得到字面量 ``"None"``，被当成真 UID 白算一次 embedding 并在
    缓存里留下永远匹配不上的记录（r8 复审 P3）。

    语义与 ``core/storage.py::_uid_str`` **完全一致**（那里是同一坑的早期修复）。
    两份实现是历史原因（模块分层上 storage 不能反向 import main），由
    ``tests/test_vector_v0_6_0.py::UidCoercionParityTests`` 钉住不得分裂。
    """
    if value is None:
        return ""
    return str(value).strip()


def _is_entry_vector_eligible(data: Any) -> bool:
    """单条世界书是否**有资格**参与向量索引与召回。

    建索引、状态统计、Hook 召回三处共用本函数，彻底消除口径漂移（否则很容易
    出现「建了但不召回」或「召回了没建」）。

    三条判据，缺一不可：

    1. **未禁用**（``entry_disabled``）—— 禁用条目不建不召（M4）。
    2. **非常驻**（``not constant``）—— 常驻条目每轮必注入，算向量纯属浪费；
       而且它们本来就与关键词无关，进语义召回池只会挤占预算。
    3. **勾选了 ``vectorized``** —— 严格对齐 SillyTavern 的默认口径。
       注意这里**没有**「全库开启」的逃生开关：要参与就逐条勾选，
       这样状态条上的「已缓存 / 待索引」才有确定含义，也不会因为一次误开
       就把几千条无关条目塞进召回池。
    """
    if not isinstance(data, Mapping) or entry_disabled(data):
        return False
    if bool(data.get("constant", False)):
        return False
    return bool(data.get("vectorized", False))


def _entry_keys_for_index(data: Mapping[str, Any]) -> list[str]:
    """取条目主关键词，兼容 ST 的 ``key`` 与 V2 的 ``keys``。

    与 :func:`_entry_label` 完全同口径。只读 ``key`` 会让 **Character Book V2
    条目丢失全部关键词**（V2 用的是 ``keys``），语义摘要变成只剩正文；
    没有正文的条目则直接被当成空文本跳过 —— 表现为「明明勾了 vectorized
    却一直显示待索引」。
    """
    raw = data.get("key")
    if raw is None:
        raw = data.get("keys")
    return as_list(raw)


class EmbeddingHandle(NamedTuple):
    """一个可用的嵌入服务商快照（值对象，不持有任何插件状态）。"""

    provider: Any
    provider_id: str
    model: str
    dim: int


# ``resolve_embedding_provider`` 的失败原因。WebUI 状态条据此给出可操作提示，
# 而不是干巴巴一句「不可用」。
EMBED_ERROR_NO_HOST_API = "no_host_api"
"""宿主没有 ``get_all_embedding_providers()``（旧版 AstrBot 或测试替身）。"""

EMBED_ERROR_NO_PROVIDERS = "no_providers"
"""宿主一个嵌入服务商都没配。"""

EMBED_ERROR_NOT_FOUND = "not_found"
"""用户显式指定了 ``vector_provider_id``，但宿主里找不到它。"""


def _provider_identity(provider: Any) -> tuple[str, str]:
    """读 ``(provider_id, model)``，任何异常都退回空串。

    ``meta()`` 是**普通方法**（不是 property），且内部会 ``provider_cls_map.get()``
    后直接取属性 —— 服务商类型没注册时会抛 ``ValueError``。测试替身更是可能
    完全没有 ``meta``。这里全部兜住：拿不到 ID 就当作「无法识别」，由调用方
    决定是拒绝还是降级。
    """
    provider_id = ""
    model = ""
    try:
        meta = provider.meta()
        provider_id = str(getattr(meta, "id", "") or "")
        model = str(getattr(meta, "model", "") or "")
    except Exception:
        pass
    if not provider_id:
        config = getattr(provider, "provider_config", None)
        if isinstance(config, Mapping):
            provider_id = str(config.get("id", "") or "")
    if not model:
        getter = getattr(provider, "get_model", None)
        if callable(getter):
            try:
                model = str(getter() or "")
            except Exception:
                model = ""
    return provider_id, model


def _provider_dim(provider: Any) -> int:
    """读静态维度；拿不到/非法时返回 ``0``（= 未知）。

    很多服务商配置里并不暴露维度，所以 ``0`` 是常态而非异常。真正的维度
    由第一次实际调用返回的 ``len(vec)`` 决定。
    """
    getter = getattr(provider, "get_dim", None)
    if not callable(getter):
        return 0
    try:
        value = getter()
    except Exception:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value if value > 0 else 0


def resolve_embedding_provider(
    provider_list: Any,
    preferred_id: str,
) -> tuple[EmbeddingHandle | None, str]:
    """从宿主列表里挑出要用的嵌入服务商。

    返回 ``(handle, error)``，``error`` 为空串表示成功。

    **两条必须锁定的边界**：

    1. ``preferred_id`` 为空时才自动选第一个可用的。这时用户没有指定，
       插件替他选是合理的。
    2. ``preferred_id`` 非空却在列表里找不到时**绝不**回退到别的模型 ——
       维度与语义空间都不一致，静默切换会让整库向量缓存失效、分数漂移，
       而且用户完全无从察觉。此时返回 ``NOT_FOUND``，调用方只走关键词兜底。
    """
    if provider_list is None:
        return None, EMBED_ERROR_NO_HOST_API
    try:
        providers = list(provider_list)
    except TypeError:
        return None, EMBED_ERROR_NO_HOST_API
    if not providers:
        return None, EMBED_ERROR_NO_PROVIDERS

    wanted = str(preferred_id or "").strip()
    if wanted:
        for provider in providers:
            provider_id, model = _provider_identity(provider)
            if provider_id and provider_id == wanted:
                return (
                    EmbeddingHandle(provider, provider_id, model, _provider_dim(provider)),
                    "",
                )
        # 显式指定却找不到：不回退。
        return None, EMBED_ERROR_NOT_FOUND

    # 自动模式：取第一个能识别出 ID 的。识别不出 ID 的服务商无法写进缓存键
    # （P1 缓存隔离要求 ``provider_id:model:dim`` 绑定），跳过更安全。
    for provider in providers:
        provider_id, model = _provider_identity(provider)
        if provider_id:
            return (
                EmbeddingHandle(provider, provider_id, model, _provider_dim(provider)),
                "",
            )
    return None, EMBED_ERROR_NO_PROVIDERS


def _embed_error_message(error: str) -> str:
    """把内部错误码转成给用户看的中文提示（建索引失败时返回）。"""
    if error == EMBED_ERROR_NO_HOST_API:
        return "当前 AstrBot 版本不提供嵌入服务商接口，无法构建向量索引"
    if error == EMBED_ERROR_NO_PROVIDERS:
        return "AstrBot 里还没有可用的嵌入服务商，请先在「模型提供商」里添加一个"
    if error == EMBED_ERROR_NOT_FOUND:
        return "指定的嵌入服务商不可用（可能已在 AstrBot 中删除或禁用），请重新选择"
    return "无法解析嵌入服务商"



MATCH_TEST_BOOL_OVERRIDES = (
    "recursive",
    "prioritize_inclusion",
    "group_scoring",
    "case_sensitive_keys",
    "match_whole_words",
    "respect_position_order",
    "show_source_tags",
    # ST 的 ``\x01`` 消息分隔符。面板按「单条消息」模拟，因此会把输入的换行
    # 改写成 ``\x01`` 并补一个开头标记（见 run_match_test_snapshot）。
    "use_st_message_separator",
    # ``{{user}}`` / ``{{char}}`` 宏展开。面板没有当前会话上下文，两个宏的取值
    # 由请求体里独立的 ``macro_user`` / ``macro_char`` 字段提供。
    "expand_basic_macros",
)
MATCH_TEST_INT_OVERRIDES: dict[str, tuple[int, int]] = {
    "scan_depth": (0, 100),
    "max_recursion_steps": (0, 20),
    "budget_chars": (0, 1_000_000),
    # 最少激活补扫的两个数值项。上界与 _conf_schema.json / 设置页保持一致：
    # 1000 条足够触发任何现实中的补齐需求；深度上限 101 = scan_depth 上限 100 + 1。
    "min_activations": (0, 1000),
    "min_activations_depth_max": (0, 101),
}
MATCH_TEST_OVERRIDE_KEYS = frozenset(MATCH_TEST_BOOL_OVERRIDES) | set(MATCH_TEST_INT_OVERRIDES) | {"delay_scan_policy", "insertion_strategy"}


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
        # 枚举型覆盖项必须比集合而不是硬编码字面量，否则 matcher 那边改名后
        # 这里会静默拒掉所有值。集合来自 core.matcher 的单一权威定义。
        if key == "insertion_strategy":
            text = value.strip().lower() if isinstance(value, str) else ""
            if text not in INSERTION_STRATEGIES:
                return {}, "insertion_strategy 只能是 evenly / persona_first / global_first"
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
            # 同样走 `_coerce_uid`：`uid` 为 null 时不能变成字面量 "None"，
            # 否则面板会拿一个不存在的 token 去查标题。
            uid = _coerce_uid(item.get("uid")) or _coerce_uid(
                (item.get("data") or {}).get("uid")
            )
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
    persona_bound_ids: set[str] | None = None,
    macro_user: str = "",
    macro_char: str = "",
) -> dict[str, Any]:
    """Run one simulated activation. Pure: no store, request or logging state.

    Everything it touches is either a value argument or an object it creates,
    which is what lets the API layer hand it to ``asyncio.to_thread()`` without
    sharing mutable state with the live hook.

    ``persona_bound_ids`` 必须与真实 Hook 同源源，否则面板在「来源优先级」
    非 ``evenly`` 时会给出与线上不一致的块内顺序（parity）。
    """
    miss_report: dict[tuple[str, str], dict[str, Any]] = {}
    warnings: list[dict[str, Any]] = []
    # ``use_st_message_separator``：面板输入的是**一条**消息文本，所以要把
    # 换行改写成 ST 的 ``\x01`` 分隔符，并在最前面补一个 —— ST 的每条消息都
    # 以 ``\x01`` 开头，世界书里 ``^\x01名字`` 这类锚定键才命得中。
    #
    # ⚠️ 必须保持**单段字符串**，绝不能 ``splitlines()`` 后传列表：那会把一段
    # 用户输入伪装成多条消息，随后 ``_candidate_text()`` 的 ``segments[-depth:]``
    # 会静默截掉前面的行 —— 表现为「关键词明明在第一行却不命中」。面板与真实
    # Hook 的差异会被误读成匹配器 bug。
    scan_input: str | list[str] = text
    if settings.get("use_st_message_separator", False):
        scan_input = "\x01" + text.replace("\r\n", "\n").replace("\n", "\x01")
    # 宏开关门控。面板把 ``macro_user`` / ``macro_char`` 作为**独立请求字段**收上来
    # （它们不是设置项），所以进来时不受 ``expand_basic_macros`` 影响。这里必须
    # 再按开关过一道：否则关掉开关后关键词仍按展开值命中，而下面的
    # ``render_dynamic_context(expand_macros=...)`` 又不展开正文 —— 面板自己
    # 前后矛盾，用户会以为开关坏了。
    _macros_on = bool(settings.get("expand_basic_macros", False))
    eff_user = macro_user if _macros_on else ""
    eff_char = macro_char if _macros_on else ""
    result = run_activation(
        books,
        scan_input,
        settings,
        rng=rng,
        miss_report=miss_report,
        warnings=warnings,
        persona_bound_ids=persona_bound_ids,
        macro_user=eff_user,
        macro_char=eff_char,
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
    _lines, block = render_dynamic_context(
        rendered,
        show_source_tags=show_tags,
        expand_macros=_macros_on,
        macro_user=eff_user,
        macro_char=eff_char,
        # 透传请求私有 rng，让面板的 ``seed`` 对 ``{{random}}`` / ``{{roll}}``
        # 也可复现（与真实 Hook 的随机源隔离策略一致）。
        #
        # ``message_count`` 刻意**不透传**（保持默认 ``0``）：面板没有真实会话
        # 时钟，给定唯一的轮次号反而会让人误以为它与线上同步。因此面板里
        # ``{{pick}}`` 的种子恒为 ``book:uid:0``——同一请求内稳定、跨请求不变。
        # 若要验证「跨轮变化」，请在真实会话里观察，不要在面板里验证。
        rng=rng,
    )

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
        # 最近一次预算溢出的只读快照（供 /status 与日志使用）。只存汇总数字与
        # umo，**不存聊天正文**，避免观测接口变成内容泄露面。
        self._last_overflow: dict[str, Any] | None = None
        # 向量索引构建进度（仅供 WebUI 状态条轮询，不参与匹配决策）。
        self._vector_build_state: dict[str, Any] = {
            "running": False,
            "book_id": "",
            "book_name": "",
            "done": 0,
            "total": 0,
            "error": "",
            "provider_id": "",
            "model": "",
            "summary": None,
        }
        # 后台构建任务的强引用。不保存的话 asyncio 会在 GC 时取消未完成任务。
        self._vector_build_task: Any = None
        # 自动增量同步待办：后台已有构建在跑时先合并记下来，当前任务结束后补跑一次。
        #
        # 不用队列而用集合 + 一个「全部」布尔：同一本书在构建期间被反复编辑只需
        # 同步一次（构建总是整本重扫，不是逐条 FIFO），而 ``None``（= 全库）无法
        # 用集合表达。
        self._vector_auto_pending: set[str] = set()
        self._vector_auto_pending_all: bool = False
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
        context.register_web_api(
            f"/{PLUGIN_NAME}/status",
            self.api_status,
            ["GET"],
            "WorldInfo runtime status",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/embedding/providers",
            self.api_embedding_providers,
            ["GET"],
            "List host embedding providers",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/vector/status",
            self.api_vector_status,
            ["GET"],
            "Vector recall status and index build progress",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/vector/build",
            self.api_vector_build,
            ["POST"],
            "Build or refresh the vector index",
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
        # 复制出来的书默认继承源书的 ``vectorized`` 标记，因此可能立刻就有
        # 值得建索引的条目 —— 后台补齐，不阻塞复制请求。
        self._schedule_auto_vector_sync([str(created["id"])])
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
        # 重新启用一本已经建过索引的书时，缓存可能是停用期间变陈的。
        # 关闭时不必处理：向量缓存与召回按词条生效，停用书本来就不参与 Hook。
        if book["enabled"]:
            self._schedule_auto_vector_sync([book_id])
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
        # 刚改的这条可能勾了（或刚取消）``vectorized``，只有后台重扫一遍才知道
        # 到底是「要建」「要删」还是「都不用」。门控会先确认这本书确实有合格
        # 词条或旧缓存，否则零任务零请求。
        self._schedule_auto_vector_sync([book_id])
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
            # ``disable`` 是向量资格的三个判据之一，批量勾/取消后索引必须跟着变。
            self._schedule_auto_vector_sync([book_id])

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
            # 导入的书大概率带着源文件里的 ``vectorized`` 标记，后台静默补齐。
            self._schedule_auto_vector_sync([str(imported["id"])])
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
        # 保存前先快照旧值：靠「刚打开」和「换了服务商」这两个状态转换决定
        # 要不要全库补建索引。比新旧两值而不看 payload 带没带这个键 ——
        # 后者能容忍前端只提交部分字段。
        prev_settings = self.store.get_settings()
        try:
            settings = self.store.save_settings(payload)
        except DamagedFileError as exc:
            return self._damaged_error_response(exc)
        self._write_config_settings(settings)
        # 关掉向量召回后立刻释放已解码的向量缓存：``status()`` 虽然不再解码，
        # 但只要跑过对话，``_memory`` 里还驻留着整本书的 float32 向量
        # （上千条 × 4096 维可达数十 MB）。用户关闭该功能就是明确的「不需要了」
        # 信号，留到进程退出没有意义。
        if not settings.get("vector_enabled", False):
            try:
                self.store.vector_store.clear_memory()
            except Exception:
                # 纯内存清理，失败绝不能拖垮「设置已保存」这个事实。
                self.logger.debug(
                    "WorldInfo: unable to clear vector memory", exc_info=True
                )
        elif (
            not prev_settings.get("vector_enabled", False)
            or prev_settings.get("vector_provider_id", "")
            != settings.get("vector_provider_id", "")
        ):
            # 刚打开开关，或换了嵌入服务商：旧缓存要么不存在、要么属于另一个
            # 语义空间。后台按新服务商全库补算一次（同模型下已有条目会复用）。
            #
            # 这里传 ``announce=True``：与「保存词条」触发的静默同步不同，这是一次
            # 用户主动执行的配置变更（开启功能 / 换模型），本来就期待看到结果，
            # 所以真算了向量时该给一条 INFO。
            self._schedule_auto_vector_sync(None, announce=True)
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

    async def api_status(self):
        """运行时只读观测数据。

        独立于 ``/fields``：后者是**纯静态字段元数据**，前端按「字段描述列表」
        消费；把运行时状态塞进去会让两个口径混在一起。也不放 ``/settings``，
        因为后者是「读写配置」，语义是用户输入。
        """
        return json_response({"last_overflow": self._last_overflow})

    # ------------------------------------------------------------------
    # 向量召回（0.6.0）
    # ------------------------------------------------------------------

    def _embedding_provider_list(self) -> Any:
        """读宿主嵌入服务商列表；没有该 API 时返回 ``None``。

        ``get_all_embedding_providers()`` 是 AstrBot 的公开方法，但旧版本与测试
        替身可能没有。用 ``getattr`` 探测而不是直接调用 —— 后者会在
        ``object.__new__(Main)`` 的测试实例上抛 ``AttributeError``。
        """
        getter = self._ctx_attr("get_all_embedding_providers")
        if not callable(getter):
            return None
        try:
            return getter()
        except Exception:
            if self.logger:
                self.logger.debug("WorldInfo: embedding provider lookup failed", exc_info=True)
            return None

    def _resolve_embedding(self, settings: Mapping[str, Any]) -> tuple[EmbeddingHandle | None, str]:
        preferred = str(settings.get("vector_provider_id") or "")
        return resolve_embedding_provider(self._embedding_provider_list(), preferred)

    async def _embed_texts(
        self,
        handle: EmbeddingHandle,
        texts: list[str],
        timeout: float,
    ) -> list[Any] | None:
        """批量取向量，超时/异常返回 ``None``。

        优先用 ``get_embeddings``（一次网络请求处理整批），拿不到再退回逐条
        ``get_embedding``。两条路径都必须包在 ``wait_for`` 里：云端服务商在
        网络抖动时可能长时间不返回，而这里处在对话的关键路径上。
        """
        if not texts:
            return []

        async def _call() -> list[Any]:
            batch = getattr(handle.provider, "get_embeddings", None)
            if callable(batch):
                try:
                    result = await batch(texts)
                    if isinstance(result, list) and len(result) == len(texts):
                        return result
                except Exception:
                    # 批量接口不可用时退回单条，而不是整批放弃。
                    if self.logger:
                        self.logger.debug(
                            "WorldInfo: get_embeddings failed, falling back to per-item",
                            exc_info=True,
                        )
            single = getattr(handle.provider, "get_embedding", None)
            if not callable(single):
                raise RuntimeError("embedding provider exposes no get_embedding()")
            out: list[Any] = []
            for text in texts:
                out.append(await single(text))
            return out

        try:
            return await asyncio.wait_for(_call(), timeout=timeout)
        except asyncio.TimeoutError:
            if self.logger:
                self.logger.debug(
                    "WorldInfo: embedding timed out after %.1fs (provider=%s); "
                    "falling back to keyword matching",
                    timeout,
                    handle.provider_id,
                )
            return None
        except Exception:
            if self.logger:
                self.logger.debug(
                    "WorldInfo: embedding failed (provider=%s); falling back to "
                    "keyword matching",
                    handle.provider_id,
                    exc_info=True,
                )
            return None

    async def _collect_vector_hits(
        self,
        prepared: list[dict[str, Any]],
        segments: str | list[str],
        settings: Mapping[str, Any],
    ) -> dict[tuple[str, str], float] | None:
        """Hook 侧的向量召回：返回 ``{(book_id, uid): similarity}`` 或 ``None``。

        任何一步失败都返回 ``None``（= 本轮不做向量召回），让调用方按关键词跑。
        这是「绝不卡聊天」的实现方式：**失败不重试、不报错、不提示用户**，
        只在 debug 日志里留一行，需要排查时打开日志即可。

        **零合格条目时早退**：在调用远端 Embedding API **之前**先统计本轮是否
        存在符合资格（未禁用 + 非常驻 + 勾了 ``vectorized``）的条目。一条都没有
        就直接返回 ``None``，既省掉一次必然无用的网络请求，也避免用户开了开关
        却没勾任何词条时每轮都白付一次延迟。
        """
        # 先做资格统计：这一步纯本地、零 IO，必须排在 embedding 调用之前。
        eligible_by_book: dict[str, set[str]] = {}
        for book in prepared:
            book_id = str(book.get("id") or "")
            if not book_id:
                continue
            entries = book.get("entries") or []
            # **必须用 `assign_vector_keys()` 而不是逐条取 uid**：同书重复 UID
            # 时后一条的缓存键是 `7#2`，只取 uid 会让两条都算成 `7`（0.6.2）。
            # 编号必须覆盖全书条目（含不合格的），与建索引时完全对齐。
            vector_keys = assign_vector_keys(entries)
            uids: set[str] = set()
            for item, vector_key in zip(entries, vector_keys):
                if not isinstance(item, Mapping):
                    continue
                # **必须优先读 `_runtime_data`**：`apply_timed_effects()` 构造
                # runtime_item 时明确剔除了 `"data"`（`core/runtime.py` 的
                # `if key not in ("data", "_runtime_data")`），归一化后的数据只
                # 存在于 `_runtime_data`。真实 Hook 路径传进来的 `prepared` 就是
                # 它的输出，此时 `item.get("data")` 恒为 `{}`，资格判定恒假 →
                # 本函数恒早退 → 线上向量召回 100% 静默失效。
                #
                # 回退 `"data"` 是给未经 `apply_timed_effects` 的调用方（单测、
                # 匹配测试面板）留的兼容路径。顺带的好处：`_runtime_data` 已经
                # 应用过 delay / cooldown / sticky 的禁用标记，所以被定时器禁掉的
                # 条目天然不会进索引召回。
                data = item.get("_runtime_data") or item.get("data") or {}
                if not _is_entry_vector_eligible(data):
                    continue
                # 直接使用全书统一编号的键。空串表示这条条目没有可用 UID，
                # 与建索引时的「跳过」口径一致。
                if vector_key:
                    uids.add(vector_key)
            if uids:
                eligible_by_book[book_id] = uids
        if not eligible_by_book:
            return None

        handle, error = self._resolve_embedding(settings)
        if handle is None:
            # ``not_found`` 是用户配置错误（显式指定了已删除的 provider），
            # 值得 debug 一次；其余是宿主环境常态，不刷日志。
            if error == EMBED_ERROR_NOT_FOUND and self.logger:
                self.logger.debug(
                    "WorldInfo: configured vector_provider_id=%r is unavailable; "
                    "vector recall skipped (keyword matching only)",
                    settings.get("vector_provider_id"),
                )
            return None

        if isinstance(segments, str):
            query_text = segments
        else:
            query_text = "\n".join(str(item) for item in segments if item)
        query_text = query_text.strip()
        if not query_text:
            return None
        # 查询文本也要限长：几千条历史拼起来可能上万字符，多数 embedding 服务
        # 有输入上限，过长会直接 400。
        if len(query_text) > VECTOR_INDEX_MAX_CHARS:
            query_text = query_text[-VECTOR_INDEX_MAX_CHARS:]

        raw = await self._embed_texts(handle, [query_text], VECTOR_HOOK_TIMEOUT)
        if not raw:
            return None
        query_vec = l2_normalize(raw[0]) if raw[0] is not None else None
        if query_vec is None:
            return None

        threshold = clamp_threshold(settings.get("vector_threshold"))
        limit = max(0, safe_int(settings.get("vector_max_hits"), 0))
        hits: dict[tuple[str, str], float] = {}
        dim = len(query_vec)
        for book in prepared:
            book_id = str(book.get("id") or "")
            eligible_uids = eligible_by_book.get(book_id)
            if not eligible_uids:
                continue
            loaded = self.store.vector_store.load(book_id)
            if loaded is None:
                continue
            meta, vectors = loaded
            # 缓存签名必须与当前 provider 完全一致：换模型 / 换维度后旧缓存
            # 的向量根本不可比，用它算出来的分数会把无关条目顶上来。
            signature = cache_signature(handle.provider_id, handle.model, dim)
            if str(meta.get("signature") or "") != signature:
                continue
            # 只对**本轮符合资格**的条目做召回：旧缓存里可能还留着上次全量
            # 建库的条目（或用户刚取消勾选 vectorized 的条目），不按 uid 收窄
            # 就会把它们误捞出来。
            scoped = {uid: vec for uid, vec in vectors.items() if uid in eligible_uids}
            if not scoped:
                continue
            for uid, similarity in recall(query_vec, scoped, threshold, limit=limit).items():
                hits[(book_id, uid)] = similarity
        return hits or None

    def _book_file_exists(self, book_id: str) -> bool:
        """书籍文件是否还在（不读内容，只查路径）。

        向量构建是后台任务，可能跑几分钟；期间用户完全可能删书。落盘前用一次
        ``Path.exists()`` 挡住「把已删书的缓存写回来」，比 ``get_book_view()``
        读整本书便宜得多，也足够达成目的。
        """
        try:
            return (self.store.books_dir / f"{book_id}.json").exists()
        except (AttributeError, OSError):
            # store 是测试替身 / 磁盘抖动：宁可放行，不要因为检查本身失败而
            # 丢掉整次构建。
            return True

    def _count_vector_eligible(self, book_id: str) -> int:
        """统计一本书里符合向量资格的条目数（状态条分母）。"""
        return len(self._vector_eligible_uids(book_id))

    def _vector_eligible_uids(self, book_id: str) -> set[str]:
        """一本书里符合向量资格的条目**缓存键**集合。

        读整本书是必须的：资格判据要看每条条目的 ``vectorized`` / ``constant``
        / ``disable``，这些只存在于条目数据里。``get_book_view()`` 走的是
        store 的 mtime 缓存，热路径上不会重复解析。

        返回键集合（而不只是数量）是为了让 ``indexed`` 能与缓存键求交 ——
        否则「旧的全量缓存 3555 条 vs 合格 0 条」会在状态条上显示成
        ``3555 / 0``，用户完全无法理解。

        键走 :func:`core.parser.assign_vector_keys`：**与建索引、Hook 召回
        完全同一套规则**。否则同书重复 UID 时，这里报的是 ``7`` 而缓存里存的
        是 ``7`` / ``7#2``，状态条会少算一条（0.6.2）。
        """
        book = self.store.get_book_view(book_id)
        if not book:
            return set()
        entries = book.get("entries") or []
        vector_keys = assign_vector_keys(entries)
        keys: set[str] = set()
        for item, vector_key in zip(entries, vector_keys):
            if not isinstance(item, Mapping):
                continue
            data = item.get("data") or {}
            if not _is_entry_vector_eligible(data):
                continue
            if vector_key:
                keys.add(vector_key)
        return keys

    async def api_embedding_providers(self):
        """列出宿主嵌入服务商，供 WebUI 下拉框与状态条使用。"""
        providers = self._embedding_provider_list()
        if providers is None:
            return json_response({
                "providers": [],
                "available": False,
                "reason": EMBED_ERROR_NO_HOST_API,
            })
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for provider in list(providers):
            provider_id, model = _provider_identity(provider)
            if not provider_id or provider_id in seen:
                continue
            seen.add(provider_id)
            items.append({
                "id": provider_id,
                "model": model,
                # 静态维度只是**参考值**，真实维度由建索引时实际返回决定。
                "dim": _provider_dim(provider),
            })
        items.sort(key=lambda item: (item["model"], item["id"]))
        return json_response({
            "providers": items,
            "available": True,
            "reason": "" if items else EMBED_ERROR_NO_PROVIDERS,
        })

    async def api_vector_status(self):
        """当前向量召回状态：生效模型、维度、已缓存/待索引条目数、构建进度。

        ``total`` 与 ``indexed`` 都是**只统计符合向量资格的条目**（未禁用 +
        非常驻 + 勾了 ``vectorized``），与建索引 / Hook 召回同口径。否则用户会
        看到「待索引 3555 条」却怎么点都建不完 —— 因为绝大多数条目根本没勾。

        性能：``status()`` 不解码向量（见 ``VectorStore.status``），``name`` /
        ``entry_count`` 直接取 ``list_books()`` 的元数据，不再逐本
        ``get_book_view()`` 把整库拉进 ``_book_cache``。设置页每秒轮询这个接口，
        按旧写法会把全库 float32 向量 base64 解码并常驻内存（3,555 条 4096 维
        约 58 MB）。
        """
        settings = self.store.get_settings()
        handle, error = self._resolve_embedding(settings)
        books_meta = self.store.list_books()
        requested_book = ""
        query = getattr(request, "query", None)
        if isinstance(query, Mapping) or hasattr(query, "get"):
            requested_book = str(query.get("book_id", "") or "").strip()

        # 显式指定 ``book_id`` 时按它取（即使该书已禁用，用户就是想看它的状态）；
        # 否则只统计**已启用**的书 —— 建索引时跳过禁用书，若汇总把它们的合格
        # 条目算进 ``total``，状态条会永久显示「10 / 60」这种怎么点都建不完的
        # 数字（P2-2）。
        if requested_book:
            selected = [
                item for item in books_meta if str(item.get("id")) == requested_book
            ]
        else:
            selected = [item for item in books_meta if item.get("enabled", True)]
        indexed = 0
        total = 0
        per_book: list[dict[str, Any]] = []
        effective_dim = 0
        cache_provider = ""
        cache_model = ""
        for item in selected:
            book_id = str(item.get("id") or "")
            if not book_id:
                continue
            status = self.store.vector_store.status(book_id)
            # 资格 UID 集合：indexed 与 total 都以它为准，两者同口径才不会出现
            # 「3555 / 0」这种自相矛盾的显示（旧全量缓存 vs 合格 0 条）。
            eligible_uids = self._vector_eligible_uids(book_id)
            cached_uids = set(status.get("uids") or ())
            book_indexed = len(cached_uids & eligible_uids) if eligible_uids else 0
            indexed += book_indexed
            if status.get("dim"):
                effective_dim = int(status["dim"])
                cache_provider = str(status.get("provider_id") or "")
                cache_model = str(status.get("model") or "")
            total += len(eligible_uids)
            per_book.append({
                "id": book_id,
                "name": str(item.get("name") or ""),
                "indexed": book_indexed,
                "dim": int(status.get("dim") or 0),
                "signature": str(status.get("signature") or ""),
                "built_at": int(status.get("built_at") or 0),
                "provider_id": str(status.get("provider_id") or ""),
                "model": str(status.get("model") or ""),
                "entries": len(eligible_uids),
                "entries_total": int(item.get("entry_count") or 0),
            })
        return json_response({
            "enabled": bool(settings.get("vector_enabled", False)),
            "threshold": clamp_threshold(settings.get("vector_threshold")),
            "provider": (
                {
                    "id": handle.provider_id,
                    "model": handle.model,
                    "dim": handle.dim,
                }
                if handle is not None
                else None
            ),
            "error": error,
            "auto": not str(settings.get("vector_provider_id") or "").strip(),
            "indexed": indexed,
            "total": total,
            "dim": effective_dim,
            "cache_provider": cache_provider,
            "cache_model": cache_model,
            "books": per_book,
            "build": dict(self._vector_build_state),
        })

    @_user_input_errors
    async def api_vector_build(self):
        """手动构建/更新向量索引（长超时，WebUI 按钮触发）。

        与 Hook 路径完全分离：这里可以有 60~120 秒，因为用户在等进度条。
        按 ``content_hash`` 增量更新 —— 只重算内容变了的条目，改一条标题不必
        把整本 4096 维重算一遍。

        **并发安全**：``running`` 的检查与置位之间不允许出现任何 ``await``。
        旧写法把检查放在最前面、置位放到 ``await request.json()`` 之后，双击
        「构建」按钮就会两个请求同时通过检查，创建两个后台任务；后一个覆盖
        ``self._vector_build_task``，前一个既脱离引用（``terminate()`` 取消不到）
        又在并发覆写同一批 ``vectors/*.json``。与 ``api_test`` 同口径：
        所有 await 做完再检查+置位。
        """
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        raw_ids = payload.get("book_ids")
        if raw_ids is not None and not isinstance(raw_ids, list):
            return error_response("book_ids 必须是数组", status_code=400)
        oversized = _reject_oversized(raw_ids, MAX_BULK_BOOK_IDS, "book_ids")
        if oversized:
            return oversized
        requested: set[str] = set()
        for raw in raw_ids or []:
            try:
                requested.add(safe_id(raw))
            except ValueError:
                return error_response(f"无效的世界书 ID：{raw}", status_code=400)
        # ``force``：强制整本重算（不清缓存签名，只跳过 content_hash 复用）。
        # 用于「provider_id/model 都没变但远端换了输出维度」这种缓存无法自证
        # 过期的情况 —— 自动流程（P1-3）会尽力处理，这个开关是最后的手动兜底。
        force = payload.get("force", False)
        if not isinstance(force, bool):
            return error_response("force 必须是布尔值", status_code=400)

        # 以下到置位之间**不得**再出现 await（见 docstring 的并发说明）。
        settings = self.store.get_settings()
        handle, error = self._resolve_embedding(settings)
        if handle is None:
            return error_response(_embed_error_message(error), status_code=400)

        books: list[dict[str, Any]] = []
        for item in self.store.list_books():
            book_id = str(item.get("id") or "")
            if requested and book_id not in requested:
                continue
            if not item.get("enabled", True):
                continue
            book = self.store.get_book_view(book_id)
            if book:
                books.append(book)
        if not books:
            return error_response("没有可建索引的世界书", status_code=400)

        if self._vector_build_state.get("running"):
            return error_response("已有向量构建任务在运行，请稍后再试", status_code=409)

        total_entries = sum(len(book.get("entries") or []) for book in books)
        self._vector_build_state = {
            "running": True,
            "book_id": "",
            "book_name": "",
            "done": 0,
            "total": total_entries,
            "error": "",
            "provider_id": handle.provider_id,
            "model": handle.model,
            "summary": None,
        }
        # **后台任务 + 轮询**，而不是让这个 HTTP 请求阻塞到构建完成。
        #
        # 实测：3,555 条 4096 维在 Qwen3-Embedding-8B 上远超 120 秒，单请求
        # 阻塞必然超时（首次实现就是这样挂的）。改成 create_task 后：
        #   * 请求立刻返回，前端每秒轮询 /vector/status 读 build.done/total；
        #   * 浏览器关掉也不会中断构建（任务不受请求生命周期约束）；
        #   * 超时上限仍在（VECTOR_BUILD_TIMEOUT），只是不再绑在请求上。
        # 必须保存 task 引用，否则 asyncio 可能在 GC 时把未完成的任务取消。
        self._vector_build_task = asyncio.create_task(
            self._run_vector_build(books, handle, force=force)
        )
        return json_response({"started": True, "status": dict(self._vector_build_state)})

    async def _run_vector_build(
        self,
        books: list[dict[str, Any]],
        handle: EmbeddingHandle,
        *,
        force: bool = False,
        announce: bool = True,
    ) -> None:
        """后台执行构建，结果只写进 ``_vector_build_state``（前端轮询读取）。

        ``announce`` 决定「真的新算了向量」时打 INFO 还是 DEBUG：

        * ``True``（默认）—— 用户主动发起的构建：手动点「构建」按钮（
          ``api_vector_build``）与设置页**开启总开关 / 切换模型**（状态转换）。
          这类操作用户明确期待结果，给一条 INFO 是应当的。
        * ``False`` —— 保存词条 / 导入 / 复制 / 启停书触发的静默增量同步。
          用户只是在编辑世界书，不该被向量索引的日志打扰。

        ``built == 0``（零新算，只是核对了一遍 hash）无论哪种都不打 INFO。
        """
        try:
            summary = await asyncio.wait_for(
                self._build_vector_index(books, handle, force=force),
                timeout=VECTOR_BUILD_TIMEOUT,
            )
        except asyncio.TimeoutError:
            self._vector_build_state.update({"running": False, "error": "timeout"})
            if self.logger:
                self.logger.warning(
                    "WorldInfo: vector build timed out after %.0fs", VECTOR_BUILD_TIMEOUT
                )
            return
        except asyncio.CancelledError:
            # 插件 reload / 进程退出时的正常取消，不当作失败上报。
            self._vector_build_state.update({"running": False, "error": ""})
            raise
        except Exception:
            self._vector_build_state.update({"running": False, "error": "failed"})
            if self.logger:
                self.logger.exception("WorldInfo: vector index build failed")
            return
        self._vector_build_state.update({
            "running": False,
            "error": "",
            "done": self._vector_build_state.get("total", 0),
            "summary": summary,
        })
        if self.logger and summary.get("built"):
            # 只有**真的新算了向量**（``built > 0``）才可能上 INFO，且还得是
            # 用户主动发起的构建（``announce``）。两个条件分开看：
            #
            # * ``built == 0`` —— 自动增量同步会在每次保存词条后跑一遍。若书里
            #   已有若干合格条目、而用户反复编辑的是**普通**（未勾 vectorized）
            #   词条，后台每次都完整核对一遍 hash，结果恒为 `built: 0,
            #   reused: N`、零 API 请求。这种「什么都没发生」的记录会把真正的
            #   重建淹掉，直接不打。
            # * ``announce == False`` —— 保存词条 / 导入 / 复制 / 启停书触发的
            #   静默同步：用户只是在编辑世界书，不该被索引日志打扰。降成 DEBUG
            #   仍可排查（打开 debug 日志即可看到复用情况）。
            #
            # 保留 INFO 的两处：手动点「构建」按钮、设置页开启总开关 / 换模型
            # （后者也是状态转换，用户期待看到结果）。
            log_fn = self.logger.info if announce else self.logger.debug
            log_fn(
                "WorldInfo: vector index built (%s) for %d book(s): %s",
                handle.provider_id,
                summary.get("books", 0),
                {key: summary.get(key) for key in ("built", "reused", "skipped", "dim")},
            )
        # 消化构建期间攒下的自动同步请求（合并连续编辑）。
        #
        # 只放在**正常结束**路径：``CancelledError``（插件重载 / 卸载）时补跑一个
        # 新任务毫无意义 —— 那个实例即将被丢弃，新任务只会写入属于旧实例的
        # ``_vector_build_task``。超时与失败分支也不补跑：那通常说明服务商已经
        # 不可用，立即重试只会连锁失败；待办保留着，下次正常构建结束时就会消费。
        pending_all = bool(getattr(self, "_vector_auto_pending_all", False))
        pending_ids = set(getattr(self, "_vector_auto_pending", ()) or ())
        self._vector_auto_pending_all = False
        pending = getattr(self, "_vector_auto_pending", None)
        if isinstance(pending, set):
            pending.clear()
        if pending_all:
            self._schedule_auto_vector_sync(None)
        elif pending_ids:
            self._schedule_auto_vector_sync(pending_ids)

    def _schedule_auto_vector_sync(
        self,
        book_ids: Iterable[str] | None = None,
        *,
        announce: bool = False,
    ) -> bool:
        """开启向量召回且有可用模型时，后台静默增量同步指定书（None = 全部已启用书）。

        绝不阻塞保存 / 导入接口，也不抛错给调用方；若当前已有构建在跑则合并进
        待办队列，等当前任务结束后由 :meth:`_run_vector_build` 补跑一次。

        ``announce`` 透传给 :meth:`_run_vector_build`，决定「真的新算了向量」时
        的日志级别。**只有设置页「开启总开关 / 切换模型」这个状态转换传 True**
        ——那是用户主动执行、且期待看到结果的配置变更；其余（保存词条 / 导入 /
        复制 / 启停书）都是静默同步，保持默认 ``False``，不打扰用户。

        返回是否**真的**新建了任务（``False`` 表示被门控拦下或已合并进待办）。

        **三层零开销前置门控**（任何一层不满足都立刻返回，不读书、不发请求）：

        1. ``vector_enabled`` 为假 —— 用户没开该功能；
        2. 找不到可用的嵌入服务商 —— 建了也召回不了；
        3. 目标书既没有合格词条（未禁用 + 非常驻 + 勾了 ``vectorized``），
           也没有旧缓存需要清理 —— 没事可做。

        第 3 条里的「旧缓存」是必要的：用户刚把某本书最后一条 ``vectorized``
        取消掉时，合格词条数为 0，但磁盘上还留着上次的向量，必须让它进队列
        才能被 ``_build_vector_index`` 的 ``prune_book`` 清掉。
        """
        try:
            return self._schedule_auto_vector_sync_inner(book_ids, announce=announce)
        except Exception:
            # 后台非关键路径：同步失败必须静默，绝不能把用户的「保存成功」变成 500。
            if self.logger:
                self.logger.debug(
                    "WorldInfo: auto vector sync scheduling failed", exc_info=True
                )
            return False

    def _schedule_auto_vector_sync_inner(
        self,
        book_ids: Iterable[str] | None = None,
        *,
        announce: bool = False,
    ) -> bool:
        settings = self.store.get_settings()
        if not settings.get("vector_enabled", False):
            return False
        handle, _error = self._resolve_embedding(settings)
        if handle is None:
            return False

        # 单飞保护：正在构建时先合并记录，等当前任务结束后自动补跑一次。
        if self._vector_build_state.get("running"):
            if book_ids is None:
                self._vector_auto_pending_all = True
            else:
                self._vector_auto_pending.update(
                    str(bid) for bid in book_ids if bid
                )
            return False

        wanted = None if book_ids is None else {str(bid) for bid in book_ids if bid}
        books: list[dict[str, Any]] = []
        for item in self.store.list_books():
            book_id = str(item.get("id") or "")
            if not book_id or not item.get("enabled", True):
                continue
            if wanted is not None and book_id not in wanted:
                continue
            book = self.store.get_book_view(book_id)
            if not book:
                continue
            has_eligible = any(
                isinstance(entry, Mapping)
                and _is_entry_vector_eligible(entry.get("data") or {})
                for entry in (book.get("entries") or [])
            )
            # 没有合格词条但磁盘还留着旧缓存（例如刚取消最后一条 vectorized）
            # 也要进队列，交给构建末尾的 prune_book 清掉。
            #
            # **这里的短路是刻意的性能要求**：``status()`` 会 ``json.loads`` 整个
            # 缓存文件（含全部 base64 向量，上千条 4096 维可达数十 MB），而本函数
            # 会在每次词条保存时调用。有合格词条的常见路径必须一次都不碰它。
            if has_eligible or self.store.vector_store.status(book_id).get("indexed", 0) > 0:
                books.append(book)
        if not books:
            return False

        # ``create_task`` 需要运行中的事件循环。理论上不会走到这里（调用方都是
        # 异步接口），但测试与将来可能出现的同步调用点不该炸。
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False

        total_entries = sum(len(book.get("entries") or []) for book in books)
        self._vector_build_state = {
            "running": True,
            "book_id": "",
            "book_name": "",
            "done": 0,
            "total": total_entries,
            "error": "",
            "provider_id": handle.provider_id,
            "model": handle.model,
            "summary": None,
        }
        self._vector_build_task = asyncio.create_task(
            self._run_vector_build(books, handle, force=False, announce=announce)
        )
        return True

    async def _build_vector_index(
        self,
        books: list[dict[str, Any]],
        handle: EmbeddingHandle,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """逐本构建：按内容 hash 增量，跳过未变化的条目。

        资格口径见 :func:`_is_entry_vector_eligible`：**只有**勾了 ``vectorized``
        且未禁用、非常驻的条目参与建库（与 SillyTavern 默认口径一致）。

        **增量复用的前提是「同一个模型」**（P1-1）。只比 ``content_hash`` 不够：
        换模型后条目文本一点没变，全部条目都会走 ``reused`` 分支，然后用新模型
        的 ``provider_id`` / ``model`` / ``signature`` 覆盖保存**旧模型的向量**。
        后果是线上拿新模型的查询向量去跟旧模型的条目向量算分——同维度时算出一堆
        毫无意义的分数，不同维度时只要有一条正文改过就会撞上维度检查直接失败。

        ``force=True`` 时不复用旧向量（仍保留旧文件，只是整本重算），
        用于手动兜底「远端换了输出维度但 provider/model 都没变」这种缓存
        无法自证过期的情况。
        """
        built = 0
        reused = 0
        skipped = 0
        last_dim = 0
        # 资格判定参数：本轮固定，循环外取一次即可。
        for book in books:
            book_id = str(book.get("id") or "")
            book_name = str(book.get("name") or "")
            self._vector_build_state.update({
                "book_id": book_id,
                "book_name": book_name,
            })
            existing: dict[str, Any] = {}
            existing_hashes: dict[str, str] = {}
            dim_guess = 0
            loaded = None if force else self.store.vector_store.load(book_id)
            if loaded is not None:
                existing_meta, existing_vectors = loaded
                # 模型身份 = provider_id + model（+ 已知维度）。任一不符就整本重算。
                # ``handle.dim`` 为 0 表示配置里查不到静态维度，此时不能拿它做
                # 判据（否则「维度未知」会被误判成「维度变了」而白白全量重建）。
                same_model = (
                    str(existing_meta.get("provider_id") or "") == handle.provider_id
                    and str(existing_meta.get("model") or "") == handle.model
                    and (
                        not handle.dim
                        or int(existing_meta.get("dim") or 0) == handle.dim
                    )
                )
                if same_model:
                    existing = dict(existing_vectors)
                    dim_guess = int(existing_meta.get("dim") or 0)
                    # 复用旧 hash 才能判断「这条内容没变」。
                    try:
                        raw = json.loads(
                            self.store.vector_store.book_path(book_id).read_text(encoding="utf-8")
                        )
                        records = raw.get("entries") if isinstance(raw, dict) else None
                        if isinstance(records, dict):
                            for uid, record in records.items():
                                if isinstance(record, dict) and record.get("h"):
                                    existing_hashes[str(uid)] = str(record["h"])
                    except (OSError, ValueError):
                        existing_hashes = {}
                elif self.logger:
                    # 只在真正换模型时记一次，避免每本书刷一行。
                    self.logger.info(
                        "WorldInfo: vector index for book %s was built with a different "
                        "model (%s/%s), rebuilding from scratch with %s/%s",
                        book_id,
                        existing_meta.get("provider_id"),
                        existing_meta.get("model"),
                        handle.provider_id,
                        handle.model,
                    )

            # 收集符合条件的条目：未禁用 + 非常驻 + 勾了 vectorized。
            # 资格判定统一走 `_is_entry_vector_eligible()`，与状态统计、Hook 召回
            # 三处同口径，避免「建了但不召回」。
            #
            # 缓存键走 `assign_vector_keys()`：**按全书条目统一编号**，同书出现
            # 重复 UID 时后一条得到 `7#2`，不再互相覆盖向量（0.6.2）。
            vector_keys = assign_vector_keys(book.get("entries"))
            indexable: list[tuple[str, str, str]] = []
            for item, vector_key in zip(book.get("entries") or [], vector_keys):
                if not isinstance(item, Mapping):
                    continue
                data = item.get("data") or {}
                if not _is_entry_vector_eligible(data):
                    skipped += 1
                    continue
                # ``assign_vector_keys`` 已做过 UID 归一与去重；空键表示这条
                # 条目没有可用的 UID（缺键 / 全空白），按「跳过」处理。
                # 仍保留 `_coerce_uid` 的语义：`uid: null` 不能变成字面量 `"None"`。
                uid = vector_key
                if not uid:
                    skipped += 1
                    continue
                # V2 用 `keys`，ST 用 `key` —— 只读 `key` 会让 V2 条目丢掉全部
                # 关键词（P2-4）。
                text = entry_index_text(data, _entry_keys_for_index(data))
                if not text.strip():
                    skipped += 1
                    continue
                text = text[:VECTOR_INDEX_MAX_CHARS]
                indexable.append((uid, content_hash(text), text))

            # 分离「可复用」与「待重算」。只有同一模型且内容未变才复用。
            pending: list[tuple[str, str, str]] = []
            kept: dict[str, Any] = {}
            hashes: dict[str, str] = {}
            # 本轮（这本书）复用的条数。维度回滚时要把它从全局 reused 里扣回来，
            # 否则 summary 会虚报「复用了 N 条」而实际全部重算。
            reused_for_book = 0
            for uid, digest, text in indexable:
                hashes[uid] = digest
                cached_vec = existing.get(uid)
                if (
                    cached_vec is not None
                    and existing_hashes.get(uid) == digest
                    and (not dim_guess or len(cached_vec) == dim_guess)
                ):
                    kept[uid] = cached_vec
                    reused += 1
                    reused_for_book += 1
                    continue
                pending.append((uid, digest, text))

            dim = dim_guess
            live_dim = 0
            rebuilt_for_dim = False
            # **维度探测**（P1-3 的另一半）。
            #
            # ``handle.dim == 0``（配置里查不到静态维度）是很多服务商的常态，
            # 此时 ``same_model`` 只比对 provider/model，无法判断远端有没有换
            # 输出维度。若所有条目内容都没变，``pending`` 为空 → 下面的循环一次
            # 都不跑 → 旧维度的缓存被原样保留，而 Hook 侧用新维度算出的
            # ``cache_signature`` 永远对不上，表现为「向量召回静默全失效」。
            #
            # 所以抽第一条实测一次：维度一致就把它按原样复用（不计入 built），
            # 不一致则走下面的回滚分支整本重算。代价是最多 1 次额外 embedding。
            probe_uid = ""
            if not handle.dim and dim_guess and indexable and not pending:
                probe_uid = indexable[0][0]
                pending.append(indexable[0])
                kept.pop(probe_uid, None)
                reused -= 1
                reused_for_book -= 1
            queued = list(pending)
            cursor = 0
            self._vector_build_state["total"] = len(queued)
            self._vector_build_state["done"] = 0
            while cursor < len(queued):
                batch = queued[cursor : cursor + VECTOR_BUILD_BATCH]
                raw_vectors = await self._embed_texts(
                    handle, [item[2] for item in batch], VECTOR_BUILD_TIMEOUT
                )
                if raw_vectors is None:
                    raise RuntimeError("embedding batch failed")
                restart = False
                for (uid, _digest, _text), raw_vec in zip(batch, raw_vectors):
                    vec = l2_normalize(raw_vec) if raw_vec is not None else None
                    if vec is None:
                        # 坏向量不入库：写进去只会让下次读到脏数据。
                        skipped += 1
                        continue
                    if not live_dim:
                        live_dim = len(vec)
                        if dim and live_dim != dim and not rebuilt_for_dim:
                            # **P1-3**：旧缓存的维度与实测不符 —— 说明远端换了
                            # 输出维度，或 `model` 为空而后台换了模型。旧向量与新
                            # 查询向量不可比，必须整本按新维度重算。
                            #
                            # 朴素做法（报告伪代码）会在这里抛
                            # `dimension changed mid-build` 死锁：旧缓存不清，
                            # 用户每次点重建都重复失败。所以改为回滚已复用部分
                            # （kept 清空、reused 计数退回）后重来一次。
                            # 只允许回滚一次：同一构建内两次实测维度不同才是真的
                            # 异常（provider 在构建中途换模型）。
                            #
                            # **不要清 `hashes`**：它在循环前就为全体 `indexable`
                            # 填好了，循环内不会重写。清掉会让本次落盘丢失所有
                            # `"h"` 字段，下次构建的 `existing_hashes` 为空、又
                            # 整本重算 —— 换一次维度就永久失去增量复用。
                            rebuilt_for_dim = True
                            kept.clear()
                            reused -= reused_for_book
                            reused_for_book = 0
                            probe_uid = ""
                            dim = live_dim
                            queued = list(indexable)
                            self._vector_build_state["total"] = len(queued)
                            self._vector_build_state["done"] = 0
                            cursor = 0
                            restart = True
                            break
                        dim = live_dim
                    elif len(vec) != live_dim:
                        raise RuntimeError(
                            f"embedding dimension changed mid-build ({live_dim} -> {len(vec)})"
                        )
                    if probe_uid and uid == probe_uid:
                        # 探测成功且维度未变：这条本来就该复用，按原样放回 kept，
                        # 不计入 built，也不重复算一次 embedding 成本之外的东西。
                        probe_uid = ""
                        kept[uid] = existing[uid]
                        reused += 1
                        reused_for_book += 1
                        continue
                    kept[uid] = vec
                    built += 1
                if restart:
                    continue
                cursor += len(batch)
                self._vector_build_state["done"] = min(cursor, len(queued))

            if not dim or not kept:
                # 这本没有任何可索引条目（或全部条目都在本轮被排除）：
                # 清掉旧缓存，避免残留上一版模型 / 上一版 ``vectorized`` 的数据。
                #
                # ``not kept`` 这一半是必需的：用户取消书内最后一条
                # ``vectorized`` 时，``same_model`` 仍为真 → ``dim = dim_guess``
                # （非 0）→ 旧实现跳过 prune，反倒写出 ``entries: {}`` 的空缓存
                # 文件，并把 ``last_dim`` 留在元数据里。之后状态条会显示一个
                # 「维度 4096 但 0 条」的幽灵文件，且每次构建都重复写一遍。
                self.store.vector_store.prune_book(book_id)
                continue
            # P2-5（轻量版）：构建是后台任务，可能跑几分钟。如果这期间用户删了
            # 这本书，无条件落盘会把已删书的缓存**复活**（后续若构建失败或被
            # 取消，末尾的 prune_missing 也不会执行）。
            #
            # 只做一次路径存在性检查，不读整本书 —— 目的仅仅是「别把已删的书
            # 写回来」，不需要判断条目是否还在（那要多读一遍书，收益不抵成本）。
            if not self._book_file_exists(book_id):
                self.store.vector_store.prune_book(book_id)
                if self.logger:
                    self.logger.debug(
                        "WorldInfo: book %s disappeared during vector build; "
                        "skipping its cache write",
                        book_id,
                    )
                continue
            # **落盘前按当前合格条目收窄**（r8 复审 P3）。
            #
            # 构建用 `books` 快照跑了很久（3555 条实测 20 秒起、弱网可达数分钟），
            # 期间用户完全可能把书里的 `vectorized` 全取消、或改成禁用 / 常驻。
            # 只检查文件存在性的话，`kept` 里那批**已不合格**的向量会被原样写回：
            # 缓存文件白占空间（4096 维 ≈ 21.8 KB/条），`status()` 也会读到旧 `dim`。
            #
            # 召回与 `indexed` 计数本来就靠 `_collect_vector_hits` / 
            # `api_vector_status` 与合格集合求交挡住，所以此前的危害仅限磁盘与
            # 状态条；这里补齐后，落盘内容与书的真实状态才是严格一致的。
            eligible_now = self._vector_eligible_uids(book_id)
            if not eligible_now:
                # 期间被清空了：整本缓存该消失，而不是写回旧向量。
                self.store.vector_store.prune_book(book_id)
                if self.logger:
                    self.logger.debug(
                        "WorldInfo: no eligible entries left in book %s after "
                        "build; cache pruned instead of written",
                        book_id,
                    )
                continue
            pruned_stale = [uid for uid in kept if uid not in eligible_now]
            if pruned_stale:
                for uid in pruned_stale:
                    kept.pop(uid, None)
                # `hashes` 不必同步删：`VectorStore.save()` 只按 `vectors` 的键
                # 取值，多余的 hash 条目会被自然忽略。
                if self.logger:
                    self.logger.debug(
                        "WorldInfo: dropped %d stale vector(s) for book %s that "
                        "lost eligibility during the build",
                        len(pruned_stale),
                        book_id,
                    )
            if not kept:
                self.store.vector_store.prune_book(book_id)
                continue
            self.store.vector_store.save(
                book_id,
                provider_id=handle.provider_id,
                model=handle.model,
                dim=dim,
                vectors=kept,
                hashes=hashes,
            )
            # 记录**最后一本真正有向量**的维度。直接用循环变量 ``dim`` 的话，
            # 末尾一本若全是禁用/空条目（``dim == 0``）会把前面几本的维度
            # 覆盖成 0，前端状态条就显示「维度 0」。
            last_dim = dim
        # 清掉已删除书籍的残留缓存。
        #
        # **不能只用 `list_books()`**：它会把「暂时读取失败 / JSON 语法错」
        # 的书跳过（`_read_book()` 返回 None），于是这本只是**临时损坏**的书
        # 会被当成「已删除」，向量缓存被 `unlink()` —— 用户修好 JSON 后被迫
        # 整本重算（3,555 条 4096 维约 58 MB）。把磁盘上实际存在的
        # `books/*.json` 文件名也并进存活集，就只在文件真的消失时才清理。
        valid_ids = {
            str(item.get("id") or "") for item in self.store.list_books()
        }
        books_dir = getattr(self.store, "books_dir", None)
        if books_dir is not None:
            try:
                if books_dir.is_dir():
                    valid_ids.update(path.stem for path in books_dir.glob("*.json"))
            except OSError:
                # 目录读不了就只按 list_books() 的结果清理：宁可不删，也不误删。
                pass
        self.store.vector_store.prune_missing(valid_ids)
        return {
            "built": built,
            "reused": reused,
            "skipped": skipped,
            "books": len(books),
            "dim": last_dim,
        }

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
        # 真正被打开的书：只有它们需要补向量索引。
        touched: list[str] = []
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
            touched.append(book_id)
        # 只对「被打开」的书补向量；关闭时无需处理（停用的书不参与 Hook 召回）。
        if enabled and touched:
            self._schedule_auto_vector_sync(touched)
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

        # 宏取值：面板没有会话上下文，由请求体显式给出。默认空串 = 不展开，
        # 与真实 Hook 在拿不到人格时的行为一致（``{{char}}`` 原样保留）。
        macro_user = payload.get("macro_user", "")
        if not isinstance(macro_user, str) or len(macro_user) > MATCH_TEST_MAX_MACRO_CHARS:
            return error_response(
                f"macro_user 必须是字符串且不超过 {MATCH_TEST_MAX_MACRO_CHARS} 字符",
                status_code=400,
            )
        macro_char = payload.get("macro_char", "")
        if not isinstance(macro_char, str) or len(macro_char) > MATCH_TEST_MAX_MACRO_CHARS:
            return error_response(
                f"macro_char 必须是字符串且不超过 {MATCH_TEST_MAX_MACRO_CHARS} 字符",
                status_code=400,
            )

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

            # 来源优先级（insertion_strategy）需要在面板里也生效，否则面板与真实
            # Hook 结论不一致。必须用 ``list_books()`` 而不是 ``get_book_view()``：
            # 前者的 ``scope`` 已通过 resolve_book_scope() 合成了**分组级**覆盖，
            # 后者是磁盘原书，会漏掉「继承分组人格绑定」的书。
            # list_books() 走 _meta_cache，命中后开销可忽略。
            meta_scopes = {
                str(item.get("id")): (item.get("scope") or {})
                for item in self.store.list_books()
            }
            persona_bound_ids = {
                bid
                for bid in book_ids
                if meta_scopes.get(bid, {}).get("persona_mode") == PERSONA_MODE_SELECTED
            }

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
                persona_bound_ids=persona_bound_ids,
                macro_user=macro_user,
                macro_char=macro_char,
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
        #
        # ``expand_basic_macros`` 打开时也必须解析：``{{char}}`` 要知道当前角色名。
        # 这是用户显式开启的功能，所以为它多一次查询是可接受的代价；关闭时
        # 门控与 0.5.0 逐字一致。
        needs_persona = any(
            (item.get("scope") or {}).get("persona_mode") == PERSONA_MODE_SELECTED
            for item in enabled_meta
        )
        persona_id: str | None = None
        if needs_persona or settings.get("expand_basic_macros", False):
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
        # 来源优先级（insertion_strategy）需要知道哪些书绑定了人格。
        # 必须用 ``books_meta`` 而不是 ``book.get("scope")``：
        # ``list_books()`` 出去的 ``scope`` 已经过 resolve_book_scope() 合成了
        # **分组级**覆盖，而 ``get_book_view()`` 返回的是磁盘原书（不含覆盖）。
        # 用后者会漏掉「继承分组人格绑定」的书。
        persona_bound_ids: set[str] = {
            str(item.get("id", ""))
            for item in books_meta
            if (item.get("scope") or {}).get("persona_mode") == PERSONA_MODE_SELECTED
        }
        books = [book for book in (self.store.get_book_view(item["id"]) for item in books_meta) if book]
        if not books:
            return

        state = self.store.get_session_state(umo) if umo else {"entries": {}}
        entries_state = state.get("entries")
        if not isinstance(entries_state, dict):
            entries_state = {}
            state["entries"] = entries_state
        # 发言人名称有两个用途，**受不同开关控制**：
        #   1. 拼进扫描文本（`include_names` + `name_prefix_mode`）；
        #   2. 展开 `{{user}}`（`expand_basic_macros`）。
        # 旧写法只在 `include_names=True` 时取值，于是「关掉来源前缀、仍开着宏」
        # 时 `{{user}}` 永远拿到空串并被原样保留 —— 用户看起来就是「宏坏了」。
        # 放宽条件是零副作用的：`build_scan_segments()` 内部走
        # `resolve_name_mode(settings)`，`include_names=False` 时它返回 `"off"`，
        # 名字因此不会进扫描文本。
        try:
            needs_sender_name = bool(settings.get("include_names", True)) or bool(
                settings.get("expand_basic_macros", False)
            )
            sender_name = event.get_sender_name() if needs_sender_name else ""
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
        base_depth = max(0, int(settings.get("scan_depth", 3)))
        max_entry_depth = required_scan_depth(prepared, base_depth)
        # 最少激活补扫要走更早的历史，采集窗口必须先放开 —— 否则更早的消息根本
        # 进不到 ``segments``，补扫扫的仍是原来那段。
        min_act = max(0, int(settings.get("min_activations", 0) or 0))
        if min_act > 0:
            raw_cap = max(0, int(settings.get("min_activations_depth_max", 0) or 0))
            effective_cap = DEFAULT_MIN_ACTIVATIONS_DEPTH_MAX if raw_cap == 0 else raw_cap
            if effective_cap <= base_depth and self.logger:
                # 归一化已把 ``0 < depth_max <= scan_depth`` 钳到 scan_depth+1，
                # 走到这里只剩「scan_depth >= 20 且 depth_max 取默认 20」的情况。
                # 此时补扫无深度可扩，明确记一条而不是静默空转。
                self.logger.debug(
                    "WorldInfo: min_activations sweep has no room to grow "
                    "(scan_depth=%d >= cap=%d); set min_activations_depth_max "
                    "explicitly to go deeper",
                    base_depth,
                    effective_cap,
                )
            fetch_depth = max(max_entry_depth, min(effective_cap, context_count + 1))
        else:
            fetch_depth = max_entry_depth
        segments, _ = build_scan_segments(
            req,
            fetch_depth,
            resolve_name_mode(settings),
            str(sender_name or ""),
            # ST 的 ``\x01`` 分隔符：只影响扫描文本前缀，不改变槽位语义。
            bool(settings.get("use_st_message_separator", False)),
        )
        # 宏名：只有开关打开时才取值，关闭时空串 → matcher 完全跳过展开分支，
        # 与加该参数前的执行路径逐字一致（连 ``"{{" in key`` 的字符串扫描都省了）。
        _macros_on = bool(settings.get("expand_basic_macros", False))
        macro_user = str(sender_name or "") if _macros_on else ""
        macro_char = str(persona_id or "") if _macros_on else ""
        # 向量召回（0.6.0）：走**短超时 + 静默降级**。任何失败（没配 provider、
        # 超时、API 报错、缓存缺失）都返回 None，run_activation 照常按关键词跑。
        # 绝不因为向量不可用就跳过注入 —— 关键词路径本来就是完整的召回手段。
        vector_hits = None
        if settings.get("vector_enabled", False):
            vector_hits = await self._collect_vector_hits(prepared, segments, settings)
        result = run_activation(
            prepared,
            segments,
            settings,
            persona_bound_ids=persona_bound_ids,
            macro_user=macro_user,
            macro_char=macro_char,
            vector_hits=vector_hits,
        )

        # 预算溢出的可观测性（1.5）。只记汇总数字与 umo，不记聊天正文；
        # 绝不给 IM 会话发提示消息 —— 那是聊天干扰，不是管理功能。
        if result.get("budget_overflowed"):
            self._last_overflow = {
                "umo": umo,
                "used": result.get("budget_chars_used", 0),
                "budget": settings.get("budget_chars", 24000),
                "at": int(time.time()),
            }
            if settings.get("alert_on_overflow", False) and self.logger:
                # 每轮都可能溢出，用 debug 之外的 warning 会刷屏；只有用户
                # 显式打开 alert_on_overflow 才升级成 warning。
                self.logger.warning(
                    "WorldInfo: budget overflowed (%d/%d chars) for umo=%s",
                    self._last_overflow["used"],
                    self._last_overflow["budget"],
                    umo,
                )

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
            expand_macros=_macros_on,
            macro_user=macro_user,
            macro_char=macro_char,
            # 真实 Hook 不传 ``rng``（用模块级 ``random``）：每轮都该是新的随机结果。
            # ``message_count`` 让 ``{{pick}}`` 在同一轮稳定、跳轮变化。
            message_count=message_count,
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
        # 按书名聚合命中条数：多书同时命中时，「哪几本真的进来了」比总数更有用。
        # 口径与 `render_dynamic_context` 一致 —— 正文为空的条目不参与统计
        # （只含 `{{// 注释}}` 的条目展开后也会变成空串，这里按原文判断，
        # 极少数情况下会多算一条，不影响量级判断）。
        hits = Counter(
            str(item.get("book_name") or item.get("book_id") or "")
            for item in activated
            if str(
                item.get("clean_content")
                or (item.get("entry") or {}).get("content")
                or ""
            ).strip()
        )
        self.logger.info(
            "WorldInfo 已注入: 命中 %d 条 [%s], %d 字符, 约 %d tokens (递归 %d 轮)",
            len(activated_lines),
            ", ".join(f"{name or '?'}({count})" for name, count in hits.most_common()),
            len(dynamic_context),
            _estimate_tokens(dynamic_context),
            result.get("passes", 1),
        )

    async def terminate(self):
        """Cancel the background vector build, if any.

        匹配测试面板的 worker thread 不可取消（``asyncio.to_thread`` 就是这么
        定义的），所以那里**只**读取书与设置、不写盘，跑完即弃，不阻塞卸载。

        向量构建不一样：它是真正的 ``asyncio.Task``，且**会写盘**。插件在
        600 秒构建中途重载时，旧任务会继续往 vectors/ 里写数据 —— 而那些数据
        属于已经被卸载的实例，新实例可能同时在做别的构建。所以这里必须取消。

        不 ``await`` 它：``cancel()`` 之后协程会在下一个 ``await`` 点收到
        ``CancelledError``，而 ``_run_vector_build()`` 已经处理了该异常
        （把 ``running`` 置回 False 后原样抛出）。等待会让重载多停一拍，
        收益不抵成本。
        """
        task = getattr(self, "_vector_build_task", None)
        if task is not None and not task.done():
            task.cancel()
        self._vector_build_task = None
        return
