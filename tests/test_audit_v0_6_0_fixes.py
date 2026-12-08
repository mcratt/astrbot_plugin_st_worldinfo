"""0.6.0 全量审核修复的回归测试（P2 / P3 部分）。

P1 的修复已在 ``test_audit_v0_5_4_macros_and_separator.py``（宏安全）与
``test_vector_v0_6_0.py``（P1-3 维度回滚、资格口径、V2 keys）里覆盖。

本文件锁住：

* **P2-1**：``-10**9`` 哨兵会让超大 ``sticky`` / ``cooldown`` 在首轮误触发。
* **P2-2**：补扫排除延迟条目必须认布尔写法 ``delayUntilRecursion: true``。
* **P2-3**：递归缓冲写入前要展开 ``{{user}}`` / ``{{char}}``。
* **P2-5**：后台构建期间书被删掉时不得把缓存写回来。
* **P2-7**：``VectorStore.save`` 的 ``os.replace`` 要能容忍瞬时 ``PermissionError``。
* **P3-1**：补扫命中要计入 ``evaluated_ids``（否则 scanned_count < activated）。
"""
import json
import pathlib
import random
import tempfile
import unittest
from unittest import mock

from core.matcher import scan_worldbooks
from core.runtime import apply_timed_effects
from core.vector import VectorStore, l2_normalize
from tests.match_test_support import FakeRequest, load_plugin_module


def _unit(*values):
    vec = l2_normalize(values)
    assert vec is not None
    return vec


def _book(entries, book_id="b1"):
    return {
        "id": book_id, "name": book_id, "enabled": True, "format": "st",
        "entries": [{"uid": str(index), "data": data} for index, data in enumerate(entries)],
    }


# ---------------------------------------------------------------------------
# P2-1：-10**9 哨兵
# ---------------------------------------------------------------------------


class StickySentinelTests(unittest.TestCase):
    """从未激活的条目不得因 ``-10**9`` 哨兵而落入 sticky / cooldown 窗口。

    ST 用户常用 ``sticky: 9999999999`` 表示「触发后永久常驻」。若「从未激活」
    用 ``-10**9`` 表示，则 ``elapsed = message_count - (-10**9)`` ≈ 1e9，
    恰好落在 ``0 < elapsed <= sticky`` 里 —— 从未命中的条目会在**第 1 轮**就被
    强制常驻（或直接被 cooldown 禁用）。
    """

    def _run(self, data, message_count=1, state=None):
        books = [_book([data])]
        prepared = apply_timed_effects(books, state or {"entries": {}}, message_count)
        return prepared[0]["entries"][0]["_runtime_data"]

    def test_huge_sticky_does_not_force_never_activated_entry(self):
        runtime = self._run({"key": ["k"], "content": "c", "sticky": 9_999_999_999})
        self.assertFalse(
            runtime.get("constant"),
            "从未激活的条目被超大 sticky 强制常驻（P2-1 回归）",
        )
        self.assertFalse(runtime.get("_worldinfo_sticky_forced"))

    def test_huge_cooldown_does_not_disable_never_activated_entry(self):
        runtime = self._run({"key": ["k"], "content": "c", "cooldown": 9_999_999_999})
        self.assertFalse(
            runtime.get("disable"),
            "从未激活的条目被超大 cooldown 直接禁用（P2-1 回归）",
        )

    def test_activated_entry_still_gets_sticky(self):
        # 对照组：真正激活过的条目照常进入 sticky 窗口。
        state = {"entries": {"b1:0": {"last_activated_message_count": 3}}}
        runtime = self._run(
            {"key": ["k"], "content": "c", "sticky": 5}, message_count=5, state=state
        )
        self.assertTrue(runtime.get("constant"))
        self.assertTrue(runtime.get("_worldinfo_sticky_forced"))

    def test_activated_entry_still_gets_cooldown(self):
        state = {"entries": {"b1:0": {"last_activated_message_count": 3}}}
        runtime = self._run(
            {"key": ["k"], "content": "c", "cooldown": 5}, message_count=5, state=state
        )
        self.assertTrue(runtime.get("disable"))

    def test_legacy_last_activated_key_also_guarded(self):
        # 旧 state 只有 `last_activated` 时同样不能误触发。
        state = {"entries": {"b1:0": {}}}
        runtime = self._run(
            {"key": ["k"], "content": "c", "sticky": 9_999_999_999}, state=state
        )
        self.assertFalse(runtime.get("constant"))


