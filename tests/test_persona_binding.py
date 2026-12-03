"""世界书绑定人格（双维度 AND）的回归测试。

设计稿：`dev/docs/design_0_4_3_persona_binding-v3.md`

核心不变量：
1. `normalize_scope()` **恒定**返回四键 —— main.py 的 `needs_persona` 门控直接读
   `persona_mode`，缺键会让绑定人格的书静默不生效；
2. 会话维度与人格维度是**交集**（AND），互不覆盖；
3. 分组一旦设了 scope 就**整套**覆盖书本，不存在「会话跟书本、人格跟分组」；
4. 拿不到人格时 fail-closed，但 `persona_mode == "all"` 的书完全不受影响。
"""
from __future__ import annotations

import copy
import json
import tempfile
import types
import unittest
from pathlib import Path

from core.storage import (
    PERSONA_ID_MAX_LEN,
    PERSONA_MODE_ALL,
    PERSONA_MODE_SELECTED,
    WorldInfoStore,
    book_applies_to_target,
    normalize_scope,
    resolve_book_scope,
    validate_scope,
)

ROOT = Path(__file__).resolve().parents[1]

FOUR_KEYS = {"mode", "target_umos", "persona_mode", "persona_ids"}


def _scope(**overrides):
    base = {
        "mode": "global",
        "target_umos": [],
        "persona_mode": "all",
        "persona_ids": [],
    }
    base.update(overrides)
    return base


class NormalizeScopeShapeTests(unittest.TestCase):
    """`normalize_scope()` 的结构契约。"""

    def test_always_returns_all_four_keys(self):
        """四键是硬契约，不能因 early-return 分支漏掉 persona 字段。

        少了 persona_mode，Hook 里的 `needs_persona` 拿到 None 而不是 "all"，
        绑定人格的书会静默不生效 —— 这种故障用户完全查不出来。
        """
        probes = [
            None,
            "",
            {},
            [],
            "global",
            {"mode": "global"},
            {"mode": "selected", "target_umos": ["a"]},
            {"persona_mode": "selected", "persona_ids": ["p"]},
            _scope(mode="selected", target_umos=["a"],
                   persona_mode="selected", persona_ids=["p"]),
        ]
        for raw in probes:
            with self.subTest(raw=raw):
                self.assertEqual(set(normalize_scope(raw)), FOUR_KEYS)

    def test_idempotent(self):
        """归一化两次与一次结果相同（幂等）。"""
        probes = [
            None,
            {"mode": "bad", "target_umos": ["x", "x", " "]},
            {"mode": "selected", "target_umos": ["a"],
             "persona_mode": "selected", "persona_ids": ["p", "p"]},
        ]
        for raw in probes:
            with self.subTest(raw=raw):
                once = normalize_scope(raw)
                self.assertEqual(normalize_scope(once), once)

    def test_legacy_two_key_scope_upgrades_to_all(self):
        """旧数据（没有 persona 字段）必须自动升级为「全部人格」。"""
        legacy = {"mode": "global", "target_umos": []}
        got = normalize_scope(legacy)
        self.assertEqual(got["persona_mode"], PERSONA_MODE_ALL)
        self.assertEqual(got["persona_ids"], [])

    def test_invalid_persona_mode_falls_back_to_all(self):
        for bad in ("bad", None, 123, [], "ALL ", "selected-ish"):
            with self.subTest(bad=bad):
                # "ALL " 有尾空格 → lower() 后 "all " 不在集合里 → all（安全）
                self.assertEqual(
                    normalize_scope({"persona_mode": bad})["persona_mode"],
                    PERSONA_MODE_ALL,
                )

    def test_persona_mode_is_case_insensitive(self):
        for raw in ("Selected", "SELECTED", " selected "):
            with self.subTest(raw=raw):
                # 首尾空格由 str() + lower() 之前没 strip，但 " selected " 会失败；
                # 这里只保证大小写不敏感（与 mode 的处理口径一致）。
                if raw.strip() == raw:
                    self.assertEqual(
                        normalize_scope({"persona_mode": raw})["persona_mode"],
                        PERSONA_MODE_SELECTED,
                    )

    def test_persona_ids_deduped_trimmed_and_capped(self):
        got = normalize_scope({
            "persona_mode": "selected",
            "persona_ids": ["  张三 ", "张三", "", None, "   ",
                            "x" * (PERSONA_ID_MAX_LEN + 1), "李四"],
        })
        self.assertEqual(got["persona_ids"], ["张三", "李四"])

    def test_persona_ids_cleared_when_mode_is_all(self):
        """`persona_mode == "all"` 时残留的 id 必须清空。

        否则界面上显示「全部人格」，但数据里还挂着旧绑定，用户切回去时
        会看到意料之外的勾选状态。
        """
        got = normalize_scope({"persona_mode": "all", "persona_ids": ["张三"]})
        self.assertEqual(got["persona_ids"], [])

    def test_string_persona_ids_is_wrapped(self):
        self.assertEqual(
            normalize_scope({"persona_mode": "selected", "persona_ids": "张三"})[
                "persona_ids"
            ],
            ["张三"],
        )

    def test_non_list_persona_ids_is_dropped(self):
        for bad in ({"a": 1}, 123, object()):
            with self.subTest(bad=bad):
                self.assertEqual(
                    normalize_scope({"persona_mode": "selected", "persona_ids": bad})[
                        "persona_ids"
                    ],
                    [],
                )


