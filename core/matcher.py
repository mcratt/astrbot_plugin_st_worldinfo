"""ST-style keyword, selective-logic, recursion and group matching.

This is a deliberately bounded Python implementation. It covers the core
World Info activation model while leaving prompt-position-only fields intact
for lossless export; see dev/docs/COMPATIBILITY.md for exact boundaries.
"""
from __future__ import annotations

import functools
import math
import random
import re
import threading
from collections.abc import Mapping
from typing import Any, Callable, Collection

from .parser import (
    assign_vector_keys,
    entry_disabled,
    expand_basic_macros,
    is_v2_book,
    normalize_entry,
    safe_float as _safe_float,
    safe_int as _safe_int,
    safe_nonneg_int as _safe_nonneg_int,
)

# ``delayUntilRecursion`` scheduling policy.
#
# ``safe`` keeps the bounded behaviour this project shipped with: releasing the
# next delayed level requires ordinary recursion to be enabled and the budget
# not to be overflowed.
#
# ``st_release`` reproduces the state-transition order of ST's
# ``checkWorldInfo()``: ordinary recursion first, then the next pending delayed
# level. The delayed-level branch deliberately ignores both ``recursive`` and
# the budget-overflow flag, matching
# ``nextScanState === NONE && availableRecursionDelayLevels.length``.
DELAY_SCAN_POLICY_SAFE = "safe"
DELAY_SCAN_POLICY_ST_RELEASE = "st_release"
DELAY_SCAN_POLICIES = (DELAY_SCAN_POLICY_SAFE, DELAY_SCAN_POLICY_ST_RELEASE)

# ``insertion_strategy``：多本世界书同时命中时的来源优先级（对应 ST 的
# ``world_info_character_strategy``）。
#
# * ``evenly``       —— 全部按 ``order`` 混排（默认，与 v0.5.0 行为逐字一致）
# * ``persona_first`` —— 绑定了当前人格的书优先
# * ``global_first``  —— 未绑定人格（全局）的书优先
#
# 常量定义在 ``matcher`` 而不是 ``storage``，是为了守住分层红线：
# ``matcher`` 不得 import ``storage``，需要共享时由 ``storage`` 反向导入。
INSERTION_STRATEGY_EVENLY = "evenly"
INSERTION_STRATEGY_PERSONA_FIRST = "persona_first"
INSERTION_STRATEGY_GLOBAL_FIRST = "global_first"
INSERTION_STRATEGIES = (
    INSERTION_STRATEGY_EVENLY,
    INSERTION_STRATEGY_PERSONA_FIRST,
    INSERTION_STRATEGY_GLOBAL_FIRST,
)

# ``min_activations`` 补扫的安全上限。
#
# 0 表示「用这个默认值」而不是「不限深度」：补扫的复杂度是
# O(depth × candidates)，真机上 3,000 条目 × 100 条历史就是 30 万次
# ``entry_matches()``，足以把 Hook 从百毫秒级拖到秒级。20 条历史已覆盖
# 绝大多数「上一轮话题没凑够条数」的场景。
DEFAULT_MIN_ACTIVATIONS_DEPTH_MAX = 20


def _build_sweep_depths(start_depth: int, depth_limit: int) -> list[int]:
    """生成 ``min_activations`` 补扫要逐步扩大的深度序列。

    ``<= DEFAULT_MIN_ACTIVATIONS_DEPTH_MAX`` 时逐深度精确探测；超过之后按 2 倍
    步进，把最坏复杂度从 O(D × N) 压到 O((20 + log D) × N)。

    ⚠️ **超过 20 是近似，不是精确**：步进会跳过区间（20 → 40 直接越过 21–39），
    若 ST 本该在深度 25 满足条数，本实现会等跳到 40 才满足，**可能多激活若干
    条目**。该行为在 ``_conf_schema.json`` 与设置页都已显式说明。

    之所以不二分查找：``selectiveLogic`` 的 ``NOT ALL`` / ``NOT ANY`` 在文本变长
    时可能从「通过」翻转为「不通过」，命中数对深度**不单调**，二分不成立。
    """
    if start_depth >= depth_limit:
        return []
    depths: list[int] = []
    cur = start_depth
    linear_cap = min(depth_limit, DEFAULT_MIN_ACTIVATIONS_DEPTH_MAX)
    while cur < linear_cap:
        cur += 1
        depths.append(cur)
    while cur < depth_limit:
        cur = min(depth_limit, max(cur + 1, cur * 2))
        depths.append(cur)
    return depths


def _book_source_rank(
    book_id: Any,
    strategy: str,
    persona_bound_ids: Collection[str] | None,
) -> int:
    """来源桶：0 = 优先，1 = 次之。

    ``evenly`` 或没有绑定人格的书时恒为 ``0``，于是排序键里的 ``source_rank``
    不改变任何顺序 —— 默认策略下与加这个字段之前逐字一致。
    """
    if strategy == INSERTION_STRATEGY_EVENLY or not persona_bound_ids:
        return 0
    is_persona = str(book_id) in persona_bound_ids
    if strategy == INSERTION_STRATEGY_PERSONA_FIRST:
        return 0 if is_persona else 1
    if strategy == INSERTION_STRATEGY_GLOBAL_FIRST:
        return 0 if not is_persona else 1
    return 0


def normalize_delay_scan_policy(value: Any) -> str:
    """Return a known policy name; anything unexpected falls back to ``safe``."""
    text = str(value or "").strip().lower()
    return text if text in DELAY_SCAN_POLICIES else DELAY_SCAN_POLICY_SAFE


# ---------------------------------------------------------------------------
# Miss-reason taxonomy for the match-test panel.
#
# These constants describe *why* an entry did not activate. They are only ever
# emitted through an optional sink, so the production path (``miss_sink=None``)
# behaves exactly as before. Recording must never change RNG call order, entry
# contents or which entries activate; see tests/test_match_test_parity.py.
#
# Book-level skips are deliberately *not* here: a disabled book never reaches
# the matcher at all, so per-entry reasons for it would be fabricated. Those are
# reported separately as ``skipped_books`` by the API layer.
MISS_DISABLED = "disabled"
MISS_EXCLUDE_RECURSION = "exclude_recursion"
MISS_DELAY_UNRELEASED = "delay_unreleased"
MISS_DELAY_INITIAL = "delay_initial"
MISS_KEYWORDS = "keywords"
MISS_SELECTIVE = "selective"
MISS_PROBABILITY = "probability"
MISS_GROUP = "group"
MISS_EMPTY_CONTENT = "empty_content"
MISS_BUDGET = "budget"
MISS_BUDGET_OVERFLOWED = "budget_overflowed"
# 正则写了但编译失败：回退为字面量后仍未命中，才归入这一类。
MISS_INVALID_REGEX = "invalid_regex"
MISS_REASONS = (
    MISS_DISABLED,
    MISS_EXCLUDE_RECURSION,
    MISS_DELAY_UNRELEASED,
    MISS_DELAY_INITIAL,
    MISS_KEYWORDS,
    MISS_SELECTIVE,
    MISS_PROBABILITY,
    MISS_GROUP,
    MISS_EMPTY_CONTENT,
    MISS_BUDGET,
    MISS_BUDGET_OVERFLOWED,
    MISS_INVALID_REGEX,
)

# ``miss_sink(reason, score, hit_keys)``. Reporting is observational only.
MissSink = Callable[[str, int, list[str]], None]

# ``on_invalid(keyword, error)``. Called when a key looks like a regex but does
# not compile. The production hook passes ``None``, so it costs nothing there.
InvalidRegexSink = Callable[[str, str], None]

# 与 SillyTavern ``parseRegexFromString()`` 完全一致的识别串：
# ``/^\/([\w\W]+?)\/([gimsuy]*)$/``。pattern 里允许出现未转义的 ``/``，
# 所以 ``/a/b/i`` 是正则 (pattern=``a/b``)，而 ``/abc/def`` 的 ``def`` 不是
# 合法 flags，整串因此不是正则，回退为字面量——两边界都与 ST 对齐。
_DELIMITED_REGEX = re.compile(r"^/([\w\W]+?)/([gimsuy]*)$")

# 零正则整词判定的字符集。JavaScript 的 ``\w`` 只覆盖 ASCII 字母、数字与下划线，
# 而 Python 的 ``\w`` 连 CJK 也匹配 —— 直接用会比对 ST 更严，中文世界书里
# ``"雪原"`` 就匹配不上 ``"我在雪原城"``。这里显式列举 ASCII 集合还原 ST 口径。
_ASCII_WORD_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_"
)


MAX_REGEX_PATTERN_LEN = 2000
"""单个正则关键词的长度上限。

标准库 ``re.search`` 在同步 Hook 里没有超时机制，病态模式（嵌套量词）
可以把事件循环卡死。设一个长度上限只能拦住「用超长模式做畸形输入」
这一类，**不能**防住根本的回溯爆炸 —— 那需要换引擎或移进子进程，
已在文档里声明为已知边界。
"""

# ---------------------------------------------------------------------------
# 正则编译缓存容量（可配置，支持热更新）
# ---------------------------------------------------------------------------
REGEX_CACHE_MIN = 512
REGEX_CACHE_MAX = 65536       # 32768 × 2：内存宽裕的机器可以再翻一倍
REGEX_CACHE_DEFAULT = 8192
"""默认容量。

标准库的 ``re._MAXCACHE`` 只有 512，而一本大世界书动辄上万个关键词：
每轮 LLM 请求都会把缓存整个冲掉，退化成逐个重新编译。

容量是按「去重后的不同 pattern 数」衡量的。实测 38 本中文世界书共
5,254 个去重 pattern，默认 4096 时会抖动（同一 pattern 被反复逐出再
重编译），扫描耗时 3,110 ms；提到 8192 后降到 1,632 ms（**-48%**）。

内存代价：每个编译后的 pattern 实测约 **2 KB**。
    8192  → 约 16 MB
    65536 → 约 131 MB

纯性能项，**不影响任何匹配结果** —— 缓存只决定「编译几次」。
"""


