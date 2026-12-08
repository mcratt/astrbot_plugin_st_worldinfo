"""Regressions for the 2026-11-19 review findings.

Three reproduced defects are pinned here:

1. bulk `disable` on a Character Book V2 entry must write `enabled`, so the
   exported JSON cannot disagree with the editor;
2. budget overflow stops the whole scan loop, not just the remaining ordinary
   candidates of the current sweep;
3. ``structure_revision`` must see V2 ``insertion_order`` and
   ``extensions.position`` changes.
"""
import asyncio
import importlib
import json
import sys
import tempfile
import types
import zipfile
from pathlib import Path
from unittest import TestCase

from core.matcher import scan_worldbooks
from core.parser import (
    build_export,
    entry_disabled,
    entry_enabled_authority,
    merge_edited_entry,
    normalize_entry,
    set_entry_disabled,
)
from core.storage import WorldInfoStore


# ----------------------------------------------------------------------
# P1: V2 enable/disable authority
# ----------------------------------------------------------------------

class EntryDisabledHelperTests(TestCase):
    def test_st_entry_uses_disable(self):
        self.assertTrue(entry_disabled({"disable": True}))
        self.assertFalse(entry_disabled({"disable": False}))
        self.assertFalse(entry_disabled({}))

    def test_v2_entry_derives_from_enabled(self):
        self.assertTrue(entry_disabled({"enabled": False}, True))
        self.assertFalse(entry_disabled({"enabled": True}, True))
        self.assertFalse(entry_disabled({}, True))

    def test_leftover_st_disable_still_wins_on_read(self):
        # normalize_entry 先看 disable，helper 必须与之一致，否则 UI 与匹配器会分叉。
        data = {"enabled": True, "disable": True}
        self.assertTrue(entry_disabled(data, True))
        self.assertTrue(normalize_entry(data)["disable"])

    def test_authority_reports_what_sillytavern_reads(self):
        # V2 只看 enabled：enabled=true 时酒馆导回后仍是启用，与残留的 disable 无关。
        self.assertFalse(entry_enabled_authority({"enabled": True, "disable": True}, True))
        self.assertTrue(entry_enabled_authority({"enabled": False}, True))
        # ST 格式下权威值与 entry_disabled 相同
        self.assertTrue(entry_enabled_authority({"disable": True}, False))
        self.assertFalse(entry_enabled_authority({"disable": False}, False))

    def test_set_disabled_on_st_writes_disable(self):
        data = {"key": ["k"]}
        self.assertTrue(set_entry_disabled(data, True, False))
        self.assertEqual(data, {"key": ["k"], "disable": True})
        self.assertFalse(set_entry_disabled(data, True, False))
        self.assertTrue(set_entry_disabled(data, False, False))
        self.assertFalse(data["disable"])

    def test_set_disabled_on_v2_writes_enabled(self):
        data = {"keys": ["k"], "enabled": True}
        self.assertTrue(set_entry_disabled(data, True, True))
        self.assertIs(data["enabled"], False)
        self.assertNotIn("disable", data)
        self.assertFalse(set_entry_disabled(data, True, True))
        self.assertTrue(set_entry_disabled(data, False, True))
        self.assertIs(data["enabled"], True)

    def test_set_disabled_removes_contradictory_st_field(self):
        # enabled:true + disable:true 是历史数据可能产生的矛盾组合。
        data = {"keys": ["k"], "enabled": True, "disable": True}
        self.assertTrue(set_entry_disabled(data, True, True))
        self.assertIs(data["enabled"], False)
        self.assertNotIn("disable", data)
        self.assertTrue(entry_disabled(data, True))
        self.assertFalse(entry_enabled_authority(data, True) is False)

    def test_set_disabled_clears_conflict_when_enabling(self):
        data = {"keys": ["k"], "enabled": True, "disable": True}
        self.assertTrue(set_entry_disabled(data, False, True))
        self.assertIs(data["enabled"], True)
        self.assertNotIn("disable", data)
        self.assertFalse(entry_disabled(data, True))


# ----------------------------------------------------------------------
# P2: budget overflow stops recursion
# ----------------------------------------------------------------------

