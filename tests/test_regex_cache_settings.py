"""可配置正则编译缓存（``regex_cache_size``）的回归测试。

背景：``core.matcher`` 原先写死 ``@functools.lru_cache(maxsize=4096)``。
实测 38 本中文世界书共 2710 本 / 9018 条 / **5254 个去重 pattern** 时，
4096 的容量装不下工作集，反复抖动：

    maxsize=4096   3109.6 ms  misses=10398  hits=195    命中率 1.8%
    maxsize=8192   1632.1 ms  misses=5254   hits=5339   命中率 50.4%
    maxsize=16384  1594.3 ms  misses=5254   hits=5339   命中率 50.4%

于是把它做成可配项。三条不变量必须同时成立，否则「用户改了设置」和「实际
生效的缓存」会脱节：

1. ``functools.lru_cache`` 的 ``maxsize`` 创建后不可变，改配置必须**重新装饰**；
2. 调用点必须靠模块级名字在运行时解析（不能 ``from ... import`` 出别名，
   否则旧闭包被钉死，热更新静默失效）；
3. ``storage._normalize_settings()`` 与 ``matcher._clamp_regex_cache_size()``
   必须同口径，否则「存进去的值」和「实际用的值」不同。
"""
from __future__ import annotations

import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

from core import matcher
from core.storage import DEFAULT_SETTINGS, WorldInfoStore

ROOT = Path(__file__).resolve().parents[1]


def _schema_copy(schema: dict, key: str) -> str:
    """一个配置项对用户可见的**全部文案**：``description`` + ``hint``。

    AstrBot 官方口径把两者分开：``description`` 是加粗标题（一句话），
    ``hint`` 是下方说明（``obvious_hint: true`` 时才直接显示，否则藏在问号里）。
    所以「设置页有没有讲清楚 X」必须看两者并集，只看 description 会误判。
    """
    entry = schema.get(key) or {}
    parts = [str(entry.get("description") or ""), str(entry.get("hint") or "")]
    return "\n".join(part for part in parts if part)


class ClampTableTests(unittest.TestCase):
    """``_clamp_regex_cache_size``：零依赖的纯函数，先把口径钉死。"""

    def test_effective_range_matches_documented_bounds(self):
        self.assertEqual(matcher.REGEX_CACHE_MIN, 512)
        # 32768 × 2：内存宽裕的机器可以再翻一倍
        self.assertEqual(matcher.REGEX_CACHE_MAX, 65536)
        self.assertEqual(matcher.REGEX_CACHE_DEFAULT, 8192)
        self.assertLess(matcher.REGEX_CACHE_MIN, matcher.REGEX_CACHE_DEFAULT)
        self.assertLess(matcher.REGEX_CACHE_DEFAULT, matcher.REGEX_CACHE_MAX)

    def test_valid_values_pass_through(self):
        for raw in (512, 1024, 4096, 8192, 16384, 32768, 65536):
            with self.subTest(raw=raw):
                self.assertEqual(matcher._clamp_regex_cache_size(raw), raw)

    def test_below_floor_falls_back_to_default_not_floor(self):
        """低于下界回退**默认值**，与四个既有数值配置同口径。

        夹到 512 是另一种语义（「你至少能用 512」），但用户手误打 ``1``
        时想表达的不是「给我最小缓存」，而是「这个字段别管了」。
        """
        for raw in (-1, 0, 1, 100, 511):
            with self.subTest(raw=raw):
                self.assertEqual(
                    matcher._clamp_regex_cache_size(raw), matcher.REGEX_CACHE_DEFAULT
                )

    def test_above_ceiling_is_truncated_to_ceiling(self):
        """上界截断而不是回退默认：``999999`` 的意图明确（「我要最大」）。"""
        for raw in (65537, 100_000, 999_999, 10**9):
            with self.subTest(raw=raw):
                self.assertEqual(
                    matcher._clamp_regex_cache_size(raw), matcher.REGEX_CACHE_MAX
                )

    def test_dirty_types_fall_back_to_default(self):
        for bad in (None, "abc", "8192", [], {}, float("nan"), float("inf")):
            with self.subTest(bad=bad):
                self.assertEqual(
                    matcher._clamp_regex_cache_size(bad), matcher.REGEX_CACHE_DEFAULT
                )

    def test_bool_is_not_an_int(self):
        """``True == 1``，不专门挡掉会静默变成「低于下界 → 默认」。"""
        for bad in (True, False):
            with self.subTest(bad=bad):
                self.assertEqual(
                    matcher._clamp_regex_cache_size(bad), matcher.REGEX_CACHE_DEFAULT
                )

    def test_float_values_are_truncated(self):
        self.assertEqual(matcher._clamp_regex_cache_size(8192.9), 8192)
        self.assertEqual(matcher._clamp_regex_cache_size(4096.0), 4096)