# ---------------------------------------------------------------------------
# 可选增强引擎：``regex``
# ---------------------------------------------------------------------------
# 酒馆用 JavaScript 正则，V8 允许**变长** look-behind：
#
#     (?<!Deep\s+Space\s+)Citadel      ← \s+ 长度不定
#     (?<!(?:分子|灵能|生体灵能|相位))裂解炮  ← 2~4 字不等长
#
# 标准库 ``re`` 硬性要求 look-behind 固定宽度，这类关键词直接 ``re.error``，
# 降级成字面量匹配后基本永不命中（中文对话里不会出现 ``/.../i`` 字面量）。
# 实测 ``Stellaris_System_V3.5_Information_Age`` 一书 5345 个斜杠关键词里有
# **52 条（0.97%）** 是这样死掉的，而同一份世界书在酒馆里能正常触发。
#
# ``regex`` 模块（第三方，``re`` 的超集）支持变长 look-behind。它随 AstrBot 的
# ``tiktoken`` 传递依赖一起装进运行环境（实测 2026.9.29 可用），但**不在
# AstrBot 的直接依赖里**，所以只能做可选增强：
#
#   * 只在 ``re`` **编译失败**时重试，能编译的 pattern 行为完全不变；
#   * 没装 ``regex`` 时退回原有行为（报错 + 字面量降级），不抛异常。
#
# ## 为什么是「``re`` 优先」而不是「``regex`` 优先」（0.4.6 实测，别再翻转）
#
# 曾试过把 ``regex`` 提为主引擎，实测结果是**净亏**，已回退：
#
# 1. **正确性增量为 0**。「``re`` 优先 + ``regex`` 兜底」已经 100% 救回全部
#    变长 look-behind（实测 39 本书 / 5254 条 pattern，激活数 45 / 45，与纯
#    ``re`` 的 34 相比恰好补回那 11 条），换成 ``regex`` 优先不会多命中一条。
# 2. **``regex`` 有固定开销，短文本更慢**。同机交错采样 5254 条 pattern：
#        文本 20 字   → re 1.07ms  regex 1.58ms  （regex 慢 1.48×）
#        文本 50 字   → re 2.15ms  regex 2.28ms  （基本持平）
#        文本 200 字  → re 9.32ms  regex 5.03ms  （regex 快 1.85×）
#        文本 1308 字 → re 59.6ms  regex 22.7ms  （regex 快 2.63×）
#    交叉点在 50~200 字之间，日常短对话落在「regex 更慢」那一侧。
# 3. **冷启动确定变差近一倍**。``regex.compile`` 比 ``re.compile`` 慢约 2.2×
#    （5254 条：re 1058ms / regex 2224ms）。``re`` 优先时只有失败的 52 条走
#    ``regex``；``regex`` 优先则 5254 条全走，实测首轮扫描 1851ms → 3481ms
#    （+88%，两个 Python 环境一致）。冷启动发生在进程启动后第一轮请求以及
#    改 ``regex_cache_size`` 之后，用户会明显感到卡顿。
#
#   注：匹配**不是**按单条消息分别搜的 —— :func:`_candidate_text` 会把最近
#   ``scan_depth`` 条消息 ``"\n".join()`` 拼成一整段。长 RP 对话（3 条常达
#   500~1500 字）确实落进 ``regex`` 占优区，但短闲聊落在劣势区，且第 1、2 条
#   理由与文本长度无关，所以结论不变。
#
# ## flags 的跨引擎陷阱（务必读）
#
# 两个模块的 flag **位值表不同**：
#
#     IGNORECASE / MULTILINE / DOTALL / VERBOSE / UNICODE / LOCALE / TEMPLATE
#         → 两边位值一致（2 / 8 / 16 / 64 / 32 / 4 / 1）
#     ASCII  → ``re.ASCII == 256``，而 ``regex.ASCII == 128``
#
# 而 ``regex`` 把 256 分配给了 **``regex.V1``（版本 1 模式）**。于是把
# ``re.ASCII`` 原样传给 ``regex.compile`` 不会报错，只会**静默丢掉 ASCII 语义**：
#
#     re.compile(r"\w+", re.ASCII)     .findall("中文abc")  → ['abc']
#     regex.compile(r"\w+", re.ASCII)  .findall("中文abc")  → ['中文abc']   ← 语义变了
#
# 两个库对「不认识的位」都是静默忽略，所以这类错误查起来极难。
# 0.4.5 及之前的兜底路径就是直接透传 ``flags`` 的 —— 运气好没人用 ``ASCII``
# 才没暴露。
#
# **本模块的契约**：``_compile_cached_regex(pattern, flags)`` 的 ``flags``
# **永远用标准库 ``re`` 的常量表达**（canonical）。真正喂给引擎之前，一律经
# :func:`_translate_flags` 按目标引擎的位值表重新拼装。这样：
#
#   * 调用方（含现有测试）继续传 ``re.IGNORECASE`` 之类，零改动；
#   * ``ASCII`` 这种位值不一致的 flag 也能被正确翻译，而不是静默丢失；
#   * 绝不出现「把 A 引擎的整数直接塞给 B 引擎」。
REGEX_ENGINE_RE = "re"
REGEX_ENGINE_REGEX = "regex"

# 需要跨引擎翻译的 flag 名（按 `re` 侧名字索引，两个模块同名）。
# UNICODE / LOCALE 位值两边恰好一致，放进表里是为了「显式覆盖」而不是靠巧合。
_TRANSLATABLE_FLAGS: tuple[str, ...] = (
    "IGNORECASE",
    "MULTILINE",
    "DOTALL",
    "VERBOSE",
    "UNICODE",
    "ASCII",
    "LOCALE",
)

_REGEX_FALLBACK_ENGINE: Any = None
"""惰性探测到的 ``regex`` 模块；``None`` 表示当前环境不可用。"""
_REGEX_FALLBACK_PROBED = False
_REGEX_FALLBACK_RESCUED = 0
"""被兜底引擎救回的 pattern 数（去重后的，仅统计缓存 miss）。"""


def _translate_flags(engine: Any, flags: int) -> int:
    """把 canonical（``re`` 口味）的 ``flags`` 翻译成目标引擎自己的位值。

    ``engine is re`` 时直接原样返回（绝大多数降级场景走这条）。

    翻译按**语义名**逐个比对：先看 canonical 里该位是否被置上，再看目标引擎
    是否有同名常量，有就置它自己的位。表里未列的位原样保留 —— 目标引擎会
    静默忽略，但吞掉它们只会让排查更难。

    为什么不能直接透传：见模块上方「flags 的跨引擎陷阱」，
    ``re.ASCII``(256) 在 ``regex`` 里是 ``V1``(256)，透传 = 静默丢语义。
    """
    if engine is re:
        return flags
    translated = 0
    remaining = flags
    for name in _TRANSLATABLE_FLAGS:
        re_bit = getattr(re, name, None)
        if re_bit is None or not (flags & int(re_bit)):
            continue
        engine_bit = getattr(engine, name, None)
        if engine_bit is not None:
            translated |= int(engine_bit)
        remaining &= ~int(re_bit)
    return translated | remaining


def _compile_error_types(engine: Any) -> tuple[type[BaseException], ...]:
    """目标引擎抛出的「正则语法错误」类型元组。

    必须同时包含 ``re.error`` 与 ``regex.error``：**两者没有继承关系**
    （实测 ``isinstance(regex_error, re.error) is False``）。

    为什么只在**主引擎**上用它、而不是 ``except re.error``：主引擎恒为
    ``re``，所以当前返回的总是 ``(re.error,)``。保留这层间接是为了不改动
    “主引擎”这个概念的边界 —— 若将来有人重排优先级，``except re.error`` 会
    静默漏捕新主引擎的错误类型，让编译错误冒到 Hook；这里会自动跟上。
    测试 ``test_engine_priority_is_re_first`` 把当前优先级钉住，
    真要翻转时会先被它拦住。
    """
    types_: list[type[BaseException]] = [re.error]
    err = getattr(engine, "error", None)
    if isinstance(err, type) and issubclass(err, BaseException) and err not in types_:
        types_.append(err)
    return tuple(types_)


# 保护「探测 engines」与「重建编译缓存」两段全局状态。
#
# 为什么需要锁：Hook 在主线程同步执行，而匹配测试走
# ``asyncio.to_thread()`` 在工作线程跑同一个 ``scan_worldbooks()``。
# ``import regex`` 会释放 GIL，如果此时在**置位 PROBED 之后、拿到引擎之前**
# 就让另一个线程通过 ``if not _REGEX_FALLBACK_PROBED`` 检查，那个线程会拿到
# 还没赋值的 ``None``，并且它那次编译失败会**永久留在 lru_cache 里** ——
# 后续所有同 pattern 的编译都拿到假性失败（P1-1）。
#
# ``configure_regex_cache()`` 重建缓存时也必须持同一把锁：它要把
# ``_compile_cached_regex`` 和 ``_REGEX_FALLBACK_RESCUED`` 一起换掉，
# 否则另一个线程可能在旧缓存上累加计数、而新缓存的 misses 从 0 开始，
# 于是出现 ``rescued > misses`` 这种自相矛盾的诊断数据（P2-1）。
_REGEX_ENGINE_LOCK = threading.Lock()


def _get_regex_fallback_engine() -> Any:
    """惰性探测 ``regex`` 模块，一次进程只探一回。

    返回 ``None`` 表示不可用。双检锁：快路径只读一个 bool（无需加锁），
    慢路径持锁完成 import 并**在引擎已经赋值之后**才置位 ``PROBED``，
    让并发线程要么直接看到可用引擎，要么安全地重试一次 import
    （失败的 import 很便宜，Python 会缓存 ``ModuleNotFoundError``）。

    函数名保留 ``fallback`` 是因为它确实是**兜底**引擎（``re`` 失败才用）。
    """
    global _REGEX_FALLBACK_ENGINE, _REGEX_FALLBACK_PROBED
    if _REGEX_FALLBACK_PROBED:
        return _REGEX_FALLBACK_ENGINE
    with _REGEX_ENGINE_LOCK:
        if not _REGEX_FALLBACK_PROBED:
            try:
                import regex as _engine  # type: ignore[import-not-found]
            except Exception:
                _REGEX_FALLBACK_ENGINE = None
            else:
                _REGEX_FALLBACK_ENGINE = _engine
            # 顺序很重要：只有引擎已经落地，其他线程才能看到 PROBED。
            _REGEX_FALLBACK_PROBED = True
    return _REGEX_FALLBACK_ENGINE


def _get_primary_engines() -> tuple[Any, Any]:
    """返回 ``(主引擎, 次引擎)``，次引擎可为 ``None``。

    ``(re, regex)`` / ``(re, None)`` —— 标准库优先，``regex`` 只接失败项。
    为什么不反过来：见模块上方「为什么是``re`` 优先」三条实测理由。
    两个模块都导出了 ``compile`` 与 ``error``，所以调用方可以完全同构地使用。
    """
    return re, _get_regex_fallback_engine()


def _engine_name(engine: Any) -> str:
    return REGEX_ENGINE_REGEX if engine is not None and engine is not re else REGEX_ENGINE_RE


def _compile_regex_impl(pattern: str, flags: int) -> tuple[Any, str | None]:
    """实际编译逻辑（被缓存装饰器包装）。返回 ``(compiled, error)``。

    ``flags`` 是 **canonical（``re`` 口味）**的整数；真正喂引擎前一律经
    :func:`_translate_flags` 翻译，绝不跨引擎直接透传（见模块上方警示）。

    顺序：``re`` → 失败后 ``regex``（若可用）→ 报错。
    ``regex`` 是 ``re`` 的超集，所以能编译成功的 pattern 一条都不会进兜底，
    语义与性能与 0.4.5 之前完全一致；只有 ``re`` 做不到的变长 look-behind 才走它。
    """
    global _REGEX_FALLBACK_RESCUED
    if len(pattern) > MAX_REGEX_PATTERN_LEN:
        return None, f"正则长度超过 {MAX_REGEX_PATTERN_LEN} 字符上限"

    primary, secondary = _get_primary_engines()
    try:
        return primary.compile(pattern, _translate_flags(primary, flags)), None
    except _compile_error_types(primary) as exc:
        primary_error = str(exc)
    except Exception as exc:  # 极深嵌套可能抛 RecursionError，Engine 也可能抛 MemoryError
        primary_error = f"{type(exc).__name__}: {exc}"

    if secondary is not None:
        try:
            compiled = secondary.compile(pattern, _translate_flags(secondary, flags))
        except Exception:
            pass
        else:
            # 计数在 lru_cache 的锁外执行，必须自己加锁：两个线程同时救回
            # 同一批 pattern 时 ``+=`` 会丢更新（P2-1）。
            with _REGEX_ENGINE_LOCK:
                _REGEX_FALLBACK_RESCUED += 1
            return compiled, None
        return None, f"{primary_error}（已用 {_engine_name(secondary)} 引擎重试仍失败）"

    # 走到这里说明**只有 ``re`` 可用**，``regex`` 没装。此时只有「变长
    # look-behind」这一种失败才值得提 ``regex`` 模块 —— 普通语法错误（括号
    # 未闭合 / 非法组名 / 裸量词）提它只会让用户以为装个模块就能修好，
    # 实际是关键词本身写错了。
    if _is_variable_lookbehind_error(primary_error):
        return None, (
            f"{primary_error}"
            "；该语法需要变长 look-behind（酒馆的 JavaScript 支持，Python 标准库 re 不支持），"
            "安装 \"regex\" 模块后可自动支持"
        )
    return None, primary_error


def _is_variable_lookbehind_error(error: str) -> bool:
    """``re`` 的报错是否属于「look-behind 需要固定宽度」。

    ``re`` 的原文是 ``look-behind requires fixed-width pattern``。这里同时接受
    Python 早期版本的 ``look-behind requires fixed-width pattern`` 变体，
    并只在确实提到 look-behind 时才判定，避免把普通语法错误也归进来。
    """
    lowered = error.lower()
    return "look-behind" in lowered or "lookbehind" in lowered


