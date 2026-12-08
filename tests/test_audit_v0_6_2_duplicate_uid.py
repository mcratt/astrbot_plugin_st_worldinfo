"""0.6.2：同书重复 UID 的向量索引冲突。

**缺陷**：向量缓存以条目 UID 为键，同书出现重复 UID 时
（第三方导出 / 手工改 ``books/*.json`` / 直接把未导入文件放进目录）：

* 建索引时后者覆盖前者 —— 一条条目的向量静默丢失；
* 召回时 ``vector_hits[(book_id, uid)]`` 被两条同 UID 条目共享 ——
  与查询无关的那条也会被激活（假阳性，白占预算）；
* ``_prune_stale_vectors`` 每保存一次就把 ``7#2`` 当孤儿删掉，白算 embedding。

**修法**：全书条目统一分配 ``vector_key``（规则与导入期
``parser._resolve_unique_uid`` 完全一致：首次保持原 UID，重复追加 ``#2``/``#3``），
建索引 / 状态统计 / Hook 召回 / matcher 查表 / 保存后清理五处共用同一套规则。
"""
import asyncio
import pathlib
import sys
import tempfile
import unittest

from core.parser import assign_vector_keys
from core.runtime import apply_timed_effects, run_activation
from tests.match_test_support import load_plugin_module

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _vec(*values):
    from core.vector import l2_normalize

    out = l2_normalize(values)
    assert out is not None
    return out


class _Provider:
    """嵌入替身：正文含「甲」返回 A 轴，否则 B 轴，便于构造精确相似度。"""

    def __init__(self):
        self.calls = []

    def meta(self):
        class _Meta:
            id = "dup-embed"
            model = "dup-model"

        return _Meta()

    def get_dim(self):
        return 4

    async def get_embeddings(self, texts):
        self.calls.append(list(texts))
        out = []
        for text in texts:
            out.append(list(_vec(1, 0, 0, 0)) if "甲" in text else list(_vec(0, 1, 0, 0)))
        return out


class _Ctx:
    def __init__(self, providers):
        self._providers = providers

    def get_all_embedding_providers(self):
        return list(self._providers)


def _make_plugin(module, store, provider):
    plugin = object.__new__(module.Main)
    plugin.logger = None
    plugin.store = store
    plugin.config = None
    plugin.context = _Ctx([provider])
    plugin._vector_build_state = {
        "running": False, "book_id": "", "book_name": "", "done": 0,
        "total": 0, "error": "", "provider_id": "", "model": "", "summary": None,
    }
    plugin._vector_build_task = None
    plugin._vector_auto_pending = set()
    plugin._vector_auto_pending_all = False
    return plugin


DUP_ENTRIES = [
    {"uid": "7", "data": {"uid": 7, "key": ["甲"], "content": "关于甲的资料", "vectorized": True}},
    {"uid": "7", "data": {"uid": 7, "key": ["乙"], "content": "关于乙的资料", "vectorized": True}},
    {"uid": "8", "data": {"uid": 8, "key": ["丙"], "content": "关于丙的资料", "vectorized": True}},
]


# ---------------------------------------------------------------------------
# 1. 纯函数：编号规则
# ---------------------------------------------------------------------------


class AssignVectorKeysTests(unittest.TestCase):
    def test_normal_book_keeps_original_uids(self):
        """没有重复时一律返回原 UID —— 保证旧缓存 100% 复用、零重算。"""
        entries = [{"uid": "1"}, {"uid": "2"}, {"uid": "10"}]
        self.assertEqual(assign_vector_keys(entries), ["1", "2", "10"])

    def test_duplicates_get_suffix(self):
        self.assertEqual(
            assign_vector_keys([{"uid": "7"}, {"uid": "7"}, {"uid": "8"}]),
            ["7", "7#2", "8"],
        )

    def test_suffix_skips_already_taken_key(self):
        """原书里真有一条叫 ``7#2`` 时不能被去重键挤掉。"""
        entries = [{"uid": "7"}, {"uid": "7#2"}, {"uid": "7"}]
        keys = assign_vector_keys(entries)
        self.assertEqual(len(set(keys)), 3, f"键冲突：{keys}")
        self.assertEqual(keys[0], "7")
        self.assertEqual(keys[1], "7#2")
        self.assertEqual(keys[2], "7#3")

    def test_index_aligns_with_entries_even_for_junk(self):
        """非映射 / 无 UID 的条目也占位，保证 ``zip`` 不错位。"""
        entries = [
            {"uid": "7"},
            None,
            {"uid": None},
            {"uid": "7"},
        ]
        keys = assign_vector_keys(entries)
        self.assertEqual(len(keys), len(entries))
        self.assertEqual(keys[0], "7")
        self.assertEqual(keys[1], "")
        self.assertEqual(keys[2], "")
        self.assertEqual(keys[3], "7#2")

    def test_uid_falls_back_to_data_uid(self):
        self.assertEqual(
            assign_vector_keys([{"data": {"uid": 3}}, {"data": {"uid": 3}}]),
            ["3", "3#2"],
        )


