"""0.6.0 向量语义召回：编码、缓存、召回、阈值、Provider 解析、J2 计分兜底。

本文件按「改错了会静默出错」的位置组织，每类一个测试类：

* :class:`PackVectorTests` —— 二进制打包/解包。维度靠**实际长度**发现，
  长度不是 4 的倍数、维度不符都必须拒绝。
* :class:`NormalizeTests` —— L2 归一化。零向量 / NaN / Inf 必须返回 ``None``：
  一个 ``nan`` 就足以让整条相似度变成 ``nan``，而 ``nan >= 阈值`` 恒为 False。
* :class:`SimilarityTests` —— 点积。长度不等必须返回 0.0，**绝不能让 ``zip()``
  静默截断**算出一个看似合理的高分。
* :class:`CacheSignatureTests` —— ``provider_id:model:dim`` 三元组。任一变化
  都必须让旧缓存整体失效。
* :class:`VectorStoreTests` —— 落盘/加载/prune/损坏容忍。
* :class:`ProviderResolveTests` —— 自动 vs 显式。显式指定但找不到时**不回退**。
* :class:`MatcherVectorTests` —— J2 计分兜底：向量命中必须给非零基线分。
* :class:`VectorSettingsTests` —— 默认关闭、阈值夹取。
"""
import json
import math
import pathlib
import random
import struct
import tempfile
import unittest
from array import array

from core.matcher import MISS_KEYWORDS, entry_matches, scan_worldbooks
from core.storage import DEFAULT_SETTINGS, WorldInfoStore
from core.vector import (
    DEFAULT_SIMILARITY_THRESHOLD,
    MAX_SIMILARITY_THRESHOLD,
    MIN_SIMILARITY_THRESHOLD,
    VectorStore,
    cache_signature,
    clamp_threshold,
    content_hash,
    decode_vector,
    dot_similarity,
    encode_vector,
    entry_index_text,
    l2_normalize,
    pack_vector,
    recall,
    unpack_vector,
)

from tests.match_test_support import load_plugin_module

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _unit(*values: float) -> array:
    vec = l2_normalize(values)
    assert vec is not None
    return vec


# ---------------------------------------------------------------------------
# 编码 / 解码
# ---------------------------------------------------------------------------


class PackVectorTests(unittest.TestCase):
    def test_round_trip_matches_input(self):
        original = [0.125, -0.5, 1.0, -1.0] * 8
        back = unpack_vector(pack_vector(original))
        self.assertIsNotNone(back)
        self.assertEqual(len(back), len(original))
        for expected, actual in zip(original, back):
            self.assertAlmostEqual(expected, actual, places=6)

    def test_dim_comes_from_actual_length_not_constant(self):
        # 三种真实维度都要能往返：768 / 1536 / 4096。
        for dim in (768, 1536, 4096):
            vec = [0.01] * dim
            blob = encode_vector(vec)
            back = decode_vector(blob, expected_dim=dim)
            self.assertIsNotNone(back, f"dim={dim} 解码失败")
            self.assertEqual(len(back), dim)

    def test_rejects_length_not_multiple_of_four(self):
        self.assertIsNone(unpack_vector(b"\x00\x01\x02"))

    def test_rejects_empty(self):
        self.assertIsNone(unpack_vector(b""))

    def test_dim_mismatch_rejected(self):
        blob = encode_vector([0.0] * 8)
        self.assertIsNone(decode_vector(blob, expected_dim=9))
        self.assertIsNotNone(decode_vector(blob, expected_dim=8))

    def test_bad_base64_rejected(self):
        for bad in ("!!!", "not*base64*", ""):
            self.assertIsNone(decode_vector(bad), f"{bad!r} 不应被接受")

    def test_explicit_little_endian(self):
        # 显式 ``<`` 前缀：跨机器读写缓存时不能依赖平台默认字节序。
        blob = pack_vector([1.0])
        self.assertEqual(blob, struct.pack("<1f", 1.0))

    def test_float32_precision_is_enough_for_cosine(self):
        # float32 只有约 7 位有效数字，但余弦区分度只用到小数点后 2 位。
        original = 0.6303
        back = decode_vector(encode_vector([original]))
        self.assertAlmostEqual(back[0], original, places=6)


# ---------------------------------------------------------------------------
# L2 归一化
# ---------------------------------------------------------------------------


