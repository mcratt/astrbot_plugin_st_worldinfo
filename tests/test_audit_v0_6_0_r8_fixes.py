"""0.6.0 r8 全量审核修复的回归测试。

本文件锁住 r8 报告里那批「单测通过但线上已失效」的问题。重点是 **P0-1**：
既有向量测试全部直接把原始 ``book`` 递给待测函数，绕过了 ``apply_timed_effects``
这一层，于是「读错键名导致资格判定恒假」这类 bug 完全测不出来。
"""
import asyncio
import json
import pathlib
import sys
import tempfile
import unittest

from core.runtime import apply_timed_effects
from core.vector import cache_signature, l2_normalize
from tests.match_test_support import load_plugin_module

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _unit(*values):
    vec = l2_normalize(values)
    assert vec is not None
    return vec


class _FakeProvider:
    """嵌入服务商替身。查询与条目共用同一套「基向量」，便于构造相似度。"""

    def __init__(self, dim=4):
        self.dim = dim
        self.calls = []

    def meta(self):
        class _Meta:
            id = "fake-embed"
            model = "fake-model"

        return _Meta()

    def get_dim(self):
        # 0 = 静态维度未知：让构建走「首次实测」，与真实云端一致。
        return 0

    async def get_embeddings(self, texts):
        self.calls.append(list(texts))
        return [list(_unit(1, 0, 0, 0)) for _ in texts]


class _FakeContext:
    def __init__(self, providers):
        self._providers = providers

    def get_all_embedding_providers(self):
        return list(self._providers)


class _Plugin:
    """组装一个只依赖 store + context 的 Main 实例（避开 AstrBot 运行时）。"""

    def __init__(self, module, store, provider):
        self.provider = provider
        plugin = object.__new__(module.Main)
        plugin.logger = None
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
        self.plugin = plugin


