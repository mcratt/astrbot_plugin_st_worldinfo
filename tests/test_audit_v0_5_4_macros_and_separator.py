"""第二批（0.5.4）：ST ``\\x01`` 消息分隔符 + ``{{user}}`` / ``{{char}}`` 宏。

对应 `dev/docs/archive/st_worldinfo_gap_roadmap_v0_5_0_v5.md` 第二批。本文件锁住 8 个
必守点，每一条都对应一次「改错了会静默出错」的具体位置：

* **J1** 面板用**单段**字符串模拟分隔符，绝不 ``splitlines()``。走
  ``splitlines()`` 会把一段用户输入伪装成多条消息，``_candidate_text()`` 的
  ``segments[-depth:]`` 随后静默截掉前面的行 —— 表现为「第 1 行的关键词不命中」。
* **J3** ``entry_matches`` 里**两处** ``secondary_hits`` 都要传宏。只改主键那处
  是典型漏项：AND ANY / AND ALL 的选择性条件会拿未展开的键去比对。
* **J5** ``scan_worldbooks`` 主循环要传宏。
* **新增②** ``min_activations`` 补扫循环那处 ``entry_matches`` 也要传宏。
* **M1** ``_candidate_text`` 的 4 位置参数签名不得改变（有 monkeypatch 测试），
  ``use_st_separator`` 作为末位默认参数加在 ``build_scan_segments()`` 上。
* **M2** ``expand_basic_macros`` 放在 ``core/parser.py``，避免 matcher ⇄ runtime
  循环导入。
* **M8** 只给**非空**段加 ``\\x01``，空槽位恒为 ``""``（P1-2 槽位语义）。
* **新增①** 后端白名单（``MATCH_TEST_BOOL_OVERRIDES``）与前端 ``MT_OVERRIDES``
  结构性一致 —— 由 ``test_audit_v0_5_1_fixes.py`` 的双向断言守，本文件只补
  「两个新键确实被接受」。
"""
import pathlib
import random
import re
import unittest

from core.matcher import entry_matches, match_keys, scan_worldbooks
from core.parser import expand_basic_macros
from core.runtime import build_scan_segments
from core.storage import DEFAULT_SETTINGS, WorldInfoStore

from tests.match_test_support import load_plugin_module

ROOT = pathlib.Path(__file__).resolve().parents[1]

SEP = "\x01"


def _plugin_main():
    return load_plugin_module()


def _book(entries, book_id="b1"):
    return {
        "id": book_id,
        "name": book_id,
        "enabled": True,
        "format": "st",
        "entries": [{"uid": str(i), "data": d} for i, d in enumerate(entries)],
    }


def _scan(entries, segments, **kwargs):
    kwargs.setdefault("rng", random.Random(1))
    return scan_worldbooks([_book(entries)], segments, **kwargs)


def _activated_uids(result):
    return [str(item.get("uid")) for item in result["activated"]]


# ---------------------------------------------------------------------------
# expand_basic_macros —— M2（放在 parser）
# ---------------------------------------------------------------------------


class ExpandBasicMacrosTests(unittest.TestCase):
    def test_lives_in_parser_module(self):
        # M2：必须在 parser，不能在 matcher / runtime —— 否则 matcher 与
        # runtime 会因为「两边都要用它」而形成循环导入。
        import core.parser as parser_mod

        self.assertTrue(callable(parser_mod.expand_basic_macros))

    def test_replaces_both_tokens(self):
        self.assertEqual(
            expand_basic_macros("{{user}} meets {{char}}", user_name="A", char_name="B"),
            "A meets B",
        )

    def test_is_case_insensitive(self):
        self.assertEqual(
            expand_basic_macros("{{USER}}/{{Char}}", user_name="A", char_name="B"),
            "A/B",
        )

    def test_empty_name_keeps_token_verbatim(self):
        # 空名换成空串会让关键词变成 ""，那会匹配任何文本。
        self.assertEqual(expand_basic_macros("{{user}}/{{char}}", user_name="A"), "A/{{char}}")
        self.assertEqual(expand_basic_macros("{{char}}"), "{{char}}")

    def test_substitution_is_not_rescanned(self):
        # 链式 str.replace 会把 A 里含的 {{char}} 再展开一次；re.sub 不会。
        self.assertEqual(
            expand_basic_macros("{{user}}", user_name="{{char}}", char_name="B"),
            "{{char}}",
        )

    def test_unknown_macro_untouched(self):
        self.assertEqual(
            expand_basic_macros("{{random}} {{time}}", user_name="A", char_name="B"),
            "{{random}} {{time}}",
        )

    def test_regex_escape_used_for_regex_keys(self):
        # 昵称里的 ( ) 不转义会让正则编译失败或语义跑偏。
        out = expand_basic_macros("^{{char}}", char_name="A.B", escape_for_regex=True)
        self.assertEqual(out, r"^A\.B")
        self.assertIsNotNone(re.search(out, "A.B"))

    def test_plain_expansion_adds_no_backslashes(self):
        # 正文展开必须不加反斜杠，否则用户会看到 "\A\.B"。
        out = expand_basic_macros("{{char}}", char_name="A.B")
        self.assertEqual(out, "A.B")

    def test_fast_path_when_no_brace(self):
        # 没有 "{{" 时必须原样返回同一对象（避免每次匹配都跑正则）。
        text = "no macros here"
        self.assertIs(expand_basic_macros(text, user_name="A"), text)