class NormalizeTests(unittest.TestCase):
    def test_unit_norm(self):
        vec = l2_normalize([3.0, 4.0])
        self.assertAlmostEqual(sum(v * v for v in vec) ** 0.5, 1.0, places=5)

    def test_zero_vector_returns_none(self):
        # 模长为 0 会在除法处抛 ZeroDivisionError。
        self.assertIsNone(l2_normalize([0.0, 0.0, 0.0]))

    def test_nan_and_inf_return_none(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            self.assertIsNone(l2_normalize([1.0, bad]), f"{bad} 不应被接受")

    def test_empty_returns_none(self):
        self.assertIsNone(l2_normalize([]))

    def test_non_numeric_returns_none(self):
        for bad in (["a"], [None], [object()]):
            self.assertIsNone(l2_normalize(bad))

    def test_query_and_entry_both_normalized_gives_cosine(self):
        a = l2_normalize([1.0, 1.0])
        b = l2_normalize([1.0, 0.0])
        # 原始向量夹角 45°，余弦 = √2/2 ≈ 0.7071
        self.assertAlmostEqual(dot_similarity(a, b), math.sqrt(2) / 2, places=5)


# ---------------------------------------------------------------------------
# 相似度
# ---------------------------------------------------------------------------


class SimilarityTests(unittest.TestCase):
    def test_identical_is_one(self):
        vec = _unit(1.0, 2.0, 3.0)
        self.assertAlmostEqual(dot_similarity(vec, vec), 1.0, places=5)

    def test_orthogonal_is_zero(self):
        self.assertAlmostEqual(dot_similarity(_unit(1, 0), _unit(0, 1)), 0.0, places=6)

    def test_opposite_is_minus_one(self):
        self.assertAlmostEqual(dot_similarity(_unit(1, 0), _unit(-1, 0)), -1.0, places=6)

    def test_length_mismatch_returns_zero(self):
        # 关键：绝不能让 zip() 静默截断用前 N 维算出高分。
        self.assertEqual(dot_similarity(_unit(1, 0, 0), _unit(1, 0)), 0.0)

    def test_nan_vector_returns_zero_not_nan(self):
        # ``nan >= 阈值`` 恒为 False，返回 0.0 让语义显式。
        bad = array("f", [float("nan"), 0.0])
        result = dot_similarity(bad, _unit(1, 0))
        self.assertEqual(result, 0.0)
        self.assertFalse(math.isnan(result))

    def test_empty_returns_zero(self):
        self.assertEqual(dot_similarity(array("f"), array("f")), 0.0)

    def test_result_clamped_to_unit_range(self):
        vec = _unit(1, 1)
        self.assertLessEqual(dot_similarity(vec, vec), 1.0)


# ---------------------------------------------------------------------------
# 缓存键隔离（P1）
# ---------------------------------------------------------------------------


class CacheSignatureTests(unittest.TestCase):
    def test_same_triple_same_signature(self):
        self.assertEqual(
            cache_signature("p1", "m1", 4096), cache_signature("p1", "m1", 4096)
        )

    def test_any_component_change_invalidates(self):
        base = cache_signature("p1", "m1", 4096)
        self.assertNotEqual(base, cache_signature("p2", "m1", 4096), "换 provider 必须失效")
        self.assertNotEqual(base, cache_signature("p1", "m2", 4096), "换 model 必须失效")
        self.assertNotEqual(base, cache_signature("p1", "m1", 1536), "换维度必须失效")

    def test_field_separator_prevents_collision(self):
        # 没有分隔符时 ("ab","c") 与 ("a","bc") 会撞成同一个串。
        self.assertNotEqual(cache_signature("ab", "c", 1), cache_signature("a", "bc", 1))

    def test_content_hash_is_stable_and_short(self):
        self.assertEqual(content_hash("abc"), content_hash("abc"))
        self.assertNotEqual(content_hash("abc"), content_hash("abd"))
        self.assertEqual(len(content_hash("abc")), 16)


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------


class VectorStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = VectorStore(pathlib.Path(self.tmp.name) / "vectors")

    def test_save_then_load(self):
        vectors = {"1": _unit(1, 0, 0), "2": _unit(0, 1, 0)}
        self.store.save(
            "book1", provider_id="p", model="m", dim=3,
            vectors=vectors, hashes={"1": "h1", "2": "h2"},
        )
        loaded = self.store.load("book1")
        self.assertIsNotNone(loaded)
        meta, loaded_vectors = loaded
        self.assertEqual(meta["dim"], 3)
        self.assertEqual(meta["signature"], cache_signature("p", "m", 3))
        self.assertEqual(set(loaded_vectors), {"1", "2"})

    def test_skips_entries_with_wrong_dim(self):
        # 混入一条维度不符的向量：写进去只会让下次读到脏数据。
        vectors = {"1": _unit(1, 0, 0), "2": _unit(1, 0)}
        self.store.save("b", provider_id="p", model="m", dim=3, vectors=vectors)
        loaded = self.store.load("b")
        self.assertEqual(set(loaded[1]), {"1"})

    def test_missing_file_returns_none(self):
        self.assertIsNone(self.store.load("never-existed"))

    def test_corrupt_json_returns_none(self):
        path = self.store.book_path("b")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(self.store.load("b"))

    def test_wrong_dim_in_metadata_returns_none(self):
        path = self.store.book_path("b")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"meta": {"dim": 0}, "entries": {}}), encoding="utf-8")
        self.assertIsNone(self.store.load("b"))

    def test_tampered_entry_vector_is_dropped(self):
        self.store.save(
            "b", provider_id="p", model="m", dim=3, vectors={"1": _unit(1, 0, 0)}
        )
        path = self.store.book_path("b")
        payload = json.loads(path.read_text(encoding="utf-8"))
        # 把维度改小：解码时 expected_dim 不符 → 该条被丢弃。
        payload["entries"]["1"]["v"] = encode_vector([1.0, 0.0])
        path.write_text(json.dumps(payload), encoding="utf-8")
        loaded = self.store.load("b")
        self.assertEqual(loaded[1], {})

    def test_prune_book_removes_file(self):
        self.store.save("b", provider_id="p", model="m", dim=2, vectors={"1": _unit(1, 0)})
        self.assertTrue(self.store.prune_book("b"))
        self.assertIsNone(self.store.load("b"))
        # 幂等：再删一次不算失败。
        self.assertFalse(self.store.prune_book("b"))

    def test_prune_stale_entries_keeps_file(self):
        self.store.save(
            "b", provider_id="p", model="m", dim=2,
            vectors={"1": _unit(1, 0), "2": _unit(0, 1), "3": _unit(1, 1)},
            hashes={"1": "h1", "2": "h2", "3": "h3"},
        )
        removed = self.store.prune_stale_entries("b", {"1", "3"})
        self.assertEqual(removed, 1)
        loaded = self.store.load("b")
        self.assertEqual(set(loaded[1]), {"1", "3"})
        # 保留的条目 hash 不能丢 —— 丢了下次构建会当成「内容已变」重算。
        raw = json.loads(self.store.book_path("b").read_text(encoding="utf-8"))
        self.assertEqual(raw["entries"]["1"]["h"], "h1")

    def test_prune_stale_on_missing_book_is_noop(self):
        self.assertEqual(self.store.prune_stale_entries("nope", {"1"}), 0)

    def test_prune_missing_removes_orphan_files(self):
        for book_id in ("keep", "orphan"):
            self.store.save(
                book_id, provider_id="p", model="m", dim=2, vectors={"1": _unit(1, 0)}
            )
        removed = self.store.prune_missing(["keep"])
        self.assertEqual(removed, ["orphan"])
        self.assertIsNotNone(self.store.load("keep"))

    def test_rejects_path_traversal_book_id(self):
        for bad in ("../evil", "a/b", "a\\b", "", "a\x00b"):
            with self.assertRaises(ValueError, msg=f"{bad!r} 不应被接受"):
                self.store.book_path(bad)

    def test_status_reports_counts(self):
        self.store.save("b", provider_id="p", model="m", dim=2, vectors={"1": _unit(1, 0)})
        status = self.store.status("b")
        self.assertEqual(status["indexed"], 1)
        self.assertEqual(status["dim"], 2)
        self.assertEqual(status["provider_id"], "p")
        self.assertEqual(self.store.status("none")["indexed"], 0)

    def test_rebuild_invalidates_memory_cache(self):
        # mtime 精度在部分文件系统上是秒级，同一秒内重建必须显式失效。
        self.store.save("b", provider_id="p", model="m", dim=2, vectors={"1": _unit(1, 0)})
        self.assertEqual(set(self.store.load("b")[1]), {"1"})
        self.store.save("b", provider_id="p", model="m", dim=2, vectors={"2": _unit(0, 1)})
        self.assertEqual(set(self.store.load("b")[1]), {"2"})