class RuntimeVectorKeyTests(unittest.TestCase):
    """预计算键：两条路径都必须给出与建索引侧一致的键。

    **回归背景**：``apply_timed_effects()`` 的快路径会剥掉外层 ``"data"`` 键，
    只留 ``_runtime_data``。早期 ``assign_vector_keys()`` 只读 ``item["data"]``，
    于是「uid 只写在 ``data`` 里」的书在 Hook 侧算出全空键 → 向量召回静默失效。

    ⚠️ 而直接把取值改成 `_runtime_data 优先` 会引入更糟的错位：``normalize_entry()``
    会给「完全没有 uid」的条目兜底 ``uid: 0``，与真正的 ``uid: 0`` 撞车。
    因此正解是**在 apply_timed_effects 里算一次并预置** ``_vector_key``。
    """

    def test_data_only_uid_survives_fast_path(self):
        """uid 只写在 data 里时，快路径 prepared 仍能算出正确键。"""
        with tempfile.TemporaryDirectory() as tmp:
            from core.storage import WorldInfoStore

            store = WorldInfoStore(pathlib.Path(tmp) / "worldinfo")
            book = store.add_book({
                "name": "书", "format": "st_entries_object",
                "entries": [
                    {"data": {"uid": 7, "key": ["甲"], "content": "甲"}},
                    {"data": {"uid": 7, "key": ["乙"], "content": "乙"}},
                ],
            })
            view = store.get_book_view(str(book["id"]))
            prepared = apply_timed_effects(
                [view], {"entries": {}}, 1,
                normalized_getter=store.get_normalized_book,
            )
            self.assertEqual(
                assign_vector_keys(prepared[0]["entries"]), ["7", "7#2"]
            )

    def test_missing_uid_and_zero_uid_do_not_collide(self):
        """「无 uid」与「uid=0」混排时不得撞键（normalize 会兜底伪造 uid: 0）。"""
        raw_book = {
            "id": "b", "name": "b", "enabled": True, "format": "st_entries_object",
            "entries": [
                # e0：完全没有 uid —— normalize_entry 会兜底成 0
                {"data": {"key": ["甲"], "content": "关于甲"}},
                # e1：真正的 uid = 0
                {"data": {"uid": 0, "key": ["乙"], "content": "关于乙"}},
            ],
        }
        prepared = apply_timed_effects([raw_book], {"entries": {}}, 1)
        keys = assign_vector_keys(prepared[0]["entries"])
        self.assertEqual(
            keys, ["", "0"],
            f"无 uid 条目冒用了 uid=0 的键：{keys}",
        )
        self.assertEqual(
            keys, assign_vector_keys(raw_book["entries"]),
            "快/慢路径与建索引侧的键必须完全一致",
        )

    def test_empty_preset_key_is_not_recomputed(self):
        """预计算值是空串时必须直接采纳（用 ``in`` 判定，不是真值判定）。

        这条用例刻意构造了「预计算是空串、但条目自身有可算出的 uid」这种矛盾态：
        真值判定会认为「没算过」而回退重算，得到 ``"7"``；``in`` 判定则直接采纳
        空串。正常流程里两者不会同时出现，但 ``in`` 是防御性契约 —— 一旦将来有人
        改了预计算逻辑（或外部调用方手工构造条目），真值判定会静默失效。
        """
        entries = [
            {"uid": "7", "_vector_key": "7"},
            {"uid": "7", "_vector_key": ""},    # 预计算说「无键」，但按 uid 能算出 7
            {"uid": "7", "_vector_key": "7#2"},
        ]
        self.assertEqual(
            assign_vector_keys(entries), ["7", "", "7#2"],
            "空串预计算值被当成「没算过」而回退重算",
        )

    def test_empty_preset_key_wins_over_data_uid(self):
        """同一条目既有空预计算键、又有 ``data.uid`` 时，预计算键优先。"""
        entries = [{"data": {"uid": 9}, "_vector_key": ""}]
        self.assertEqual(assign_vector_keys(entries), [""])

    def test_preset_key_marks_seen_so_later_duplicate_gets_suffix(self):
        """预计算键要计入 ``seen``，后续现算的同名条目才能正确加后缀。"""
        entries = [
            {"uid": "7", "_vector_key": "7"},
            {"uid": "7"},   # 没有预计算：必须让位成 7#2
        ]
        self.assertEqual(assign_vector_keys(entries), ["7", "7#2"])