# ---------------------------------------------------------------------------
# P2-2：补扫排除延迟条目要认 bool
# ---------------------------------------------------------------------------


class SweepDelayBoolTests(unittest.TestCase):
    """``delayUntilRecursion: true`` 必须被补扫排除。

    ``_safe_int(True, 0)`` 返回 0（布尔被当成非法值），于是这类条目会漏过排除、
    进入补扫，并把原本正确的 ``delay_unreleased`` 覆写成误导性的 ``delay_initial``。
    """

    def test_bool_delay_excluded_from_sweep(self):
        # 关键词只在最早一段历史里：主扫看不到，只能靠补扫。
        segments = ["暂缓条目在此", "s2", "s3", "s4", "now"]
        result = scan_worldbooks(
            [_book([{
                "key": ["暂缓条目"],
                "content": "c",
                "delayUntilRecursion": True,  # 布尔写法
            }])],
            segments,
            rng=random.Random(1),
            scan_depth=1,
            min_activations=2,
            min_activations_depth_max=5,
        )
        self.assertEqual(
            [str(item["uid"]) for item in result["activated"]], [],
            "布尔延迟条目被补扫激活了（P2-2 回归）",
        )

    def test_exclusion_uses_normalize_not_safe_int(self):
        """排除条件必须用 ``normalize_recursion_delay``。

        这是 P2-2 的根因所在，比「是否被激活」更直接：``_safe_int(True, 0)``
        返回 0（布尔被视为非法值），而 ``normalize_recursion_delay(True)`` 返回 1。
        两者对布尔写法的判定相反，正是旧实现的 bug。
        """
        from core.matcher import _safe_int, normalize_recursion_delay

        self.assertEqual(normalize_recursion_delay(True), 1)
        self.assertEqual(_safe_int(True, 0), 0, "对照组：_safe_int 对 bool 返回默认值")

    def test_sweep_exclusion_uses_normalize_recursion_delay(self):
        """补扫的延迟排除必须调用 ``normalize_recursion_delay``。

        「是否被激活」区分不了新旧实现：``recursion_level=0`` 时延迟条目本来
        就返回 ``MISS_DELAY_INITIAL`` 且不激活。真正的差异在 ``miss_report``
        的被覆写原因上，而那依赖递归轮时序、非常脆。

        所以这里做**结构断言**：补扫循环里那一行必须用
        ``normalize_recursion_delay`` 而不是 ``_safe_int`` —— 后者对布尔写法
        返回 0，正是 P2-2 的根因。
        """
        source = (
            pathlib.Path(__file__).resolve().parents[1] / "core" / "matcher.py"
        ).read_text(encoding="utf-8")
        # 补扫循环里排除延迟条目的那一行
        self.assertIn(
            'if normalize_recursion_delay(entry.get("delayUntilRecursion")) > 0:',
            source,
            "补扫的延迟排除没有用 normalize_recursion_delay（P2-2 回归）",
        )
        # 且 `_safe_int` 版本不应再出现在补扫的排除条件里。
        self.assertNotIn(
            'if _safe_int(entry.get("delayUntilRecursion"), 0) > 0:',
            source,
            "补扫仍用 _safe_int 判定延迟（P2-2 回归）",
        )

    def test_numeric_delay_still_excluded(self):
        segments = ["暂缓条目在此", "s2", "s3", "s4", "now"]
        result = scan_worldbooks(
            [_book([{"key": ["暂缓条目"], "content": "c", "delayUntilRecursion": 2}])],
            segments,
            rng=random.Random(1),
            scan_depth=1,
            min_activations=2,
            min_activations_depth_max=5,
        )
        self.assertEqual([str(item["uid"]) for item in result["activated"]], [])


