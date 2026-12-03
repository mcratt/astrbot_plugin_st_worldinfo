"""BUG-10 修复回归：会话级虚拟单调消息时钟。

设计依据：`dev/docs/archive/design_bug10_monotonic_message_clock-v2.md`
复现依据：`dev/docs/archive/BUG10-REPRO-2026-11-22.md`

背景一句话：`count_visible_messages(req)` 读的是 `len(req.contexts) + 1`，而
AstrBot 会把截断 / 压缩后的短历史写回数据库，所以这个值**不单调**。
直接拿它算 `elapsed` 会让 Sticky 永不过期或立刻失效、Cooldown 死锁、Delay
永远解不了锁。`advance_message_clock()` 用会话级累加时钟替代它。
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.parser import parse_worldbook
from core.runtime import advance_message_clock, apply_timed_effects
from core.storage import WorldInfoStore

from tests.match_test_support import load_plugin_module, make_logger

_module = load_plugin_module()


# ---------------------------------------------------------------------------
# 纯函数：时钟推进规则
# ---------------------------------------------------------------------------


class AdvanceClockTests(unittest.TestCase):
    """`advance_message_clock()` 的状态转移表。"""

    def test_first_run_initialises_from_visible(self):
        clock, reset = advance_message_clock({}, 5)
        self.assertEqual(clock, 5)
        self.assertFalse(reset)
        # 重复初始化（没有 prev_visible）也只会返回 visible，不会累加。
        self.assertEqual(advance_message_clock({}, 5)[0], 5)

    def test_normal_growth_is_one_to_one(self):
        """未截断时必须与「消息条数」完全 1:1，语义不许漂移。"""
        state = {"message_clock": 1, "last_visible_count": 1}
        clock, reset = advance_message_clock(state, 3)
        self.assertEqual(clock, 3)
        self.assertFalse(reset)
        state = {"message_clock": 3, "last_visible_count": 3}
        self.assertEqual(advance_message_clock(state, 7)[0], 7)

    def test_wrap_advances_by_step(self):
        state = {"message_clock": 11, "last_visible_count": 11}
        clock, reset = advance_message_clock(state, 3)
        self.assertEqual(clock, 13)
        self.assertFalse(reset)

    def test_flat_visible_also_advances(self):
        """条数持平（llm_compress 稳定在摘要 + 少量近期）同样要推进。"""
        state = {"message_clock": 9, "last_visible_count": 9}
        self.assertEqual(advance_message_clock(state, 9)[0], 11)

    def test_reset_detected_and_clock_restarts(self):
        state = {"message_clock": 41, "last_visible_count": 41}
        clock, reset = advance_message_clock(state, 1)
        self.assertTrue(reset)
        self.assertEqual(clock, 1)

    def test_max_turns_zero_is_not_a_reset(self):
        """`enforce_max_turns=0` 时 visible 恒为 1，不能误判成 /reset。"""
        state = {"message_clock": 1, "last_visible_count": 1}
        for expected in (3, 5, 7, 9):
            state = {"message_clock": expected - 2, "last_visible_count": 1}
            clock, reset = advance_message_clock(state, 1)
            self.assertFalse(reset)
            self.assertEqual(clock, expected)

    def test_dirty_visible_is_tolerated(self):
        """脏值不能抛异常；归一后为 0 会被当成「历史清空」，属可接受降级。"""
        for value in (None, "bad", [], {}, True, float("inf")):
            with self.subTest(visible=value):
                clock, reset = advance_message_clock(
                    {"message_clock": 5, "last_visible_count": 5}, value
                )
                self.assertIsInstance(clock, int)
                self.assertTrue(reset)
        self.assertEqual(advance_message_clock(None, 3), (3, False))

    def test_legacy_file_resumes_above_max_last(self):
        """0.4.1 旧文件只有 last_activated，升级后首轮不许出现负 elapsed。"""
        state = {"entries": {"b1:1": {"last_activated_message_count": 10}}}
        clock, reset = advance_message_clock(state, 3)
        self.assertEqual(clock, 12)
        self.assertFalse(reset)

    def test_legacy_file_without_truncation_uses_visible(self):
        state = {"entries": {"b1:1": {"last_activated_message_count": 2}}}
        self.assertEqual(advance_message_clock(state, 9)[0], 9)

    def test_legacy_alpha_key_still_read(self):
        """更早的 alpha 用 ``last_activated`` 命名。"""
        state = {"entries": {"b1:1": {"last_activated": 20}}}
        self.assertEqual(advance_message_clock(state, 5)[0], 22)

    def test_strictly_monotonic_under_repeated_truncation(self):
        """核心不变量：时钟逐轮严格递增，绝不倒退、绝不冻结。

        序列来自复现报告：增长到 11 条后被裁到 3 条，再增长、再裁。
        若有人重新引入「窗口过期就停写」的节流，这条会直接变红。
        """
        sequence = [1, 3, 5, 7, 9, 11, 3, 5, 7, 9, 11, 13, 5, 7, 9, 11, 13, 15, 17, 19]
        state: dict = {}
        previous = None
        for visible in sequence:
            clock, reset = advance_message_clock(state, visible)
            self.assertFalse(reset, visible)
            if previous is not None:
                self.assertGreater(clock, previous, f"visible={visible} clock={clock}")
            previous = clock
            state = {"message_clock": clock, "last_visible_count": visible}
        self.assertEqual(clock, 39)

    def test_matches_untouched_conversation(self):
        """有截断与无截断两条轨迹必须逐轮一致（复现报告 §4 的对照组）。"""
        truncated = [1, 3, 5, 3, 5, 3]
        untouched = [1, 3, 5, 7, 9, 11]
        for sequence in (truncated, untouched):
            state: dict = {}
            clocks = []
            for visible in sequence:
                clock, _ = advance_message_clock(state, visible)
                clocks.append(clock)
                state = {"message_clock": clock, "last_visible_count": visible}
            self.assertEqual(clocks, [1, 3, 5, 7, 9, 11], sequence)


# ---------------------------------------------------------------------------
# F-9：`last_context_count` 让「压缩摘要 + 纯图片轮」之后的 `/reset` 能被识别
# ---------------------------------------------------------------------------


class ResetDetectionTests(unittest.TestCase):
    """`prev_visible > 1` 这道护栏会漏判，`last_context_count` 补上。

    触发需要四个条件同时成立：① 会话已进行多轮；② `llm_compress` 把历史压到
    只剩 1 条摘要；③ 这一轮用户发纯图片 / 语音（`prompt == ""`，`visible == 1`）；
    ④ 下一轮立刻 `/reset`。此时 `prev_visible == 1`，旧判据 `1 > 1` 为假。

    后果按伤害可分两档（实测，`last_activated = 21`、旧时钟 23 被新对话接管）：
      * `delay=20` 的条目**开局立刻解锁**（不可逆）；
      * `sticky` / `cooldown` 只是晚 2 轮自然过期（可恢复）。
    """

    def test_reset_detected_after_single_summary_plus_image_turn(self):
        """F-9 本体：压缩到 1 条摘要 + 纯图片轮后 `/reset` 必须触发复位。

        这是**唯一能证明修复生效**的判据：改前红、改后绿。
        """
        state = {
            "message_clock": 21,
            "last_visible_count": 4,
            "last_context_count": 3,
            "entries": {"b1:1": {"last_activated_message_count": 21}},
        }
        # 压缩到 1 条摘要 + 本轮纯图片 → visible 掉到 1，但 context 仍有 1 条。
        clock1, reset1 = advance_message_clock(state, 1, context_count=1)
        self.assertFalse(reset1, "压缩/发图本身不是 /reset")
        self.assertEqual(clock1, 23)
        state["message_clock"] = clock1
        state["last_visible_count"] = 1
        state["last_context_count"] = 1

        # 下一轮 /reset：context 归 0。旧判据看 prev_visible=1 → `1 > 1` 为假。
        clock2, reset2 = advance_message_clock(state, 1, context_count=0)
        self.assertTrue(reset2, "上一轮有 1 条 context，本轮归 0，就是真 /reset")
        self.assertEqual(clock2, 1, "时钟必须归位，不能接着 23 往前跑")

    def test_max_turns_zero_mode_is_distinguishable_from_real_reset(self):
        """关键差异判据：同样 `context_count=0` + `visible=1`，结论必须不同。

        上一轮 `last_context_count == 0`（`max_turns=0` 无历史模式）→ 不是 /reset；
        上一轮 `last_context_count == 1`（压缩摘要）→ 是 /reset。
        这是新旧两套逻辑**结论相反**的唯一场景，也是「不能用 `prev_clock > 1`
        代替」的原因：那样会让无历史模式从第 2 轮起每轮都误判成 `/reset`。
        """
        no_history = {
            "message_clock": 3,
            "last_visible_count": 1,
            "last_context_count": 0,
        }
        clock_a, reset_a = advance_message_clock(no_history, 1, context_count=0)
        self.assertFalse(reset_a, "max_turns=0 第 2 轮不是 /reset")
        self.assertEqual(clock_a, 5)

        had_history = {
            "message_clock": 3,
            "last_visible_count": 1,
            "last_context_count": 1,
        }
        clock_b, reset_b = advance_message_clock(had_history, 1, context_count=0)
        self.assertTrue(reset_b, "同样参数，但上一轮有历史 → 是 /reset")
        self.assertEqual(clock_b, 1)

    def test_max_turns_zero_mode_never_falsely_resets(self):
        """`max_turns=0` 连续多轮必须严格递增、全程不判复位。"""
        state: dict = {}
        for expected in (1, 3, 5, 7, 9):
            clock, was_reset = advance_message_clock(state, 1, context_count=0)
            self.assertFalse(was_reset, f"expected={expected}")
            self.assertEqual(clock, expected)
            state = {
                "message_clock": clock,
                "last_visible_count": 1,
                "last_context_count": 0,
            }

    def test_legacy_session_without_last_context_count_keeps_compat(self):
        """老 session 文件没有新键 → 退回 `prev_visible > 1`，行为与 0.4.4 一致。"""
        legacy = {"message_clock": 11, "last_visible_count": 4, "entries": {}}
        clock, was_reset = advance_message_clock(legacy, 1, context_count=0)
        self.assertTrue(was_reset)
        self.assertEqual(clock, 1)

        # 反向：老文件 + prev_visible=1 仍然漏判（这是升级前的已知边界，不回归）。
        legacy_flat = {"message_clock": 11, "last_visible_count": 1, "entries": {}}
        clock_flat, reset_flat = advance_message_clock(legacy_flat, 1, context_count=0)
        self.assertFalse(reset_flat, "没有新键时不得凭空改变旧行为")
        self.assertEqual(clock_flat, 13)

    def test_corrupt_last_context_count_falls_back_safely(self):
        """脏值 / NaN / 负值 / 显式 None 都退回旧判据，且绝不抛异常。"""
        for bad in ("oops", float("nan"), float("inf"), -5, []):
            with self.subTest(bad=bad):
                state = {
                    "message_clock": 11,
                    "last_visible_count": 4,
                    "last_context_count": bad,
                    "entries": {},
                }
                clock, was_reset = advance_message_clock(state, 1, context_count=0)
                self.assertTrue(was_reset)
                self.assertEqual(clock, 1)

    def test_delay_entry_no_longer_unlocks_immediately_after_compressed_reset(self):
        """端到端语义：`delay=20` 的条目不能在新对话第 1 轮就解锁。"""
        state = {
            "message_clock": 21,
            "last_visible_count": 1,
            "last_context_count": 1,
        }
        clock, reset = advance_message_clock(state, 1, context_count=0)
        self.assertTrue(reset)
        self.assertEqual(clock, 1)
        # delay 的判据是 `message_count >= delay`：修好后 clock=1 < 20，条目保持锁定；
        # 漏判时 clock=23 >= 20，开局即解锁。
        self.assertLess(clock, 20)


# ---------------------------------------------------------------------------
# 时钟 + apply_timed_effects 的组合效果
# ---------------------------------------------------------------------------


def _book(entries, book_id="b1"):
    return {
        "id": book_id,
        "name": book_id,
        "enabled": True,
        "format": "st_entries_object",
        "scope": {"mode": "global", "target_umos": []},
        "entries": [
            {"uid": str(index), "data": {"uid": index, **data}}
            for index, data in enumerate(entries)
        ],
    }


class TimedEffectRegressionTests(unittest.TestCase):
    """把 BUG-10 的两个症状逐条钉死。"""

    def _run(self, visible_seq, entry, activate_at, state=None):
        """逐轮推进时钟，返回每轮的 ``(turn, clock, forced, disabled)``。

        ``forced`` 是 sticky 强制常驻（``_worldinfo_sticky_forced``）；
        ``disabled`` 是 cooldown / delay 的压制。需分别断言，不能混用。
        """
        state = state if state is not None else {"entries": {}}
        rows = []
        for turn, visible in enumerate(visible_seq, 1):
            clock, reset = advance_message_clock(state, visible)
            if reset:
                state["entries"].clear()
            out = apply_timed_effects([_book([entry])], state, clock)
            data = out[0]["entries"][0]["_runtime_data"]
            forced = bool(data.get("_worldinfo_sticky_forced"))
            disabled = bool(data.get("disable"))
            if turn in activate_at:
                state["entries"]["b1:0"] = {
                    "last_activated_message_count": clock
                }
                forced = False  # 刚激活的那一轮不算「续命」
            rows.append((turn, clock, forced, disabled))
            state["message_clock"] = clock
            state["last_visible_count"] = visible
        return rows

    def test_sticky_expires_even_when_visible_wraps(self):
        """症状 ①：`visible` 在 3/5 锯齿时 sticky 仍必须到期。"""
        entry = {"key": ["k"], "content": "x", "sticky": 5, "constant": False, "disable": False}
        rows = self._run([1, 3, 5, 3, 5, 3, 5], entry, activate_at={1})
        # clock: 1,3,5,7,9,11,13 → elapsed 0,2,4,6,8,10,12
        self.assertEqual([c for _, c, _, _ in rows], [1, 3, 5, 7, 9, 11, 13])
        forced_turns = [t for t, _, forced, _ in rows if forced]
        self.assertEqual(forced_turns, [2, 3])  # elapsed 2 / 4 仍在 <=5 窗口
        # 第 4 轮 elapsed=6 > 5，必须过期
        self.assertFalse(dict((t, f) for t, _, f, _ in rows)[4])

    def test_no_negative_elapsed_after_wrap(self):
        """症状 ②：回绕后 elapsed 仍为正，sticky / cooldown 不会错乱。"""
        entry = {"key": ["k"], "content": "x", "sticky": 2, "constant": False, "disable": False}
        rows = self._run([1, 3, 5, 3, 5, 3], entry, activate_at={1, 3})
        # clock: 1,3,5,7,9,11 —— 修复前第 4 轮会算出 elapsed = 3-5 = -2
        self.assertEqual([c for _, c, _, _ in rows], [1, 3, 5, 7, 9, 11])
        # 第 3 轮重激活（clock=5）后，第 4 轮 elapsed=2 仍续命，第 5 轮 elapsed=4 过期。
        self.assertTrue(dict((t, f) for t, _, f, _ in rows)[4])
        self.assertFalse(dict((t, f) for t, _, f, _ in rows)[5])

    def test_delay_unlocks_despite_frozen_visible(self):
        """delay 在 visible 冻结时必须能解锁（纯 delay 书的核心场景）。"""
        entry = {"key": ["k"], "content": "x", "delay": 6, "constant": False, "disable": False}
        state = {"entries": {}}
        seen = []
        for visible in [1, 3, 3, 3, 3, 3]:
            clock, _ = advance_message_clock(state, visible)
            out = apply_timed_effects([_book([entry])], state, clock)
            data = out[0]["entries"][0]["_runtime_data"]
            seen.append((clock, data.get("disable")))
            state["message_clock"] = clock
            state["last_visible_count"] = visible
        # clock 1,3,5,7,9,11 -> 从 clock=7 起解锁
        self.assertEqual([clock for clock, _ in seen], [1, 3, 5, 7, 9, 11])
        self.assertEqual([d for _, d in seen], [True, True, True, False, False, False])

    def test_cooldown_does_not_deadlock(self):
        """cooldown 死锁是 BUG-10 最隐蔽的形态：压制 → 不激活 → last 不更新。"""
        entry = {
            "key": ["k"], "content": "x",
            "sticky": 0, "cooldown": 4, "constant": False, "disable": False,
        }
        rows = self._run([1, 3, 5, 3, 5, 3, 5, 3], entry, activate_at={1})
        # clock 1,3,5,7,9,11,13,15；elapsed 2,4 落在 cooldown=4 窗口 → 压制
        suppressed = {t: d for t, _, _, d in rows}
        self.assertTrue(suppressed[2])
        self.assertTrue(suppressed[3])
        # clock=9 时 elapsed=8 > 4，必须解除压制（修复前会因时钟冻结永久压制）
        self.assertFalse(suppressed[4])


# ---------------------------------------------------------------------------
# store / Hook 级集成
# ---------------------------------------------------------------------------


class HasTimedEffectsFlagTests(unittest.TestCase):
    """`NormalizedBookCache.has_timed_effects` 的口径。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorldInfoStore(Path(self._tmp.name) / "worldinfo")

    def _flag(self, entries):
        parsed = parse_worldbook({"entries": entries, "name": "B"}, "B.json")
        book = self.store.add_book(parsed)
        cache = self.store.get_normalized_book(self.store.get_book_view(book["id"]))
        return cache.has_timed_effects

    def test_plain_entries_are_false(self):
        self.assertFalse(self._flag({"0": {"uid": 0, "key": ["a"], "content": "x"}}))

    def test_each_timed_field_sets_flag(self):
        for field in ("sticky", "cooldown", "delay"):
            with self.subTest(field=field):
                self.assertTrue(
                    self._flag({"0": {"uid": 0, "key": ["a"], "content": "x", field: 3}})
                )

    def test_disabled_entries_do_not_set_flag(self):
        """已禁用条目永远不会走定时分支，不该让整本书被标记成有定时效果。

        否则单调时钟会为它无条件每轮写盘，却永远不产生任何效果。
        """
        self.assertFalse(
            self._flag(
                {"0": {"uid": 0, "key": ["a"], "content": "x", "sticky": 3, "disable": True}}
            )
        )
        self.assertFalse(
            self._flag(
                {"0": {"uid": 0, "key": ["a"], "content": "x", "delay": 5, "enabled": False}}
            )
        )

    def test_mixed_book_without_enabled_timers_is_false(self):
        """禁用条目 + 普通条目：没有*生效的*定时条目，不应触发写盘。"""
        self.assertFalse(
            self._flag(
                {
                    "0": {"uid": 0, "key": ["a"], "content": "x", "sticky": 3, "disable": True},
                    "1": {"uid": 1, "key": ["a"], "content": "y"},
                }
            )
        )

    def test_mixed_book_with_one_enabled_timer_is_true(self):
        self.assertTrue(
            self._flag(
                {
                    "0": {"uid": 0, "key": ["a"], "content": "x", "sticky": 3, "disable": True},
                    "1": {"uid": 1, "key": ["a"], "content": "y", "sticky": 2},
                }
            )
        )


