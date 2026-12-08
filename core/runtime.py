"""Runtime helpers that adapt AstrBot requests to the World Info engine.

AstrBot does not expose ST's full prompt-construction pipeline.  This
module therefore builds a faithful message scan buffer where possible and
keeps the remaining differences explicit in COMPATIBILITY.md.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .matcher import INSERTION_STRATEGY_EVENLY, scan_worldbooks
from .parser import (
    assign_vector_keys,
    entry_disabled,
    is_v2_book,
    normalize_entry,
    safe_int as _safe_int,
)


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                value = item.get("text") if isinstance(item.get("text"), str) else item.get("content")
                if isinstance(value, str):
                    parts.append(value)
            else:
                value = getattr(item, "text", None)
                if isinstance(value, str):
                    parts.append(value)
        # 多模态纯图片 / 多段空文本块若全为空白，不能拼出 "\n" 导致误加 "user: \n"
        # 前缀并多计可见消息数；只要存在非空片段则保持原拼接，不改变段落空行（P2-7）。
        if not any(part.strip() for part in parts):
            return ""
        return "\n".join(parts)
    if isinstance(content, Mapping):
        value = content.get("text") if isinstance(content.get("text"), str) else content.get("content")
        return value if isinstance(value, str) else ""
    return str(getattr(content, "text", "") or "")


NAME_PREFIX_MODES = ("off", "name", "role", "auto")


def _name_mode(include_names: Any) -> str:
    """Resolve the message prefix mode from a bool or an explicit mode string.

    ``True`` keeps the historical behaviour (prefer a real sender name, fall
    back to the role label); ``False`` disables prefixes entirely.
    """
    if include_names is None or include_names is True:
        return "auto"
    if include_names is False:
        return "off"
    value = str(include_names).strip().lower()
    return value if value in NAME_PREFIX_MODES else "auto"


def _message_parts(message: Any) -> tuple[str, Any, str]:
    # 判 ``Mapping`` 而不是 ``dict``：OPT-3 之后运行时会传进 ``MappingProxyType``
    # 组成的物理只读视图，用 ``dict`` 判定会让这类消息掉进下面的 getattr 分支，
    # 而 ``getattr(mapping, "role", "")`` 恒为空 —— 整条消息被静默当成空片段
    # 丢掉，既不报错也不留痕。``dict`` 及其子类本来就命中 ``isinstance(..., dict)``，
    # 所以这个改动对现有行为零影响。
    if isinstance(message, Mapping):
        role = str(message.get("role") or "")
        name = str(message.get("name") or message.get("sender_name") or "")
        return role, message.get("content", ""), name
    role = str(getattr(message, "role", "") or "")
    name = str(getattr(message, "name", "") or getattr(message, "sender_name", "") or "")
    return role, getattr(message, "content", ""), name


def _prefix_for(mode: str, role: str, name: str) -> str:
    if mode == "off":
        return ""
    if mode == "name":
        return f"{name}: " if name else ""
    if mode == "role":
        return f"{role}: " if role else ""
    # auto: prefer a real speaker name, fall back to the role label.
    if name:
        return f"{name}: "
    return f"{role}: " if role else ""


def resolve_name_mode(settings: dict[str, Any]) -> str:
    """Combine the legacy ``include_names`` switch with ``name_prefix_mode``."""
    if settings.get("include_names", True) is False:
        return "off"
    return _name_mode(settings.get("name_prefix_mode", "auto"))


def _context_items(req: Any) -> list[Any]:
    """``req.contexts`` 的健壮视图：非序列（字符串 / bytes / 映射 / None）当成空。

    为什么不能直接 ``list(contexts)``：``list("abc")`` 会得到 3 个单字符元素，
    于是 ``visible`` 虚高、扫描缓冲里出现单字符段，匹配结果会莫名其妙。"字符串
    被当成消息列表" 在第三方 platform adapter 里真实存在。
    """
    contexts = getattr(req, "contexts", None)
    if contexts is None or isinstance(contexts, (str, bytes, Mapping)):
        return []
    try:
        return list(contexts)
    except TypeError:
        return []


def count_context_messages(req: Any) -> int:
    """``req.contexts`` 的条数（与 :func:`count_visible_messages` 同一个健壮视图）。

    与 ``count_visible_messages()`` 的区别：这里**不**把本轮 prompt 折进来。
    ``/reset`` 判定需要这个原始值（P1-5）。
    """
    return len(_context_items(req))


def count_visible_messages(req: Any) -> int:
    """Visible message count used by Sticky/Cooldown/Delay.

    ⚠️ **This value is NOT monotonic.** It is derived from ``req.contexts``, and
    AstrBot writes the *truncated / compressed* history back to the database
    after every request (``internal.py`` hook fires before
    ``ContextManager.process()`` truncates). So on the round after a truncation
    this count can drop or even freeze forever. Never use it directly as a
    Sticky/Cooldown/Delay clock — feed it to :func:`advance_message_clock`.
    """
    prompt = _content_to_text(getattr(req, "prompt", ""))
    return len(_context_items(req)) + (1 if prompt else 0)


MESSAGE_CLOCK_STEP = 2
"""一步对话的消息条数（user + assistant），回绕时按此推进时钟。"""


def advance_message_clock(
    session_state: dict[str, Any],
    visible_messages: int,
    *,
    fallback_step: int = MESSAGE_CLOCK_STEP,
    context_count: int | None = None,
) -> tuple[int, bool]:
    """Advance the session-level **monotonic** message clock (BUG-10).

    Why this exists: ST measures Sticky / Cooldown / Delay in *messages*
    (``sticky=4`` means "stay for 4 messages", i.e. 2 turns). The plugin used
    ``count_visible_messages(req)`` directly, but AstrBot truncates or compresses
    the conversation and persists the shorter history, so that value drops or
    freezes. ``elapsed = count - last_activated`` then goes negative or stalls,
    and ``0 < elapsed <= window`` silently stops working — Sticky may never
    expire (permanently forced) or expire instantly, and Cooldown can deadlock
    (suppressed → never activates → ``last`` never updates → still suppressed).

    The clock keeps the *message* unit while staying strictly increasing:

    * **normal growth** — advance by ``visible - prev_visible``, so the result is
      byte-identical to the un-truncated conversation;
    * **truncation / llm_compress wrap** — advance by ``fallback_step`` (one
      question + one answer), so ``elapsed`` keeps growing;
    * **conversation cleared** — treat as a brand-new conversation, reset to
      ``visible`` and tell the caller to drop the stale per-entry timers.

    ``context_count`` is the raw ``len(req.contexts)``. Pass it whenever the
    caller knows it: the reset test above uses ``visible``, which folds the
    current prompt in, so a user sending an image-only message (``prompt == ""``)
    over a single remaining summary message would look like a fresh chat and
    wipe every timer (P1-5). With the raw count the test becomes
    ``context_count == 0``, which only a real clear satisfies.

    Detecting that clear needs the **previous** raw count, which the caller
    persists as ``last_context_count`` (F-9). Using ``prev_visible > 1`` alone
    misses the chain "``llm_compress`` down to 1 summary message" + "this turn
    is an image-only message" + "next turn ``/reset``", because ``prev_visible``
    collapses to 1 along the way. Session files written before 0.4.5 have no
    such key; they fall back to the old ``prev_visible > 1`` test unchanged.

    Returns ``(clock, was_reset)``.

    Precondition: **call this exactly once per LLM request.** The clock is
    accumulative, so a second call within the same request would advance it
    again. AstrBot invokes ``OnLLMRequestEvent`` once per request, inside the
    per-session lock and outside any retry loop, so no reentrancy guard is
    needed here.
    """
    visible = max(0, _safe_int(visible_messages, 0))
    if not isinstance(session_state, dict):
        return visible, False

    prev_clock_raw = session_state.get("message_clock")
    prev_visible_raw = session_state.get("last_visible_count")
    step = max(1, _safe_int(fallback_step, MESSAGE_CLOCK_STEP))

    prev_clock = _safe_int(prev_clock_raw, -1)
    prev_visible = _safe_int(prev_visible_raw, -1)

    if prev_clock < 0 or prev_visible < 0:
        # 首次运行、0.4.1 旧文件升级，或字段被写坏（非数值 / 负数）。
        #
        # 关键：**不能因为一个字段坏了就丢掉另一个合法字段**。旧写法直接
        # ``max(0, safe_int(x, 0))`` 会把坏值静默归零，时钟从 20 掉到 2，
        # ``elapsed`` 立刻变负 —— BUG-10 以新形态复活（P1-4）。
        # 这里取「已知信息里的下界」再往前推一步，保证严格单调。
        entries = session_state.get("entries")
        max_last = -1
        if isinstance(entries, dict):
            for saved in entries.values():
                if not isinstance(saved, dict):
                    continue
                raw = saved.get("last_activated_message_count")
                if raw is None:
                    # 与 ``apply_timed_effects()`` 同一口径：旧字段名也要读，
                    # 否则两边基准不一致（P2-7）。
                    raw = saved.get("last_activated")
                if raw is not None:
                    max_last = max(max_last, _safe_int(raw, -1))
        floor = max(prev_clock, prev_visible, max_last)
        if floor >= 0:
            # 恢复分支同样要判 `/reset`。
            #
            # 旧会话升级（0.4.1 文件只有 last_activated_*）或时钟字段被写坏时
            # 会走到这里。如果直接返回「下界 + step」，用户在这个会话里点
            # `/reset` 后时钟仍从旧的 floor 往前推，旧定时器会串进新对话 ——
            # 而正常路径（下面那段）是能正确清空的，等于同一个行为在两条分支
            # 上不一致（P2-3）。
            #
            # 但恢复分支**只在拿到真实 context_count 且为 0 时才敢判清空**：
            # 这条路径的 prev_visible 本身不可信（可能就是坏的），`visible <= 1`
            # 无法区分「历史被截断到 1 条」与「用户清空对话」。宁可漏判一次
            # 清空，也不能把仍在进行中的会话定时器清掉。
            if context_count is not None:
                raw_context_count = _safe_int(context_count, -1)
                if raw_context_count == 0 and floor > 1:
                    return visible, True
            return max(floor + step, visible), False
        # 完全没有任何历史（全新会话）：直接以当前可见数为准。不能加 step，
        # 否则首轮 visible=1 会变成 2，让 delay=2 的条目提前解锁。
        return visible, False

    if context_count is not None:
        # 用 `_safe_int` 而不是裸 `int()`：脏值 `float('inf')` 会让 `int()` 抛
        # `OverflowError`，而这不是 `ValueError` 的子类，旧的 try 捕不到（P2-2）。
        raw_context_count = _safe_int(context_count, -1)
        # 判 `/reset` 优先用上一轮落盘的 `last_context_count`（F-9）。
        #
        # 只用 `prev_visible > 1` 会漏掉这一串四重条件同时成立的场景：
        # `llm_compress` 把历史压到只剩 1 条摘要（`context_count == 1`），
        # 恰好这轮用户发纯图片 / 语音（`prompt == ""`，于是 `visible == 1`），
        # 下一轮再 `/reset`。此时 `prev_visible == 1`，`1 > 1` 为假 → 判不出清空，
        # 旧会话时钟（可能已到 23）被新对话整个继承：
        #   · `delay=20` 的条目**开局立刻解锁**（`clock=23 >= 20`），这是不可逆的；
        #   · `sticky` / `cooldown` 会晚几轮才自然过期（实测 sticky=4 多活 2 轮）。
        #
        # `context_count` 是原始 `len(req.contexts)`，不折本轮 prompt，正好不受
        # 「这轮发的是图片」影响。它只缺一个「上一轮值」，所以自己存一份。
        #
        # 老 session 文件（0.4.5 之前）没有这个键 → `prev_ctx == -1` → 退回旧判据，
        # 行为与升级前完全一致，不需要迁移脚本。
        #
        # 为什么不能用 `prev_clock > 1` 代替：`max_turns=0` 无历史模式下每轮
        # `context_count` 恒为 0，但时钟仍按 1→3→5 递增，改成 `prev_clock > 1`
        # 会让该模式从第 2 轮起**每轮都误判成 `/reset`**，定时效果全部失效。
        raw_prev_ctx = session_state.get("last_context_count")
        prev_ctx = _safe_int(raw_prev_ctx, -1) if raw_prev_ctx is not None else -1
        if prev_ctx >= 0:
            is_reset = raw_context_count == 0 and prev_ctx >= 1
        else:
            is_reset = raw_context_count == 0 and prev_visible > 1
    else:
        is_reset = visible <= 1 and prev_visible > 1
    if is_reset:
        return visible, True

    if visible > prev_visible:
        return prev_clock + (visible - prev_visible), False

    return prev_clock + step, False


def build_scan_segments(
    req: Any,
    scan_depth: int,
    include_names: Any = True,
    sender_name: str = "",
    use_st_separator: bool = False,
) -> tuple[list[str], int]:
    """Return per-message scan segments and the visible message count.

    `scan_depth=1` scans the current prompt only; `scan_depth=0` disables the
    initial chat scan but still allows constant and recursively activated
    entries. AstrBot's request context may already be truncated by the model
    provider, so message_count is the best count available to this hook rather
    than a guarantee of the complete persistent transcript length.

    ``include_names`` accepts ``True``/``False`` for backward compatibility and
    the explicit modes ``off`` / ``name`` / ``role`` / ``auto``.

    ``use_st_separator`` prepends ST's ``\\x01`` marker to every **non-empty**
    segment. ST's outgoing prompt uses ``\\x01`` as the message separator and
    World Info keys are allowed to encode it (``^\\x01Name``) to anchor a hit to
    the beginning of a message. AstrBot hands us a pre-split list, so the marker
    is lost; re-adding it is what makes those keys work.

    ⚠️ Empty slots **never** get the marker (M8). A slot with only ``"\\x01"``
    would be non-empty text that no key can match, silently consuming a scan
    window position and breaking the P1-2 slot semantics below. Empty slots stay
    ``""`` so the downstream ``if not segment`` / join logic still recognises
    them.

    **每个消息占一个槽位**（历史在前、本轮在尾），空文本的消息也保留 ``""``
    占位。旧写法把空消息整个丢掉，于是槽位前移：只要书库里有别的条目把
    ``scan_depth`` 拉大，采集窗口就会多括进一条历史，而 ``scan_depth=1`` 的
    条目本该只扫本轮 —— 它扫到了上一轮内容并误触发（P1-2）。

    ⚠️ 这是**语义修正**：``scanDepth=N`` 的含义由「最近 N 条**有文本**的消息」
    变为「最近 N 个**消息槽位**」。纯文本对话无差别，图片 / 语音穿插的会话中
    同样 ``scanDepth`` 的扫描范围会略微收窄。
    """
    context_items = _context_items(req)
    sep = "\x01" if use_st_separator else ""

    mode = _name_mode(include_names)
    prompt = _content_to_text(getattr(req, "prompt", ""))
    segments: list[str] = []
    if scan_depth > 1:
        previous_count = scan_depth - 1
        for message in context_items[-previous_count:]:
            role, content, name = _message_parts(message)
            text = _content_to_text(content)
            # 空消息也必须占位：丢弃会让后面的槽位整体前移（P1-2）。
            # 分隔符只加在非空段上（M8），空槽位恒为 ""。
            segments.append((sep + _prefix_for(mode, role, name) + text) if text else "")

    if scan_depth > 0:
        if not prompt:
            # 本轮是纯图片 / 语音：仍占一个槽位，否则 scan_depth=1 会退到上一轮。
            segments.append("")
        else:
            if mode == "off":
                prefix = ""
            elif mode == "role":
                prefix = "user: "
            else:
                # auto / name：只使用真实发言人名称。
                #
                # 历史消息（上面的循环）在 auto 且无名时会退回角色前缀，但当前
                # 这条消息刻意不退回：凭空插入 "user: " 会让 "user" / "assistant"
                # 这类英文关键词误命中，而当前消息恰恰是最容易触发误判的位置。
                # 这一处「文档与实现不一致」已按实现修正 _conf_schema.json 的说明，
                # 而不是改代码去迁就文档 —— 改代码会静默改变已有世界书的激活结果。
                prefix = f"{sender_name}: " if sender_name else ""
            segments.append(sep + prefix + prompt)

    # ProviderRequest may expose only the context window used for this request,
    # not the complete persistent transcript. This count is therefore an
    # approximation for timed effects, but it is stable for one request.
    message_count = len(context_items) + (1 if prompt else 0)
    return segments, message_count


def apply_timed_effects(
    books: list[dict[str, Any]],
    session_state: dict[str, Any] | None,
    message_count: int,
    *,
    normalized_getter: Callable[[dict[str, Any]], Any] | None = None,
) -> list[dict[str, Any]]:
    """Prepare session-local copies for ST Sticky/Cooldown/Delay.

    The source document is never changed. Timed effects are stored per AstrBot
    session and measured in message-count units, approximated from ProviderRequest
    contexts. Older state files using ``last_activated`` (turn counter) remain
    readable as a read-side fallback.

    Book-level fields (id / name / enabled / format / scope / source_document)
    are shared read-only: copying them per request would copy the whole source
    JSON for nothing.

    Two paths produce identical output:

    * **fast path** — ``normalized_getter`` returns a
      :class:`core.storage.NormalizedBookCache` whose entries are already
      normalised and physically frozen. Only the outer dict is shallow-copied
      per request (and only for entries that are actually rewritten), which is
      what makes the hook affordable on a 3,500-entry library.
    * **fallback path** — no getter (tests, diagnostics, direct callers):
      ``normalize_entry()`` deep-copies every entry, exactly as before.
    """
    # 脏会话文件（外部改坏、旧版本遗留）不能让整轮 Hook 崩掉：
    # ``session_state`` 非字典时当成空状态。
    if not isinstance(session_state, dict):
        session_state = {}
    entries_state = session_state.get("entries", {})
    if not isinstance(entries_state, dict):
        entries_state = {}

    prepared: list[dict[str, Any]] = []
    for source_book in books:
        book = {key: value for key, value in source_book.items() if key != "entries"}
        book["entries"] = []
        prepared.append(book)
        # ``"entries": null`` 在外部 JSON 里很常见。``get("entries", [])``
        # 只在**缺键**时给默认值，键存在且为 None 时照样返回 None，紧接着
        # ``len(raw_entries)`` 就抛 TypeError（L-1）。
        raw_entries = source_book.get("entries") or []
        is_character_book = is_v2_book(source_book)
        # 向量缓存键：**只算一次**，两条路径各拿同一个结果写进 runtime item。
        # 必须基于原始条目的 uid/data 计算（那是唯一权威来源）；下游的
        # `assign_vector_keys()` 会优先采纳这里的预计算值，不再自己推算 ——
        # 否则快路径剥掉 `data` 键后两侧会算出不同的键（0.6.2）。
        vector_keys = assign_vector_keys(raw_entries)
        cached_view = normalized_getter(source_book) if normalized_getter is not None else None

        if cached_view is not None and len(cached_view.records) == len(raw_entries):
            _fill_from_cache(
                book, raw_entries, cached_view, entries_state, message_count,
                vector_keys=vector_keys,
            )
            continue

        for index, item in enumerate(raw_entries):
            # 外部 JSON 可能把条目写成 null / 字符串：直接 `item.get()` 会让整轮
            # Hook 抛 AttributeError（P2-4）。
            if not isinstance(item, Mapping):
                continue
            raw_data = item.get("data", {})
            raw_data = raw_data if isinstance(raw_data, Mapping) else {}
            # 与 _fill_from_cache 同一口径：V2 书里认不出形态的条目也要走
            # V2 的默认位置（R2-11）。
            data = normalize_entry(raw_data, character_book=is_character_book)
            runtime_item = {
                key: value
                for key, value in item.items()
                if key not in ("data", "_runtime_data")
            }
            # 预计算键（与建索引侧同一字符串）。无 UID 条目这里是空串，
            # `assign_vector_keys` 用 `in` 判定，不会把它当成「没算过」。
            runtime_item["_vector_key"] = vector_keys[index]
            book["entries"].append(runtime_item)
            key = f"{book.get('id')}:{item.get('uid')}"
            saved = entries_state.get(key, {})
            if not isinstance(saved, dict):
                # session 文件里出现脏值（如字符串）时不能直接 .get()，
                # 否则整个 Hook 抛 AttributeError（P2-11）。
                saved = {}
            last_message = saved.get("last_activated_message_count")
            if last_message is None:
                # Legacy fallback from the initial alpha checkpoint.
                last_message = saved.get("last_activated", -1)
            # 四个标量必须各自容错：旧写法共用一个 try/except，任何一个字段
            # 出现脏值都会把其余三个合法值一起重置，等于绕过 delay / cooldown。
            #
            # ``-1`` 是「从未激活」哨兵。**不能**用 ``-10**9``（P2-1）：
            # ST 用户常用 ``sticky: 9999999999`` 表示「触发后永久常驻」，而
            # ``elapsed = message_count - (-10**9)`` ≈ 1e9，恰好落在
            # ``0 < elapsed <= sticky`` 里 —— 从未激活的条目会在第 1 轮就被
            # 强制常驻（或直接被 cooldown 禁用）。用 -1 后 ``elapsed`` 是大正数
            # 仍然大于 sticky？不会：下面的判断加了 ``last_message >= 0`` 前置，
            # 从未激活时根本不进入 sticky / cooldown 分支。
            last_message = _safe_int(last_message, -1)
            delay = max(0, _safe_int(data.get("delay"), 0))
            cooldown = max(0, _safe_int(data.get("cooldown"), 0))
            sticky = max(0, _safe_int(data.get("sticky"), 0))

            # An explicitly disabled entry must never be revived by a leftover
            # sticky window (ST checks `entry.disable` first).
            if entry_disabled(data):
                data["disable"] = True
                data.pop("_worldinfo_sticky_forced", None)
                runtime_item["_runtime_data"] = data
                continue

            # ``delay and ...``：与 ``_fill_from_cache`` 的
            # ``record.delay and message_count < record.delay`` 保持同一口径。
            # 裸写 ``message_count < delay`` 在「delay == 0 且 message_count 为负」
            # 时成立（``-1 < 0``），会把本该可用的条目禁掉；而缓存快路径因为
            # ``record.delay`` 为假直接跳过整段，两条路径给出相反的结论（P3-2）。
            # 正常 ``message_count >= 0`` 时两种写法的结果完全一致。
            if delay and message_count < delay:
                data["disable"] = True
            elif last_message >= 0:
                # 只有**真正激活过**的条目才计算 sticky / cooldown 窗口。
                elapsed = message_count - last_message
                if sticky and 0 < elapsed <= sticky:
                    data["constant"] = True
                    data["probability"] = 100
                    data["disable"] = False
                    data["_worldinfo_sticky_forced"] = True
                elif cooldown and 0 < elapsed <= sticky + cooldown:
                    data["disable"] = True

            runtime_item["_runtime_data"] = data
    return prepared


def _fill_from_cache(
    book: dict[str, Any],
    raw_entries: list[dict[str, Any]],
    cached_view: Any,
    entries_state: dict[str, Any],
    message_count: int,
    *,
    vector_keys: list[str] | None = None,
) -> None:
    """Populate ``book["entries"]`` from a frozen normalised cache.

    Entries that need no rewrite share ``record.data`` **as-is**. That container
    is a ``MappingProxyType`` (all the way down), so sharing is not just cheap
    but strictly safer than copying: any downstream write raises instead of
    silently corrupting another session's view. Entries that must be rewritten
    (disabled / delay / sticky / cooldown) get a request-private outer ``dict``.

    Copying every entry instead would cost ~8 ms on a 3,500-entry library for
    no benefit — ``dict(MappingProxyType)`` is roughly 15x slower than
    ``dict(dict)`` because the generic mapping protocol is used.
    """
    book_id = str(book.get("id", ""))
    records = cached_view.records
    for index, (item, record) in enumerate(zip(raw_entries, records)):
        runtime_item = {
            key: value
            for key, value in item.items()
            if key not in ("data", "_runtime_data")
        }
        # 预计算向量键：快路径剥掉了 `data` 键，下游只能靠这里带下去，
        # 否则 `assign_vector_keys()` 会因读不到 `data.uid` 而算出空串（0.6.2）。
        if vector_keys is not None and index < len(vector_keys):
            runtime_item["_vector_key"] = vector_keys[index]
        if record.disabled:
            # An explicitly disabled entry must never be revived by a leftover
            # sticky window (ST checks `entry.disable` first).
            data = dict(record.data)
            data["disable"] = True
            data.pop("_worldinfo_sticky_forced", None)
        elif record.delay or record.cooldown or record.sticky:
            data = dict(record.data)
            saved = entries_state.get(f"{book_id}:{record.uid}")
            if isinstance(saved, dict):
                last_raw = saved.get("last_activated_message_count")
                if last_raw is None:
                    # 读侧兼容：旧 state 只有 last_activated。
                    last_raw = saved.get("last_activated", -1)
                last_message = _safe_int(last_raw, -1)
            else:
                last_message = -1

            if record.delay and message_count < record.delay:
                data["disable"] = True
            elif last_message >= 0:
                # 与 `apply_timed_effects()` 同口径：`-1` = 从未激活，不进窗口
                # 判断。否则超大 sticky（`9999999999`）会让从未激活的条目在
                # 第 1 轮就被强制常驻（P2-1）。
                elapsed = message_count - last_message
                if record.sticky and 0 < elapsed <= record.sticky:
                    data["constant"] = True
                    data["probability"] = 100
                    data["disable"] = False
                    data["_worldinfo_sticky_forced"] = True
                elif record.cooldown and 0 < elapsed <= record.sticky + record.cooldown:
                    data["disable"] = True
        else:
            # 共享只读：零拷贝。matcher / positions / render 全部只读。
            data = record.data
        runtime_item["_runtime_data"] = data
        book["entries"].append(runtime_item)


def run_activation(
    books: list[dict[str, Any]],
    buffer: str | list[str],
    settings: dict[str, Any],
    *,
    rng: Any = None,
    miss_report: dict[tuple[str, str], dict[str, Any]] | None = None,
    warnings: list[dict[str, Any]] | None = None,
    # 绑定人格的书 id 集合（由调用方从已合成分组范围的 books_meta 算出）。
    # 默认 None → ``source_rank`` 恒为 0 → 与加该参数前逐字一致。
    persona_bound_ids: set[str] | None = None,
    # ``{{user}}`` / ``{{char}}`` 宏：空串 = 不展开，与加参数前逐字一致。
    # 只影响关键词比较，**不改写入参的 ``books``**。
    macro_user: str = "",
    macro_char: str = "",
    # 向量召回结果：``(book_id, uid) -> similarity``。
    # 调用方（main.py 的 Hook）已按阈值过滤；``None`` = 不启用向量通道。
    vector_hits: Mapping[tuple[str, str], float] | None = None,
) -> dict[str, Any]:
    """Run one activation pass over ``books``.

    ``rng`` / ``miss_report`` / ``warnings`` exist for the match-test panel. The
    LLM hook keeps calling this without them, so the live path is byte-identical
    to before: ``rng=None`` still means "use the module-level generator",
    ``miss_report=None`` still means "collect no diagnostics" and
    ``warnings=None`` still means "report no non-blocking warnings".
    """
    def _bool_setting(key: str, default: bool) -> bool:
        """settings 里的布尔项：显式 ``None`` 视为「没给」，回落默认值。

        旧写法 ``bool(settings.get(key, default))`` 有个反向陷阱（0.4.6 P2-6）：
        ``{"match_whole_words": None}`` 里键存在，``.get()`` 返回 ``None`` 而不是
        默认值 ``True``，于是 ``bool(None)`` → ``False`` —— 默认开启的整体词匹配
        被静默关掉，``cat`` 会命中 ``concatenate``。settings.json 是用户可以手改的，
        ``null`` 比 ``false`` 更可能被当成「恢复默认」。"""
        value = settings.get(key, default)
        return default if value is None else bool(value)

    # 负数预算不是「无限制」而是配置写错（0.4.6 P2-6）：旧写法让
    # ``budget_chars < 0`` 的原值一路传下去，扫描器按「剩余预算为负」处理，
    # 结果是**一条都不截断**，与用户想要的「尽量少注入」正好相反。
    # ``0`` 仍然是合法的「无限制」，不能被误伤。
    raw_budget = _safe_int(settings.get("budget_chars"), 24000)
    budget_chars = 24000 if raw_budget < 0 else raw_budget

    # 负数 ``scan_depth`` 同理（0.4.7 审核 L-1）：它与 ``budget_chars`` 是对称的
    # 一类脏值，但之前只修了预算。负值会穿透到 ``_candidate_text()`` 被
    # ``max(0, ...)`` 钳成 0，**初始扫描整个被关掉** —— 表现为「世界书突然
    # 完全不生效」，而设置页面上还显示着用户填的 -5。``0`` 依旧合法（只扫本轮）。
    raw_depth = _safe_int(settings.get("scan_depth"), 3)
    scan_depth = 3 if raw_depth < 0 else raw_depth

    # 最少激活（0.5.3）：常规扫描命中不足时向更早历史补扫。
    #
    # M5 方案 B —— **不动** ``recursive`` 与 ``max_recursion_steps``：
    #   * ``recursive`` 原值照传，``max_passes`` 因此仍按用户配置封顶
    #     （``max_recursion_steps`` 继续负责给延迟层限轮数）；
    #   * 只把 ``allow_ordinary_recursion`` 置 False，让 ``advance_scan`` 跳过
    #     「普通递归」那一路，``delayUntilRecursion`` 延迟层照常释放。
    # 直接置 ``recursive=False`` 会让 safe 策略下 ``advance_scan`` 直接 stop，
    # 连带封死所有延迟条目 —— 那是 M5 当初要修掉的缺陷。
    min_activations = max(0, _safe_int(settings.get("min_activations"), 0))
    min_activations_depth_max = max(0, _safe_int(settings.get("min_activations_depth_max"), 0))
    allow_ordinary_recursion = min_activations == 0

    return scan_worldbooks(
        books,
        buffer,
        # settings 来自用户可手改的 settings.json，脏值（null / 字符串 /
        # Infinity）不能直接 int()：那会让整轮 Hook 抛 TypeError（R1-10）。
        scan_depth=scan_depth,
        recursive=_bool_setting("recursive", True),
        max_recursion_steps=_safe_int(settings.get("max_recursion_steps"), 5),
        prioritize_inclusion=_bool_setting("prioritize_inclusion", False),
        group_scoring=_bool_setting("group_scoring", False),
        budget_chars=budget_chars,
        default_case_sensitive=_bool_setting("case_sensitive_keys", False),
        default_whole_words=_bool_setting("match_whole_words", True),
        delay_scan_policy=str(settings.get("delay_scan_policy", "safe")),
        rng=rng,
        miss_report=miss_report,
        warnings=warnings,
        # 未知枚举一律回退 ``evenly``：storage 已归一化，这里再兵一道防止
        # 调用方（如匹配测试）直接构造 settings 字典绕过归一化。
        insertion_strategy=str(
            settings.get("insertion_strategy") or INSERTION_STRATEGY_EVENLY
        ),
        persona_bound_ids=persona_bound_ids,
        min_activations=min_activations,
        min_activations_depth_max=min_activations_depth_max,
        allow_ordinary_recursion=allow_ordinary_recursion,
        macro_user=macro_user,
        macro_char=macro_char,
        vector_hits=vector_hits,
    )
