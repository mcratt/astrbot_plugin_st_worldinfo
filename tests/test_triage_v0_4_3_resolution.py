"""Regression tests for the 0.4.3 triage settlement (archived docs).

Source documents (all under ``dev/docs/archive/``):
``fix_plan_v0_4_3_triage.md`` / ``DISSENT-2026-11-24-fix-plan-v0_4_3.md`` /
``resolution_2026_11_24_fix_plan_v0_4_3.md`` /
``IMPLEMENTATION-2026-11-24-triage-resolution-v0_4_3.md``.

Covers every item resolved in the 2026-11-24 triage & dissent settlement:
- P2-9 (all 3 sub-items: ST regression, V2 ``before_system`` false positive,
  non-string invalid ``extensions.position``)
- P1-1 (``groups.json`` damaged → data-level fail-closed ``selected + []``)
- P1-2 (V2 ``merge_edited_entry`` position top-level cleanup + whitespace reset)
- P1-3 (settings modal removes ``Math.max`` clamping so negatives reach HTTP 400)
- P1-4 (drag/reorder rollback snapshots + ``state.book`` group restoration)
- P2-1 (``entries/bulk`` & ``set_entry_disabled`` no-op detection on default keys)
- P2-2 (``save_book`` stat probe when ``_book_cache`` hits on externally broken file)
- P2-3 (empty ``group_id``/``sender_id`` generic fallback preserves manual display name)
- P2-4 (``reorder_books`` deduplicates IDs and packs contiguous 0..k-1 orders)
- P2-7 (``_content_to_text`` all-blank multimodal segments → ``""``, non-empty preserves ``\\n``)
- P2-12 (``V2_EXTENSION_KEYS`` documented as strict subset of ``V2_EXTENSION_MAP``)
- P2-13 / P2-14 / P2-15 / Low-5 / Low-8 / P2-16 (frontend isolation, fallbacks,
  button re-entrance guards, and documentation/i18n drift fixes)
"""
from __future__ import annotations

import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

from core import field_spec, parser
from core.positions import entry_position
from core.runtime import _content_to_text, build_scan_segments, count_visible_messages
from core.storage import (
    DamagedFileError,
    WorldInfoStore,
    book_applies_to_target,
)

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "views" / "worldinfo" / "app.js"
I18N_JS = ROOT / "views" / "worldinfo" / "i18n.js"


def _load_plugin_main():
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    event = types.ModuleType("astrbot.api.event")
    provider = types.ModuleType("astrbot.api.provider")
    star = types.ModuleType("astrbot.api.star")
    web = types.ModuleType("astrbot.api.web")
    agents = types.ModuleType("astrbot.api.agents")

    class _Filter:
        @staticmethod
        def on_llm_request():
            return lambda fn: fn

    class _Star:
        def __init__(self, context=None):
            self.context = context

    class _TextPart:
        def __init__(self, text=""):
            self.text = text

        def mark_as_temp(self):
            return self

    event.AstrMessageEvent = type("AstrMessageEvent", (), {})
    event.filter = _Filter()
    provider.ProviderRequest = type("ProviderRequest", (), {})
    star.Context = type("Context", (), {})
    star.Star = _Star
    web.error_response = lambda message, status_code=400, data=None: {
        "error": message, "status": status_code, "data": data or {},
    }
    web.file_response = lambda *a, **k: {"file": a, "kwargs": k}
    web.json_response = lambda data: data
    web.request = SimpleNamespace(query={})
    agents.TextPart = _TextPart

    for name, module in {
        "astrbot": astrbot,
        "astrbot.api": api,
        "astrbot.api.event": event,
        "astrbot.api.provider": provider,
        "astrbot.api.star": star,
        "astrbot.api.web": web,
        "astrbot.api.agents": agents,
    }.items():
        sys.modules.setdefault(name, module)

    pkg_name = "worldinfo_plugin_test_target"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(ROOT)]
        pkg.__package__ = pkg_name
        sys.modules[pkg_name] = pkg
    return importlib.import_module(f"{pkg_name}.main")


plugin_main = _load_plugin_main()


def _block(src: str, start_marker: str, end_marker: str) -> str:
    start = src.index(start_marker)
    end = src.index(end_marker, start + len(start_marker))
    return src[start:end]


