"""API tests for bulk entry operations and paginated worldbook reads.

The handlers are exercised against a real ``WorldInfoStore`` on a temp directory
so the "one save_book per batch" requirement is observable behaviour rather than
a mocked assumption.
"""
import asyncio
import importlib
import json
import sys
import tempfile
import types
import zipfile
from pathlib import Path
from unittest import TestCase, mock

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


class _Request:
    def __init__(self, payload=None, query=None):
        self.payload = payload if payload is not None else {}
        self.query = query or {}

    async def json(self, default=None):
        return self.payload if self.payload is not None else default

    async def files(self):
        return {}


class ApiTestCase(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()

        def _module(name):
            existing = sys.modules.get(name)
            return existing if existing is not None else types.ModuleType(name)

        astrbot = _module("astrbot")
        api = _module("astrbot.api")
        star = _module("astrbot.api.star")
        web = _module("astrbot.api.web")
        event = _module("astrbot.api.event")
        provider = _module("astrbot.api.provider")
        agents = _module("astrbot.api.agents")

        class _Filter:
            @staticmethod
            def on_llm_request():
                return lambda fn: fn

        class _Star:
            def __init__(self, context=None):
                self.context = context
                self.logger = types.SimpleNamespace(
                    debug=lambda *a, **k: None,
                    warning=lambda *a, **k: None,
                    error=lambda *a, **k: None,
                    exception=lambda *a, **k: None,
                )

        class _TextPart:
            def __init__(self, text=""):
                self.text = text
                self.is_temp = False

            def mark_as_temp(self):
                self.is_temp = True
                return self

        def _file_response(path, **kwargs):
            names = None
            if str(path).endswith(".zip"):
                with zipfile.ZipFile(path) as archive:
                    names = archive.namelist()
            return {"path": str(path), "names": names, **kwargs}

        event.AstrMessageEvent = type("AstrMessageEvent", (), {})
        event.filter = _Filter()
        provider.ProviderRequest = type("ProviderRequest", (), {})
        star.Context = type("Context", (), {})
        star.Star = _Star
        web.json_response = lambda data: data
        web.error_response = lambda message, status_code=400, data=None: {
            "error": message, "status": status_code, "data": data,
        }
        web.file_response = _file_response
        web.request = _Request()
        agents.TextPart = _TextPart

        for name, module in {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.event": event,
            "astrbot.api.provider": provider,
            "astrbot.api.star": star,
            "astrbot.api.web": web,
            "astrbot.api.agents": agents,
        }.items():
            sys.modules[name] = module

        package_name = "worldinfo_api_perf_test_target"
        if package_name not in sys.modules:
            package = types.ModuleType(package_name)
            package.__path__ = [str(Path(__file__).resolve().parents[1])]
            package.__package__ = package_name
            sys.modules[package_name] = package
        cls.module = importlib.import_module(f"{package_name}.main")
        cls.web = web

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.root = Path(self.tmp.name) / f"case{id(self)}"
        self.root.mkdir(parents=True, exist_ok=True)
        self.store = WorldInfoStore(self.root)
        self.plugin = object.__new__(self.module.Main)
        self.plugin.store = self.store
        self.plugin.logger = types.SimpleNamespace(
            debug=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        )

    def make_book(self, entries=None, ui_order=None):
        book = {
            "id": "book1",
            "name": "测试书",
            "format": "st_entries_object",
            "entries_key": "entries",
            "source_document": {"name": "测试书", "entries": {}},
            "entries": entries if entries is not None else [_entry(1), _entry(2), _entry(3)],
        }
        if ui_order is not None:
            book["ui_order"] = ui_order
        return self.store.save_book(book)

    def set_request(self, payload=None, query=None):
        fake = _Request(payload, query)
        self.web.request = fake
        self.module.request = fake
        return fake

    def book_entries(self):
        return self.store.get_book("book1")["entries"]


class BulkPatchTests(ApiTestCase):
    def test_bulk_disable_many(self):
        # 1. bulk 正常批量修改
        self.make_book()
        self.set_request({"book_id": "book1", "uids": ["1", "2"], "patch": {"disable": True}})
        res = asyncio.run(self.plugin.api_entries_bulk())
        self.assertTrue(res["success"])
        self.assertEqual(sorted(res["changed"]), ["1", "2"])
        self.assertEqual(res["missing"], [])
        for item in self.book_entries()[:2]:
            self.assertTrue(item["data"]["disable"])

    def test_bulk_patches_both_fields(self):
        # 2. bulk 同时修改 disable 和 constant
        self.make_book()
        self.set_request({"book_id": "book1", "uids": ["1"], "patch": {"disable": False, "constant": True}})
        asyncio.run(self.plugin.api_entries_bulk())
        data = self.book_entries()[0]["data"]
        self.assertFalse(data["disable"])
        self.assertTrue(data["constant"])

    def test_bulk_reports_missing_uids(self):
        # 3. bulk 部分 UID 不存在
        self.make_book()
        self.set_request({"book_id": "book1", "uids": ["1", "99"], "patch": {"disable": True}})
        res = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(res["changed"], ["1"])
        self.assertEqual(res["missing"], ["99"])
        self.assertEqual(len(res["updated"]), 1)

    def test_bulk_deduplicates_uids(self):
        # 4. bulk 重复 UID 去重
        self.make_book()
        self.set_request({"book_id": "book1", "uids": ["1", "1", "2", "2"], "patch": {"disable": True}})
        res = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(res["changed"], ["1", "2"])
        self.assertEqual([item["uid"] for item in res["updated"]], ["1", "2"])

    def test_bulk_rejects_empty_uids(self):
        # 5. bulk 空 UID
        self.make_book()
        self.set_request({"book_id": "book1", "uids": [], "patch": {"disable": True}})
        res = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(res["status"], 400)
        self.assertIn("uids", res["error"])

    def test_bulk_requires_array_uids(self):
        self.make_book()
        self.set_request({"book_id": "book1", "uids": "1,2", "patch": {"disable": True}})
        res = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(res["status"], 400)

    def test_bulk_rejects_empty_patch(self):
        # 6. bulk 空 patch
        self.make_book()
        self.set_request({"book_id": "book1", "uids": ["1"], "patch": {}})
        res = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(res["status"], 400)
        self.assertIn("patch", res["error"])

    def test_bulk_rejects_fields_outside_whitelist(self):
        # 7. bulk 拒绝白名单以外的字段
        self.make_book()
        self.set_request({"book_id": "book1", "uids": ["1"], "patch": {"content": "hacked"}})
        res = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(res["status"], 400)
        self.assertIn("content", res["error"])
        self.assertNotEqual(self.book_entries()[0]["data"]["content"], "hacked")

    def test_bulk_rejects_non_boolean_values(self):
        # 8. bulk 拒绝非 Boolean 值
        self.make_book()
        self.set_request({"book_id": "book1", "uids": ["1"], "patch": {"disable": 1}})
        res = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(res["status"], 400)
        self.assertIn("布尔", res["error"])

    def test_bulk_skips_write_when_nothing_changed(self):
        # 9. 没有实际变化时不重复写盘
        self.make_book()
        self.set_request({"book_id": "book1", "uids": ["1"], "patch": {"disable": True}})
        asyncio.run(self.plugin.api_entries_bulk())
        with mock.patch.object(self.store, "save_book", wraps=self.store.save_book) as spy:
            self.set_request({"book_id": "book1", "uids": ["1"], "patch": {"disable": True}})
            res = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(spy.call_count, 0)
        self.assertEqual(res["changed"], [])

    def test_bulk_calls_save_book_once(self):
        # 10. bulk 只调用一次 save_book
        self.make_book(entries=[_entry(i) for i in range(1, 11)])
        with mock.patch.object(self.store, "save_book", wraps=self.store.save_book) as spy:
            self.set_request({
                "book_id": "book1",
                "uids": [str(i) for i in range(1, 11)],
                "patch": {"disable": True},
            })
            asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(spy.call_count, 1)

    def test_bulk_save_failure_reports_error(self):
        # 11. 保存失败不产生内存与磁盘不一致
        self.make_book()
        with mock.patch.object(self.store, "save_book", side_effect=OSError("disk full")):
            self.set_request({"book_id": "book1", "uids": ["1"], "patch": {"disable": True}})
            res = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(res["status"], 500)
        self.assertIn("保存失败", res["error"])
        # 磁盘上的旧值没有被改掉
        self.assertFalse(self.store.get_book("book1")["entries"][0]["data"]["disable"])

    def test_bulk_missing_book(self):
        self.set_request({"book_id": "ghost", "uids": ["1"], "patch": {"disable": True}})
        res = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(res["status"], 404)

    def test_bulk_updated_payload_carries_full_entry(self):
        # 23/24. 前端可就地更新：返回完整 entry
        self.make_book()
        self.set_request({"book_id": "book1", "uids": ["1"], "patch": {"disable": True}})
        res = asyncio.run(self.plugin.api_entries_bulk())
        item = res["updated"][0]
        self.assertEqual(item["uid"], "1")
        self.assertTrue(item["disable"])
        self.assertIn("data", item)
        self.assertEqual(item["data"]["key"], ["k1"])

    def test_bulk_does_not_invalidate_pagination_revision(self):
        # 19. disable 修改不会导致分页结构失效
        self.make_book()
        revision = self.store.structure_revision(self.store.get_book_view("book1"))
        self.set_request({"book_id": "book1", "uids": ["1"], "patch": {"disable": True}})
        res = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(res["revision"], revision)


class BulkDeleteTests(ApiTestCase):
    def test_bulk_delete_removes_entries(self):
        # 12. bulk_delete 正常删除
        self.make_book()
        self.set_request({"book_id": "book1", "uids": ["1", "2"]})
        res = asyncio.run(self.plugin.api_entries_bulk_delete())
        self.assertTrue(res["success"])
        self.assertEqual(res["deleted"], 2)
        self.assertEqual([item["uid"] for item in self.book_entries()], ["3"])

    def test_bulk_delete_reports_missing(self):
        # 13. bulk_delete 部分 UID 不存在
        self.make_book()
        self.set_request({"book_id": "book1", "uids": ["1", "99"]})
        res = asyncio.run(self.plugin.api_entries_bulk_delete())
        self.assertEqual(res["deleted"], 1)
        self.assertEqual(res["missing"], ["99"])

    def test_bulk_delete_all_missing(self):
        # 14. bulk_delete 全部 UID 不存在
        self.make_book()
        with mock.patch.object(self.store, "save_book", wraps=self.store.save_book) as spy:
            self.set_request({"book_id": "book1", "uids": ["7", "8"]})
            res = asyncio.run(self.plugin.api_entries_bulk_delete())
        self.assertEqual(res["deleted"], 0)
        self.assertEqual(sorted(res["missing"]), ["7", "8"])
        self.assertEqual(spy.call_count, 0)

    def test_bulk_delete_calls_save_book_once(self):
        # 15. bulk_delete 只调用一次 save_book
        self.make_book(entries=[_entry(i) for i in range(1, 11)])
        with mock.patch.object(self.store, "save_book", wraps=self.store.save_book) as spy:
            self.set_request({"book_id": "book1", "uids": [str(i) for i in range(1, 11)]})
            asyncio.run(self.plugin.api_entries_bulk_delete())
        self.assertEqual(spy.call_count, 1)

    def test_bulk_delete_calls_clear_state_once(self):
        # 16. bulk_delete 只调用一次 clear_entries_state
        self.make_book(entries=[_entry(i) for i in range(1, 11)])
        with mock.patch.object(self.store, "clear_entries_state", return_value=0) as spy:
            self.set_request({"book_id": "book1", "uids": [str(i) for i in range(1, 11)]})
            asyncio.run(self.plugin.api_entries_bulk_delete())
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(sorted(spy.call_args[0][1], key=int), [str(i) for i in range(1, 11)])

    def test_bulk_delete_clears_session_state(self):
        self.make_book()
        self.store._write_json(self.store.sessions_dir / "s.json",
                              {"entries": {"book1:1": {"x": 1}, "book1:3": {"x": 1}}})
        self.set_request({"book_id": "book1", "uids": ["1"]})
        asyncio.run(self.plugin.api_entries_bulk_delete())
        state = json.loads((self.store.sessions_dir / "s.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(state["entries"]), ["book1:3"])

    def test_bulk_delete_prunes_ui_order(self):
        self.make_book(ui_order=["3", "2", "1"])
        self.set_request({"book_id": "book1", "uids": ["2"]})
        asyncio.run(self.plugin.api_entries_bulk_delete())
        self.assertEqual(self.store.get_book("book1")["ui_order"], ["3", "1"])

    def test_bulk_delete_rejects_empty_uids(self):
        self.make_book()
        self.set_request({"book_id": "book1", "uids": []})
        res = asyncio.run(self.plugin.api_entries_bulk_delete())
        self.assertEqual(res["status"], 400)


class EntrySavePayloadTests(ApiTestCase):
    def test_entry_save_returns_saved_entry_and_revision(self):
        # 20. 单条保存返回可原地替换的 entry
        self.make_book()
        self.set_request({
            "book_id": "book1", "uid": "1",
            "entry": {"uid": 1, "key": ["updated"], "content": "new body"},
        })
        res = asyncio.run(self.plugin.api_entry_save())
        self.assertTrue(res["saved"])
        self.assertIn("revision", res)
        self.assertIsNotNone(res["entry"])
        self.assertEqual(res["entry"]["data"]["content"], "new body")


class PaginatedBookApiTests(ApiTestCase):
    def test_book_without_limit_returns_everything(self):
        # 兼容：不带 limit 仍返回全部条目
        self.make_book(entries=[_entry(i) for i in range(1, 6)])
        self.set_request({}, {"id": "book1"})
        res = asyncio.run(self.plugin.api_book())
        self.assertEqual(len(res["book"]["entries"]), 5)
        self.assertEqual(res["book"]["entry_count"], 5)
        self.assertIn("revision", res["book"])
        self.assertNotIn("source_document", res["book"])

    def test_book_with_limit_returns_first_page(self):
        # 1/2. 首屏只返回指定数量 + 完整总数
        self.make_book(entries=[_entry(i) for i in range(1, 51)])
        self.set_request({}, {"id": "book1", "offset": "0", "limit": "10"})
        res = asyncio.run(self.plugin.api_book())
        self.assertEqual(len(res["book"]["entries"]), 10)
        self.assertEqual(res["book"]["entry_count"], 50)
        self.assertEqual(res["pagination"]["total"], 50)
        self.assertEqual(res["pagination"]["loaded"], 10)
        self.assertTrue(res["pagination"]["has_more"])
        self.assertEqual(res["pagination"]["offset"], 0)
        self.assertEqual(res["pagination"]["limit"], 10)

    def test_book_pagination_respects_ui_order(self):
        # 9. 排序在分页之前完成
        self.make_book(entries=[_entry(1), _entry(2), _entry(3), _entry(4)],
                       ui_order=["4", "3", "2", "1"])
        self.set_request({}, {"id": "book1", "offset": "0", "limit": "10"})
        res = asyncio.run(self.plugin.api_book())
        self.assertEqual([item["uid"] for item in res["book"]["entries"]], ["4", "3", "2", "1"])

    def test_book_limit_is_clamped(self):
        # 6. 后端 limit clamp
        self.make_book(entries=[_entry(i) for i in range(1, 31)])
        self.set_request({}, {"id": "book1", "offset": "0", "limit": "5"})
        low = asyncio.run(self.plugin.api_book())
        self.assertEqual(low["pagination"]["limit"], 10)
        self.set_request({}, {"id": "book1", "offset": "0", "limit": "9999"})
        high = asyncio.run(self.plugin.api_book())
        self.assertEqual(high["pagination"]["limit"], 200)

    def test_book_last_page(self):
        self.make_book(entries=[_entry(i) for i in range(1, 26)])
        self.set_request({}, {"id": "book1", "offset": "20", "limit": "10"})
        res = asyncio.run(self.plugin.api_book())
        self.assertEqual(len(res["book"]["entries"]), 5)
        self.assertFalse(res["pagination"]["has_more"])

    def test_book_entries_pages_do_not_overlap(self):
        # 11/12. 多页合并不重复、不遗漏
        self.make_book(entries=[_entry(i) for i in range(1, 28)])
        self.set_request({}, {"id": "book1", "offset": "0", "limit": "10"})
        first = asyncio.run(self.plugin.api_book())
        revision = first["revision"]
        collected = [item["uid"] for item in first["book"]["entries"]]
        offset = 10
        while True:
            self.set_request({}, {"id": "book1", "offset": str(offset), "limit": "10", "revision": revision})
            page = asyncio.run(self.plugin.api_book_entries())
            if "status" in page and page.get("status") == 409:
                self.fail("unexpected revision conflict")
            if not page["entries"]:
                break
            collected.extend(item["uid"] for item in page["entries"])
            offset += len(page["entries"])
            if not page["pagination"]["has_more"]:
                break
        self.assertEqual(collected, [str(i) for i in range(1, 28)])
        self.assertEqual(len(set(collected)), 27)

    def test_book_entries_revision_conflict(self):
        # 15. revision 冲突后重新加载
        self.make_book(entries=[_entry(i) for i in range(1, 21)])
        self.set_request({}, {"id": "book1", "offset": "0", "limit": "10"})
        first = asyncio.run(self.plugin.api_book())
        revision = first["revision"]
        # 分页期间新增条目 -> 结构变化
        book = self.store.get_book("book1")
        book["entries"].append(_entry(99))
        self.store.save_book(book)
        self.set_request({}, {"id": "book1", "offset": "10", "limit": "10", "revision": revision})
        res = asyncio.run(self.plugin.api_book_entries())
        self.assertEqual(res["status"], 409)
        self.assertEqual(res["data"]["code"], "REVISION_CONFLICT")

    def test_book_entries_disable_change_does_not_conflict(self):
        # 19/20. disable 修改不会让旧 revision 失效
        self.make_book(entries=[_entry(i) for i in range(1, 21)])
        self.set_request({}, {"id": "book1", "offset": "0", "limit": "10"})
        first = asyncio.run(self.plugin.api_book())
        revision = first["revision"]
        self.set_request({"book_id": "book1", "uids": ["1"], "patch": {"disable": True}})
        asyncio.run(self.plugin.api_entries_bulk())
        self.set_request({}, {"id": "book1", "offset": "10", "limit": "10", "revision": revision})
        res = asyncio.run(self.plugin.api_book_entries())
        self.assertNotIn("status", res)
        self.assertEqual(len(res["entries"]), 10)

    def test_book_entries_missing_book(self):
        self.set_request({}, {"id": "ghost", "offset": "0", "limit": "10"})
        res = asyncio.run(self.plugin.api_book_entries())
        self.assertEqual(res["status"], 404)

    def test_book_entries_requires_id(self):
        self.set_request({}, {"offset": "0", "limit": "10"})
        res = asyncio.run(self.plugin.api_book_entries())
        self.assertEqual(res["status"], 400)

    def test_empty_book_pagination(self):
        # 5. 空书正确
        self.make_book(entries=[])
        self.set_request({}, {"id": "book1", "offset": "0", "limit": "10"})
        res = asyncio.run(self.plugin.api_book())
        self.assertEqual(res["book"]["entries"], [])
        self.assertEqual(res["book"]["entry_count"], 0)
        self.assertFalse(res["pagination"]["has_more"])

    def test_book_payload_excludes_source_document(self):
        # 25. source_document 不出现在分页响应里
        book = self.make_book()
        book["source_document"] = {"name": "测试书", "entries": {"1": {"content": "原始"}}}
        self.store.save_book(book)
        self.set_request({}, {"id": "book1", "offset": "0", "limit": "10"})
        res = asyncio.run(self.plugin.api_book())
        self.assertNotIn("source_document", res["book"])


class ExportStillWorksTests(ApiTestCase):
    def test_export_keeps_source_document(self):
        # 25/26. source_document 导出完整，V2 往返不受影响
        book = self.make_book()
        book["source_document"] = {"name": "测试书", "entries": {"1": {"content": "原始"}}}
        self.store.save_book(book)
        self.set_request({}, {"id": "book1"})
        res = asyncio.run(self.plugin.api_export())
        payload = json.loads(Path(res["path"]).read_text(encoding="utf-8"))
        self.assertIn("entries", payload)
        self.assertEqual(payload["entries"]["1"]["content"], "body")


if __name__ == "__main__":
    unittest.main()
