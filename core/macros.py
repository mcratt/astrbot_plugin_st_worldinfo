"""正文渲染侧的无状态 SillyTavern 宏展开与增强骰子引擎。

**模块分层（红线）**：

- 仅依赖标准库与 ``.parser.expand_basic_macros``；
- **只用于正文渲染**（``main.py::render_dynamic_context``），不参与关键词匹配。
  ``core/matcher.py`` 仍只从 ``core/parser.py`` 导入 ``expand_basic_macros``，
  关键词侧只展开 ``{{user}}`` / ``{{char}}``——把 ``{{random}}`` / ``{{roll}}``
  引入关键词匹配会让「同一句话匹配结果随机」，那是不可接受的。
- 所有外部输入（时间、随机数生成器、确定性种子）都由参数注入，因此单元测试与
  匹配测试面板（带 ``seed``）可 100% 复现。

**为什么需要这个模块**：``{{user}}`` / ``{{char}}`` 之外的无状态宏（时间、随机、
骰子、排版）在 ``parser`` 里没有位置——它们只在「渲染给模型看的正文」时有意义。
放进 ``parser`` 会让 `matcher` 也能调到，违反上面的红线。
"""
from __future__ import annotations

import hashlib
import random
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from .parser import expand_basic_macros

# ---------------------------------------------------------------------------
# 安全上限（防恶意条目制造超大字符串或 CPU 卡顿）
# ---------------------------------------------------------------------------
MAX_REPEAT_COUNT = 20
"""``{{newline::N}}`` / ``{{space::N}}`` 的重复上限。"""

MAX_DICE_EXPR_LEN = 128
"""整条骰子表达式的字符上限。"""

MAX_DICE_TERMS = 16
"""``2d6+1d4-3`` 这类多项组合的项数上限。"""

MAX_DICE_COUNT = 100
"""单个骰子项最多投几颗。"""

MAX_DICE_SIDES = 10000
"""单颗骰子的面数上限。"""

MAX_EXPLODE_EXTRA = 100
"""爆炸骰（``2d6!``）的追加投掷次数上限，防止 ``1d1!`` 死循环。"""

MAX_FLAT_BONUS = 10_000_000
"""纯整数修正值（``2d6+999`` 里的 999）的绝对值上限。"""

MAX_MACRO_PASSES = 4
"""无状态宏的分发轮数上限。

**为什么需要多轮**：``{{random::{{roll::1d6}}::固定}}`` 在第一轮里 ``random``
抽中 ``"{{roll::1d6}}"``，此时内层宏还没有被展开——单轮扫描会把它原样留在
输出里，得到一个**半展开**的结果（比完全不展开更糟：用户既没拿到骰子点数，
也看不到原始宏文本）。

四轮足以覆盖真实的嵌套深度（``{{random::a::{{random::b::{{random::c::d}}}}}}``
需要 3 轮），同时保证是**有界**的，不会因为恶意构造而无限循环。

注意：``{{user}}`` / ``{{char}}`` **不参与**多轮，它们在所有轮次结束后才做
唯一一次替换——这是防止不可信昵称注入的关键（见 ``expand_render_macros``）。
"""

_WEEKDAYS_EN = (
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
)
_WEEKDAYS_SHORT_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS_EN = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
_MONTHS_SHORT_EN = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)

# 时间宏接受的 UTC 偏移：UTC+8 / UTC-5 / UTC+5.5 / UTC+05:30
#
# ``re.ASCII`` 让 ``\d`` 只认 0-9：``\d`` 默认匹配 Unicode 的 ``Nd`` 类字符
# （``١٠`` / ``１２``），虽然它们恰好能被 ``int()`` 解析，但口径应当与
# ``_parse_repeat_count`` / ``eval_dice_expression`` 的 ``isascii()`` 判定一致。
_UTC_OFFSET_RE = re.compile(
    r"^UTC\s*([+-])\s*(\d{1,2})(?:(?::(\d{2}))|(?:\.(\d+)))?$",
    re.IGNORECASE | re.ASCII,
)

