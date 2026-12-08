"""Isolation contract for the match-test endpoint (A layer).

These tests exist because the panel must be provably side-effect free: it may
read books, groups and settings, and nothing else. The review of the first
design found two ways that was violated in practice:

* passing ``rng=None`` fell back to the module-level ``random``, so one test
  advanced the same generator the live hook uses;
* keeping a disabled book in the request list did nothing, because the matcher
  itself skips disabled books.

Both are covered here, along with the "no writes, no session state, no cached
object mutation" invariants from `dev/docs/archive/DESIGN-0.3.9-match-test-final.md` §2.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import random
import tempfile
import unittest
from pathlib import Path

from core.storage import DEFAULT_SETTINGS, WorldInfoStore

from tests.match_test_support import FakeRequest, load_plugin_module, make_logger

READ_ONLY_METHODS = {
    "get_settings", "list_books", "list_groups", "get_book_view", "list_targets",
    "is_book_damaged",
}
WRITE_PREFIXES = (
    "save_", "delete_", "clear_", "reorder_", "move_", "register_",
    "get_session_", "ensure_",
)


def _book(book_id="b1", entries=None, enabled=True, name=None, fmt="st"):
    return {
        "id": book_id,
        "name": name or book_id,
        "enabled": enabled,
        "format": fmt,
        "scope": {"mode": "global", "target_umos": []},
        "entries": [
            {"uid": str(index), "data": data}
            for index, data in enumerate(entries or [])
        ],
    }


class GuardedStore:
    """Fake store that screams if the endpoint reaches for anything writable."""

    def __init__(self, books, settings=None):
        if isinstance(books, dict):
            books = [books]
        self.books = {book["id"]: book for book in books}
        self.settings = copy.deepcopy(settings or DEFAULT_SETTINGS)
        self.reads: list[str] = []
        self.forbidden: list[str] = []

    def get_settings(self):
        self.reads.append("get_settings")
        return copy.deepcopy(self.settings)

    def get_book_view(self, book_id):
        self.reads.append(f"get_book_view:{book_id}")
        return self.books.get(book_id)

    def list_books(self):
        self.reads.append("list_books")
        return [
            {key: value for key, value in book.items() if key != "entries"}
            for book in self.books.values()
        ]

    def list_groups(self):
        self.reads.append("list_groups")
        return []

    def is_book_damaged(self, book_id):
        # 只读查询：匹配测试用它区分「书不存在」与「书损坏」。
        self.reads.append(f"is_book_damaged:{book_id}")
        return None

    def __getattr__(self, name):
        if name.startswith(WRITE_PREFIXES):
            def _forbidden(*args, **kwargs):
                self.forbidden.append(name)
                raise AssertionError(f"match test must not call {name}")
            return _forbidden
        raise AttributeError(name)


class MatchTestIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_plugin_module()

    def _plugin(self, store):
        plugin = object.__new__(self.module.Main)
        plugin.store = store
        plugin.logger = make_logger()
        plugin._match_test_busy = False
        plugin._match_test_task = None
        return plugin

    def _call(self, plugin, payload):
        self.module.request = FakeRequest(payload)
        return asyncio.run(plugin.api_test())

    # ---------------- RNG ----------------

    def _run_with_rng_probe(self, payload, books):
        store = GuardedStore(books)
        plugin = self._plugin(store)
        random.seed(20261120)
        before = random.getstate()
        result = self._call(plugin, payload)
        after = random.getstate()
        self.assertTrue(result.get("ok"), result)
        return before == after, result

    def test_unseeded_request_does_not_change_global_rng(self):
        """`seed: null` must still use a private generator."""
        books = [_book(entries=[
            {"key": ["甲"], "content": "命中"},
            {"key": ["甲"], "content": "概率", "probability": 50, "useProbability": True},
        ])]
        unchanged, _ = self._run_with_rng_probe(
            {"text": "甲", "book_ids": ["b1"], "seed": None}, books
        )
        self.assertTrue(unchanged, "seed=null advanced the module-level RNG")

    def test_seeded_request_does_not_change_global_rng(self):
        books = [_book(entries=[
            {"key": ["甲"], "content": "概率", "probability": 50, "useProbability": True},
        ])]
        unchanged, _ = self._run_with_rng_probe(
            {"text": "甲", "book_ids": ["b1"], "seed": 1234}, books
        )
        self.assertTrue(unchanged)

    def test_probability_path_does_not_touch_global_rng(self):
        books = [_book(entries=[
            {"key": ["甲"], "content": "必然", "probability": 50, "useProbability": True},
        ])]
        unchanged, _ = self._run_with_rng_probe(
            {"text": "甲", "book_ids": ["b1"], "seed": None}, books
        )
        self.assertTrue(unchanged)

    def test_weighted_group_path_does_not_touch_global_rng(self):
        books = [_book(entries=[
            {"key": ["甲"], "content": "A", "group": "g", "groupWeight": 3},
            {"key": ["甲"], "content": "B", "group": "g", "groupWeight": 1},
        ])]
        unchanged, _ = self._run_with_rng_probe(
            {"text": "甲", "book_ids": ["b1"], "seed": None}, books
        )
        self.assertTrue(unchanged)

    def test_same_seed_is_reproducible(self):
        books = [_book(entries=[
            {"key": ["甲"], "content": "A", "group": "g", "groupWeight": 3},
            {"key": ["甲"], "content": "B", "group": "g", "groupWeight": 1},
        ])]
        payload = {"text": "甲", "book_ids": ["b1"], "seed": 99}
        first = self._call(self._plugin(GuardedStore(books)), payload)
        second = self._call(self._plugin(GuardedStore(books)), payload)
        self.assertEqual(
            [item["uid"] for item in first["activated"]],
            [item["uid"] for item in second["activated"]],
        )

    # ---------------- store surface ----------------

    def test_does_not_call_any_store_write_method(self):
        store = GuardedStore(_book(entries=[{"key": ["甲"], "content": "x"}]))
        plugin = self._plugin(store)
        result = self._call(plugin, {"text": "甲", "book_ids": ["b1"]})
        self.assertTrue(result.get("ok"))
        self.assertEqual(store.forbidden, [])
        # ``list_books`` 是只读调用，用于计算 persona_bound_ids（来源优先级
        # 需要知道哪些书绑定了人格）。必须用 list_books 而不是 get_book_view：
        # 前者 scope 已合成分组覆盖，后者是磁盘原书会漏掉「继承分组人格绑定」。
        self.assertEqual(
            store.reads, ["get_settings", "get_book_view:b1", "list_books"]
        )

    def test_does_not_read_session_state(self):
        store = GuardedStore(_book(entries=[{"key": ["甲"], "content": "x"}]))
        plugin = self._plugin(store)
        self._call(plugin, {"text": "甲", "book_ids": ["b1"]})
        self.assertNotIn("get_session_state", store.reads)

    def test_cached_book_identity_and_content_unchanged(self):
        book = _book(entries=[
            {"key": ["甲"], "content": "命中"},
            {"key": ["甲"], "content": "  "},
            {"key": ["甲"], "content": "另一个", "probability": 50},
        ])
        store = GuardedStore([book])
        cached = store.get_book_view("b1")
        snapshot = copy.deepcopy(cached)
        plugin = self._plugin(store)
        self._call(plugin, {"text": "甲", "book_ids": ["b1"]})
        self.assertIs(store.get_book_view("b1"), cached)
        self.assertEqual(cached, snapshot)

    def test_cached_settings_unchanged(self):
        store = GuardedStore(
            _book(entries=[{"key": ["甲"], "content": "x"}]),
            settings={**DEFAULT_SETTINGS, "budget_chars": 12345},
        )
        snapshot = copy.deepcopy(store.settings)
        plugin = self._plugin(store)
        self._call(plugin, {
            "text": "甲", "book_ids": ["b1"],
            "overrides": {"budget_chars": 77, "recursive": False},
        })
        self.assertEqual(store.settings, snapshot)

    def test_overrides_are_echoed_but_not_persisted(self):
        store = GuardedStore(_book(entries=[{"key": ["甲"], "content": "x"}]))
        plugin = self._plugin(store)
        result = self._call(plugin, {
            "text": "甲", "book_ids": ["b1"],
            "overrides": {"budget_chars": 77, "recursive": False},
        })
        effective = result["summary"]["effective_settings"]
        self.assertEqual(effective["budget_chars"], 77)
        self.assertFalse(effective["recursive"])
        self.assertEqual(store.settings["budget_chars"], DEFAULT_SETTINGS["budget_chars"])
        self.assertTrue(store.settings["recursive"])

    def test_settings_file_untouched_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = WorldInfoStore(Path(tmp))
            store.save_book(_book(entries=[{"key": ["甲"], "content": "x"}]))
            settings_path = store.settings_path
            before = (
                settings_path.stat().st_mtime_ns,
                settings_path.stat().st_size,
                hashlib.sha256(settings_path.read_bytes()).hexdigest(),
            )
            plugin = object.__new__(self.module.Main)
            plugin.store = store
            plugin.logger = make_logger()
            plugin._match_test_busy = False
            self._call(plugin, {
                "text": "甲", "book_ids": ["b1"],
                "overrides": {"scan_depth": 9},
            })
            after = (
                settings_path.stat().st_mtime_ns,
                settings_path.stat().st_size,
                hashlib.sha256(settings_path.read_bytes()).hexdigest(),
            )
            self.assertEqual(before, after)
            self.assertNotEqual(store.get_settings()["scan_depth"], 9)

    # ---------------- disabled books ----------------

    def test_disabled_book_is_skipped_by_default(self):
        book = _book(entries=[{"key": ["甲"], "content": "x"}], enabled=False)
        books = [book]
        store = GuardedStore(books)
        snapshot = copy.deepcopy(book)
        plugin = self._plugin(store)
        result = self._call(plugin, {"text": "甲", "book_ids": ["b1"]})
        self.assertTrue(result["ok"])
        self.assertEqual(result["activated"], [])
        self.assertEqual(result["skipped_books"], [{"id": "b1", "name": "b1", "reason": "disabled"}])
        self.assertEqual(result["blocked"], [])
        self.assertEqual(book, snapshot)

    def test_forced_disabled_book_uses_shallow_shell_only(self):
        book = _book(entries=[{"key": ["甲"], "content": "命中"}], enabled=False)
        store = GuardedStore([book])
        cached = store.get_book_view("b1")
        plugin = self._plugin(store)
        result = self._call(plugin, {
            "text": "甲", "book_ids": ["b1"], "include_disabled_books": True,
        })
        self.assertEqual([item["uid"] for item in result["activated"]], ["0"])
        self.assertEqual(result["summary"]["forced_disabled_books"], ["b1"])
        # The cached object must keep its flag and identity.
        self.assertIs(store.get_book_view("b1"), cached)
        self.assertIs(cached["enabled"], False)
        self.assertIs(cached["entries"][0]["data"].get("disable"), None)

    def test_forced_disabled_book_keeps_entry_level_disable(self):
        book = _book(entries=[
            {"key": ["甲"], "content": "x", "disable": True},
            {"key": ["甲"], "content": "启用"},
        ], enabled=False)
        store = GuardedStore([book])
        plugin = self._plugin(store)
        result = self._call(plugin, {
            "text": "甲", "book_ids": ["b1"], "include_disabled_books": True,
        })
        self.assertEqual([item["uid"] for item in result["activated"]], ["1"])
        self.assertEqual(result["blocked"][0]["reason"], "disabled")


class MatchTestNoProviderRequestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_plugin_module()

    def test_snapshot_function_has_no_request_or_store_parameter(self):
        import inspect

        signature = inspect.signature(self.module.run_match_test_snapshot)
        names = set(signature.parameters)
        for banned in ("self", "request", "req", "store"):
            self.assertNotIn(banned, names)
        self.assertTrue(signature.parameters)
        for name in names:
            self.assertEqual(
                signature.parameters[name].kind,
                inspect.Parameter.KEYWORD_ONLY,
                f"{name} should be keyword-only",
            )

    def test_snapshot_runs_without_a_request_object(self):
        result = self.module.run_match_test_snapshot(
            books=[_book(entries=[{"key": ["甲"], "content": "x"}])],
            text="甲",
            settings=dict(DEFAULT_SETTINGS),
            rng=random.Random(5),
            book_formats={"b1": "st"},
            books_total=1,
            entries_total=1,
            skipped_books=[],
            forced_disabled_books=[],
            blocked_limit=50,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["simulated_block"]["lines"], 1)


if __name__ == "__main__":
    unittest.main()