# ---------------------------------------------------------------------------
# match_keys —— 命中后返回**原始键**
# ---------------------------------------------------------------------------


class MatchKeysMacroTests(unittest.TestCase):
    def test_expands_before_matching_but_returns_raw_key(self):
        hits = match_keys(["{{char}} speaking"], "Exia speaking now", macro_char="Exia")
        # 返回原始键：面板要展示用户写的那一串。
        self.assertEqual(hits, ["{{char}} speaking"])

    def test_no_macro_args_means_literal_match(self):
        # 默认（空宏）= 完全不展开，与加参数前逐字一致。
        self.assertEqual(match_keys(["{{char}} speaking"], "Exia speaking"), [])
        self.assertEqual(match_keys(["{{char}}"], "{{char}}"), ["{{char}}"])

    def test_regex_key_with_macro(self):
        # 正则形态必须转义宏值，否则 "A.B" 里的 "." 会变成通配符。
        self.assertEqual(match_keys([r"/^{{char}}/"], "A.B rest", macro_char="A.B"), [r"/^{{char}}/"])
        self.assertEqual(match_keys([r"/^{{char}}/"], "AXB rest", macro_char="A.B"), [])

    def test_literal_key_cannot_become_regex_after_expansion(self):
        """安全取舍：字面量键展开后不得被二次解析为正则（防 ReDoS）。

        ``macro_user`` 在生产 Hook 里来自**不可信的群聊昵称**。旧实现判形态时
        ``key`` 还是 ``"{{user}}"``（不含 ``/``）→ ``is_regex=False`` → 不转义
        → 展开成 ``"/hello/i"`` → ``_matches_one()`` 内部**再解析一次**，昵称
        于是被当成正则执行。攻击者用 ``/(a+)+$/`` 这类回溯型正则可卡死同步 Hook。

        ST 自身是「展开后再解析」，所以这里有意比 ST 更严格。
        """
        # 昵称是正则字面量形态：不得命中、不得被当正则执行。
        self.assertEqual(
            match_keys(["{{user}}"], "hello world", macro_user="/hello/i"), []
        )
        # 攻击载荷：一旦被执行会灾难性回溯。这里要求它只是普通字面量（不命中）。
        self.assertEqual(
            match_keys(["{{user}}"], "a" * 40, macro_user="/(a+)+$/"), []
        )
        # 字面量等价性：真正含该字面量文本时才应命中，且是按**字面量**比。
        self.assertEqual(
            match_keys(["{{user}}"], "问候 /.+/i 结束", macro_user="/.+/i"),
            ["{{user}}"],
        )

    def test_regex_delimited_key_still_works_with_macro(self):
        # 对照组：**用户写的键本身就是正则**（`/.../ ` 形态）时，宏值要转义后
        # 放进正则里，行为不变 —— 安全取舍只影响「字面量键被展开成正则」。
        hits = match_keys([r"/^{{char}} 站在/"], "Exia 站在山顶", macro_char="Exia")
        self.assertEqual(hits, [r"/^{{char}} 站在/"])

    def test_macro_expanding_to_empty_is_skipped(self):
        # 键完全由宏构成且宏值为空 → 展开成空串，必须跳过而不是匹配空文本。
        self.assertEqual(match_keys(["{{char}}"], "anything", macro_user="Alice"), [])


