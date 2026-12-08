"""0.6.0 自动增量向量同步的门控与单飞合并。

设计契约（``Main._schedule_auto_vector_sync``）：

* **三层门控**：``vector_enabled`` 为假 / 找不到可用嵌入模型 / 目标书既无合格
  词条也无旧缓存 —— 任意一条成立都**零任务、零请求**；
* **单飞合并**：已有构建在跑时不另起任务，只把 ``book_id`` 记进待办，当前任务
  正常结束后补跑一次；
* **绝不打断用户操作**：调度过程中的任何异常都只写 debug 日志。
"""
import asyncio
import pathlib
import tempfile
import unittest

from tests.match_test_support import load_plugin_module


class _FakeProvider:
    def __init__(self, calls, dim=4, delay=0.0):
        self._calls = calls
        self._dim = dim
        self._delay = delay

    def meta(self):
        class _Meta:
            id = "fake-embed"
            model = "fake-model"

        return _Meta()

    def get_dim(self):
        # 返回 0 = 静态维度未知，让构建走「首次实测」路径（与真实云端一致）。
        return 0

    async def get_embeddings(self, texts):
        if self._delay:
            await asyncio.sleep(self._delay)
        self._calls.append(list(texts))
        return [[1.0] + [0.0] * (self._dim - 1) for _ in texts]


class _FakeContext:
    def __init__(self, providers):
        self._providers = providers

    def get_all_embedding_providers(self):
        return list(self._providers)


class AutoVectorSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from core.storage import WorldInfoStore

        cls.module = load_plugin_module()
        cls.store_cls = WorldInfoStore

    # -- 脚手架 --------------------------------------------------------

    def _store(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return self.store_cls(pathlib.Path(tmp.name) / "worldinfo")

    def _plugin(self, store, *, vector_enabled=True, provider=True):
        plugin = object.__new__(self.module.Main)
        plugin.logger = None
        plugin.store = store
        plugin.config = None
        plugin._vector_build_state = {
            "running": False, "book_id": "", "book_name": "", "done": 0,
            "total": 0, "error": "", "provider_id": "", "model": "", "summary": None,
        }
        plugin._vector_build_task = None
        plugin._vector_auto_pending = set()
        plugin._vector_auto_pending_all = False
        plugin._embed_calls = []
        plugin.context = _FakeContext(
            [_FakeProvider(plugin._embed_calls)] if provider else []
        )
        store.save_settings({"vector_enabled": vector_enabled})
        return plugin

    def _book(self, store, entries, name="书"):
        return store.add_book({
            "name": name,
            "format": "st_entries_array",
            "entries": [
                {"uid": str(index), "data": data}
                for index, data in enumerate(entries)
            ],
        })

    @staticmethod
    def _eligible(content="c1", key="a"):
        """勾了向量化标记的合格词条。"""
        return {"key": [key], "content": content, "vectorized": True}

    @staticmethod
    def _plain(content="p", key="z"):
        """普通词条：没勾 vectorized，不该触发任何构建。"""
        return {"key": [key], "content": content}

    # -- 三层门控 ------------------------------------------------------

    def test_disabled_makes_zero_tasks_and_zero_requests(self):
        store = self._store()
        book = self._book(store, [self._eligible()])
        plugin = self._plugin(store, vector_enabled=False)

        async def _run():
            return plugin._schedule_auto_vector_sync([str(book["id"])])

        self.assertFalse(asyncio.new_event_loop().run_until_complete(_run()))
        self.assertIsNone(plugin._vector_build_task)
        self.assertEqual(plugin._embed_calls, [])
        self.assertFalse(plugin._vector_build_state["running"])

    def test_no_embedding_provider_makes_zero_tasks(self):
        store = self._store()
        book = self._book(store, [self._eligible()])
        plugin = self._plugin(store, provider=False)

        async def _run():
            # 直接调 inner：外层有异常兜底，走外层会让「忘了判空 handle」
            # 的 bug 被 try/except 吃成 False，测试看不出区别。
            inner = plugin._schedule_auto_vector_sync_inner([str(book["id"])])
            outer = plugin._schedule_auto_vector_sync([str(book["id"])])
            return inner, outer

        inner, outer = asyncio.new_event_loop().run_until_complete(_run())
        self.assertFalse(inner, "没有可用嵌入模型时 inner 必须直接返回 False")
        self.assertFalse(outer)
        self.assertIsNone(plugin._vector_build_task)
        self.assertEqual(plugin._embed_calls, [])

    def test_book_without_eligible_entries_and_cache_is_skipped(self):
        """用户编辑普通词条（没勾 vectorized、书也没有缓存）→ 零任务零请求。"""
        store = self._store()
        book = self._book(store, [self._plain(), self._plain("p2", "y")])
        plugin = self._plugin(store)

        async def _run():
            return plugin._schedule_auto_vector_sync([str(book["id"])])

        self.assertFalse(
            asyncio.new_event_loop().run_until_complete(_run()),
            "没有合格词条也没有旧缓存时不该建任务",
        )
        self.assertIsNone(plugin._vector_build_task)
        self.assertEqual(plugin._embed_calls, [])

    def test_stale_cache_is_cleaned_even_without_eligible_entries(self):
        """最后一条 vectorized 被取消后，旧缓存仍需一次构建来清掉。"""
        store = self._store()
        book = self._book(store, [self._plain()])
        book_id = str(book["id"])
        # 模拟上一次构建留下的缓存（现在已没有合格词条）。
        store.vector_store.save(
            book_id, provider_id="p", model="m", dim=2,
            vectors={"0": [1.0, 0.0]},
        )
        plugin = self._plugin(store)

        async def _run():
            started = plugin._schedule_auto_vector_sync([book_id])
            if plugin._vector_build_task is not None:
                await asyncio.gather(plugin._vector_build_task, return_exceptions=True)
            return started

        self.assertTrue(asyncio.new_event_loop().run_until_complete(_run()))
        self.assertEqual(
            store.vector_store.status(book_id)["indexed"], 0,
            "旧缓存应被 prune_book 清掉",
        )

    def test_eligible_entry_builds_index(self):
        store = self._store()
        book = self._book(store, [self._eligible()])
        book_id = str(book["id"])
        plugin = self._plugin(store)

        async def _run():
            started = plugin._schedule_auto_vector_sync([book_id])
            if plugin._vector_build_task is not None:
                await asyncio.gather(plugin._vector_build_task, return_exceptions=True)
            return started

        self.assertTrue(asyncio.new_event_loop().run_until_complete(_run()))
        self.assertEqual(store.vector_store.status(book_id)["indexed"], 1)
        self.assertTrue(plugin._embed_calls, "合格词条应触发一次真实编码请求")

    def test_disabled_book_is_skipped(self):
        store = self._store()
        book = self._book(store, [self._eligible()])
        book["enabled"] = False
        store.save_book(book, owned=True)
        plugin = self._plugin(store)

        async def _run():
            return plugin._schedule_auto_vector_sync([str(book["id"])])

        self.assertFalse(asyncio.new_event_loop().run_until_complete(_run()))

    # -- 单飞与合并排队 ------------------------------------------------

    def test_running_build_merges_into_pending(self):
        store = self._store()
        book = self._book(store, [self._eligible()])
        plugin = self._plugin(store)
        # 假装已有构建在跑。
        plugin._vector_build_state["running"] = True

        async def _run():
            return plugin._schedule_auto_vector_sync([str(book["id"])])

        self.assertFalse(asyncio.new_event_loop().run_until_complete(_run()))
        self.assertIsNone(plugin._vector_build_task, "已有任务在跑时不该再起一个")
        self.assertEqual(plugin._vector_auto_pending, {str(book["id"])})

    def test_running_build_all_flag(self):
        store = self._store()
        plugin = self._plugin(store, vector_enabled=True)
        plugin._vector_build_state["running"] = True

        async def _run():
            return plugin._schedule_auto_vector_sync(None)

        asyncio.new_event_loop().run_until_complete(_run())
        self.assertTrue(plugin._vector_auto_pending_all)

    def test_pending_drained_after_build_finishes(self):
        """构建正常结束后要真的**再排一个新任务**，并清空待办。"""
        store = self._store()
        book = self._book(store, [self._eligible()])
        book_id = str(book["id"])
        plugin = self._plugin(store)
        plugin._vector_auto_pending = {book_id}

        async def _run():
            await plugin._run_vector_build(
                [store.get_book_view(book_id)],
                self.module.EmbeddingHandle(
                    _FakeProvider(plugin._embed_calls), "fake-embed", "fake-model", 0
                ),
            )
            # 关键断言要在紧跟其后的位置：只看「待办集合空了」是不行的 ——
            # 清空发生在派发分支之前，即使不派发也会是空的。
            follow = plugin._vector_build_task
            self.assertIsNotNone(
                follow, "构建结束后应补排一个新任务来消费待办"
            )
            if follow is not None:
                await asyncio.gather(follow, return_exceptions=True)

        asyncio.new_event_loop().run_until_complete(_run())
        self.assertEqual(store.vector_store.status(book_id)["indexed"], 1)
        self.assertEqual(
            plugin._vector_auto_pending, set(),
            "待办必须清空，否则下次构建会重复补跑",
        )

    def test_cancelled_build_does_not_drain_pending(self):
        """取消（插件重载）时不能补跑 —— 那个实例即将被丢弃。"""
        store = self._store()
        book = self._book(store, [self._eligible()])
        book_id = str(book["id"])
        plugin = self._plugin(store)
        plugin._vector_auto_pending = {book_id}
        # 慢服务商：保证取消发生在「构建已经开始跑」之后，而不是任务还没启动时。
        slow = _FakeProvider(plugin._embed_calls, delay=5.0)

        async def _run():
            task = asyncio.ensure_future(
                plugin._run_vector_build(
                    [store.get_book_view(book_id)],
                    self.module.EmbeddingHandle(slow, "fake-embed", "fake-model", 0),
                )
            )
            # 让构建真正进入 while 循环（已开始等远端），再取消。
            for _ in range(5):
                await asyncio.sleep(0)
            self.assertFalse(task.done(), "前置条件：取消时任务应在运行中")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        asyncio.new_event_loop().run_until_complete(_run())
        self.assertIsNone(plugin._vector_build_task, "取消后不得再排新任务")
        self.assertEqual(plugin._vector_auto_pending, {book_id}, "取消时不应消费待办")

    # -- 异常隔离 ------------------------------------------------------

    def test_scheduling_never_raises(self):
        store = self._store()
        plugin = self._plugin(store)

        class _Boom:
            def get_settings(self):
                raise RuntimeError("boom")

        plugin.store = _Boom()

        async def _run():
            return plugin._schedule_auto_vector_sync(["x"])

        self.assertFalse(asyncio.new_event_loop().run_until_complete(_run()))


class AutoVectorSyncWiringTests(unittest.TestCase):
    """6 个写接口都要挂上触发点，删除类接口则**不应**挂。

    source 级断言：这类「一行调用」极易在后续重构里被顺手删掉，而删掉之后
    功能退化成「必须手动点构建」，单元测试不会报错。
    """

    @classmethod
    def setUpClass(cls):
        cls.source = (
            pathlib.Path(__file__).resolve().parents[1] / "main.py"
        ).read_text(encoding="utf-8")

    def _body(self, name):
        start = self.source.index(f"async def {name}(")
        rest = self.source[start:]
        # 方法体到下一个缩进 4 空格的 def 为止。
        marker = "\n    async def "
        marker2 = "\n    def "
        end = len(rest)
        for candidate in (marker, marker2):
            found = rest.find(candidate, 1)
            if found != -1:
                end = min(end, found)
        return rest[:end]

    def test_expected_endpoints_call_schedule(self):
        for name in (
            "api_entry_save",
            "api_entries_bulk",
            "api_book_copy",
            "api_import",
            "api_book_toggle",
            "api_books_toggle",
        ):
            with self.subTest(endpoint=name):
                self.assertTrue(
                    "_schedule_auto_vector_sync(" in self._body(name),
                    f"{name} 没有挂上自动向量同步触发点",
                )

    def test_settings_save_schedules_on_enable_or_provider_switch(self):
        body = self._body("api_settings_save")
        self.assertIn("prev_settings", body, "缺少旧值快照，无法判断「刚打开」")
        # 状态转换（开开关 / 换模型）必须带 announce=True —— 这是用户主动执行、
        # 期待看到结果的配置变更，真算了向量时该给 INFO。
        self.assertIn("_schedule_auto_vector_sync(None, announce=True)", body)
        self.assertIn("clear_memory()", body)

    def test_delete_endpoints_do_not_call_schedule(self):
        # 删除路径由 storage 层同步清缓存，再排一次任务是纯浪费。
        for name in (
            "api_entry_delete",
            "api_entries_bulk_delete",
            "api_book_delete",
        ):
            with self.subTest(endpoint=name):
                self.assertTrue(
                    "_schedule_auto_vector_sync(" not in self._body(name),
                    f"{name} 不该挂自动向量同步（storage 已清缓存）",
                )


class _RecordingLogger:
    """按级别记录调用，用来断言「这条日志是 INFO 还是 DEBUG」。"""

    def __init__(self):
        self.calls = []

    def debug(self, *a, **k):
        self.calls.append(("debug", a[0] if a else ""))

    def info(self, *a, **k):
        self.calls.append(("info", a[0] if a else ""))

    def warning(self, *a, **k):
        self.calls.append(("warning", a[0] if a else ""))

    def error(self, *a, **k):
        self.calls.append(("error", a[0] if a else ""))

    def levels_for(self, needle):
        return [lvl for lvl, msg in self.calls if needle in str(msg)]


class BuildLogLevelTests(unittest.TestCase):
    """`vector index built` 的级别规则：**built>0 且 announce** 才 INFO。

    两个正交条件：

    * ``built`` —— 自动增量同步每次保存词条都会跑一遍。若书里已有合格条目、
      而用户编辑的是**普通**（未勾 vectorized）词条，后台只核对 hash，
      结果恒为 ``built: 0``、零 API 请求。这种「什么都没发生」的记录一条都不该打。
    * ``announce`` —— 用户主动发起的构建（手动点按钮、设置页开开关 / 换模型）
      期待看到结果，给 INFO；保存词条 / 导入 / 复制 / 启停书触发的静默同步给 DEBUG。
    """

    @classmethod
    def setUpClass(cls):
        from core.storage import WorldInfoStore

        cls.module = load_plugin_module()
        cls.store_cls = WorldInfoStore

    def _run_build(self, *, vectorized: bool, announce: bool):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store_cls(pathlib.Path(tmp.name) / "worldinfo")
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [{
                "uid": "1",
                "data": {"key": ["a"], "content": "c1", "vectorized": vectorized},
            }],
        })
        book_id = str(book["id"])

        calls = []
        provider = _FakeProvider(calls)
        plugin = object.__new__(self.module.Main)
        plugin.store = store
        plugin.config = None
        plugin.context = _FakeContext([provider])
        plugin._vector_build_state = {
            "running": False, "book_id": "", "book_name": "", "done": 0,
            "total": 0, "error": "", "provider_id": "", "model": "", "summary": None,
        }
        plugin._vector_build_task = None
        plugin._vector_auto_pending = set()
        plugin._vector_auto_pending_all = False
        logger = _RecordingLogger()
        plugin.logger = logger

        handle = self.module.EmbeddingHandle(provider, "fake-embed", "fake-model", 0)

        async def _run():
            await plugin._run_vector_build(
                [store.get_book_view(book_id)], handle, announce=announce
            )

        asyncio.new_event_loop().run_until_complete(_run())
        return logger.levels_for("vector index built"), calls

    def test_announced_build_with_new_vectors_logs_info(self):
        """built>0 + announce=True（手动构建 / 开开关 / 换模型）→ INFO。"""
        levels, calls = self._run_build(vectorized=True, announce=True)
        self.assertTrue(calls, "前置条件：合格词条应触发一次真实编码")
        self.assertEqual(levels, ["info"], "用户主动发起的构建应打 INFO")

    def test_silent_sync_with_new_vectors_logs_debug(self):
        """built>0 但 announce=False（保存词条触发）→ DEBUG，不打扰用户。"""
        levels, calls = self._run_build(vectorized=True, announce=False)
        self.assertTrue(calls, "前置条件：合格词条应触发一次真实编码")
        self.assertEqual(
            levels, ["debug"],
            "保存词条触发的静默同步不该打 INFO",
        )
        self.assertNotIn("info", levels)

    def test_zero_new_vectors_is_silent(self):
        """built==0（每轮 In 核对 hash，什么都没算）→ 一条都不打。"""
        for announce in (True, False):
            with self.subTest(announce=announce):
                levels, calls = self._run_build(vectorized=False, announce=announce)
                self.assertEqual(calls, [], "前置条件：没有合格词条就不该发请求")
                self.assertEqual(
                    levels, [],
                    "零新算时不该有任何日志（会把真正的重建淹掉）",
                )

    def test_announce_defaults_to_true_for_manual_build(self):
        """`_run_vector_build` 的 announce 默认必须是 True。

        `api_vector_build`（手动点按钮）不传该参数，靠默认值拿到 INFO；
        若默认值被改成 False，用户的主动操作将彻底静默。
        """
        import inspect

        sig = inspect.signature(self.module.Main._run_vector_build)
        self.assertIs(
            sig.parameters["announce"].default, True,
            "_run_vector_build 的 announce 默认值应为 True（手动构建走默认）",
        )

    def test_auto_sync_defaults_to_silent(self):
        """`_schedule_auto_vector_sync` 的 announce 默认必须是 False。"""
        import inspect

        for name in ("_schedule_auto_vector_sync", "_schedule_auto_vector_sync_inner"):
            with self.subTest(method=name):
                sig = inspect.signature(getattr(self.module.Main, name))
                self.assertIs(
                    sig.parameters["announce"].default, False,
                    f"{name} 的 announce 默认值应为 False（静默同步）",
                )

    def test_announce_propagates_from_scheduler_to_build_task(self):
        """`announce` 必须从调度入口一路透传到 `_run_vector_build`。

        这条链有三段：`_schedule_auto_vector_sync` → `_inner` → `create_task`。
        任何一段漏传都会静默退回默认值 —— 表现是「设置页开开关后仍然没有 INFO」，
        而单看签名默认值和日志分支都发现不了。这里用真实调度跑一遍，
        断言 `_run_vector_build` 收到的 `announce` 与传入的一致。
        """
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store_cls(pathlib.Path(tmp.name) / "worldinfo")
        store.save_settings({"vector_enabled": True})
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [{
                "uid": "1",
                "data": {"key": ["a"], "content": "c1", "vectorized": True},
            }],
        })
        book_id = str(book["id"])

        provider = _FakeProvider([])
        plugin = object.__new__(self.module.Main)
        plugin.store = store
        plugin.config = None
        plugin.context = _FakeContext([provider])
        plugin._vector_build_state = {
            "running": False, "book_id": "", "book_name": "", "done": 0,
            "total": 0, "error": "", "provider_id": "", "model": "", "summary": None,
        }
        plugin._vector_build_task = None
        plugin._vector_auto_pending = set()
        plugin._vector_auto_pending_all = False
        plugin.logger = None

        seen = []

        async def _fake_run(books, handle, *, force=False, announce=True):
            seen.append(announce)

        plugin._run_vector_build = _fake_run

        async def _run():
            plugin._schedule_auto_vector_sync([book_id], announce=True)
            task = plugin._vector_build_task
            self.assertIsNotNone(task, "前置条件：announce=True 应真的建任务")
            await asyncio.gather(task, return_exceptions=True)

        asyncio.new_event_loop().run_until_complete(_run())
        self.assertEqual(
            seen, [True],
            "announce 在 _schedule_auto_vector_sync → _inner → create_task 之间丢了",
        )

    def test_scheduler_default_announce_reaches_build_as_false(self):
        """对照组：不传 announce 时透传的必须是 False。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store_cls(pathlib.Path(tmp.name) / "worldinfo")
        store.save_settings({"vector_enabled": True})
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [{
                "uid": "1",
                "data": {"key": ["a"], "content": "c1", "vectorized": True},
            }],
        })
        book_id = str(book["id"])

        provider = _FakeProvider([])
        plugin = object.__new__(self.module.Main)
        plugin.store = store
        plugin.config = None
        plugin.context = _FakeContext([provider])
        plugin._vector_build_state = {
            "running": False, "book_id": "", "book_name": "", "done": 0,
            "total": 0, "error": "", "provider_id": "", "model": "", "summary": None,
        }
        plugin._vector_build_task = None
        plugin._vector_auto_pending = set()
        plugin._vector_auto_pending_all = False
        plugin.logger = None

        seen = []

        async def _fake_run(books, handle, *, force=False, announce=True):
            seen.append(announce)

        plugin._run_vector_build = _fake_run

        async def _run():
            plugin._schedule_auto_vector_sync([book_id])
            task = plugin._vector_build_task
            self.assertIsNotNone(task, "前置条件：应真的建任务")
            await asyncio.gather(task, return_exceptions=True)

        asyncio.new_event_loop().run_until_complete(_run())
        self.assertEqual(seen, [False], "静默同步应以 announce=False 到底")


if __name__ == "__main__":
    unittest.main()