class HotReloadTests(unittest.TestCase):
    """``configure_regex_cache()`` 必须真的换掉缓存对象。"""

    def setUp(self):
        # 每个用例结束后恢复默认，避免污染其他测试文件的 cache_info 断言。
        self.addCleanup(matcher.configure_regex_cache, matcher.REGEX_CACHE_DEFAULT)

    def test_configure_returns_effective_value(self):
        self.assertEqual(matcher.configure_regex_cache(16384), 16384)
        self.assertEqual(matcher.configure_regex_cache(1), 8192)
        self.assertEqual(matcher.configure_regex_cache(999_999), 65536)

    def test_cache_info_maxsize_follows_configuration(self):
        for size in (512, 8192, 32768, 65536):
            with self.subTest(size=size):
                matcher.configure_regex_cache(size)
                self.assertEqual(matcher.regex_cache_info()["maxsize"], size)

    def test_reconfiguration_actually_drops_old_entries(self):
        """旧缓存必须被丢掉，否则「降容量」只是换了个计数外衣。"""
        matcher.configure_regex_cache(65536)
        matcher._compile_cached_regex("__hot_reload_probe__", 0)
        self.assertEqual(matcher.regex_cache_info()["size"], 1)

        matcher.configure_regex_cache(512)
        info = matcher.regex_cache_info()
        self.assertEqual(info["maxsize"], 512)
        self.assertEqual(info["size"], 0, "重新装饰后仍带着旧条目")
        self.assertEqual(info["hits"], 0)
        self.assertEqual(info["misses"], 0)

    def test_same_value_is_a_noop(self):
        matcher.configure_regex_cache(8192)
        matcher._compile_cached_regex("__noop_probe__", 0)
        before = matcher.regex_cache_info()
        self.assertEqual(matcher.configure_regex_cache(8192), 8192)
        after = matcher.regex_cache_info()
        # 没有重建 → 计数器保留
        self.assertEqual(after["size"], before["size"])
        self.assertEqual(after["misses"], before["misses"])

    def test_call_sites_resolve_the_name_at_runtime(self):
        """``_matches_one()`` 里必须是模块级名字调用。

        如果哪天有人写 ``from .matcher import _compile_cached_regex`` 或把它
        当默认参数捕获，热更新会静默失效 —— 配置改了，真正跑的仍是旧缓存。
        用 AST 锁结构：这个名字只允许在模块级与 ``configure_regex_cache()``
        里被**赋值**两次，其余全是读取。
        """
        import ast

        source = (ROOT / "core" / "matcher.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        loads, stores = [], []
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "_compile_cached_regex":
                (stores if isinstance(node.ctx, ast.Store) else loads).append(node.lineno)
        self.assertEqual(
            len(stores), 2,
            f"被赋值的行号应当只有模块级与 configure_regex_cache 两处：{stores}",
        )
        self.assertGreaterEqual(len(loads), 2, f"调用点不足 2 处：{loads}")
        # 写死的 lru_cache 装饰器必须已经消失，否则改设置不会生效。
        self.assertNotIn("@functools.lru_cache(", source)
        # 不允许在 import 处被别名掉。
        self.assertNotRegex(source, r"^\s*import\s+_compile_cached_regex", )

    def test_old_cache_object_is_collected(self):
        """真换值后旧缓存必须能被 GC 回收 —— 否则每保存一次设置就泄漏一整个缓存。

        注意不能用「configure 回同一个值」来测：那是 no-op，旧对象仍是当前对象，
        会假装泄漏。
        """
        import gc
        import weakref

        matcher.configure_regex_cache(8192)
        for i in range(200):
            matcher._compile_cached_regex(f"__leak_probe_{i}__", 0)
        old = matcher._compile_cached_regex
        ref = weakref.ref(old)
        del old
        matcher.configure_regex_cache(16384)   # 真的换值
        gc.collect()
        self.assertIsNone(ref(), "旧缓存对象仍被引用，每次改容量都会泄漏一份")

    def test_results_stable_across_repeated_resizes(self):
        """换容量只影响缓存命中，绝不能影响匹配结果。"""
        entry = {"key": ["回响", "张三"], "content": "x", "disable": False}
        text = "回响了，张三出现了"
        baseline = matcher.entry_matches(entry, text)
        self.assertTrue(baseline[0])
        for i in range(40):
            matcher.configure_regex_cache(512 if i % 3 else 65536)
            self.assertEqual(matcher.entry_matches(entry, text), baseline)

    def test_matching_still_works_after_resize(self):
        matcher.configure_regex_cache(512)
        entry = {"key": ["共鸣"], "content": "示例", "disable": False}
        for _ in range(3):
            matched, score, hits = matcher.entry_matches(entry, "共鸣了")
            self.assertTrue(matched)
            self.assertGreater(score, 0)

    def test_regex_cache_info_shape(self):
        info = matcher.regex_cache_info()
        for key in ("maxsize", "size", "hits", "misses", "min", "max", "default"):
            with self.subTest(key=key):
                self.assertIn(key, info)


class StorageAgreementTests(unittest.TestCase):
    """``storage`` 自己夹一遍（不能反向依赖 matcher），口径必须一致。"""

    def _store(self) -> WorldInfoStore:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return WorldInfoStore(Path(directory.name) / "worldinfo")

    def test_default_settings_ships_the_matcher_default(self):
        self.assertIn("regex_cache_size", DEFAULT_SETTINGS)
        self.assertEqual(
            DEFAULT_SETTINGS["regex_cache_size"], matcher.REGEX_CACHE_DEFAULT
        )

    def test_storage_and_matcher_agree_on_every_probe(self):
        store = self._store()
        probes = [
            512, 1024, 4096, 8192, 16384, 32768, 65536,
            1, 100, 511, -1, 0, 65537, 999_999,
            None, "abc", True, False, float("nan"),
        ]
        for raw in probes:
            with self.subTest(raw=raw):
                saved = store.save_settings({"regex_cache_size": raw})["regex_cache_size"]
                self.assertEqual(saved, matcher._clamp_regex_cache_size(raw))
                self.assertIsInstance(saved, int)

    def test_bad_values_do_not_raise(self):
        """``_normalize_settings()`` 用到了 ``math.isfinite``；
        ``core/storage.py`` 缺 ``import math`` 时这里会 NameError。"""
        store = self._store()
        for bad in (float("nan"), float("inf"), float("-inf"), "abc", None, []):
            with self.subTest(bad=bad):
                self.assertEqual(
                    store.save_settings({"regex_cache_size": bad})["regex_cache_size"], 8192
                )

    def test_missing_key_falls_back_to_default(self):
        store = self._store()
        self.assertEqual(store.get_settings()["regex_cache_size"], 8192)


class SchemaAndApiTests(unittest.TestCase):
    """``_conf_schema.json`` 与 WebUI 写接口。"""

    @classmethod
    def setUpClass(cls):
        cls.schema = json.loads(
            (ROOT / "_conf_schema.json").read_text(encoding="utf-8")
        )
        from tests.match_test_support import load_plugin_module

        cls.module = load_plugin_module()

    def test_schema_entry_exists_and_matches_defaults(self):
        self.assertIn("regex_cache_size", self.schema)
        entry = self.schema["regex_cache_size"]
        self.assertEqual(entry["type"], "int")
        self.assertEqual(entry["default"], matcher.REGEX_CACHE_DEFAULT)

    def test_schema_description_states_bounds_and_memory_cost(self):
        text = _schema_copy(self.schema, "regex_cache_size")
        # 用户写不出「填多少合适」，所以描述里必须有范围 + 内存换算。
        for needle in ("512", "65536", "8192", "16 MB", "不影响", "立即生效"):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)

    def test_budget_description_maps_to_model_context(self):
        """用户明确要求：设置页要说明预算对应多少上下文的模型。

        用户要求的档位是 32K / 64K / 128K / 256K / 1M —— 覆盖到百万级上下文，
        而不是只写到 64k 就停。
        """
        text = _schema_copy(self.schema, "budget_chars")
        for needle in ("token", "字符", "32K", "64K", "128K", "256K", "1M"):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)

    def test_settings_copy_has_no_benchmark_numbers(self):
        """设置页不是基准报告。

        用户明确要求把「实测某本 12 本…145 条 / 23479 字」和「38 本 / 5254 个去重
        关键词 / 3110 ms → 1632 ms」这类环境相关数字从设置文案里拿掉：它们只对
        本机那份语料成立，写进配置页会让别人误以为是自己机器上的预期值。
        实测数据保留在 CHANGELOG 与 COMPATIBILITY 里。

        注意：这里只列**数字**，不列真实世界书名或真机人格名。那些名字本身也不该
        出现在任何随包文件里（规则见 ``dev/docs/DEVELOPMENT.md``），把它们当断言
        字面量反而会把名字带进发布包。
        """
        for key in ("budget_chars", "scan_depth", "regex_cache_size"):
            text = _schema_copy(self.schema, key)
            for needle in ("实测", "5254", "3110", "1632", "23479", "57357"):
                with self.subTest(key=key, needle=needle):
                    self.assertNotIn(needle, text)

    def test_scan_depth_description_explains_slot_semantics(self):
        text = _schema_copy(self.schema, "scan_depth")
        self.assertIn("轮", text)
        self.assertIn("消息", text)

    def test_validate_rejects_non_integer(self):
        for bad in ("8192", 8192.5, True, [], {}):
            with self.subTest(bad=bad):
                self.assertNotEqual(
                    self.module._validate_settings_payload({"regex_cache_size": bad}), ""
                )

    def test_validate_accepts_out_of_range_integers(self):
        """越界交给夹取，不拒绝 —— 拒绝会让用户对着一个无害的值改不回去。"""
        for value in (1, 0, -1, 999_999, 65536):
            with self.subTest(value=value):
                self.assertEqual(
                    self.module._validate_settings_payload({"regex_cache_size": value}), ""
                )

    def test_validate_accepts_none(self):
        self.assertEqual(
            self.module._validate_settings_payload({"regex_cache_size": None}), ""
        )