# Moment.js 常用 token（``[...]`` 是原样字面量）。
#
# **顺序至关重要：必须最长优先**。若把 ``MM`` 写在 ``MMM`` 前面，
# ``MMM`` 会被拆成 ``MM`` + ``M`` 得到 ``1212``（月份 12 重复两遍）。
# 同理 ``dddd`` 必须在 ``ddd`` 前、``YYYY`` 在 ``YY`` 前。
_DATETIME_TOKEN_RE = re.compile(
    r"\[([^\]]*)\]"
    r"|YYYY|YY"
    r"|MMMM|MMM|MM|M"
    r"|DD|D"
    r"|HH|H|hh|h"
    r"|mm|m"
    r"|ss|s"
    r"|dddd|ddd"
    r"|A|a"
)

# 骰子项：可选数量 + d/D + 面数 + 单个可选修饰。
#
# ⚠️ **修饰符是互斥的**（``kh``/``kl``/``dh``/``dl``/``k``/``l`` 一组、
# ``adv``/``dis`` 一组、``!`` 单独一组，三组只能选一个）。
# ``4d6kh3!`` 与 ``2d6!kh1`` 都不匹配 → 返回 ``None`` → 宏原样保留。
# 这是刻意的简化：同时「保留高位 + 爆炸」在 D&D 里没有标准语义，
# 与其自创一套规则不如明确不支持。
# ``re.ASCII``：同 ``_UTC_OFFSET_RE``，只认 ASCII 十进制数字。
_DICE_TERM_RE = re.compile(
    r"^(\d*)[dD](\d+)(?:(kh|kl|dh|dl|k|l)(\d+)|(adv|dis)|(!))?$",
    re.IGNORECASE | re.ASCII,
)

# 拆项：可选正负号 + 非正负号内容
_DICE_TOKEN_RE = re.compile(r"[+-]?[^+-]+")


# ---------------------------------------------------------------------------
# {{ ... }} 深度配对扫描（替代正则）
# ---------------------------------------------------------------------------
#
# **为什么不能用正则**：``{{random::{{user}}赢了::{{char}}赢了}}`` 里，非贪婪
# ``\{\{(.*?)\}\}`` 会停在**内层**宏的 ``}}`` 上，只吃到 ``{{random::{{user}}``。
# 正则无法做括号配对，所以必须手写扫描。
#
# 下面这组函数是整个模块的地基：注释剥离、``random``/``pick`` 外层匹配、
# ``::`` 切分全都走它，从而天然支持任意层嵌套。


def _iter_top_level_macros(text: str):
    """依次产出 ``(start, end, inner)``，其中 ``inner`` 是 ``{{`` 与 ``}}`` 之间的内容。

    ``end`` 是配对的 ``}}`` **之后**的下标，便于直接切片替换。

    **孤立的未闭合 ``{{`` 必须跳过，不能让扫描就此终止。** 正文里写一句
    「模板以 ``{{`` 开头」是很常见的事；早期实现一遇到找不到配对就 ``return``，
    于是其后的 ``{{// 注释}}`` / ``{{time}}`` / ``{{trim}}`` 全部失效，连作者
    注释都原样漏给模型。用栈做单趟扫描即可天然跳过（没等到 ``}}`` 的 ``{{``
    只是留在栈里），且是严格 $O(N)$ —— 不能改成「未闭合就 ``i += 2`` 继续」，
    那种写法会在大量未闭合 ``{{`` 时退化成 $O(N^2)$。

    产出按 ``}}`` 的闭合位置升序，且只产出**最外层**宏（内层记录在外层闭合时
    被丢弃），因此调用方可以安全地按 ``cursor`` 顺序切片拼接。
    """
    stack: list[int] = []
    matched: list[tuple[int, int]] = []
    i = 0
    n = len(text)
    while i < n - 1:
        pair = text[i:i + 2]
        if pair == "{{":
            stack.append(i)
            i += 2
            continue
        if pair == "}}":
            if stack:
                start = stack.pop()
                end = i + 2
                # 外层宏吞掉内层：只保留最外层，避免同一段文本被替换两次。
                while matched and matched[-1][0] > start:
                    matched.pop()
                matched.append((start, end))
            i += 2
            continue
        i += 1
    for start, end in matched:
        yield start, end, text[start + 2:end - 2]


