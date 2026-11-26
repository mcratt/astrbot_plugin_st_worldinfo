"""Measure the per-request LLM-hook cost, split by stage.

The hook runs inline on AstrBot's event loop (``call_event_hook`` awaits the
handler), so every millisecond reported here is a millisecond during which the
whole process -- other sessions, the dashboard, the scheduler -- is blocked.

Usage::

    python tools/bench_hook.py              # 全部世界书 + 各阶段拆解
    python tools/bench_hook.py --cow        # 追加写时复制原型的对比（OPT-3）
    python tools/bench_hook.py --one        # 只跑单本大书（旧口径）
    python tools/bench_hook.py --store <dir> # 真实 AstrBot 数据目录上的 21 轮采样

语料路径从环境变量读取：``WORLDINFO_BENCH_DIR``（装 ``*.json`` 的目录）与
``WORLDINFO_BENCH_SINGLE``（``--one`` 用的单本）。基准语料是本地数据，不随包分发。

``--store`` 用真实部署数据 + 真实 ``inject_world_info()`` 跑「1 轮冷启动 +
20 轮热缓存」，输出 total / prep / scan / io 的 p50 / p95 / max，直接对应
``dev/docs/DEVELOPMENT_STATUS.md`` 中 Q2 / N6-a 的验收红线。由于
``inject_world_info`` 是全同步的（函数体内没有任何 ``await``），它测出的
墙钟时间**就是**事件循环的阻塞时长；真实实例只会额外叠加 CPU 竞争与 GC。
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.matcher import required_scan_depth, scan_worldbooks  # noqa: E402
from core.parser import normalize_entry, parse_worldbook  # noqa: E402
from core.runtime import apply_timed_effects  # noqa: E402
from core.storage import WorldInfoStore, _safe_int  # noqa: E402

# 基准语料目录（装若干 ``*.json``）。默认指向本地 dev/worldbooks，
# 优先级：环境变量 > 默认目录。两者都不存在时报错退出，不静默跑空。
DATA = Path(os.environ.get("WORLDINFO_BENCH_DIR") or (ROOT / "dev" / "worldbooks"))
SINGLE = Path(os.environ.get("WORLDINFO_BENCH_SINGLE") or "")
UMO = "aiocqhttp:GroupMessage:123456"


def timed(fn, repeat: int = 5) -> tuple[float, float]:
    samples = []
    for _ in range(repeat):
        start = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - start) * 1000)
    return min(samples), statistics.median(samples)


def extract_entries(raw: object) -> list:
    """Pull the entry list out of any supported worldbook container."""
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, dict):
        return []
    for container in (raw, raw.get("character_book")):
        if not isinstance(container, dict):
            continue
        entries = container.get("entries")
        if isinstance(entries, list):
            return entries
        if isinstance(entries, dict):
            return [value for value in entries.values() if isinstance(value, dict)]
    return []


def apply_timed_effects_cow(books, state, message_count):
    """Prototype: share the cached view, copy only the entries that change.

    Kept here as the reference implementation for OPT-3 so the expected saving
    can be re-measured at any time. The plugin itself does not use it.
    """
    entry_state = state.setdefault("entries", {})
    prepared = []
    for source_book in books:
        book = {key: value for key, value in source_book.items() if key != "entries"}
        book["entries"] = []
        prepared.append(book)
        for item in source_book.get("entries", []):
            data = item["data"]
            key = f"{book.get('id')}:{item.get('uid')}"
            saved = entry_state.get(key, {})
            last_message = _safe_int(
                saved.get(
                    "last_activated_message_count",
                    saved.get("last_activated", -10**9),
                ),
                -10**9,
            )
            delay = max(0, _safe_int(data.get("delay"), 0))
            sticky = max(0, _safe_int(data.get("sticky"), 0))
            cooldown = max(0, _safe_int(data.get("cooldown"), 0))
            if data.get("disable") or data.get("enabled") is False:
                pass
            elif delay or sticky or cooldown:
                elapsed = message_count - last_message
                if message_count < delay:
                    data = {**data, "disable": True}
                elif sticky and 0 < elapsed <= sticky:
                    data = {
                        **data,
                        "constant": True,
                        "probability": 100,
                        "disable": False,
                        "_worldinfo_sticky_forced": True,
                    }
                elif cooldown and 0 < elapsed <= sticky + cooldown:
                    data = {**data, "disable": True}
            runtime_item = {
                name: value
                for name, value in item.items()
                if name not in ("data", "_runtime_data")
            }
            runtime_item["_runtime_data"] = data
            book["entries"].append(runtime_item)
    return prepared


def _bench_books() -> list[Path]:
    """返回待测世界书路径。目录里没找到就报错退出，不静默跑空。"""
    if not DATA.is_dir():
        raise SystemExit(
            f"benchmark corpus dir not found: {DATA}\n"
            "Set WORLDINFO_BENCH_DIR to a directory containing *.json worldbooks; "
            "the real corpus is local-only and is not shipped."
        )
    paths = sorted(DATA.glob("*.json")) or sorted(DATA.rglob("*.json"))
    if not paths:
        raise SystemExit(
            f"no *.json worldbook found under {DATA}\n"
            "Set WORLDINFO_BENCH_DIR to a directory containing *.json worldbooks."
        )
    return paths


def load_books() -> list[dict]:
    books = []
    for path in _bench_books():
        raw = json.loads(path.read_text(encoding="utf-8"))
        entries = []
        for index, item in enumerate(extract_entries(raw)):
            data = normalize_entry(item if isinstance(item, dict) else {})
            data.setdefault("uid", index + 1)
            entries.append({"uid": str(data.get("uid", index + 1)), "data": data})
        books.append(
            {"id": path.stem, "name": path.stem, "enabled": True, "entries": entries}
        )
    return books


def run_single() -> int:
    target = SINGLE if SINGLE.is_file() else _bench_books()[0]
    raw = target.read_bytes()
    book = parse_worldbook(raw, target.name)
    book["id"] = "bench"
    book["enabled"] = True
    books = [book]
    print(f"file_bytes: {len(raw):,}")
    print(f"entries: {len(book['entries']):,}")

    def timed_effects():
        apply_timed_effects(books, {"entries": {}}, 1)

    def full_chain():
        prepared = apply_timed_effects(books, {"entries": {}}, 1)
        depth = required_scan_depth(prepared, 3)
        scan_worldbooks(
            prepared,
            "zzz-no-hit-key",
            scan_depth=depth,
            recursive=False,
            budget_chars=24000,
        )

    best_a, med_a = timed(timed_effects)
    best_b, med_b = timed(full_chain)
    print(f"apply_timed_effects  min {best_a:.1f} ms | median {med_a:.1f} ms")
    print(f"full chain           min {best_b:.1f} ms | median {med_b:.1f} ms")
    return 0


def _percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile (no interpolation), matching the acceptance script."""
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = max(0, min(len(ordered) - 1, int(round(pct / 100.0 * len(ordered))) - 1))
    return ordered[index]


