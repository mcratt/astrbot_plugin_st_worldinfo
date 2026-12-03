"""审核报告 P1–P3 与性能优化的回归测试。

与 `test_audit_p0_fixes.py` 分开：那里是「数据静默丢失」类缺陷，这里是
契约、交互与性能等价性。
"""
from __future__ import annotations

import json
import random
import re
import string
import tempfile
import threading
import time
import unittest
from pathlib import Path

from core.exporter import group_folder_names, safe_archive_name
from core.matcher import (
    _contains_ascii_word,
    _split_key_string,
    apply_inclusion_groups,
    required_scan_depth,
    scan_worldbooks,
)
from core.storage import WorldInfoStore

# 整词匹配的**旧正则实现**，仅作 OPT-1 的对拍 oracle。
#
# 这两条边界断言原本住在 ``core/matcher.py``，但 0.3.9 改成纯字符串扫描
# （快 47×）后生产代码已完全不用它们。留在生产模块里是负资产：后人 grep
# 「整词匹配怎么做的」时会看到这两行，很容易拿它们拼正则，从而重新引入
# 已优化掉的慢路径。搬到测试里只作对照基准。
_ASCII_WORD_BEFORE = r"(?<![A-Za-z0-9_])"
_ASCII_WORD_AFTER = r"(?![A-Za-z0-9_])"


class TavernOnlyCountTests(unittest.TestCase):
    """BUG-3：`list_books` 的酒馆专用计数必须跟随位置排序开关。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "worldinfo"
        self.store = WorldInfoStore(self.root)

    def _book_with_position_only_entry(self):
        return self.store.add_book({
            "name": "书", "format": "st",
            "entries": [{"uid": "0", "data": {"key": ["甲"], "content": "x", "position": 2}}],
        })

    def test_position_only_entry_counts_as_tavern_only_when_ordering_off(self):
        self._book_with_position_only_entry()
        self.store.save_settings({"respect_position_order": False})
        book = self.store.list_books()[0]
        self.assertEqual(book["tavern_only_count"], 1)

    def test_position_only_entry_is_not_tavern_only_when_ordering_on(self):
        self._book_with_position_only_entry()
        self.store.save_settings({"respect_position_order": True})
        book = self.store.list_books()[0]
        self.assertEqual(book["tavern_only_count"], 0)

    def test_entry_with_real_noop_field_always_counts(self):
        self.store.add_book({
            "name": "书", "format": "st",
            "entries": [{"uid": "0", "data": {"key": ["甲"], "content": "x", "depth": 7}}],
        })
        for enabled in (False, True):
            with self.subTest(respect_position_order=enabled):
                self.store.save_settings({"respect_position_order": enabled})
                self.assertEqual(self.store.list_books()[0]["tavern_only_count"], 1)


class CacheInvalidationTests(unittest.TestCase):
    """BUG-5：同长度改写（order 1→2、改一个字）不能被缓存挡住。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "worldinfo"
        self.store = WorldInfoStore(self.root)

    def test_save_book_refreshes_meta_cache(self):
        book = self.store.add_book({"name": "AAA", "format": "st", "entries": []})
        self.assertEqual(self.store.list_books()[0]["name"], "AAA")
        book["name"] = "AAB"          # 同样长度
        self.store.save_book(book, owned=True)
        self.assertEqual(self.store.list_books()[0]["name"], "AAB")

    def test_reorder_books_refreshes_meta_cache(self):
        first = self.store.add_book({"name": "一", "format": "st", "entries": []})
        second = self.store.add_book({"name": "二", "format": "st", "entries": []})
        self.store.reorder_books([second["id"], first["id"]])
        orders = {item["name"]: item["order"] for item in self.store.list_books()}
        self.assertEqual(orders, {"二": 0, "一": 1})

    def test_delete_group_refreshes_meta_cache(self):
        group = self.store.save_group({"name": "组"})
        self.store.add_book({"name": "书", "format": "st", "entries": [], "group_id": group["id"]})
        self.assertEqual(self.store.list_books()[0]["group_id"], group["id"])
        self.store.delete_group(group["id"])
        self.assertIsNone(self.store.list_books()[0]["group_id"])