def _split_top_level(text: str, sep: str) -> list[str]:
    """按 ``sep`` 切开，但**忽略嵌套宏内部**的分隔符。

    ``{{random::{{user}}赢了::{{char}}赢了}}`` 的 inner 是
    ``random::{{user}}赢了::{{char}}赢了``，按 ``::`` 切分必须得到 3 段
    （``random`` / ``{{user}}赢了`` / ``{{char}}赢了``）。若直接 ``str.split``，
    内层宏里若含 ``::`` 就会被误切。
    """
    parts: list[str] = []
    depth = 0
    buf: list[str] = []
    i = 0
    n = len(text)
    sep_len = len(sep)
    while i < n:
        pair = text[i:i + 2]
        if pair == "{{":
            depth += 1
            buf.append(pair)
            i += 2
            continue
        if pair == "}}" and depth > 0:
            depth -= 1
            buf.append(pair)
            i += 2
            continue
        if depth == 0 and text.startswith(sep, i):
            parts.append("".join(buf))
            buf = []
            i += sep_len
            continue
        buf.append(text[i])
        i += 1
    parts.append("".join(buf))
    return parts


def _strip_comments(text: str) -> str:
    """移除 ``{{// ...}}`` 注释（支持多行、支持内含嵌套宏）。

    注释体里的内容**一律丢弃**，包括其中的 ``{{roll::1d6}}``——这正是阶段 1
    存在的理由：被注释掉的宏不该执行，也不该把残渣漏给模型看。
    """
    if "{{//" not in text and "{{" not in text:
        return text
    out: list[str] = []
    cursor = 0
    for start, end, inner in _iter_top_level_macros(text):
        if not inner.lstrip().startswith("//"):
            continue
        out.append(text[cursor:start])
        cursor = end
    out.append(text[cursor:])
    return "".join(out)


# ---------------------------------------------------------------------------
# 增强骰子引擎
# ---------------------------------------------------------------------------


def eval_dice_expression(expr: str, rng: random.Random | None = None) -> int | None:
    """求值骰子表达式；非法或越界时返回 ``None``（调用方据此原样保留宏文本）。

    支持（``kh``/``dl``/``adv``/``!`` 等是本插件扩展，**非 ST 原生语法**）：

    - 标准与组合：``d20``、``2d6+3``、``2d6 + 1d4 - 1``
    - 保留/丢弃：``4d6kh3``/``4d6k3``、``2d20kl1``/``2d20l1``、``4d6dl1``、``4d6dh1``
    - 优势/劣势：``1d20adv`` / ``1d20dis``（每颗投 2 次取高/低）
    - 爆炸骰：``2d6!``（掷出满点追加投掷，受 ``MAX_EXPLODE_EXTRA`` 保护）

    **修饰符互斥**：``kh``/``kl``/``dh``/``dl``/``k``/``l`` 与 ``adv``/``dis``
    与 ``!`` 三组只能出现一个，``4d6kh3!`` 视为非法并返回 ``None``。

    永不抛异常：任何畸形输入都走返回值 ``None``，因为它的调用点在 Hook 关键
    路径上，一个坏条目不能拖垮整轮对话。
    """
    raw = str(expr or "").strip()
    if not raw or len(raw) > MAX_DICE_EXPR_LEN:
        return None
    compact = re.sub(r"\s+", "", raw)
    if not compact:
        return None

    tokens = _DICE_TOKEN_RE.findall(compact)
    # ``"".join(tokens) != compact`` 说明出现了连续正负号 / 空项等畸形写法
    if not tokens or "".join(tokens) != compact or len(tokens) > MAX_DICE_TERMS:
        return None

    gen = rng if rng is not None else random
    total = 0

    for tok in tokens:
        sign = 1
        body = tok
        if body[:1] in ("+", "-"):
            sign = -1 if body[0] == "-" else 1
            body = body[1:]
        if not body:
            return None

        # 纯整数修正值。
        #
        # **必须同时判 ``isascii()``**：``"²".isdigit()`` 为 True，但
        # ``int("²")`` 直接抛 ``ValueError``。这个函数在 Hook 关键路径上，
        # 有「永不抛异常」的契约（见 docstring），一条正文里写了上标数字的
        # 世界书条目不能让整轮注入归零。（与 ``core/parser.py`` 的 F-6 同源。）
        if body.isascii() and body.isdigit():
            value = int(body)
            if value > MAX_FLAT_BONUS:
                return None
            total += sign * value
            continue

        match = _DICE_TERM_RE.match(body)
        if not match:
            return None

        count_s, sides_s, keep_op, keep_n_s, adv_op, explode = match.groups()
        count = int(count_s) if count_s else 1
        sides = int(sides_s)
        if count < 1 or count > MAX_DICE_COUNT:
            return None
        if sides < 2 or sides > MAX_DICE_SIDES:
            return None

        if adv_op:
            op = adv_op.lower()
            rolls = [
                (max if op == "adv" else min)(
                    gen.randint(1, sides), gen.randint(1, sides)
                )
                for _ in range(count)
            ]
        else:
            rolls = [gen.randint(1, sides) for _ in range(count)]

        if explode:
            # 满点爆炸重投。``extra`` 上限保证即使骰面很小（如 ``2d2!``）
            # 也不会因为反复掷出满点而无限循环。
            extra = 0
            idx = 0
            while idx < len(rolls) and extra < MAX_EXPLODE_EXTRA:
                if rolls[idx] == sides:
                    rolls.append(gen.randint(1, sides))
                    extra += 1
                idx += 1

        if keep_op:
            keep_n = int(keep_n_s)
            op = keep_op.lower()
            ordered = sorted(rolls)
            if op in ("k", "kh"):
                # 保留最高 n 个；n > 数量时全保留（Python 切片天然处理）
                rolls = ordered[-keep_n:] if keep_n > 0 else []
            elif op in ("l", "kl"):
                rolls = ordered[:keep_n]
            elif op == "dl":
                # 丢弃最低 n 个
                rolls = ordered[keep_n:]
            elif op == "dh":
                rolls = ordered[:-keep_n] if keep_n > 0 else ordered

        total += sign * sum(rolls)

    return total


