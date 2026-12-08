"""r13 全量审核修复的回归（v0.6.1）。

覆盖四类：

1. **超长数字串**：CPython 3.11+ 限制 4300 位十进制串转 ``int``，
   ``{{newline::999…}}`` 早期会抛 ``ValueError`` —— 在 Hook 关键路径上等于
   整轮注入归零。
2. **孤立未闭合 ``{{``**：早期实现遇首个未闭合就终止扫描，导致其后的注释、
   时间宏与 ``{{trim}}`` 全部失效，且作者注释原样进入 prompt。
3. **UTC 偏移分钟数**：``UTC+5:99`` / ``UTC+5.999`` 早期被静默进位成
   用户根本没写的时刻。
4. **两处结构防线**：向量缓存清理不得误删临时损坏书；设置弹窗的迟到回调
   不得改写新弹窗的共享运行态。
"""
from __future__ import annotations

import re
import unittest
from datetime import datetime, timezone
from pathlib import Path

from core.macros import (
    MAX_REPEAT_COUNT,
    _iter_top_level_macros,
    _parse_repeat_count,
    expand_render_macros,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 2, 0, 0, 0, tzinfo=timezone.utc)


def expand(text: str, **kwargs) -> str:
    kwargs.setdefault("user_name", "Alice")
    kwargs.setdefault("char_name", "Bob")
    kwargs.setdefault("now", NOW)
    return expand_render_macros(text, **kwargs)


# ---------------------------------------------------------------------------
# 1. 超长数字串
# ---------------------------------------------------------------------------


class RepeatCountLengthGuardTests(unittest.TestCase):
    def test_long_digit_string_does_not_raise(self):
        for digit in ("9", "0"):
            with self.subTest(digit=digit):
                arg = digit * 5000
                self.assertEqual(_parse_repeat_count(arg), MAX_REPEAT_COUNT if digit == "9" else 0)

    def test_expand_long_digit_string_does_not_raise(self):
        # 修复前：ValueError: Exceeds the limit (4300 digits) for integer string conversion
        self.assertEqual(expand("{{newline::" + "9" * 5000 + "}}"), "\n" * MAX_REPEAT_COUNT)
        self.assertEqual(expand("{{space::" + "0" * 5000 + "}}"), "")

    def test_leading_zeros_are_stripped_before_length_check(self):
        # 5001 个字符但有效数字只有 1 位：不能被当成「超长」直接截到上限。
        self.assertEqual(_parse_repeat_count("0" * 5000 + "3"), 3)
        self.assertEqual(expand("{{newline::" + "0" * 5000 + "3}}"), "\n\n\n")

    def test_normal_values_unchanged(self):
        self.assertEqual(_parse_repeat_count(None), 1)
        self.assertEqual(_parse_repeat_count("  "), 1)
        self.assertEqual(_parse_repeat_count("0"), 0)
        self.assertEqual(_parse_repeat_count("00000000005"), 5)
        self.assertEqual(_parse_repeat_count("99999"), MAX_REPEAT_COUNT)


# ---------------------------------------------------------------------------
# 2. 孤立未闭合 {{ }} 不再中断扫描
# ---------------------------------------------------------------------------


class UnclosedBraceTests(unittest.TestCase):
    TEXT = "注意：模板以 {{ 开头\n{{// 内部备注}}\n时间：{{time}}\nX  {{trim}}  Y"

    def test_later_macros_still_expand(self):
        out = expand(self.TEXT)
        # 孤立 ``{{`` 本身作为普通文本保留，但后续宏不得再被它拖死。
        self.assertIn("模板以 {{ 开头", out)
        self.assertNotIn("{{//", out)
        self.assertNotIn("{{time}}", out)
        self.assertNotIn("{{trim}}", out)
        self.assertIn("时间：00:00", out)
        self.assertIn("XY", out)

    def test_comment_is_still_stripped(self):
        out = expand(self.TEXT)
        self.assertNotIn("内部备注", out)

    def test_iter_keeps_scanning_after_stray_open(self):
        produced = [inner for _s, _e, inner in _iter_top_level_macros("{{ x\n{{time}}")]
        self.assertEqual(produced, ["time"])

    def test_unclosed_only_text_is_left_alone(self):
        for text in ("{{", "{{a", "a {{ b", "end }} only"):
            with self.subTest(text=text):
                self.assertEqual(expand(text), text)

    def test_nesting_still_yields_only_outermost(self):
        produced = list(_iter_top_level_macros("{{a::{{b}}::c}}"))
        self.assertEqual([(s, e) for s, e, _i in produced], [(0, 15)])

    def test_many_stray_opens_stay_linear(self):
        # 栈式单趟扫描：2 万个孤立 {{ 不应有可感知开销。
        self.assertEqual(expand("{{" * 20000), "{{" * 20000)