class TransactionTests(unittest.TestCase):
    """BUG-6：读-改-写必须在同一临界区，否则并发会丢更新。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "worldinfo"
        self.store = WorldInfoStore(self.root)

    def test_transaction_is_reentrant(self):
        with self.store.transaction():
            with self.store.transaction():
                self.store.add_book({"name": "书", "format": "st", "entries": []})
        self.assertEqual(len(self.store.list_books()), 1)

    def test_concurrent_read_modify_write_keeps_every_update(self):
        book = self.store.add_book({
            "name": "书", "format": "st",
            "entries": [{"uid": "0", "data": {"key": ["甲"], "content": "x"}}],
        })
        book_id = book["id"]
        barrier = threading.Barrier(4)
        errors: list[BaseException] = []

        def worker(tag: str) -> None:
            try:
                barrier.wait(timeout=5)
                with self.store.transaction():
                    current = self.store.get_book(book_id)
                    # 放大窗口：没有锁时这里必然被别的线程打断
                    time.sleep(0.02)
                    current.setdefault("tags", []).append(tag)
                    self.store.save_book(current, owned=True)
            except BaseException as exc:  # noqa: BLE001 - 收集后统一断言
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(f"t{index}",)) for index in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(sorted(self.store.get_book(book_id)["tags"]), ["t0", "t1", "t2", "t3"])

    def test_add_book_assigns_unique_order(self):
        ids = [self.store.add_book({"name": f"书{i}", "format": "st", "entries": []})["id"]
                for i in range(5)]
        orders = [item["order"] for item in self.store.list_books() if item["id"] in ids]
        self.assertEqual(sorted(orders), [0, 1, 2, 3, 4])


class ReorderGroupsNumberingTests(unittest.TestCase):
    """BUG-9：未列出的分组序号必须连续，不能按 2、4、6 递增。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorldInfoStore(Path(self._tmp.name) / "worldinfo")

    def test_unlisted_groups_get_consecutive_orders(self):
        first = self.store.save_group({"name": "一"})
        second = self.store.save_group({"name": "二"})
        third = self.store.save_group({"name": "三"})
        result = self.store.reorder_groups([third["id"]])
        self.assertEqual([group["order"] for group in result], [0, 1, 2])
        self.assertEqual(len({group["order"] for group in result}), 3)

    def test_unknown_and_illegal_ids_do_not_leave_holes(self):
        first = self.store.save_group({"name": "一"})
        second = self.store.save_group({"name": "二"})
        result = self.store.reorder_groups(["不合法!!", "nope", second["id"], first["id"]])
        self.assertEqual([group["order"] for group in result], [0, 1])


class ExporterNameTests(unittest.TestCase):
    """BUG-15：目录去重不能按「扩展名」切分，截断后不能留下尾部非法字符。"""

    def test_group_names_with_dots_dedupe_sanely(self):
        folders = group_folder_names([
            {"id": "g1", "name": "示例 3.4"},
            {"id": "g2", "name": "示例 3.4"},
        ])
        self.assertEqual(folders["g1"], "示例 3.4")
        self.assertEqual(folders["g2"], "示例 3.4 (2)")

    def test_truncation_strips_trailing_dot_and_space(self):
        # 第 80 个字符恰好是 "." 时必须被剥掉，否则 Windows 会静默截断
        name = "a" * 79 + "."
        cleaned = safe_archive_name(name)
        self.assertFalse(cleaned.endswith("."))
        self.assertFalse(cleaned.endswith(" "))
        self.assertEqual(len(cleaned), 79)

    def test_file_dedupe_keeps_json_extension(self):
        from core.exporter import _dedupe

        used: set[str] = set()
        self.assertEqual(_dedupe("书.json", used), "书.json")
        self.assertEqual(_dedupe("书.json", used), "书 (2).json")


class SplitKeyStringTests(unittest.TestCase):
    """BUG-18.1：正则内部的 "/" 不能被当成收尾。"""

    def test_comma_inside_pattern_with_extra_slash_is_kept(self):
        # ST 会把整串当成 pattern="foo/bar,baz" + flags="i"
        self.assertEqual(_split_key_string("/foo/bar,baz/i"), ["/foo/bar,baz/i"])

    def test_ordinary_regex_with_braces_still_kept_whole(self):
        self.assertEqual(_split_key_string("/a{1,3}b/i"), ["/a{1,3}b/i"])

    def test_multiple_keys_split_normally(self):
        self.assertEqual(_split_key_string("甲,乙\n丙"), ["甲", "乙", "丙"])

    def test_plain_slash_is_not_a_regex(self):
        self.assertEqual(_split_key_string("a/b,c"), ["a/b", "c"])

    def test_regex_followed_by_more_keys(self):
        self.assertEqual(_split_key_string("/a{1,3}b/i, 甲"), ["/a{1,3}b/i", "甲"])


class RequiredScanDepthTests(unittest.TestCase):
    """BUG-18.2：未规范化的 V2 条目要从 extensions.scan_depth 读。"""

    def test_reads_extensions_scan_depth(self):
        books = [{"entries": [{"data": {"extensions": {"scan_depth": 9}}}]}]
        self.assertEqual(required_scan_depth(books, 3), 9)

    def test_canonical_field_wins(self):
        books = [{"entries": [{"data": {"scanDepth": 6, "extensions": {"scan_depth": 9}}}]}]
        self.assertEqual(required_scan_depth(books, 3), 6)

    def test_global_depth_is_the_floor(self):
        books = [{"entries": [{"data": {"extensions": {"scan_depth": 2}}}]}]
        self.assertEqual(required_scan_depth(books, 5), 5)