# ---------------------------------------------------------------------------
# 召回
# ---------------------------------------------------------------------------


class RecallTests(unittest.TestCase):
    def test_only_above_threshold(self):
        vectors = {"near": _unit(1, 0), "far": _unit(0, 1)}
        hits = recall(_unit(1, 0), vectors, 0.45)
        self.assertEqual(set(hits), {"near"})
        self.assertAlmostEqual(hits["near"], 1.0, places=5)

    def test_threshold_boundary_inclusive(self):
        vectors = {"exact": _unit(1, 0)}
        self.assertEqual(set(recall(_unit(1, 0), vectors, 1.0)), {"exact"})

    def test_limit_keeps_highest(self):
        vectors = {
            "best": _unit(1, 0),
            "mid": _unit(1, 1),
            "low": _unit(1, 3),
        }
        hits = recall(_unit(1, 0), vectors, 0.0, limit=2)
        self.assertEqual(len(hits), 2)
        self.assertIn("best", hits)
        self.assertIn("mid", hits)

    def test_limit_zero_means_unlimited(self):
        vectors = {"a": _unit(1, 0), "b": _unit(0, 1)}
        self.assertEqual(len(recall(_unit(1, 0), vectors, -1.0, limit=0)), 2)

    def test_empty_vectors(self):
        self.assertEqual(recall(_unit(1, 0), {}, 0.45), {})


# ---------------------------------------------------------------------------
# 阈值
# ---------------------------------------------------------------------------