class P29PositionSignalsTests(unittest.TestCase):
    """P2-9 三子项：消除 ST 回归 + V2 before_system 假阳性 + 非字符串脏值漏报。"""

    def test_st_book_ignores_stale_extensions_position(self):
        """子项 2（回归修复）：普通 ST 书根本不读 extensions.position，不能误报。"""
        st_entry = {
            "uid": 1,
            "key": ["hero"],
            "content": "ok",
            "position": 0,
            "extensions": {"position": "bad"},
        }
        self.assertEqual(
            parser.tavern_only_signals(st_entry, character_book=False),
            [],
        )
        # 不传 character_book 时按形态推断同样为 ST 书，不应误报
        self.assertEqual(parser.tavern_only_signals(st_entry), [])

    def test_v2_equivalent_default_positions_not_reported(self):
        """子项 1：V2 里 before_system / ' 1 ' / '+1' 均映射为 1（等价默认 after_char）。"""
        for raw_pos in ("after_char", "before_system", 1, 1.0, "1", " 1 ", "+1"):
            with self.subTest(raw_pos=raw_pos):
                entry = {"keys": ["a"], "content": "x", "position": raw_pos}
                self.assertEqual(
                    parser.tavern_only_signals(entry, character_book=True),
                    [],
                )

    def test_v2_non_default_positions_still_reported(self):
        """V2 显式 before_char / 0 / 4 仍必须报 position。"""
        for raw_pos in ("before_char", 0, "0", 4, "4"):
            with self.subTest(raw_pos=raw_pos):
                entry = {"keys": ["a"], "content": "x", "position": raw_pos}
                self.assertIn(
                    "position",
                    parser.tavern_only_signals(entry, character_book=True),
                )

    def test_v2_non_string_dirty_extensions_position_reported(self):
        """子项 3：V2 extensions.position 为 True / False / 3.5 / [] / {} / 'garbage' 均报。"""
        for dirty in ("garbage", True, False, 3.5, [], {}):
            with self.subTest(dirty=dirty):
                entry = {"keys": ["a"], "content": "x", "extensions": {"position": dirty}}
                self.assertIn(
                    "position",
                    parser.tavern_only_signals(entry, character_book=True),
                )

    def test_v2_empty_or_null_extensions_position_preserves_f3_contract(self):
        """None / '' / 纯空白在 extensions.position 中视为未配置，不误报且不破坏顶层回退。"""
        for empty in (None, "", "   "):
            with self.subTest(empty=empty):
                clean = {"keys": ["a"], "content": "x", "extensions": {"position": empty}}
                self.assertEqual(
                    parser.tavern_only_signals(clean, character_book=True),
                    [],
                )
                with_top = {
                    "keys": ["a"],
                    "content": "x",
                    "position": "before_char",
                    "extensions": {"position": empty},
                }
                self.assertIn(
                    "position",
                    parser.tavern_only_signals(with_top, character_book=True),
                )


