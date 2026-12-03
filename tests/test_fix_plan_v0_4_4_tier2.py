"""``fix_plan_v0_4_4.md`` 第二 / 第三梯队（9 项）的回归测试。

对应项：F-13 / F-14 / F-4 / F-11 / F-19 / F-20 / F-10 / F-17 / F-5。

执行顺序按**真实语料触发率**重排（不是按改动行数）：用 39 本真实世界书、
9608 个条目测得只有 F-13 有真实命中（622 条 = 6.47%），其余 `position`
相关项均为 0 触发，属于防御性收紧。完整测量见
``dev/docs/PLAN-REVIEW-2026-11-24-v0_4_4-tier2-3.md``。

不做的 4 项（F-6 / F-15 / F-16 / F-18）另有 ``RejectedItemsTests`` 锁住
「理由仍然成立」，防止将来有人因为看到代码没动就当成漏做。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.parser import (
    merge_edited_entry,
    normalize_entry,
    tavern_only_signals,
)
from core.storage import WorldInfoStore

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "views" / "worldinfo" / "app.js"
I18N_JS = ROOT / "views" / "worldinfo" / "i18n.js"


def _read(path: Path) -> str:
    # 用 ``Path.read_text`` 而不是 ``io.open(...).read()``：后者把文件对象交给 GC，
    # 在 ``unittest`` 下会刷 ``ResourceWarning: unclosed file``。
    return path.read_text(encoding="utf-8")


def _block(src: str, start: str, end: str) -> str:
    index = src.index(start)
    stop = src.index(end, index + len(start))
    return src[index:stop]


# ---------------------------------------------------------------------------
# F-13 · 匹配测试「展开全部」按钮按真实裁切判据出现
# ---------------------------------------------------------------------------


class MatchTestExpandButtonTests(unittest.TestCase):
    """``.mt-content`` 是 ``max-height:72px`` / ``line-height:17.6px`` ≈ 4 行。

    显式行数 > 4 一定被裁，因此也必须给展开按钮。真实语料里这种「短但多行」
    的条目有 622 / 9608（6.47%），旧判据只看 ``chars > 200`` 全部漏掉。
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.src = _read(APP_JS)
        cls.block = _block(cls.src, "function mtItemHtml(", "function mtReasonLabel(")

    def test_expand_condition_also_counts_lines(self):
        self.assertIn('.split("\\n").length > 4', self.block)

    def test_char_threshold_stays_conservative(self):
        # 实测面板宽 804px、每行约 60 字 → 4 行≈240 字。阈值必须留在 200
        # 附近：降到 120 只会给不会裁的条目凭空加按钮。
        self.assertIn("entry.chars > 200", self.block)
        self.assertNotIn("entry.chars > 120", self.block)

    def test_expand_condition_is_the_gate_on_the_button(self):
        self.assertIn("needsExpand ?", self.block)
        self.assertIn('data-mt-expand', self.block)

    def test_css_keeps_four_visible_lines(self):
        css = _read(ROOT / "views" / "worldinfo" / "style.css")
        rule = css[css.index(".mt-content{") :]
        rule = rule[: rule.index("}")]
        self.assertIn("max-height:72px", rule)
        self.assertIn("overflow:hidden", rule)


# ---------------------------------------------------------------------------
# F-14 · 500 兜底不泄露宿主机绝对路径
# ---------------------------------------------------------------------------