class ThresholdTests(unittest.TestCase):
    def test_default(self):
        self.assertAlmostEqual(clamp_threshold(None), DEFAULT_SIMILARITY_THRESHOLD)
        self.assertAlmostEqual(clamp_threshold("abc"), DEFAULT_SIMILARITY_THRESHOLD)

    def test_clamped_to_range(self):
        self.assertAlmostEqual(clamp_threshold(-5), MIN_SIMILARITY_THRESHOLD)
        self.assertAlmostEqual(clamp_threshold(99), MAX_SIMILARITY_THRESHOLD)

    def test_non_finite_falls_back(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            self.assertAlmostEqual(clamp_threshold(bad), DEFAULT_SIMILARITY_THRESHOLD)

    def test_in_range_preserved(self):
        self.assertAlmostEqual(clamp_threshold(0.62), 0.62)


# ---------------------------------------------------------------------------
# 索引文本
# ---------------------------------------------------------------------------


class EntryIndexTextTests(unittest.TestCase):
    def test_includes_keys_and_content(self):
        text = entry_index_text({"content": "正文"}, ["关键词"])
        self.assertIn("关键词", text)
        self.assertIn("正文", text)

    def test_constant_entry_without_keys(self):
        # constant 条目没有关键词，不能退化成空串。
        self.assertEqual(entry_index_text({"content": "只有正文"}, []), "只有正文")

    def test_blank_content_with_keys(self):
        self.assertEqual(entry_index_text({"content": ""}, ["k"]), "k")

    def test_empty_entry(self):
        self.assertEqual(entry_index_text({}, []), "")


# ---------------------------------------------------------------------------
# Provider 解析（自动 vs 显式，边界 1/2）
# ---------------------------------------------------------------------------


class _FakeProvider:
    def __init__(self, provider_id, model, dim=0, boom=False):
        self.provider_config = {"id": provider_id}
        self._model = model
        self._dim = dim
        self._boom = boom

    def meta(self):
        if self._boom:
            raise ValueError("provider type not registered")
        import types as _types

        return _types.SimpleNamespace(id=self.provider_config["id"], model=self._model)

    def get_model(self):
        return self._model

    def get_dim(self):
        return self._dim


class ProviderResolveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_plugin_module()

    def test_no_host_api(self):
        handle, error = self.module.resolve_embedding_provider(None, "")
        self.assertIsNone(handle)
        self.assertEqual(error, self.module.EMBED_ERROR_NO_HOST_API)

    def test_no_providers(self):
        handle, error = self.module.resolve_embedding_provider([], "")
        self.assertIsNone(handle)
        self.assertEqual(error, self.module.EMBED_ERROR_NO_PROVIDERS)

    def test_auto_picks_first(self):
        handle, error = self.module.resolve_embedding_provider(
            [_FakeProvider("p1", "m1", 4096), _FakeProvider("p2", "m2")], ""
        )
        self.assertEqual(error, "")
        self.assertEqual(handle.provider_id, "p1")
        self.assertEqual(handle.model, "m1")
        self.assertEqual(handle.dim, 4096)

    def test_explicit_picks_match(self):
        handle, error = self.module.resolve_embedding_provider(
            [_FakeProvider("p1", "m1"), _FakeProvider("p2", "m2", 768)], "p2"
        )
        self.assertEqual(error, "")
        self.assertEqual(handle.provider_id, "p2")
        self.assertEqual(handle.dim, 768)

    def test_explicit_missing_does_not_fall_back(self):
        # 边界 2：显式指定却找不到 → 绝不回退到列表里的另一个模型。
        handle, error = self.module.resolve_embedding_provider(
            [_FakeProvider("p1", "m1")], "gone"
        )
        self.assertIsNone(handle, "显式指定失效时不得静默回退")
        self.assertEqual(error, self.module.EMBED_ERROR_NOT_FOUND)

    def test_meta_failure_falls_back_to_config_id(self):
        # ``meta()`` 抛异常时仍能靠 provider_config 认出 ID。
        provider_id, model = self.module._provider_identity(_FakeProvider("px", "mx", boom=True))
        self.assertEqual(provider_id, "px")
        self.assertEqual(model, "mx")

    def test_provider_without_identity_is_skipped(self):
        class NoId:
            provider_config = {}

            def get_model(self):
                return "m"

        handle, error = self.module.resolve_embedding_provider([NoId()], "")
        self.assertIsNone(handle)
        self.assertEqual(error, self.module.EMBED_ERROR_NO_PROVIDERS)

    def test_dim_rejects_bool_and_negative(self):
        self.assertEqual(self.module._provider_dim(_FakeProvider("p", "m", dim=0)), 0)
        self.assertEqual(
            self.module._provider_dim(type("X", (), {"get_dim": lambda s: True})()), 0
        )
        self.assertEqual(
            self.module._provider_dim(type("X", (), {"get_dim": lambda s: -1})()), 0
        )
        self.assertEqual(
            self.module._provider_dim(type("X", (), {"get_dim": lambda s: "4096"})()), 0
        )


# ---------------------------------------------------------------------------
# Matcher：J2 计分兜底
# ---------------------------------------------------------------------------


def _book(entries, book_id="b1"):
    return {
        "id": book_id,
        "name": book_id,
        "enabled": True,
        "format": "st",
        "entries": [{"uid": str(index), "data": data} for index, data in enumerate(entries)],
    }


class MatcherVectorTests(unittest.TestCase):
    def test_vector_hit_activates_without_keyword(self):
        entry = {"key": ["不会命中的词"], "content": "正文"}
        matched, score, hits = entry_matches(entry, "完全无关的文本", vector_similarity=0.8)
        self.assertTrue(matched)
        self.assertEqual(hits, [])

    def test_vector_hit_gives_baseline_score_one(self):
        # J2：无主键命中时必须给非零基线分，否则 useGroupScoring 组竞争里必败。
        entry = {"key": ["不会命中的词"], "content": "正文"}
        _matched, score, _hits = entry_matches(entry, "无关", vector_similarity=0.8)
        self.assertEqual(score, 1)

    def test_keyword_hit_keeps_keyword_score(self):
        # 有主键命中时沿用主键数量，不被向量兜底覆盖。
        entry = {"key": ["甲", "乙"], "content": "正文"}
        matched, score, _hits = entry_matches(entry, "甲和乙", vector_similarity=0.8)
        self.assertTrue(matched)
        self.assertEqual(score, 2)

    def test_no_vector_no_hit(self):
        entry = {"key": ["不会命中的词"], "content": "正文"}
        matched, score, _hits = entry_matches(entry, "无关")
        self.assertFalse(matched)
        self.assertEqual(score, 0)

    def test_disabled_entry_ignores_vector(self):
        # 禁用条目即使有向量命中也不能激活（M4）。
        entry = {"key": ["x"], "content": "正文", "disable": True}
        matched, _score, _hits = entry_matches(entry, "x", vector_similarity=0.99)
        self.assertFalse(matched)

    def test_delayed_entry_ignores_vector(self):
        # 向量通道不能绕过定时语义：level=0 时延迟条目仍不参与。
        entry = {"key": ["x"], "content": "正文", "delayUntilRecursion": 2}
        matched, _score, _hits = entry_matches(
            entry, "x", recursion_level=0, vector_similarity=0.99
        )
        self.assertFalse(matched)

    def test_exclude_recursion_ignores_vector(self):
        entry = {"key": ["x"], "content": "正文", "excludeRecursion": True}
        matched, _score, _hits = entry_matches(
            entry, "x", recursion_level=1, vector_similarity=0.99
        )
        self.assertFalse(matched)

    def test_scan_worldbooks_uses_vector_hits_map(self):
        books = [_book([{"key": ["不会命中"], "content": "正文"}])]
        result = scan_worldbooks(
            books, ["随便说点什么"], rng=random.Random(1),
            vector_hits={("b1", "0"): 0.9},
        )
        self.assertEqual([str(item["uid"]) for item in result["activated"]], ["0"])

    def test_scan_worldbooks_without_vector_map(self):
        books = [_book([{"key": ["不会命中"], "content": "正文"}])]
        result = scan_worldbooks(books, ["随便说点什么"], rng=random.Random(1))
        self.assertEqual(result["activated"], [])

    def test_vector_hit_respects_probability(self):
        # 概率门在最外层，向量命中也要过它（否则「概率 1%」形同虚设）。
        books = [_book([{
            "key": ["不会命中"], "content": "正文",
            "probability": 1, "useProbability": True,
        }])]
        result = scan_worldbooks(
            books, ["随便说点什么"], rng=random.Random(12345),
            vector_hits={("b1", "0"): 0.9},
        )
        self.assertEqual(result["activated"], [])


# ---------------------------------------------------------------------------
# 设置默认值
# ---------------------------------------------------------------------------


class VectorSettingsTests(unittest.TestCase):
    def test_disabled_by_default(self):
        self.assertIs(DEFAULT_SETTINGS["vector_enabled"], False)
        self.assertEqual(DEFAULT_SETTINGS["vector_provider_id"], "")
        self.assertAlmostEqual(DEFAULT_SETTINGS["vector_threshold"], 0.40)
        self.assertEqual(DEFAULT_SETTINGS["vector_max_hits"], 0)

    def test_threshold_default_has_single_source_of_truth(self):
        """``DEFAULT_SETTINGS`` 必须引用 ``core/vector.py`` 的常量，不能另写一份。

        历史教训：这个值曾在两个模块各写一份字面量。只改一处会导致
        「界面文案说 A、实际生效 B」的分裂，而单测因为断言的是其中一份而保持绿色。
        """
        from core.vector import DEFAULT_SIMILARITY_THRESHOLD

        self.assertEqual(
            DEFAULT_SETTINGS["vector_threshold"],
            DEFAULT_SIMILARITY_THRESHOLD,
            "DEFAULT_SETTINGS 与 core/vector.py 的默认阈值不同源",
        )
        source = (
            pathlib.Path(__file__).resolve().parents[1] / "core" / "storage.py"
        ).read_text(encoding="utf-8")
        self.assertIn(
            '"vector_threshold": DEFAULT_SIMILARITY_THRESHOLD',
            source,
            "storage.py 又写回了阈值字面量（应与 core/vector.py 同源）",
        )

    def test_normalize_clamps_threshold(self):
        merged = WorldInfoStore._normalize_settings({"vector_threshold": 99})
        self.assertAlmostEqual(merged["vector_threshold"], MAX_SIMILARITY_THRESHOLD)
        merged = WorldInfoStore._normalize_settings({"vector_threshold": -1})
        self.assertAlmostEqual(merged["vector_threshold"], MIN_SIMILARITY_THRESHOLD)

    def test_normalize_coerces_non_string_provider(self):
        for bad in (None, 123, ["p"]):
            merged = WorldInfoStore._normalize_settings({"vector_provider_id": bad})
            self.assertEqual(merged["vector_provider_id"], "")

    def test_normalize_strips_provider_whitespace(self):
        merged = WorldInfoStore._normalize_settings({"vector_provider_id": "  p1  "})
        self.assertEqual(merged["vector_provider_id"], "p1")

    def test_normalize_negative_max_hits_becomes_zero(self):
        merged = WorldInfoStore._normalize_settings({"vector_max_hits": -5})
        self.assertEqual(merged["vector_max_hits"], 0)

    def test_vector_enabled_falsey_string_falls_back(self):
        # 手写 "false" 不能被 bool() 判成 True。
        merged = WorldInfoStore._normalize_settings({"vector_enabled": "false"})
        self.assertIs(merged["vector_enabled"], False)

    def test_schema_declares_vector_fields(self):
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        expected = {
            "vector_enabled": "bool",
            "vector_provider_id": "string",
            "vector_threshold": "float",
            "vector_max_hits": "int",
        }
        for key, type_name in expected.items():
            self.assertIn(key, schema)
            self.assertEqual(schema[key]["type"], type_name, key)


# ---------------------------------------------------------------------------
# 删书 / 改书同步清理（M4 / M9-4）
# ---------------------------------------------------------------------------


class StoragePruneTests(unittest.TestCase):
    def _store(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return WorldInfoStore(pathlib.Path(tmp.name) / "worldinfo")

    def test_delete_book_prunes_vectors(self):
        store = self._store()
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [{"uid": "1", "data": {"key": ["k"], "content": "c"}}],
        })
        book_id = str(book["id"])
        store.vector_store.save(
            book_id, provider_id="p", model="m", dim=2,
            vectors={"1": _unit(1, 0)}, hashes={"1": "h"},
        )
        self.assertIsNotNone(store.vector_store.load(book_id))
        store.delete_book(book_id)
        self.assertIsNone(store.vector_store.load(book_id))

    def test_save_book_prunes_removed_entry_vectors(self):
        store = self._store()
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"key": ["a"], "content": "c1"}},
                {"uid": "2", "data": {"key": ["b"], "content": "c2"}},
            ],
        })
        book_id = str(book["id"])
        store.vector_store.save(
            book_id, provider_id="p", model="m", dim=2,
            vectors={"1": _unit(1, 0), "2": _unit(0, 1)},
            hashes={"1": "h1", "2": "h2"},
        )
        # 删掉第二条后保存：只剩 "1" 的向量。
        book["entries"] = [item for item in book["entries"] if str(item.get("uid")) != "2"]
        store.save_book(book, owned=True)
        loaded = store.vector_store.load(book_id)
        self.assertEqual(set(loaded[1]), {"1"})