def regex_engine_info() -> dict[str, Any]:
    """当前正则引擎状态，供 ``fields`` / 诊断接口展示。

    ``primary`` 恒为 ``re``（标准库优先，见模块上方实测理由），``fallback``
    是救改变长 look-behind 的 ``regex``（未安装时为 ``None``）。

    保留 ``primary`` / ``fallback`` / ``fallback_available`` /
    ``fallback_version`` / ``rescued`` 这几个既有键，诊断脚本与前端不受影响；
    新增 ``primary_version`` / ``regex_available`` / ``regex_version`` /
    ``flags_contract`` 便于排查。
    """
    engine = _get_regex_fallback_engine()
    primary, secondary = _get_primary_engines()
    return {
        "primary": _engine_name(primary),
        "fallback": _engine_name(secondary) if secondary is not None else None,
        "fallback_available": secondary is not None,
        "fallback_version": (
            getattr(secondary, "__version__", None) if secondary is not None else None
        ),
        "primary_version": getattr(primary, "__version__", None),
        "regex_available": engine is not None,
        "regex_version": getattr(engine, "__version__", None) if engine is not None else None,
        "rescued": _REGEX_FALLBACK_RESCUED,
        # 显式声明 flags 契约，排查「ASCII 语义丢失」时一眼能看到：
        # 调用方传的永远是 re 常量，喂引擎前逐引擎翻译。
        "flags_contract": "canonical-re",
    }


def _clamp_regex_cache_size(value: Any) -> int:
    """把配置值夹到 ``[REGEX_CACHE_MIN, REGEX_CACHE_MAX]``。

    脏值（``None`` / 字符串 / 布尔 / 负数 / 非有限浮点）一律回退默认值，
    与 ``storage._normalize_settings()`` 同口径：越下界回退默认而不是夹到
    下界，避免「手误输入 -1 变成 512」这种静默降级。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return REGEX_CACHE_DEFAULT
    if isinstance(value, float) and not math.isfinite(value):
        return REGEX_CACHE_DEFAULT
    parsed = int(value)
    if parsed < REGEX_CACHE_MIN:
        return REGEX_CACHE_DEFAULT
    return min(parsed, REGEX_CACHE_MAX)


def _make_compiled_regex(maxsize: int):
    return functools.lru_cache(maxsize=maxsize)(_compile_regex_impl)


# 模块级名字在调用点是运行时查找的（`_matches_one()` 里直接调
# `_compile_cached_regex(...)`），所以重新赋值即可热更新，无需重启。
_compile_cached_regex = _make_compiled_regex(REGEX_CACHE_DEFAULT)
_REGEX_CACHE_CURRENT = REGEX_CACHE_DEFAULT


def configure_regex_cache(maxsize: Any) -> int:
    """调整正则编译缓存容量，返回实际生效的值。

    ``functools.lru_cache`` 的 ``maxsize`` 创建后不可改，所以只能重新装饰：
    旧缓存随旧闭包一起被回收，新容量立即生效。已编译的 pattern 会丢失，
    但下一轮扫描会重新建立（实测 5,254 个 pattern 全部重编译约 1.5 s，
    只发生在改配置的那一次）。

    只应在设置保存路径调用，不要在每轮 Hook 里调。
    """
    global _compile_cached_regex, _REGEX_CACHE_CURRENT, _REGEX_FALLBACK_RESCUED
    size = _clamp_regex_cache_size(maxsize)
    # 同值直接返回也放进锁里：另一个线程可能正在重建，返回旧值会让调用方
    # 以为「没变」而实际上缓存已经被换掉了。
    with _REGEX_ENGINE_LOCK:
        if size == _REGEX_CACHE_CURRENT and _compile_cached_regex is not None:
            return size
        _compile_cached_regex = _make_compiled_regex(size)
        _REGEX_CACHE_CURRENT = size
        # 旧缓存的 hits/misses 随旧闭包一起消失，救回计数必须同步归零，
        # 否则新缓存会报出 ``rescued > misses`` 这种不可能的诊断数据（P2-1）。
        _REGEX_FALLBACK_RESCUED = 0
        return size


def regex_cache_info() -> dict[str, Any]:
    """当前缓存状态，供 ``fields`` / 诊断接口展示。"""
    info = _compile_cached_regex.cache_info()
    return {
        "maxsize": info.maxsize,
        "size": info.currsize,
        "hits": info.hits,
        "misses": info.misses,
        "min": REGEX_CACHE_MIN,
        "max": REGEX_CACHE_MAX,
        "default": REGEX_CACHE_DEFAULT,
        "engine": regex_engine_info(),
    }


def _has_regex_close(text: str, start: int) -> bool:
    """``start`` 之后同一行里是否存在一个可以合法收尾的 ``/``。

    用来判断开头的 ``/`` 到底是不是正则的起始。判据必须与收尾分支完全一致，
    否则 ``/help, /reset`` 这种普通斜杠命令会被当成正则开头，整个字符串
    再也切不开（P2-8）。
    """
    index = start
    length = len(text)
    escaped = False
    # JS / ST 正则允许在字符类 ``[...]`` 里写未转义的 ``/``（如 ``/[a/,]/i``）。
    # 不跟踪字符类时，类内那个 ``/`` 会被误判为正则收尾，随后的逗号把正则
    # 劈成两段无效字面量（P2-2）。
    in_char_class = False
    while index < length:
        char = text[index]
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "\n":
            # 正则不跳行：开头的 ``/`` 不能靠下一行的斜杠收尾。
            return False
        elif char == "[" and not in_char_class:
            in_char_class = True
        elif char == "]" and in_char_class:
            in_char_class = False
        elif char == "/" and not in_char_class:
            rest = text[index + 1 :]
            flags_end = 0
            while flags_end < len(rest) and rest[flags_end] in "gimsuy":
                flags_end += 1
            tail = rest[flags_end:].lstrip(" \t")
            if not tail or tail[0] in ",\n":
                return True
        index += 1
    return False


def _split_key_string(text: str) -> list[str]:
    """Split a comma/newline separated key string without breaking regex keys.

    ST allows commas inside ``/.../`` regex keys, so a naive
    ``str.split(',')`` corrupts patterns such as ``/a{1,3}b/i``.

    入口先把 CRLF / CR 归一化成 LF：Windows 换行会让 `\r` 参与正则收尾
    判定，`/a,b/i\r\n/c/i` 因此被当成一整条而不切分（P2-10）。
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    parts: list[str] = []
    buffer: list[str] = []
    in_regex = False
    # 与 ``_has_regex_close()`` 同口径：字符类 ``[...]`` 内的 ``/`` 不是收尾（P2-2）。
    in_char_class = False
    escaped = False
    length = len(text)
    index = 0
    while index < length:
        char = text[index]
        if escaped:
            buffer.append(char)
            escaped = False
            index += 1
            continue
        if char == "\\" and in_regex:
            # 反斜杠只在正则里是转义符。裸字符串里的 ``\,`` 是用户手写的
            # 逗号转义习惯，当成普通字符；否则整行不会被切开（P2-8）。
            buffer.append(char)
            escaped = True
            index += 1
            continue
        if in_regex and char == "[" and not in_char_class:
            in_char_class = True
            buffer.append(char)
            index += 1
            continue
        if in_regex and char == "]" and in_char_class:
            in_char_class = False
            buffer.append(char)
            index += 1
            continue
        if char == "/":
            if not in_regex:
                # 只有「前面还没有内容」且「同行后面确实有合法收尾」才进入正则。
                # 否则 ``/help, /reset`` 这种普通斜杠命令会被当成正则开头，
                # 整个字符串再也切不开（P2-8）。
                if not "".join(buffer).strip() and _has_regex_close(text, index + 1):
                    in_regex = True
                    in_char_class = False
            elif not in_char_class:
                # 只有当这个 "/" 之后直到分隔符/串尾都是合法 flags 时，它才是
                # 正则的收尾；否则它属于 pattern 内部。否则
                # "/foo/bar,baz/i" 会在中间的 "/" 处提前闭合，被逗号切成两段。
                rest = text[index + 1 :]
                flags_end = 0
                while flags_end < len(rest) and rest[flags_end] in "gimsuy":
                    flags_end += 1
                # 跳过水平空白再判断：用户习惯写成 "/a,b/i , /c,d/m"，
                # 不收尾的话整行会被吞成一个无效关键词。
                tail = rest[flags_end:].lstrip(" \t")
                if not tail or tail[0] in ",\n":
                    in_regex = False
            buffer.append(char)
            index += 1
            continue
        if char in ",\n" and not in_regex:
            parts.append("".join(buffer))
            buffer = []
            index += 1
            continue
        buffer.append(char)
        index += 1
    if buffer:
        parts.append("".join(buffer))
    return [part.strip() for part in parts if part.strip()]


def normalize_recursion_delay(value: Any) -> int:
    """Return a ST recursion delay level (``True`` means level 1).

    ``True``/``False`` 是 ST 的布尔开关写法，必须先单独处理；其余交给
    :func:`safe_nonneg_int`，否则 ``"delayUntilRecursion": Infinity`` 会在
    ``int()`` 处抛 ``OverflowError``（F-2）。
    """
    if value is True:
        return 1
    if value is False or value is None or value == "":
        return 0
    return _safe_nonneg_int(value)


def as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        # 必须先剔掉 None：``str(None)`` 会得到字面量 "None"，于是关键词列表里
        # 真的会出现一个叫 None 的词，消息里提到 None 就误触发（P2-7）。
        return [
            str(item).strip()
            for item in value
            if item is not None and str(item).strip()
        ]
    text = str(value).strip()
    return _split_key_string(text) if text else []


def _regex_flags(flags_text: str) -> int:
    """把 ``/pattern/ims`` 的后缀翻译成 **canonical（``re`` 口味）** 的 flags。

    ⚠️ 这里**必须**用 ``re`` 的常量：整个模块的 ``flags`` 参数契约就是
    「canonical = ``re`` 常量」，真正的引擎翻译发生在
    :func:`_compile_regex_impl` 里的 :func:`_translate_flags`。
    如果这里改成按某个引擎取常量，就等于把翻译做了两遍，必错。
    """
    flags = 0
    if "i" in flags_text:
        flags |= re.IGNORECASE
    if "m" in flags_text:
        flags |= re.MULTILINE
    if "s" in flags_text:
        flags |= re.DOTALL
    # JavaScript g/u/y/d flags do not change Python search semantics.
    return flags


def _parse_delimited_regex(keyword: str) -> tuple[str, str] | None:
    """Return ``(pattern, flags)`` for a strict ``/pattern/flags`` key."""
    match = _DELIMITED_REGEX.fullmatch(keyword)
    if match is None:
        return None
    return match.group(1), match.group(2)


def _matches_literal(
    keyword: str,
    text: str,
    case_sensitive: bool,
    whole_words: bool,
    *,
    text_folded: str | None = None,
) -> bool:
    """Plain-text matching used both normally and as the regex fallback.

    ST 在正则编译失败后继续走普通文本匹配，所以这里必须与普通关键词走同一条
    路径，包括大小写与整词设置。

    ``text_folded`` lets the caller pass an already ``casefold()``-ed text so a
    single scan does not re-fold the same (often tens of KB) string once per
    keyword.
    """
    if not case_sensitive:
        keyword_cmp = keyword.casefold()
        text_cmp = text_folded if text_folded is not None else text.casefold()
    else:
        keyword_cmp, text_cmp = keyword, text

    if not whole_words:
        return keyword_cmp in text_cmp
    # ST applies word boundaries to single tokens only; keys that
    # contain whitespace degrade to plain substring matching.
    if len(keyword_cmp.split()) > 1:
        return keyword_cmp in text_cmp
    return _contains_ascii_word(text_cmp, keyword_cmp)


def _contains_ascii_word(text: str, keyword: str) -> bool:
    """Zero-regex equivalent of ``(?<![\\w])keyword(?![\\w])`` (ASCII ``\\w``).

    大世界书的上万个关键词每个都要拼一条正则并 ``re.search``，会打穿标准库
    的正则缓存。这里改成纯 ``str.find`` 扫描：每次命中后从 ``idx + 1`` 继续，
    因此 ``"foo_foo"`` 这种「前一个不满足边界、后一个满足」的重叠场景也能
    正确判定，与正则引擎结果一致。
    """
    length = len(keyword)
    if not length:
        return False
    total = len(text)
    start = 0
    while True:
        index = text.find(keyword, start)
        if index < 0:
            return False
        left_ok = index == 0 or text[index - 1] not in _ASCII_WORD_CHARS
        if left_ok:
            right = index + length
            if right == total or text[right] not in _ASCII_WORD_CHARS:
                return True
        start = index + 1