def run_store(store_root: str, umo: str = UMO, rounds: int = 21) -> int:
    """Real deployed data + real ``inject_world_info()``: 1 cold + N-1 warm rounds.

    The hook is fully synchronous, so the measured wall time *is* the event-loop
    blocking time. A live AstrBot instance would only add CPU contention and GC
    on top of these numbers.
    """
    import asyncio
    import types

    from tests.match_test_support import load_plugin_module, make_logger

    root = Path(store_root).expanduser()
    if not root.is_absolute():
        root = (ROOT / root).resolve()
    if not (root / "books").is_dir():
        print(f"找不到世界书目录：{root / 'books'}", file=sys.stderr)
        return 2

    module = load_plugin_module()
    store = module.WorldInfoStore(root)
    books_meta = store.list_books()
    entries = sum(int(item.get("entry_count", 0)) for item in books_meta)
    print(f"store={root}")
    print(f"books={len(books_meta)}  entries={entries:,}")

    plugin = object.__new__(module.Main)
    plugin.store = store
    plugin.config = {}

    # 捕获 Hook 自己发的三段计时（DEBUG 级），用于超线时定位真实抖动源。
    import re as _re

    _stage_pat = _re.compile(
        r"WorldInfo hook took ([0-9.]+) ms \(prep=([0-9.]+), scan=([0-9.]+), io=([0-9.]+)\)"
    )
    captured: list[str] = []

    def _debug(message, *args, **kwargs):
        captured.append(message % args if args else str(message))

    plugin.logger = types.SimpleNamespace(
        debug=_debug,
        exception=lambda *a, **k: None,
        error=lambda *a, **k: None,
        warning=lambda *a, **k: None,
    )

    class _Event:
        unified_msg_origin = umo

        def get_sender_name(self):
            return "旅行者"

        def get_group_id(self):
            return umo.split(":")[-1]

        def get_sender_id(self):
            return "456"

        def get_platform_name(self):
            return umo.split(":")[0]

    prompts = [
        "旅人在长夜里与守林人谈起旧城的钟声。",
        "风雪压过山口，商队的足迹被一层层掩埋。",
        "列车驶出隧道，窗外的灯火一段段退去。",
        "地图上的经纬线在河湾上空缓缓收拢。",
        "钟楼的回响穿过雨幕，落在空旷的广场上。",
    ]

    samples: list[tuple[float, float, float, float]] = []

    async def _drive() -> None:
        # 所有轮次跑在**同一个**事件循环里：真机 AstrBot 全程复用一个 loop，
        # 若每轮 asyncio.run() 一次，新建/销毁 loop 带来的分配与 GC 会把 p95
        # 抬高 20 ms 以上，那是测量假象而不是插件开销。
        for index in range(max(2, rounds)):
            # 固定文本长度：scan_worldbooks 的成本随扫描文本线性增长，若让长度轮换，
            # p95 里混进的会是「输入更长」而不是「抖动」。长度敏感性单独用
            # `--vary-length` 观察，不参与验收判定。
            repeat = 4 + (index % 3) if "--vary-length" in sys.argv else 6
            payload = prompts[index % len(prompts)] * repeat
            req = types.SimpleNamespace(
                system_prompt="static",
                contexts=[],
                prompt=payload,
                extra_user_content_parts=[],
            )
            captured.clear()
            start = time.perf_counter()
            await plugin.inject_world_info(_Event(), req)
            total = (time.perf_counter() - start) * 1000
            prep = scan = io = 0.0
            for line in captured:
                match = _stage_pat.search(line)
                if match:
                    _total, prep, scan, io = (float(value) for value in match.groups())
                    break
            samples.append((total, prep, scan, io))

    asyncio.run(_drive())

    cold = samples[0]
    warm = samples[1:]
    print(f"\n冷启动首轮: total={cold[0]:.1f} ms (prep={cold[1]:.1f}, scan={cold[2]:.1f}, io={cold[3]:.1f})（不计入统计）")
    print(f"热缓存样本数: {len(warm)}")
    for name, column in (("total", 0), ("prep", 1), ("scan", 2), ("io", 3)):
        values = [item[column] for item in warm]
        print(
            f"  {name:5s}: p50={statistics.median(values):5.1f} ms | "
            f"p95={_percentile(values, 95):5.1f} ms | "
            f"max={max(values):5.1f} ms | min={min(values):5.1f} ms"
        )
    totals = [item[0] for item in warm]
    p50 = statistics.median(totals)
    p95 = _percentile(totals, 95)
    ok = p50 <= 30.0 and p95 <= 45.0
    print(f"\n验收判定 (p50 <= 30 ms 且 p95 <= 45 ms): {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def main(argv: list[str]) -> int:
    if "--store" in argv:
        position = argv.index("--store")
        if position + 1 >= len(argv):
            print("--store 需要一个目录参数", file=sys.stderr)
            return 2
        return run_store(argv[position + 1])
    if "--one" in argv:
        return run_single()

    books = load_books()
    total_entries = sum(len(book["entries"]) for book in books)
    total_chars = sum(
        len(str(item["data"].get("content") or ""))
        for book in books
        for item in book["entries"]
    )
    timed_entries = sum(
        1
        for book in books
        for item in book["entries"]
        if (item["data"].get("delay") or 0)
        or (item["data"].get("sticky") or 0)
        or (item["data"].get("cooldown") or 0)
    )
    print(f"books={len(books)}  entries={total_entries:,}  正文={total_chars:,} 字符")
    print(f"带 delay/sticky/cooldown 的条目：{timed_entries} / {total_entries}")

    state = {
        "turn_index": 50,
        "entries": {
            f"{book['id']}:{item['uid']}": {"last_activated_message_count": 40}
            for book in books
            for item in book["entries"][:120]
        },
    }
    prompt = "旅人在长夜里与守林人谈起旧城的钟声。" * 8
    stages: dict[str, list[float]] = {}

    def record(name: str, fn):
        start = time.perf_counter()
        value = fn()
        stages.setdefault(name, []).append((time.perf_counter() - start) * 1000)
        return value

    with tempfile.TemporaryDirectory() as tmp:
        store = WorldInfoStore(Path(tmp) / "worldinfo")
        # 把 12 本书灌进真实 store，这样 get_book_view() 给的是缓存对象，
        # get_normalized_book() 才能按身份命中。
        for book in books:
            parsed = parse_worldbook(
                {"name": book["name"], "entries": {}}, "x.json"
            )
            parsed["entries"] = [
                {"uid": item["uid"], "data": json.loads(json.dumps(item["data"]))}
                for item in book["entries"]
            ]
            saved = store.add_book(parsed)
            book["id"] = saved["id"]
        views = [view for view in (store.get_book_view(b["id"]) for b in books) if view]

        # 冷启动：第一次构建规范化窗口的代价
        cold_start = time.perf_counter()
        store.get_normalized_book(views[0])
        cold_first_ms = (time.perf_counter() - cold_start) * 1000
        for view in views[1:]:
            store.get_normalized_book(view)
        print(f"冷构建（首本，{len(views[0]['entries'])} 条）：{cold_first_ms:.1f} ms")

        for _ in range(5):
            prepared = record(
                "apply_timed_effects",
                lambda: apply_timed_effects(
                    views, state, 30, normalized_getter=store.get_normalized_book
                ),
            )
            depth = record(
                "required_scan_depth", lambda: required_scan_depth(prepared, 3)
            )
            record(
                "scan_worldbooks",
                lambda: scan_worldbooks(
                    prepared, prompt, scan_depth=depth, recursive=True, budget_chars=24000
                ),
            )
        # 回退路径（无缓存）作对照
        for _ in range(3):
            record(
                "apply_timed_effects(fallback)",
                lambda: apply_timed_effects(views, state, 30),
            )

        print("\n---- 纯内存阶段（热缓存）----")
        memory_total = 0.0
        for name in ("apply_timed_effects", "required_scan_depth", "scan_worldbooks"):
            median = statistics.median(stages[name])
            memory_total += median
            print(
                f"  {name:28s} median {median:7.2f} ms   min {min(stages[name]):6.2f} ms"
            )
        print(f"  {'小计':26s} median {memory_total:7.2f} ms")
        fallback = statistics.median(stages["apply_timed_effects(fallback)"])
        print(f"  {'apply_timed_effects(无缓存回退)':22s} median {fallback:7.2f} ms")

        print("\n---- 磁盘阶段（每轮都发生）----")
        store.save_session_state(UMO, state)
        session_path = next(store.sessions_dir.glob("*.json"))
        for _ in range(5):
            record("get_session_state", lambda: store.get_session_state(UMO))
            record("save_session_state", lambda: store.save_session_state(UMO, state))
        print(
            f"  get_session_state      median {statistics.median(stages['get_session_state']):7.2f} ms"
            f"   ({session_path.stat().st_size/1024:.1f} KB, {len(state['entries'])} 条记录)"
        )
        print(
            f"  save_session_state     median {statistics.median(stages['save_session_state']):7.2f} ms"
        )

        for index in range(300):
            store.register_target(
                {
                    "umo": f"aiocqhttp:GroupMessage:{200000 + index}",
                    "kind": "group",
                    "display_name": f"群聊 {200000 + index}",
                }
            )
        existing = {
            "umo": "aiocqhttp:GroupMessage:200000",
            "kind": "group",
            "display_name": "群聊 200000",
        }
        short_circuit, _ = timed(lambda: store.register_target(existing))
        print(
            f"  register_target(短路)  median {short_circuit:7.2f} ms"
            f"   (targets.json {store.targets_path.stat().st_size/1024:.1f} KB)"
        )

    if "--cow" in argv:
        print("\n---- OPT-3 原型对比 ----")

        def old():
            apply_timed_effects(books, {"entries": dict(state["entries"])}, 30)

        def cow():
            apply_timed_effects_cow(books, {"entries": dict(state["entries"])}, 30)

        _, old_med = timed(old)
        _, cow_med = timed(cow)
        print(f"  逐条 deepcopy  median {old_med:7.2f} ms")
        print(f"  写时复制        median {cow_med:7.2f} ms")
        print(f"  预计节省 {(1 - cow_med / old_med):.1%}")
        left = apply_timed_effects(books, {"entries": dict(state["entries"])}, 30)
        right = apply_timed_effects_cow(books, {"entries": dict(state["entries"])}, 30)
        equal = all(
            x["_runtime_data"] == y["_runtime_data"] and x["uid"] == y["uid"]
            for book_a, book_b in zip(left, right)
            for x, y in zip(book_a["entries"], book_b["entries"])
        )
        print(f"  输出等价：{equal}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