class SafeServerErrorTests(unittest.TestCase):
    """``str(OSError)`` 会带 ``C:\\Users\\<name>\\...``，多用户面板上属信息泄露。

    行为验证在 ``tests/test_main_api.py``（那里有 astrbot 的 import stub）；
    本类只锁“四处调用点都改了”这一结构事实。
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.src = (ROOT / "main.py").read_text(encoding="utf-8")

    def test_helper_exists(self):
        self.assertIn("def _safe_server_error(", self.src)

    def test_no_raw_exception_interpolation_left_in_500_branches(self):
        # 四处（保存 / 删除 / 导入 / 导出）都必须改走 helper。留着任何一处
        # `{type(exc).__name__}: {exc}` 就等于没修。
        for prefix in ("保存失败", "删除失败", "导入失败", "导出失败"):
            with self.subTest(prefix=prefix):
                self.assertIn(f'_safe_server_error("{prefix}", exc)', self.src)
                self.assertNotIn(f'f"{prefix}：{{type(exc).__name__}}: {{exc}}"', self.src)

    def test_helper_uses_strerror_not_str(self):
        block = _block(self.src, "def _safe_server_error(", "def _data_root(")
        self.assertIn("strerror", block)
        self.assertNotIn("str(exc)", block)


# ---------------------------------------------------------------------------
# F-4 · settings.json 运行期损坏时退回最后一次成功落盘值
# ---------------------------------------------------------------------------


class SettingsFallbackTests(unittest.TestCase):
    """用户关掉的 ``enabled`` 不能因为一次手滑编辑就静默变回 True。"""

    def test_save_settings_refreshes_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_settings({"enabled": False, "scan_depth": 7})
            self.assertIsNotNone(store._settings_fallback)

            # 模拟运行期被改坏：直接写入非法 JSON。
            store.settings_path.write_text("{ not json", encoding="utf-8")
            store._damaged.clear()
            settings = store.get_settings()

            self.assertFalse(settings["enabled"])
            self.assertEqual(settings["scan_depth"], 7)

    def test_fallback_not_written_to_disk(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            store.save_settings({"enabled": False})
            store.settings_path.write_text("{ not json", encoding="utf-8")
            store._damaged.clear()
            store.get_settings()
            # 兜底只活在内存里：坏文件绝不能被「自愈」覆盖掉，用户还得能手工修。
            self.assertEqual(
                store.settings_path.read_text(encoding="utf-8"), "{ not json"
            )

    def test_docstring_no_longer_claims_startup_only(self):
        src = (ROOT / "core" / "storage.py").read_text(encoding="utf-8")
        block = _block(src, "def set_damaged_settings_fallback(", "    # 布尔型配置项")
        self.assertIn("save_settings()", block)


# ---------------------------------------------------------------------------
# F-10 / F-17 · position 的两处口径
# ---------------------------------------------------------------------------


class EntryPositionVocabularyTests(unittest.TestCase):
    def test_plain_st_entry_ignores_extensions_position(self):
        # F-10：普通 ST 条目根本不读 extensions.position，残留值不该报「不生效」。
        entry = {"key": ["a"], "content": "x", "extensions": {"position": "bad"}}
        self.assertEqual(tavern_only_signals(entry, character_book=False), [])
        self.assertEqual(normalize_entry(entry)["position"], 0)

    def test_v2_entry_still_reads_extensions_position(self):
        # 反向保护：书级声明为 ST 但条目本身是 V2 形态时，运行时
        # (`entry_position()`) 仍然读扩展值，归一化必须跟着读，否则
        # V2 的 position 4 会掉成 ST 默认的 0。
        entry = {
            "keys": ["雪原"],
            "content": "x",
            "extensions": {"position": 4},
        }
        self.assertEqual(normalize_entry(entry, character_book=False)["position"], 4)

    def test_blank_top_level_position_is_empty_not_default(self):
        # F-17：None / "" / 纯空白三种形态同权。
        for blank in (None, "", "   ", "\t\n"):
            with self.subTest(blank=blank):
                self.assertEqual(tavern_only_signals({"position": blank}), [])
                self.assertEqual(normalize_entry({"position": blank})["position"], 0)

    def test_blank_position_in_v2_book_uses_v2_default(self):
        self.assertEqual(normalize_entry({"position": "  "}, character_book=True)["position"], "after_char")

    def test_zero_position_is_not_treated_as_blank(self):
        # 0 / False 是合法枚举，不能被 F-17 的判空吞掉。
        self.assertEqual(tavern_only_signals({"position": 0}), [])
        self.assertEqual(normalize_entry({"position": 0})["position"], 0)


# ---------------------------------------------------------------------------
# F-5 · 非法 extensions.position 能被编辑器保存清掉
# ---------------------------------------------------------------------------


class DirtyExtensionPositionTests(unittest.TestCase):
    def test_saving_same_number_cleans_dirty_extension(self):
        original = {
            "keys": ["a"],
            "content": "x",
            "extensions": {"position": "garbage"},
        }
        merged = merge_edited_entry(original, {"position": 1}, character_book=True)
        self.assertEqual(merged["extensions"]["position"], 1)

    def test_legitimate_position_is_still_unchanged(self):
        original = {
            "keys": ["a"],
            "content": "x",
            "extensions": {"position": 1},
        }
        merged = merge_edited_entry(original, {"position": 1}, character_book=True)
        # 语义未变 → 不物化、不改写，扩展值原样保留。
        self.assertEqual(merged["extensions"]["position"], 1)
        self.assertNotIn("position", merged)

    def test_legitimate_default_without_extension_stays_untouched(self):
        original = {"keys": ["a"], "content": "x"}
        merged = merge_edited_entry(original, {"position": "after_char"}, character_book=True)
        self.assertNotIn("position", merged.get("extensions", {}))


# ---------------------------------------------------------------------------
# F-11 / F-19 / F-20 · 前端文案与禁用态
# ---------------------------------------------------------------------------


class ScopeMetaCopyTests(unittest.TestCase):
    def test_group_damaged_uses_group_wording(self):
        src = _read(APP_JS)
        block = _block(src, 'const isGroupDamaged = state.book.scope_source', "if (state.pageSizeMode")
        self.assertIn('T("lib.groupDamaged")', block)
        self.assertIn("isGroupDamaged || state.book.scope_source", block)


class BlockedTruncatedCopyTests(unittest.TestCase):
    def test_dedicated_key_exists_in_both_locales(self):
        src = _read(I18N_JS)
        self.assertEqual(src.count('"matchTest.blockedTruncated"'), 2)
        self.assertIn("未生效条目过多，仅显示前 {count} 条", src)
        self.assertIn("Too many blocked entries; showing first {count}", src)

    def test_rendering_uses_the_dedicated_key(self):
        src = _read(APP_JS)
        self.assertIn('T("matchTest.blockedTruncated", { count: MT_BLOCKED_LIMIT })', src)
        block = _block(src, "blocked_truncated && matchTest.result.blocked_truncated[reason]", "}, true);")
        self.assertNotIn('T("matchTest.truncated")', block)


class EmptyBookControlsTests(unittest.TestCase):
    def test_all_three_buttons_share_one_manifest(self):
        src = _read(APP_JS)
        self.assertEqual(
            src.count('for (const id of ["newEntryBtn", "bookScopeBtn", "entryMultiBtn"]) {'),
            2,
            "禁用与恢复必须用同一份 id 清单，避免只改一边",
        )


# ---------------------------------------------------------------------------
# 不做的 4 项：理由必须仍然成立
# ---------------------------------------------------------------------------


class RejectedItemsTests(unittest.TestCase):
    """4 项明确不做，这里锁住「为什么不做」的事实依据没有失效。"""

    def test_f16_visible_count_still_counts_prompt(self):
        # F-16（统一纯空白口径）会改变 count_visible_messages()，进而影响
        # sticky / cooldown 计时 —— 属行为变更。它仍然这样算就是没做。
        from core.runtime import count_visible_messages

        class _Req:
            contexts = []
            prompt = "hello"

        self.assertEqual(count_visible_messages(_Req()), 1)

    def test_f18_web_api_still_probes_before_write(self):
        # F-18（save_book 自愈）依赖的 need_probe 仍然存在，收益为 0。
        src = (ROOT / "core" / "storage.py").read_text(encoding="utf-8")
        self.assertIn("need_probe", src)

    def test_f6_v2_book_flag_is_still_explicitly_passed(self):
        """F-6（独立 V2 书口径）会拆掉「书级格式显式传入」契约。

        原实现锁的是字面量 ``if character_book is None else bool(character_book)``。
        0.4.8 把这个判断收口成 :func:`entry_uses_v2_vocabulary` 后，字面量消失
        但**契约未变** —— 所以这里改成锁语义而不是锁写法（结构断言绑死实现细节
        正是 0.4.4 / 0.4.6 反复踩到的坑）。
        """
        from core.parser import entry_uses_v2_vocabulary, normalize_entry

        # ① 书级显式 True 必须压过形态猜测：条目看不出 V2 形态也要按 V2 处理。
        plain = {"content": "x"}
        self.assertTrue(entry_uses_v2_vocabulary(plain, True))
        self.assertEqual(normalize_entry(plain, character_book=True)["position"], "after_char")

        # ② 书级 False 时仍按形态兜底 —— 这是 P2-1 / P2-2 修的语义，
        #    不能退回「只看书级声明」。
        v2_shaped = {"keys": ["a"], "content": "x"}
        self.assertTrue(entry_uses_v2_vocabulary(v2_shaped, False))

        # ③ 两者都不成立时才是纯 ST 条目。
        self.assertFalse(entry_uses_v2_vocabulary(plain, False))
        self.assertEqual(normalize_entry(plain, character_book=False)["position"], 0)

        # ④ character_book=None（调用方不知道书级格式）等价于只看形态。
        self.assertTrue(entry_uses_v2_vocabulary(v2_shaped, None))
        self.assertFalse(entry_uses_v2_vocabulary(plain, None))


if __name__ == "__main__":
    unittest.main()