# ---------------------------------------------------------------------------
# 2. 建索引：不覆盖、可增量复用
# ---------------------------------------------------------------------------


class DuplicateUidBuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from core.storage import WorldInfoStore

        cls.module = load_plugin_module()
        cls.store_cls = WorldInfoStore

    def _setup(self, entries=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store_cls(pathlib.Path(tmp.name) / "worldinfo")
        store.save_settings({"vector_enabled": True, "vector_threshold": 0.45})
        book = store.add_book({
            "name": "重复UID书",
            "format": "st_entries_array",
            "entries": entries if entries is not None else [
                {k: v for k, v in item.items()} for item in DUP_ENTRIES
            ],
        })
        book_id = str(book["id"])
        provider = _Provider()
        plugin = _make_plugin(self.module, store, provider)
        handle = self.module.resolve_embedding_provider([provider], "")[0]
        self.assertIsNotNone(handle)
        return store, plugin, book_id, handle, provider

    def test_build_keeps_all_three_vectors(self):
        """3 条合格条目（含一组重复 UID）→ 落盘必须 3 条，不能静默覆盖。"""
        store, plugin, book_id, handle, _p = self._setup()
        summary = asyncio.run(
            plugin._build_vector_index([store.get_book_view(book_id)], handle)
        )
        self.assertEqual(summary["built"], 3, f"应全部新算，实际 {summary}")

        status = store.vector_store.status(book_id)
        self.assertEqual(status["indexed"], 3, f"落盘条数不对：{status}")

        raw = store.vector_store.book_path(book_id).read_text(encoding="utf-8")
        import json

        keys = sorted((json.loads(raw).get("entries") or {}))
        self.assertEqual(keys, ["7", "7#2", "8"], f"缓存键不对：{keys}")

    def test_incremental_reuse_only_recomputes_changed_duplicate(self):
        """只改第二条内容 → 第一条与 ``8`` 复用，仅 ``7#2`` 重算。"""
        store, plugin, book_id, handle, provider = self._setup()
        asyncio.run(plugin._build_vector_index([store.get_book_view(book_id)], handle))

        book = store.get_book(book_id)
        book["entries"][1]["data"]["content"] = "改过的乙的资料"
        store.save_book(book)

        provider.calls.clear()
        summary = asyncio.run(
            plugin._build_vector_index([store.get_book_view(book_id)], handle)
        )
        self.assertEqual(summary["built"], 1, f"只应重算 1 条，实际 {summary}")
        self.assertEqual(summary["reused"], 2, f"应复用 2 条，实际 {summary}")

        status = store.vector_store.status(book_id)
        self.assertEqual(status["indexed"], 3, f"缓存条数应保持 3：{status}")

    def test_eligible_count_matches_cache_keys(self):
        """状态条分子分母同口径：合格键集合 = 缓存键集合。"""
        store, plugin, book_id, handle, _p = self._setup()
        asyncio.run(plugin._build_vector_index([store.get_book_view(book_id)], handle))

        eligible = plugin._vector_eligible_uids(book_id)
        cached = set(store.vector_store.status(book_id).get("uids") or ())
        self.assertEqual(eligible, {"7", "7#2", "8"})
        self.assertEqual(eligible & cached, {"7", "7#2", "8"})


# ---------------------------------------------------------------------------
# 3. 召回：向量命中不得传染给同 UID 的无关条目
# ---------------------------------------------------------------------------


class DuplicateUidRecallTests(unittest.TestCase):
    def setUp(self):
        self.book = {
            "id": "dupbook",
            "name": "重复UID书",
            "enabled": True,
            "format": "st_entries_object",
            "entries": [
                {k: v for k, v in item.items()} for item in DUP_ENTRIES
            ],
        }
        self.settings = {
            "scan_depth": 1, "recursive": True, "max_recursion_steps": 5,
            "budget_chars": 24000, "case_sensitive_keys": False,
            "match_whole_words": True, "insertion_strategy": "evenly",
            "min_activations": 0,
        }

    def _activate(self, hits):
        result = run_activation(
            [self.book], ["完全无关的一句话"], self.settings,
            persona_bound_ids=set(), macro_user="", macro_char="",
            vector_hits=hits,
        )
        return result["activated"]

    def test_only_the_matching_duplicate_activates(self):
        """只给 ``7`` 命中 → 只激活第一条，``7#2`` 不得被连带激活。"""
        act = self._activate({("dupbook", "7"): 0.9})
        self.assertEqual(len(act), 1, f"发生了向量传染：{[i['uid'] for i in act]}")
        self.assertEqual(act[0]["entry"]["content"], "关于甲的资料")

    def test_suffixed_key_activates_only_the_second(self):
        """给 ``7#2`` 命中 → 只激活第二条。"""
        act = self._activate({("dupbook", "7#2"): 0.9})
        self.assertEqual(len(act), 1, f"应只激活 1 条：{[i['uid'] for i in act]}")
        self.assertEqual(act[0]["entry"]["content"], "关于乙的资料")

    def test_control_distinct_uids_activate_one(self):
        """对照：UID 互不重复时本来就只激活 1 条（证明差异源自 UID 冲突）。"""
        book = {
            "id": "dupbook", "name": "x", "enabled": True,
            "format": "st_entries_object",
            "entries": [
                {"uid": "7", "data": {"uid": 7, "key": ["甲"], "content": "关于甲的资料"}},
                {"uid": "9", "data": {"uid": 9, "key": ["乙"], "content": "关于乙的资料"}},
            ],
        }
        result = run_activation(
            [book], ["完全无关的一句话"], self.settings,
            persona_bound_ids=set(), macro_user="", macro_char="",
            vector_hits={("dupbook", "7"): 0.9},
        )
        self.assertEqual(len(result["activated"]), 1)


# ---------------------------------------------------------------------------
# 4. 取消 vectorized 后键不漂移
# ---------------------------------------------------------------------------


class DuplicateUidStabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from core.storage import WorldInfoStore

        cls.module = load_plugin_module()
        cls.store_cls = WorldInfoStore

    def test_key_does_not_drift_when_first_is_no_longer_eligible(self):
        """取消第一条的 ``vectorized`` 后，第二条仍是 ``7#2`` 而不是 ``7``。

        若只对「合格条目」单独编号，第二条会从 ``7#2`` 漂移回 ``7``，
        直接错用第一条遗留的缓存向量（内容完全不同）。
        """
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store_cls(pathlib.Path(tmp) / "worldinfo")
            store.save_settings({"vector_enabled": True})
            book = store.add_book({
                "name": "书", "format": "st_entries_array",
                "entries": [
                    {"uid": "7", "data": {"uid": 7, "key": ["甲"], "content": "甲", "vectorized": True}},
                    {"uid": "7", "data": {"uid": 7, "key": ["乙"], "content": "乙", "vectorized": True}},
                ],
            })
            book_id = str(book["id"])
            provider = _Provider()
            plugin = _make_plugin(self.module, store, provider)
            handle = self.module.resolve_embedding_provider([provider], "")[0]
            asyncio.run(plugin._build_vector_index([store.get_book_view(book_id)], handle))
            self.assertEqual(plugin._vector_eligible_uids(book_id), {"7", "7#2"})

            # 取消第一条的勾选
            fresh = store.get_book(book_id)
            fresh["entries"][0]["data"]["vectorized"] = False
            store.save_book(fresh)

            eligible = plugin._vector_eligible_uids(book_id)
            self.assertEqual(
                eligible, {"7#2"},
                f"键漂移了：{eligible}（应保持 7#2，否则会错用第一条的缓存向量）",
            )

    def test_save_book_does_not_prune_suffixed_key(self):
        """保存世界书时的向量清理不能把 ``7#2`` 当孤儿删掉。"""
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store_cls(pathlib.Path(tmp) / "worldinfo")
            store.save_settings({"vector_enabled": True})
            book = store.add_book({
                "name": "书", "format": "st_entries_array",
                "entries": [
                    {"uid": "7", "data": {"uid": 7, "key": ["甲"], "content": "甲", "vectorized": True}},
                    {"uid": "7", "data": {"uid": 7, "key": ["乙"], "content": "乙", "vectorized": True}},
                ],
            })
            book_id = str(book["id"])
            provider = _Provider()
            plugin = _make_plugin(self.module, store, provider)
            handle = self.module.resolve_embedding_provider([provider], "")[0]
            asyncio.run(plugin._build_vector_index([store.get_book_view(book_id)], handle))
            before = set(store.vector_store.status(book_id).get("uids") or ())
            self.assertEqual(before, {"7", "7#2"})

            # 改标题后保存：会走到 _prune_stale_vectors
            fresh = store.get_book(book_id)
            fresh["name"] = "改过名的书"
            store.save_book(fresh)

            after = set(store.vector_store.status(book_id).get("uids") or ())
            self.assertEqual(
                after, before,
                f"保存后缓存被误删：{before} -> {after}",
            )


if __name__ == "__main__":
    unittest.main()