# ---------------------------------------------------------------------------
# P1-1：换模型后重建必须整本重算，不能复用旧模型向量
# ---------------------------------------------------------------------------


class _StubHandle:
    """假的 ``EmbeddingHandle``：``get_embeddings`` 按模型返回不同向量。"""

    def __init__(self, provider_id, model, dim=4, scale=1.0):
        import types as _types

        self.provider_id = provider_id
        self.model = model
        self.dim = dim
        self._scale = scale
        self.calls = 0
        # 复用 main 的 EmbeddingHandle 结构（NamedTuple 字段顺序一致）
        self.as_tuple = _types.SimpleNamespace(
            provider=self, provider_id=provider_id, model=model, dim=dim,
        )

    async def get_embeddings(self, texts):
        self.calls += 1
        # 不同模型给不同方向，便于断言「向量确实被重算了」。
        base = [self._scale, 1.0, 0.0, 0.0]
        return [list(base) for _ in texts]


class RebuildOnModelChangeTests(unittest.TestCase):
    """P1-1：切换嵌入模型后重建，**不能**复用旧模型向量再盖上新的签名。

    只比 ``content_hash`` 不够：换模型后条目文本没变，全部条目都会走
    ``reused`` 分支，然后用新模型的签名覆盖保存旧模型的向量。线上就会拿
    新模型的查询向量去跟旧模型的条目向量算出一堆乱分。
    """

    @classmethod
    def setUpClass(cls):
        cls.module = load_plugin_module()

    def _store(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return WorldInfoStore(pathlib.Path(tmp.name) / "worldinfo")

    def _handle(self, provider_id, model, dim, scale):
        stub = _StubHandle(provider_id, model, dim, scale)
        return self.module.EmbeddingHandle(stub, provider_id, model, dim)

    def _build(self, store, handle):
        import asyncio

        plugin = object.__new__(self.module.Main)
        plugin.logger = _NullLogger()
        plugin.store = store
        plugin._vector_build_state = {"running": False, "book_id": "", "book_name": "",
                                      "done": 0, "total": 0, "error": "",
                                      "provider_id": "", "model": "", "summary": None}
        books = []
        for meta in store.list_books():
            view = store.get_book_view(str(meta["id"]))
            if view:
                books.append(view)
        return asyncio.run(plugin._build_vector_index(books, handle))

    def test_switching_model_recomputes_everything(self):
        store = self._store()
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [
                # 必须勾 vectorized：向量索引只对勾选了的条目生效。
                {"uid": "1", "data": {"key": ["a"], "content": "c1", "vectorized": True}},
                {"uid": "2", "data": {"key": ["b"], "content": "c2", "vectorized": True}},
            ],
        })
        book_id = str(book["id"])

        first = self._build(store, self._handle("p1", "m1", 4, 1.0))
        self.assertEqual(first["built"], 2)
        self.assertEqual(first["reused"], 0)

        # 同一模型再建一次：全部复用。
        second = self._build(store, self._handle("p1", "m1", 4, 1.0))
        self.assertEqual(second["built"], 0, "同模型重建不应重算")
        self.assertEqual(second["reused"], 2)

        # 换模型：必须整本重算，reused 归零。
        third = self._build(store, self._handle("p2", "m2", 4, 9.0))
        self.assertEqual(
            third["built"], 2,
            "换模型后仍复用旧向量（P1-1 回归）",
        )
        self.assertEqual(third["reused"], 0, "换模型后不得复用（P1-1 回归）")

        # 且落盘的签名/模型必须是新的。
        meta, vectors = store.vector_store.load(book_id)
        self.assertEqual(meta["provider_id"], "p2")
        self.assertEqual(meta["model"], "m2")
        # 旧模型 scale=1.0 → 归一化后 [0.707, 0.707, 0, 0]
        # 新模型 scale=9.0 → 归一化后 [0.994, 0.110, 0, 0]
        self.assertGreater(vectors["1"][0], 0.9, "落盘向量仍是旧模型的（P1-1 回归）")

    def test_switching_dim_recomputes_everything(self):
        store = self._store()
        store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"key": ["a"], "content": "c1", "vectorized": True}}
            ],
        })
        self._build(store, self._handle("p1", "m1", 4, 1.0))
        # provider/model 不变但维度变了（用户改了 embedding_dimensions）。
        result = self._build(store, self._handle("p1", "m1", 8, 1.0))
        self.assertEqual(result["built"], 1, "维度变了却复用了旧向量（P1-1 回归）")

    def test_unknown_static_dim_still_reuses(self):
        # handle.dim == 0 表示配置里查不到静态维度，此时不能拿它做判据，
        # 否则「维度未知」会被误判成「维度变了」而白白全量重建。
        store = self._store()
        store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"key": ["a"], "content": "c1", "vectorized": True}}
            ],
        })
        self._build(store, self._handle("p1", "m1", 4, 1.0))
        result = self._build(store, self._handle("p1", "m1", 0, 1.0))
        self.assertEqual(result["reused"], 1, "维度未知时不应触发全量重建")

    def test_summary_dim_survives_trailing_empty_book(self):
        # P3：末尾一本没有合格条目（dim == 0）时，不能把前面几本的维度覆盖成 0。
        store = self._store()
        store.add_book({
            "name": "有内容", "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"key": ["a"], "content": "c1", "vectorized": True}}
            ],
        })
        store.add_book({
            "name": "全禁用", "format": "st_entries_array",
            "entries": [
                {"uid": "9", "data": {"key": ["z"], "content": "cz", "disable": True, "vectorized": True}}
            ],
        })
        result = self._build(store, self._handle("p1", "m1", 4, 1.0))
        self.assertEqual(result["dim"], 4, "summary.dim 被末尾空书覆盖成 0")