class SweepScanDepthParityTests(unittest.TestCase):
    """P3-1：补扫的「显式局部 scanDepth」排除必须与 ``_effective_scan_depth`` 同口径。

    该函数把 ``scanDepth`` 交给 ``_safe_int(.., -1)``，**只有 >= 0 才算显式**，
    否则回退全局深度。补扫旧写裸 ``is not None`` 判断，于是 ``""`` / ``-1`` /
    ``"abc"`` 这类脏值被误当成「已按局部深度精确扫过」而跳过补扫 —— 但它们实际
    走全局深度，第一轮没命中就再也补不到。
    """

    def test_safe_int_parity_for_dirty_values(self):
        from core.matcher import _safe_int

        # 只有这些是「显式局部深度」
        for ok in (0, 1, 5, "3", "  7 "):
            self.assertGreaterEqual(_safe_int(ok, -1), 0, f"{ok!r} 应算显式深度")
        # 这些都应回退全局深度（< 0），不该被排除
        for bad in ("", "abc", -1, -5, None, [], {}):
            self.assertLess(
                _safe_int(bad, -1), 0,
                f"{bad!r} 不该被当成显式局部深度（P3-1 回归）",
            )

    def test_sweep_uses_safe_int_parity(self):
        """结构断言：补扫的 scanDepth 排除必须用 ``_safe_int(.., -1) >= 0``。"""
        source = (
            pathlib.Path(__file__).resolve().parents[1] / "core" / "matcher.py"
        ).read_text(encoding="utf-8")
        self.assertIn(
            'if _safe_int(entry.get("scanDepth"), -1) >= 0:',
            source,
            "补扫的 scanDepth 排除没有与 _effective_scan_depth 同口径（P3-1）",
        )
        self.assertNotIn(
            'if entry.get("scanDepth") is not None:',
            source,
            "补扫仍用裸 is not None 判定 scanDepth（P3-1 回归）",
        )

    def test_dirty_scan_depth_still_swept(self):
        """脏 scanDepth 的条目应参与补扫（关键词只在更早历史里）。"""
        segments = ["脏深度条目在此", "s2", "s3", "s4", "now"]
        result = scan_worldbooks(
            [_book([{
                "key": ["脏深度条目"],
                "content": "c",
                "scanDepth": "",      # 脏值 → 应回退全局深度
            }])],
            segments,
            rng=random.Random(1),
            scan_depth=1,
            min_activations=1,
            min_activations_depth_max=5,
        )
        uids = [str(item["uid"]) for item in result["activated"]]
        self.assertEqual(
            uids, ["0"],
            "脏 scanDepth 的条目被补扫跳过了（P3-1 回归）",
        )


# ---------------------------------------------------------------------------
# P3-2：负 message_count 下 delay 快慢路径口径一致
# ---------------------------------------------------------------------------


class DelayZeroNegativeClockTests(unittest.TestCase):
    """``delay == 0`` 时两条路径必须给出同一结论（P3-2）。

    快路径 ``_fill_from_cache`` 写 ``record.delay and message_count < record.delay``；
    慢路径 ``apply_timed_effects`` 旧写裸 ``message_count < delay``。当
    ``message_count`` 为负（例如刚 /reset 后时钟回绕）且 ``delay == 0`` 时，
    ``-1 < 0`` 成立 → 慢路径把条目禁用，而快路径可正常使用。
    """

    def test_delay_zero_not_disabled_at_negative_clock(self):
        books = [_book([{"key": ["a"], "content": "c", "delay": 0}])]
        prepared = apply_timed_effects(books, {"entries": {}}, -1)
        data = prepared[0]["entries"][0]["_runtime_data"]
        self.assertFalse(
            bool(data.get("disable")),
            "delay=0 的条目在负时钟下被误禁用（P3-2 回归）",
        )

    def test_positive_delay_still_disables(self):
        """对照组：真正的延迟条目仍要被禁用。"""
        books = [_book([{"key": ["a"], "content": "c", "delay": 5}])]
        prepared = apply_timed_effects(books, {"entries": {}}, 1)
        data = prepared[0]["entries"][0]["_runtime_data"]
        self.assertTrue(bool(data.get("disable")))

    def test_source_parity_between_paths(self):
        """结构断言：两条路径的 delay 判断都带 ``delay and`` 前置。"""
        source = (
            pathlib.Path(__file__).resolve().parents[1] / "core" / "runtime.py"
        ).read_text(encoding="utf-8")
        self.assertIn("if delay and message_count < delay:", source)
        self.assertIn("if record.delay and message_count < record.delay:", source)


# ---------------------------------------------------------------------------
# P2-3：递归缓冲展开宏
# ---------------------------------------------------------------------------