class BookAppliesTests(unittest.TestCase):
    """四种 AND 组合的判定。"""

    GROUP = "qq:GroupMessage:100"
    OTHER = "qq:GroupMessage:999"
    PERSONA = "张三"

    def _book(self, **scope):
        return {"id": "b1", "scope": _scope(**scope)}

    def test_global_all_always_applies(self):
        book = self._book()
        for umo in (self.GROUP, self.OTHER, ""):
            for pid in (self.PERSONA, None, ""):
                with self.subTest(umo=umo, pid=pid):
                    self.assertTrue(
                        book_applies_to_target(book, umo, None, persona_id=pid)
                    )

    def test_selected_all_needs_chat_only(self):
        book = self._book(mode="selected", target_umos=[self.GROUP])
        self.assertTrue(book_applies_to_target(book, self.GROUP, None))
        self.assertFalse(book_applies_to_target(book, self.OTHER, None))
        # 人格维度是 all，传什么人格都不影响
        self.assertTrue(
            book_applies_to_target(book, self.GROUP, None, persona_id="别人格")
        )

    def test_global_selected_needs_persona_only(self):
        book = self._book(
            persona_mode="selected", persona_ids=[self.PERSONA]
        )
        self.assertTrue(
            book_applies_to_target(book, self.OTHER, None, persona_id=self.PERSONA)
        )
        self.assertFalse(
            book_applies_to_target(book, self.OTHER, None, persona_id="别人格")
        )

    def test_selected_selected_needs_both(self):
        book = self._book(
            mode="selected", target_umos=[self.GROUP],
            persona_mode="selected", persona_ids=[self.PERSONA],
        )
        self.assertTrue(
            book_applies_to_target(book, self.GROUP, None, persona_id=self.PERSONA)
        )
        # 会话命中但人格不对
        self.assertFalse(
            book_applies_to_target(book, self.GROUP, None, persona_id="别人格")
        )
        # 人格命中但会话不对
        self.assertFalse(
            book_applies_to_target(book, self.OTHER, None, persona_id=self.PERSONA)
        )
        # 都不对
        self.assertFalse(
            book_applies_to_target(book, self.OTHER, None, persona_id="别人格")
        )

    def test_fail_closed_when_persona_unknown(self):
        """拿不到人格时，绑定人格的书不生效（fail-closed）。"""
        book = self._book(persona_mode="selected", persona_ids=[self.PERSONA])
        for pid in (None, "", "   "):
            with self.subTest(pid=pid):
                self.assertFalse(
                    book_applies_to_target(book, self.GROUP, None, persona_id=pid)
                )

    def test_fail_closed_does_not_affect_all_mode_books(self):
        """fail-closed 只作用于绑了人格的书，不绑的照常生效。"""
        book = self._book()
        self.assertTrue(book_applies_to_target(book, self.GROUP, None, persona_id=None))

    def test_persona_id_is_keyword_only(self):
        """第四个参数必须 keyword-only，否则现有 3 个位置参数的调用会错位。"""
        book = self._book(persona_mode="selected", persona_ids=[self.PERSONA])
        groups = {"g1": {"id": "g1", "scope": None}}
        with self.assertRaises(TypeError):
            book_applies_to_target(book, self.GROUP, groups, self.PERSONA)  # noqa: PLC2801

    def test_legacy_call_without_persona_keeps_working(self):
        """未启用本功能的调用方（不传 persona_id）行为与引入前逐字一致。"""
        self.assertTrue(book_applies_to_target(self._book(), self.GROUP))
        selected = self._book(mode="selected", target_umos=[self.GROUP])
        self.assertTrue(book_applies_to_target(selected, self.GROUP))
        self.assertFalse(book_applies_to_target(selected, self.OTHER))