def _matches_one(
    keyword: str,
    text: str,
    case_sensitive: bool,
    whole_words: bool,
    force_regex: bool = False,
    on_invalid: InvalidRegexSink | None = None,
    *,
    text_folded: str | None = None,
) -> bool:
    keyword = keyword.strip()
    if not keyword:
        return False

    parsed = _parse_delimited_regex(keyword)
    if parsed is not None:
        pattern, flags_text = parsed
        compiled, error = _compile_cached_regex(pattern, _regex_flags(flags_text))
        if compiled is not None:
            return compiled.search(text) is not None
        # 编译失败回退为完整原串的字面量匹配，与 ST 一致；不再静默返回 False。
        if on_invalid is not None:
            on_invalid(keyword, error or "")
        return _matches_literal(keyword, text, case_sensitive, whole_words, text_folded=text_folded)

    if force_regex:
        # flags 一律用 ``re`` 常量表达（canonical），引擎翻译在
        # ``_compile_regex_impl`` 里做。别在这里按某个具体引擎取常量。
        compiled, error = _compile_cached_regex(keyword, 0 if case_sensitive else re.IGNORECASE)
        if compiled is not None:
            return compiled.search(text) is not None
        if on_invalid is not None:
            on_invalid(keyword, error or "")
        return _matches_literal(keyword, text, case_sensitive, whole_words, text_folded=text_folded)

    return _matches_literal(keyword, text, case_sensitive, whole_words, text_folded=text_folded)


def match_keys(
    keys: Any,
    text: str,
    case_sensitive: bool = False,
    whole_words: bool = False,
    force_regex: bool = False,
    on_invalid: InvalidRegexSink | None = None,
    *,
    text_folded: str | None = None,
    macro_user: str = "",
    macro_char: str = "",
) -> list[str]:
    """返回命中的关键词列表（原样，不做任何改写）。

    ``macro_user`` / ``macro_char`` 非空时，含 ``{{user}}`` / ``{{char}}`` 的键
    会先展开再匹配。**命中后返回的仍是原始键**（``raw_key``）：面板要展示用户
    写的那一串，展开后的值只在内部用于比较。

    正则键必须 ``escape_for_regex=True``，否则昵称里的 ``( ) . * + ?`` 会让
    正则编译失败或语义跑偏。形态判定复用 ``_parse_delimited_regex``，与
    ``_matches_one`` 内部完全同口径。

    ⚠️ **字面量键展开后必须直接走 ``_matches_literal``，不能再经
    ``_parse_delimited_regex``**（安全取舍，有意偏离 ST 语义）。

    为什么：``macro_user`` 在生产 Hook 里来自**不可信的群聊发言人昵称**。旧写法
    在 ``key`` 仍是 ``"{{user}}"`` 原文时判形态（原文不含 ``/``，故
    ``is_regex=False``、不转义），展开成 ``"/.+/i"`` 后交给 ``_matches_one()``，
    而它在内部**再解析一次** —— 昵称于是被当成正则执行。攻击者把昵称设成
    ``/(a+)+$/`` 就能在**同步**的 Hook 里触发灾难性回溯（ReDoS），卡死整个事件
    循环。

    ST 自身是「展开后再解析」，所以本函数对该输入的判定比 ST 更严格。这是
    刻意的：昵称不可信，而 ReDoS 的代价是全进程阻塞。原作者若日后「对齐 ST」
    把这层去掉，请先读完这段。
    """
    expand = bool(macro_user or macro_char)
    hits: list[str] = []
    for raw_key in as_list(keys):
        key = raw_key
        literal_only = False
        if expand and "{{" in key:
            is_regex = force_regex or (_parse_delimited_regex(key.strip()) is not None)
            key = expand_basic_macros(
                key,
                user_name=macro_user,
                char_name=macro_char,
                escape_for_regex=is_regex,
            )
            # 原本是字面量的键，展开结果也只能按字面量比较。
            literal_only = not is_regex
        if literal_only:
            stripped = key.strip()
            if not stripped:
                # 展开后为空（例如键就是 `"{{user}}"` 而昵称为空）直接跳过：
                # 交给 `_matches_one()` 虽然也会 return False，但那条路径会先
                # 判形态，属于我们要避免的二次解析。
                continue
            matched = _matches_literal(
                stripped, text, case_sensitive, whole_words, text_folded=text_folded
            )
        else:
            matched = _matches_one(
                key, text, case_sensitive, whole_words, force_regex, on_invalid,
                text_folded=text_folded,
            )
        if matched:
            hits.append(raw_key)
    return hits


def _probability_passes(entry: dict[str, Any], rng: random.Random | None = None) -> bool:
    """ST probability roll; sticky entries never re-roll."""
    if entry.get("_worldinfo_sticky_forced"):
        return True
    # ``False`` / ``-inf`` 这类非数值不能被折成 0：那会把条目静默变成
    # “永远不触发”，而它本来只是配置写坏了（R2-13）。
    probability = max(0.0, min(100.0, _safe_float(entry.get("probability", 100), 100.0)))
    if not bool(entry.get("useProbability", True)) or probability >= 100:
        return True
    randomizer = rng or random
    return randomizer.random() * 100 < probability


def entry_matches(
    entry_raw: dict[str, Any],
    text: str,
    recursion: bool = False,
    rng: random.Random | None = None,
    default_case_sensitive: bool = False,
    default_whole_words: bool = True,
    *,
    recursion_level: int | None = None,
    current_recursion_delay_level: int | None = None,
    check_probability: bool = True,
    pre_normalized: bool = False,
    miss_sink: MissSink | None = None,
    invalid_regex_sink: InvalidRegexSink | None = None,
    text_folded: str | None = None,
    macro_user: str = "",
    macro_char: str = "",
    vector_similarity: float | None = None,
) -> tuple[bool, int, list[str]]:
    """Return ``(matched, score, hit_keys)`` for one entry against ``text``.

    ``recursion`` is kept for backward compatibility. Prefer
    ``recursion_level`` (0 = initial sweep, >= 1 = recursive sweep) so that
    numeric ``delayUntilRecursion`` levels can be honored.

    ``check_probability=False`` lets callers defer the probability roll until
    after inclusion groups have been resolved, matching ST's order.

    ``pre_normalized=True`` means the caller already holds a private, fully
    normalised entry (e.g. ``_runtime_data``) so the extra deep copy inside
    :func:`normalize_entry` can be skipped. The default keeps the historical
    behaviour for direct callers.

    ``miss_sink`` is an optional observational hook used by the match-test
    panel. It is invoked at each early return with the reason, score and hit
    keys. Passing it never changes the return value, the RNG call order or the
    entry contents.

    ``invalid_regex_sink`` receives ``(keyword, error)`` for every key that
    looked like a regex but did not compile. The key still falls back to
    literal matching (ST parity), so this is a warning, not a veto. Production
    callers pass ``None`` and pay nothing.

    ``vector_similarity`` 来自可选的向量召回通道：非 ``None`` 且**已由调用方
    按阀值过滤**时，即使关键词一个都没命中，本条也算激活。

    为什么不在这里判阀值：阀值是用户设置，而本函数是纯函数（无 settings、
    无 IO）。调用方（``scan_worldbooks``）已经拿到召回结果，这里只负责“命中与否”。

    **J2 计分兜底**：向量命中时必须给非零基线分。``useGroupScoring`` 下
    同组竞争按 score 排序，给 0 分等于「语义命中永远输给任何关键词命中」。
    有主键命中时沿用主键数量，无主键时给 1（最保守的非零值）。
    """
    entry = entry_raw if pre_normalized else normalize_entry(entry_raw)
    # `_worldinfo_sticky_forced` 是运行时标记，而 `normalize_entry()` 会把它
    # 剥掉（L-4：数据文件不得伪造运行时状态）。直接调用方传入的原始字典可能
    # 已由 `apply_timed_effects()` 置位，所以从**原始入参**读取再回填到本次
    # 私有副本上：数据文件那条路径在 normalize 时已丢了标记，此处也就读不到。
    #
    # 必须判 ``Mapping``（P2-2）：``normalize_entry()`` 从 A-2 起容忍
    # ``None`` / 字符串 / 数字 / 列表并返回完整默认字典，但这里的
    # ``entry_raw.get(...)`` 会直接 ``AttributeError``，与 A-2 的口径不一致。
    if (
        not pre_normalized
        and isinstance(entry_raw, Mapping)
        and entry_raw.get("_worldinfo_sticky_forced")
    ):
        entry["_worldinfo_sticky_forced"] = True
    # 必须走共享助手：直接看 disable / enabled 两个字段时，
    # `{"disable": false, "enabled": false}` 这种共存条目会和 UI
    # （entry_disabled）得出相反结论（P2-11）。
    if entry_disabled(entry):
        if miss_sink is not None:
            miss_sink(MISS_DISABLED, 0, [])
        return False, 0, []

    level = recursion_level if recursion_level is not None else (1 if recursion else 0)
    sticky_forced = bool(entry.get("_worldinfo_sticky_forced"))
    delay_level = normalize_recursion_delay(entry.get("delayUntilRecursion"))

    if level > 0:
        if entry.get("excludeRecursion") and not sticky_forced:
            if miss_sink is not None:
                miss_sink(MISS_EXCLUDE_RECURSION, 0, [])
            return False, 0, []
        if delay_level > 0 and not sticky_forced:
            # Direct callers keep the permissive legacy behavior.
            limit = delay_level if current_recursion_delay_level is None else current_recursion_delay_level
            if delay_level > limit:
                if miss_sink is not None:
                    miss_sink(MISS_DELAY_UNRELEASED, 0, [])
                return False, 0, []
    elif delay_level > 0 and not sticky_forced:
        # Delayed entries never participate in the initial sweep.
        if miss_sink is not None:
            miss_sink(MISS_DELAY_INITIAL, 0, [])
        return False, 0, []

    case_value = entry.get("caseSensitive")
    whole_value = entry.get("matchWholeWords")
    case = bool(default_case_sensitive if case_value is None else case_value)
    whole = bool(default_whole_words if whole_value is None else whole_value)
    force_regex = bool(entry.get("useRegex", False))

    # selectiveLogic 可以来自用户导入的 JSON，``Infinity`` 会在 ``int()`` 处抛
    # ``OverflowError``（F-2，审核报告未列出的一处）。
    logic = _safe_int(entry.get("selectiveLogic", 0), 0)

    primary_invalid = False

    def _on_primary_invalid(keyword: str, error: str) -> None:
        nonlocal primary_invalid
        primary_invalid = True
        if invalid_regex_sink is not None:
            invalid_regex_sink(keyword, error)

    primary = match_keys(
        entry.get("key"), text, case, whole, force_regex,
        on_invalid=_on_primary_invalid if (invalid_regex_sink is not None or miss_sink is not None) else None,
        text_folded=text_folded,
        macro_user=macro_user,
        macro_char=macro_char,
    )
    secondary = as_list(entry.get("keysecondary"))
    selective = bool(entry.get("selective", True))
    is_constant = bool(entry.get("constant"))
    forced = sticky_forced or is_constant

    # Constant and sticky entries bypass keyword filtering, but their real hit
    # counts are still needed for inclusion-group scoring.
    if not forced:
        if not primary and vector_similarity is None:
            # 主键全空**且**没有向量命中才失败。
            #
            # 向量命中时**不能**在这里直接 ``return True, 1, []``（P1-2）：
            # 那会跳过下面的 ``selectiveLogic``（NOT ANY 屏蔽词 / AND ALL 辅助
            # 条件）与 ``check_probability`` 搬骰，让带屏蔽词的条目被向量
            # 无条件激活 —— 违背 ST 的「向量只替代主键检测，其余约束照常生效」。
            # 正确做法是落到下面继续跑完辅助词与概率，并靠算分处的 J2 兜底拿基线分。
            if miss_sink is not None:
                miss_sink(MISS_INVALID_REGEX if primary_invalid else MISS_KEYWORDS, 0, [])
            return False, 0, []
        # 辅助词只在 ``selective`` 打开且确实配置了辅助词时才扫（P2-6）：
        #   * ``selective=False`` 时 ST 根本不看辅助词，扫了也是白烧 CPU
        #     （``scan_worldbooks`` 占真机 Hook 耗时 82%）；
        #   * 扫出来的命中词会进 ``hit_keys``，``main.py`` 又原样送给匹配测试
        #     面板展示 —— 已关闭的辅助词出现在「命中词」里是假信息。
        secondary_hits = (
            match_keys(
                secondary, text, case, whole, force_regex,
                on_invalid=invalid_regex_sink, text_folded=text_folded,
                macro_user=macro_user,
                macro_char=macro_char,
            )
            if selective and secondary
            else []
        )
        if selective and secondary:
            all_hit = len(secondary_hits) == len(secondary)
            any_hit = bool(secondary_hits)
            valid = {
                0: any_hit,       # AND ANY
                1: not all_hit,   # NOT ALL
                2: not any_hit,   # NOT ANY
                3: all_hit,       # AND ALL
            }.get(logic, any_hit)
            if not valid:
                if miss_sink is not None:
                    miss_sink(MISS_SELECTIVE, len(primary), primary)
                return False, 0, primary
    else:
        # 与上面非强制分支同一口径（P2-1）：`selective=False` 时 ST 根本不看
        # 辅助词，扫了只会把已关闭的词写进 `hit_keys` 被匹配测试面板展示成
        # 「命中」，还会凭空触发无效正则告警。
        secondary_hits = (
            match_keys(
                secondary, text, case, whole, force_regex,
                on_invalid=invalid_regex_sink, text_folded=text_folded,
                macro_user=macro_user,
                macro_char=macro_char,
            )
            if selective and secondary
            else []
        )

    # ST scores every matched secondary key under AND ANY and the full
    # secondary set under AND ALL; negative logic never adds score.
    #
    # J2 计分兜底：向量命中时主键为空，若直接用 ``len(primary)`` 就是 0 分——
    # ``useGroupScoring`` 下同组竞争按 score 排序，0 分等于「语义命中永远输给
    # 任何关键词命中」。所以无主键但向量命中时给基线 1 分（最保守的非零值）。
    score = len(primary) if primary else (1 if vector_similarity is not None else 0)
    if selective and secondary:
        if logic == 0:
            score += len(secondary_hits)
        elif logic == 3 and len(secondary_hits) == len(secondary):
            score += len(secondary)

    if check_probability and not _probability_passes(entry, rng):
        # Only reachable when the caller asks for the roll inline. The scan
        # path passes ``check_probability=False`` and records this reason in
        # its own probability loop, so there is no double reporting.
        if miss_sink is not None:
            miss_sink(MISS_PROBABILITY, score, primary + secondary_hits)
        return False, score, primary + secondary_hits
    return True, score, primary + secondary_hits


