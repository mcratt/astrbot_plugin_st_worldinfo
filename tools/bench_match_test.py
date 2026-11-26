"""Measure the match-test overhead on the event loop.

Not part of CI: wall-clock numbers on a shared machine are too noisy for a hard
threshold. Run manually and paste the numbers into the version notes.

    python tools/bench_match_test.py [--books 12] [--entries 1947]

The interesting figure is `max_gap_ms`: how long the event loop was blocked
while the scan ran. `to_thread` does not remove the work (the GIL still
serialises Python bytecode), it just moves the stall off the request path, so
"lower" is the honest claim, never "zero".
"""
from __future__ import annotations

import argparse
import asyncio
import random
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.matcher import scan_worldbooks  # noqa: E402


def build_books(book_count: int, entries_per_book: int, seed: int = 7):
    rng = random.Random(seed)
    words = ["旅行者", "长夜", "钟声", "雪原", "回响", "守护", "遗迹", "潮汐", "星海", "契约"]
    books = []
    for book_index in range(book_count):
        entries = []
        for entry_index in range(entries_per_book):
            keys = rng.sample(words, 2)
            body = f"条目 {book_index}-{entry_index}：" + "正文内容" * rng.randint(30, 90)
            entries.append({
                "uid": str(entry_index),
                "data": {
                    "comment": f"E{book_index}-{entry_index}",
                    "key": keys,
                    "content": body,
                    "order": rng.randint(1, 200),
                    "probability": 100,
                },
            })
        books.append({
            "id": f"book{book_index}",
            "name": f"Book {book_index}",
            "enabled": True,
            "format": "st",
            "entries": entries,
        })
    return books


def run_once(books, text, *, collect: bool):
    report = {} if collect else None
    started = time.perf_counter()
    result = scan_worldbooks(books, text, rng=random.Random(11), miss_report=report)
    return time.perf_counter() - started, result, report


async def measure_event_loop(books, text, *, collect: bool):
    """Run the scan inline and record the longest gap between heartbeats."""
    gaps: list[float] = []
    stop = False

    async def heartbeat():
        last = time.perf_counter()
        while not stop:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            gaps.append((now - last) * 1000)
            last = now

    task = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.02)
    elapsed, _result, _report = run_once(books, text, collect=collect)
    stop = True
    await task
    return elapsed * 1000, (max(gaps) if gaps else 0.0)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--books", type=int, default=12)
    parser.add_argument("--entries", type=int, default=162)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--text", default="旅行者在雪原遇到了守护者，钟声也 在场")
    args = parser.parse_args()

    books = build_books(args.books, args.entries)
    total = sum(len(book["entries"]) for book in books)
    print(f"books={len(books)} entries={total}")

    for collect in (False, True):
        label = "with diagnostics" if collect else "production path "
        timings, loop_ms, gaps = [], [], []
        for _ in range(args.runs):
            elapsed, result, report = run_once(books, args.text, collect=collect)
            timings.append(elapsed * 1000)
            loop, gap = await measure_event_loop(books, args.text, collect=collect)
            loop_ms.append(loop)
            gaps.append(gap)
        print(
            f"{label} | scan p50={statistics.median(timings):7.1f} ms "
            f"max={max(timings):7.1f} ms | loop max_gap={max(gaps):6.1f} ms "
            f"| activated={len(result['activated'])} blocked={len(report or {})}"
        )


if __name__ == "__main__":
    asyncio.run(main())