class _NullLogger:
    def debug(self, *a, **k):
        pass

    def info(self, *a, **k):
        pass

    def warning(self, *a, **k):
        pass

    def error(self, *a, **k):
        pass

    def exception(self, *a, **k):
        pass


# ---------------------------------------------------------------------------
# P1-2：向量命中不得绕过 selectiveLogic / check_probability
# ---------------------------------------------------------------------------


class VectorRespectsConstraintsTests(unittest.TestCase):
    """向量只替代**主键检测**，其余约束（辅助词、概率）照常生效。

    早期实现在 ``if not primary`` 里直接 ``return True, 1, []``，跳过了
    ``selectiveLogic`` 与 ``check_probability``：带 NOT ANY 屏蔽词或 AND ALL
    辅助条件的条目，只要向量命中就无视辅助词直接激活。
    """

    def _entry(self, **extra):
        base = {"key": ["不会命中的词"], "content": "正文"}
        base.update(extra)
        return base

    def test_not_any_blocker_still_vetoes(self):
        # NOT ANY = 2：任何辅助词命中就否决。向量命中不能绕过它。
        entry = self._entry(
            keysecondary=["屏蔽词"], selective=True, selectiveLogic=2,
        )
        matched, _score, _hits = entry_matches(
            entry, "这里有屏蔽词", vector_similarity=0.9
        )
        self.assertFalse(matched, "向量命中绕过了 NOT ANY 屏蔽词（P1-2 回归）")

    def test_and_all_requirement_still_applies(self):
        # AND ALL = 3：所有辅助词都要命中。向量命中不能绕过。
        # 注意文本必须**真的不含**「乙」，否则 AND ALL 自然满足，测不出问题。
        entry = self._entry(
            keysecondary=["甲", "乙"], selective=True, selectiveLogic=3,
        )
        matched, _score, _hits = entry_matches(
            entry, "这里只有甲", vector_similarity=0.9
        )
        self.assertFalse(matched, "向量命中绕过了 AND ALL 辅助条件（P1-2 回归）")

    def test_and_all_satisfied_still_activates(self):
        # 辅助词满足时向量命中照常激活（对照组：不能「修好一个坏的另一个」）。
        entry = self._entry(
            keysecondary=["甲", "乙"], selective=True, selectiveLogic=3,
        )
        matched, _score, _hits = entry_matches(
            entry, "甲和乙都在", vector_similarity=0.9
        )
        self.assertTrue(matched)

    def test_probability_roll_still_applies(self):
        # check_probability=True（直接调用方的默认）时掷骰必须生效。
        entry = self._entry(probability=1, useProbability=True)
        matched, _score, _hits = entry_matches(
            entry, "无关文本", rng=random.Random(12345),
            vector_similarity=0.9, check_probability=True,
        )
        self.assertFalse(matched, "向量命中绕过了概率掷骰（P1-2 回归）")

    def test_baseline_score_preserved(self):
        # 修完约束后 J2 基线分仍在（不能因为改了控制流就丢掉）。
        entry = self._entry()
        matched, score, _hits = entry_matches(entry, "无关文本", vector_similarity=0.9)
        self.assertTrue(matched)
        self.assertEqual(score, 1)

    def test_keyword_score_wins_over_baseline(self):
        entry = {"key": ["甲", "乙"], "content": "正文"}
        matched, score, _hits = entry_matches(entry, "甲和乙", vector_similarity=0.9)
        self.assertTrue(matched)
        self.assertEqual(score, 2, "有主键命中时不应被基线 1 覆盖")


# ---------------------------------------------------------------------------
# P2-2：terminate() 必须取消后台构建任务
# ---------------------------------------------------------------------------


class TerminateCancelsBuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_plugin_module()

    def test_terminate_cancels_running_task(self):
        import asyncio

        async def _scenario():
            started = asyncio.Event()

            async def _forever():
                started.set()
                await asyncio.sleep(3600)

            plugin = object.__new__(self.module.Main)
            plugin._vector_build_task = asyncio.create_task(_forever())
            await started.wait()
            task = plugin._vector_build_task
            self.assertFalse(task.done())
            await plugin.terminate()
            # cancel() 是异步生效的：让出一次控制权后任务应已是 cancelled。
            await asyncio.sleep(0)
            self.assertTrue(task.cancelled(), "terminate() 没有取消后台构建任务（P2-2 回归）")
            self.assertIsNone(plugin._vector_build_task)

        asyncio.run(_scenario())

    def test_terminate_tolerates_missing_or_done_task(self):
        import asyncio

        async def _scenario():
            plugin = object.__new__(self.module.Main)
            # 没有该属性（旧实例 / 测试替身）不能抛。
            await plugin.terminate()

            async def _noop():
                return None

            task = asyncio.create_task(_noop())
            await task
            plugin._vector_build_task = task
            await plugin.terminate()  # 已完成的任务不应出错
            self.assertIsNone(plugin._vector_build_task)

        asyncio.run(_scenario())