# ---------------------------------------------------------------------------
# entry_matches —— J3：主键 + **两处** secondary_hits
# ---------------------------------------------------------------------------


class EntryMatchesMacroTests(unittest.TestCase):
    def test_primary_key_uses_macro(self):
        entry = {"key": ["{{char}}"], "content": "c"}
        matched, score, hits = entry_matches(entry, "Exia appears", macro_char="Exia")
        self.assertTrue(matched)
        self.assertEqual(hits, ["{{char}}"])

    def test_selective_and_any_uses_macro(self):
        # J3 第一处：`selective=True` 且整组未命中时的 AND ANY 分支。
        entry = {
            "key": ["trigger"],
            "keysecondary": ["{{user}}", "nobody"],
            "selective": True,
            "selectiveLogic": 0,  # AND ANY
            "content": "c",
        }
        matched, _score, _hits = entry_matches(
            entry, "trigger and Alice", macro_user="Alice"
        )
        self.assertTrue(matched, "AND ANY 的 secondary 键没有做宏展开（J3 漏项）")

    def test_selective_forced_uses_macro(self):
        # J3 第二处：`selective=True` 且整组已命中时的 forced 分支。
        entry = {
            "key": ["trigger"],
            "keysecondary": ["{{user}}"],
            "selective": True,
            "selectiveLogic": 0,  # AND ANY
            "content": "c",
        }
        matched, _score, _hits = entry_matches(
            entry, "trigger and Alice", macro_user="Alice"
        )
        self.assertTrue(matched, "forced 分支的 secondary 键没有做宏展开（J3 漏项）")

    def test_forced_branch_secondary_uses_macro(self):
        # J3 第二处：``forced``（constant / sticky）走的是 ``else`` 分支。
        # 那条分支里 secondary_hits 只算分、不影响 matched，所以必须断言 score ——
        # 只看 ``matched`` 会永远绿（强制条目本来就不看关键词）。
        entry = {
            "key": ["trigger"],
            "keysecondary": ["{{user}}"],
            "selective": True,
            "selectiveLogic": 0,  # AND ANY
            "constant": True,
            "content": "c",
        }
        matched, score, hits = entry_matches(entry, "Alice here", macro_user="Alice")
        self.assertTrue(matched)
        self.assertEqual(
            score, 1, "forced 分支的 secondary 键没有做宏展开（J3 第二处漏项）"
        )
        self.assertIn("{{user}}", hits)

    def test_and_all_uses_macro(self):
        entry = {
            "key": ["trigger"],
            "keysecondary": ["{{user}}", "{{char}}"],
            "selective": True,
            "selectiveLogic": 3,  # AND ALL
            "content": "c",
        }
        matched, _score, _hits = entry_matches(
            entry, "trigger Alice Exia", macro_user="Alice", macro_char="Exia"
        )
        self.assertTrue(matched)

    def test_selective_hits_report_raw_secondary_key(self):
        # 命中词列表里必须是**原始**键（面板要展示用户写的那一串），
        # 但比较用的是展开后的值。
        entry = {
            "key": ["trigger"],
            "keysecondary": ["{{user}}"],
            "selective": True,
            "selectiveLogic": 0,  # AND ANY
            "content": "c",
        }
        matched, score, hits = entry_matches(entry, "trigger Alice", macro_user="Alice")
        self.assertTrue(matched)
        self.assertEqual(hits, ["trigger", "{{user}}"])
        self.assertEqual(score, 2)


# ---------------------------------------------------------------------------
# scan_worldbooks —— J5 主循环 + 新增② 补扫循环
# ---------------------------------------------------------------------------