class P11GroupsDamagedFailClosedTests(unittest.TestCase):
    """P1-1：groups.json 损坏时数据级 fail-closed（selected + 空列表）。"""

    def test_grouped_book_fails_closed_when_groups_json_corrupted(self):
        with tempfile.TemporaryDirectory() as td:
            store = WorldInfoStore(Path(td))
            grp = store.save_group({
                "name": "仅测试群",
                "scope": {
                    "mode": "selected",
                    "target_umos": ["qq:GroupMessage:111"],
                    "persona_mode": "selected",
                    "persona_ids": ["大肥鱼"],
                },
            })
            top_book = store.add_book({"name": "顶层书", "entries": []})
            grouped_book = store.add_book({
                "name": "分组书",
                "entries": [],
                "group_id": grp["id"],
            })

            # 破坏 groups.json
            store.groups_path.write_text("{corrupted", encoding="utf-8")
            books = {b["id"]: b for b in store.list_books()}

            # 1) 书库仍可见（group_id 纠正为 None，避免悬空 ID 让书从列表消失）
            meta = books[grouped_book["id"]]
            self.assertIsNone(meta["group_id"])
            self.assertEqual(meta["scope_source"], "group_damaged")
            self.assertEqual(meta["scope"]["mode"], "selected")
            self.assertEqual(meta["scope"]["target_umos"], [])
            self.assertIn("损坏", meta["scope_label"])

            # 2) 对任意会话 / 空 umo / 原先允许的群与人格一律 fail-closed
            for umo, pid in (
                ("qq:GroupMessage:999", "测试"),
                ("qq:GroupMessage:111", "大肥鱼"),
                ("", None),
                (None, None),
            ):
                with self.subTest(umo=umo, pid=pid):
                    self.assertFalse(
                        book_applies_to_target(meta, umo, None, persona_id=pid)
                    )

            # 3) 即使调用方剥掉展示字段 scope_source，仅凭 scope 数据本身仍 fail-closed
            stripped = {"scope": meta["scope"]}
            self.assertFalse(
                book_applies_to_target(stripped, "qq:GroupMessage:111", None, persona_id="大肥鱼")
            )

            # 4) 未挂分组的顶层全局书不受影响
            self.assertEqual(books[top_book["id"]]["scope_source"], "book")
            self.assertTrue(
                book_applies_to_target(books[top_book["id"]], "qq:GroupMessage:999")
            )


class P12V2PositionMergeTests(unittest.TestCase):
    """P1-2：V2 merge_edited_entry 编辑 position 清理顶层旧值 + 纯空白按清空处理。"""

    def test_numeric_depth_position_removes_stale_top_level_string(self):
        orig = {"keys": ["a"], "content": "x", "position": "before_char"}
        merged = parser.merge_edited_entry(orig, {"position": 4}, character_book=True)
        self.assertNotIn("position", merged)
        self.assertEqual(merged["extensions"]["position"], 4)
        self.assertEqual(entry_position(merged, True), 4)

    def test_invalid_string_position_removes_stale_top_level_so_old_value_cannot_revive(self):
        orig = {"keys": ["a"], "content": "x", "position": "before_char"}
        merged = parser.merge_edited_entry(orig, {"position": "garbage"}, character_book=True)
        self.assertNotIn("position", merged)
        self.assertEqual(merged["extensions"]["position"], "garbage")
        # 顶层旧 before_char(0) 已被清掉，回退到 V2 默认 1 而不是复活旧值 0
        self.assertEqual(entry_position(merged, True), 1)

    def test_whitespace_only_position_resets_both_locations(self):
        orig = {
            "keys": ["a"],
            "content": "x",
            "position": "before_char",
            "extensions": {"position": 4, "depth": 2},
        }
        merged = parser.merge_edited_entry(orig, {"position": "   "}, character_book=True)
        self.assertNotIn("position", merged)
        self.assertNotIn("position", merged.get("extensions", {}))
        self.assertEqual(merged["extensions"]["depth"], 2)

    def test_numeric_top_level_position_cleaned_when_moving_to_extensions(self):
        orig = {"keys": ["a"], "content": "x", "position": 0}
        merged = parser.merge_edited_entry(orig, {"position": 4}, character_book=True)
        self.assertNotIn("position", merged)
        self.assertEqual(merged["extensions"]["position"], 4)


class P21BulkNoOpDetectionTests(unittest.TestCase):
    """P2-1：set_entry_disabled 与 _apply_bulk_patch 按有效布尔语义判定无变化。"""

    def test_plain_st_entry_missing_disable_key_is_noop_for_false(self):
        st_entry = {"uid": 1, "key": ["hero"], "content": "hi", "sticky": 4}
        self.assertFalse(parser.set_entry_disabled(st_entry, False, False))
        self.assertNotIn("disable", st_entry)

    def test_apply_bulk_patch_skips_unchanged_default_boolean_fields(self):
        book = {
            "id": "b1",
            "name": "B1",
            "format": "st_entries_array",
            "entries": [
                {"uid": "1", "data": {"uid": 1, "key": ["a"], "content": "x"}},
                {"uid": "2", "data": {"uid": 2, "key": ["b"], "content": "y", "constant": 1}},
            ],
        }
        # uid=1 缺 disable/constant（有效均为 False），uid=2 constant=1（有效 True）
        updated, changed, missing = plugin_main.Main._apply_bulk_patch(
            book, ["1"], {"disable": False, "constant": False}, False
        )
        self.assertEqual(changed, [])
        self.assertEqual(missing, [])
        self.assertEqual(len(updated), 1)
        self.assertNotIn("disable", book["entries"][0]["data"])
        self.assertNotIn("constant", book["entries"][0]["data"])

        # constant=1 再设 True 同样按有效布尔视为无变化
        _u2, changed2, _m2 = plugin_main.Main._apply_bulk_patch(
            book, ["2"], {"constant": True}, False
        )
        self.assertEqual(changed2, [])