class InclusionGroupStepTwoTests(unittest.TestCase):
    """BUG-16：第 1 步被锁定组淘汰的 sticky 不能继续杀本组存活成员。"""

    def _candidate(self, uid, data, score):
        return {"uid": uid, "entry": data, "score": score, "book_id": "b1"}

    def test_dropped_sticky_does_not_cull_survivors(self):
        # 多组条目：它同时属于已锁定的 "locked" 组和 "g" 组。
        # 第 1 步会把它淘汰；第 2 步若不先过滤，它的 sticky 标记还会把 "g"
        # 里唯一存活的普通条目一起杀掉。
        eliminated_sticky = self._candidate(
            "a", {"group": ["locked", "g"], "_worldinfo_sticky_forced": True}, 5
        )
        survivor = self._candidate("b", {"group": ["g"]}, 1)
        result = apply_inclusion_groups(
            [eliminated_sticky, survivor], locked_groups=["locked"]
        )
        self.assertEqual([item["uid"] for item in result], ["b"])

    def test_live_sticky_still_wins_within_its_own_group(self):
        sticky = self._candidate("a", {"group": "g", "_worldinfo_sticky_forced": True}, 1)
        ordinary = self._candidate("b", {"group": "g"}, 9)
        result = apply_inclusion_groups([sticky, ordinary], group_scoring=True)
        self.assertEqual([item["uid"] for item in result], ["a"])


class WholeWordEquivalenceTests(unittest.TestCase):
    """OPT-1：零正则整词判定必须与旧正则实现逐例等价。"""

    ALPHABET = string.ascii_letters + string.digits + "_ /-.,:;!?[]()中文雪原城"

    def test_randomised_equivalence(self):
        def old_impl(text: str, keyword: str) -> bool:
            pattern = _ASCII_WORD_BEFORE + re.escape(keyword) + _ASCII_WORD_AFTER
            return re.search(pattern, text) is not None

        rng = random.Random(20261121)
        for _ in range(3000):
            text = "".join(rng.choice(self.ALPHABET) for _ in range(rng.randint(0, 20)))
            keyword = "".join(rng.choice(self.ALPHABET) for _ in range(rng.randint(1, 4))).strip()
            if not keyword:
                continue
            self.assertEqual(
                _contains_ascii_word(text, keyword),
                old_impl(text, keyword),
                f"text={text!r} keyword={keyword!r}",
            )

    def test_overlapping_boundary_cases(self):
        self.assertFalse(_contains_ascii_word("foo_foo", "foo"))
        self.assertTrue(_contains_ascii_word("-foo-foo", "foo"))
        self.assertTrue(_contains_ascii_word("雪原城", "雪原"))
        self.assertFalse(_contains_ascii_word("xfoo", "foo"))
        self.assertTrue(_contains_ascii_word("foo", "foo"))


class FoldReuseTests(unittest.TestCase):
    """OPT-2：一轮扫描里同一段文本只 fold 一次。"""

    def test_scan_results_are_unchanged(self):
        books = [{
            "id": "b1", "name": "b1", "enabled": True, "format": "st",
            "entries": [
                {"uid": "0", "data": {"key": ["Alpha"], "content": "一"}},
                {"uid": "1", "data": {"key": ["alpha"], "content": "二"}},
                {"uid": "2", "data": {"key": ["BETA"], "content": "三"}},
            ],
        }]
        result = scan_worldbooks(books, "ALPHA and beta", rng=random.Random(1), recursive=False)
        self.assertEqual(sorted(item["uid"] for item in result["activated"]), ["0", "1", "2"])

    def test_case_sensitive_still_respected(self):
        books = [{
            "id": "b1", "name": "b1", "enabled": True, "format": "st",
            "entries": [{"uid": "0", "data": {"key": ["Alpha"], "content": "一",
                                              "caseSensitive": True}}],
        }]
        result = scan_worldbooks(
            books, "ALPHA", rng=random.Random(1), recursive=False,
            default_case_sensitive=True,
        )
        self.assertEqual(result["activated"], [])


class RegexCacheTests(unittest.TestCase):
    """OPT-1：大世界书不应把标准库 512 条正则缓存冲掉。"""

    def test_many_distinct_regex_keys_all_match(self):
        from core.matcher import _matches_one

        keywords = [f"/word{index}/i" for index in range(600)]
        text = " ".join(f"WORD{index}" for index in range(600))
        hits = [kw for kw in keywords if _matches_one(kw, text, False, False)]
        self.assertEqual(len(hits), 600)


if __name__ == "__main__":
    unittest.main()