class BudgetOverflowRecursionTests(TestCase):
    def _book(self):
        return {"id": "b", "name": "b", "entries": [
            # 普通条目先溢出预算
            {"uid": "big", "data": {"key": ["hit"], "content": "y" * 18, "order": 400}},
            # 同轮 ignoreBudget，正文里带 next
            {"uid": "forced", "data": {"key": ["hit"], "content": "next ", "order": 300,
                                      "ignoreBudget": True}},
            # 只应在下一轮才可能被激活
            {"uid": "late", "data": {"key": ["next"], "content": "late lore", "order": 200,
                                     "ignoreBudget": True, "delayUntilRecursion": 1}},
        ]}

    def test_overflow_keeps_same_sweep_ignore_budget_but_stops_recursion(self):
        result = scan_worldbooks([self._book()], "hit", recursive=True,
                                 max_recursion_steps=3, budget_chars=10)
        uids = {item["uid"] for item in result["activated"]}
        self.assertIn("forced", uids)      # 同轮 ignoreBudget 仍然合法注入
        self.assertNotIn("late", uids)     # 不得再进入下一轮递归
        self.assertEqual(result["passes"], 1)
        self.assertTrue(result["budget_overflowed"])

    def test_overflow_does_not_release_delayed_levels(self):
        # 溢出轮没有任何 selected 时也不能落到下一个延迟层级。
        book = {"id": "b", "name": "b", "entries": [
            {"uid": "big", "data": {"key": ["hit"], "content": "y" * 18, "order": 400}},
            {"uid": "delayed", "data": {"key": ["hit"], "content": "d", "order": 100,
                                        "delayUntilRecursion": 1}},
        ]}
        result = scan_worldbooks([book], "hit", recursive=True,
                                 max_recursion_steps=3, budget_chars=10)
        self.assertEqual([item["uid"] for item in result["activated"]], [])
        self.assertEqual(result["passes"], 1)
        self.assertTrue(result["budget_overflowed"])

    def test_normal_recursion_still_works_without_overflow(self):
        book = {"id": "b", "name": "b", "entries": [
            {"uid": "seed", "data": {"key": ["start"], "content": "next ", "order": 100}},
            {"uid": "child", "data": {"key": ["next"], "content": "child lore", "order": 100}},
        ]}
        result = scan_worldbooks([book], "start", recursive=True,
                                 max_recursion_steps=3, budget_chars=100000)
        self.assertEqual({item["uid"] for item in result["activated"]}, {"seed", "child"})
        self.assertFalse(result["budget_overflowed"])

    def test_delay_levels_still_released_without_overflow(self):
        book = {"id": "b", "name": "b", "entries": [
            {"uid": "seed", "data": {"key": ["start"], "content": "seed text", "order": 100}},
            {"uid": "level1", "data": {"key": ["seed"], "content": "level one", "order": 90,
                                       "delayUntilRecursion": 1, "preventRecursion": True}},
            {"uid": "level2", "data": {"key": ["seed"], "content": "level two", "order": 80,
                                       "delayUntilRecursion": 2}},
        ]}
        result = scan_worldbooks([book], "start", recursive=True,
                                 max_recursion_steps=0, budget_chars=100000)
        uids = {item["uid"] for item in result["activated"]}
        self.assertEqual(uids, {"seed", "level1", "level2"})
        self.assertFalse(result["budget_overflowed"])


# ----------------------------------------------------------------------
# delay_scan_policy: safe (default) vs ST release state transitions
# ----------------------------------------------------------------------