class P22P23P24StorageContractTests(unittest.TestCase):
    """P2-2 / P2-3 / P2-4 存储契约回归。"""

    def test_save_book_probes_stat_even_when_book_cache_hit(self):
        """P2-2：命中 _book_cache 后若磁盘文件已被外部改坏，save_book 必须拒写抛 DamagedFileError。"""
        with tempfile.TemporaryDirectory() as td:
            store = WorldInfoStore(Path(td))
            book = store.add_book({"name": "A", "entries": []})
            store.get_book_view(book["id"])  # 填充 _book_cache
            path = store.books_dir / f"{book['id']}.json"
            # 写入不同字节长度的损坏内容，保证 (mtime_ns, size) 变化
            path.write_text("{broken_external_edit", encoding="utf-8")
            with self.assertRaises(DamagedFileError):
                store.save_book(book)
            # 坏文件原样保留，未被覆盖
            self.assertEqual(path.read_text(encoding="utf-8"), "{broken_external_edit")

    def test_empty_group_or_sender_id_does_not_overwrite_manual_display_name(self):
        """P2-3：空 group_id/sender_id 退化的兜底名不能覆写手工备注名。"""
        with tempfile.TemporaryDirectory() as td:
            store = WorldInfoStore(Path(td))
            store.register_target({
                "umo": "qq:GroupMessage:999",
                "kind": "group",
                "display_name": "跑团主群",
                "source": "manual",
            })
            store.register_target({
                "umo": "qq:GroupMessage:999",
                "kind": "group",
                "group_id": "",
                "display_name": "群聊 ",
            })
            self.assertEqual(store.list_targets()[0]["display_name"], "跑团主群")

            # describe_event_target 在无 group_id/group_name 时直接产出空串而非 "群聊 "
            ev = SimpleNamespace(
                unified_msg_origin="qq:GroupMessage:999",
                message_obj=SimpleNamespace(type="GroupMessage", group_id="", self_id="1"),
            )
            described = plugin_main.describe_event_target(ev)
            self.assertEqual(described["display_name"], "")

    def test_list_books_populates_meta_cache(self):
        """P1 性能回归：list_books() 必须把 base 写回 _meta_cache。

        漏掉这行不改变任何功能输出，单测与变异都不会变红，但每轮 Hook 调
        ``list_books()`` 都会全盘重读解析所有世界书 JSON 并重算
        ``tavern_only_signals()``，把 0.4.1 压下来的热缓存延迟打回冷启动水平。
        """
        with tempfile.TemporaryDirectory() as td:
            store = WorldInfoStore(Path(td))
            store.add_book({"name": "A", "entries": []})
            first = store.list_books()
            self.assertEqual(len(first), 1)
            self.assertGreater(len(store._meta_cache), 0, "list_books() 未写回 _meta_cache")

            # 二次调用必须命中缓存：直接比对对象身份，命中时返回同一份 base。
            cached = list(store._meta_cache.values())[0][2]
            self.assertIs(store.list_books()[0]["name"], cached["name"])

    def test_reorder_books_deduplicates_and_packs_contiguous_orders(self):
        """P2-4：reorder_books 去重并跳过幽灵 ID，产出 0..k-1 连续序号且保首次出现顺序。"""
        with tempfile.TemporaryDirectory() as td:
            store = WorldInfoStore(Path(td))
            b1 = store.add_book({"name": "B1", "entries": []})["id"]
            b2 = store.add_book({"name": "B2", "entries": []})["id"]
            store.reorder_books(["ghost1", "ghost2", b1, b2, b1])
            orders = {b["id"]: b["order"] for b in store.list_books()}
            self.assertEqual(orders, {b1: 0, b2: 1})