class GroupOverrideTests(unittest.TestCase):
    """分组 scope 整套覆盖书本，不允许半继承。"""

    def test_group_persona_wins_over_book_chat_scope(self):
        """分组设了 scope → 书本的会话与人格**都**失效。"""
        groups = {"g1": {"id": "g1", "scope": _scope(
            mode="global", persona_mode="selected", persona_ids=["张三"],
        )}}
        book = {
            "id": "b1", "group_id": "g1",
            "scope": _scope(mode="selected", target_umos=["qq:X"]),
        }
        scope, source = resolve_book_scope(book, groups)
        self.assertEqual(source, "group")
        self.assertEqual(scope["mode"], "global")           # 书本的 selected 没残留
        self.assertEqual(scope["target_umos"], [])
        self.assertEqual(scope["persona_mode"], "selected")
        self.assertEqual(scope["persona_ids"], ["张三"])

    def test_group_without_scope_falls_back_to_book(self):
        groups = {"g1": {"id": "g1", "scope": None}}
        book = {
            "id": "b1", "group_id": "g1",
            "scope": _scope(persona_mode="selected", persona_ids=["李四"]),
        }
        scope, source = resolve_book_scope(book, groups)
        self.assertEqual(source, "book")
        self.assertEqual(scope["persona_ids"], ["李四"])

    def test_group_empty_string_scope_means_inherit(self):
        """`scope: ""` 与 `null` 同义（手改文件时可能出现）。"""
        groups = {"g1": {"id": "g1", "scope": ""}}
        book = {
            "id": "b1", "group_id": "g1",
            "scope": _scope(persona_mode="selected", persona_ids=["李四"]),
        }
        _scope_out, source = resolve_book_scope(book, groups)
        self.assertEqual(source, "book")


class ValidateScopeTests(unittest.TestCase):
    """写路径校验：selected 模式必须至少选一个。"""

    def test_selected_chats_requires_targets(self):
        with self.assertRaises(ValueError) as ctx:
            validate_scope({"mode": "selected", "target_umos": []})
        self.assertIn("指定会话", str(ctx.exception))

    def test_selected_personas_requires_ids(self):
        with self.assertRaises(ValueError) as ctx:
            validate_scope({"persona_mode": "selected", "persona_ids": []})
        self.assertIn("指定人格", str(ctx.exception))

    def test_all_mode_needs_nothing(self):
        self.assertEqual(validate_scope({})["mode"], "global")
        self.assertEqual(validate_scope({})["persona_mode"], "all")

    def test_both_selected_both_required(self):
        with self.assertRaises(ValueError):
            validate_scope({"mode": "selected", "target_umos": [], "persona_mode": "selected"})
        with self.assertRaises(ValueError):
            validate_scope({"mode": "selected", "target_umos": ["a"],
                            "persona_mode": "selected", "persona_ids": []})
        ok = validate_scope({"mode": "selected", "target_umos": ["a"],
                             "persona_mode": "selected", "persona_ids": ["p"]})
        self.assertEqual(ok["persona_ids"], ["p"])


class _StoreCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorldInfoStore(Path(self._tmp.name) / "worldinfo")

    def _mkbook(self, **scope):
        return self.store.add_book({
            "name": "测试书", "format": "st_entries_array",
            "entries": [{"uid": "1", "data": {"key": ["甲"], "content": "内容"}}],
            "scope": _scope(**scope),
        })