class CollectVectorHitsThroughRuntimeTests(unittest.TestCase):
    """P0-1：``_collect_vector_hits`` 必须能读 ``apply_timed_effects`` 的输出。

    真实 Hook 路径是 ``apply_timed_effects(books, ...)`` → ``_collect_vector_hits``。
    前者会把条目数据搬到 ``_runtime_data`` 并**剔除 ``"data"`` 键**。旧实现读
    ``item.get("data")``，在真实路径下恒得 ``{}`` → 资格判定恒假 → 整个函数恒
    早退 → 线上向量召回 100% 静默失效，而所有既有单测因直接传原始 book 而全绿。
    """

    @classmethod
    def setUpClass(cls):
        from core.storage import WorldInfoStore

        cls.module = load_plugin_module()
        cls.store_cls = WorldInfoStore

    def _setup(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store_cls(pathlib.Path(tmp.name) / "worldinfo")
        store.save_settings({"vector_enabled": True, "vector_threshold": 0.45})
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [{
                "uid": "1",
                "data": {
                    "key": ["不会命中的关键词"],
                    "content": "语义相关的正文",
                    "vectorized": True,
                },
            }],
        })
        book_id = str(book["id"])
        provider = _FakeProvider()
        wrapper = _Plugin(self.module, store, provider)
        plugin = wrapper.plugin

        handle = self.module.resolve_embedding_provider([provider], "")[0]
        self.assertIsNotNone(handle, "前置条件：应能解析出嵌入 handle")
        asyncio.run(plugin._build_vector_index([store.get_book_view(book_id)], handle))

        status = store.vector_store.status(book_id)
        self.assertEqual(status["indexed"], 1, "前置条件：索引应已建立")
        return store, plugin, book_id, handle

    def test_runtime_data_key_is_present(self):
        """先钉死前提：apply_timed_effects 的输出里确实没有 ``"data"``。"""
        raw = {
            "id": "b1", "name": "b1", "enabled": True, "format": "st",
            "entries": [{"uid": "1", "data": {"key": ["a"], "vectorized": True}}],
        }
        prepared = apply_timed_effects([raw], {"entries": {}}, 1)
        item = prepared[0]["entries"][0]
        self.assertNotIn("data", item, "apply_timed_effects 仍保留 data 键，本测试前提失效")
        self.assertIn("_runtime_data", item)

    def test_hook_path_collects_hits(self):
        """走真实 Hook 路径（先 apply_timed_effects）必须拿到召回结果。"""
        store, plugin, book_id, _handle = self._setup()

        books = [store.get_book_view(book_id)]
        prepared = apply_timed_effects(books, {"entries": {}}, 1)
        hits = asyncio.run(
            plugin._collect_vector_hits(
                prepared, "随便一段查询文本", store.get_settings()
            )
        )
        self.assertIsNotNone(
            hits,
            "真实 Hook 路径下向量召回返回 None（P0-1 回归：读了被剔除的 data 键）",
        )
        self.assertIn((book_id, "1"), hits)

    def test_raw_book_path_still_works(self):
        """兼容路径：未经 apply_timed_effects 的原始 book 仍应被接受。"""
        store, plugin, book_id, _handle = self._setup()

        hits = asyncio.run(
            plugin._collect_vector_hits(
                [store.get_book_view(book_id)], "随便一段查询文本", store.get_settings()
            )
        )
        self.assertIsNotNone(hits, "原始 book 路径不应被破坏")
        self.assertIn((book_id, "1"), hits)

    def test_timed_disabled_entry_is_excluded(self):
        """``_runtime_data`` 已应用 delay/cooldown 禁用，被禁的条目不该召回。"""
        store, plugin, book_id, _handle = self._setup()

        book = store.get_book(book_id)
        # delay=100：本轮 message_count=1 时 apply_timed_effects 会把它标成禁用。
        book["entries"][0]["data"]["delay"] = 100
        store.save_book(book, owned=True)

        prepared = apply_timed_effects(
            [store.get_book_view(book_id)], {"entries": {}}, 1
        )
        hits = asyncio.run(
            plugin._collect_vector_hits(
                prepared, "随便一段查询文本", store.get_settings()
            )
        )
        self.assertIsNone(hits, "被延迟禁用的条目不应进入向量召回")