class P27ContentToTextTests(unittest.TestCase):
    """P2-7：_content_to_text 全空多模态列表返回空串，非空输入保持原拼接不变。"""

    def test_all_blank_multimodal_list_returns_empty_and_does_not_add_role_prefix(self):
        empty_multi = [{"type": "text", "text": ""}, {"type": "text", "text": "   "}]
        self.assertEqual(_content_to_text(empty_multi), "")
        self.assertEqual(_content_to_text(["", ""]), "")
        req = SimpleNamespace(
            contexts=[{"role": "user", "content": empty_multi}],
            prompt=empty_multi,
        )
        # 不拼出 "user: \n" 误命中关键词，也不多计 prompt 可见消息（两个槽位均为空占位 ""）
        self.assertEqual(build_scan_segments(req, 2, include_names="role"), (["", ""], 1))
        self.assertEqual(count_visible_messages(req), 1)

    def test_non_empty_multimodal_list_preserves_original_join_newlines(self):
        self.assertEqual(
            _content_to_text(["第一段", "", "第三段"]),
            "第一段\n\n第三段",
        )
        self.assertEqual(_content_to_text(["", "B"]), "\nB")
        self.assertEqual(_content_to_text(["A", ""]), "A\n")


class P212SubsetAndFrontendTriageTests(unittest.TestCase):
    """P2-12 注释/真子集不变量 + P1-3/P1-4/P2-13/P2-14/P2-15/Low-5/Low-8 前端与文案契约。"""

    @classmethod
    def setUpClass(cls):
        cls.js = APP_JS.read_text(encoding="utf-8")
        cls.i18n = I18N_JS.read_text(encoding="utf-8")

    def test_v2_extension_keys_is_strict_subset_with_matching_targets(self):
        """P2-12：V2_EXTENSION_KEYS 必须是 parser.V2_EXTENSION_MAP 的真子集且映射完全一致。"""
        self.assertLess(len(field_spec.V2_EXTENSION_KEYS), len(parser.V2_EXTENSION_MAP))
        for k, v in field_spec.V2_EXTENSION_KEYS.items():
            self.assertIn(k, parser.V2_EXTENSION_MAP)
            self.assertEqual(parser.V2_EXTENSION_MAP[k], v)
        spec_src = (ROOT / "core" / "field_spec.py").read_text(encoding="utf-8")
        self.assertIn("真子集", spec_src)

    def test_p1_4_drag_and_reorder_rollback_snapshots_and_active_book_restore(self):
        """P1-4（收窄版）：4 处拖拽/移动均恢复 state.book，moveBookNear/reorderGroup 具备快照与 try/catch。"""
        self.assertIn("function snapshotActiveBookGroup()", self.js)
        self.assertIn("function restoreActiveBookGroup(snap)", self.js)
        self.assertGreaterEqual(self.js.count("restoreActiveBookGroup(prevActive)"), 3)

        near = _block(self.js, "async function moveBookNear(", "async function reorderGroup(")
        self.assertIn("const prevBooks = state.books.map", near)
        self.assertIn("const prevActive = snapshotActiveBookGroup()", near)
        self.assertIn("restoreActiveBookGroup(prevActive)", near)

        rg = _block(self.js, "async function reorderGroup(", "function bookTargets()")
        self.assertIn("const prevGroups = state.groups.map", rg)
        self.assertIn("state.groups = prevGroups", rg)
        catch_part = rg.split("catch (err)", 1)[1]
        self.assertIn("updateFilterUI()", catch_part)

    def test_p2_13_multi_delete_isolates_refresh_books_failure(self):
        block = _block(self.js, '$("#multiDelete").onclick', '$("#newEntryBtn").onclick')
        after_reload = block.split("await reloadBook();", 1)[1]
        self.assertIn("toast.listRefreshFailed", after_reload)
        self.assertIn("toast.entriesDeleted", after_reload)

    def test_p2_14_mt_overrides_uses_spec_fallback_instead_of_hardcoded_true(self):
        block = _block(self.js, "function renderMtOverrides()", "function mtRunBlocked()")
        self.assertNotIn("?? true", block)
        self.assertNotIn('?? "safe"', block)
        self.assertGreaterEqual(block.count("?? spec.fallback"), 3)

    def test_p2_15_sim_persona_uses_persona_display_label(self):
        block = _block(self.js, 'const simSel = $("#mtSimPersona")', 'const scopeNote = $("#mtSelected")')
        self.assertIn("personaDisplayLabel(matchTest.simPersona)", block)
        self.assertNotIn('T("scope.personaMissing"', block)

    def test_low_5_reentrance_guards_on_scope_settings_and_bulk_toggle(self):
        scope_save = _block(self.js, "async function openScope", "function openGroupMenu")
        scope_tail = scope_save[scope_save.index('$("#modal [data-act=save]").onclick'):]
        self.assertIn("scopeSaveBtn.disabled = true", scope_tail)
        self.assertIn("scopeSaveBtn.disabled = false", scope_tail)

        settings_save = _block(self.js, "function openSettings()", '$("#settingsBtn").onclick')
        settings_tail = settings_save[settings_save.index('$("#modal [data-act=save]").onclick'):]
        self.assertIn("settingsSaveBtn.disabled = true", settings_tail)
        self.assertIn("settingsSaveBtn.disabled = false", settings_tail)

        bulk_toggle = _block(self.js, "async function bulkToggleBooks(", '$("#libEnable").onclick')
        self.assertIn("if (state.libBulkBusy) return;", bulk_toggle)
        self.assertIn("state.libBulkBusy = false;", bulk_toggle)

    def test_group_damaged_badge_uses_i18n_not_backend_label(self):
        """group_damaged 徽章必须走 i18n 词条。

        后端 ``scope_label`` 恒为中文真值，用它兜底 ``||`` 会让英文界面永远显示
        中文，新增的 ``lib.groupDamaged`` 形同虚设。
        """
        block = _block(self.js, "function bookScopeText(", "function scopeTitle(")
        self.assertIn('T("lib.groupDamaged")', block)
        # 不得再读后端 label（含注释在内只允许以说明形式出现，不允许 `book.scope_label`）
        self.assertNotIn("book.scope_label", block)
        # 不再有「把后端 label 抄进 state.book」的中间变量（那会重新变成消费者）
        self.assertNotIn("book.scope_label =", self.js)

    def test_low_8_and_p2_16_copy_fixes(self):
        # regexCacheHint 不再写「越界会夹到边界 / clamped to the bounds」
        self.assertNotIn("越界会夹到边界", self.i18n)
        self.assertNotIn("clamped to the bounds", self.i18n)
        self.assertIn("低于 512 或非法值回退 8192，高于 65536 截断到 65536", self.i18n)
        self.assertIn("below 512 or invalid inputs fall back to 8192", self.i18n)
        # 新增的分组损坏徽章词条中英文成对存在
        zh_part, en_part = self.i18n.split("\n    en: {", 1)
        self.assertIn('"lib.groupDamaged":', zh_part)
        self.assertIn('"lib.groupDamaged":', en_part)
        # README 已修正默认范围说明与 #/plugin-view URL
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("插件默认生效范围可在 AstrBot 原生插件配置与 WebUI 设置中同步修改", readme)
        self.assertIn("#/plugin-view/astrbot_plugin_st_worldinfo/worldinfo", readme)