class HookClockPersistenceTests(unittest.TestCase):
    """Hook 端到端：时钟落盘、0 写盘保持、重置、注入失败。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "worldinfo"
        self.store = WorldInfoStore(self.root)
        self.store.save_settings(
            {
                "include_names": False,
                "recursive": False,
                "max_recursion_steps": 1,
                "budget_chars": 10000,
                "show_source_tags": False,
                "match_whole_words": False,
            }
        )
        self.umo = "qq:GroupMessage:123"

    def _plugin(self):
        plugin = object.__new__(_module.Main)
        plugin.store = self.store
        plugin.logger = make_logger()
        plugin.config = None
        return plugin

    def _event(self):
        return SimpleNamespace(
            unified_msg_origin=self.umo,
            message_obj=SimpleNamespace(
                type="GroupMessage", group_id="123", platform_name="qq"
            ),
            get_group_id=lambda: "123",
            get_sender_id=lambda: "456",
            get_sender_name=lambda: "成员",
            get_platform_name=lambda: "qq",
        )

    def _req(self, contexts=None):
        return SimpleNamespace(
            system_prompt="s",
            contexts=contexts if contexts is not None else [],
            prompt="trigger",
            extra_user_content_parts=[],
        )

    def _turn(self, contexts=None):
        plugin = self._plugin()
        req = self._req(contexts)
        asyncio.run(plugin.inject_world_info(self._event(), req))
        return req

    def _state(self):
        return self.store.get_session_state(self.umo)

    def _add_book(self, entries):
        parsed = parse_worldbook({"entries": entries, "name": "B"}, "B.json")
        return self.store.add_book(parsed)

    def test_no_timed_book_never_creates_session_file(self):
        """OPT-4 的 0 写盘必须完整保留。"""
        self._add_book({"0": {"uid": 0, "key": ["trigger"], "content": "lore"}})
        for _ in range(3):
            self._turn()
        self.assertEqual(list(self.store.sessions_dir.glob("*.json")), [])

    def test_clock_persists_and_advances_across_truncation(self):
        self._add_book(
            {"0": {"uid": 0, "key": ["trigger"], "content": "lore", "sticky": 3}}
        )
        # 直接构造「增长后被裁」的 contexts 序列，验证时钟不倒退
        for contexts in ([], [{}, {}], [{}, {}, {}, {}], [{}, {}], [{}, {}, {}, {}]):
            self._turn(contexts)
            state = self._state()
            self.assertIn("message_clock", state)
            self.assertIn("last_visible_count", state)
        clocks = []
        for contexts in ([], [{}, {}], [{}] * 4, [{}] * 2, [{}] * 6):
            self._turn(contexts)
            clocks.append(self._state()["message_clock"])
        self.assertEqual(clocks, sorted(clocks))
        self.assertEqual(len(set(clocks)), len(clocks))

    def test_hook_persists_last_context_count_every_turn(self):
        """F-9 写入侧：每轮都要落盘原始 context 条数，否则下一轮判不出 `/reset`。

        这条覆盖 `main.py::_commit_state()`：只改 `runtime.py` 的读侧、
        忘了写侧，功能等于没修。
        """
        self._add_book(
            {"0": {"uid": 0, "key": ["trigger"], "content": "lore", "sticky": 3}}
        )
        for contexts in ([], [{}, {}], [{}] * 4):
            self._turn(contexts)
            state = self._state()
            self.assertIn("last_context_count", state)
            self.assertEqual(state["last_context_count"], len(contexts))

    def test_hook_resets_clock_after_compressed_image_turn_then_clear(self):
        """F-9 读写闭合：压缩到 1 条 + 纯图片轮后清空，时钟必须归位。

        走真实 Hook 而不是纯函数，确保「读侧判据 + 写侧字段」在同一条链上正确。
        """
        self._add_book(
            {"0": {"uid": 0, "key": ["trigger"], "content": "lore", "sticky": 3}}
        )
        # 先跑几轮把时钟推起来。
        for _ in range(3):
            self._turn([{}, {}, {}, {}])
        self.assertGreaterEqual(self._state()["message_clock"], 7)

        # 压缩到 1 条摘要 + 本轮纯图片（prompt 为空 → visible 只有 1）。
        plugin = self._plugin()
        req = SimpleNamespace(
            system_prompt="s",
            contexts=[{}],
            prompt="",
            extra_user_content_parts=[],
        )
        asyncio.run(plugin.inject_world_info(self._event(), req))
        compressed = self._state()
        self.assertEqual(compressed["last_context_count"], 1)
        self.assertEqual(compressed["last_visible_count"], 1)
        before_reset = compressed["message_clock"]

        # 下一轮 /reset：contexts 清空。
        self._turn([])
        after_reset = self._state()
        self.assertEqual(
            after_reset["message_clock"], 1, "旧时钟必须归位，不能从 %s 往前跑" % before_reset
        )

    def test_reset_clears_stale_entry_timers(self):
        book = self._add_book(
            {"0": {"uid": 0, "key": ["trigger"], "content": "lore", "sticky": 4}}
        )
        self._turn([{}] * 6)
        self.assertIn(f"{book['id']}:0", self._state().get("entries", {}))
        # 用户清空对话：visible 从 7 掉到 1
        self._turn([])
        state = self._state()
        self.assertEqual(state["message_clock"], 1)
        # 重置后只允许有本轮重新激活的记录，旧的高位计时必须被丢掉。
        self.assertEqual(
            state.get("entries", {}),
            {f"{book['id']}:0": {"last_activated_message_count": 1}},
        )

    def test_injection_failure_does_not_advance_clock(self):
        """注入失败必须保持「绝不写盘」的原子契约。"""
        self._add_book(
            {"0": {"uid": 0, "key": ["trigger"], "content": "lore", "sticky": 3}}
        )
        self._turn([{}] * 2)
        before = self._state()["message_clock"]

        plugin = self._plugin()
        req = self._req([{}] * 4)

        class _BadPart:
            def __init__(self, text=""):
                self.text = text

            def mark_as_temp(self):
                raise RuntimeError("boom")

        original = _module.TextPart
        _module.TextPart = _BadPart
        try:
            asyncio.run(plugin.inject_world_info(self._event(), req))
        finally:
            _module.TextPart = original
        self.assertEqual(req.extra_user_content_parts, [])
        self.assertEqual(self._state()["message_clock"], before)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