class EmptyCachePrunedTests(unittest.TestCase):
    """P2-1：取消书内最后一条 ``vectorized`` 后不能残留空缓存文件。

    旧实现只判 ``if not dim``：``same_model`` 仍为真时 ``dim = dim_guess`` 非 0，
    于是跳过 ``prune_book``，反倒写出 ``entries: {}`` 的空文件并保留旧 ``dim``。
    状态条此后显示「维度 4096 / 0 条」这种幽灵文件。
    """

    @classmethod
    def setUpClass(cls):
        from core.storage import WorldInfoStore

        cls.module = load_plugin_module()
        cls.store_cls = WorldInfoStore

    def _build(self, store, plugin, book_id):
        provider = _FakeProvider()
        handle = self.module.resolve_embedding_provider([provider], "")[0]
        return asyncio.run(
            plugin._build_vector_index([store.get_book_view(book_id)], handle)
        )

    def test_last_vectorized_removed_deletes_cache_file(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store_cls(pathlib.Path(tmp.name) / "worldinfo")
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [{
                "uid": "1",
                "data": {"key": ["a"], "content": "c1", "vectorized": True},
            }],
        })
        book_id = str(book["id"])
        plugin = _Plugin(self.module, store, _FakeProvider()).plugin

        self._build(store, plugin, book_id)
        path = store.vector_store.book_path(book_id)
        self.assertTrue(path.exists(), "前置条件：首次构建应产出缓存文件")

        # 用户取消最后一条 vectorized
        doc = store.get_book(book_id)
        doc["entries"][0]["data"]["vectorized"] = False
        store.save_book(doc, owned=True)

        self._build(store, plugin, book_id)
        self.assertFalse(
            path.exists(),
            "取消最后一条 vectorized 后仍残留缓存文件（P2-1 回归）",
        )

    def test_other_entries_unchanged_keeps_cache(self):
        """对照组：仍有合格词条时必须保留缓存。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store_cls(pathlib.Path(tmp.name) / "worldinfo")
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"key": ["a"], "content": "c1", "vectorized": True}},
                {"uid": "2", "data": {"key": ["b"], "content": "c2", "vectorized": True}},
            ],
        })
        book_id = str(book["id"])
        plugin = _Plugin(self.module, store, _FakeProvider()).plugin

        self._build(store, plugin, book_id)
        doc = store.get_book(book_id)
        doc["entries"][0]["data"]["vectorized"] = False
        store.save_book(doc, owned=True)

        self._build(store, plugin, book_id)
        status = store.vector_store.status(book_id)
        self.assertEqual(status["indexed"], 1, "剩下的合格词条应保留缓存")


class _FakeQueryRequest:
    def __init__(self, query=None):
        self.query = query or {}


class VectorStatusSkipsDisabledBooksTests(unittest.TestCase):
    """P2-2：``/vector/status`` 汇总不能把禁用书的合格条目算进 ``total``。

    构建逻辑跳过禁用书，若汇总不跳过，状态条会永久显示一个建成不了的数字。
    """

    @classmethod
    def setUpClass(cls):
        from core.storage import WorldInfoStore

        cls.module = load_plugin_module()
        cls.store_cls = WorldInfoStore

    def _status(self, plugin, query=None):
        from unittest import mock

        async def _run():
            return await plugin.api_vector_status()

        with mock.patch.object(
            self.module, "request", _FakeQueryRequest(query), create=True
        ):
            resp = asyncio.run(_run())
        # json_response 返回的是框架对象；用它的 body 取数据。
        body = getattr(resp, "body", None) or getattr(resp, "content", None)
        if isinstance(body, (bytes, bytearray)):
            return json.loads(body.decode("utf-8"))
        return json.loads(resp if isinstance(resp, str) else json.dumps(resp))

    def test_disabled_book_excluded_from_total(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store_cls(pathlib.Path(tmp.name) / "worldinfo")
        enabled = store.add_book({
            "name": "启用书", "format": "st_entries_array",
            "entries": [
                {"uid": str(i), "data": {"key": [f"k{i}"], "content": "c", "vectorized": True}}
                for i in range(3)
            ],
        })
        disabled = store.add_book({
            "name": "禁用书", "format": "st_entries_array",
            "entries": [
                {"uid": str(i), "data": {"key": [f"d{i}"], "content": "c", "vectorized": True}}
                for i in range(5)
            ],
        })
        doc = store.get_book(str(disabled["id"]))
        doc["enabled"] = False
        store.save_book(doc, owned=True)

        plugin = _Plugin(self.module, store, _FakeProvider()).plugin
        data = self._status(plugin)

        self.assertEqual(
            data["total"], 3,
            "禁用书的 5 条被算进了 total（P2-2 回归）；建索引时是跳过它们的",
        )
        ids = [b["id"] for b in data["books"]]
        self.assertIn(str(enabled["id"]), ids)
        self.assertNotIn(str(disabled["id"]), ids)

    def test_explicit_book_id_still_returns_disabled_book(self):
        """显式查某本（即使已禁用）仍要返回它，不能把功能修成看不见。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store_cls(pathlib.Path(tmp.name) / "worldinfo")
        book = store.add_book({
            "name": "禁用书", "format": "st_entries_array",
            "entries": [{"uid": "1", "data": {"key": ["a"], "content": "c", "vectorized": True}}],
        })
        book_id = str(book["id"])
        doc = store.get_book(book_id)
        doc["enabled"] = False
        store.save_book(doc, owned=True)

        plugin = _Plugin(self.module, store, _FakeProvider()).plugin
        data = self._status(plugin, {"book_id": book_id})

        self.assertEqual([b["id"] for b in data["books"]], [book_id])
        self.assertEqual(data["total"], 1)