# ---------------------------------------------------------------------------
# 按词条 vectorized 精准建库与召回（对齐 SillyTavern 默认口径）
# ---------------------------------------------------------------------------


class EntryEligibilityTests(unittest.TestCase):
    """资格判定：未禁用 + 非常驻 + 勾了 ``vectorized``。

    三处（建索引 / 状态统计 / Hook 召回）必须共用同一个判定函数，否则会出现
    「建了但不召回」或「召回了没建」这类静默漂移。
    """

    @classmethod
    def setUpClass(cls):
        cls.module = load_plugin_module()

    def test_plain_entry_is_not_eligible(self):
        self.assertFalse(self.module._is_entry_vector_eligible({"key": ["a"]}))

    def test_vectorized_is_eligible(self):
        self.assertTrue(
            self.module._is_entry_vector_eligible({"key": ["a"], "vectorized": True})
        )

    def test_disabled_is_not_eligible(self):
        self.assertFalse(
            self.module._is_entry_vector_eligible(
                {"vectorized": True, "disable": True}
            )
        )

    def test_constant_is_not_eligible(self):
        # 常驻条目每轮必注入，算向量纯属浪费，也不该进语义召回池。
        self.assertFalse(
            self.module._is_entry_vector_eligible(
                {"vectorized": True, "constant": True}
            )
        )

    def test_non_mapping_is_not_eligible(self):
        for bad in (None, "x", 123, ["a"]):
            self.assertFalse(self.module._is_entry_vector_eligible(bad))


class V2KeysCompatTests(unittest.TestCase):
    """P2-4：V2 用 ``keys``，ST 用 ``key``，两者都要读。

    只读 ``key`` 会让 Character Book V2 条目**丢失全部关键词**，索引文本只剩
    正文；没有正文的 V2 条目则被当成空文本跳过 —— 表现为「明明勾了 vectorized
    却一直显示待索引」。
    """

    @classmethod
    def setUpClass(cls):
        cls.module = load_plugin_module()

    def test_reads_key(self):
        self.assertEqual(
            self.module._entry_keys_for_index({"key": ["甲"]}), ["甲"]
        )

    def test_reads_keys_when_key_absent(self):
        self.assertEqual(
            self.module._entry_keys_for_index({"keys": ["乙"]}), ["乙"]
        )

    def test_key_wins_when_both_present(self):
        self.assertEqual(
            self.module._entry_keys_for_index({"key": ["甲"], "keys": ["乙"]}), ["甲"]
        )

    def test_empty_when_neither(self):
        self.assertEqual(self.module._entry_keys_for_index({}), [])

    def test_v2_entry_index_text_keeps_keys(self):
        # 端到端：V2 条目的索引文本必须含有关键词。
        text = self.module.entry_index_text({"keys": ["张三"], "content": "正文"}, ["张三"])
        self.assertIn("张三", text)


class BuildFiltersByEligibilityTests(unittest.TestCase):
    """建索引侧：未勾 vectorized 的条目不得入缓存。"""

    @classmethod
    def setUpClass(cls):
        cls.module = load_plugin_module()

    def _store(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return WorldInfoStore(pathlib.Path(tmp.name) / "worldinfo")

    def _build(self, store, handle, *, force=False):
        import asyncio

        plugin = object.__new__(self.module.Main)
        plugin.logger = _NullLogger()
        plugin.store = store
        plugin._vector_build_state = {"running": False, "book_id": "", "book_name": "",
                                      "done": 0, "total": 0, "error": "",
                                      "provider_id": "", "model": "", "summary": None}
        books = []
        for meta in store.list_books():
            view = store.get_book_view(str(meta["id"]))
            if view:
                books.append(view)
        return asyncio.run(plugin._build_vector_index(books, handle, force=force))

    def _handle(self, provider_id="p1", model="m1", dim=4, scale=1.0):
        stub = _StubHandle(provider_id, model, dim, scale)
        return self.module.EmbeddingHandle(stub, provider_id, model, dim)

    def test_only_vectorized_entries_indexed(self):
        store = self._store()
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"key": ["a"], "content": "c1", "vectorized": True}},
                {"uid": "2", "data": {"key": ["b"], "content": "c2"}},  # 未勾
                {"uid": "3", "data": {"key": ["c"], "content": "c3",
                                      "vectorized": True, "constant": True}},
                {"uid": "4", "data": {"key": ["d"], "content": "c4",
                                      "vectorized": True, "disable": True}},
            ],
        })
        result = self._build(store, self._handle())
        self.assertEqual(result["built"], 1, "只应建 1 条（uid=1）")
        self.assertEqual(result["skipped"], 3, "其余 3 条应被跳过")
        meta, vectors = store.vector_store.load(str(book["id"]))
        self.assertEqual(set(vectors), {"1"})

    def test_unchecking_vectorized_drops_vector(self):
        # 取消勾选后再构建：旧向量必须被剔除，不留残影。
        store = self._store()
        book = store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"key": ["a"], "content": "c1", "vectorized": True}},
                {"uid": "2", "data": {"key": ["b"], "content": "c2", "vectorized": True}},
            ],
        })
        book_id = str(book["id"])
        self._build(store, self._handle())
        self.assertEqual(set(store.vector_store.load(book_id)[1]), {"1", "2"})

        view = store.get_book_view(book_id)
        for item in view["entries"]:
            if str(item.get("uid")) == "2":
                item["data"]["vectorized"] = False
        store.save_book(view, owned=True)
        self._build(store, self._handle())
        self.assertEqual(
            set(store.vector_store.load(book_id)[1]), {"1"},
            "取消勾选后旧向量仍在缓存（应被剔除）",
        )

    def test_v2_entry_with_only_keys_is_indexed(self):
        # P2-4 端到端：V2 条目只有 `keys` 没有 `key`，也要能建索引。
        store = self._store()
        book = store.add_book({
            "name": "V2书", "format": "character_book",
            "entries": [
                {"uid": "1", "data": {"keys": ["张三"], "content": "正文",
                                      "vectorized": True}},
            ],
        })
        result = self._build(store, self._handle())
        self.assertEqual(result["built"], 1, "V2 条目丢了 keys（P2-4 回归）")
        self.assertIsNotNone(store.vector_store.load(str(book["id"])))