def _entry_groups(entry: dict[str, Any]) -> list[str]:
    """Read inclusion groups from an already-normalized entry.

    必须保序去重：``"g, g, g, g, g"`` 不去重会让该条目在组内权重与 RNG
    消耗上被成倍放大，相当于用重复写法刷高优先级（R2-12）。

    组名**不**走 ``_split_key_string()``：那是给正则关键词用的，会把
    ``"/faction, other"`` 当成一个未闭合正则整串吞下。组名永远是普通文本，
    按逗号 / 换行直接切分（P2-8）。
    """
    value = entry.get("group")
    if isinstance(value, (list, tuple)):
        # 与 as_list 同口径：None 不能变成字面量 "None"（P2-7）。
        names = [
            str(item).strip()
            for item in value
            if item is not None and str(item).strip()
        ]
    else:
        text = "" if value is None else str(value)
        names = [part.strip() for part in re.split(r"[,\n]", text) if part.strip()]
    return list(dict.fromkeys(names))


def _group_flag(entry: dict[str, Any], camel: str, snake: str) -> bool | None:
    """Read a tri-state group flag: ``True`` / ``False`` / ``None``.

    ST computes ``entry.useGroupScoring ?? world_info_use_group_scoring``
    and ``entry.groupOverride`` as a plain boolean, so an explicit ``false`` must
    stay distinguishable from "not configured" instead of collapsing to bool.
    """
    if camel in entry:
        value = entry.get(camel)
    elif snake in entry:
        value = entry.get(snake)
    else:
        return None
    if value is None:
        return None
    return bool(value)


def _group_weight(entry: dict[str, Any]) -> float:
    value = entry.get("groupWeight", entry.get("group_weight", 100))
    # 空值必须回退到默认 100，不能 `float(value or 0)`：
    # None / "" / False 会被折成 0.0，让整个分组完全失去优先级（P2-10）。
    #
    # ``inf`` 也必须回退：``random.choices(weights=...)`` 见到非有限权重会抛
    # ``ValueError: Total of weights must be finite``，整轮 Hook 因此中断（F-2）。
    return max(0.0, _safe_float(value, 100.0))