# ---------------------------------------------------------------------------
# 时间与日期
# ---------------------------------------------------------------------------


def _parse_utc_offset(spec: str) -> timezone | None:
    """``UTC+8`` / ``UTC-5`` / ``UTC+5.5`` / ``UTC+05:30`` → ``timezone``。

    非法或超出 ±14 小时返回 ``None``（调用方保留原宏文本）。
    """
    match = _UTC_OFFSET_RE.match(spec.strip())
    if not match:
        return None
    sign_s, hours_s, mins_s, frac_s = match.groups()
    hours = int(hours_s)
    if mins_s:
        minutes = int(mins_s)
    elif frac_s:
        # ``UTC+5.5`` → 30 分。小数写法同样要校验：``UTC+5.999``
        # 会算到 60 分，静默进位成下一小时与本意不符。
        minutes = round(float(f"0.{frac_s}") * 60)
    else:
        minutes = 0
    # 分钟必须 < 60。``UTC+5:99`` 早期会被静默进位成 UTC+6:39 ——
    # 输出一个用户根本没写的时刻，比原样保留宏更糟。
    if minutes >= 60:
        return None
    total_minutes = hours * 60 + minutes
    if total_minutes > 14 * 60:
        return None
    delta = timedelta(minutes=total_minutes if sign_s == "+" else -total_minutes)
    try:
        return timezone(delta)
    except ValueError:
        return None


def _format_moment_datetime(dt: datetime, fmt: str) -> str:
    """按 Moment.js 常用 token 格式化。

    **不用 ``strftime``**：``%-d`` 在 Windows 上直接抛 ``ValueError``，而且
    星期名会随系统 locale 变化（中文 Windows 得到「星期二」、Linux 得到
    ``Tuesday``）。这里全部用确定性查表，跨平台逐字一致。
    """
    hour12 = dt.hour % 12 or 12
    ampm_upper = "AM" if dt.hour < 12 else "PM"
    mapping = {
        "YYYY": f"{dt.year:04d}",
        "YY": f"{dt.year % 100:02d}",
        "MMMM": _MONTHS_EN[dt.month - 1],
        "MMM": _MONTHS_SHORT_EN[dt.month - 1],
        "MM": f"{dt.month:02d}",
        "M": str(dt.month),
        "DD": f"{dt.day:02d}",
        "D": str(dt.day),
        "HH": f"{dt.hour:02d}",
        "H": str(dt.hour),
        "hh": f"{hour12:02d}",
        "h": str(hour12),
        "mm": f"{dt.minute:02d}",
        "m": str(dt.minute),
        "ss": f"{dt.second:02d}",
        "s": str(dt.second),
        "dddd": _WEEKDAYS_EN[dt.weekday()],
        "ddd": _WEEKDAYS_SHORT_EN[dt.weekday()],
        "A": ampm_upper,
        "a": ampm_upper.lower(),
    }

    def _sub(match: re.Match[str]) -> str:
        literal = match.group(1)
        if literal is not None:
            return literal
        token = match.group(0)
        return mapping.get(token, token)

    return _DATETIME_TOKEN_RE.sub(_sub, fmt)