class IntegerZeroUidTests(unittest.TestCase):
    """P3-3：整数 ``0`` 是合法 UID，不能被 ``or`` 链吞掉。

    数组型世界书（``st_entries_array``）首项下标就是 ``"0"``。旧写法
    ``str(item.get("uid") or data.get("uid") or "")`` 把 ``0`` 当空值，
    那条条目永远进不了召回池 —— 界面上表现为「勾了 vectorized 却一直待索引」。
    """

    def test_coerce_uid_keeps_zero(self):
        self.assertEqual(
            load_plugin_module()._coerce_uid(0), "0",
            "int 0 被当成了空值（P3-3 回归）",
        )
        self.assertEqual(load_plugin_module()._coerce_uid("0"), "0")
        self.assertEqual(load_plugin_module()._coerce_uid(None), "")
        self.assertEqual(load_plugin_module()._coerce_uid(7), "7")

    def test_zero_uid_eligible_set_includes_it(self):
        from core.storage import WorldInfoStore

        module = load_plugin_module()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = WorldInfoStore(pathlib.Path(tmp.name) / "worldinfo")
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [{
                "uid": 0,
                "data": {"key": ["a"], "content": "c1", "vectorized": True},
            }],
        })
        plugin = _Plugin(module, store, _FakeProvider()).plugin
        self.assertEqual(plugin._vector_eligible_uids(str(book["id"])), {"0"})

    def test_zero_uid_reaches_recall_pool(self):
        """同一坑在 ``_collect_vector_hits`` 里也要堵住（两处独立的取值点）。

        只测 ``_vector_eligible_uids`` 不够：那是状态统计路径，Hook 召回是另一份
        复制粘贴的 UID 提取逻辑，漏改一处就表现为「界面上显示已索引、但永远召
        不回」。
        """
        from core.storage import WorldInfoStore

        module = load_plugin_module()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = WorldInfoStore(pathlib.Path(tmp.name) / "worldinfo")
        store.save_settings({"vector_enabled": True, "vector_threshold": 0.45})
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [{
                "uid": 0,
                "data": {"key": ["不会命中的关键词"], "content": "正文",
                         "vectorized": True},
            }],
        })
        book_id = str(book["id"])
        provider = _FakeProvider()
        plugin = _Plugin(module, store, provider).plugin
        handle = module.resolve_embedding_provider([provider], "")[0]
        asyncio.run(plugin._build_vector_index([store.get_book_view(book_id)], handle))
        self.assertEqual(
            store.vector_store.status(book_id)["indexed"], 1,
            "前置条件：索引应已建立",
        )

        prepared = apply_timed_effects(
            [store.get_book_view(book_id)], {"entries": {}}, 1
        )
        hits = asyncio.run(
            plugin._collect_vector_hits(
                prepared, "随便一段查询文本", store.get_settings()
            )
        )
        self.assertIsNotNone(hits, "uid=0 的条目没进召回池（P3-3 回归）")
        self.assertIn((book_id, "0"), hits)