# ---------------------------------------------------------------------------
# 3. UTC 偏移的分钟校验
# ---------------------------------------------------------------------------


class UtcOffsetMinuteTests(unittest.TestCase):
    def test_invalid_minutes_keep_macro_text(self):
        for spec in ("UTC+5:99", "UTC+0:60", "UTC-0:99", "UTC+5.999"):
            with self.subTest(spec=spec):
                text = "{{time::" + spec + "}}"
                self.assertEqual(expand(text), text)

    def test_valid_offsets_still_work(self):
        self.assertEqual(expand("{{time::UTC+5:59}}"), "05:59")
        self.assertEqual(expand("{{time::UTC+5.5}}"), "05:30")
        self.assertEqual(expand("{{time::UTC+8}}"), "08:00")
        self.assertEqual(expand("{{time::UTC-5}}"), "19:00")

    def test_out_of_range_hours_still_rejected(self):
        for spec in ("UTC+15", "UTC-15", "UTC+14:30"):
            with self.subTest(spec=spec):
                text = "{{time::" + spec + "}}"
                self.assertEqual(expand(text), text)


# ---------------------------------------------------------------------------
# 4. 结构防线（源码级）
# ---------------------------------------------------------------------------


class VectorPruneGuardTests(unittest.TestCase):
    """`prune_missing` 必须把磁盘上仍存在的书也算作存活。"""

    def setUp(self):
        self.src = (ROOT / "main.py").read_text(encoding="utf-8")

    def test_prune_missing_considers_books_dir(self):
        index = self.src.index("vector_store.prune_missing(")
        window = self.src[max(0, index - 1200):index]
        self.assertIn("books_dir", window, "prune_missing 前应先读 books_dir 兜底")
        self.assertIn('glob("*.json")', window, "存活集应并入 books/*.json 的文件名")
        self.assertIn("valid_ids", self.src[index:index + 120])

    def test_prune_missing_uses_precomputed_set(self):
        # 直接传生成器的旧写法会把「临时损坏书」误判成已删除。
        self.assertNotIn(
            "prune_missing(\n            str(item.get(\"id\") or \"\") for item in self.store.list_books()\n        )",
            self.src,
        )


class VectorPanelSharedStateTests(unittest.TestCase):
    """设置弹窗切换时，`state.vectorBuilding` 不能被旧弹窗的迟到回调覆盖。"""

    def setUp(self):
        self.js = (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")

    def test_modal_stops_vector_polling_on_open(self):
        start = self.js.index("function modal(html, mount, options) {")
        head = self.js[start:start + 600]
        self.assertIn("stopVectorPolling()", head)
        self.assertLess(
            head.index("stopVectorPolling()"),
            head.index("++modalOpenSeq"),
            "必须在递增令牌之前复位轮询，否则新弹窗会继承旧值",
        )

    def test_late_success_callback_does_not_touch_shared_state(self):
        # 修复后只有两处写 false：stopVectorPolling() 与 catch 分支。
        self.assertEqual(
            self.js.count("state.vectorBuilding = false;"),
            2,
            "成功分支不应再改 state.vectorBuilding（会覆盖新弹窗的运行态）",
        )


class ReadmeDriftTests(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / "README.md").read_text(encoding="utf-8")

    def test_entry_table_columns_match_ui(self):
        i18n = (ROOT / "views" / "worldinfo" / "i18n.js").read_text(encoding="utf-8")
        columns = re.findall(r'"entries\.col\.(\w+)":', i18n.split('en: {')[0])
        self.assertEqual(columns, ["state", "title", "keys", "order", "actions"])
        self.assertNotIn("插入位置、启用状态", self.text)

    def test_default_scope_is_rendered_in_webui(self):
        js = (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")
        start = js.index('<div class="settings-grid">')
        end = js.index("</div>\n      </div>", start)
        fragment = js[start:end]
        self.assertIn('"default_scope_mode"', fragment)
        self.assertIn("scopeListCard", fragment)
        # README 不能再说这两项「只能在原生配置页修改」。
        self.assertNotIn("`default_scope_umos`）在 AstrBot 原生插件配置页修改", self.text)

    def test_data_tree_lists_vectors_dir(self):
        self.assertIn("├── vectors/", self.text)


if __name__ == "__main__":
    unittest.main()