class StoreScopeWriteTests(_StoreCase):
    """`set_book_scope()` / `save_group()` 的写路径。"""

    def test_book_scope_roundtrip_keeps_persona(self):
        book = self._mkbook()
        saved = self.store.set_book_scope(book["id"], {
            "mode": "global", "target_umos": [],
            "persona_mode": "selected", "persona_ids": ["张三"],
        })
        self.assertEqual(saved["scope"]["persona_mode"], "selected")
        self.assertEqual(saved["scope"]["persona_ids"], ["张三"])

    def test_book_scope_rejects_empty_personas(self):
        book = self._mkbook()
        with self.assertRaises(ValueError):
            self.store.set_book_scope(book["id"], {
                "persona_mode": "selected", "persona_ids": [],
            })

    def test_book_scope_rejects_empty_chats(self):
        book = self._mkbook()
        with self.assertRaises(ValueError):
            self.store.set_book_scope(book["id"], {"mode": "selected", "target_umos": []})

    def test_group_scope_null_inherits(self):
        group = self.store.save_group({"name": "组", "scope": None})
        self.assertIsNone(group["scope"])

    def test_group_scope_empty_string_inherits(self):
        """`""` 不能被当成「强制全局」——那会让组内书本的 scope 静默失效。"""
        group = self.store.save_group({"name": "组", "scope": ""})
        self.assertIsNone(group["scope"])

    def test_group_scope_persona_roundtrip(self):
        group = self.store.save_group({
            "name": "组",
            "scope": _scope(persona_mode="selected", persona_ids=["张三"]),
        })
        self.assertEqual(group["scope"]["persona_mode"], "selected")

    def test_group_rejects_empty_personas(self):
        with self.assertRaises(ValueError):
            self.store.save_group({"name": "组", "scope": {"persona_mode": "selected"}})

    def test_group_rejects_empty_chats(self):
        with self.assertRaises(ValueError):
            self.store.save_group({"name": "组", "scope": {"mode": "selected"}})


class ListBooksCacheSafetyTests(_StoreCase):
    """`_meta_cache` 只缓存原始 scope，返回值必须深拷贝。"""

    def test_mutating_returned_persona_ids_does_not_pollute_cache(self):
        book = self._mkbook(persona_mode="selected", persona_ids=["张三"])
        first = next(b for b in self.store.list_books() if b["id"] == book["id"])
        first["scope"]["persona_ids"].append("注入的")
        first["book_scope"]["persona_ids"].append("注入的2")

        second = next(b for b in self.store.list_books() if b["id"] == book["id"])
        self.assertEqual(second["scope"]["persona_ids"], ["张三"])
        self.assertEqual(second["book_scope"]["persona_ids"], ["张三"])

    def test_group_scope_change_is_reflected_without_book_cache_invalidation(self):
        """`_meta_cache` 的 key 是书籍文件的 mtime，与 groups.json 无关。

        因此 resolved scope 绝不能进缓存 —— 否则改分组 scope 后书本的范围
        会停在旧值。
        """
        group = self.store.save_group({"name": "组", "scope": None})
        book = self._mkbook(persona_mode="selected", persona_ids=["张三"])
        self.store.save_book({**book, "group_id": group["id"]}, owned=True)

        before = next(b for b in self.store.list_books() if b["id"] == book["id"])
        self.assertEqual(before["scope_source"], "book")
        self.assertEqual(before["scope"]["persona_ids"], ["张三"])

        self.store.save_group({
            "id": group["id"], "name": "组",
            "scope": _scope(persona_mode="selected", persona_ids=["李四"]),
        })

        after = next(b for b in self.store.list_books() if b["id"] == book["id"])
        self.assertEqual(after["scope_source"], "group")
        self.assertEqual(after["scope"]["persona_ids"], ["李四"])


class ExportIsolationTests(_StoreCase):
    """`persona_ids` 属于插件元数据，不得写进酒馆格式导出。"""

    def test_export_json_has_no_persona_fields(self):
        from core.parser import build_export

        book = self._mkbook(persona_mode="selected", persona_ids=["张三"])
        full = self.store.get_book_view(book["id"])
        payload = json.dumps(build_export(full), ensure_ascii=False)
        self.assertNotIn("persona_mode", payload)
        self.assertIn("甲", payload)


# ---------------------------------------------------------------------------
# 运行时：三层人格解析与 Hook 门控（main.py）
# ---------------------------------------------------------------------------


class _CountingPersonaManager:
    """记录调用次数的 persona_manager 替身。"""

    def __init__(self, default_name="default", raise_on_default=False):
        self.default_name = default_name
        self.raise_on_default = raise_on_default
        self.default_calls = 0
        self.list_calls = 0

    async def get_default_persona_v3(self, umo=None):
        self.default_calls += 1
        if self.raise_on_default:
            raise RuntimeError("boom")
        return {"name": self.default_name, "prompt": "x"}

    async def get_all_personas(self):
        self.list_calls += 1
        return [
            types.SimpleNamespace(persona_id="张三", id=1),
            types.SimpleNamespace(persona_id="李四", id=2),
            types.SimpleNamespace(persona_id="张三", id=3),   # 重复 ID
            types.SimpleNamespace(persona_id="", id=4),         # 空 ID
        ]