class StaleEntriesPruneTests(unittest.TestCase):
    """P3-5：``prune_stale_entries`` 删空时不能留空缓存文件。"""

    def test_pruning_all_entries_removes_file(self):
        from core.vector import VectorStore

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = VectorStore(pathlib.Path(tmp.name) / "vectors")
        store.save(
            "b", provider_id="p", model="m", dim=2,
            vectors={"1": _unit(1, 0), "2": _unit(0, 1)},
        )
        path = store.book_path("b")
        self.assertTrue(path.exists())

        removed = store.prune_stale_entries("b", [])
        self.assertEqual(removed, 2)
        self.assertFalse(
            path.exists(),
            "全部条目被剔除后仍留下空缓存文件（P3-5 回归）",
        )

    def test_partial_prune_keeps_file_and_hashes(self):
        """对照组：还有条目时要保留文件与 h 字段（供下次增量复用）。"""
        from core.vector import VectorStore

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = VectorStore(pathlib.Path(tmp.name) / "vectors")
        store.save(
            "b", provider_id="p", model="m", dim=2,
            vectors={"1": _unit(1, 0), "2": _unit(0, 1)},
            hashes={"1": "h1", "2": "h2"},
        )
        removed = store.prune_stale_entries("b", ["1"])
        self.assertEqual(removed, 1)
        raw = json.loads(store.book_path("b").read_text(encoding="utf-8"))
        self.assertEqual(list(raw["entries"]), ["1"])
        self.assertEqual(raw["entries"]["1"]["h"], "h1")


class CorruptMetaStatusTests(unittest.TestCase):
    """P3-6：坏 ``meta`` 不能让 ``status()`` 抛异常（每秒轮询会变 500）。"""

    def _store_with_meta(self, meta):
        from core.vector import VectorStore

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = VectorStore(pathlib.Path(tmp.name) / "vectors")
        path = store.book_path("b")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"meta": meta, "entries": {"1": {"v": "AAAA"}}}),
            encoding="utf-8",
        )
        return store

    def test_non_numeric_dim_does_not_raise(self):
        for bad in ({"dim": "abc", "built_at": 1}, {"dim": [1, 2], "built_at": 1},
                    {"dim": 4, "built_at": "oops"}):
            with self.subTest(meta=bad):
                store = self._store_with_meta(bad)
                status = store.status("b")  # 不得抛
                self.assertEqual(status["indexed"], 0, "坏 meta 应整体回退空状态")

    def test_good_meta_still_parsed(self):
        store = self._store_with_meta(
            {"dim": 4096, "built_at": 123, "provider_id": "p", "model": "m"}
        )
        status = store.status("b")
        self.assertEqual(status["dim"], 4096)
        self.assertEqual(status["built_at"], 123)
        self.assertEqual(status["indexed"], 1)


class UidCoercionParityTests(unittest.TestCase):
    """UID 字符串化必须在三个模块保持同一语义。

    历史上这个坑修过两次（``core/storage.py::_uid_str``、``main.py::_coerce_uid``），
    但仍有两处漏网写成 ``str(item.get("uid", data.get("uid", "")))`` ——
    **键存在但值为 null 时不走 default**，``str(None)`` 得到字面量 ``"None"``。
    后果是白算一次 embedding，并在缓存里留下永远匹配不上的 ``"None"`` 记录。

    这里同时钉住「行为一致」和「不得再退回旧写法」。
    """

    @classmethod
    def setUpClass(cls):
        from core.storage import _uid_str

        cls.module = load_plugin_module()
        cls.store_uid = staticmethod(_uid_str)

    def test_behaviour_matches_storage_helper(self):
        for value in (None, 0, "0", 7, "7", "", "  x  ", True, False):
            with self.subTest(value=value):
                self.assertEqual(
                    self.module._coerce_uid(value),
                    self.store_uid(value),
                    f"_coerce_uid 与 _uid_str 对 {value!r} 的结论不一致",
                )

    def test_null_uid_does_not_become_literal_none(self):
        self.assertEqual(self.module._coerce_uid(None), "")
        self.assertNotEqual(
            self.module._coerce_uid(None), "None",
            'uid 为 null 时产生了假 UID "None"',
        )

    def test_no_legacy_uid_extraction_remains(self):
        """全库不得再有 ``str(item.get("uid", ...))`` 这种漏网写法。"""
        root = pathlib.Path(__file__).resolve().parents[1]
        for rel in ("main.py", "core/storage.py"):
            source = (root / rel).read_text(encoding="utf-8")
            with self.subTest(file=rel):
                self.assertNotIn(
                    'str(item.get("uid", ', source,
                    f"{rel} 仍有会产出 'None' 的旧式 UID 提取",
                )

    def test_build_index_skips_null_uid_entry(self):
        """uid=null 的条目不该被建索引（否则白算 embedding + 留假键）。"""
        from core.storage import WorldInfoStore

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = WorldInfoStore(pathlib.Path(tmp.name) / "worldinfo")
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"key": ["a"], "content": "c1", "vectorized": True}},
                {"uid": None, "data": {"key": ["b"], "content": "c2", "vectorized": True}},
            ],
        })
        book_id = str(book["id"])
        provider = _FakeProvider()
        plugin = _Plugin(self.module, store, provider).plugin
        handle = self.module.resolve_embedding_provider([provider], "")[0]

        summary = asyncio.run(
            plugin._build_vector_index([store.get_book_view(book_id)], handle)
        )
        self.assertEqual(summary["built"], 1, "空 UID 条目不应参与构建")

        path = store.vector_store.book_path(book_id)
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotIn(
                "None", raw["entries"], '缓存里出现了假 UID "None"',
            )