class DelayScanPolicyTests(TestCase):
    """``delay_scan_policy`` must not leak ST scheduling into the default.

    ``safe`` keeps the shipped behaviour; ``st_release`` reproduces the order of
    ST's ``checkWorldInfo()``: the lowest delayed level is consumed during
    initialisation, ordinary recursion is scheduled first, and remaining delayed
    levels are released without looking at ``recursive`` or the overflow flag.
    """

    def _scan(self, book, policy, *, recursive, steps=5, budget=100000, text="start"):
        return scan_worldbooks(
            [book], text,
            recursive=recursive,
            max_recursion_steps=steps,
            budget_chars=budget,
            delay_scan_policy=policy,
        )

    @staticmethod
    def _uids(result):
        return [item["uid"] for item in result["activated"]]

    # -- T10: unknown / missing policy falls back to safe -----------------

    def test_unknown_policy_falls_back_to_safe(self):
        from core.matcher import normalize_delay_scan_policy

        self.assertEqual(normalize_delay_scan_policy("safe"), "safe")
        self.assertEqual(normalize_delay_scan_policy("st_release"), "st_release")
        # 大小写与首尾空白不影响识别
        self.assertEqual(normalize_delay_scan_policy("  ST_RELEASE  "), "st_release")
        for value in (None, "", "compat", "st_releases", 123, []):
            self.assertEqual(normalize_delay_scan_policy(value), "safe", value)

    def test_invalid_policy_behaves_like_safe(self):
        book = {"id": "b", "name": "b", "entries": [
            {"uid": "seed", "data": {"key": ["start"], "content": "seed", "order": 100}},
            {"uid": "lvl1", "data": {"key": ["start"], "content": "one", "order": 90,
                                     "delayUntilRecursion": 1}},
            {"uid": "lvl2", "data": {"key": ["start"], "content": "two", "order": 80,
                                     "delayUntilRecursion": 2}},
        ]}
        fallback = self._scan(book, "not-a-policy", recursive=False)
        safe = self._scan(book, "safe", recursive=False)
        self.assertEqual(fallback["passes"], safe["passes"])
        self.assertEqual(self._uids(fallback), self._uids(safe))

    # -- T1: one level + recursion off -> ST also skips it ----------------

    def test_single_delayed_level_is_skipped_by_both_policies(self):
        """初始化时最低层级就被取走，没有剩余层级可释放，两模式都不扫描。"""
        book = {"id": "b", "name": "b", "entries": [
            {"uid": "seed", "data": {"key": ["start"], "content": "seed text", "order": 100}},
            {"uid": "lvl1", "data": {"key": ["start"], "content": "level one", "order": 90,
                                     "delayUntilRecursion": 1, "preventRecursion": True}},
        ]}
        for policy in ("safe", "st_release"):
            result = self._scan(book, policy, recursive=False)
            self.assertEqual(self._uids(result), ["seed"], policy)
            self.assertEqual(result["passes"], 1, policy)

    # -- T2 / T8: several levels + recursion off -> ST releases the rest --

    def test_remaining_levels_released_when_recursion_is_off(self):
        book = {"id": "b", "name": "b", "entries": [
            {"uid": "seed", "data": {"key": ["start"], "content": "seed text", "order": 100}},
            {"uid": "lvl1", "data": {"key": ["start"], "content": "level one", "order": 90,
                                     "delayUntilRecursion": 1, "preventRecursion": True}},
            {"uid": "lvl2", "data": {"key": ["start"], "content": "level two", "order": 80,
                                     "delayUntilRecursion": 2}},
        ]}
        safe = self._scan(book, "safe", recursive=False)
        self.assertEqual(self._uids(safe), ["seed"])
        self.assertEqual(safe["passes"], 1)

        released = self._scan(book, "st_release", recursive=False)
        # 第二轮按「当前阈值 2」放行，delay 1 与 delay 2 都满足阈值
        self.assertEqual(set(self._uids(released)), {"seed", "lvl1", "lvl2"})
        self.assertEqual(released["passes"], 2)

    def test_delayed_levels_use_threshold_not_exact_level(self):
        """层级是阈值，不是「一级只跑一级」。"""
        book = {"id": "b", "name": "b", "entries": [
            {"uid": "seed", "data": {"key": ["start"], "content": "seed", "order": 100}},
        ] + [
            {"uid": f"lvl{level}",
             "data": {"key": ["start"], "content": f"t{level}", "order": 90 - level,
                      "delayUntilRecursion": level, "preventRecursion": True}}
            for level in (1, 2, 3)
        ]}
        result = self._scan(book, "st_release", recursive=False, steps=0)
        # 初始取走层级 1；剩余 2、3 各释放一轮，第三轮阈值 3 放行全部 1/2/3
        self.assertEqual(result["passes"], 3)
        self.assertEqual(set(self._uids(result)), {"seed", "lvl1", "lvl2", "lvl3"})

    # -- T4: overflow without remaining levels -> both stop ---------------

    def test_overflow_without_remaining_levels_stops_in_both_policies(self):
        book = {"id": "b", "name": "b", "entries": [
            {"uid": "big", "data": {"key": ["hit"], "content": "y" * 18, "order": 400}},
        ]}
        for policy in ("safe", "st_release"):
            result = self._scan(book, policy, recursive=True, steps=3, budget=10, text="hit")
            self.assertEqual(self._uids(result), [], policy)
            self.assertEqual(result["passes"], 1, policy)
            self.assertTrue(result["budget_overflowed"], policy)

    # -- T5: overflow with remaining levels -> ST releases, safe stops ----

    def test_overflow_releases_remaining_levels_only_in_st_mode(self):
        book = {"id": "b", "name": "b", "entries": [
            {"uid": "big", "data": {"key": ["hit"], "content": "y" * 18, "order": 400}},
            {"uid": "delayed", "data": {"key": ["hit"], "content": "d", "order": 100,
                                        "delayUntilRecursion": 1}},
            {"uid": "later", "data": {"key": ["hit"], "content": "e", "order": 90,
                                      "delayUntilRecursion": 2}},
        ]}
        safe = self._scan(book, "safe", recursive=True, steps=5, budget=10, text="hit")
        self.assertEqual(safe["passes"], 1)

        st = self._scan(book, "st_release", recursive=True, steps=5, budget=10, text="hit")
        # 进入了第二（延迟）轮，但普通条目在溢出后仍被预算过滤
        self.assertEqual(st["passes"], 2)
        self.assertEqual(self._uids(st), [])
        self.assertTrue(st["budget_overflowed"])

    # -- T6 / T7: overflow + ignoreBudget across layers -------------------

    def test_overflow_lets_ignore_budget_delayed_entries_in_after_release(self):
        book = {"id": "b", "name": "b", "entries": [
            {"uid": "big", "data": {"key": ["hit"], "content": "y" * 18, "order": 400}},
            {"uid": "plain", "data": {"key": ["hit"], "content": "plain", "order": 100,
                                      "delayUntilRecursion": 1}},
            {"uid": "forced", "data": {"key": ["hit"], "content": "forced", "order": 90,
                                       "delayUntilRecursion": 2, "ignoreBudget": True}},
        ]}
        st = self._scan(book, "st_release", recursive=True, steps=5, budget=10, text="hit")
        self.assertEqual(self._uids(st), ["forced"])
        self.assertEqual(st["passes"], 2)
        self.assertTrue(st["budget_overflowed"])

        safe = self._scan(book, "safe", recursive=True, steps=5, budget=10, text="hit")
        self.assertEqual(self._uids(safe), [])
        self.assertEqual(safe["passes"], 1)

    def test_same_sweep_ignore_budget_unchanged_by_policy(self):
        """同轮 ignoreBudget 接受行为与策略无关。"""
        book = {"id": "b", "name": "b", "entries": [
            {"uid": "big", "data": {"key": ["hit"], "content": "y" * 18, "order": 400}},
            {"uid": "forced", "data": {"key": ["hit"], "content": "z", "order": 300,
                                       "ignoreBudget": True}},
            {"uid": "lvl1", "data": {"key": ["hit"], "content": "d1", "order": 100,
                                     "delayUntilRecursion": 1}},
            {"uid": "lvl2", "data": {"key": ["hit"], "content": "d2", "order": 90,
                                     "delayUntilRecursion": 2}},
        ]}
        for policy in ("safe", "st_release"):
            result = self._scan(book, policy, recursive=True, steps=5, budget=10, text="hit")
            self.assertEqual(self._uids(result), ["forced"], policy)

    # -- T9: the plugin's own sweep cap still applies ---------------------

    def test_hard_pass_limit_applies_to_both_policies(self):
        book = {"id": "b", "name": "b", "entries": [
            {"uid": "seed", "data": {"key": ["start"], "content": "seed", "order": 100}},
        ] + [
            {"uid": f"lvl{level}",
             "data": {"key": ["start"], "content": f"t{level}", "order": 100 - level,
                      "delayUntilRecursion": level, "preventRecursion": True}}
            for level in range(1, 8)
        ]}
        self.assertEqual(self._scan(book, "safe", recursive=False, steps=2)["passes"], 1)
        self.assertEqual(self._scan(book, "st_release", recursive=False, steps=2)["passes"], 2)
        self.assertEqual(self._scan(book, "st_release", recursive=False, steps=3)["passes"], 3)
        # steps=0 -> 插件自身上限 21；7 个层级只够 7 轮
        self.assertEqual(self._scan(book, "st_release", recursive=False, steps=0)["passes"], 7)

    # -- 正常递归顺序保持 ------------------------------------------------

    def test_recursion_takes_priority_over_delayed_release(self):
        """ST 先排普通递归，再释放延迟层级。"""
        book = {"id": "b", "name": "b", "entries": [
            {"uid": "seed", "data": {"key": ["start"], "content": "next ", "order": 100}},
            {"uid": "child", "data": {"key": ["next"], "content": "child", "order": 100,
                                      "preventRecursion": True}},
            {"uid": "lvl1", "data": {"key": ["start"], "content": "d1", "order": 50,
                                     "delayUntilRecursion": 1, "preventRecursion": True}},
            {"uid": "lvl2", "data": {"key": ["start"], "content": "d2", "order": 40,
                                     "delayUntilRecursion": 2, "preventRecursion": True}},
        ]}
        for policy in ("safe", "st_release"):
            result = self._scan(book, policy, recursive=True, steps=0)
            self.assertEqual(set(self._uids(result)), {"seed", "child", "lvl1", "lvl2"}, policy)

    def test_run_activation_forwards_policy(self):
        from core.runtime import run_activation

        book = {"id": "b", "name": "b", "entries": [
            {"uid": "seed", "data": {"key": ["start"], "content": "seed", "order": 100}},
            {"uid": "lvl1", "data": {"key": ["start"], "content": "one", "order": 90,
                                     "delayUntilRecursion": 1}},
            {"uid": "lvl2", "data": {"key": ["start"], "content": "two", "order": 80,
                                     "delayUntilRecursion": 2}},
        ]}
        settings = {
            "recursive": False, "max_recursion_steps": 5, "budget_chars": 100000,
            "scan_depth": 3, "delay_scan_policy": "st_release",
        }
        released = run_activation([book], "start", settings)
        self.assertEqual(released["passes"], 2)

        settings["delay_scan_policy"] = "safe"
        held = run_activation([book], "start", settings)
        self.assertEqual(held["passes"], 1)

        # 缺失配置视为 safe
        settings.pop("delay_scan_policy")
        self.assertEqual(run_activation([book], "start", settings)["passes"], 1)