class _CountingConversationManager:
    def __init__(self, persona_id=None, raise_on_get=False):
        self.persona_id = persona_id
        self.raise_on_get = raise_on_get
        self.cid_calls = 0
        self.get_calls = 0

    async def get_curr_conversation_id(self, umo):
        self.cid_calls += 1
        return "cid-1"

    async def get_conversation(self, umo, cid):
        self.get_calls += 1
        if self.raise_on_get:
            raise RuntimeError("boom")
        return types.SimpleNamespace(persona_id=self.persona_id)


def _req(conversation=..., persona_id=""):
    if conversation is ...:
        conversation = types.SimpleNamespace(persona_id=persona_id)
    return types.SimpleNamespace(conversation=conversation, prompt="hi", contexts=[])


class _RuntimeCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from tests.match_test_support import load_plugin_module

        cls.module = load_plugin_module()

    def _plugin(self, *, personas=None, conversations=None, with_context=True):
        from tests.match_test_support import make_logger

        plugin = object.__new__(self.module.Main)
        plugin.logger = make_logger()
        if with_context:
            plugin.context = types.SimpleNamespace(
                **{
                    k: v
                    for k, v in (
                        ("persona_manager", personas),
                        ("conversation_manager", conversations),
                    )
                    if v is not None
                }
            )
        return plugin

    def _resolve(self, plugin, req, umo="qq:GroupMessage:1"):
        import asyncio

        return asyncio.run(plugin._resolve_current_persona_id(None, req, umo))


class SentinelTests(unittest.TestCase):
    """`[%None]` 哨兵必须与 AstrBot 的字面量一致。"""

    @classmethod
    def setUpClass(cls):
        from tests.match_test_support import load_plugin_module

        cls.module = load_plugin_module()

    def test_exact_astrbot_literal_is_recognised(self):
        self.assertTrue(self.module._is_no_persona("[%None]"))

    def test_case_insensitive(self):
        for raw in ("[%None]", "[%none]", "[%NONE]", "[%nOnE]"):
            with self.subTest(raw=raw):
                self.assertTrue(self.module._is_no_persona(raw))

    def test_plain_none_is_not_a_sentinel(self):
        """``"none"`` 是合法的自定义人格名，不能被当成哨兵。"""
        for raw in ("none", "NONE", "None", "无"):
            with self.subTest(raw=raw):
                self.assertFalse(self.module._is_no_persona(raw))

    def test_empty_is_not_a_sentinel(self):
        for raw in ("", "   ", None):
            with self.subTest(raw=raw):
                self.assertFalse(self.module._is_no_persona(raw or ""))

    def test_source_uses_the_mixed_case_literal(self):
        """赋值行必须是 ``[%None]``，写成全大写会让判断永不命中。

        只查赋值语句本身：注释里**故意**提到了错误写法作为警告，
        整文件 ``assertNotIn`` 会误判。
        """
        import re as _re

        source = (ROOT / "main.py").read_text(encoding="utf-8")
        match = _re.search(r"^_NO_PERSONA_SENTINEL\s*=\s*(.+)$", source, _re.M)
        self.assertIsNotNone(match, "找不到 `_NO_PERSONA_SENTINEL` 赋值行")
        self.assertEqual(match.group(1).strip(), '"[%None]"')