class RecursionBufferMacroTests(unittest.TestCase):
    """条目 A 的正文写进递归缓冲前必须展开宏。

    否则「A 正文含 ``{{char}} leads the guild``」在下一轮无法命中
    「B 的关键词 ``{{char}} leads``」—— B 的键展开成真实角色名，而缓冲里
    仍是字面量。
    """

    def test_recursion_buffer_expands_macro(self):
        books = [_book([
            # A：关键词命中本轮，正文含宏
            {"key": ["触发词"], "content": "{{char}} leads the guild",
             "order": 100},
            # B：只有递归缓冲里有展开后的文本才能命中
            {"key": ["Exia leads"], "content": "B 命中", "order": 200},
        ])]
        result = scan_worldbooks(
            books, ["触发词"],
            rng=random.Random(1),
            scan_depth=1,
            recursive=True,
            max_recursion_steps=5,
            macro_char="Exia",
        )
        uids = sorted(str(item["uid"]) for item in result["activated"])
        self.assertIn("1", uids, "递归缓冲未展开宏，B 未被激活（P2-3 回归）")

    def test_no_macro_args_buffer_unchanged(self):
        # 对照组：不传宏时缓冲保持原样，B 不应命中。
        books = [_book([
            {"key": ["触发词"], "content": "{{char}} leads the guild", "order": 100},
            {"key": ["Exia leads"], "content": "B 命中", "order": 200},
        ])]
        result = scan_worldbooks(
            books, ["触发词"], rng=random.Random(1), scan_depth=1,
            recursive=True, max_recursion_steps=5,
        )
        uids = sorted(str(item["uid"]) for item in result["activated"])
        self.assertNotIn("1", uids)


# ---------------------------------------------------------------------------
# P3-1：补扫命中计入 evaluated_ids
# ---------------------------------------------------------------------------


class SweepEvaluatedCountTests(unittest.TestCase):
    """常规 0 命中 + 补扫命中时，``scanned_count`` 不得小于激活数。"""

    def test_sweep_hit_counted_as_scanned(self):
        segments = ["早期命中词在此", "s2", "s3", "s4", "now"]
        result = scan_worldbooks(
            [_book([{"key": ["早期命中词"], "content": "c"}])],
            segments,
            rng=random.Random(1),
            scan_depth=1,
            min_activations=2,
            min_activations_depth_max=5,
        )
        activated = len(result["activated"])
        self.assertEqual(activated, 1)
        self.assertGreaterEqual(
            result["scanned_count"], activated,
            "补扫命中未计入 evaluated_ids（P3-1 回归）",
        )


# ---------------------------------------------------------------------------
# P2-7：os.replace 的 PermissionError 重试
# ---------------------------------------------------------------------------


class ReplaceRetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name) / "vectors"
        self.store = VectorStore(self.root)

    def test_transient_permission_error_is_retried(self):
        import os as _os

        real_replace = _os.replace
        calls = {"n": 0}

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise PermissionError("locked by antivirus")
            return real_replace(src, dst)

        with mock.patch("core.vector.os.replace", side_effect=flaky):
            self.store.save(
                "b", provider_id="p", model="m", dim=2, vectors={"1": _unit(1, 0)}
            )
        self.assertEqual(calls["n"], 3, "应重试到成功（前 2 次 PermissionError）")
        self.assertIsNotNone(self.store.load("b"))

    def test_persistent_permission_error_raises(self):
        with mock.patch("core.vector.os.replace", side_effect=PermissionError("nope")):
            with self.assertRaises(PermissionError):
                self.store.save(
                    "b", provider_id="p", model="m", dim=2, vectors={"1": _unit(1, 0)}
                )


# ---------------------------------------------------------------------------
# P2-5：构建期间书被删掉
# ---------------------------------------------------------------------------