# ----------------------------------------------------------------------
# P2: revision must see V2 order/position
# ----------------------------------------------------------------------

class V2RevisionTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorldInfoStore(Path(self._tmp.name))
        book = {
            "id": "v2",
            "name": "V2",
            "format": "character_book",
            "entries_key": "entries",
            "source_document": {"character_book": {"entries": []}},
            "entries": [{"uid": "1", "data": {
                "id": 1,
                "keys": ["k"],
                "content": "body",
                "enabled": True,
                "insertion_order": 100,
                "extensions": {"position": 0},
            }}],
        }
        self.saved = self.store.save_book(book)
        self.book_id = self.saved["id"]

    def tearDown(self):
        self._tmp.cleanup()

    def _revision(self):
        return self.store.structure_revision(self.store.get_book_view(self.book_id))

    def _edit(self, mutator):
        book = self.store.get_book(self.book_id)
        raw = book["entries"][0]["data"]
        edited = normalize_entry(raw)
        mutator(edited)
        book["entries"][0]["data"] = merge_edited_entry(raw, edited, True)
        self.store.save_book(book, owned=True)

    def test_insertion_order_change_changes_revision(self):
        before = self._revision()
        self._edit(lambda entry: entry.__setitem__("order", 999))
        stored = self.store.get_book_view(self.book_id)["entries"][0]["data"]
        self.assertEqual(stored["insertion_order"], 999)
        self.assertNotEqual(before, self._revision())

    def test_extension_position_change_changes_revision(self):
        before = self._revision()
        self._edit(lambda entry: entry.__setitem__("position", 4))
        stored = self.store.get_book_view(self.book_id)["entries"][0]["data"]
        self.assertEqual(stored["extensions"]["position"], 4)
        self.assertNotEqual(before, self._revision())

    def test_enable_toggle_does_not_change_revision(self):
        before = self._revision()
        book = self.store.get_book(self.book_id)
        book["entries"][0]["data"]["enabled"] = False
        self.store.save_book(book, owned=True)
        self.assertEqual(before, self._revision())

    def test_constant_toggle_does_not_change_revision(self):
        before = self._revision()
        book = self.store.get_book(self.book_id)
        book["entries"][0]["data"]["constant"] = True
        self.store.save_book(book, owned=True)
        self.assertEqual(before, self._revision())

    def test_extension_position_wins_over_top_level(self):
        # 只改顶层字符串时，extensions.position 存在则 revision 不变。
        before = self._revision()
        book = self.store.get_book(self.book_id)
        book["entries"][0]["data"]["position"] = "after_char"
        self.store.save_book(book, owned=True)
        self.assertEqual(before, self._revision())

    def test_top_level_position_used_when_extension_absent(self):
        book = self.store.get_book(self.book_id)
        book["entries"][0]["data"]["extensions"] = {}
        book["entries"][0]["data"]["position"] = "before_char"
        self.store.save_book(book, owned=True)
        before = self._revision()
        book = self.store.get_book(self.book_id)
        book["entries"][0]["data"]["position"] = "after_char"
        self.store.save_book(book, owned=True)
        self.assertNotEqual(before, self._revision())

    def test_st_order_and_position_still_change_revision(self):
        book = {
            "id": "st", "name": "ST", "format": "st_entries_object",
            "entries_key": "entries", "source_document": {"entries": {}},
            "entries": [{"uid": "1", "data": {"uid": 1, "key": ["k"],
                                              "content": "b", "order": 100, "position": 0}}],
        }
        saved = self.store.save_book(book)
        before = self.store.structure_revision(self.store.get_book_view(saved["id"]))
        changed = self.store.get_book(saved["id"])
        changed["entries"][0]["data"]["order"] = 999
        self.store.save_book(changed, owned=True)
        self.assertNotEqual(before, self.store.structure_revision(self.store.get_book_view(saved["id"])))
        mid = self.store.structure_revision(self.store.get_book_view(saved["id"]))
        again = self.store.get_book(saved["id"])
        again["entries"][0]["data"]["position"] = 4
        self.store.save_book(again, owned=True)
        self.assertNotEqual(mid, self.store.structure_revision(self.store.get_book_view(saved["id"])))