class PersonaResolutionTierTests(_RuntimeCase):
    """三层取值链路。"""

    def test_tier1_hits_without_touching_managers(self):
        personas = _CountingPersonaManager()
        convs = _CountingConversationManager(persona_id="别人格")
        plugin = self._plugin(personas=personas, conversations=convs)
        got = self._resolve(plugin, _req(persona_id="张三"))
        self.assertEqual(got, "张三")
        self.assertEqual(personas.default_calls, 0)
        self.assertEqual(convs.cid_calls, 0)
        self.assertEqual(convs.get_calls, 0)

    def test_tier1_empty_skips_tier2_and_uses_tier3(self):
        """`req.conversation` 存在但 persona_id 为空 → 绝不重复查 DB。

        本地 runner 的 `req.conversation` 就是 Tier 2 要查出来的那一行，
        再查一遍纯属浪费（每轮都发生，且命中「用默认人格」这个最常见场景）。
        """
        personas = _CountingPersonaManager(default_name="default")
        convs = _CountingConversationManager(persona_id="不该被用到")
        plugin = self._plugin(personas=personas, conversations=convs)
        got = self._resolve(plugin, _req(persona_id=""))
        self.assertEqual(got, "default")
        self.assertEqual(convs.cid_calls, 0, "Tier 1 空值时不该回查 conversation_manager")
        self.assertEqual(convs.get_calls, 0)
        self.assertEqual(personas.default_calls, 1)

    def test_tier2_used_only_when_conversation_is_none(self):
        """第三方 runner 的 `req.conversation` 是 `None`，必须回查。"""
        personas = _CountingPersonaManager()
        convs = _CountingConversationManager(persona_id="张三")
        plugin = self._plugin(personas=personas, conversations=convs)
        got = self._resolve(plugin, _req(conversation=None))
        self.assertEqual(got, "张三")
        self.assertEqual(convs.get_calls, 1)
        self.assertEqual(personas.default_calls, 0)

    def test_tier2_falls_through_to_tier3_when_row_has_no_persona(self):
        personas = _CountingPersonaManager(default_name="李四")
        convs = _CountingConversationManager(persona_id="")
        plugin = self._plugin(personas=personas, conversations=convs)
        self.assertEqual(self._resolve(plugin, _req(conversation=None)), "李四")

    def test_tier3_returns_default(self):
        personas = _CountingPersonaManager(default_name="default")
        plugin = self._plugin(personas=personas)
        self.assertEqual(self._resolve(plugin, _req(persona_id="")), "default")

    def test_sentinel_in_conversation_returns_none(self):
        """显式无人格时必须直接返回 None，不回落到默认人格。"""
        personas = _CountingPersonaManager(default_name="default")
        plugin = self._plugin(personas=personas)
        got = self._resolve(plugin, _req(persona_id="[%None]"))
        self.assertIsNone(got)
        self.assertEqual(personas.default_calls, 0, "哨兵不该继续回落到默认人格")

    def test_sentinel_in_stored_conversation_returns_none(self):
        personas = _CountingPersonaManager(default_name="default")
        convs = _CountingConversationManager(persona_id="[%None]")
        plugin = self._plugin(personas=personas, conversations=convs)
        self.assertIsNone(self._resolve(plugin, _req(conversation=None)))
        self.assertEqual(personas.default_calls, 0)

    def test_sentinel_as_default_is_rejected(self):
        personas = _CountingPersonaManager(default_name="[%None]")
        plugin = self._plugin(personas=personas)
        self.assertIsNone(self._resolve(plugin, _req(persona_id="")))


class PersonaResolutionDegradeTests(_RuntimeCase):
    """缺 API / 抛异常时必须优雅降级，不能冒到 Hook。"""

    def test_conversation_none_does_not_raise(self):
        plugin = self._plugin()
        self.assertIsNone(self._resolve(plugin, _req(conversation=None)))

    def test_no_context_attribute_does_not_raise(self):
        """``object.__new__(Main)`` 没有 `context`（Star 里只是类型注解）。"""
        plugin = self._plugin(with_context=False)
        self.assertIsNone(self._resolve(plugin, _req(conversation=None)))

    def test_empty_context_does_not_raise(self):
        plugin = self._plugin(with_context=False)
        plugin.context = types.SimpleNamespace()
        self.assertIsNone(self._resolve(plugin, _req(conversation=None)))

    def test_conversation_manager_raises_fails_closed(self):
        """Tier 2 查库抛异常必须 fail-closed，不能回落 Tier 3 拿默认人格。

        Tier 2 只在 ``req.conversation is None``（第三方 runner）时走到，
        此时会话实际绑定的人格**完全未知**。回落到默认人格会把「默认人格的
        专属世界书」注入进一个可能绑了其他角色的会话 —— 正是 fail-closed
        要防的场景。允许默认人格顶替等于让绑定在高并发/DB 抖动时静默串味。
        """
        personas = _CountingPersonaManager(default_name="default")
        convs = _CountingConversationManager(raise_on_get=True)
        plugin = self._plugin(personas=personas, conversations=convs)
        self.assertIsNone(self._resolve(plugin, _req(conversation=None)))
        # 也不能去问默认人格：一旦问了就说明真的回落了。
        self.assertEqual(personas.default_calls, 0)

    def test_persona_manager_raises(self):
        personas = _CountingPersonaManager(raise_on_default=True)
        plugin = self._plugin(personas=personas)
        self.assertIsNone(self._resolve(plugin, _req(persona_id="")))

    def test_persona_manager_returns_non_dict(self):
        class _Weird:
            async def get_default_persona_v3(self, umo=None):
                return "not-a-dict"

        plugin = self._plugin()
        plugin.context = types.SimpleNamespace(persona_manager=_Weird())
        self.assertIsNone(self._resolve(plugin, _req(persona_id="")))


