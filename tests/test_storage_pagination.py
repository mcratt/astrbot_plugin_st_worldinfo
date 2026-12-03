"""Storage-level tests for pagination, structure revisions and bulk state cleanup."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from core.storage import WorldInfoStore


def _entry(uid, order=100, position=0, disable=False, constant=False, content="body"):
    return {
        "uid": str(uid),
        "data": {
            "uid": uid,
            "key": [f"k{uid}"],
            "content": content,
            "order": order,
            "position": position,
            "disable": disable,
            "constant": constant,
        },
    }


class StoreFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = WorldInfoStore(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def make_book(self, entries=None, ui_order=None, book_id="book1"):
        book = {
            "id": book_id,
            "name": "测试书",
            "format": "st_entries_object",
            "entries_key": "entries",
            "source_document": {"name": "测试书", "entries": {}},
            "entries": entries if entries is not None else [
                _entry(1), _entry(2), _entry(3),
            ],
        }
        if ui_order is not None:
            book["ui_order"] = ui_order
        return self.store.save_book(book)


class StructureRevisionTests(StoreFixture):
    def test_revision_is_stable_for_unchanged_book(self):
        self.make_book()
        first = self.store.structure_revision(self.store.get_book_view("book1"))
        second = self.store.structure_revision(self.store.get_book_view("book1"))
        self.assertEqual(first, second)

    def test_toggling_disable_does_not_change_revision(self):
        # 19. disable 修改不会导致分页结构失效
        self.make_book()
        before = self.store.structure_revision(self.store.get_book_view("book1"))
        book = self.store.get_book("book1")
        book["entries"][0]["data"]["disable"] = True
        book["entries"][0]["data"]["constant"] = True
        self.store.save_book(book)
        after = self.store.structure_revision(self.store.get_book_view("book1"))
        self.assertEqual(before, after)

    def test_revision_changes_when_order_changes(self):
        self.make_book()
        before = self.store.structure_revision(self.store.get_book_view("book1"))
        book = self.store.get_book("book1")
        book["entries"][0]["data"]["order"] = 999
        self.store.save_book(book)
        after = self.store.structure_revision(self.store.get_book_view("book1"))
        self.assertNotEqual(before, after)

    def test_revision_changes_when_position_changes(self):
        self.make_book()
        before = self.store.structure_revision(self.store.get_book_view("book1"))
        book = self.store.get_book("book1")
        book["entries"][1]["data"]["position"] = 4
        self.store.save_book(book)
        self.assertNotEqual(before, self.store.structure_revision(self.store.get_book_view("book1")))

    def test_revision_changes_when_entry_added_or_removed(self):
        self.make_book()
        before = self.store.structure_revision(self.store.get_book_view("book1"))
        book = self.store.get_book("book1")
        book["entries"].append(_entry(4))
        self.store.save_book(book)
        added = self.store.structure_revision(self.store.get_book_view("book1"))
        self.assertNotEqual(before, added)
        book = self.store.get_book("book1")
        book["entries"] = book["entries"][:2]
        self.store.save_book(book)
        self.assertNotEqual(added, self.store.structure_revision(self.store.get_book_view("book1")))

    def test_revision_changes_when_ui_order_changes(self):
        self.make_book()
        before = self.store.structure_revision(self.store.get_book_view("book1"))
        book = self.store.get_book("book1")
        book["ui_order"] = ["3", "2", "1"]
        self.store.save_book(book)
        self.assertNotEqual(before, self.store.structure_revision(self.store.get_book_view("book1")))


class SortedEntryIndexTests(StoreFixture):
    def test_no_ui_order_keeps_array_order(self):
        book = self.make_book()
        view = self.store.get_book_view(book["id"])
        self.assertEqual(self.store.sorted_entry_indices(view), [0, 1, 2])

    def test_ui_order_wins(self):
        book = self.make_book(ui_order=["3", "1", "2"])
        view = self.store.get_book_view(book["id"])
        self.assertEqual(self.store.sorted_entry_indices(view), [2, 0, 1])

    def test_uids_missing_from_ui_order_keep_array_order_last(self):
        # 9. 后端排序与原 ui_order 规则完全一致（缺失项保持原数组顺序排在后面）
        book = self.make_book(entries=[_entry(1), _entry(2), _entry(3), _entry(4)],
                              ui_order=["3", "1"])
        view = self.store.get_book_view(book["id"])
        self.assertEqual(self.store.sorted_entry_indices(view), [2, 0, 1, 3])

    def test_equal_rank_keeps_array_order(self):
        # 10. 同 Order 稳定排序正确：重复 uid 只取首次出现的位置
        book = self.make_book(ui_order=["2", "2", "1"])
        view = self.store.get_book_view(book["id"])
        self.assertEqual(self.store.sorted_entry_indices(view), [1, 0, 2])


class PaginationTests(StoreFixture):
    def test_first_page_returns_only_requested_entries(self):
        # 1. 首屏只返回指定数量的条目
        book = self.make_book(entries=[_entry(i) for i in range(1, 26)])
        page = self.store.get_book_page(book["id"], offset=0, limit=10)
        self.assertFalse(page["conflict"])
        self.assertEqual(len(page["entries"]), 10)
        self.assertEqual(page["total"], 25)
        self.assertEqual([e["uid"] for e in page["entries"]], [str(i) for i in range(1, 11)])

    def test_total_is_full_count(self):
        # 2. total 返回完整总数
        book = self.make_book(entries=[_entry(i) for i in range(1, 26)])
        page = self.store.get_book_page(book["id"], offset=0, limit=10)
        self.assertEqual(page["total"], 25)

    def test_last_page_may_be_short(self):
        # 4. 最后一页正确
        book = self.make_book(entries=[_entry(i) for i in range(1, 26)])
        page = self.store.get_book_page(book["id"], offset=20, limit=10)
        self.assertEqual(len(page["entries"]), 5)
        self.assertEqual(page["entries"][-1]["uid"], "25")

    def test_offset_past_end_returns_empty(self):
        book = self.make_book(entries=[_entry(i) for i in range(1, 6)])
        page = self.store.get_book_page(book["id"], offset=100, limit=10)
        self.assertEqual(page["entries"], [])
        self.assertEqual(page["total"], 5)

    def test_empty_book(self):
        # 5. 空书正确
        book = self.make_book(entries=[])
        page = self.store.get_book_page(book["id"], offset=0, limit=10)
        self.assertEqual(page["entries"], [])
        self.assertEqual(page["total"], 0)

    def test_pages_do_not_overlap_or_skip(self):
        # 11/12. 多页合并不重复、不遗漏
        ids = [str(i) for i in range(1, 24)]
        book = self.make_book(entries=[_entry(i) for i in range(1, 24)])
        collected = []
        offset = 0
        while True:
            page = self.store.get_book_page(book["id"], offset=offset, limit=5)
            if not page["entries"]:
                break
            collected.extend(e["uid"] for e in page["entries"])
            offset += len(page["entries"])
        self.assertEqual(collected, ids)
        self.assertEqual(len(set(collected)), len(collected))

    def test_page_does_not_copy_source_document(self):
        # 7/8. 分页不 deepcopy 整本、不交出 source_document
        #
        # 这条原先断言 `page["book"] is store.get_book_view(...)`，即要求
        # get_book_page() 把 _book_cache 里的**共享对象**直接交出去。那与
        # docstring 承诺的「只返回元数据、entries 与 source_document 从不外泄」
        # 相反：调用方拿到后随手改一个字段，缓存里的书就被静默改掉了（F-5）。
        # 现改为只交元数据浅拷贝。
        big_doc = {"name": "书", "entries": {str(i): {"content": "x" * 500} for i in range(200)}}
        book = self.make_book(entries=[_entry(i) for i in range(1, 11)])
        book["source_document"] = big_doc
        self.store.save_book(book)
        page = self.store.get_book_page(book["id"], offset=0, limit=5)
        cached = self.store.get_book_view(book["id"])
        self.assertIsNot(page["book"], cached)
        self.assertNotIn("source_document", page["book"])
        self.assertNotIn("entries", page["book"])
        self.assertEqual(page["book"]["name"], cached["name"])
        self.assertEqual(len(page["entries"]), 5)
        self.assertNotIn("source_document", page["entries"][0])
        # 元数据改动不得回写到缓存（浅拷贝而非别名）
        page["book"]["name"] = "被改了"
        self.assertEqual(self.store.get_book_view(book["id"])["name"], cached["name"])

    def test_page_entries_are_copies(self):
        book = self.make_book()
        page = self.store.get_book_page(book["id"], offset=0, limit=1)
        page["entries"][0]["data"]["content"] = "mutated"
        again = self.store.get_book_page(book["id"], offset=0, limit=1)
        self.assertNotEqual(again["entries"][0]["data"]["content"], "mutated")

    def test_sorting_is_applied_before_slicing(self):
        # 9. 排序在分页之前：第一页必须是完整排序结果的前 N 项
        book = self.make_book(entries=[_entry(1), _entry(2), _entry(3), _entry(4)],
                              ui_order=["3", "1", "4", "2"])
        page = self.store.get_book_page(book["id"], offset=0, limit=2)
        self.assertEqual([e["uid"] for e in page["entries"]], ["3", "1"])

    def test_revision_conflict_is_reported(self):
        # 15. revision 冲突后重新加载
        book = self.make_book()
        revision = self.store.structure_revision(self.store.get_book_view(book["id"]))
        updated = self.store.get_book(book["id"])
        updated["entries"].append(_entry(9))
        self.store.save_book(updated)
        page = self.store.get_book_page(book["id"], offset=0, limit=2, expected_revision=revision)
        self.assertTrue(page["conflict"])
        self.assertNotEqual(page["revision"], revision)

    def test_matching_revision_does_not_conflict(self):
        book = self.make_book()
        revision = self.store.structure_revision(self.store.get_book_view(book["id"]))
        page = self.store.get_book_page(book["id"], offset=0, limit=2, expected_revision=revision)
        self.assertFalse(page["conflict"])

    def test_disable_only_change_keeps_pagination_valid(self):
        # 19. 只有 disable 变化时旧 revision 仍然有效
        book = self.make_book()
        revision = self.store.structure_revision(self.store.get_book_view(book["id"]))
        updated = self.store.get_book(book["id"])
        updated["entries"][0]["data"]["disable"] = True
        self.store.save_book(updated)
        page = self.store.get_book_page(book["id"], offset=0, limit=2, expected_revision=revision)
        self.assertFalse(page["conflict"])
        self.assertTrue(page["entries"][0]["data"]["disable"])

    def test_missing_book_returns_none(self):
        self.assertIsNone(self.store.get_book_page("nope", offset=0, limit=10))


class ClearEntriesStateTests(StoreFixture):
    def write_session(self, name, entries):
        self.store._write_json(self.store.sessions_dir / f"{name}.json", {"entries": entries})

    def read_session(self, name):
        return json.loads((self.store.sessions_dir / f"{name}.json").read_text(encoding="utf-8"))

    def test_clears_multiple_uids_in_one_pass(self):
        # 17. clear_entries_state 一次扫描清理多个 UID
        self.write_session("a", {"book1:1": {}, "book1:2": {}, "book1:3": {}, "other:1": {}})
        self.assertEqual(self.store.clear_entries_state("book1", ["1", "2"]), 2)
        remaining = self.read_session("a")["entries"]
        self.assertEqual(sorted(remaining), ["book1:3", "other:1"])

    def test_other_books_are_untouched(self):
        # 18. 不影响其他世界书的状态
        self.write_session("a", {"book1:1": {}, "book2:1": {}})
        self.store.clear_entries_state("book1", ["1"])
        self.assertIn("book2:1", self.read_session("a")["entries"])

    def test_unchanged_session_files_are_not_rewritten(self):
        # 19. 不需要写盘的 Session 文件不重新写入
        self.write_session("a", {"book1:1": {}})
        path = self.store.sessions_dir / "a.json"
        path.write_text(json.dumps({"entries": {"book1:1": {}}}, indent=2) + "\n", encoding="utf-8")
        before = path.read_text(encoding="utf-8")
        self.store.clear_entries_state("book1", ["999"])
        self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_duplicate_uids_are_deduplicated(self):
        self.write_session("a", {"book1:1": {}})
        self.assertEqual(self.store.clear_entries_state("book1", ["1", "1", "1"]), 1)

    def test_empty_input_is_a_noop(self):
        self.write_session("a", {"book1:1": {}})
        self.assertEqual(self.store.clear_entries_state("book1", []), 0)
        self.assertIn("book1:1", self.read_session("a")["entries"])

    def test_legacy_single_uid_method_still_works(self):
        self.write_session("a", {"book1:1": {}, "book1:2": {}})
        self.store.clear_entry_state("book1", "2")
        self.assertEqual(sorted(self.read_session("a")["entries"]), ["book1:1"])

    def test_corrupted_session_file_does_not_break_cleanup(self):
        # 7. 保留损坏文件处理能力
        (self.store.sessions_dir / "broken.json").write_text("{not json", encoding="utf-8")
        self.write_session("a", {"book1:1": {}})
        self.assertEqual(self.store.clear_entries_state("book1", ["1"]), 1)
        self.assertEqual(self.read_session("a")["entries"], {})


if __name__ == "__main__":
    unittest.main()