class ScanWorldbooksMacroTests(unittest.TestCase):
    def test_main_loop_passes_macro(self):
        result = _scan(
            [{"key": ["{{char}}"], "content": "c"}],
            ["Exia appears"],
            macro_char="Exia",
        )
        self.assertEqual(_activated_uids(result), ["0"])

    def test_without_macro_args_nothing_activates(self):
        result = _scan([{"key": ["{{char}}"], "content": "c"}], ["Exia appears"])
        self.assertEqual(_activated_uids(result), [])

    def test_sweep_loop_passes_macro(self):
        # 新增②：关键词只在最早一段历史里，scan_depth=1 主扫看不到，
        # 只能靠 min_activations 补扫 —— 那条循环里的 entry_matches 若漏传宏，
        # 这里就会是 0 条。
        #
        # 先验前置：同一场景下用**字面量**关键词不应被主扫命中。
        # 这里不能带 min_activations，否则补扫会替它命中。
        literal = _scan(
            [{"key": ["Exia here"], "content": "c"}],
            ["Exia here", "s2", "s3", "s4", "now"],
            scan_depth=1,
        )
        self.assertEqual(_activated_uids(literal), [], "前置：主扫不应命中最早期历史")

        result = _scan(
            [{"key": ["{{char}} here"], "content": "c"}],
            # 历史是**真实**聊天文本，关键词里的宏要展开成匹配它的值。
            ["Exia here", "s2", "s3", "s4", "now"],
            scan_depth=1,
            min_activations=2,
            min_activations_depth_max=5,
            macro_char="Exia",
        )
        self.assertEqual(
            _activated_uids(result), ["0"],
            "补扫循环没有透传 macro_char（新增提醒② 漏项）",
        )


# ---------------------------------------------------------------------------
# build_scan_segments —— M1 末位默认参数 + M8 空槽位
# ---------------------------------------------------------------------------


class _Req:
    def __init__(self, prompt, contexts):
        self.prompt = prompt
        self.contexts = contexts


class _Msg:
    def __init__(self, role, content):
        self.role = role
        self.content = content


class _Ctx:
    def __init__(self, role, content):
        self.role = role
        self.content = content


class BuildScanSegmentsSeparatorTests(unittest.TestCase):
    def _req(self, prompt="now", history=("a", "b")):
        return _Req(prompt, [_Msg("user", text) for text in history])

    def test_default_has_no_separator(self):
        # 末位默认参数（M1）：不传时逐字等于旧行为。
        segments, _count = build_scan_segments(self._req(), 3)
        self.assertFalse(any(seg.startswith(SEP) for seg in segments))

    def test_separator_prefixed_on_non_empty_segments(self):
        segments, _count = build_scan_segments(self._req(), 3, use_st_separator=True)
        self.assertTrue(segments)
        for seg in segments:
            self.assertTrue(seg.startswith(SEP), f"非空段缺少分隔符：{seg!r}")

    def test_empty_slots_stay_truly_empty(self):
        # M8：空槽位不能变成只有 "\x01" —— 那是「非空文本但谁也匹配不到」，
        # 会打掉 P1-2 的槽位语义。
        #
        # 断言用**精确形状**而不是 "in / not in"：后者挡不住「空格位被塞成
        # `"\x01user: "`」这种变异（它既不是 ""、也不是裸的 "\x01"）。
        req = _Req("", [_Msg("user", "a"), _Msg("user", "")])
        segments, _count = build_scan_segments(req, 3, use_st_separator=True)
        self.assertEqual(segments, ["\x01user: a", "", ""])

    def test_nonempty_prompt_gets_separator_only(self):
        req = _Req("now", [_Msg("user", "a")])
        segments, _count = build_scan_segments(req, 2, use_st_separator=True)
        self.assertEqual(segments, ["\x01user: a", "\x01now"])

    def test_signature_still_positional_for_m1(self):
        # M1：``use_st_separator`` 必须能在前 4 个位置参数之外，以关键字传入。
        segments, _count = build_scan_segments(self._req(), 3, True, "Alice", True)
        self.assertTrue(segments[0].startswith(SEP))

    def test_candidate_text_signature_unchanged(self):
        # M1：``_candidate_text`` 必须仍是 4 个位置参数（有 monkeypatch 测试）。
        import inspect

        from core.matcher import _candidate_text

        params = list(inspect.signature(_candidate_text).parameters.values())
        self.assertEqual(len(params), 4)
        for param in params:
            self.assertIn(
                param.kind,
                (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                ),
            )
            self.assertIs(param.default, inspect.Parameter.empty)


# ---------------------------------------------------------------------------
# render_dynamic_context —— 正文展开（绝不回写）
# ---------------------------------------------------------------------------