# ---------------------------------------------------------------------------
# 参数解析
# ---------------------------------------------------------------------------


def _parse_repeat_count(arg: str | None) -> int | None:
    """``{{newline}}`` → 1；``{{newline::5}}`` → 5；非法 → ``None``。"""
    if arg is None or not arg.strip():
        return 1
    raw = arg.strip()
    # ``isascii()`` 是必需的：``"²".isdigit()`` 为 True，``int("²")`` 抛
    # ``ValueError``。这条路径上抛异常等于让整轮注入失败，必须降级为
    # 「参数非法 → 原样保留宏」。（与 ``eval_dice_expression`` 同口径。）
    if not (raw.isascii() and raw.isdigit()):
        return None
    # **长度保护**：CPython 3.11+ 默认拒绍转换超过 4300 位的十进制串
    # （``sys.get_int_max_str_digits()``），``int(raw)`` 直接抛
    # ``ValueError: Exceeds the limit ...``。这里只需要知道「比上限大」，
    # 因此先去前导零再按长度判，绝不把超长串交给 ``int()``。
    # 上限只有 20，所以 7 位以上必然是 ``MAX_REPEAT_COUNT``。
    trimmed = raw.lstrip("0")
    if not trimmed:
        return 0
    if len(trimmed) > 6:
        return MAX_REPEAT_COUNT
    return min(int(trimmed), MAX_REPEAT_COUNT)


def _split_choices(inner_body: str) -> list[str]:
    """切分 ``{{random}}`` / ``{{pick}}`` 的候选列表。

    主路径按 ``::`` 切（深度感知）；同时兼容 ST 旧写法 ``{{random:a,b,c}}``
    （单冒号 + 逗号分隔，支持 ``\\,`` 转义字面逗号）。

    **判定顺序不能靠 ``"::" in inner_body``**：旧写法里嵌套一个双冒号宏
    （``{{random:{{roll::1d6}},固定}}``）时，命中的是**内层**的 ``::``，
    于是整串被当成唯一候选项返回，``random`` 等于没抽签（实测输出
    ``"1,固定"``）。必须真按顶层切一次，切出多段才算 ``::`` 写法。
    """
    parts = _split_top_level(inner_body, "::")
    if len(parts) > 1:
        return parts
    return _split_top_level_commas(inner_body)


def _split_top_level_commas(text: str) -> list[str]:
    """按顶层逗号切分，跳过嵌套宏内部的逗号，并支持 ``\\,`` 转义。

    不能退回 ``re.split(r"(?<!\\),", ...)``：它对嵌套深度一无所知，
    ``{{random:{{random::a,b}},c}}`` 会被内层的逗号切成碎片。转义只在
    顶层还原，避免改写下层宏内部的字面量。
    """
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "\\" and text[i + 1:i + 2] == ",":
            if depth == 0:
                buf.append(",")
            else:
                buf.append("\\,")
            i += 2
            continue
        pair = text[i:i + 2]
        if pair == "{{":
            depth += 1
            buf.append(pair)
            i += 2
            continue
        if pair == "}}" and depth > 0:
            depth -= 1
            buf.append(pair)
            i += 2
            continue
        if text[i] == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(text[i])
        i += 1
    parts.append("".join(buf))
    return parts


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def expand_render_macros(
    text: str,
    *,
    user_name: str = "",
    char_name: str = "",
    rng: random.Random | None = None,
    now: datetime | None = None,
    pick_seed: str = "",
) -> str:
    """展开正文渲染阶段支持的全部无状态 ST 宏。

    **管线顺序**（顺序本身就是安全设计）：

    1. **剥离注释** ``{{// ...}}``——被注释掉的宏既不执行也不泄露。
    2. **有界多轮分发**无状态宏（时间 / 日期 / 随机 / 骰子 / 排版），最多
       ``MAX_MACRO_PASSES`` 轮，直到不再变化。多轮是为了让
       ``{{random::{{roll::1d6}}::固定}}`` 这类嵌套真正展开，而不是留下
       半展开的残骸。
    3. **应用 ``{{trim}}``**——清理紧邻前后的空白与换行。
    4. **最后唯一一次展开 ``{{user}}`` / ``{{char}}``**。

    第 4 步放最后、且**不参与多轮**，是安全要求而不是风格：``user_name`` 在
    生产 Hook 里来自群聊昵称（完全不可信）。若它参与任何一轮扫描，昵称设成
    ``{{roll::100d100}}`` 就会被当成宏执行。放在最后单次替换、替换结果不再
    回扫，天然零二次注入。

    同时这也支持最常用的嵌套——``{{random::{{user}}赢了::{{char}}赢了}}``
    在阶段 2 抽中 ``"{{user}}赢了"``，阶段 4 再展开成真实昵称。
    """
    if not text or "{{" not in text:
        return text

    # ---- 阶段 1：注释 ----
    result = _strip_comments(text)
    if "{{" not in result:
        return result

    gen = rng if rng is not None else random
    current_dt = now if now is not None else datetime.now().astimezone()
    # 单个正文内多个 ``{{pick}}`` 的出现序号要跨轮累加，否则每轮都从头计数，
    # 会导致「同一段正文里的两个 pick 总是选同一项」。
    pick_counter = [0]

    # ---- 阶段 2 + 3：有界多轮分发，每轮末尾应用 trim ----
    for _ in range(MAX_MACRO_PASSES):
        before = result
        result = _expand_stateless_pass(
            result,
            gen=gen,
            current_dt=current_dt,
            pick_seed=pick_seed,
            pick_counter=pick_counter,
        )
        if "{{" not in result:
            break
        result = _apply_trim(result)
        if result == before:
            # 没有进展（含「剩下的都是不认识的宏」）就停，不必白跑剩余轮次
            break

    # ---- 阶段 4：最后展开 {{user}} / {{char}}（唯一一次，不再回扫） ----
    return expand_basic_macros(
        result, user_name=user_name, char_name=char_name, escape_for_regex=False
    )


