"""OPT-3（方案 3B）安全防线与等价性回归。

对应 `dev/docs/ADDENDUM_OPT3_OPT4_N1_N9_0.4.1.md` 与
`dev/docs/DESIGN_OPT3_3B_OPT4_4A_0.4.1.md` §4 的回归清单（第 1–6 项）。
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

from core.matcher import required_scan_depth
from core.parser import build_export, normalize_entry, parse_worldbook
from core.positions import entry_position
from core.runtime import apply_timed_effects
from core.storage import DamagedFileError, WorldInfoStore

from tests.match_test_support import load_plugin_module, make_logger as _make_logger

_module = load_plugin_module()


def _book_doc(entries, name="B"):
    return {"entries": entries, "name": name}


class _StoreCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "worldinfo"
        self.store = WorldInfoStore(self.root)

    def add_book(self, entries, name="B"):
        parsed = parse_worldbook(_book_doc(entries, name), f"{name}.json")
        return self.store.add_book(parsed)

    def prepared(self, book_id, state=None, message_count=1):
        view = self.store.get_book_view(book_id)
        return apply_timed_effects(
            [view],
            state or {"entries": {}},
            message_count,
            normalized_getter=self.store.get_normalized_book,
        )


class FrozenCachePhysicalTests(_StoreCase):
    """第 1 项：缓存内外全层物理只读。"""

    def test_cache_outer_layer_is_read_only(self):
        book = self.add_book({"0": {"uid": 0, "key": ["a"], "content": "x"}})
        cache = self.store.get_normalized_book(self.store.get_book_view(book["id"]))
        record = cache.records[0]
        self.assertIsInstance(record.data, MappingProxyType)
        with self.assertRaises(TypeError):
            record.data["disable"] = True

    def test_inner_containers_are_read_only(self):
        book = self.add_book({
            "0": {"uid": 0, "key": ["a"], "content": "x", "extensions": {"tag": "t"}}
        })
        record = self.store.get_normalized_book(
            self.store.get_book_view(book["id"])
        ).records[0]
        self.assertIsInstance(record.data["key"], tuple)
        with self.assertRaises(AttributeError):
            record.data["key"].append("polluted")
        self.assertIsInstance(record.data["extensions"], MappingProxyType)
        with self.assertRaises(TypeError):
            record.data["extensions"]["tag"] = "mutated"

    def test_rewritten_entries_get_private_writable_outer_dict(self):
        book = self.add_book({"0": {"uid": 0, "key": ["a"], "content": "x", "cooldown": 2}})
        first = self.prepared(book["id"], message_count=1)[0]["entries"][0]["_runtime_data"]
        second = self.prepared(book["id"], message_count=1)[0]["entries"][0]["_runtime_data"]
        self.assertIsInstance(first, dict)
        self.assertIsNot(first, second)
        first["disable"] = True
        self.assertFalse(second.get("disable", False))

    def test_untouched_entries_share_the_frozen_view(self):
        """不需要改写的条目零拷贝共享冻结视图（无法被误写）。"""
        book = self.add_book({"0": {"uid": 0, "key": ["a"], "content": "x"}})
        data = self.prepared(book["id"])[0]["entries"][0]["_runtime_data"]
        self.assertIsInstance(data, MappingProxyType)
        with self.assertRaises(TypeError):
            data["constant"] = True

    def test_disabled_entry_gets_writable_copy_and_clears_sticky_flag(self):
        book = self.add_book({
            "0": {"uid": 0, "key": ["a"], "content": "x", "disable": True,
                  "_worldinfo_sticky_forced": True},
        })
        data = self.prepared(book["id"])[0]["entries"][0]["_runtime_data"]
        self.assertIsInstance(data, dict)
        self.assertTrue(data["disable"])
        self.assertNotIn("_worldinfo_sticky_forced", data)


class FastPathEquivalenceTests(_StoreCase):
    """第 2 项：剥键一致、``{}`` 与 ``None`` 等价、与回退路径逐键相同。"""

    def test_runtime_item_does_not_carry_raw_data(self):
        book = self.add_book({"0": {"uid": 0, "key": ["a"], "content": "x"}})
        view = self.store.get_book_view(book["id"])
        fast = apply_timed_effects(
            [view], {"entries": {}}, 1,
            normalized_getter=self.store.get_normalized_book,
        )[0]["entries"][0]
        slow = apply_timed_effects([view], {"entries": {}}, 1)[0]["entries"][0]
        self.assertNotIn("data", fast)
        self.assertNotIn("data", slow)
        self.assertEqual(set(fast), set(slow))

    def test_empty_and_missing_state_are_equivalent(self):
        book = self.add_book({"0": {"uid": 0, "key": ["a"], "content": "x", "sticky": 3}})
        view = self.store.get_book_view(book["id"])
        empty = apply_timed_effects(
            [view], {}, 5, normalized_getter=self.store.get_normalized_book
        )[0]["entries"][0]["_runtime_data"]
        none = apply_timed_effects(
            [view], None, 5, normalized_getter=self.store.get_normalized_book
        )[0]["entries"][0]["_runtime_data"]
        self.assertEqual(dict(empty), dict(none))

    def test_fast_and_fallback_paths_match_on_random_data(self):
        rng = random.Random(20261122)
        entries = {}
        state_entries = {}
        for index in range(60):
            entries[str(index)] = {
                "uid": index,
                "key": [f"k{index}"],
                "content": f"body-{index}",
                "delay": rng.choice([0, 0, 1, 2, 5]),
                "sticky": rng.choice([0, 0, 1, 2, 4]),
                "cooldown": rng.choice([0, 0, 1, 3, 5]),
                "disable": rng.choice([False, False, False, True]),
            }
            if rng.random() < 0.7:
                state_entries[index] = {
                    "last_activated_message_count": rng.choice([-1, 0, 1, 2, 3, 5, 8])
                }
        book = self.add_book(entries)
        view = self.store.get_book_view(book["id"])
        state = {
            "entries": {
                f"{book['id']}:{index}": value for index, value in state_entries.items()
            }
        }
        for message_count in (0, 1, 2, 3, 4, 6, 10):
            with self.subTest(message_count=message_count):
                fast = apply_timed_effects(
                    [view], state, message_count,
                    normalized_getter=self.store.get_normalized_book,
                )[0]["entries"]
                slow = apply_timed_effects([view], state, message_count)[0]["entries"]
                self.assertEqual(len(fast), len(slow))
                for left, right in zip(fast, slow):
                    self.assertEqual(left["uid"], right["uid"])
                    for field in (
                        "disable", "constant", "probability", "_worldinfo_sticky_forced",
                    ):
                        self.assertEqual(
                            left["_runtime_data"].get(field),
                            right["_runtime_data"].get(field),
                            f"msg={message_count} uid={left['uid']} field={field}",
                        )


class FrozenCompatibilityTests(_StoreCase):
    """第 3 项：冻结后 V2 position / scanDepth / 标题仍正确。"""

    def test_v2_position_and_scan_depth_survive_freezing(self):
        parsed = parse_worldbook({
            "name": "v2",
            "entries": [{
                "id": 1,
                "keys": ["雪原"],
                "secondary_keys": ["共鸣"],
                "content": "雪原城背景",
                "enabled": True,
                "insertion_order": 100,
                "extensions": {"position": 4, "depth": 2, "scan_depth": 6},
            }],
        }, "v2.json")
        book = self.store.add_book(parsed)
        prepared = self.prepared(book["id"])
        runtime = prepared[0]["entries"][0]["_runtime_data"]
        self.assertEqual(entry_position(runtime), 4)
        self.assertEqual(required_scan_depth(prepared, 3), 6)

    def test_entry_label_accepts_frozen_key_sequence(self):
        book = self.add_book({"0": {"uid": 0, "key": ["首位关键词"], "content": "x"}})
        runtime = self.prepared(book["id"])[0]["entries"][0]["_runtime_data"]
        self.assertEqual(_module._entry_label(runtime), "首位关键词")


class EditWritePathTests(_StoreCase):
    """第 4 项：缓存预热后，编辑 / 落盘 / 导出完全不受影响。"""

    def test_edit_save_and_export_after_cache_warmup(self):
        book = self.add_book({
            "0": {"uid": 0, "key": ["a"], "content": "旧内容", "extensions": {"tag": "t"}}
        })
        book_id = book["id"]
        # 1) 预热规范化缓存
        self.prepared(book_id)

        # 2) 走真实编辑路径：get_book() 深拷贝 → 改 → save_book()
        editable = self.store.get_book(book_id)
        editable["entries"][0]["data"]["content"] = "编辑后的最新内容"
        self.store.save_book(editable, owned=True)

        # 3) 导出必须正常，且不含任何运行时字段或冻结类型
        exported = build_export(self.store.get_book_view(book_id))
        text = json.dumps(exported, ensure_ascii=False)
        self.assertIn("编辑后的最新内容", text)
        self.assertNotIn("_runtime_data", text)

        # 4) 下一轮 Hook 必须立刻看到新内容
        runtime = self.prepared(book_id)[0]["entries"][0]["_runtime_data"]
        self.assertEqual(runtime["content"], "编辑后的最新内容")


class CacheInvalidationTests(_StoreCase):
    """第 5 项：外部改写 / 删除 / 写坏文件都会让规范化缓存失效。"""

    def _book_path(self, book_id):
        return self.store.books_dir / f"{book_id}.json"

    def test_external_same_length_edit_invalidates_cache(self):
        book = self.add_book({"0": {"uid": 0, "key": ["a"], "content": "1111"}})
        book_id = book["id"]
        self.assertEqual(
            self.prepared(book_id)[0]["entries"][0]["_runtime_data"]["content"], "1111"
        )

        path = self._book_path(book_id)
        path.write_text(
            path.read_text(encoding="utf-8").replace("1111", "2222"), encoding="utf-8"
        )
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

        self.assertEqual(
            self.prepared(book_id)[0]["entries"][0]["_runtime_data"]["content"], "2222"
        )

    def test_external_delete_drops_cached_records(self):
        book = self.add_book({"0": {"uid": 0, "key": ["a"], "content": "x"}})
        book_id = book["id"]
        self.prepared(book_id)
        self.assertIn(book_id, self.store._normalized_cache)

        self._book_path(book_id).unlink()
        self.assertIsNone(self.store.get_book_view(book_id))
        self.assertNotIn(book_id, self.store._normalized_cache)

    def test_corrupted_book_drops_cached_records(self):
        book = self.add_book({"0": {"uid": 0, "key": ["a"], "content": "x"}})
        book_id = book["id"]
        self.prepared(book_id)
        self._book_path(book_id).write_text("{not json", encoding="utf-8")

        self.assertIsNone(self.store.get_book_view(book_id))
        self.assertNotIn(book_id, self.store._normalized_cache)

    def test_save_book_clears_normalized_cache_entry(self):
        book = self.add_book({"0": {"uid": 0, "key": ["a"], "content": "x"}})
        book_id = book["id"]
        self.prepared(book_id)
        self.assertIn(book_id, self.store._normalized_cache)

        editable = self.store.get_book(book_id)
        editable["name"] = "改名"
        self.store.save_book(editable, owned=True)
        self.assertNotIn(book_id, self.store._normalized_cache)


class NormalizedEntryFrozenTests(unittest.TestCase):
    """``normalize_entry_frozen`` 本身的行为契约。"""

    def test_source_document_is_not_frozen_or_mutated(self):
        source = {"keys": ["a"], "content": "x", "extensions": {"tag": "t"}}
        from core.parser import normalize_entry_frozen

        frozen = normalize_entry_frozen(source)
        self.assertIsInstance(frozen, MappingProxyType)
        # 源数据保持普通 dict / list，可继续参与 deepcopy 与 json.dump
        self.assertIsInstance(source["keys"], list)
        self.assertIsInstance(source["extensions"], dict)
        json.dumps(source, ensure_ascii=False)

    def test_plain_normalize_entry_still_returns_mutable_dict(self):
        result = normalize_entry({"keys": ["a"]})
        self.assertIsInstance(result, dict)
        self.assertIsInstance(result["key"], list)


# ---------------------------------------------------------------------------
# OPT-4（方案 4A）
# ---------------------------------------------------------------------------


class SessionTimedOnlyTests(_StoreCase):
    """第 7 项：只有 sticky / cooldown 条目才产生 session 写盘。"""

    def _plugin(self, book_id, umo="qq:GroupMessage:123"):
        plugin = object.__new__(_module.Main)
        plugin.store = self.store
        plugin.logger = _make_logger()
        plugin.config = None
        event = SimpleNamespace(
            unified_msg_origin=umo,
            message_obj=SimpleNamespace(
                type="GroupMessage", group_id="123", platform_name="qq"
            ),
            get_group_id=lambda: "123",
            get_sender_id=lambda: "456",
            get_sender_name=lambda: "成员",
            get_platform_name=lambda: "qq",
        )
        req = SimpleNamespace(
            system_prompt="s", contexts=[], prompt="trigger", extra_user_content_parts=[]
        )
        return plugin, event, req

    def _session_files(self):
        return list(self.store.sessions_dir.glob("*.json"))

    def test_plain_entries_produce_no_session_write(self):
        """完全无定时字段的书库必须保持 0 写盘（OPT-4 的核心收益）。"""
        entries = {
            "0": {"uid": 0, "key": ["trigger"], "content": "no-timer"},
            "1": {"uid": 1, "key": ["trigger"], "content": "also-no-timer"},
        }
        book = self.add_book(entries)
        plugin, event, req = self._plugin(book["id"])
        asyncio.run(plugin.inject_world_info(event, req))
        self.assertTrue(req.extra_user_content_parts)
        self.assertEqual(self._session_files(), [])

    def test_delay_only_entries_write_monotonic_clock(self):
        """纯 ``delay`` 书现在会写盘 —— BUG-10 的单调时钟要求。

        ``delay`` 靠 ``clock < delay`` 单向比较解锁，时钟不持久就会被截断
        回绕重新锁住（BUG-10）。代价是每轮一份 ~100 字节紧凑 JSON，已评估为
        可接受；收益是 ``max_turns`` 较小或触发 ``llm_compress`` 时 delay 仍能
        正常解锁。这条断言同时锁住「写的是时钟而不是 last_activated」。
        """
        entries = {
            "0": {"uid": 0, "key": ["trigger"], "content": "delay-only", "delay": 1},
        }
        book = self.add_book(entries)
        plugin, event, req = self._plugin(book["id"])
        asyncio.run(plugin.inject_world_info(event, req))
        self.assertTrue(req.extra_user_content_parts)

        files = self._session_files()
        self.assertEqual(len(files), 1)
        payload = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertIn("message_clock", payload)
        self.assertIn("last_visible_count", payload)
        # delay 不依赖 last_activated_message_count，不该凭空写它。
        self.assertNotIn(f"{book['id']}:0", payload.get("entries", {}))

    def test_adding_sticky_later_takes_effect_immediately(self):
        book = self.add_book({"0": {"uid": 0, "key": ["trigger"], "content": "lore"}})
        plugin, event, req = self._plugin(book["id"])
        asyncio.run(plugin.inject_world_info(event, req))
        self.assertEqual(self._session_files(), [])

        # 通过真实编辑接口给条目加上 sticky
        editable = self.store.get_book(book["id"])
        editable["entries"][0]["data"]["sticky"] = 2
        self.store.save_book(editable, owned=True)

        plugin, event, req = self._plugin(book["id"])
        asyncio.run(plugin.inject_world_info(event, req))
        files = self._session_files()
        self.assertEqual(len(files), 1)
        payload = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertIn(f"{book['id']}:0", payload.get("entries", {}))

        # 压缩写入：无缩进、无换行分隔
        raw = files[0].read_text(encoding="utf-8")
        self.assertNotIn("\n  ", raw)

        # 后续 sticky 窗口内必须强制常驻注入
        for _ in range(2):
            plugin, event, req = self._plugin(book["id"])
            asyncio.run(plugin.inject_world_info(event, req))
            self.assertIn("lore", req.extra_user_content_parts[0].text)


class SessionPruneTests(_StoreCase):
    """第 8 项：Q1-b 活跃窗口保护裁剪（含 N9 跨书取舍）。"""

    def test_prune_keeps_active_window_and_evicts_stale(self):
        entries = {
            str(index): {"uid": index, "key": [f"k{index}"], "content": "x", "sticky": 3}
            for index in range(5)
        }
        book = self.add_book(entries)
        book_id = book["id"]
        state = {"entries": {}}
        # 5 条仍处于活跃窗口内（message_count=10, last=9 -> elapsed=1 <= 3）
        for index in range(5):
            state["entries"][f"{book_id}:{index}"] = {"last_activated_message_count": 9}
        # 1,045 条早已过期、且对应条目在本轮 prepared 里根本不存在
        for index in range(1045):
            state["entries"][f"gone{index}:0"] = {"last_activated_message_count": 0}

        prepared = apply_timed_effects(
            [self.store.get_book_view(book_id)],
            state,
            10,
            normalized_getter=self.store.get_normalized_book,
        )

        self.assertEqual(len(state["entries"]), 1050)
        _module._prune_session_entries(
            state["entries"],
            prepared_books=prepared,
            pending_keys=set(),
            message_count=10,
        )
        self.assertEqual(len(state["entries"]), _module.MAX_SESSION_ENTRIES)
        for index in range(5):
            self.assertIn(f"{book_id}:{index}", state["entries"])

    def test_prune_never_evicts_active_entries_even_if_over_limit(self):
        entries = {
            str(index): {"uid": index, "key": [f"k{index}"], "content": "x", "sticky": 50}
            for index in range(3)
        }
        book = self.add_book(entries)
        state = {"entries": {}}
        for index in range(3):
            state["entries"][f"{book['id']}:{index}"] = {"last_activated_message_count": 9}
        for index in range(1010):
            state["entries"][f"gone{index}:0"] = {"last_activated_message_count": 0}
        prepared = apply_timed_effects(
            [self.store.get_book_view(book["id"])],
            state,
            10,
            normalized_getter=self.store.get_normalized_book,
        )
        _module._prune_session_entries(
            state["entries"],
            prepared_books=prepared,
            pending_keys=set(),
            message_count=10,
        )
        for index in range(3):
            self.assertIn(f"{book['id']}:{index}", state["entries"])

    def test_prune_evicts_records_of_books_not_in_this_round(self):
        """N9：未参选书籍的旧记录不保护，超限时优先淘汰。"""
        active = self.add_book(
            {"0": {"uid": 0, "key": ["a"], "content": "x", "sticky": 5}}, name="active"
        )
        other = self.add_book(
            {"0": {"uid": 0, "key": ["b"], "content": "y", "sticky": 5}}, name="other"
        )
        state = {"entries": {}}
        state["entries"][f"{active['id']}:0"] = {"last_activated_message_count": 9}
        for index in range(1049):
            state["entries"][f"{other['id']}:{index}"] = {
                "last_activated_message_count": 1
            }
        prepared = apply_timed_effects(
            [self.store.get_book_view(active["id"])],
            state,
            10,
            normalized_getter=self.store.get_normalized_book,
        )
        _module._prune_session_entries(
            state["entries"],
            prepared_books=prepared,
            pending_keys=set(),
            message_count=10,
        )
        self.assertEqual(len(state["entries"]), _module.MAX_SESSION_ENTRIES)
        self.assertIn(f"{active['id']}:0", state["entries"])

    def test_prune_is_noop_below_limit(self):
        state = {"entries": {"a:1": {"last_activated_message_count": 1}}}
        _module._prune_session_entries(
            state["entries"], prepared_books=[], pending_keys=set(), message_count=1
        )
        self.assertEqual(list(state["entries"]), ["a:1"])


class SessionEntryFilterTests(unittest.TestCase):
    """``_entry_needs_session_state`` 的判定口径。"""

    def test_only_sticky_or_cooldown_need_state(self):
        needs = _module._entry_needs_session_state
        self.assertFalse(needs({"delay": 5}))
        self.assertFalse(needs({"constant": True}))
        self.assertFalse(needs({}))
        self.assertTrue(needs({"sticky": 1}))
        self.assertTrue(needs({"cooldown": 1}))
        self.assertTrue(needs({"sticky": "2"}))
        self.assertFalse(needs({"sticky": "abc"}))
        self.assertFalse(needs(None))
        self.assertFalse(needs("not-a-mapping"))


class TargetsCacheTests(_StoreCase):
    """第 9 项：targets.json stat 缓存、返回值契约与损坏保护。"""

    def test_register_and_unregister_keep_returning_none(self):
        self.assertIsNone(
            self.store.register_target({"umo": "qq:GroupMessage:1001"})
        )
        self.assertIsNone(
            self.store.register_target(
                {"umo": "qq:FriendMessage:2002", "source": "manual"}
            )
        )
        self.assertIs(
            self.store.unregister_target("qq:GroupMessage:1001"), True
        )
        self.assertIs(
            self.store.unregister_target("qq:GroupMessage:1001"), False
        )

    def test_manual_add_survives_cache_hit(self):
        self.store.register_target(
            {"umo": "qq:GroupMessage:1001", "kind": "group", "display_name": "一群"}
        )
        self.assertEqual(len(self.store.list_targets()), 1)
        # 缓存已预热；manual 添加必须仍然落盘
        self.store.register_target(
            {"umo": "qq:FriendMessage:2002", "display_name": "私聊", "source": "manual"}
        )
        self.assertEqual(
            {item["umo"] for item in self.store.list_targets()},
            {"qq:GroupMessage:1001", "qq:FriendMessage:2002"},
        )
        self.assertEqual(
            [item["umo"] for item in self.store.list_targets(kind="private")],
            ["qq:FriendMessage:2002"],
        )

    def test_cache_hit_avoids_reading_disk(self):
        self.store.register_target({"umo": "qq:GroupMessage:1001"})
        self.store.list_targets()
        calls = {"n": 0}
        original = self.store._read_targets_from_disk_locked

        def counting(*args, **kwargs):
            calls["n"] += 1
            return original(*args, **kwargs)

        self.store._read_targets_from_disk_locked = counting
        for _ in range(5):
            self.store.list_targets()
        self.assertEqual(calls["n"], 0)

    def test_corrupted_targets_bypasses_cache_and_is_not_overwritten(self):
        self.store.register_target({"umo": "qq:GroupMessage:1001", "display_name": "一群"})
        self.assertEqual(len(self.store.list_targets()), 1)

        bad = "{corrupted json"
        self.store.targets_path.write_text(bad, encoding="utf-8")
        stat = self.store.targets_path.stat()
        os.utime(
            self.store.targets_path,
            ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000),
        )

        with self.assertRaises(DamagedFileError):
            self.store.register_target({"umo": "qq:GroupMessage:1001"})
        self.assertEqual(self.store.targets_path.read_text(encoding="utf-8"), bad)

    def test_read_only_call_returns_empty_instead_of_raising(self):
        bad = "[]"
        self.store.targets_path.write_text(bad, encoding="utf-8")
        self.assertEqual(self.store.list_targets(), [])
        self.assertEqual(self.store.targets_path.read_text(encoding="utf-8"), bad)

    def test_manual_repair_self_heals_and_refills_cache(self):
        self.store.register_target({"umo": "qq:GroupMessage:1001", "display_name": "一群"})
        self.store.targets_path.write_text("{broken", encoding="utf-8")
        self.assertEqual(self.store.list_targets(), [])

        # 用户手工修好：下一次读取必须恢复并回填缓存
        self.store.targets_path.write_text("{}", encoding="utf-8")
        self.assertEqual(self.store.list_targets(), [])
        self.store.register_target({"umo": "qq:FriendMessage:2"})
        self.assertEqual(len(self.store.list_targets()), 1)


class TargetSourcePersistenceTests(_StoreCase):
    """锁定 register_target() 的 source='manual' 持久化与防覆盖契约（ISSUE-1 & ADJ-1）。"""

    def test_manual_add_on_recently_observed_target_persists_source(self):
        """ISSUE-1：300 秒冷却期内同元数据手工添加已观察 UMO，source='manual' 必须落盘。

        修复前这一支是**不可达死代码**（早退 return 在前），所以这里既验证
        「冷却期内不再被吞掉」，也验证「磁盘真的写下去了」。
        """
        store = self.store
        base = {
            "umo": "qq:GroupMessage:2099",
            "display_name": "已观察群",
            "kind": "group",
            "platform_id": "qq",
            "session_id": "2099",
        }
        store.register_target(dict(base))
        self.assertIsNone(store.list_targets()[0].get("source"))

        # 冷却期内以完全相同元数据追加 source='manual'
        store.register_target({**base, "source": "manual"})

        self.assertEqual(store.list_targets()[0].get("source"), "manual")
        # 冷读磁盘确认并非只改了内存缓存
        fresh = WorldInfoStore(Path(self._tmp.name) / "worldinfo")
        self.assertEqual(fresh.list_targets()[0].get("source"), "manual")

    def test_hook_registration_does_not_drop_manual_source(self):
        """ADJ-1：用户手工添加会话后，Hook 后续自动登记不能抹掉 source='manual'。"""
        store = self.store
        store.register_target(
            {
                "umo": "qq:GroupMessage:2099",
                "display_name": "qq:GroupMessage:2099",
                "kind": "group",
                "source": "manual",
            }
        )
        # 模拟真实 Hook 登记（不带 source，且带入了真实的群名与平台信息）
        store.register_target(
            {
                "umo": "qq:GroupMessage:2099",
                "display_name": "群聊 2099",
                "kind": "group",
                "platform_id": "qq",
                "session_id": "2099",
            }
        )
        current = store.list_targets()[0]
        self.assertEqual(current.get("source"), "manual")
        self.assertEqual(current.get("display_name"), "群聊 2099")
        self.assertEqual(current.get("platform_id"), "qq")

        # 冷读磁盘同样保留 source='manual'
        fresh = WorldInfoStore(Path(self._tmp.name) / "worldinfo")
        self.assertEqual(fresh.list_targets()[0].get("source"), "manual")

    def test_hook_registration_with_group_id_keeps_manual_source(self):
        """ADJ-1（真实路径）：Hook 一定带 group_id，此时既有保护逻辑会沿用旧名，
        但 source='manual' 必须同样保住。"""
        store = self.store
        store.register_target(
            {
                "umo": "qq:GroupMessage:2099",
                "display_name": "手工群名",
                "kind": "group",
                "source": "manual",
            }
        )
        store.register_target(
            {
                "umo": "qq:GroupMessage:2099",
                "display_name": "群聊 2099",
                "kind": "group",
                "group_id": "2099",
                "platform_id": "qq",
                "session_id": "2099",
            }
        )
        record = store.list_targets()[0]
        self.assertEqual(record.get("source"), "manual")
        # 群名缺失时的描述性名称保护（既有行为，不能被本轮改动破坏）
        self.assertEqual(record.get("display_name"), "手工群名")
        self.assertEqual(record.get("group_id"), "2099")

    def test_explicit_empty_source_does_not_clear_manual_tag(self):
        """防御边界：显式传入 source=None 或 '' 时也不得清除既有 manual 标记。"""
        store = self.store
        store.register_target(
            {
                "umo": "qq:GroupMessage:2100",
                "display_name": "手工群",
                "kind": "group",
                "source": "manual",
            }
        )
        store.register_target(
            {
                "umo": "qq:GroupMessage:2100",
                "display_name": "更新后的群名",
                "kind": "group",
                "source": None,
            }
        )
        self.assertEqual(store.list_targets()[0].get("source"), "manual")
        self.assertEqual(store.list_targets()[0].get("display_name"), "更新后的群名")


class SessionClearCompactFormatTests(_StoreCase):
    """锁定 clear_entries_state / clear_book_state 回写保持紧凑 JSON 格式（MINOR-1）。"""

    def test_clear_entry_and_book_state_keep_compact_json(self):
        store = self.store
        umo = "qq:GroupMessage:3001"
        store.save_session_state(
            umo,
            {
                "entries": {
                    "bookA:1": {"last_activated_message_count": 5},
                    "bookA:2": {"last_activated_message_count": 6},
                    "bookB:1": {"last_activated_message_count": 7},
                }
            },
        )
        session_files = list((Path(self._tmp.name) / "worldinfo" / "sessions").glob("*.json"))
        self.assertEqual(len(session_files), 1)
        session_path = session_files[0]
        # 紧凑格式：正文只有一行（`_write_json` 仍会在末尾追一个换行）
        self.assertEqual(len(session_path.read_text(encoding="utf-8").strip().splitlines()), 1)

        # 1) clear_entries_state 清理单条后仍应为紧凑单行 JSON
        cleared = store.clear_entries_state("bookA", ["1"])
        self.assertEqual(cleared, 1)
        self.assertEqual(len(session_path.read_text(encoding="utf-8").strip().splitlines()), 1)

        # 2) clear_book_state 清理整本书后仍应为紧凑单行 JSON
        store.clear_book_state("bookA")
        raw_after_book = session_path.read_text(encoding="utf-8")
        self.assertEqual(len(raw_after_book.strip().splitlines()), 1)
        self.assertNotIn("bookA:", raw_after_book)
        self.assertIn("bookB:1", raw_after_book)


if __name__ == "__main__":
    unittest.main()