class RenderMacroTests(unittest.TestCase):
    def _activated(self):
        return [{
            "book_id": "b1",
            "uid": "1",
            "book_name": "Book",
            "entry": {"comment": "T", "content": "Hello {{char}}, from {{user}}"},
            "clean_content": "Hello {{char}}, from {{user}}",
        }]

    def test_default_keeps_literals(self):
        render_dynamic_context = _plugin_main().render_dynamic_context

        lines, _block = render_dynamic_context(self._activated(), show_source_tags=False)
        self.assertEqual(lines, ["Hello {{char}}, from {{user}}"])

    def test_expands_when_enabled(self):
        render_dynamic_context = _plugin_main().render_dynamic_context

        lines, _block = render_dynamic_context(
            self._activated(),
            show_source_tags=False,
            expand_macros=True,
            macro_user="Alice",
            macro_char="Exia",
        )
        self.assertEqual(lines, ["Hello Exia, from Alice"])

    def test_does_not_mutate_input(self):
        render_dynamic_context = _plugin_main().render_dynamic_context

        activated = self._activated()
        render_dynamic_context(
            activated, show_source_tags=False, expand_macros=True,
            macro_user="Alice", macro_char="Exia",
        )
        self.assertEqual(activated[0]["clean_content"], "Hello {{char}}, from {{user}}")
        self.assertEqual(activated[0]["entry"]["content"], "Hello {{char}}, from {{user}}")


# ---------------------------------------------------------------------------
# 面板：J1 单段不 splitlines + 新增① 白名单
# ---------------------------------------------------------------------------


class MatchTestSeparatorTests(unittest.TestCase):
    def _snapshot(self, text, settings, **kwargs):
        run_match_test_snapshot = _plugin_main().run_match_test_snapshot

        books = [_book([{"key": ["Exia"], "content": "c"}])]
        return run_match_test_snapshot(
            books=books,
            text=text,
            settings=settings,
            rng=random.Random(1),
            book_formats={"b1": "st"},
            books_total=1,
            entries_total=1,
            skipped_books=[],
            forced_disabled_books=[],
            blocked_limit=50,
            **kwargs,
        )

    def test_first_line_matches_with_shallow_scan_depth(self):
        # J1 的核心断言：5 行文本、关键词在第 1 行、scan_depth=3，仍须命中。
        # 若实现走了 splitlines()，segments 会有 5 段，[-3:] 截掉前两行 → 漏。
        settings = dict(DEFAULT_SETTINGS)
        settings["scan_depth"] = 3
        settings["use_st_message_separator"] = True
        outcome = self._snapshot("Exia\nl2\nl3\nl4\nl5", settings)
        self.assertEqual(
            [str(item.get("uid")) for item in outcome["activated"]], ["0"],
            "面板把单条消息拆成了多段（J1 违约），前几行被 segments[-depth:] 截掉",
        )

    def test_anchored_key_hits_with_separator(self):
        # 分隔符重建后，带 ``\x01`` 的键才能命中。`^` 锚定语法不属本批范围，
        # 所以这里用**分隔正则**（ST 的正则形态）与含真实控制符的字面量两种写法。
        run_match_test_snapshot = _plugin_main().run_match_test_snapshot

        books = [_book([
            {"key": ["/^\\x01Exia/"], "content": "regex"},
            {"key": ["\x01Exia"], "content": "literal"},
        ])]
        settings = dict(DEFAULT_SETTINGS)
        settings["scan_depth"] = 1
        settings["use_st_message_separator"] = True
        outcome = run_match_test_snapshot(
            books=books, text="Exia speaks", settings=settings,
            rng=random.Random(1), book_formats={"b1": "st"},
            books_total=1, entries_total=2, skipped_books=[],
            forced_disabled_books=[], blocked_limit=50,
        )
        self.assertEqual(
            sorted(str(item.get("uid")) for item in outcome["activated"]), ["0", "1"]
        )

    def test_anchored_key_misses_without_separator(self):
        run_match_test_snapshot = _plugin_main().run_match_test_snapshot

        books = [_book([
            {"key": ["/^\\x01Exia/"], "content": "regex"},
            {"key": ["\x01Exia"], "content": "literal"},
        ])]
        settings = dict(DEFAULT_SETTINGS)
        settings["scan_depth"] = 1
        settings["use_st_message_separator"] = False
        outcome = run_match_test_snapshot(
            books=books, text="Exia speaks", settings=settings,
            rng=random.Random(1), book_formats={"b1": "st"},
            books_total=1, entries_total=2, skipped_books=[],
            forced_disabled_books=[], blocked_limit=50,
        )
        self.assertEqual([str(item.get("uid")) for item in outcome["activated"]], [])

    def test_panel_macro_args_are_forwarded(self):
        run_match_test_snapshot = _plugin_main().run_match_test_snapshot

        settings = dict(DEFAULT_SETTINGS)
        settings["expand_basic_macros"] = True
        books = [_book([{"key": ["{{char}}"], "content": "c"}])]

        outcome = run_match_test_snapshot(
            books=books, text="Exia speaks", settings=settings,
            rng=random.Random(1), book_formats={"b1": "st"},
            books_total=1, entries_total=1, skipped_books=[],
            forced_disabled_books=[], blocked_limit=50,
            macro_user="Alice", macro_char="Exia",
        )
        self.assertEqual([str(item.get("uid")) for item in outcome["activated"]], ["0"])

    def test_panel_macro_switch_off_ignores_macro_args(self):
        # P2-1 回归：``macro_user`` / ``macro_char`` 是**独立请求字段**，不随开关
        # 走。若面板不按 ``expand_basic_macros`` 门控，关掉开关后关键词仍会按
        # 展开值命中，而正文渲染又不展开 —— 面板自相矛盾。
        run_match_test_snapshot = _plugin_main().run_match_test_snapshot

        settings = dict(DEFAULT_SETTINGS)
        settings["expand_basic_macros"] = False
        books = [_book([{"key": ["{{char}}"], "content": "c"}])]

        outcome = run_match_test_snapshot(
            books=books, text="Exia speaks", settings=settings,
            rng=random.Random(1), book_formats={"b1": "st"},
            books_total=1, entries_total=1, skipped_books=[],
            forced_disabled_books=[], blocked_limit=50,
            macro_user="Alice", macro_char="Exia",
        )
        self.assertEqual(
            [str(item.get("uid")) for item in outcome["activated"]], [],
            "开关关闭时面板仍按展开值匹配（P2-1 回归）",
        )

    def test_panel_render_matches_switch_state(self):
        # 关键词侧与正文渲染必须同进同退：开则都展开，关则都保留字面量。
        # 断言用 ``simulated_block.text``（渲染结果），不是 ``activated[].content``
        # —— 后者是条目原文，本来就不该被改写。
        run_match_test_snapshot = _plugin_main().run_match_test_snapshot

        books = [_book([{"key": ["常驻"], "content": "你好 {{char}}", "constant": True}])]
        for switch in (False, True):
            settings = dict(DEFAULT_SETTINGS)
            settings["expand_basic_macros"] = switch
            outcome = run_match_test_snapshot(
                books=books, text="随便说点什么", settings=settings,
                rng=random.Random(1), book_formats={"b1": "st"},
                books_total=1, entries_total=1, skipped_books=[],
                forced_disabled_books=[], blocked_limit=50,
                macro_user="Alice", macro_char="Exia",
            )
            block = str((outcome.get("simulated_block") or {}).get("text", ""))
            if switch:
                self.assertIn("你好 Exia", block)
                self.assertNotIn("{{char}}", block)
            else:
                self.assertIn("你好 {{char}}", block)