def _expand_stateless_pass(
    text: str,
    *,
    gen: Any,
    current_dt: datetime,
    pick_seed: str,
    pick_counter: list[int],
) -> str:
    """一次配对扫描，展开所有认识的**无状态**宏（不含 ``user`` / ``char``）。

    不认识的宏（``{{description}}`` / ``{{getvar::x}}``）原样保留。
    """
    pieces: list[str] = []
    cursor = 0
    for start, end, inner in _iter_top_level_macros(text):
        replacement, new_counter = _expand_one(
            inner,
            gen=gen,
            current_dt=current_dt,
            pick_seed=pick_seed,
            pick_counter_ref=pick_counter,
        )
        pick_counter[0] = new_counter
        if replacement is None:
            continue
        pieces.append(text[cursor:start])
        pieces.append(replacement)
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _apply_trim(text: str) -> str:
    """把 ``{{trim}}`` 连同紧邻前后的空白与换行一起删掉。

    必须基于配对扫描（而不是 ``re.sub``）：``{{trim}}`` 前后可能紧贴着
    另一个刚被替换出来的内容，也可能与被注释掉的部分相邻。
    """
    out: list[str] = []
    cursor = 0
    for start, end, inner in _iter_top_level_macros(text):
        if inner.strip().lower() != "trim":
            continue
        # 向前吞掉已产出的尾部空白
        while out and out[-1] and out[-1][-1] in " \t\r\n":
            trimmed = out[-1].rstrip(" \t\r\n")
            if trimmed:
                out[-1] = trimmed
                break
            out.pop()
        out.append(text[cursor:start].rstrip(" \t\r\n"))
        cursor = end
        # 向后跳过空白
        while cursor < len(text) and text[cursor] in " \t\r\n":
            cursor += 1
    out.append(text[cursor:])
    return "".join(out)