class DeadSymbolGuardTests(unittest.TestCase):
    """静态防线：生产模块不得留下「无消费者」的符号。

    为什么需要这一类断言：死分支 / 死常量 / 死函数**不改变任何返回值**，
    功能断言全绿、覆盖率也看不出来；而它们真实有害 ——

    * ``_meta_cache`` 那次写回丢失（功能全对，只是慢 174 倍）没有任何功能断言能拦；
    * ``_ASCII_WORD_BEFORE`` 留在生产模块里会诱导后来者拿它拼正则，重新引入
      0.3.9 已优化掉的慢路径（实测慢 47×）。

    所以这里直接对「符号是否还有消费者」做源码级断言。
    """

    @classmethod
    def setUpClass(cls):
        cls.positions = (ROOT / "core" / "positions.py").read_text(encoding="utf-8")
        cls.matcher = (ROOT / "core" / "matcher.py").read_text(encoding="utf-8")
        cls.runtime = (ROOT / "core" / "runtime.py").read_text(encoding="utf-8")
        cls.test_p1 = (ROOT / "tests" / "test_audit_p1_fixes.py").read_text(encoding="utf-8")

    def test_v2_position_map_removed(self):
        """V2_POSITION_MAP 恒不可达：只能留在注释里说明「已删」，不得再被定义。"""
        import re as _re

        # 定义行（赋值）必须不存在；注释里提到名字是允许的
        self.assertIsNone(
            _re.search(r"^V2_POSITION_MAP\s*(?::[^=\n]+)?=", self.positions, _re.M),
            "V2_POSITION_MAP 又被定义了 —— 它在 entry_position() 里恒不可达",
        )
        self.assertNotIn("V2_POSITION_MAP.get(", self.positions)
        # V2_DEFAULT_POSITION 仍在用，不能连带删掉
        self.assertIn("V2_DEFAULT_POSITION = POSITION_AFTER", self.positions)

    def test_ascii_word_regex_constants_live_only_in_tests(self):
        """整词匹配的旧正则边界常量只允许作为 oracle 留在测试里。"""
        self.assertNotIn("_ASCII_WORD_BEFORE", self.matcher)
        self.assertNotIn("_ASCII_WORD_AFTER", self.matcher)
        # 生产实现用的字符集必须还在（别把真实现一起删了）
        self.assertIn("_ASCII_WORD_CHARS", self.matcher)
        self.assertGreaterEqual(self.matcher.count("_ASCII_WORD_CHARS"), 3)
        # oracle 必须搬进了测试，否则整词等价性就没对照基准了
        self.assertIn("_ASCII_WORD_BEFORE", self.test_p1)
        self.assertIn("_ASCII_WORD_AFTER", self.test_p1)

    def test_build_scan_buffer_removed(self):
        """build_scan_buffer 零消费者（全 git 历史从未被 main.py 调用过）。"""
        self.assertNotIn("def build_scan_buffer(", self.runtime)
        self.assertNotIn("build_scan_buffer", self.runtime)
        # 真正的实现必须保留
        self.assertIn("def build_scan_segments(", self.runtime)

    def test_every_production_module_has_no_dead_public_helpers(self):
        """core/*.py 里定义的每个顶层公开函数都至少有一个消费者。

        允许白名单：``__init__`` 与 ``_`` 前缀（内部助手）不参与检查。
        这条断言是「新增一个函数却忘了接上」的通用兜底。

        消费者范围必须**显式列举**，不能用 ``ROOT.glob("*.py")``：根目录会临时
        出现诊断 / 变异脚本（``_bench_*.py`` 等），它们源码里往往含被测符号名，
        一旦被计入就等于给「孤儿函数」发了一张免检通行证 —— 实测会让这条断言
        对注入的孤儿函数保持通过。只扫真实的生产入口与测试/工具目录。
        """
        import re as _re

        whitelist = {
            # 由 main.py / tests 动态使用，名字本身就是契约
            "runtime.py": {"_content_to_text"},
        }
        core_files = [p for p in (ROOT / "core").glob("*.py") if p.name != "__init__.py"]
        sources = {p.name: p.read_text(encoding="utf-8") for p in core_files}

        consumer_files = list(core_files) + [
            ROOT / "main.py",
            ROOT / "__init__.py",
        ] + list((ROOT / "tests").glob("*.py")) + list((ROOT / "tools").glob("*.py"))
        consumers = "\n".join(
            p.read_text(encoding="utf-8") for p in consumer_files
            if p.exists() and p.name != "__init__.py"
        )

        orphans = []
        for name, src in sources.items():
            for match in _re.finditer(r"^def ([a-zA-Z][A-Za-z0-9_]*)\(", src, _re.M):
                fn = match.group(1)
                if fn in whitelist.get(name, set()):
                    continue
                # 定义行本身算一次；只出现一次 = 没有任何消费者
                if consumers.count(fn) <= 1:
                    orphans.append(f"{name}::{fn}")
        self.assertEqual(orphans, [], f"以下生产函数零消费者: {orphans}")


if __name__ == "__main__":
    unittest.main()
