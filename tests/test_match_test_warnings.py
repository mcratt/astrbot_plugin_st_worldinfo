"""Match-test response shape regressions found during audit.

F2: a key that fails to compile as a regex still falls back to literal matching
and may *activate*. Such an entry is removed from ``miss_report``, so resolving
titles only from ``set(miss_report)`` degraded its warning title to
``条目 <uid>`` — exactly the case the warnings list exists for.
"""
from __future__ import annotations

import asyncio
import copy
import random
import unittest

from core.storage import DEFAULT_SETTINGS

from tests.match_test_support import FakeRequest, load_plugin_module, make_logger


_module = load_plugin_module()


def _book(entries, book_id="b1"):
    return {
        "id": book_id,
        "name": book_id,
        "enabled": True,
        "format": "st",
        "scope": {"mode": "global", "target_umos": []},
        "entries": [{"uid": str(i), "data": data} for i, data in enumerate(entries)],
    }


def _snapshot(books, text, settings=None):
    merged = copy.deepcopy(DEFAULT_SETTINGS)
    if settings:
        merged.update(settings)
    return _module.run_match_test_snapshot(
        books=books,
        text=text,
        settings=merged,
        rng=random.Random(1234),
        book_formats={book["id"]: book["format"] for book in books},
        books_total=len(books),
        entries_total=sum(len(book["entries"]) for book in books),
        skipped_books=[],
        forced_disabled_books=[],
        blocked_limit=50,
    )


class WarningTitleTests(unittest.TestCase):
    """F2：warnings 里的标题必须解析到真实 comment，即使条目已激活。"""

    def test_activated_entry_keeps_its_real_title_in_warnings(self):
        books = [_book([{
            "uid": 0,
            "comment": "龙族设定",
            "key": ["/[/i"],
            "content": "正文",
        }])]
        result = _snapshot(books, "看 /[/i 这里")

        self.assertEqual(len(result["activated"]), 1)
        self.assertEqual(result["activated"][0]["title"], "龙族设定")
        self.assertEqual(len(result["warnings"]), 1)
        self.assertEqual(result["warnings"][0]["title"], "龙族设定")
        self.assertEqual(result["warnings"][0]["keyword"], "/[/i")
        # 已激活的条目不该同时出现在未生效列表里
        self.assertEqual(result["blocked"], [])

    def test_blocked_entry_keeps_its_real_title_in_warnings(self):
        """未命中那一路本来就能查到标题，这里锁定它没被新逻辑弄坏。"""
        books = [_book([{
            "uid": 0,
            "comment": "龙族设定",
            "key": ["/[/i"],
            "content": "正文",
        }])]
        result = _snapshot(books, "无关文本")

        self.assertEqual(result["activated"], [])
        self.assertEqual(len(result["warnings"]), 1)
        self.assertEqual(result["warnings"][0]["title"], "龙族设定")
        self.assertEqual(result["blocked"][0]["reason"], "invalid_regex")
        self.assertEqual(result["blocked"][0]["title"], "龙族设定")

    def test_warning_carries_book_name(self):
        books = [_book([{"uid": 0, "key": ["/[/i"], "content": "正文"}], book_id="b1")]
        books[0]["name"] = "我的世界书"
        result = _snapshot(books, "看 /[/i 这里")
        self.assertEqual(result["warnings"][0]["book"], "我的世界书")


class SkippedBookReasonTests(unittest.TestCase):
    """G1：损坏书必须与「文件不存在」区分，否则用户会去重新导入。"""

    def setUp(self):
        import tempfile
        from pathlib import Path

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "worldinfo"
        self.store = _module.WorldInfoStore(self.root, logger=make_logger())
        self.plugin = object.__new__(_module.Main)
        self.plugin.store = self.store
        self.plugin.logger = make_logger()
        self.plugin._match_test_busy = False
        self.plugin._match_test_task = None

    def _call(self, payload):
        _module.request = FakeRequest(payload)
        return asyncio.run(self.plugin.api_test())

    def test_damaged_book_is_reported_as_damaged(self):
        (self.root / "books" / "broken.json").write_text("{", encoding="utf-8")
        self.store.list_books()
        result = self._call({"text": "甲", "book_ids": ["broken"]})
        self.assertEqual(result["skipped_books"][0]["reason"], "damaged")

    def test_missing_book_is_still_reported_as_missing(self):
        result = self._call({"text": "甲", "book_ids": ["nope"]})
        self.assertEqual(result["skipped_books"][0]["reason"], "missing")


if __name__ == "__main__":
    unittest.main()