def _expand_one(
    inner: str,
    *,
    gen: Any,
    current_dt: datetime,
    pick_seed: str,
    pick_counter_ref: list[int],
) -> tuple[str | None, int]:
    """展开单个宏的 ``inner`` 内容（已去掉 ``{{`` 与 ``}}``）。

    返回 ``(replacement, pick_counter)``。``replacement`` 为 ``None`` 表示
    「不认识 / 参数非法」，调用方保留原宏文本。
    """
    stripped = inner.strip()
    if not stripped:
        return None, pick_counter_ref[0]
    if stripped.startswith("//"):
        # 阶段 1 已剥离；走到这里说明是嵌套在别处的注释，同样丢掉
        return "", pick_counter_ref[0]

    # 拆出名字与参数。分隔符可以是 ``::`` / 单个 ``:`` / 空白（``{{roll 1d20}}``）。
    name, arg = _split_name_arg(inner)
    name = name.strip().lower()
    if not name:
        return None, pick_counter_ref[0]

    if name == "noop":
        # ``{{noop}}`` → 空串；带参数（``{{noop::x}}``）视为非法，原样保留
        return ("", pick_counter_ref[0]) if arg is None or not arg.strip() else (None, pick_counter_ref[0])

    if name == "newline":
        count = _parse_repeat_count(arg)
        return (("\n" * count, pick_counter_ref[0]) if count is not None
                else (None, pick_counter_ref[0]))

    if name == "space":
        count = _parse_repeat_count(arg)
        return ((" " * count, pick_counter_ref[0]) if count is not None
                else (None, pick_counter_ref[0]))

    if name == "roll":
        if not arg or not arg.strip():
            return None, pick_counter_ref[0]
        rolled = eval_dice_expression(arg, rng=gen)
        return ((str(rolled), pick_counter_ref[0]) if rolled is not None
                else (None, pick_counter_ref[0]))

    if name in ("random", "pick"):
        if arg is None:
            return None, pick_counter_ref[0]
        choices = _split_choices(arg)
        if not choices:
            return None, pick_counter_ref[0]
        if name == "random":
            return gen.choice(choices), pick_counter_ref[0]
        # ``pick`` 确定性选择：同一 ``pick_seed``（书 + 条目 + 轮次）下稳定，
        # 同一正文里的第 N 个 pick 用序号区分，避免全都选同一项。
        counter = pick_counter_ref[0] + 1
        material = f"{pick_seed}:{counter}".encode("utf-8")
        digest = hashlib.blake2b(material, digest_size=8).digest()
        return choices[int.from_bytes(digest, "big") % len(choices)], counter

    if name == "time":
        if arg is None or not arg.strip():
            return current_dt.strftime("%H:%M"), pick_counter_ref[0]
        tz = _parse_utc_offset(arg)
        if tz is None:
            return None, pick_counter_ref[0]
        return current_dt.astimezone(tz).strftime("%H:%M"), pick_counter_ref[0]

    if name in ("isotime", "date", "isodate", "weekday"):
        if arg is not None and arg.strip():
            # 这些宏不接受参数
            return None, pick_counter_ref[0]
        if name == "isotime":
            return current_dt.strftime("%H:%M"), pick_counter_ref[0]
        if name in ("date", "isodate"):
            return current_dt.strftime("%Y-%m-%d"), pick_counter_ref[0]
        return _WEEKDAYS_EN[current_dt.weekday()], pick_counter_ref[0]

    if name == "datetimeformat":
        if not arg or not arg.strip():
            return None, pick_counter_ref[0]
        return _format_moment_datetime(current_dt, arg), pick_counter_ref[0]

    return None, pick_counter_ref[0]


def _split_name_arg(inner: str) -> tuple[str, str | None]:
    """把宏 inner 拆成 ``(名字, 参数)``。

    分隔符支持 ``::``（ST 标准）、单个 ``:`（旧写法）与空白（``{{roll 1d20}}``）。
    名字本身不含嵌套宏，所以直接在**第一个**分隔符处断开即可；参数部分保持
    原样（可能内含嵌套宏，交给后续阶段处理）。

    **必须先 ``lstrip()``**：否则 ``{{ time }}`` / ``{{ roll::1d6 }}`` 会在下标 0
    的空格处断开，得到空宏名 → 当作「不认识」原样保留。``{{trim}}`` 与
    ``{{// 注释}}`` 走的是 ``inner.strip()``，口径必须一致。
    """
    inner = inner.lstrip()
    depth = 0
    i = 0
    n = len(inner)
    while i < n:
        pair = inner[i:i + 2]
        if pair == "{{":
            depth += 1
            i += 2
            continue
        if pair == "}}" and depth > 0:
            depth -= 1
            i += 2
            continue
        if depth == 0:
            if inner.startswith("::", i):
                return inner[:i], inner[i + 2:]
            if inner[i] == ":":
                return inner[:i], inner[i + 1:]
            if inner[i] in " \t\r\n":
                # 空白分隔：``{{roll 1d20}}``
                head = inner[:i]
                tail = inner[i:].strip()
                return head, tail or None
        i += 1
    return inner, None
