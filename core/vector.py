"""可选向量召回：二进制缓存、L2 预归一化与纯点积相似度。

本模块**只依赖标准库**，不 import ``storage`` / ``matcher`` / ``runtime``：
``matcher`` 保持纯同步、零外部依赖，向量召回由外层 Hook 先算好
``{uid: similarity}`` 再传进去。这样「默认关闭时零请求、零内存」是结构性
成立的，而不是靠运行时分支保证。

缓存格式（每本书一个 JSON 文件）::

    {
      "meta": {"provider_id": "...", "model": "...", "dim": 4096, "signature": "..."},
      "entries": {"<uid>": {"h": "<content sha256 前16位>", "v": "<base64>"}}
    }

为什么 ``float32 + base64`` 而不是纯 JSON 数字列表：4096 维浮点列表序列化后
单条约 90 KB（1,000 条约 88 MB）。``struct.pack`` 成 float32 后单条 16 KB，
base64 后约 21.8 KB。float32 的 7 位有效精度远超余弦相似度的需求
（实测区分度 0.63 vs 0.34，只用到小数点后 2 位）。

不同维度的单条开销：768 维约 4.1 KB（内存 3 KB）、1536 维约 8.2 KB
（内存 6 KB）、4096 维约 21.8 KB（内存 16 KB）。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import struct
import tempfile
import threading
import time
from array import array
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

# 相似度阈值默认值。
#
# 依据是 v0.6.0 r8 修复后的**真实 Hook 路径实测**（9 本书 / 3555 条，索引池
# 64 条，Qwen3-Embedding-8B 4096 维，6 条语义相关查询 + 4 条无关查询）：
#
#   * 无关查询的「最高分」上限（噪声地板）：**0.3593**
#   * 相关条目在 0.40 档的最低有效分：**0.4028**
#
# 0.40 落在这个窗口正中。旧的 0.45 会挡掉真正正确的条目 —— 实测中
# 「残响」(0.4442) 与「回音」(0.4405) 正是「能把声音和过去发生的事保存下来」
# 这条查询的语义答案，却都被 0.45 判为不够格；降到 0.40 后两条都能召回，
# 且 4 条无关查询依然全部 0 命中。
#
# 另需注意：0.45 的余量会随索引池构成变化被吃掉 —— 换一个小一些的池重跑时，
# 同一查询的最高分曾掉到 0.4448（在 0.45 下直接零命中）。
DEFAULT_SIMILARITY_THRESHOLD = 0.40
# 阈值允许区间。0 会让整库无条件激活（等于关掉关键词匹配），
# 1.0 只有完全相同的向量才命中，实际等价于禁用。
MIN_SIMILARITY_THRESHOLD = 0.05
MAX_SIMILARITY_THRESHOLD = 0.99

# 单条缓存内容的哈希长度（sha256 十六进制前缀）。只用于「内容变了就重建」，
# 不承担任何安全职责，16 位（64 bit）足够避免误判。
_CONTENT_HASH_LEN = 16


# ---------------------------------------------------------------------------
# 编码 / 解码
# ---------------------------------------------------------------------------


def l2_normalize(vec: Iterable[float]) -> array | None:
    """返回 L2 归一化后的 ``array('f')``；无法安全归一化时返回 ``None``。

    返回 ``None`` 的情况都必须拦住，否则下游点积会静默算错：

    * 空向量 / 全零向量 —— 模长为 0，除法会抛 ``ZeroDivisionError``；
    * 含 ``NaN`` / ``Inf`` —— 一个坏值就会把整条相似度污染成 ``nan``，
      而 ``nan >= 阈值`` 恒为 ``False``，表现为「这条永远不命中」；
    * 非数值元素 —— 来自第三方 provider 的脏返回。

    归一化放在**写入与加载**两侧，查询时只算纯点积：省掉每轮对整库重复开方。

    这里对 ``NaN`` 有**两层**防护（元素级 ``isfinite`` + 模长级 ``isfinite``）
    是有意为之：元素级检查给出精确的失败原因，模长级兜住浮点累积溢出。
    """
    try:
        values = [float(item) for item in vec]
    except (TypeError, ValueError):
        return None
    if not values:
        return None
    for value in values:
        if not math.isfinite(value):
            return None
    norm = math.sqrt(sum(value * value for value in values))
    if not math.isfinite(norm) or norm <= 0.0:
        return None
    return array("f", (value / norm for value in values))


def pack_vector(vec: Sequence[float]) -> bytes:
    """按**实际长度**打包成小端 float32，不依赖任何固定维数常量。

    显式 ``<`` 前缀：Windows 上 ``struct`` 默认也是小端，但跨机器读写缓存文件
    时依赖默认字节序是隐性 bug。
    """
    count = len(vec)
    return struct.pack(f"<{count}f", *vec)


def unpack_vector(raw: bytes) -> array | None:
    """``pack_vector`` 的逆操作，长度不是 4 的倍数时返回 ``None``。

    校验 ``len(raw) % 4 == 0`` 而不是「等于某个 dim × 4」：维度要靠实际数据
    发现（配置里通常查不到静态维度），所以这里只能验「能整除」。
    调用方另外用 ``decode_vector(expected_dim=...)`` 做维度一致性校验。
    """
    if not raw or len(raw) % 4:
        return None
    try:
        return array("f", struct.unpack(f"<{len(raw) // 4}f", raw))
    except (struct.error, ValueError):
        return None


def encode_vector(vec: Sequence[float]) -> str:
    return base64.b64encode(pack_vector(vec)).decode("ascii")


def _replace_with_retry(source: str, target: Path, attempts: int = 5) -> None:
    """``os.replace`` 的 Windows 友好封装：``PermissionError`` 短退避重试。

    Windows 上杀软 / 搜索索引器会短暂占用刚写完的文件，此时 ``os.replace`` 抛
    ``PermissionError``。不重试的话，**整次 600 秒的向量构建会因一个瞬时占用
    而全部失败**（``core/storage.py`` 的原子写早就有同款重试，这里保持一致）。
    """
    for attempt in range(attempts):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.02 * (attempt + 1))


def decode_vector(blob: str, expected_dim: int | None = None) -> array | None:
    """解 base64 → ``array('f')``；维度与 ``expected_dim`` 不符时返回 ``None``。

    ``expected_dim`` 来自缓存元数据里记录的**实际返回维度**。不一致意味着
    缓存文件损坏或被外部改过，继续用会让 ``zip()`` 悄悄截断算出错分。
    """
    if not isinstance(blob, str) or not blob:
        return None
    try:
        raw = base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError):
        return None
    vec = unpack_vector(raw)
    if vec is None:
        return None
    if expected_dim is not None and len(vec) != expected_dim:
        return None
    return vec


# ---------------------------------------------------------------------------
# 相似度
# ---------------------------------------------------------------------------


def dot_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    """两个**已 L2 归一化**向量的点积（即余弦相似度）。

    长度不等直接返回 ``0.0``（不命中），绝不让 ``zip()`` 静默截断 ——
    那会用前 N 维算出一个看似合理、实际毫无意义的高分。

    结果非有限（坏向量）同样返回 ``0.0``：``nan >= 阈值`` 恒为 ``False``，
    返回 0.0 让语义显式，也避免 ``nan`` 顺着排序键扩散。
    """
    if len(left) != len(right) or not left:
        return 0.0
    total = 0.0
    for index in range(len(left)):
        total += left[index] * right[index]
    if not math.isfinite(total):
        return 0.0
    # 归一化后点积理论值域 [-1, 1]；float32 累积误差可能略微越界。
    return max(-1.0, min(1.0, total))


def clamp_threshold(value: Any) -> float:
    """把用户填的阈值夹到安全区间；非法值回退默认。"""
    # ``bool`` 必须先拦：``float(True) == 1.0`` 会被当成合法阈值并夹到 0.99，
    # 于是「不小心传了个开关值」变成「阈值几乎失效」。``False`` 同理会被夹成
    # 0.05（等于全库召回）。两者都不是用户想表达的意思。
    if isinstance(value, bool):
        return DEFAULT_SIMILARITY_THRESHOLD
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return DEFAULT_SIMILARITY_THRESHOLD
    if not math.isfinite(parsed):
        return DEFAULT_SIMILARITY_THRESHOLD
    if parsed < MIN_SIMILARITY_THRESHOLD:
        return MIN_SIMILARITY_THRESHOLD
    if parsed > MAX_SIMILARITY_THRESHOLD:
        return MAX_SIMILARITY_THRESHOLD
    return parsed


# ---------------------------------------------------------------------------
# 缓存键
# ---------------------------------------------------------------------------


def content_hash(text: str) -> str:
    """条目索引文本的稳定哈希（用于「内容变了就重建这条」）。

    必须与 provider 无关：换模型时靠 ``cache_signature`` 整库失效，
    而不是逐条比哈希。
    """
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()[:_CONTENT_HASH_LEN]


def cache_signature(provider_id: str, model: str, dim: int) -> str:
    """``provider_id + model + dim`` 的指纹。

    三者任一变化都必须让旧缓存整体失效：维度不同会让点积直接算错，
    模型不同则向量落在完全不同的语义空间里。
    """
    raw = f"{provider_id}\x1f{model}\x1f{int(dim)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def entry_index_text(entry: Mapping[str, Any], keys: Iterable[str]) -> str:
    """生成用于 embedding 的条目文本：关键词 + 正文。

    只用正文会丢掉「关键词本来就是这条的语义摘要」这一信息；只用关键词则在
    ``constant`` 条目（无关键词）上退化成空。两者拼接最稳：即使关键词没出现在
    正文里，也能凭关键词被召回。
    """
    parts: list[str] = []
    for key in keys:
        text = str(key).strip()
        if text:
            parts.append(text)
    body = str(entry.get("content") or "").strip()
    if body:
        parts.append(body)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------


class VectorStore:
    """每本书一个向量缓存文件，读写都是原子替换。

    结构选择「一本书一个文件」而不是「一条一个文件」：3,500 条会产生 3,500 次
    ``stat`` / ``open``，在 Windows 上单是目录遍历就要几十毫秒。一本书一个文件
    也让「换模型整库重建」变成一次覆盖写。
    """

    def __init__(self, root: Path | str):
        self.root = Path(root)
        self._lock = threading.Lock()
        # 内存缓存：``book_id -> (mtime, meta, {uid: array})``。
        # 按 mtime 失效 —— 用户在 WebUI 重建索引后下一轮就能读到新数据，
        # 不需要重启插件。
        self._memory: dict[str, tuple[float, dict[str, Any], dict[str, array]]] = {}

    # -- 路径 ---------------------------------------------------------

    def book_path(self, book_id: str) -> Path:
        # 书籍 ID 已经过 ``safe_id()`` 校验（仅 ``[A-Za-z0-9_-]``），这里再挡一次
        # 是纵深防御：路径拼接是最容易被注入影响的地方。
        safe = str(book_id or "").strip()
        if not safe or any(ch in safe for ch in ("/", "\\", "..", "\x00")):
            raise ValueError(f"非法书籍 ID：{book_id!r}")
        return self.root / f"{safe}.json"

    # -- 读 -----------------------------------------------------------

    def load(self, book_id: str) -> tuple[dict[str, Any], dict[str, array]] | None:
        """返回 ``(meta, {uid: 归一化向量})``；文件不存在或已过期返回 ``None``。

        损坏（JSON 错、base64 错、维度不一致）同样返回 ``None``：让调用方当作
        「没有索引」处理，下次构建时整本重建。
        """
        try:
            path = self.book_path(book_id)
        except ValueError:
            return None
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        with self._lock:
            cached = self._memory.get(book_id)
            if cached is not None and cached[0] == mtime:
                return cached[1], cached[2]
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        meta = payload.get("meta")
        entries = payload.get("entries")
        if not isinstance(meta, dict) or not isinstance(entries, dict):
            return None
        dim = meta.get("dim")
        if not isinstance(dim, int) or dim <= 0:
            return None
        vectors: dict[str, array] = {}
        for uid, record in entries.items():
            if not isinstance(record, dict):
                continue
            vec = decode_vector(record.get("v"), expected_dim=dim)
            # 维度不符 / 坏值直接跳过该条：宁可少召回一条，也不能用错维度算分。
            if vec is None:
                continue
            vectors[str(uid)] = vec
        with self._lock:
            self._memory[book_id] = (mtime, meta, vectors)
        return meta, vectors

    # -- 写 -----------------------------------------------------------

    def save(
        self,
        book_id: str,
        *,
        provider_id: str,
        model: str,
        dim: int,
        vectors: Mapping[str, Sequence[float]],
        hashes: Mapping[str, str] | None = None,
    ) -> Path:
        """整本覆盖写。``vectors`` 里的向量**必须已经归一化**。

        不在这里归一化是刻意的：调用方按批拿 provider 返回，归一化已经在
        构建过程中做过一次，重复做只是浪费。
        """
        path = self.book_path(book_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        entries: dict[str, dict[str, str]] = {}
        hashes = hashes or {}
        for uid, vec in vectors.items():
            if len(vec) != dim:
                # 维度不一致的条目直接不入库：写进去只会让下次读到坏数据。
                continue
            record = {"v": encode_vector(vec)}
            digest = hashes.get(str(uid))
            if digest:
                record["h"] = str(digest)
            entries[str(uid)] = record
        payload = {
            "meta": {
                "provider_id": str(provider_id),
                "model": str(model),
                "dim": int(dim),
                "signature": cache_signature(provider_id, model, dim),
                "built_at": int(time.time()),
            },
            "entries": entries,
        }
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        handle, temp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(raw)
            _replace_with_retry(temp_name, path)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        with self._lock:
            # 主动失效：``os.replace`` 后 mtime 精度在某些文件系统上是秒级，
            # 同一秒内重建会让旧缓存继续被命中。
            self._memory.pop(book_id, None)
        return path

    # -- 删 -----------------------------------------------------------

    def prune_book(self, book_id: str) -> bool:
        """删除一本书的向量缓存（删书 / 换模型时调用）。

        返回是否真的删掉了文件。文件不存在不算失败 —— 「清理」应当幂等。
        """
        with self._lock:
            self._memory.pop(book_id, None)
        try:
            path = self.book_path(book_id)
        except ValueError:
            return False
        try:
            path.unlink()
            return True
        except OSError:
            return False

    def prune_stale_entries(self, book_id: str, valid_uids: Iterable[str]) -> int:
        """从缓存里删掉 UID 已不存在的记录，返回删除条数。

        与 :meth:`prune_book` 的区别：这里保留文件与元数据，只剔除孤立条目。
        改书（删掉几条条目）走这条路径，不必整本 4096 维重算。
        """
        loaded = self.load(book_id)
        if loaded is None:
            return 0
        meta, vectors = loaded
        keep = {str(item) for item in valid_uids}
        stale = [uid for uid in vectors if uid not in keep]
        if not stale:
            return 0
        # 保留原有 hash，避免下次构建把它们当成「内容已变」重算。
        hashes: dict[str, str] = {}
        try:
            raw = json.loads(self.book_path(book_id).read_text(encoding="utf-8"))
            entries = raw.get("entries") if isinstance(raw, dict) else None
            if isinstance(entries, dict):
                for uid in vectors:
                    if uid in keep:
                        record = entries.get(uid)
                        if isinstance(record, dict) and record.get("h"):
                            hashes[uid] = str(record["h"])
        except (OSError, ValueError):
            pass
        remaining = {uid: vec for uid, vec in vectors.items() if uid in keep}
        if not remaining:
            # 全部条目都被剔除 = 这本已经没有任何需要向量的东西。
            # 不能照常 ``save()``：那会留下一个 ``entries: {}`` 的空缓存文件，
            # 状态条据此显示「已有索引、维度 N、0 条」的幽灵记录，且每次
            # prune 都重写一遍（P3-5）。直接删文件才是真正的「没有索引」。
            self.prune_book(book_id)
            return len(stale)
        self.save(
            book_id,
            provider_id=str(meta.get("provider_id") or ""),
            model=str(meta.get("model") or ""),
            dim=int(meta.get("dim") or 0),
            vectors=remaining,
            hashes=hashes,
        )
        return len(stale)

    def prune_missing(self, valid_book_ids: Iterable[str]) -> list[str]:
        """清掉所有不在 ``valid_book_ids`` 里的缓存文件，返回被删的 ID。

        主要防「删书后残留」：书删了但缓存还在，下次同名重建会读到过期数据。
        """
        keep = {str(item) for item in valid_book_ids}
        removed: list[str] = []
        if not self.root.is_dir():
            return removed
        for path in self.root.glob("*.json"):
            book_id = path.stem
            if book_id in keep:
                continue
            if self.prune_book(book_id):
                removed.append(book_id)
        return removed

    def clear_memory(self) -> None:
        with self._lock:
            self._memory.clear()

    # -- 状态 ---------------------------------------------------------

    def status(self, book_id: str) -> dict[str, Any]:
        """WebUI 状态条用的只读摘要（**不解码向量**）。

        ``indexed`` 是**缓存条目数**，不是「逐条解码校验通过数」——两者可能差几条
        （``load()`` 会跳过维度不符或 base64 损坏的记录）。刻意这样做：设置页会
        每秒轮询本接口，若走 ``load()`` 就要把全库 float32 向量 base64 解码并
        常驻 ``_memory``（3,555 条 4096 维 ≈ 58 MB），只为画一行数字。
        用几条的近似误差换掉这个开销非常划算。

        ``uids`` 额外返回缓存的 UID 集合（只读 JSON 键，**不解码**），供调用方
        与「本轮合格条目」求交 —— 否则「旧的全量缓存 3555 条 vs 合格 0 条」会在
        状态条上显示成自相矛盾的 ``3555 / 0``。
        """
        empty: dict[str, Any] = {
            "indexed": 0, "dim": 0, "signature": "", "built_at": 0, "uids": frozenset(),
        }
        try:
            path = self.book_path(book_id)
        except ValueError:
            return empty
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return empty
        if not isinstance(payload, dict):
            return empty
        meta = payload.get("meta")
        entries = payload.get("entries")
        if not isinstance(meta, dict) or not isinstance(entries, dict):
            return empty
        # ``int()`` 必须包在保护里：``dim`` / ``built_at`` 手改或写坏成
        # ``"abc"`` / ``None`` / 列表时，裸 ``int()`` 会抛 ``TypeError`` /
        # ``ValueError`` 直冒到 Web 框架，把每秒一次的轮询变成 500（P3-6）。
        # 注意 `None` 已由 ``or 0`` 兜住，但字符串与列表不会有。
        try:
            dim = int(meta.get("dim") or 0)
            built_at = int(meta.get("built_at") or 0)
        except (TypeError, ValueError):
            return empty
        return {
            "indexed": len(entries),
            "dim": dim,
            "signature": str(meta.get("signature") or ""),
            "built_at": built_at,
            "provider_id": str(meta.get("provider_id") or ""),
            "model": str(meta.get("model") or ""),
            "uids": frozenset(str(uid) for uid in entries),
        }


# ---------------------------------------------------------------------------
# 召回
# ---------------------------------------------------------------------------


def recall(
    query: Sequence[float],
    vectors: Mapping[str, Sequence[float]],
    threshold: float,
    *,
    limit: int = 0,
) -> dict[str, float]:
    """对一本书做召回，返回 ``{uid: similarity}``（只含过阈值的）。

    ``query`` 必须已归一化；``vectors`` 里的也必须已归一化（``VectorStore.load``
    保证）。纯点积即可。

    ``limit > 0`` 时只保留分数最高的前 N 条 —— 一本 1,000 条的书在低阈值下
    可能大量命中，全塞进激活管线会挤爆预算、也会让 ``useGroupScoring`` 的
    选择失去意义。
    """
    hits: list[tuple[str, float]] = []
    for uid, vec in vectors.items():
        score = dot_similarity(query, vec)
        if score >= threshold:
            hits.append((str(uid), score))
    if limit > 0 and len(hits) > limit:
        hits.sort(key=lambda item: item[1], reverse=True)
        hits = hits[:limit]
    return dict(hits)