class DimChangeRollbackTests(unittest.TestCase):
    """P1-3：`handle.dim == 0`（维度未知）时远端换了维度不能死锁。

    旧实现：`same_model` 因 `not handle.dim` 恒 True → 沿用旧 `dim_guess`
    → 新向量撞 `len(vec) != dim` 抛错，且旧缓存不清，用户每次点重建都重复失败。
    新实现：首次实测维度与猜测不符时回滚已复用部分、整本按新维度重算一次。
    """

    @classmethod
    def setUpClass(cls):
        cls.module = load_plugin_module()

    def _store(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return WorldInfoStore(pathlib.Path(tmp.name) / "worldinfo")

    def _build(self, store, handle):
        import asyncio

        plugin = object.__new__(self.module.Main)
        plugin.logger = _NullLogger()
        plugin.store = store
        plugin._vector_build_state = {"running": False, "book_id": "", "book_name": "",
                                      "done": 0, "total": 0, "error": "",
                                      "provider_id": "", "model": "", "summary": None}
        books = []
        for meta in store.list_books():
            view = store.get_book_view(str(meta["id"]))
            if view:
                books.append(view)
        return asyncio.run(plugin._build_vector_index(books, handle))

    class _Handle:
        """可切换输出维度的假 provider。"""

        def __init__(self, module, dim):
            self.provider_id = "p1"
            self.model = "m1"
            self.dim = 0  # 模拟「配置里查不到静态维度」的常态
            self._dim = dim
            self.handle = module.EmbeddingHandle(self, self.provider_id, self.model, 0)

        async def get_embeddings(self, texts):
            return [[1.0] * self._dim for _ in texts]

    def test_remote_dim_change_rebuilds_instead_of_failing(self):
        store = self._store()
        store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"key": ["a"], "content": "c1", "vectorized": True}},
                {"uid": "2", "data": {"key": ["b"], "content": "c2", "vectorized": True}},
            ],
        })
        # 第一次：4 维。
        first = self._build(store, self._Handle(self.module, 4).handle)
        self.assertEqual(first["built"], 2)
        self.assertEqual(first["dim"], 4)

        # 远端改成 8 维（provider_id / model 都没变，静态维度未知）。
        # 旧实现会抛 RuntimeError；新实现应整本重算为 8 维。
        second = self._build(store, self._Handle(self.module, 8).handle)
        self.assertEqual(second["dim"], 8, "远端换维后没有重算（P1-3 回归）")
        self.assertEqual(second["built"], 2, "换维后必须整本重算")
        self.assertEqual(second["reused"], 0, "换维后 reused 应回滚为 0")

    def test_force_rebuilds_without_reuse(self):
        # ``force=True``：provider/model/dim 全不变，也要整本重算。
        store = self._store()
        store.add_book({
            "name": "书", "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"key": ["a"], "content": "c1", "vectorized": True}},
            ],
        })
        handle = self._Handle(self.module, 4).handle
        self._build(store, handle)
        forced = self._build(store, self._Handle(self.module, 4).handle)
        # 无 force：复用
        self.assertEqual(forced["reused"], 1)
        # 有 force：重算
        import asyncio

        plugin = object.__new__(self.module.Main)
        plugin.logger = _NullLogger()
        plugin.store = store
        plugin._vector_build_state = {"running": False, "book_id": "", "book_name": "",
                                      "done": 0, "total": 0, "error": "",
                                      "provider_id": "", "model": "", "summary": None}
        books = [store.get_book_view(str(store.list_books()[0]["id"]))]
        result = asyncio.run(
            plugin._build_vector_index(books, self._Handle(self.module, 4).handle, force=True)
        )
        self.assertEqual(result["built"], 1, "force=True 应跳过复用")
        self.assertEqual(result["reused"], 0)


class VectorStoreStatusTests(unittest.TestCase):
    """P2-6：``status()`` 不解码向量，避免设置页轮询吃 58 MB 内存。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = VectorStore(pathlib.Path(tmp.name) / "vectors")

    def test_status_reports_meta_without_touching_memory(self):
        self.store.save(
            "b", provider_id="p", model="m", dim=2, vectors={"1": _unit(1, 0)}
        )
        self.store.clear_memory()
        status = self.store.status("b")
        self.assertEqual(status["indexed"], 1)
        self.assertEqual(status["dim"], 2)
        self.assertEqual(status["provider_id"], "p")
        # 关键：不能因此把向量填进内存缓存。
        self.assertEqual(self.store._memory, {}, "status() 不应解码向量入内存")

    def test_status_counts_entries_not_validated_vectors(self):
        # 口径说明：indexed 是缓存条目数，不是逐条解码校验数。
        self.store.save(
            "b", provider_id="p", model="m", dim=2, vectors={"1": _unit(1, 0)}
        )
        path = self.store.book_path("b")
        payload = json.loads(path.read_text(encoding="utf-8"))
        # 塞一条坏向量：load() 会跳过，但 status() 仍计为条目。
        payload["entries"]["2"] = {"v": "!!!bad!!!"}
        path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertEqual(self.store.status("b")["indexed"], 2)
        self.assertEqual(len(self.store.load("b")[1]), 1)

    def test_status_missing_or_corrupt(self):
        self.assertEqual(self.store.status("nope")["indexed"], 0)
        path = self.store.book_path("bad")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{oops", encoding="utf-8")
        self.assertEqual(self.store.status("bad")["indexed"], 0)


class ThresholdBoolTests(unittest.TestCase):
    """P3-2：``clamp_threshold`` 必须拦 bool。

    ``float(True) == 1.0`` 会被夹到 0.99（阈值几乎失效），``False → 0.05``
    （全库召回）。两者都不是用户想表达的意思。
    """

    def test_bool_falls_back_to_default(self):
        self.assertAlmostEqual(clamp_threshold(True), DEFAULT_SIMILARITY_THRESHOLD)
        self.assertAlmostEqual(clamp_threshold(False), DEFAULT_SIMILARITY_THRESHOLD)

    def test_normal_floats_unaffected(self):
        self.assertAlmostEqual(clamp_threshold(0.62), 0.62)


if __name__ == "__main__":
    unittest.main()