class BuildSkipsDeletedBookTests(unittest.TestCase):
    """后台构建落盘前要确认书文件还在，否则会把已删书的缓存写回来。

    ⚠️ 不能只断言「构建后缓存不存在」：``_build_vector_index()`` 末尾的
    ``prune_missing()`` 会把孤儿缓存清掉，于是即使中途 save 了也观察不到
    （实测变异验证会存活）。必须直接监视 ``vector_store.save`` 是否**被调用**。
    """

    @classmethod
    def setUpClass(cls):
        from core.storage import WorldInfoStore

        cls.module = load_plugin_module()
        cls.store_cls = WorldInfoStore

    def test_save_not_called_for_deleted_book(self):
        import asyncio

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store_cls(pathlib.Path(tmp.name) / "worldinfo")
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [{"uid": "1", "data": {"key": ["a"], "content": "c1",
                                              "vectorized": True}}],
        })
        book_id = str(book["id"])
        # 构建用的快照（模拟「构建开始时书还在」）
        snapshot = store.get_book_view(book_id)

        # 用户在这一刻删掉了书
        store.delete_book(book_id)

        class _Handle:
            provider_id = "p"
            model = "m"
            dim = 0

            async def get_embeddings(self, texts):
                return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

        handle = self.module.EmbeddingHandle(_Handle(), "p", "m", 0)
        plugin = object.__new__(self.module.Main)
        plugin.logger = None
        plugin.store = store
        plugin._vector_build_state = {
            "running": False, "book_id": "", "book_name": "", "done": 0,
            "total": 0, "error": "", "provider_id": "", "model": "", "summary": None,
        }
        with mock.patch.object(
            store.vector_store, "save", wraps=store.vector_store.save
        ) as save_spy:
            asyncio.run(plugin._build_vector_index([snapshot], handle))
        self.assertEqual(
            save_spy.call_count, 0,
            "已删书的向量缓存被后台构建写回来了（P2-5 回归）",
        )

    def test_save_still_called_for_existing_book(self):
        # 对照组：书还在时正常落盘，不能「修坏另一个」。
        import asyncio

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store_cls(pathlib.Path(tmp.name) / "worldinfo")
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [{"uid": "1", "data": {"key": ["a"], "content": "c1",
                                              "vectorized": True}}],
        })
        snapshot = store.get_book_view(str(book["id"]))

        class _Handle:
            provider_id = "p"
            model = "m"
            dim = 0

            async def get_embeddings(self, texts):
                return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

        plugin = object.__new__(self.module.Main)
        plugin.logger = None
        plugin.store = store
        plugin._vector_build_state = {
            "running": False, "book_id": "", "book_name": "", "done": 0,
            "total": 0, "error": "", "provider_id": "", "model": "", "summary": None,
        }
        handle = self.module.EmbeddingHandle(_Handle(), "p", "m", 0)
        with mock.patch.object(
            store.vector_store, "save", wraps=store.vector_store.save
        ) as save_spy:
            asyncio.run(plugin._build_vector_index([snapshot], handle))
        self.assertEqual(save_spy.call_count, 1)

    # ------------------------------------------------------------------

    def test_dimension_rollback_keeps_content_hashes(self):
        """换维回滚不得清空 ``hashes``，否则永久失去增量复用。

        ``hashes`` 在 while 循环**之前**就为全体 ``indexable`` 填好了，循环内
        从不重写。回滚分支若顺手 ``hashes.clear()``，本次落盘会丢掉所有 ``"h"``
        字段 —— 下一次构建的 ``existing_hashes`` 为空、``cached_vec is not None
        and existing_hashes.get(uid) == digest`` 恒假，于是整本重算。
        换一次维度就再也要不回增量复用了。
        """
        import asyncio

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
        snapshot = store.get_book_view(book_id)

        def _handle_for(dim):
            class _H:
                provider_id = "p"
                model = "m"
                # 静态维度未知 —— 这正是「远端可以在后台换维度」的场景，
                # 也是回滚分支唯一会被触发的路径。
                static_dim = 0

                async def get_embeddings(self, texts):
                    return [[1.0] + [0.0] * (dim - 1) for _ in texts]

            return self.module.EmbeddingHandle(_H(), "p", "m", 0)

        plugin = object.__new__(self.module.Main)
        plugin.logger = None
        plugin.store = store
        plugin._vector_build_state = {
            "running": False, "book_id": "", "book_name": "", "done": 0,
            "total": 0, "error": "", "provider_id": "", "model": "", "summary": None,
        }

        # 第一次：2 维，正常落盘并带上 hash。
        asyncio.run(plugin._build_vector_index([snapshot], _handle_for(2)))
        raw = json.loads(store.vector_store.book_path(book_id).read_text(encoding="utf-8"))
        self.assertEqual(raw["meta"]["dim"], 2)
        self.assertTrue(all("h" in rec for rec in raw["entries"].values()), "前置条件：首次落盘应带 h")

        # 第二次：远端悄悄换成 4 维 → 触发维度回滚整本重算。
        asyncio.run(plugin._build_vector_index([snapshot], _handle_for(4)))
        raw = json.loads(store.vector_store.book_path(book_id).read_text(encoding="utf-8"))
        self.assertEqual(raw["meta"]["dim"], 4, "维度回滚应改写成新维度")
        self.assertEqual(len(raw["entries"]), 2)
        self.assertEqual(
            [uid for uid, rec in raw["entries"].items() if "h" not in rec], [],
            "维度回滚后 h 字段全丢了，下次构建会整本重算（hashes.clear() 回归）",
        )

        # 第三次：同一维度、内容未变 —— 必须全部复用，一条都不重算。
        summary = asyncio.run(plugin._build_vector_index([snapshot], _handle_for(4)))
        self.assertEqual(summary["built"], 0, "内容未变时不应重算任何条目")
        self.assertEqual(summary["reused"], 2)