class PluginWiringTests(unittest.TestCase):
    """``_write_config_settings()`` 是启动初始化与 WebUI 保存的唯一汇合点。"""

    @classmethod
    def setUpClass(cls):
        from tests.match_test_support import PACKAGE_NAME, load_plugin_module

        cls.module = load_plugin_module()
        # 插件是以 ``<PACKAGE_NAME>.core.matcher`` 另行导入的**另一个模块实例**，
        # 和测试顶部的 ``core.matcher`` 不共享全局变量。断言必须对着插件真正
        # 用的那一个，否则「测试绿、线上不生效」。
        cls.plugin_matcher = sys.modules[f"{PACKAGE_NAME}.core.matcher"]
        assert cls.plugin_matcher is not matcher, (
            "插件应当以独立包名导入，这里不共享全局变量"
        )

    def setUp(self):
        from tests.match_test_support import make_logger

        self.addCleanup(
            self.plugin_matcher.configure_regex_cache, matcher.REGEX_CACHE_DEFAULT
        )
        self.plugin = object.__new__(self.module.Main)
        self.plugin.logger = make_logger()
        self.plugin.config = None

    def test_write_config_settings_applies_cache_size(self):
        self.plugin._write_config_settings({"regex_cache_size": 32768})
        self.assertEqual(self.plugin_matcher.regex_cache_info()["maxsize"], 32768)

    def test_write_config_settings_applies_even_without_native_config(self):
        """``config is None`` 不能提前 return，否则 API 保存路径永远不生效。"""
        self.plugin.config = None
        self.plugin._write_config_settings({"regex_cache_size": 512})
        self.assertEqual(self.plugin_matcher.regex_cache_info()["maxsize"], 512)

    def test_broken_value_does_not_break_settings_save(self):
        self.plugin._write_config_settings({"regex_cache_size": object()})
        self.assertEqual(
            self.plugin_matcher.regex_cache_info()["maxsize"], matcher.REGEX_CACHE_DEFAULT
        )

    def test_damaged_settings_branch_still_applies_runtime_switch(self):
        """``settings.json`` 损坏时初始化会提前 return，不走
        ``_write_config_settings()``；运行时开关若跟着漏掉，用户明明在原生配置里
        设了 32768，启动后跑的还是模块默认 8192。
        """
        import tempfile
        from pathlib import Path

        from tests.match_test_support import make_logger

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = self.module.WorldInfoStore(
            Path(directory.name) / "worldinfo", logger=make_logger()
        )
        store.root.mkdir(parents=True, exist_ok=True)
        (store.root / "settings.json").write_text("{ broken", encoding="utf-8")

        self.plugin.store = store
        self.plugin.config = None
        self.plugin._config_settings = lambda: {
            "regex_cache_size": 32768,
            "scan_depth": 3,
        }
        self.plugin._initialize_settings_config()

        self.assertTrue(store.is_damaged_settings())
        self.assertEqual(self.plugin_matcher.regex_cache_info()["maxsize"], 32768)

    def test_runtime_apply_is_wired_into_main_entry_points(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("configure_regex_cache", source)
        self.assertIn("self._apply_runtime_settings(settings)", source)


class FrontendSourceTests(unittest.TestCase):
    """前端没有 DOM 环境，只能锁源码结构。"""

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "views" / "worldinfo" / "app.js").read_text(encoding="utf-8")
        cls.i18n = (ROOT / "views" / "worldinfo" / "i18n.js").read_text(encoding="utf-8")

    def test_settings_modal_renders_the_field(self):
        # 改卡片版式后 num() 多了 hint 参数，下界仍是第 3 个位置参数。
        self.assertIn(
            'num("regex_cache_size", T("settings.regexCache"), 512, T("settings.regexCacheHint"))',
            self.js,
        )

    def test_number_inputs_bind_min_to_the_parameter(self):
        """``ctlNum()`` 写了 ``min`` 参数，但若模板里仍硬编码 ``min="0"``，
        传进去的 512 就是死参数 —— 浏览器照样允许减到 0。

        💡 不能用 ``[^`]*`` 取模板串：里面嵌套了 ``max != null ? ` max=...` ``，
        那个内层反引号会提前结束匹配。
        """
        start = self.js.index("const ctlNum =")
        segment = self.js[start : start + 400]
        self.assertIn('min="${min}"', segment)
        self.assertNotIn('min="0"', segment)

    def test_settings_modal_saves_the_field(self):
        self.assertIn("payload.regex_cache_size", self.js)

    def test_empty_input_keeps_previous_value(self):
        """``Number("") === 0``，直接 ``|| 0`` 会把空输入变成 0 再被夹回 8192，
        用户看到的是「填了没生效」。"""
        self.assertNotIn('payload.regex_cache_size = Number(', self.js)
        self.assertIn('regexRaw !== ""', self.js)

    def test_hints_are_rendered_for_the_three_knobs(self):
        for key in ("settings.scanDepthHint", "settings.budgetHint", "settings.regexCacheHint"):
            with self.subTest(key=key):
                self.assertIn(f'T("{key}")', self.js)

    def test_both_locales_define_the_new_strings(self):
        for key in (
            "settings.regexCache",
            "settings.scanDepthHint",
            "settings.budgetHint",
            "settings.regexCacheHint",
        ):
            with self.subTest(key=key):
                self.assertGreaterEqual(
                    self.i18n.count(f'"{key}"'), 2,
                    f"{key} 至少要有 zh-CN 与 en-US 两份词条",
                )

    def test_cache_size_is_not_a_match_test_override(self):
        """它不影响匹配结果，塞进匹配测试面板只会让人误以为结果会变。"""
        source = self.js
        block = re.search(r"const MT_OVERRIDES = \[(.*?)\n  \];", source, re.S)
        self.assertIsNotNone(block)
        self.assertNotIn("regex_cache_size", block.group(1))


if __name__ == "__main__":
    unittest.main()
