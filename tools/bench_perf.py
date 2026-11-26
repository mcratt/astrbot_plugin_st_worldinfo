"""Measure the storage/API optimisation on a large worldbook.

Run::

    WORLDINFO_BENCH_SINGLE=<book.json> .venv/Scripts/python.exe tools/bench_perf.py

Reports storage, API-build and payload timings for the given book. The book
path comes from the environment because the real benchmark corpus is local-only
and must not be shipped.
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

from core.parser import parse_worldbook  # noqa: E402
from core.storage import WorldInfoStore  # noqa: E402

# 待测世界书路径，从环境变量读取：基准语料是本地数据，不能随包分发。
SOURCE = Path(os.environ.get("WORLDINFO_BENCH_SINGLE", ""))


def timed(fn, repeat=3):
    samples = []
    for _ in range(repeat):
        start = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - start) * 1000)
    return min(samples), statistics.median(samples)


def main():
    if not SOURCE.is_file():
        raise SystemExit(
            "missing benchmark book. Set WORLDINFO_BENCH_SINGLE to a worldbook "
            ".json path; the real corpus is local-only and is not shipped."
        )
    book = parse_worldbook(SOURCE.read_bytes(), SOURCE.name)
    total = len(book["entries"])
    print(f"book: {SOURCE.name}  entries={total}")

    with tempfile.TemporaryDirectory() as tmp:
        store = WorldInfoStore(Path(tmp))
        book["scope"] = store.default_scope()
        saved = store.add_book(book)
        book_id = saved["id"]
        size_mb = (Path(tmp) / "books" / f"{book_id}.json").stat().st_size / (1024 * 1024)
        print(f"on-disk: {size_mb:.2f} MB\n")

        # ---- legacy path: full book + full deepcopy + normalize everything ----
        def legacy_get():
            return store.get_book(book_id)

        get_min, get_med = timed(legacy_get)
        print(f"get_book (full deepcopy)          min {get_min:7.1f} ms  median {get_med:7.1f} ms")

        def legacy_save():
            full = store.get_book(book_id)
            full["entries"][0]["data"]["disable"] = not full["entries"][0]["data"].get("disable")
            store.save_book(full)

        save_min, save_med = timed(legacy_save, repeat=2)
        print(f"save_book (full deepcopy+dump)    min {save_min:7.1f} ms  median {save_med:7.1f} ms")

        def legacy_first_page(limit=50):
            full = store.get_book(book_id)
            view = json.loads(json.dumps(full, ensure_ascii=False))
            view.pop("source_document", None)
            page = view["entries"][:limit]
            return json.dumps({"book": {**view, "entries": page}}, ensure_ascii=False)

        lp_min, lp_med = timed(legacy_first_page)
        print(f"legacy first page build           min {lp_min:7.1f} ms  median {lp_med:7.1f} ms"
              f"  payload {len(legacy_first_page())/1024:.0f} KB")

        # ---- new path ----
        def new_first_page(limit=50):
            page = store.get_book_page(book_id, offset=0, limit=limit)
            meta = {k: v for k, v in page["book"].items() if k not in ("entries", "source_document")}
            meta["entry_count"] = page["total"]
            entries = []
            for item in page["entries"]:
                data = dict(item.get("data") or {})
                data["uid"] = item.get("uid")
                entries.append({"uid": item.get("uid"), "data": data})
            return json.dumps({"book": {**meta, "entries": entries}}, ensure_ascii=False)

        np_min, np_med = timed(new_first_page)
        print(f"new first page build              min {np_min:7.1f} ms  median {np_med:7.1f} ms"
              f"  payload {len(new_first_page())/1024:.0f} KB")
        print(f"  -> first-screen speedup: {lp_med / max(np_med, 0.01):.1f}x")

        # ---- batch vs per-entry toggling ----
        uids = [str(item["uid"]) for item in store.get_book(book_id)["entries"][:50]]

        def per_entry():
            for uid in uids:
                full = store.get_book(book_id)
                for item in full["entries"]:
                    if str(item.get("uid")) == uid:
                        item["data"]["disable"] = True
                        break
                store.save_book(full)

        def batch():
            full = store.get_book(book_id)
            wanted = set(uids)
            for item in full["entries"]:
                if str(item.get("uid")) in wanted:
                    item["data"]["disable"] = True
            store.save_book(full)

        print()
        t0 = time.perf_counter()
        per_entry()
        per_ms = (time.perf_counter() - t0) * 1000
        print(f"50 entries toggled one-by-one     {per_ms:8.0f} ms")

        t0 = time.perf_counter()
        batch()
        batch_ms = (time.perf_counter() - t0) * 1000
        print(f"50 entries in one batch write     {batch_ms:8.0f} ms")
        print(f"  -> batch speedup: {per_ms / max(batch_ms, 0.01):.1f}x")

        # ---- full pagination walk cost ----
        t0 = time.perf_counter()
        offset = 0
        pages = 0
        collected = 0
        while True:
            page = store.get_book_page(book_id, offset=offset, limit=50)
            if not page["entries"]:
                break
            collected += len(page["entries"])
            offset += len(page["entries"])
            pages += 1
        walk_ms = (time.perf_counter() - t0) * 1000
        print(f"\nfull page walk: {pages} pages, {collected} entries, {walk_ms:.0f} ms total"
              f" ({walk_ms / max(pages, 1):.1f} ms/page)")


if __name__ == "__main__":
    main()
