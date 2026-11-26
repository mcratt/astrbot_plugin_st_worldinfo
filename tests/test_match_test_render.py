"""Byte-parity tests for the extracted dynamic-context renderer.

`render_dynamic_context()` replaced an inline block inside
`Main.inject_world_info()`. These tests pin the exact bytes so the extraction
cannot silently change what is injected, and so the match-test panel can reuse
the same function without drifting from the live hook.
"""
from __future__ import annotations

import unittest
from pathlib import Path

from tests.match_test_support import load_plugin_module


def _legacy_render(activated, settings, entry_label):
    """The pre-0.3.9 inline implementation, kept verbatim as the reference.

    Copied from `main.py` before the helper existed. Do not "fix" it: the whole
    point is that the helper must reproduce these bytes exactly.
    """
    activated_lines: list[str] = []
    for item in activated:
        entry = item["entry"]
        content = str(item.get("clean_content") or entry.get("content") or "").strip()
        if not content:
            continue
        if settings.get("show_source_tags", True):
            title = entry_label(entry).replace('"', "'")
            book_name = str(item.get("book_name", "")).replace('"', "'")
            activated_lines.append(f'<world_info book="{book_name}" entry="{title}">\n{content}\n</world_info>')
        else:
            activated_lines.append(content)
    if not activated_lines:
        return activated_lines, ""
    dynamic_context = (
        "<sillytavern_world_info>\n"
        "以下是本轮根据对话内容触发的世界书设定。请将其作为背景事实和剧情约束使用；"
        "除非世界书正文明确说明，不要向用户解释这些设定来自世界书。\n\n"
        + "\n\n".join(activated_lines)
        + "\n</sillytavern_world_info>"
    )
    return activated_lines, dynamic_context


def _item(book_name, uid, content, title=None):
    entry = {"content": content}
    if title is not None:
        entry["comment"] = title
    return {
        "book_id": book_name,
        "book_name": book_name,
        "uid": uid,
        "entry": entry,
        "clean_content": content.strip(),
    }


class RenderHelperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_plugin_module()
        cls.render = staticmethod(cls.module.render_dynamic_context)

    def assert_parity(self, activated, show_source_tags):
        settings = {"show_source_tags": show_source_tags}
        expected_lines, expected_block = _legacy_render(activated, settings, self.module._entry_label)
        lines, block = self.render(activated, show_source_tags=show_source_tags)
        self.assertEqual(lines, expected_lines)
        self.assertEqual(block, expected_block)
        return lines, block

    def test_source_tags_enabled_matches_legacy_bytes(self):
        activated = [_item("书A", "1", "正文一", title="标题一")]
        lines, block = self.assert_parity(activated, True)
        self.assertTrue(block.startswith("<sillytavern_world_info>\n"))
        self.assertTrue(block.endswith("\n</sillytavern_world_info>"))
        self.assertIn('<world_info book="书A" entry="标题一">\n正文一\n</world_info>', block)

    def test_source_tags_disabled_matches_legacy_bytes(self):
        activated = [_item("书A", "1", "正文一", title="标题一")]
        lines, block = self.assert_parity(activated, False)
        self.assertEqual(lines, ["正文一"])
        self.assertNotIn("<world_info", block)

    def test_multiple_entries_keep_order_and_blank_line_separator(self):
        activated = [
            _item("书A", "1", "第一", title="T1"),
            _item("书B", "2", "第二", title="T2"),
            _item("书C", "3", "第三", title="T3"),
        ]
        lines, block = self.assert_parity(activated, True)
        self.assertEqual(len(lines), 3)
        self.assertIn("\n\n".join(lines), block)
        first = block.index("第一")
        second = block.index("第二")
        third = block.index("第三")
        self.assertLess(first, second)
        self.assertLess(second, third)

    def test_double_quotes_become_single_quotes(self):
        """Only the *inner* quotes are replaced; the tag's own quotes stay."""
        activated = [_item('书"引号"', "1", "正文", title='标"题"')]
        lines, block = self.assert_parity(activated, True)
        self.assertIn("book=\"书'引号'\"", block)
        self.assertIn("entry=\"标'题'\"", block)
        self.assertNotIn('"书"引号""', block)

    def test_blank_content_is_skipped(self):
        activated = [
            _item("书A", "1", "   \n\t ", title="空"),
            _item("书A", "2", "有内容", title="有"),
        ]
        lines, block = self.assert_parity(activated, True)
        self.assertEqual(len(lines), 1)
        self.assertNotIn("空", block)

    def test_empty_result_returns_empty_block(self):
        lines, block = self.render([], show_source_tags=True)
        self.assertEqual(lines, [])
        self.assertEqual(block, "")

    def test_all_blank_returns_empty_block(self):
        activated = [_item("书A", "1", "", title="空")]
        lines, block = self.render(activated, show_source_tags=True)
        self.assertEqual(lines, [])
        self.assertEqual(block, "")

    def test_clean_content_takes_precedence_over_entry_content(self):
        item = _item("书A", "1", "原始", title="T")
        item["clean_content"] = "清洗后"
        lines, _block = self.render([item], show_source_tags=True)
        self.assertIn("清洗后", lines[0])
        self.assertNotIn("原始", lines[0])

    def test_falls_back_to_entry_content_without_clean_content(self):
        item = _item("书A", "1", "备用", title="T")
        item.pop("clean_content")
        lines, _block = self.render([item], show_source_tags=True)
        self.assertIn("备用", lines[0])

    def test_block_is_empty_exactly_when_lines_are(self):
        cases = [
            [],
            [_item("书A", "1", "", title="空")],
            [_item("书A", "1", "有", title="有")],
        ]
        for case in cases:
            lines, block = self.render(case, show_source_tags=True)
            self.assertEqual(bool(lines), bool(block), case)

    def test_hook_and_test_share_one_function(self):
        """Static guard: the hook must call the helper, not re-implement it."""
        module_file = self.module.__file__
        source = Path(module_file).read_text(encoding="utf-8") if module_file else ""
        self.assertIn("def render_dynamic_context(", source)
        # The hook uses the helper directly; no inline duplicated block remains.
        self.assertEqual(source.count("以下是本轮根据对话内容触发的世界书设定"), 1)
        self.assertEqual(source.count("<sillytavern_world_info>"), 1)
        # The old inline assembly must be gone, otherwise the two can drift.
        self.assertNotIn('"\\n</sillytavern_world_info>"', source)


if __name__ == "__main__":
    unittest.main()