class StaleVectorsDroppedOnWriteTests(unittest.TestCase):
    """构建期间条目失去资格时，落盘必须收窄（r8 复审 P3）。

    构建用快照跑几分钟，期间用户可能把书里的 ``vectorized`` 全取消。
    只检查文件存在性的话，``kept`` 里那批已不合格的向量会被原样写回 ——
    白占磁盘、``status()`` 读到旧 ``dim``。
    """

    @classmethod
    def setUpClass(cls):
        from core.storage import WorldInfoStore

        cls.module = load_plugin_module()
        cls.store_cls = WorldInfoStore

    def _setup(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store_cls(pathlib.Path(tmp.name) / "worldinfo")
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"key": ["a"], "content": "c1", "vectorized": True}},
                {"uid": "2", "data": {"key": ["b"], "content": "c2", "vectorized": True}},
            ],
        })
        provider = _FakeProvider()
        plugin = _Plugin(self.module, store, provider).plugin
        handle = self.module.resolve_embedding_provider([provider], "")[0]
        return store, plugin, handle, str(book["id"])

    def test_entries_losing_eligibility_are_dropped(self):
        store, plugin, handle, book_id = self._setup()
        # 快照在「两条都合格」时拍下 —— 模拟构建开始时
        snapshot = store.get_book_view(book_id)

        # 构建期间用户取消了其中一条的 vectorized
        doc = store.get_book(book_id)
        doc["entries"][1]["data"]["vectorized"] = False
        store.save_book(doc, owned=True)

        asyncio.run(plugin._build_vector_index([snapshot], handle))

        path = store.vector_store.book_path(book_id)
        self.assertTrue(path.exists())
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(
            sorted(raw["entries"]), ["1"],
            "构建期间取消 vectorized 的条目仍被写进缓存（r8 P3 回归）",
        )

    def test_all_entries_ineligible_prunes_cache(self):
        store, plugin, handle, book_id = self._setup()
        snapshot = store.get_book_view(book_id)

        doc = store.get_book(book_id)
        for entry in doc["entries"]:
            entry["data"]["vectorized"] = False
        store.save_book(doc, owned=True)

        asyncio.run(plugin._build_vector_index([snapshot], handle))
        self.assertFalse(
            store.vector_store.book_path(book_id).exists(),
            "全部失去资格后应删缓存，而不是写回旧向量",
        )

    def test_still_eligible_entries_survive(self):
        """对照组：期间没变的条目必须保住（不能修成「一律清空」）。"""
        store, plugin, handle, book_id = self._setup()
        snapshot = store.get_book_view(book_id)
        asyncio.run(plugin._build_vector_index([snapshot], handle))
        path = store.vector_store.book_path(book_id)
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(sorted(raw["entries"]), ["1", "2"])


if __name__ == "__main__":
    unittest.main()