# ---------------------------------------------------------------------------


class SettingsClearVectorMemoryTests(unittest.TestCase):
    """关闭向量召回时要释放已解码的 ``_memory``（P2-6 的另一半）。

    ``status()`` 不再解码向量，但只要跑过对话，``_memory`` 里就驻留着整本书的
    float32 向量。用户关掉开关后这些内存没有任何用途。
    """

    @classmethod
    def setUpClass(cls):
        from core.storage import WorldInfoStore

        cls.module = load_plugin_module()
        cls.store_cls = WorldInfoStore

    def _plugin(self, store):
        plugin = object.__new__(self.module.Main)
        plugin.logger = None
        plugin.store = store
        plugin.config = None
        plugin._vector_build_state = {"running": False, "summary": None}
        return plugin

    def _save(self, plugin, payload):
        import asyncio

        async def _run():
            return await plugin.api_settings_save()

        with mock.patch.object(self.module, "request", FakeRequest(payload), create=True):
            return asyncio.run(_run())

    def test_disabling_vector_frees_memory(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store_cls(pathlib.Path(tmp.name) / "worldinfo")
        store.vector_store._memory["b"] = {"1": _unit(1, 0)}
        plugin = self._plugin(store)

        self._save(plugin, {"vector_enabled": False})
        self.assertEqual(
            store.vector_store._memory, {},
            "关闭 vector_enabled 后 _memory 未被释放",
        )

    def test_enabling_vector_keeps_memory(self):
        # 对照组：开启时不能误清，否则下一轮对话又要重新解码全库。
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store_cls(pathlib.Path(tmp.name) / "worldinfo")
        store.vector_store._memory["b"] = {"1": _unit(1, 0)}
        plugin = self._plugin(store)

        self._save(plugin, {"vector_enabled": True})
        self.assertIn("b", store.vector_store._memory, "开启向量时不得清空已解码缓存")
        self.assertIn("1", store.vector_store._memory["b"])


# ---------------------------------------------------------------------------
# 状态条口径：indexed 必须与 total 同口径
# ---------------------------------------------------------------------------


class StatusIndexedScopeTests(unittest.TestCase):
    """``indexed`` 与 ``total`` 必须都按「合格词条」统计。

    旧缓存可能是「全库向量化」时代建的 3,555 条，而现在只有 0 条合格词条。
    若 ``indexed`` 直接取缓存条目数，状态条会显示自相矛盾的 ``3555 / 0``。
    """

    @classmethod
    def setUpClass(cls):
        from core.storage import WorldInfoStore

        cls.module = load_plugin_module()
        cls.store_cls = WorldInfoStore

    def test_status_exposes_uids_without_decoding(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = VectorStore(pathlib.Path(tmp.name) / "vectors")
        store.save(
            "b", provider_id="p", model="m", dim=2,
            vectors={"1": _unit(1, 0), "2": _unit(0, 1)},
        )
        store.clear_memory()
        status = store.status("b")
        self.assertEqual(status["uids"], frozenset({"1", "2"}))
        self.assertEqual(store._memory, {}, "status() 不应解码向量入内存")

    def test_indexed_intersects_eligible(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store_cls(pathlib.Path(tmp.name) / "worldinfo")
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"key": ["a"], "content": "c1", "vectorized": True}},
                {"uid": "2", "data": {"key": ["b"], "content": "c2"}},
            ],
        })
        book_id = str(book["id"])
        # 模拟「全库向量化」时代留下的旧缓存：两条都在里面。
        store.vector_store.save(
            book_id, provider_id="p", model="m", dim=2,
            vectors={"1": _unit(1, 0), "2": _unit(0, 1)},
        )

        plugin = object.__new__(self.module.Main)
        plugin.logger = None
        plugin.store = store

        eligible = plugin._vector_eligible_uids(book_id)
        self.assertEqual(eligible, {"1"}, "只有勾了 vectorized 的条目算合格")
        cached = set(store.vector_store.status(book_id)["uids"])
        self.assertEqual(len(cached & eligible), 1, "indexed 应与合格集合求交")
        self.assertEqual(len(cached - eligible), 1, "stale 应统计不合格的旧缓存")


if __name__ == "__main__":
    unittest.main()
