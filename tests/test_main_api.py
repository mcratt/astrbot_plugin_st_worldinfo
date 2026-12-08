"""Smoke tests for Web API handlers without requiring an installed AstrBot host."""
from __future__ import annotations

import asyncio
import importlib
import sys
import types
import tempfile
from pathlib import Path
from unittest import TestCase


class _Request:
    def __init__(self, payload=None, query=None):
        self.payload = payload if payload is not None else {}
        self.query = query or {}

    async def json(self, default=None):
        return self.payload if self.payload is not None else default


class _Store:
    def __init__(self, book):
        self.book = book
        self.cleared = []
        self.saved = []

    def transaction(self):
        # 真实现会持有 RLock；测试是单线程，用空上下文管理器即可。
        from contextlib import nullcontext

        return nullcontext()

    def get_book(self, book_id):
        return self.book if book_id == self.book["id"] else None

    def save_book(self, book, *, owned=False):
        # owned=True 表示调用方已持有私有副本，真实 store 会跳过防御性拷贝。
        self.book = book
        self.saved.append(book)
        return book

    def clear_entry_state(self, book_id, uid):
        self.cleared.append((book_id, uid))

    def clear_entries_state(self, book_id, uids):
        # 与真实 store 保持同样的接口：批量清理只应被调用一次。
        for uid in uids:
            self.clear_entry_state(book_id, uid)
        return len(list(uids))

    def structure_revision(self, book):
        # 结构版本由真实 store 计算；这里只需保证接口存在。
        entries = book.get("entries") or []
        return f"rev-{len(entries)}"

    def set_book_scope(self, book_id, scope):
        if book_id != self.book["id"]:
            return None
        if scope.get("mode") == "selected" and not scope.get("target_umos"):
            raise ValueError("指定会话模式至少选择一个群聊或私聊")
        self.book["scope"] = scope
        return self.book

    def list_targets(self, query="", kind="all"):
        return [{"umo": "qq:GroupMessage:123", "kind": "group", "display_name": "测试群"}]