class OverrideWhitelistTests(unittest.TestCase):
    def test_new_bools_accepted(self):
        # 新增①：后端白名单必须接受这两个键（前端 MT_OVERRIDES 已加）。
        merge_test_overrides = _plugin_main().merge_test_overrides

        merged, error = merge_test_overrides({
            "use_st_message_separator": True,
            "expand_basic_macros": True,
        })
        self.assertEqual(error, "")
        self.assertTrue(merged["use_st_message_separator"])
        self.assertTrue(merged["expand_basic_macros"])

    def test_rejects_non_bool(self):
        merge_test_overrides = _plugin_main().merge_test_overrides

        _merged, error = merge_test_overrides({"use_st_message_separator": "yes"})
        self.assertNotEqual(error, "")


# ---------------------------------------------------------------------------
# 真实 Hook：`include_names=False` 不能拖死 `{{user}}`（P2-2）
# ---------------------------------------------------------------------------


class _DefaultPersona:
    async def get_default_persona_v3(self, umo=None):
        return {"name": "张三"}


class HookMacroTests(unittest.TestCase):
    """P2-2：`include_names` 与 `expand_basic_macros` 是两个独立开关。

    旧实现只在 `include_names=True` 时去取发言人名称，于是「关掉来源前缀、
    仍开着宏」时 `{{user}}` 永远拿到空串并被原样保留 —— 用户看起来就是
    「宏坏了」。放宽取名条件必须是零副作用：`build_scan_segments()` 内部走
    `resolve_name_mode()`，`include_names=False` 时它返回 `"off"`，名字不会
    进扫描文本。
    """

    @classmethod
    def setUpClass(cls):
        cls.module = load_plugin_module()

    def _run_hook(self, *, include_names, expand_macros, sender="Alice",
                  prompt="Alice 来了", entries=None):
        import asyncio
        import tempfile
        import types

        from core.storage import WorldInfoStore
        from tests.match_test_support import make_logger

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = WorldInfoStore(pathlib.Path(directory.name) / "worldinfo")
        store.add_book({
            "name": "书",
            "format": "st_entries_array",
            "entries": entries or [{"uid": "1", "data": {
                "key": ["{{user}} 来了"], "content": "命中",
            }}],
        })
        store.save_settings({
            **DEFAULT_SETTINGS,
            "include_names": include_names,
            "expand_basic_macros": expand_macros,
        })

        plugin = object.__new__(self.module.Main)
        plugin.logger = make_logger()
        plugin.store = store
        plugin.config = None
        plugin.context = types.SimpleNamespace(
            persona_manager=_DefaultPersona(), conversation_manager=None
        )
        event = types.SimpleNamespace(
            unified_msg_origin="qq:GroupMessage:1",
            message_obj=types.SimpleNamespace(
                type="GroupMessage", group_id="1", platform_name="qq"
            ),
            get_group_id=lambda: "1",
            get_sender_id=lambda: "2",
            get_sender_name=lambda: sender,
            get_platform_name=lambda: "qq",
        )
        req = types.SimpleNamespace(
            conversation=types.SimpleNamespace(persona_id=""),
            prompt=prompt,
            contexts=[],
        )
        asyncio.run(plugin._inject_world_info_impl(event, req))
        parts = getattr(req, "extra_user_content_parts", None) or []
        return "\n".join(str(getattr(part, "text", "")) for part in parts)

    def test_user_macro_works_with_include_names_off(self):
        block = self._run_hook(include_names=False, expand_macros=True)
        self.assertIn("命中", block, "关掉来源前缀后 {{user}} 失效（P2-2 回归）")

    def test_user_macro_works_with_include_names_on(self):
        # 对照组：开关全开时必须照常工作，避免「修好一个坏的另一个」。
        block = self._run_hook(include_names=True, expand_macros=True)
        self.assertIn("命中", block)

    def test_no_expansion_when_macro_switch_off(self):
        # 宏关闭时 `{{user}} 来了` 是字面量关键词，正文里没有它 → 不激活。
        block = self._run_hook(include_names=True, expand_macros=False)
        self.assertNotIn("命中", block)

    def test_include_names_off_keeps_names_out_of_scan_text(self):
        # 零副作用验证：放宽取名条件后，扫描文本里仍不能出现「Alice: 」前缀。
        # 用一个 key 就是 `Alice: ` 的条目反向确认它不会被凭空命中。
        block = self._run_hook(
            include_names=False, expand_macros=True, entries=[
                {"uid": "1", "data": {"key": ["Alice: "], "content": "前缀命中"}},
            ],
        )
        self.assertNotIn("前缀命中", block, "include_names=False 时仍拼进了来源前缀")


# ---------------------------------------------------------------------------
# storage —— 默认值与归一化
# ---------------------------------------------------------------------------


class StorageDefaultsTests(unittest.TestCase):
    def test_defaults_are_off(self):
        self.assertFalse(DEFAULT_SETTINGS["use_st_message_separator"])
        self.assertFalse(DEFAULT_SETTINGS["expand_basic_macros"])

    def test_bool_normalization(self):
        # 手写 "false" 字符串必须回退默认值，不能被 bool() 判成 True。
        merged = WorldInfoStore._normalize_settings({
            "use_st_message_separator": "false",
            "expand_basic_macros": 1,
        })
        self.assertIs(merged["use_st_message_separator"], False)
        self.assertIs(merged["expand_basic_macros"], False)

    def test_schema_declares_both(self):
        import json

        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        for key in ("use_st_message_separator", "expand_basic_macros"):
            self.assertIn(key, schema)
            self.assertEqual(schema[key]["type"], "bool")
            self.assertIs(schema[key]["default"], False)


if __name__ == "__main__":
    unittest.main()