def _groups_snapshot(candidates: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    for candidate in candidates:
        for group in _entry_groups(candidate["entry"]):
            result.setdefault(group, []).append(candidate)
    return result


def apply_inclusion_groups(
    candidates: list[dict[str, Any]],
    prioritize: bool = False,
    group_scoring: bool = False,
    rng: random.Random | None = None,
    *,
    locked_groups: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """Resolve ST inclusion groups for one recursion sweep.

    The pass order mirrors ``filterByInclusionGroups()``:

    1. groups already activated by an earlier sweep remove every candidate;
    2. timed effects: any sticky member removes every non-sticky member, and
       that group then skips scoring, override and weighted random;
    3. group scoring keeps only *scored* members tied at the highest score;
       members with an explicit ``useGroupScoring: false`` are exempt;
    4. ``groupOverride`` members compete among themselves by Order;
    5. otherwise the plugin's global ``prioritize_inclusion`` or a weighted
       random pick decides.

    Removal is idempotent, so a multi-group entry that already lost one group
    is never spliced twice. ST's ``removeEntry`` uses
    ``newEntries.splice(indexOf(entry), 1)``, which deletes the last element
    when the entry is already gone; this implementation does not copy that bug.
    """
    randomizer = rng or random
    locked = {str(name).strip() for name in (locked_groups or ()) if str(name).strip()}
    groups = _groups_snapshot(candidates)
    removed: set[int] = set()

    def drop(member: dict[str, Any]) -> None:
        removed.add(id(member))

    def live_members(members: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [member for member in members if id(member) not in removed]

    def is_sticky(member: dict[str, Any]) -> bool:
        return bool(member["entry"].get("_worldinfo_sticky_forced"))

    # 1. A group resolved in an earlier sweep stays closed for this scan.
    for name, members in groups.items():
        if name in locked:
            for member in members:
                drop(member)

    # 2. Timed effects: keep every sticky member, drop the rest of the group.
    sticky_groups: set[str] = set()
    for name, members in groups.items():
        # 必须先滤掉第 1 步被锁定组淘汰的成员：否则一个已被淘汰的 sticky
        # 条目还会把本组其余存活成员一起杀掉。
        live = live_members(members)
        if not any(is_sticky(member) for member in live):
            continue
        sticky_groups.add(name)
        for member in live:
            if not is_sticky(member):
                drop(member)

    # 3. Group scoring. Only explicitly/implicitly scored members are culled.
    for name, members in groups.items():
        if name in sticky_groups:
            continue
        live = live_members(members)
        if len(live) < 2:
            continue
        if not group_scoring and not any(
            _group_flag(member["entry"], "useGroupScoring", "use_group_scoring") for member in live
        ):
            continue
        best_score = max(member["score"] for member in live)
        for member in live:
            scored = _group_flag(member["entry"], "useGroupScoring", "use_group_scoring")
            if scored is None:
                scored = bool(group_scoring)
            if scored and member["score"] < best_score:
                drop(member)

    # 4/5. Priority winners or weighted random among the remaining members.
    for name, members in groups.items():
        if name in sticky_groups:
            continue
        live = live_members(members)
        if len(live) < 2:
            continue
        # ST filters the override members first and only then sorts
        # them by Order, so an unflagged high-Order entry cannot win.
        flagged = [
            member
            for member in live
            if _group_flag(member["entry"], "groupOverride", "group_override")
        ]
        if flagged:
            pool = flagged
        elif prioritize:
            pool = live
        else:
            pool = []
        if pool:
            # ``max`` keeps the first on ties, and ``live`` is in source order,
            # which matches ST's stable ``sort(sortFn)`` + ``prios[0]``.
            # 默认值必须是 100.0：``order: None`` 的条目在渲染与预算里都按
            # 100 排，组竞争里按 0 算会让它「看起来 order 更高却输」（P2-6）。
            winner = max(pool, key=lambda member: _safe_order(member["entry"], 100.0))
        else:
            weights = [_group_weight(member["entry"]) for member in live]
            total_weight = sum(weights)
            # 极端情况（多条 1e308 相加）会让总和变成 inf，``random.choices``
            # 见到非有限权重会抛 ``ValueError``；这时退回均匀随机（P2-8）。
            winner = (
                randomizer.choices(live, weights=weights, k=1)[0]
                if total_weight > 0 and math.isfinite(total_weight)
                else randomizer.choice(live)
            )
        for member in live:
            if member is not winner:
                drop(member)

    return [member for member in candidates if id(member) not in removed]


def _effective_scan_depth(entry: dict[str, Any], global_scan_depth: int) -> int:
    """这条条目实际要看几段消息。

    抽成独立函数是因为它有两个消费方（:func:`_candidate_text` 与本轮扫描
    循环里的文本缓存），两边必须给出**同一个 depth**，否则缓存会按错误的
    key 命中、把 A 深度的文本发给 B 深度（0.4.8 审核 P3-1）。
    """
    fallback = max(0, _safe_int(global_scan_depth, 0))
    local_depth = entry.get("scanDepth")
    if local_depth is None:
        return fallback
    # 条目的 scanDepth 来自用户 JSON，``Infinity`` 会让 int() 抛
    # OverflowError（R1-10）。负数 / 脏值回退到全局深度。
    parsed = _safe_int(local_depth, -1)
    return parsed if parsed >= 0 else fallback


def _candidate_text(candidate: dict[str, Any], segments: list[str], recursion_buffer: str, global_scan_depth: int) -> str:
    depth = _effective_scan_depth(candidate["entry"], global_scan_depth)
    selected = segments[-depth:] if depth else []
    # 空串是「该槽位有消息但没有文本」（图片 / 语音 / 空历史）：占位而已，
    # 不能拼进扫描文本，否则会在多条空消息时多出空行（P1-2）。
    text = "\n".join(segment for segment in selected if segment)
    return text + (("\n" if text else "") + recursion_buffer if recursion_buffer else "")


def _safe_order(entry: dict[str, Any], default: float = 100.0) -> float:
    """Read ``order`` without treating 0 as "unset".

    ST sorts with ``b.order - a.order``, so 0 is a valid priority that its UI
    can produce. Only a missing / null / empty value falls back to ``default``.

    ``nan`` 必须回退：``sorted()`` 遇到 ``nan`` 不抛错但会失去传递性，排序
    结果依赖输入顺序，同一条目可能时而靠前时而靠后（F-2）。
    """
    return _safe_float(entry.get("order", default), default)


def _source_index(item: dict[str, Any]) -> int:
    """本条目在本书中的原始位置，供去重与排序作 tie-breaker。

    用 ``_safe_int`` 而不是裸 ``int()``（0.4.8 审核 P3-3）：裸写法只捕了
    ``TypeError`` / ``ValueError``，而 ``float("inf")`` / ``float("nan")``
    会抛 **``OverflowError``** —— 一个脏 ``source_index`` 就能让整轮扫描变成 500。
    ``_safe_int`` 三者都吞，并保留原有「``0 or 0`` 得到 0」的语义。
    """
    return _safe_int(item.get("source_index", 0), 0)


def _activation_index(item: dict[str, Any]) -> int:
    """同 :func:`_source_index`：脏值不能把排序搞崩。"""
    return _safe_int(item.get("activation_index", 0), 0)


def candidate_priority_key(item: dict[str, Any]) -> tuple:
    """Order used when candidates compete for the character budget.

    ST sorts this round's candidates with only one extra rule: sticky
    entries move to the front. Everything else keeps the ``sortedEntries``
    order, which is ``order`` descending and then source order. ``constant`` is
    an activation shortcut, not a budget priority, so it is absent here, and the
    tie-breaker is a numeric ``source_index`` rather than a UID string so that
    ``"10"`` never sorts before ``"9"``.

    ``source_rank`` 只有在 ``insertion_strategy`` 非 ``evenly`` 时才可能为 1，
    默认策略下恒为 0，因此这一项的加入不改变任何既有排序结果。
    """
    entry = item["entry"]
    sticky = 0 if entry.get("_worldinfo_sticky_forced") else 1
    source_rank = _safe_int(item.get("source_rank", 0), 0)
    return (sticky, source_rank, -_safe_order(entry), _source_index(item))


def prompt_order_key(item: dict[str, Any]) -> tuple:
    """Order used when writing the final injected text.

    ST walks the activated entries sorted by ``order`` descending and
    prepends each one, which renders as ``order`` ascending. Equal orders keep
    the ``allActivatedEntries`` insertion order and are then reversed by
    ``unshift``, so the final tie-break is the *negative* activation order.
    ``constant`` has no positional meaning there.

    ``source_rank`` 语义同上：默认策略下恒为 0，不改变既有输出顺序。
    """
    entry = item["entry"]
    source_rank = _safe_int(item.get("source_rank", 0), 0)
    return (source_rank, _safe_order(entry), -_activation_index(item))



def required_scan_depth(books: list[dict[str, Any]], global_depth: int) -> int:
    """Highest effective per-entry scan depth, bounded by MAX_SCAN_DEPTH."""
    # global_depth 可能来自手改的 settings.json（"abc" / Infinity），
    # 直接 int() 会抛 ValueError / OverflowError（P2-8）。
    depth = max(0, _safe_int(global_depth, 0))
    for book in books or []:
        if not isinstance(book, Mapping):
            continue
        # 禁用书根本不参与扫描，它里面的条目不能把全局深度拉大（L-1）。
        if not book.get("enabled", True):
            continue
        # ``entries`` 可能是 ``None``（外部 JSON 写了 ``"entries": null``），
        # 直接迭代会抛 ``TypeError: 'NoneType' is not iterable``（L-1）。
        for item in book.get("entries") or []:
            # 条目本身可能是 ``None`` / 字符串（导入时未过滤干净的外部 JSON）：
            # 直接 ``item.get()`` 会抛 AttributeError，把整轮扫描拖糊（P2-4）。
            if not isinstance(item, Mapping):
                continue
            raw = item.get("_runtime_data") or item.get("data", {})
            if not isinstance(raw, Mapping):
                continue
            # 已禁用条目永远不会参与匹配，它的 scanDepth 不该抬高全局深度。
            if entry_disabled(raw):
                continue
            value = raw.get("scanDepth")
            if value is None:
                value = raw.get("scan_depth")
            if value is None:
                # 与 ``normalize_entry()`` 的四路别名表同口径：未规范化的条目可能
                # 只有顶层蛇形拼写，也可能把深度放在 ``extensions`` 里（驼峰 / 蛇形
                # 两种都有外部工具写过）。生产 Hook 会先经 apply_timed_effects()
                # 规范化，但独立调用本函数（测试 / 诊断 / 直接传外部书本）时也要
                # 读到同一个值，否则同一个条目在两处算出不同深度。
                extensions = raw.get("extensions")
                if isinstance(extensions, Mapping):
                    value = extensions.get("scan_depth")
                    if value is None:
                        value = extensions.get("scanDepth")
            if value is None:
                continue
            # 条目的 scanDepth 同样来自用户 JSON：``inf`` 会在 ``int()`` 处抛
            # ``OverflowError``，把整本世界书搞成扫描失败（F-2）。
            parsed_depth = _safe_int(value, -1)
            if parsed_depth < 0:
                continue
            depth = max(depth, parsed_depth)
    return min(depth, 100)


def normalize_recursion_steps(value: Any, default: int = 5) -> int:
    """递归扫描步数归一：脏值 / 负值回退默认，显式 ``0`` 保留原义。

    本引擎里 ``0`` 是“不限制递归、一直扫到 21 轮”的语义（见 ``capped_passes``）。
    把 ``-1`` 钳成 ``0`` 会让它反而比用户能设置的任何正数都跑得久，所以负数
    必须回退到 ``default`` 而不是 ``0``（R2-13）。
    """
    parsed = _safe_int(value, default)
    if parsed < 0:
        return default
    return max(0, min(20, parsed))


def scan_worldbooks(
    books: list[dict[str, Any]],
    initial_text: str | list[str],
    *,
    scan_depth: int = 3,
    recursive: bool = True,
    max_recursion_steps: int = 5,
    prioritize_inclusion: bool = False,
    group_scoring: bool = False,
    budget_chars: int = 24000,
    rng: random.Random | None = None,
    default_case_sensitive: bool = False,
    default_whole_words: bool = True,
    delay_scan_policy: str = DELAY_SCAN_POLICY_SAFE,
    miss_report: dict[tuple[str, str], dict[str, Any]] | None = None,
    warnings: list[dict[str, Any]] | None = None,
    # 来源优先级：默认 ``evenly`` 时 ``source_rank`` 恒为 0，排序与加参数前逐字一致。
    insertion_strategy: str = INSERTION_STRATEGY_EVENLY,
    persona_bound_ids: Collection[str] | None = None,
    # 最少激活：常规扫描命中条数不足时向更早的历史补扫。0 = 关闭。
    min_activations: int = 0,
    min_activations_depth_max: int = 0,
    # M5 方案 B：只关「普通递归」，``delayUntilRecursion`` 延迟层照常释放。
    # 默认 True，因此现有调用零改动。
    allow_ordinary_recursion: bool = True,
    # ``{{user}}`` / ``{{char}}`` 宏：空串 = 不展开（默认），与加参数前逐字一致。
    # 展开只发生在匹配前的临时副本上，绝不回写书缓存。
    macro_user: str = "",
    macro_char: str = "",
    # 向量召回结果：``(book_id, uid) -> similarity``。
    #
    # 由外层 Hook 先算好（异步），本函数保持纯同步。
    # **调用方必须已按阀值过滤**：本函数不做阈值判断（阈值是用户设置，
    # 不该渗进这个无 settings、无 IO 的纯函数）。
    # 默认 ``None`` = 不启用向量通道，现有调用零改动。
    vector_hits: Mapping[tuple[str, str], float] | None = None,
) -> dict[str, Any]:
    """Run bounded scans with per-entry scan depth and recursive activation.

    ``miss_report`` is an optional request-private dict used by the match-test
    panel. When provided, the key of every entry that did not activate maps to
    its last blocking reason (later passes overwrite earlier ones). Collecting
    it must not change which entries activate: the sink only reads values that
    the matcher already computed.

    ``warnings`` collects non-blocking diagnostics (currently only invalid
    regex keys that were downgraded to literal matching). It is deduplicated
    per ``(book, uid, keyword, error)`` so recursive sweeps report once.
    """
    candidates: list[dict[str, Any]] = []
    for book in books:
        if not book.get("enabled", True):
            continue
        # 书级格式：V2 里没有 keys/secondary_keys/insertion_order 的常驻条目
        # 单看自身认不出形态，只能靠书级标志判定。匹配测试路径（直接调
        # scan_worldbooks）拿不到 apply_timed_effects 预置的 _runtime_data，
        # 不透传就会和真实 Hook 得到不同的 position（P1-1）。
        is_character_book = is_v2_book(book)
        # ``"entries": null`` 是外部 JSON 的常见脏值；``get(k, [])`` 只在缺键
        # 时生效，键存在且为 None 时照样返回 None 并抛 TypeError（L-1）。
        book_entries = book.get("entries") or []
        # 向量缓存键：全书统一编号（重复 UID → ``7#2``）。必须在这里算一次并
        # 随候选传递，而不是在查表时临时拼 —— 否则与建索引侧的编号规则可能漂移。
        vector_keys = assign_vector_keys(book_entries)
        for item, vector_key in zip(book_entries, vector_keys):
            # 同 ``required_scan_depth()``：非 Mapping 条目直接跳过（P2-4）。
            if not isinstance(item, Mapping):
                continue
            raw = item.get("data", {})
            raw = raw if isinstance(raw, Mapping) else {}
            # ``_runtime_data`` is already a private per-request copy produced by
            # normalize_entry() in apply_timed_effects(); copying it again per
            # sweep was pure overhead. normalize_entry() also returns a private
            # copy, so either branch is safe to mutate.
            runtime_entry = item.get("_runtime_data")
            if runtime_entry is None:
                runtime_entry = normalize_entry(raw, character_book=is_character_book)
            candidates.append({
                "uid": str(item.get("uid", raw.get("uid", ""))),
                # 查 ``vector_hits`` 用的键（与建索引/状态统计同一套规则）。
                "vector_key": vector_key,
                "entry": runtime_entry,
                "book_id": book.get("id"),
                "book_name": book.get("name", ""),
                "source_item": item,
                # Stable numeric position in the source scan list. It replaces
                # the old UID-string tie-breaker so "10" never sorts before
                # "9", and it matches ST's ``sortedEntriesIndex``.
                "source_index": len(candidates),
                # 来源桶（0 = 优先）。默认策略下恒为 0，不影响既有排序。
                "source_rank": _book_source_rank(
                    book.get("id"), insertion_strategy, persona_bound_ids
                ),
            })

    # Preserve the full available context here: `_candidate_text` applies the
    # global depth to ordinary entries and allows a per-entry scanDepth to
    # override it. Truncating globally first would make larger entry overrides
    # impossible to honor.
    segments = [initial_text] if isinstance(initial_text, str) and initial_text else list(initial_text or [])

    # Only genuinely activated entries enter ``activated_ids``. Group losers are
    # deliberately *not* remembered, so they can re-compete in later recursion
    # sweeps exactly like ST, which only skips ``allActivatedEntries``
    # and ``failedProbabilityChecks``. Probability failures stay permanently
    # excluded.
    #
    # 所有状态集合都以 ``source_index``（每本子里条目的位置，天然唯一）为键，
    # **不用** ``(book_id, uid)``：同一本书里两条同 uid（第三方导出常见，
    # 或 V2 的 id 重复）的条目会互相干扰 —— 首条激活后 ``miss_report.pop()``
    # 会误删第二条的未命中记录，且后续递归会错误跳过第二条（P2-4）。
    evaluated_ids: set[int] = set()
    activated_ids: set[int] = set()
    failed_probability: set[int] = set()
    # 已进入终态（空正文 / 预算溢出）的条目：换轮扫描也改变不了结论，
    # 再评一次只会多消耗 RNG 并把已记录的原因覆写成别的（R2-14）。
    terminal_ids: set[int] = set()
    activated_groups: set[str] = set()
    activated: list[dict[str, Any]] = []
    recursion_buffer = ""
    budget_used = 0
    budget_overflowed = False
    passes = 0
    activation_counter = 0
    requested_recursions = normalize_recursion_steps(max_recursion_steps)
    # ST counts total scan sweeps: 1 means initial-only, 2 permits
    # one recursive sweep. 0 means budget-limited; this engine caps it at 21
    # total sweeps to protect the bot from pathological lorebook chains.
    policy = normalize_delay_scan_policy(delay_scan_policy)
    capped_passes = 21 if requested_recursions == 0 else requested_recursions
    # ``safe`` keeps the shipped bound: recursion disabled means the initial
    # sweep is the only sweep. ``st_release`` must keep looping because the
    # delayed-level branch in ST does not look at ``world_info_recursive``.
    max_passes = capped_passes if (recursive or policy == DELAY_SCAN_POLICY_ST_RELEASE) else 1

    # Diagnostics. ``_record`` writes the *last* blocking reason for a token,
    # which is what a user needs: the sweep that finally gave up on it. All the
    # bookkeeping below is read-only with respect to entries and candidates.
    current_token: tuple[str, str] | None = None
    current_index: int | None = None
    current_pass = 0

    def _record(reason: str, score: int = 0, keys: list[str] | None = None) -> None:
        if miss_report is None or current_token is None:
            return
        book_id, uid = current_token
        record = {
            "book_id": book_id,
            "uid": uid,
            "reason": reason,
            "pass_index": current_pass,
            "score": int(score or 0),
            "keys": list(keys or ()),
        }
        if current_index is not None:
            # 记下位置，收尾清空时才能精确移掉「这一条」而不是同 uid 的任意一条。
            record["source_index"] = current_index
        miss_report[current_token] = record

    def _record_item(candidate: dict[str, Any], reason: str) -> None:
        if miss_report is None:
            return
        token = (str(candidate.get("book_id")), str(candidate.get("uid")))
        miss_report[token] = {
            "book_id": token[0],
            "uid": token[1],
            "reason": reason,
            "pass_index": current_pass,
            "score": int(candidate.get("score") or 0),
            "keys": list(candidate.get("hit_keys") or ()),
            "source_index": _source_index(candidate),
        }

    miss_sink: MissSink | None = _record if miss_report is not None else None

    # Non-blocking diagnostics. Deduplicated so one bad key inside a recursion
    # loop is reported exactly once instead of once per sweep.
    seen_warnings: set[tuple[str, str, str, str]] = set()

    def _record_invalid_regex(keyword: str, error: str) -> None:
        if warnings is None or current_token is None:
            return
        book_id, uid = current_token
        dedupe = (book_id, uid, keyword, error)
        if dedupe in seen_warnings:
            return
        seen_warnings.add(dedupe)
        warnings.append({
            "type": "invalid_regex",
            "book_id": book_id,
            "uid": uid,
            "keyword": keyword,
            "error": error,
            "fallback": "literal",
        })

    invalid_regex_sink: InvalidRegexSink | None = (
        _record_invalid_regex if warnings is not None else None
    )

    # ST releases delayed entries by level, lowest level first. The lowest level
    # is consumed during initialisation, exactly like
    # ``availableRecursionDelayLevels.shift() ?? 0``.
    # 已禁用条目不能参与：否则 ``st_release`` + ``recursive=False`` 时会被它们
    # 撑出额外的延迟轮，白白消耗扫描轮数（R2-15）。
    #
    # Sticky 强制条目同理：它已经因为 sticky 窗口在注入，`delayUntilRecursion`
    # 对它毫无意义，却会撑出一个真实的延迟层级，让**所有**条目多跑一整轮
    # `scan_worldbooks`（实测 passes 2 → 3，真机上就是多 ~28 ms 且用户看不出来）。
    #
    # ``excludeRecursion=True`` 的条目同样要排除，而且是**数据正确性**问题（不只是性能）：
    # 这种条目永远不可能被递归触发，但它声明的延迟层级会占掉一个 pending level，
    # 活条目就少扫一轮。实测：死条目 delayUntilRecursion=1 + 活条目 =2 时，
    # 活条目直接漏激活（activated 只有 ``['0']``）。
    pending_delay_levels = sorted({
        normalize_recursion_delay(candidate["entry"].get("delayUntilRecursion"))
        for candidate in candidates
        if not entry_disabled(candidate["entry"])
        and not candidate["entry"].get("_worldinfo_sticky_forced")
        and not candidate["entry"].get("excludeRecursion")
    } - {0})
    current_delay_level = pending_delay_levels.pop(0) if pending_delay_levels else 0
    # 是否已经真正跑过一次 level > 0 的扫描。
    #
    # 为什么需要这个标志：初始轮的 ``pop(0)`` 会**消耗掉最低那一级**，此后
    # ``pending_delay_levels`` 可能就空了。而 level=0 的轮次里延迟条目一律
    # 不参与（``MISS_DELAY_INITIAL``），所以「只有 1 级延迟」的书必须再推进
    # 一轮才能让那一级真正生效 —— 正常情况下这是靠「普通递归」那一路顺带
    # 完成的。``allow_ordinary_recursion=False`` 时那条路被关掉，若不在这里
    # 补一次推进，延迟条目会**完全失效**（实测：passes 从 3 掉到 1，
    # 条目被记成 delay_initial，用户看到的是「开了最少激活，延迟世界书全没了」）。
    delay_levels_consumed = False

    def advance_scan(new_content: list[str]) -> bool:
        """Decide and apply the sweep transition; return whether to loop again.

        This is the single place that decides "ordinary recursion", "next
        delayed level" or "stop". Keeping it in one function is what makes the
        two policies verifiable instead of scattering ``if`` tweaks.
        """
        nonlocal current_delay_level, recursion_buffer, delay_levels_consumed
        # ``allow_ordinary_recursion=False``（最少激活开启时）只关普通递归；
        # 若这本库里**确实存在**延迟层级、且这一轮还没跑过 level > 0 的扫描，
        # 就补推一轮让最低那一级生效。
        #
        # ``current_delay_level > 0`` 这个前置条件不能省：没有延迟条目时它是 0，
        # 此时补推进会白白多跑一轮，还会因为 ``recursion_buffer`` 已累积了本轮
        # 正文而**意外起到递归的效果**（实测：关掉普通递归却仍能链式触发）。
        # ``allow_ordinary_recursion=True`` 时该条件恒为 False，逻辑与改动前逐字等价。
        need_first_delay_sweep = (
            not allow_ordinary_recursion
            and not delay_levels_consumed
            and current_delay_level > 0
        )
        if policy == DELAY_SCAN_POLICY_ST_RELEASE:
            # ST order: ordinary recursion first (requires recursive + no
            # overflow + something new), then the next pending delayed level
            # (no recursive / overflow guard at all).
            if (
                recursive
                and allow_ordinary_recursion
                and not budget_overflowed
                and new_content
            ):
                action = "recursion"
            elif pending_delay_levels or need_first_delay_sweep:
                action = "delay"
            else:
                action = "stop"
        else:
            # safe: overflow stops everything; disabled recursion also stops.
            if budget_overflowed or not recursive:
                action = "stop"
            elif new_content and allow_ordinary_recursion:
                action = "recursion"
            elif pending_delay_levels or need_first_delay_sweep:
                # M5 方案 B：``allow_ordinary_recursion=False`` 只跳过普通递归，
                # 延迟层级照常释放。这是「最少激活」与 ``delayUntilRecursion``
                # 能共存的关键 —— 把 ``recursive`` 直接置 False 会让这里变成
                # ``stop``，连带封死所有延迟条目。
                action = "delay"
            else:
                action = "stop"

        if action == "stop":
            return False
        if action == "delay":
            # ``need_first_delay_sweep=True`` 时**不能**顺手把下一级也 pop 掉：
            # 初始 ``pop(0)`` 已经把最低那一级取到 ``current_delay_level``，
            # 这一轮就是拿它来跑的；再 pop 会把 level 直接跳到 2，于是
            # ``level=1`` 的独立轮次被跳过 —— 2 级以上的**链式**延迟会因此丢条目
            # （实测：plain → d1(level1) → d2(level2) 的链，d1 要等到下一轮才把
            # 正文写进缓冲，而那时 pending 已被弹空，d2 永远扫不到）。
            if not need_first_delay_sweep and pending_delay_levels:
                current_delay_level = pending_delay_levels.pop(0)
            delay_levels_consumed = True
        # ST merges the new content into the recurse buffer whenever the scan
        # continues, regardless of which branch scheduled the next sweep.
        if new_content:
            recursion_buffer += ("\n" if recursion_buffer else "") + "\n".join(new_content)
        return True

    def _accept_batch(
        batch: list[dict[str, Any]],
        *,
        allow_recursion_emit: bool = True,
        activated_by: str = "normal",
    ) -> tuple[list[dict[str, Any]], list[str], bool]:
        """Run one sweep's acceptance pipeline: 包含组 → 概率 → 预算 → 记录激活。

        Extracted verbatim from the main sweep loop so later batches (min
        activations 补扫) can reuse the exact same pipeline instead of writing a
        second copy that would silently drift. This is a **pure refactor**: the
        statements, their order and every side effect are unchanged.

        Returns ``(selected, new_content, sweep_done)``.

        ``sweep_done=False`` means the batch was emptied **inside** the pipeline
        (nothing survived the probability roll, or nothing survived the budget).
        The caller must then run ``if not advance_scan([]): break`` and
        ``continue`` — exactly what the two mid-pipeline exits did before this
        function existed. A 2-tuple could not express that third state, which is
        why the signal lives in the return value: it keeps the original
        ``advance_scan`` call count and the ``pass_index`` sequence intact.

        ``allow_recursion_emit=False`` 让补扫命中的正文**不进入**递归缓冲：
        补扫只负责凑够条数，普通递归仍只由主循环驱动。
        ``activated_by`` 写到 ``candidate`` 这层一次性包装字典上（**绝不写进
        ``candidate["entry"]``**，那是共享的规范化缓存），供匹配测试面板在
        已激活卡片上区分「常规扫描激活」与「补扫激活」。之所以不用
        ``MISS_*``：``miss_report`` 结尾会把已激活条目 ``pop`` 掉，混进去会被清空。

        状态共享：``budget_used`` / ``budget_overflowed`` / ``activation_counter``
        用 ``nonlocal`` 写回；``activated`` / ``activated_ids`` /
        ``activated_groups`` / ``failed_probability`` / ``terminal_ids`` 是可变
        容器，直接原地修改；诊断走闭包 ``_record_item``（它自行从 candidate
        取 token，不依赖 ``current_token``，所以补扫复用时不会串味）。
        """
        nonlocal budget_used, budget_overflowed, activation_counter

        # Groups locked by an earlier sweep are closed here, so a losing member
        # cannot sneak back in once its sibling has genuinely activated.
        grouped = apply_inclusion_groups(
            batch,
            prioritize_inclusion,
            group_scoring,
            rng,
            locked_groups=activated_groups,
        )
        if miss_report is not None and len(grouped) != len(batch):
            # Group losers are whoever the resolver dropped; recording the
            # difference avoids guessing which rule removed them.
            survivors = {id(candidate) for candidate in grouped}
            for candidate in batch:
                if id(candidate) not in survivors:
                    _record_item(candidate, MISS_GROUP)
        batch = grouped

        # Probability comes after group resolution so a group winner that fails
        # its roll does not fall back to a losing member.
        passed: list[dict[str, Any]] = []
        failed_here: list[dict[str, Any]] = []
        for candidate in batch:
            target = passed if _probability_passes(candidate["entry"], rng) else failed_here
            target.append(candidate)
        for candidate in failed_here:
            failed_probability.add(_source_index(candidate))
            _record_item(candidate, MISS_PROBABILITY)
        if not passed:
            return [], [], False

        selected: list[dict[str, Any]] = []
        for candidate in sorted(passed, key=candidate_priority_key):
            entry = candidate["entry"]
            # Whitespace-only bodies must not consume budget nor start timers.
            content = str(entry.get("content") or "").strip()
            if not content:
                _record_item(candidate, MISS_EMPTY_CONTENT)
                # 已终结：空正文不会因为换了一轮扫描文本就变有内容，
                # 后面每轮重评只会白白多消耗一次 RNG 并把原因覆写成别的（R2-14）。
                terminal_ids.add(_source_index(candidate))
                continue
            ignore_budget = bool(entry.get("ignoreBudget"))
            if not ignore_budget:
                # ST stops ordinary entries after the first overflow and
                # uses ``>=`` against the budget, so an entry that lands exactly
                # on the limit is still rejected.
                if budget_overflowed:
                    _record_item(candidate, MISS_BUDGET_OVERFLOWED)
                    terminal_ids.add(_source_index(candidate))
                    continue
                if budget_chars > 0 and budget_used + len(content) >= budget_chars:
                    budget_overflowed = True
                    # ``budget`` is the entry that tripped the limit;
                    # ``budget_overflowed`` is every ordinary entry skipped
                    # afterwards. Keeping them apart makes the panel readable.
                    _record_item(candidate, MISS_BUDGET)
                    # 它同样是终结状态：后面的延迟轮仍会溢出，重评只会把
                    # ``budget`` 覆写成 ``budget_overflowed``，面板反而失真。
                    terminal_ids.add(_source_index(candidate))
                    continue
                budget_used += len(content)
            candidate["clean_content"] = content
            candidate["activation_index"] = activation_counter
            activation_counter += 1
            selected.append(candidate)

        if not selected:
            return [], [], False

        new_content: list[str] = []
        for candidate in sorted(selected, key=prompt_order_key):
            entry = candidate["entry"]
            activated.append(candidate)
            activated_ids.add(_source_index(candidate))
            # Only a genuine activation locks the group for later sweeps.
            for group in _entry_groups(entry):
                activated_groups.add(group)
            if allow_recursion_emit and not entry.get("preventRecursion"):
                # P2-3：递归缓冲里也要展开宏，否则「条目 A 正文含
                # ``{{char}} leads the guild``」在下一轮无法命中「条目 B 的
                # ``{{char}} leads``」（B 的键会展开成真实角色名，而缓冲里
                # 仍是字面量）。
                #
                # 只展开**写进缓冲的副本**，绝不动 ``candidate["clean_content"]``
                # —— 后者还要用于最终注入，那里的宏由 render 侧统一处理。
                emitted = candidate["clean_content"]
                if macro_user or macro_char:
                    emitted = expand_basic_macros(
                        emitted, user_name=macro_user, char_name=macro_char
                    )
                new_content.append(emitted)

        # 只在包装字典上打标，不碰 candidate["entry"]（那是共享的规范化缓存）。
        # 仅在面板需要诊断时写，生产路径保持 candidate 字典逐字不变。
        if miss_report is not None:
            for candidate in selected:
                candidate["activated_by"] = activated_by

        return selected, new_content, True

    while passes < max_passes:
        passes += 1
        current_pass = passes - 1
        batch: list[dict[str, Any]] = []
        # 同一轮里大量条目共享同一条扫描文本（scanDepth 相同的条目完全一致）。
        # 按**有效 depth** 缓存「拼接后的文本 + 折叠结果」，而不是只缓存 fold：
        # ``_candidate_text()`` 里的 ``"\n".join`` 与后续 ``casefold()`` 都是
        # 全串扫一遍，3,000 条条目 × 多轮递归下它占 cProfile 中显著比重（P3-1）。
        # 缓存必须在轮开头新建：``recursion_buffer`` 每轮会被 ``advance_scan()`` 改写。
        text_cache: dict[int, tuple[str, str]] = {}
        for candidate in candidates:
            # 状态键用位置而不是 (book_id, uid)：同 uid 的条目必须彼此独立（P2-4）。
            candidate_index = _source_index(candidate)
            token = candidate_index
            if token in activated_ids or token in failed_probability or token in terminal_ids:
                continue
            entry = candidate["entry"]
            # 禁用条目永远不会参与匹配，却每轮都要先拼一遍扫描文本、再进
            # ``entry_matches()`` 被它们内部的同一个判断请出去（0.4.8 P3-1）。
            # 在这里直接终结：既省一次拼接，也让它不再参与后续每一轮的重评。
            #
            # 必须补记 ``MISS_DISABLED``：原本这条诊断是 ``entry_matches()``
            # 内部发的，提前早退后不补的话，匹配测试面板会凭空少一整类原因。
            # ``terminal_ids.add()`` 保证之后每轮都跳过，所以这里只会记一次。
            if entry_disabled(entry):
                if miss_sink is not None:
                    current_token = (str(candidate["book_id"]), str(candidate["uid"]))
                    current_index = candidate_index
                    miss_sink(MISS_DISABLED, 0, [])
                    current_token = None
                    current_index = None
                terminal_ids.add(token)
                continue
            depth = _effective_scan_depth(entry, scan_depth)
            cached = text_cache.get(depth)
            if cached is None:
                scan_text = _candidate_text(candidate, segments, recursion_buffer, scan_depth)
                cached = (scan_text, scan_text.casefold())
                text_cache[depth] = cached
            scan_text, folded = cached
            current_token = (str(candidate["book_id"]), str(candidate["uid"]))
            # 向量查表用 vector_key（同书重复 UID 时是 ``7#2``），
            # ``current_token`` 仍用原 UID 给诊断/未生效列表展示（对用户可读）。
            vector_token = (str(candidate["book_id"]), str(candidate.get("vector_key") or ""))
            current_index = candidate_index
            matched, score, hit_keys = entry_matches(
                candidate["entry"], scan_text, rng=rng,
                default_case_sensitive=default_case_sensitive,
                default_whole_words=default_whole_words,
                recursion_level=passes - 1,
                current_recursion_delay_level=current_delay_level,
                # Deferred: probability runs after inclusion groups resolve.
                check_probability=False,
                # candidates 已持有本轮私有规范化副本
                pre_normalized=True,
                miss_sink=miss_sink,
                invalid_regex_sink=invalid_regex_sink,
                text_folded=folded,
                macro_user=macro_user,
                macro_char=macro_char,
                # 向量召回：只查当前 candidate 自己这一条，避免每轮重扫整表。
                vector_similarity=(
                    vector_hits.get(vector_token) if vector_hits else None
                ),
            )
            current_token = None
            current_index = None
            if not matched:
                continue
            evaluated_ids.add(token)
            candidate_copy = dict(candidate)
            candidate_copy["score"] = score
            candidate_copy["hit_keys"] = hit_keys
            if miss_report is not None:
                # Only the test panel needs to know which sweep activated it.
                # Keeping this conditional leaves the production candidate
                # dicts byte-identical to before.
                candidate_copy["pass_index"] = passes - 1
            batch.append(candidate_copy)

        if not batch:
            if not advance_scan([]):
                break
            continue

        selected, new_content, sweep_done = _accept_batch(batch)
        if not sweep_done:
            # 批次在概率或预算阶段被完全清空 —— 与重构前的两个中途出口等价：
            # 先 advance_scan([]) 再 continue，保证 advance_scan 调用次数与
            # pass_index 序列一字不差。
            if not advance_scan([]):
                break
            continue

        # ``token_budget_overflowed`` disables ordinary recursion in ST, not just
        # the remaining ordinary candidates of the current sweep. Everything
        # already accepted this sweep stays activated.
        if not advance_scan(new_content):
            break

    # ------------------------------------------------------------------
    # 最少激活补扫（min_activations）
    # ------------------------------------------------------------------
    #
    # 常规扫描命中条数不足时，向更早的历史逐步扩大深度再扫一遍。
    #
    # 三条「不参与补扫」的排除项，各有明确理由：
    #
    # 1. 显式设置了 ``scanDepth`` 的条目 —— 它首轮已按**自己的**局部深度精确扫过，
    #    拉大全局深度不应覆盖它的局部约束。否则一条 ``scanDepth=1``（只扫本轮）
    #    的条目会在 depth=20 的补扫里被 20 条历史命中，语义直接破掉。
    # 2. ``delayUntilRecursion > 0`` 的条目 —— 补扫传 ``recursion_level=0``，
    #    ``entry_matches`` 会为它们记 ``MISS_DELAY_INITIAL``，把原本正常的
    #    ``delay_unreleased`` 原因覆写成误导性的「初始轮不该出现」。
    # 3. 已终结 / 已激活 / 概率已判失败的条目 —— 复用三张状态集合，避免重复掷骰。
    #
    # 补扫只读 ``segments``（聊天历史），不叠加 ``recursion_buffer``，与 ST 一致。
    if min_activations > 0 and len(activated) < min_activations and not budget_overflowed:
        raw_cap = max(0, _safe_int(min_activations_depth_max, 0))
        effective_cap = DEFAULT_MIN_ACTIVATIONS_DEPTH_MAX if raw_cap == 0 else raw_cap
        depth_limit = min(len(segments), effective_cap)
        sweep_depths = _build_sweep_depths(max(0, scan_depth), depth_limit)

        # 增量头部拼接：只在已扫区间的**前面**追加新纳入的消息段，
        # 避免每轮 ``"\n".join(segments[-target_depth:])`` 的 O(D²) 重拼。
        prev_depth = max(0, min(scan_depth, len(segments)))
        sweep_text = "\n".join(s for s in segments[-prev_depth:] if s) if prev_depth else ""
        sweep_folded = sweep_text.casefold()

        for target_depth in sweep_depths:
            if len(activated) >= min_activations or budget_overflowed:
                break
            added_slice = (
                segments[len(segments) - target_depth : len(segments) - prev_depth]
                if prev_depth
                else segments[len(segments) - target_depth :]
            )
            added_part = "\n".join(s for s in added_slice if s)
            prev_depth = target_depth
            if not added_part:
                continue
            sweep_text = f"{added_part}\n{sweep_text}" if sweep_text else added_part
            # ``casefold()`` 是逐码点映射、无跨字符上下文规则（不同于 ``lower()``
            # 的希腊词尾 sigma），所以增量折叠与整体折叠等价，不必全串重算。
            added_folded = added_part.casefold()
            sweep_folded = f"{added_folded}\n{sweep_folded}" if sweep_folded else added_folded

            extra_batch: list[dict[str, Any]] = []
            for candidate in candidates:
                candidate_index = _source_index(candidate)
                if (
                    candidate_index in activated_ids
                    or candidate_index in failed_probability
                    or candidate_index in terminal_ids
                ):
                    continue
                entry = candidate["entry"]
                if entry_disabled(entry):
                    terminal_ids.add(candidate_index)
                    continue
                # 排除项 1：显式局部 scanDepth
                #
                # 必须与 ``_effective_scan_depth()`` 同口径：那里把 ``scanDepth``
                # 交给 ``_safe_int(.., -1)``，**只有解析结果 >= 0 才算显式局部深度**，
                # 否则回退到全局深度。用裸 ``is not None`` 判断会让
                # ``"scanDepth": ""`` / ``-1`` / ``"abc"`` 这类脏值被误判成
                # 「已按局部深度精确扫过」，从而在补扫时被跳过 —— 而它们实际
                # 走的是全局深度，第一轮没命中就再也补不到（P3-1）。
                if _safe_int(entry.get("scanDepth"), -1) >= 0:
                    continue
                # 排除项 2：延迟条目（``recursion_level=0`` 会误导性覆写原因）
                #
                # 必须走 ``normalize_recursion_delay`` 而不是 ``_safe_int``：
                # ST 常用布尔写法 ``"delayUntilRecursion": true``，而
                # ``_safe_int(True, 0)`` 返回 0（布尔被当成非法值）。于是这类
                # 条目会漏过排除、进入补扫并把原本正确的 ``delay_unreleased``
                # 覆写成误导性的 ``delay_initial``（P2-2）。
                if normalize_recursion_delay(entry.get("delayUntilRecursion")) > 0:
                    continue
                current_token = (str(candidate["book_id"]), str(candidate["uid"]))
                # 同主循环：向量查表走 vector_key，诊断仍用原 UID。
                vector_token = (
                    str(candidate["book_id"]),
                    str(candidate.get("vector_key") or ""),
                )
                current_index = candidate_index
                matched, score, hit_keys = entry_matches(
                    entry, sweep_text, rng=rng,
                    default_case_sensitive=default_case_sensitive,
                    default_whole_words=default_whole_words,
                    recursion_level=0,
                    current_recursion_delay_level=0,
                    check_probability=False,
                    pre_normalized=True,
                    miss_sink=miss_sink,
                    invalid_regex_sink=invalid_regex_sink,
                    text_folded=sweep_folded,
                    macro_user=macro_user,
                    macro_char=macro_char,
                    vector_similarity=(
                        vector_hits.get(vector_token) if vector_hits else None
                    ),
                )
                current_token = None
                current_index = None
                if matched:
                    # P3-1：补扫命中同样算「被评估过的条目」，否则
                    # 「常规 0 命中 + 补扫命中」时会出现 ``scanned_count``
                    # 小于 ``len(activated)`` 的荒谬恒等式破裂。``pass_index``
                    # 只用于面板诊断，与主循环同口径。
                    evaluated_ids.add(candidate_index)
                    scored = {**candidate, "score": score, "hit_keys": hit_keys}
                    if miss_report is not None:
                        scored["pass_index"] = current_pass
                    extra_batch.append(scored)
            if extra_batch:
                # 走与主循环完全相同的管线；不推进递归（补扫只负责凑够条数）。
                _accept_batch(
                    extra_batch,
                    allow_recursion_emit=False,
                    activated_by="min_activations",
                )

    # Final presentation order for the single injected block. ``order`` ascends
    # because ST sorts descending and then prepends each entry.
    activated.sort(key=prompt_order_key)

    if miss_report is not None:
        # A token that activated must not linger as "blocked" just because an
        # earlier sweep recorded a reason for it.
        #
        # 按 source_index 精确匹配再删：同一本书里若有两条同 uid 的条目，
        # 裸 pop((book_id, uid)) 会把另一条（可能真的没命中）的记录一起抹掉，
        # 让候选数 / 激活数 / 未命中数的恒等式对不上（P2-4）。
        for item in activated:
            token = (str(item["book_id"]), str(item["uid"]))
            record = miss_report.get(token)
            if record is not None and record.get("source_index") == _source_index(item):
                miss_report.pop(token, None)

    return {
        "activated": activated,
        "passes": passes,
        "budget_chars_used": budget_used,
        "budget_overflowed": budget_overflowed,
        "scanned_count": len(evaluated_ids),
        "activated_groups": sorted(activated_groups),
        # Total candidates built from the enabled books. The first sweep
        # evaluates every one of them (nothing is skipped yet), so this is the
        # "entries actually evaluated" figure the test panel reports. It is not
        # ``scanned_count``: that only counts entries whose keywords matched.
        "candidate_count": len(candidates),
    }