class MainApiHandlerTests(TestCase):
    @classmethod
    def setUpClass(cls):
        # The CI container intentionally does not install AstrBot. Provide the
        # minimal public symbols needed to import the plugin module and execute
        # its handler methods against a fake store/request.
        astrbot = types.ModuleType("astrbot")
        api = types.ModuleType("astrbot.api")
        event = types.ModuleType("astrbot.api.event")
        provider = types.ModuleType("astrbot.api.provider")
        star = types.ModuleType("astrbot.api.star")
        web = types.ModuleType("astrbot.api.web")
        agents = types.ModuleType("astrbot.api.agents")

        class _Filter:
            @staticmethod
            def on_llm_request():
                return lambda fn: fn

        class _Star:
            def __init__(self, context=None):
                self.context = context
                self.logger = types.SimpleNamespace(exception=lambda *a, **k: None, debug=lambda *a, **k: None, error=lambda *a, **k: None)

        class _TextPart:
            def __init__(self, text=""):
                self.text = text
                self.is_temp = False

            def mark_as_temp(self):
                self.is_temp = True
                return self

        event.AstrMessageEvent = type("AstrMessageEvent", (), {})
        event.filter = _Filter()
        provider.ProviderRequest = type("ProviderRequest", (), {})
        star.Context = type("Context", (), {})
        star.Star = _Star
        web.error_response = lambda message, status_code=400, data=None: {
            "error": message, "status": status_code, "data": data if data is not None else {},
        }
        web.file_response = lambda *args, **kwargs: {"file": args, "kwargs": kwargs}
        web.json_response = lambda data: data
        web.request = _Request()
        agents.TextPart = _TextPart

        modules = {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.event": event,
            "astrbot.api.provider": provider,
            "astrbot.api.star": star,
            "astrbot.api.web": web,
            "astrbot.api.agents": agents,
        }
        for name, module in modules.items():
            sys.modules.setdefault(name, module)

        # Load this project directory as a package so relative imports resolve.
        package_name = "worldinfo_plugin_test_target"
        if package_name not in sys.modules:
            package = types.ModuleType(package_name)
            package.__path__ = [str(Path(__file__).resolve().parents[1])]
            package.__package__ = package_name
            sys.modules[package_name] = package
        cls.module = importlib.import_module(f"{package_name}.main")
        cls.web_module = web

    def _make_plugin(self, book):
        plugin = object.__new__(self.module.Main)
        plugin.store = _Store(book)
        plugin.logger = types.SimpleNamespace(debug=lambda *a, **k: None, exception=lambda *a, **k: None, error=lambda *a, **k: None, warning=lambda *a, **k: None)
        return plugin

    def _set_request(self, payload=None, query=None):
        fake_request = _Request(payload, query)
        self.web_module.request = fake_request
        self.module.request = fake_request

    # 真实 store 的最小设置：逐项对齐 0.4.0 手写替身里显式写出的值。
    # 换成真实 WorldInfoStore 后这些项必须显式覆写，否则会静默走到不同的
    # 代码路径（断言或许仍绿，但覆盖的是另一套分支）。见
    # dev/docs/ADDENDUM_OPT3_OPT4_N1_N9_0.4.1.md §N3。
    _RUNTIME_SETTINGS = {
        "include_names": False,
        "recursive": False,
        "max_recursion_steps": 1,
        "budget_chars": 10000,
        "show_source_tags": False,
        "match_whole_words": False,
    }
    _RUNTIME_UMO = "qq:GroupMessage:123"

    def _runtime_store(self, entries, *, settings=None, scope=None):
        """建一个真实 ``WorldInfoStore``（Commit 0 / D1 路线 B）。

        原先这 8 个 Hook 集成测试各自手写了一份 ``RuntimeStore`` 替身，方法集
        完全一致却复制了 8 遍，任何人新增 store 方法都要改 8 处。换成真实
        store 后，``get_normalized_book()`` 等新能力自动被覆盖。

        返回 ``(store, book_id)``；临时目录用 ``addCleanup`` 自动回收。
        """
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = self.module.WorldInfoStore(Path(directory.name) / "worldinfo")
        merged = dict(self._RUNTIME_SETTINGS)
        merged.update(settings or {})
        store.save_settings(merged)
        # 用 dict 形式导入，uid 取自条目自身的 ``uid`` 字段，与真实导入一致。
        document = {
            "entries": {
                str(index): dict(item["data"])
                for index, item in enumerate(entries)
            }
        }
        parsed = self.module.parse_worldbook(document, "book.json")
        if scope is not None:
            parsed["scope"] = scope
        book = store.add_book(parsed)
        return store, book["id"]

    def test_entry_save_clears_timed_state_without_name_error(self):
        book = {
            "id": "book1",
            "format": "st_entries_array",
            "entries": [{"uid": "1", "data": {"uid": 1, "key": ["old"], "content": "old"}}],
        }
        plugin = self._make_plugin(book)
        self._set_request({
            "book_id": "book1",
            "uid": "1",
            "entry": {"uid": 1, "key": ["new"], "content": "updated"},
        })

        result = asyncio.run(plugin.api_entry_save())

        self.assertTrue(result["saved"])
        self.assertEqual(plugin.store.cleared, [("book1", "1")])
        self.assertEqual(plugin.store.book["entries"][0]["data"]["content"], "updated")

    def test_entry_delete_clears_timed_state_without_name_error(self):
        book = {
            "id": "book1",
            "format": "st_entries_array",
            "entries": [{"uid": "1", "data": {"uid": 1, "key": ["old"], "content": "old"}}],
        }
        plugin = self._make_plugin(book)
        plugin.store.delete_book = lambda book_id: False
        self._set_request({"book_id": "book1", "uid": "1"})

        result = asyncio.run(plugin.api_entry_delete())

        self.assertTrue(result["deleted"])
        self.assertEqual(plugin.store.cleared, [("book1", "1")])
        self.assertEqual(plugin.store.book["entries"], [])

    def test_entry_handlers_reject_missing_book_id(self):
        plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
        self._set_request({"uid": "1", "entry": {"uid": 1}})
        save_result = asyncio.run(plugin.api_entry_save())
        self.assertEqual(save_result["status"], 400)

        self._set_request({"uid": "1"})
        delete_result = asyncio.run(plugin.api_entry_delete())
        self.assertEqual(delete_result["status"], 400)

    def test_entries_reorder_stores_ui_order_without_touching_insertion_order(self):
        book = {
            "id": "book1",
            "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"uid": 1, "content": "a", "order": 10}},
                {"uid": "2", "data": {"uid": 2, "content": "b", "order": 20}},
                {"uid": "3", "data": {"uid": 3, "content": "c", "order": 30}},
            ],
        }
        plugin = self._make_plugin(book)
        self._set_request({"book_id": "book1", "uids": ["3", "1"]})

        result = asyncio.run(plugin.api_entries_reorder())

        self.assertEqual(result["ordered"], 3)
        self.assertFalse(result["affects_activation"])
        # 拖拽只记录显示顺序，条目数组与 order 值保持不变
        self.assertEqual(plugin.store.book["ui_order"], ["3", "1", "2"])
        entries = plugin.store.book["entries"]
        self.assertEqual([item["uid"] for item in entries], ["1", "2", "3"])
        self.assertEqual([item["data"]["order"] for item in entries], [10, 20, 30])

    def test_entries_reorder_keeps_character_book_insertion_order(self):
        book = {
            "id": "book1",
            "format": "character_card_v2",
            "entries": [
                {"uid": "1", "data": {"id": 1, "insertion_order": 5}},
                {"uid": "2", "data": {"id": 2, "insertion_order": 6}},
            ],
        }
        plugin = self._make_plugin(book)
        self._set_request({"book_id": "book1", "uids": ["2", "1"]})

        asyncio.run(plugin.api_entries_reorder())

        self.assertEqual(plugin.store.book["ui_order"], ["2", "1"])
        entries = plugin.store.book["entries"]
        self.assertEqual([item["uid"] for item in entries], ["1", "2"])
        self.assertEqual([item["data"]["insertion_order"] for item in entries], [5, 6])
        self.assertNotIn("order", entries[0]["data"])

    def test_entries_reorder_appends_unlisted_entries(self):
        book = {
            "id": "book1",
            "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"uid": 1}},
                {"uid": "2", "data": {"uid": 2}},
                {"uid": "3", "data": {"uid": 3}},
            ],
        }
        plugin = self._make_plugin(book)
        self._set_request({"book_id": "book1", "uids": ["2"]})

        asyncio.run(plugin.api_entries_reorder())

        self.assertEqual(plugin.store.book["ui_order"], ["2", "1", "3"])

    def test_entries_reorder_rejects_missing_arguments(self):
        plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
        self._set_request({"uids": ["1"]})
        self.assertEqual(asyncio.run(plugin.api_entries_reorder())["status"], 400)

        self._set_request({"book_id": "book1"})
        self.assertEqual(asyncio.run(plugin.api_entries_reorder())["status"], 400)

    def test_fields_endpoint_exposes_metadata_sections_and_effects(self):
        plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
        result = asyncio.run(plugin.api_fields())
        self.assertIn("basic", result["sections"])
        self.assertIn("tavern", result["sections"])
        effects = {item["key"]: item["effect"] for item in result["fields"]}
        self.assertEqual(effects["position"], "partial")
        self.assertEqual(effects["depth"], "noop")
        self.assertEqual(effects["role"], "noop")
        self.assertEqual(effects["outletName"], "noop")
        self.assertEqual(effects["order"], "live")
        self.assertEqual(effects["sticky"], "live")
        self.assertIn("position", result["partialKeys"])
        self.assertFalse(result["partialEnabled"]["position"])


    def test_book_scope_handler_saves_selected_scope(self):
        book = {"id": "book1", "format": "st_entries_array", "entries": [], "scope": {"mode": "global", "target_umos": []}}
        plugin = self._make_plugin(book)
        self._set_request({"id": "book1", "scope": {"mode": "selected", "target_umos": ["qq:GroupMessage:123"]}})
        result = asyncio.run(plugin.api_book_scope_save())
        self.assertEqual(result["scope"]["mode"], "selected")
        self.assertEqual(result["scope"]["target_umos"], ["qq:GroupMessage:123"])

    def test_targets_endpoint_returns_registry_records(self):
        plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
        self._set_request(query={"q": "测试", "kind": "group"})
        result = asyncio.run(plugin.api_targets())
        self.assertEqual(result["targets"][0]["umo"], "qq:GroupMessage:123")

    def test_scope_handler_rejects_empty_selected_scope(self):
        book = {"id": "book1", "format": "st_entries_array", "entries": [], "scope": {"mode": "global", "target_umos": []}}
        plugin = self._make_plugin(book)
        self._set_request({"id": "book1", "scope": {"mode": "selected", "target_umos": []}})
        result = asyncio.run(plugin.api_book_scope_save())
        self.assertEqual(result["status"], 400)

    def test_platforms_endpoint_prefers_public_accessor(self):
        plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
        inst = types.SimpleNamespace(meta=lambda: types.SimpleNamespace(name="aiocqhttp"))
        plugin.context = types.SimpleNamespace(
            platform_manager=types.SimpleNamespace(get_insts=lambda: [inst])
        )
        result = asyncio.run(plugin.api_platforms())
        self.assertEqual(result["platforms"], ["aiocqhttp"])
        self.assertTrue(result["available"])

    def test_platforms_endpoint_reports_unavailable_instead_of_empty_silently(self):
        plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
        plugin.context = types.SimpleNamespace()
        result = asyncio.run(plugin.api_platforms())
        self.assertEqual(result["platforms"], [])
        self.assertFalse(result["available"])

    def test_event_target_classification_uses_group_message_umo(self):
        event = types.SimpleNamespace(
            unified_msg_origin="qq:GroupMessage:123",
            message_obj=types.SimpleNamespace(type="GroupMessage", group_id="123", platform_name="qq", session_id="123", self_id="bot"),
            get_group_id=lambda: "123", get_sender_id=lambda: "456", get_sender_name=lambda: "成员",
            get_platform_name=lambda: "qq",
        )
        target = self.module.describe_event_target(event)
        self.assertEqual(target["kind"], "group")
        self.assertEqual(target["umo"], "qq:GroupMessage:123")
        self.assertEqual(target["display_name"], "群聊 123")

    def test_injection_respects_position_order_when_enabled(self):
        entries = [
            {"uid": "a", "data": {"uid": 1, "key": ["trigger"], "content": "AAA", "order": 10, "position": 4}},
            {"uid": "b", "data": {"uid": 2, "key": ["trigger"], "content": "BBB", "order": 90, "position": 0}},
            {"uid": "c", "data": {"uid": 3, "key": ["trigger"], "content": "CCC", "order": 50, "position": 7,
                                  "outletName": "Sidebar"}},
        ]

        def run(respect_position):
            store, _book_id = self._runtime_store(
                entries, settings={"respect_position_order": respect_position}
            )
            plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
            plugin.store = store
            event = types.SimpleNamespace(
                unified_msg_origin="qq:GroupMessage:123",
                message_obj=types.SimpleNamespace(type="GroupMessage", group_id="123", platform_name="qq"),
                get_group_id=lambda: "123", get_sender_id=lambda: "456", get_sender_name=lambda: "成员",
                get_platform_name=lambda: "qq",
            )
            request = types.SimpleNamespace(system_prompt="s", contexts=[], prompt="trigger",
                                            extra_user_content_parts=[])
            asyncio.run(plugin.inject_world_info(event, request))
            return request.extra_user_content_parts[0].text

        disabled = run(False)
        # 关闭：按 order 升序，AAA(10) → CCC(50) → BBB(90)，Outlet 也照常注入
        self.assertLess(disabled.index("AAA"), disabled.index("CCC"))
        self.assertLess(disabled.index("CCC"), disabled.index("BBB"))
        self.assertIn("CCC", disabled)

        enabled = run(True)
        # 开启：before(0) → @depth(4)，Outlet 被跳过
        self.assertLess(enabled.index("BBB"), enabled.index("AAA"))
        self.assertNotIn("CCC", enabled)

    def test_outlet_entries_still_record_activation_state(self):
        # Outlet 条目虽然不进入渲染块，但已经消耗了预算，必须照常记录激活状态；
        # 否则它们的 cooldown/sticky 永远不推进，会每轮重复吃掉预算。
        entries = [
            {"uid": "a", "data": {"uid": 1, "key": ["trigger"], "content": "AAA", "order": 10,
                               "position": 4, "cooldown": 2}},
            {"uid": "c", "data": {"uid": 3, "key": ["trigger"], "content": "CCC", "order": 50,
                               "position": 7, "outletName": "Sidebar", "cooldown": 2}},
        ]
        store, book_id = self._runtime_store(entries, settings={"respect_position_order": True})
        plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
        plugin.store = store
        event = types.SimpleNamespace(
            unified_msg_origin="qq:GroupMessage:123",
            message_obj=types.SimpleNamespace(type="GroupMessage", group_id="123", platform_name="qq"),
            get_group_id=lambda: "123", get_sender_id=lambda: "456", get_sender_name=lambda: "成员",
            get_platform_name=lambda: "qq",
        )
        request = types.SimpleNamespace(system_prompt="s", contexts=[], prompt="trigger",
                                        extra_user_content_parts=[])
        asyncio.run(plugin.inject_world_info(event, request))

        text = request.extra_user_content_parts[0].text
        self.assertIn("AAA", text)
        self.assertNotIn("CCC", text)
        recorded = store.get_session_state(self._RUNTIME_UMO).get("entries", {})
        self.assertIn(f"{book_id}:1", recorded)
        self.assertIn(f"{book_id}:3", recorded)

    def test_unknown_position_skip_logs_at_debug_level(self):
        """越界 position 是每轮请求都会走到的路径，不能写 warning 刷屏。

        库里只要存在一条 position 越界的条目，这条日志会在每次聊天请求里
        重复输出，把日常日志淹掉。ST 的渲染 switch 本来就丢弃 0-7 之外的
        位置，这里不是故障，因此只应出现在 DEBUG 模式。
        """
        entries = [
            {"uid": "a", "data": {"uid": 1, "key": ["trigger"], "content": "AAA", "order": 10, "position": 0}},
            {"uid": "b", "data": {"uid": 2, "key": ["trigger"], "content": "BBB", "order": 20, "position": 9}},
        ]

        calls = {"warning": [], "debug": []}

        def record(bucket):
            def _log(message, *args, **kwargs):
                bucket.append(message % args if args else message)
            return _log

        store, _book_id = self._runtime_store(entries, settings={"respect_position_order": True})
        plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
        plugin.store = store
        plugin.logger = types.SimpleNamespace(
            debug=record(calls["debug"]),
            warning=record(calls["warning"]),
            error=record([]),
            exception=record([]),
        )
        event = types.SimpleNamespace(
            unified_msg_origin="qq:GroupMessage:123",
            message_obj=types.SimpleNamespace(type="GroupMessage", group_id="123", platform_name="qq"),
            get_group_id=lambda: "123", get_sender_id=lambda: "456", get_sender_name=lambda: "成员",
            get_platform_name=lambda: "qq",
        )
        request = types.SimpleNamespace(system_prompt="s", contexts=[], prompt="trigger",
                                        extra_user_content_parts=[])
        asyncio.run(plugin.inject_world_info(event, request))

        text = request.extra_user_content_parts[0].text
        self.assertIn("AAA", text)
        self.assertNotIn("BBB", text)
        self.assertEqual(calls["warning"], [], "越界 position 不应写 warning")
        self.assertTrue(
            any("unknown position" in message for message in calls["debug"]),
            calls["debug"],
        )

    def test_injection_only_appends_temporary_extra_part_and_preserves_prompt(self):
        # 原替身显式写出的非默认值：recursive=True / max_steps=2 /
        # show_source_tags=True；其余取最小设置。
        entries = [
            {"uid": "1", "data": {"uid": 1, "constant": True, "content": "lore-cache-check"}}
        ]
        store, _book_id = self._runtime_store(entries, settings={
            "recursive": True,
            "max_recursion_steps": 2,
            "show_source_tags": True,
        })
        plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
        plugin.store = store
        event = types.SimpleNamespace(
            unified_msg_origin="qq:GroupMessage:123",
            message_obj=types.SimpleNamespace(type="GroupMessage", group_id="123", platform_name="qq", session_id="123", self_id="bot"),
            get_group_id=lambda: "123", get_sender_id=lambda: "456", get_sender_name=lambda: "成员",
            get_platform_name=lambda: "qq",
        )
        request = types.SimpleNamespace(
            system_prompt="STATIC SYSTEM PROMPT",
            contexts=[{"role": "user", "content": "earlier"}],
            prompt="current input",
            extra_user_content_parts=[],
        )
        original_contexts = request.contexts
        asyncio.run(plugin.inject_world_info(event, request))
        self.assertEqual(request.system_prompt, "STATIC SYSTEM PROMPT")
        self.assertIs(request.contexts, original_contexts)
        self.assertEqual(len(request.extra_user_content_parts), 1)
        self.assertIn("lore-cache-check", request.extra_user_content_parts[0].text)
        self.assertTrue(getattr(request.extra_user_content_parts[0], "is_temp", False))

    def test_selected_scope_skips_non_target_chat(self):
        entries = [
            {"uid": "1", "data": {"uid": 1, "constant": True, "content": "should-not-inject"}}
        ]
        store, _book_id = self._runtime_store(
            entries,
            scope={"mode": "selected", "target_umos": ["qq:GroupMessage:other"]},
        )
        plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
        plugin.store = store
        event = types.SimpleNamespace(unified_msg_origin="qq:GroupMessage:123", message_obj=None,
            get_group_id=lambda: "123", get_sender_id=lambda: "456", get_sender_name=lambda: "成员",
            get_platform_name=lambda: "qq")
        request = types.SimpleNamespace(system_prompt="static", contexts=[], prompt="x", extra_user_content_parts=[])
        asyncio.run(plugin.inject_world_info(event, request))
        self.assertEqual(request.extra_user_content_parts, [])


    def test_selected_scope_injects_into_exact_matching_private_umo(self):
        entries = [
            {"uid": "1", "data": {"uid": 1, "constant": True, "content": "private-only-lore"}}
        ]
        store, _book_id = self._runtime_store(
            entries,
            scope={"mode": "selected", "target_umos": ["qq:FriendMessage:456"]},
        )
        plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
        plugin.store = store
        event = types.SimpleNamespace(unified_msg_origin="qq:FriendMessage:456", message_obj=None,
            get_group_id=lambda: "", get_sender_id=lambda: "456", get_sender_name=lambda: "用户",
            get_platform_name=lambda: "qq")
        request = types.SimpleNamespace(system_prompt="static", contexts=[], prompt="x", extra_user_content_parts=[])
        asyncio.run(plugin.inject_world_info(event, request))
        self.assertEqual(len(request.extra_user_content_parts), 1)
        self.assertIn("private-only-lore", request.extra_user_content_parts[0].text)
        targets = store.list_targets()
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["kind"], "private")

    def test_settings_save_syncs_to_native_astrbot_config(self):
        from core.storage import WorldInfoStore
        class NativeConfig(dict):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.save_count = 0
            def save_config(self): self.save_count += 1
        with tempfile.TemporaryDirectory() as directory:
            plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
            plugin.store = WorldInfoStore(directory)
            plugin.config = NativeConfig({"enabled": False, "scan_depth": 9})
            plugin._initialize_settings_config()
            self.assertFalse(plugin.store.get_settings()["enabled"])
            self.assertEqual(plugin.store.get_settings()["scan_depth"], 9)
            self.assertGreaterEqual(plugin.config.save_count, 1)
            plugin.store.save_settings({"enabled": True, "default_scope_mode": "selected", "default_scope_umos": ["qq:GroupMessage:1"]})
            plugin._write_config_settings(plugin.store.get_settings())
            self.assertTrue(plugin.config["enabled"])
            self.assertEqual(plugin.config["default_scope_umos"], ["qq:GroupMessage:1"])


    def test_injection_is_skipped_when_temp_marker_is_unavailable(self):
        entries = [
            {"uid": "1", "data": {"uid": 1, "constant": True, "content": "temporary-lore"}}
        ]
        store, _book_id = self._runtime_store(entries)
        plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
        plugin.store = store
        event = types.SimpleNamespace(unified_msg_origin="qq:FriendMessage:456", message_obj=None,
            get_group_id=lambda: "", get_sender_id=lambda: "456", get_sender_name=lambda: "用户",
            get_platform_name=lambda: "qq")
        request = types.SimpleNamespace(system_prompt="static", contexts=[], prompt="x", extra_user_content_parts=[])
        original_part = self.module.TextPart
        try:
            self.module.TextPart = lambda text: types.SimpleNamespace(text=text)
            asyncio.run(plugin.inject_world_info(event, request))
        finally:
            self.module.TextPart = original_part
        self.assertEqual(request.extra_user_content_parts, [])

    # ------------------------------------------------------------------
    # Session state must only be committed after a real injection.
    # ------------------------------------------------------------------

    def _injection_harness(self, entries=None):
        store, book_id = self._runtime_store(entries or [
            {"uid": "1", "data": {"uid": 1, "constant": True, "content": "state-lore",
                                 "cooldown": 2}}
        ])
        plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
        plugin.store = store
        event = types.SimpleNamespace(
            unified_msg_origin="qq:GroupMessage:123",
            message_obj=types.SimpleNamespace(type="GroupMessage", group_id="123", platform_name="qq"),
            get_group_id=lambda: "123", get_sender_id=lambda: "456", get_sender_name=lambda: "成员",
            get_platform_name=lambda: "qq",
        )
        return plugin, event, store, book_id

    def test_successful_injection_commits_session_state(self):
        # 22. 正常注入成功后正确保存 Session State
        plugin, event, store, book_id = self._injection_harness()
        request = types.SimpleNamespace(system_prompt="s", contexts=[], prompt="x", extra_user_content_parts=[])
        asyncio.run(plugin.inject_world_info(event, request))
        self.assertEqual(len(request.extra_user_content_parts), 1)
        recorded = store.get_session_state(self._RUNTIME_UMO).get("entries", {})
        self.assertIn(f"{book_id}:1", recorded)

    def test_missing_temp_marker_does_not_commit_session_state(self):
        # 20. mark_as_temp 失败时不保存 Session State
        plugin, event, store, _book_id = self._injection_harness()
        request = types.SimpleNamespace(system_prompt="s", contexts=[], prompt="x", extra_user_content_parts=[])
        original_part = self.module.TextPart
        try:
            self.module.TextPart = lambda text: types.SimpleNamespace(text=text)
            asyncio.run(plugin.inject_world_info(event, request))
        finally:
            self.module.TextPart = original_part
        self.assertEqual(request.extra_user_content_parts, [])
        self.assertEqual(store.get_session_state(self._RUNTIME_UMO), {})

    def test_append_failure_does_not_commit_session_state(self):
        # 21. append 失败时不保存 Session State
        plugin, event, store, _book_id = self._injection_harness()

        class ExplodingParts(list):
            def append(self, item):
                raise RuntimeError("append exploded")

        request = types.SimpleNamespace(
            system_prompt="s", contexts=[], prompt="x", extra_user_content_parts=ExplodingParts()
        )
        asyncio.run(plugin.inject_world_info(event, request))
        self.assertEqual(list(request.extra_user_content_parts), [])
        self.assertEqual(store.get_session_state(self._RUNTIME_UMO), {})

    def test_outlet_only_turn_still_commits_state_without_a_part(self):
        # Outlet 条目不会产生 TextPart，但它的激活状态仍需记下，避免每轮重复吃预算。
        entries = [{"uid": "7", "data": {"uid": 7, "constant": True, "content": "outlet-lore",
                                           "position": 7, "outletName": "Sidebar",
                                           "cooldown": 2}}]
        store, book_id = self._runtime_store(entries, settings={"respect_position_order": True})
        plugin = self._make_plugin({"id": "book1", "format": "st_entries_array", "entries": []})
        plugin.store = store
        event = types.SimpleNamespace(
            unified_msg_origin="qq:GroupMessage:123",
            message_obj=types.SimpleNamespace(type="GroupMessage", group_id="123", platform_name="qq"),
            get_group_id=lambda: "123", get_sender_id=lambda: "456", get_sender_name=lambda: "成员",
            get_platform_name=lambda: "qq",
        )
        request = types.SimpleNamespace(system_prompt="s", contexts=[], prompt="x", extra_user_content_parts=[])
        asyncio.run(plugin.inject_world_info(event, request))
        self.assertEqual(request.extra_user_content_parts, [])
        recorded = store.get_session_state(self._RUNTIME_UMO).get("entries", {})
        self.assertIn(f"{book_id}:7", recorded)

    # ------------------------------------------------------------------
    # UID 0 与 UID 不可变性
    # ------------------------------------------------------------------

    def _uid_book(self, entries):
        return {
            "id": "book1",
            "name": "B",
            "format": "st_entries_array",
            "entries": entries,
        }

    def test_entry_save_updates_implicit_uid_zero_without_appending(self):
        """数组源文件首项会合法产生内部 UID "0"，数值 0 不能被当成「未提供」。"""
        plugin = self._make_plugin(self._uid_book([
            {"uid": "0", "data": {"uid": 0, "key": ["old"], "content": "old"}},
        ]))
        self._set_request({
            "book_id": "book1",
            "uid": 0,
            "entry": {"uid": 0, "key": ["new"], "content": "updated"},
        })

        result = asyncio.run(plugin.api_entry_save())

        self.assertEqual(result["uid"], "0")
        self.assertEqual(len(plugin.store.book["entries"]), 1)
        self.assertEqual(plugin.store.book["entries"][0]["data"]["content"], "updated")

    def test_entry_save_accepts_uid_zero_from_entry_body(self):
        """外层省略 uid、entry 内为数值 0 时同样应更新而非新增。"""
        plugin = self._make_plugin(self._uid_book([
            {"uid": "0", "data": {"uid": 0, "key": ["old"], "content": "old"}},
        ]))
        self._set_request({
            "book_id": "book1",
            "entry": {"uid": 0, "key": ["new"], "content": "updated"},
        })

        result = asyncio.run(plugin.api_entry_save())

        self.assertEqual(result["uid"], "0")
        self.assertEqual(len(plugin.store.book["entries"]), 1)

    def test_entry_save_accepts_string_uid_zero(self):
        plugin = self._make_plugin(self._uid_book([
            {"uid": "0", "data": {"uid": 0, "key": ["old"], "content": "old"}},
        ]))
        self._set_request({
            "book_id": "book1",
            "uid": "0",
            "entry": {"uid": 0, "key": ["new"], "content": "updated"},
        })

        result = asyncio.run(plugin.api_entry_save())

        self.assertEqual(result["uid"], "0")
        self.assertEqual(len(plugin.store.book["entries"]), 1)

    def test_entry_save_rejects_conflicting_existing_uid(self):
        """已存在条目的 UID 是稳定标识，不允许通过请求体静默改写。"""
        plugin = self._make_plugin(self._uid_book([
            {"uid": "1", "data": {"uid": 1, "key": ["old"], "content": "old"}},
        ]))
        self._set_request({
            "book_id": "book1",
            "uid": "1",
            "entry": {"uid": 2, "key": ["new"], "content": "x"},
        })

        result = asyncio.run(plugin.api_entry_save())

        self.assertEqual(result["status"], 400)
        self.assertEqual(len(plugin.store.book["entries"]), 1)
        self.assertEqual(plugin.store.book["entries"][0]["data"]["content"], "old")

    def test_entry_save_still_assigns_new_uid_for_new_entries(self):
        """新增条目仍按原规则分配 UID，不受不可变性检查影响。"""
        plugin = self._make_plugin(self._uid_book([
            {"uid": "1", "data": {"uid": 1, "key": ["old"], "content": "old"}},
        ]))
        self._set_request({
            "book_id": "book1",
            "uid": "",
            "entry": {"key": ["new"], "content": "brand new"},
        })

        result = asyncio.run(plugin.api_entry_save())

        self.assertTrue(result["saved"])
        self.assertEqual(result["uid"], "2")
        self.assertEqual(len(plugin.store.book["entries"]), 2)

    def test_safe_server_error_hides_host_paths(self):
        """F-14：500 兜底不能把 ``str(OSError)`` 里的宿主机绝对路径回显给浏览器。"""
        exc = OSError(13, "Permission denied", r"C:\Users\someone\secret\books\a.json")
        result = self.module._safe_server_error("保存失败", exc)
        message = result["error"]
        self.assertIn("保存失败", message)
        self.assertIn("Permission denied", message)
        self.assertNotIn("C:\\Users", message)
        self.assertNotIn("secret", message)
        self.assertEqual(result["status"], 500)

    def test_safe_server_error_only_reports_type_for_other_exceptions(self):
        result = self.module._safe_server_error("导出失败", ValueError(r"bad C:\Users\x"))
        self.assertIn("ValueError", result["error"])
        self.assertNotIn("C:\\Users", result["error"])
        self.assertEqual(result["status"], 500)