# ----------------------------------------------------------------------
# P1: bulk API end to end
# ----------------------------------------------------------------------

class _Request:
    def __init__(self, payload=None, query=None):
        self.payload = payload if payload is not None else {}
        self.query = query or {}

    async def json(self, default=None):
        return self.payload if self.payload is not None else default

    async def files(self):
        return {}


class BulkApiTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()

        def _module(name):
            existing = sys.modules.get(name)
            return existing if existing is not None else types.ModuleType(name)

        astrbot = _module("astrbot")
        api = _module("astrbot.api")
        star = _module("astrbot.api.star")
        web = _module("astrbot.api.web")
        event = _module("astrbot.api.event")
        provider = _module("astrbot.api.provider")
        agents = _module("astrbot.api.agents")

        class _Filter:
            @staticmethod
            def on_llm_request():
                return lambda fn: fn

        class _Star:
            def __init__(self, context=None):
                self.context = context
                self.logger = types.SimpleNamespace(
                    debug=lambda *a, **k: None, warning=lambda *a, **k: None,
                    error=lambda *a, **k: None, exception=lambda *a, **k: None,
                )

        class _TextPart:
            def __init__(self, text=""):
                self.text = text
                self.is_temp = False

            def mark_as_temp(self):
                self.is_temp = True
                return self

        def _file_response(path, **kwargs):
            names = None
            if str(path).endswith(".zip"):
                with zipfile.ZipFile(path) as archive:
                    names = archive.namelist()
            return {"path": str(path), "names": names, **kwargs}

        event.AstrMessageEvent = type("AstrMessageEvent", (), {})
        event.filter = _Filter()
        provider.ProviderRequest = type("ProviderRequest", (), {})
        star.Context = type("Context", (), {})
        star.Star = _Star
        web.json_response = lambda data: data
        web.error_response = lambda message, status_code=400, data=None: {
            "error": message, "status": status_code, "data": data,
        }
        web.file_response = _file_response
        web.request = _Request()
        agents.TextPart = _TextPart

        for name, module in {
            "astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event,
            "astrbot.api.provider": provider, "astrbot.api.star": star,
            "astrbot.api.web": web, "astrbot.api.agents": agents,
        }.items():
            sys.modules[name] = module

        package_name = "worldinfo_review_fix_test_target"
        if package_name not in sys.modules:
            package = types.ModuleType(package_name)
            package.__path__ = [str(Path(__file__).resolve().parents[1])]
            package.__package__ = package_name
            sys.modules[package_name] = package
        cls.module = importlib.import_module(f"{package_name}.main")
        cls.web = web

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.root = Path(self.tmp.name) / f"case{id(self)}"
        self.root.mkdir(parents=True, exist_ok=True)
        self.store = WorldInfoStore(self.root)
        self.plugin = object.__new__(self.module.Main)
        self.plugin.store = self.store
        self.plugin.logger = types.SimpleNamespace(
            debug=lambda *a, **k: None, warning=lambda *a, **k: None,
            error=lambda *a, **k: None, exception=lambda *a, **k: None,
        )

    def _v2_book(self, fmt="character_book", enabled=True):
        source = (
            {"character_book": {"entries": []}}
            if fmt == "character_book"
            else {"spec": "chara_card_v2", "data": {"character_book": {"entries": []}}}
        )
        return self.store.save_book({
            "id": "v2",
            "name": "V2",
            "format": fmt,
            "entries_key": "entries",
            "source_document": source,
            "entries": [{"uid": "1", "data": {
                "id": 1, "keys": ["k"], "content": "body",
                "enabled": enabled, "insertion_order": 100,
                "extensions": {"position": 0, "vendor": "keep"},
            }}],
        })

    def _post(self, payload):
        fake = _Request(payload)
        self.web.request = fake
        self.module.request = fake

    def _stored(self, book_id="v2"):
        return self.store.get_book(book_id)["entries"][0]["data"]

    def _exported_entry(self, book_id="v2"):
        book = self.store.get_book(book_id)
        document = build_export(book)
        if book["format"] == "character_book":
            return document["character_book"]["entries"][0]
        return document["data"]["character_book"]["entries"][0]

    def test_v2_bulk_disable_writes_enabled(self):
        self._v2_book()
        self._post({"book_id": "v2", "uids": ["1"], "patch": {"disable": True}})
        result = asyncio.run(self.plugin.api_entries_bulk())
        self.assertTrue(result["success"])
        stored = self._stored()
        self.assertIs(stored["enabled"], False)
        self.assertNotIn("disable", stored)
        self.assertTrue(normalize_entry(stored)["disable"])
        self.assertTrue(result["updated"][0]["disable"])
        self.assertIs(self._exported_entry()["enabled"], False)

    def test_v2_bulk_enable_writes_enabled(self):
        self._v2_book(enabled=False)
        self._post({"book_id": "v2", "uids": ["1"], "patch": {"disable": False}})
        asyncio.run(self.plugin.api_entries_bulk())
        stored = self._stored()
        self.assertIs(stored["enabled"], True)
        self.assertNotIn("disable", stored)
        self.assertFalse(normalize_entry(stored)["disable"])
        self.assertIs(self._exported_entry()["enabled"], True)

    def test_v2_bulk_matches_matcher_behaviour(self):
        self._v2_book()
        self._post({"book_id": "v2", "uids": ["1"], "patch": {"disable": True}})
        asyncio.run(self.plugin.api_entries_bulk())
        book = {"id": "v2", "name": "V2", "enabled": True,
                "entries": self.store.get_book("v2")["entries"]}
        result = scan_worldbooks([book], "k", recursive=False)
        self.assertEqual(result["activated"], [])

    def test_v2_bulk_fixes_contradictory_stored_state(self):
        saved = self._v2_book()
        book = self.store.get_book(saved["id"])
        book["entries"][0]["data"]["disable"] = True
        self.store.save_book(book, owned=True)
        self.assertIs(self._exported_entry()["enabled"], True)  # 修复前会矛盾

        self._post({"book_id": "v2", "uids": ["1"], "patch": {"disable": True}})
        asyncio.run(self.plugin.api_entries_bulk())
        self.assertNotIn("disable", self._stored())
        self.assertIs(self._exported_entry()["enabled"], False)

    def test_v2_bulk_keeps_unknown_extensions(self):
        self._v2_book()
        self._post({"book_id": "v2", "uids": ["1"], "patch": {"disable": True}})
        asyncio.run(self.plugin.api_entries_bulk())
        stored = self._stored()
        self.assertEqual(stored["extensions"]["vendor"], "keep")
        self.assertEqual(stored["insertion_order"], 100)
        self.assertEqual(stored["keys"], ["k"])

    def test_v2_character_card_v2_also_covered(self):
        self._v2_book(fmt="character_card_v2")
        self._post({"book_id": "v2", "uids": ["1"], "patch": {"disable": True}})
        asyncio.run(self.plugin.api_entries_bulk())
        self.assertIs(self._stored()["enabled"], False)
        self.assertIs(self._exported_entry()["enabled"], False)

    def test_v2_repeated_patch_does_not_rewrite(self):
        self._v2_book()
        self._post({"book_id": "v2", "uids": ["1"], "patch": {"disable": True}})
        asyncio.run(self.plugin.api_entries_bulk())
        from unittest import mock
        with mock.patch.object(self.store, "save_book", wraps=self.store.save_book) as spy:
            self._post({"book_id": "v2", "uids": ["1"], "patch": {"disable": True}})
            result = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(spy.call_count, 0)
        self.assertEqual(result["changed"], [])

    def test_v2_bulk_calls_save_book_once(self):
        saved = self.store.save_book({
            "id": "v2", "name": "V2", "format": "character_book",
            "entries_key": "entries", "source_document": {"character_book": {"entries": []}},
            "entries": [
                {"uid": str(i), "data": {"id": i, "keys": [f"k{i}"], "content": "b",
                                         "enabled": True, "insertion_order": i}}
                for i in range(1, 6)
            ],
        })
        from unittest import mock
        with mock.patch.object(self.store, "save_book", wraps=self.store.save_book) as spy:
            self._post({"book_id": saved["id"], "uids": [str(i) for i in range(1, 6)],
                        "patch": {"disable": True}})
            asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(spy.call_count, 1)
        for item in self.store.get_book("v2")["entries"]:
            self.assertIs(item["data"]["enabled"], False)
            self.assertNotIn("disable", item["data"])

    def test_v2_bulk_constant_still_top_level(self):
        self._v2_book()
        self._post({"book_id": "v2", "uids": ["1"], "patch": {"constant": True}})
        asyncio.run(self.plugin.api_entries_bulk())
        stored = self._stored()
        self.assertIs(stored["constant"], True)
        self.assertIs(self._exported_entry()["constant"], True)

    def test_v2_bulk_disable_and_constant_together(self):
        self._v2_book()
        self._post({"book_id": "v2", "uids": ["1"], "patch": {"disable": True, "constant": True}})
        asyncio.run(self.plugin.api_entries_bulk())
        stored = self._stored()
        self.assertIs(stored["enabled"], False)
        self.assertIs(stored["constant"], True)

    def test_v2_bulk_missing_uid_still_reported(self):
        self._v2_book()
        self._post({"book_id": "v2", "uids": ["1", "99"], "patch": {"disable": True}})
        result = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(result["missing"], ["99"])
        self.assertEqual(result["changed"], ["1"])

    def test_v2_bulk_save_failure_keeps_disk_unchanged(self):
        self._v2_book()
        from unittest import mock
        with mock.patch.object(self.store, "save_book", side_effect=OSError("disk full")):
            self._post({"book_id": "v2", "uids": ["1"], "patch": {"disable": True}})
            result = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(result["status"], 500)
        self.assertIs(self.store.get_book("v2")["entries"][0]["data"]["enabled"], True)

    def test_st_book_bulk_disable_still_uses_disable(self):
        saved = self.store.save_book({
            "id": "st", "name": "ST", "format": "st_entries_object",
            "entries_key": "entries", "source_document": {"entries": {}},
            "entries": [{"uid": "1", "data": {"uid": 1, "key": ["k"], "content": "b"}}],
        })
        self._post({"book_id": saved["id"], "uids": ["1"], "patch": {"disable": True}})
        asyncio.run(self.plugin.api_entries_bulk())
        data = self.store.get_book("st")["entries"][0]["data"]
        self.assertIs(data["disable"], True)
        self.assertNotIn("enabled", data)
        self.assertIs(build_export(self.store.get_book("st"))["entries"]["1"]["disable"], True)

    def test_v2_bulk_disable_does_not_change_revision(self):
        self._v2_book()
        before = self.store.structure_revision(self.store.get_book_view("v2"))
        self._post({"book_id": "v2", "uids": ["1"], "patch": {"disable": True}})
        result = asyncio.run(self.plugin.api_entries_bulk())
        self.assertEqual(result["revision"], before)


if __name__ == "__main__":
    import unittest
    unittest.main()