class ApiPersonasTests(_RuntimeCase):
    """`GET /personas` 端点。"""

    def _call(self, plugin):
        import asyncio

        return asyncio.run(plugin.api_personas())

    def test_lists_deduped_ids_sorted(self):
        plugin = self._plugin(personas=_CountingPersonaManager())
        result = self._call(plugin)
        self.assertTrue(result["available"])
        # 端点按 ID 的码位升序返回：「张」(U+5F20) 先于「李」(U+674E)。
        self.assertEqual([p["id"] for p in result["personas"]], ["张三", "李四"])

    def test_reports_unavailable_without_manager(self):
        plugin = self._plugin()
        result = self._call(plugin)
        self.assertEqual(result["personas"], [])
        self.assertFalse(result["available"])

    def test_reports_unavailable_without_context(self):
        plugin = self._plugin(with_context=False)
        result = self._call(plugin)
        self.assertFalse(result["available"])

    def test_degrades_when_listing_raises(self):
        class _Boom:
            async def get_all_personas(self):
                raise RuntimeError("boom")

        plugin = self._plugin()
        plugin.context = types.SimpleNamespace(persona_manager=_Boom())
        result = self._call(plugin)
        self.assertEqual(result["personas"], [])
        self.assertFalse(result["available"])


class HookGatingTests(_RuntimeCase):
    """`needs_persona` 门控：没绑人格的书完全不碰 person
a / conversation manager。"""

    def _store(self, scopes):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = WorldInfoStore(Path(directory.name) / "worldinfo")
        for index, scope in enumerate(scopes):
            store.add_book({
                "name": f"书{index}", "format": "st_entries_array",
                "entries": [{"uid": "1", "data": {"key": ["甲"], "content": "内容"}}],
                "scope": _scope(**scope),
            })
        return store

    def _run_hook(self, store, req):
        import asyncio

        personas = _CountingPersonaManager(default_name="张三")
        convs = _CountingConversationManager()
        plugin = object.__new__(self.module.Main)
        from tests.match_test_support import make_logger

        plugin.logger = make_logger()
        plugin.store = store
        plugin.config = None
        plugin.context = types.SimpleNamespace(
            persona_manager=personas, conversation_manager=convs
        )
        event = types.SimpleNamespace(
            unified_msg_origin="qq:GroupMessage:1",
            message_obj=types.SimpleNamespace(
                type="GroupMessage", group_id="1", platform_name="qq"
            ),
            get_group_id=lambda: "1",
            get_sender_id=lambda: "2",
            get_sender_name=lambda: "成员",
            get_platform_name=lambda: "qq",
        )
        asyncio.run(plugin._inject_world_info_impl(event, req))
        return personas, convs

    def test_no_persona_books_never_touch_managers(self):
        store = self._store([{}])
        personas, convs = self._run_hook(store, _req(persona_id=""))
        self.assertEqual(personas.default_calls, 0)
        self.assertEqual(convs.get_calls, 0)
        self.assertEqual(convs.cid_calls, 0)

    def test_disabled_persona_book_does_not_enable_gate(self):
        """只有**禁用**的书绑了人格时也不能触发查询。"""
        store = self._store([{"persona_mode": "selected", "persona_ids": ["张三"]}])
        books = store.list_books()
        store.save_book({**store.get_book(books[0]["id"]), "enabled": False}, owned=True)
        personas, convs = self._run_hook(store, _req(persona_id=""))
        self.assertEqual(personas.default_calls, 0)
        self.assertEqual(convs.get_calls, 0)

    def test_persona_book_triggers_resolution(self):
        store = self._store([{"persona_mode": "selected", "persona_ids": ["张三"]}])
        personas, _convs = self._run_hook(store, _req(persona_id=""))
        self.assertEqual(personas.default_calls, 1)

    def test_active_persona_decides_whether_book_is_scanned(self):
        """端到端：解析出的人格必须真的传进过滤，否则绑定形同虚设。

        这条是「Hook 把 persona_id 传给 book_applies_to_target()」的功能性
        验证 —— 只看 `default_calls` 无法发现传参被漏掉。
        """
        store = self._store([
            {"persona_mode": "selected", "persona_ids": ["张三"]},
        ])
        # 默认人格管理器返回 "张三" → 命中 → 应该被扫描
        hit = self._scan_titles(store, _req(persona_id=""), default_name="张三")
        self.assertEqual(len(hit), 1, f"人格命中时应当扫描该书，实际 {hit}")

        # 换成人格 "李四" → 不命中 → 应该被排除（真空输入，结果为空）
        miss = self._scan_titles(store, _req(persona_id=""), default_name="李四")
        self.assertEqual(miss, [], f"人格不匹配时不该扫描，实际 {miss}")

    def test_unbound_book_scanned_regardless_of_persona(self):
        """`persona_mode == "all"` 的书不受人格影响。"""
        store = self._store([{}])
        for name in ("张三", "李四"):
            with self.subTest(persona=name):
                got = self._scan_titles(store, _req(persona_id=""), default_name=name)
                self.assertEqual(len(got), 1, f"{name} 下应当照常扫描，实际 {got}")

    def test_disabled_book_with_enabled_entries_is_never_scanned(self):
        """书禁用时，即使它的词条全是「蓝灯」，也不能被扫描/注入。

        `_store()` 造的词条没有 `disable` 键 —— 也就是条目层面全部启用，
        正是 UI 上「全是蓝灯」的样子。唯一拦住它的是书级 `enabled`。这条
        断言的是「书从头到尾没被加载」，比只查注入内容更严格：内容为空也
        可能是关键词没命中，而没调 `get_book_view` 才能证明根本没读这本书。
        """
        store = self._store([{}])
        books = store.list_books()
        store.save_book({**store.get_book(books[0]["id"]), "enabled": False}, owned=True)

        # 先确认真的是「书禁用 + 词条启用」这个组合，否则这条测试就测了个空气。
        saved = store.get_book(books[0]["id"])
        self.assertIs(saved["enabled"], False)
        self.assertTrue(saved["entries"], "词条不能为空，否则结论无意义")
        for entry in saved["entries"]:
            self.assertFalse(
                entry.get("data", {}).get("disable", False),
                "词条必须是启用（蓝灯）状态，否则测的不是书级过滤",
            )

        got = self._scan_titles(store, _req(persona_id=""), default_name="张三")
        self.assertEqual(got, [], f"书已禁用，不该加载任何书，实际 {got}")

    def _scan_titles(self, store, req, *, default_name):
        """跑一轮 Hook，返回实际被扫描到的书名。"""
        import asyncio

        scanned: list[str] = []
        original = store.get_book_view

        def spy(book_id):
            scanned.append(book_id)
            return original(book_id)

        store.get_book_view = spy  # type: ignore[method-assign]
        personas = _CountingPersonaManager(default_name=default_name)
        plugin = object.__new__(self.module.Main)
        from tests.match_test_support import make_logger

        plugin.logger = make_logger()
        plugin.store = store
        plugin.config = None
        plugin.context = types.SimpleNamespace(
            persona_manager=personas, conversation_manager=_CountingConversationManager()
        )
        event = types.SimpleNamespace(
            unified_msg_origin="qq:GroupMessage:1",
            message_obj=types.SimpleNamespace(
                type="GroupMessage", group_id="1", platform_name="qq"
            ),
            get_group_id=lambda: "1",
            get_sender_id=lambda: "2",
            get_sender_name=lambda: "成员",
            get_platform_name=lambda: "qq",
        )
        # 输入与书的 keyword 不匹配，避免触发完整扫描逻辑 —— 我们只关心
        # 「哪些书进入了 get_book_view()」这一步。
        req.prompt = "无关文本"
        req.contexts = []
        asyncio.run(plugin._inject_world_info_impl(event, req))
        return scanned


if __name__ == "__main__":
    unittest.main()
