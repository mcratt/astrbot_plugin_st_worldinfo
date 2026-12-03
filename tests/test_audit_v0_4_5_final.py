"""`audit_and_fix_v0_4_5_final.md` 的回归测试（8 项）。

对应报告里的 9 项：7 项采纳 + 第 8 项 `_message_parts` 改用 `Mapping`（报告建议不做，
经评估后采纳：对 `dict` 及 `dict` 子类行为零影响，只是让非 `dict` 的只读 `Mapping`
不再静默丢消息）；第 9 项（`saveUiState` 串行队列）按报告建议不做，
由 `RejectedItemsTests` 锁住理由。

每一条都用「先回退修复、确认变红」做过变异验证，见
``dev/docs/archive/IMPLEMENTATION-2026-11-24-audit-v0_4_5.md``。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

from core.runtime import _message_parts, build_scan_segments
from core.storage import (
    UI_STATE_BOOK_ID_MAX_LEN,
    UI_STATE_GROUP_ID_MAX_LEN,
    safe_id,
)

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "views" / "worldinfo" / "app.js"
MAIN_PY = ROOT / "main.py"
README = ROOT / "README.md"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _block(src: str, start: str, end: str) -> str:
    index = src.index(start)
    stop = src.index(end, index + len(start))
    return src[index:stop]


# ---------------------------------------------------------------------------
# 1. F-2 残留：条目表行尾 [data-act] 与 #drawerCopy 也要等抽屉保存队列
#    （形状断言在 test_fix_plan_v0_4_4_tier1.py::DrawerEditorHandoffTests，
#     这里只锁「包装函数存在且被复用」这一结构事实的补充面）
# ---------------------------------------------------------------------------


class DrawerQueueEntryPointCountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.js = _read(APP_JS)

    def test_exactly_four_call_sites_plus_one_definition(self) -> None:
        # 定义 1 次 + 调用 4 次（抽屉编辑 / 抽屉复制 / 行尾编辑 / 行尾复制）
        self.assertEqual(self.js.count("runAfterDrawerSave"), 5)

    def test_wrapper_is_declared_before_first_render_helper(self) -> None:
        # renderDrawer() 里的处理器引用它，靠的是函数提升；但为了可读性
        # 它必须与 drawerSaveChain 相邻，不能漂到别处。
        self.assertLess(
            self.js.index("let drawerSaveChain = Promise.resolve();"),
            self.js.index("async function runAfterDrawerSave"),
        )


# ---------------------------------------------------------------------------
# 2. F-14 漏网：api_test 的 500 兜底不能回显宿主机路径
# ---------------------------------------------------------------------------


class MatchTestSafeErrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.src = _read(MAIN_PY)

    def test_match_test_uses_the_shared_helper(self) -> None:
        self.assertIn('_safe_server_error("匹配测试失败", err)', self.src)

    def test_no_raw_err_interpolation_left(self) -> None:
        # 旧写法 f"匹配测试失败：{err}" 比 {type(exc).__name__}: {exc} 泄得更多
        self.assertNotIn('f"匹配测试失败：{err}"', self.src)

    def test_every_500_branch_goes_through_the_helper(self) -> None:
        """除 helper 自身与 api_export 的专用分支外，不得再有裸异常插值。"""
        raw = [
            line
            for line in self.src.splitlines()
            if "status_code=500" in line
            and "error_response(f" in line
            and "detail" not in line  # helper 自身：f"{prefix}：{detail}"
        ]
        # 只剩 api_export 里那两条（它们已在 0.4.4 手工处理过 OSError）
        for line in raw:
            with self.subTest(line=line.strip()):
                self.assertIn("导出失败", line)
                self.assertNotIn("{err}", line)


# ---------------------------------------------------------------------------
# 3. F-3 边角：手动加回的 UMO 不能再渲染缺失占位行
#    （主体断言见 tier1；这里用 node 真跑一遍 listRows() 验行为）
# ---------------------------------------------------------------------------


NODE = shutil.which("node")


def _extract_list_rows(src: str) -> str:
    """从 app.js 里抠出 ``const listRows = (query) => {...};`` 整段。"""
    start = src.index("const listRows = (query) => {")
    # 结束标记：该函数后面紧跟人格列表那段注释
    end = src.index("\n    };\n", start) + len("\n    };")
    return src[start:end]


@unittest.skipUnless(NODE, "需要 node 才能执行 JS 行为验证")
class ScopeMissingRowDedupeTests(unittest.TestCase):
    """F-3 边角：手动加回的 UMO 不能再渲染一条重复的「缺失」占位行。

    用 node 真正执行 ``listRows()``（带最小 stub），而不是只看源码里有没有
    某个词 —— 0.4.4 那次就是「源码里有 liveUmos 但没参与过滤」的结构断言
    抓不住，必须跑行为。
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.rows_src = _extract_list_rows(_read(APP_JS))

    def _render(self, targets, selected, missing, query="") -> str:
        """执行真正的 ``listRows()``。

        ``missing`` 必须由调用方显式给出，不能从 ``targets`` 推导 —— 它就是
        「打开弹窗那一刻的快照」，而这正是本 bug 的成因：快照里 UMO 还是缺失的，
        但用户手动添加后 ``state.targets`` 里已经有了它。
        """
        harness = (
            "const state = { targets: " + json.dumps(targets, ensure_ascii=False) + " };\n"
            "const selected = new Set(" + json.dumps(selected, ensure_ascii=False) + ");\n"
            "const initialMissingTargets = " + json.dumps(missing, ensure_ascii=False) + ";\n"
            'const chatMode = "selected";\n'
            "const esc = (s) => String(s);\n"
            "const T = (k) => k;\n"
            + self.rows_src
            + "\nprocess.stdout.write(listRows(" + json.dumps(query, ensure_ascii=False) + "));\n"
        )
        proc = subprocess.run(
            [NODE, "-e", harness],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_umo_back_in_targets_renders_only_one_row(self):
        umo = "qq:GroupMessage:999"
        # 打开弹窗时它不在 targets 里（快照记成「缺失」），之后用户手动加回来了。
        html = self._render(
            targets=[{"umo": umo, "display_name": umo, "source": "manual"}],
            selected=[umo],
            missing=[umo],
        )
        self.assertEqual(
            html.count(f'data-umo="{umo}"'),
            1,
            f"同一条 UMO 出现了多条 checkbox 行：\n{html}",
        )
        # 而且必须是「正常行」而不是「缺失行」
        self.assertNotIn("scope-persona-missing", html)

    def test_still_missing_umo_keeps_its_placeholder_row(self):
        """反向保护：没加回 targets 的仍然要显示红色占位行，否则用户取消不掉。"""
        umo = "qq:GroupMessage:888"
        html = self._render(targets=[], selected=[umo], missing=[umo])
        self.assertEqual(html.count(f'data-umo="{umo}"'), 1)
        self.assertIn("scope-persona-missing", html)

    def test_search_filters_the_placeholder_row(self):
        keep, drop = "qq:GroupMessage:999", "telegram:GroupMessage:111"
        html = self._render(
            targets=[], selected=[keep, drop], missing=[keep, drop], query="999"
        )
        self.assertIn(keep, html)
        self.assertNotIn(drop, html)

    def test_empty_state_renders_the_hint(self):
        self.assertIn(
            "scope.noTargetsLong", self._render(targets=[], selected=[], missing=[])
        )

    def test_live_targets_filter_precedes_snapshot_filter(self):
        # 结构辅助断言：保留是为了在 node 缺失的环境里至少还有一点覆盖。
        block = _block(_read(APP_JS), "async function openScope", "const personaRows")
        live = block.index("const liveUmos = new Set(")
        missing = block.index("const missing = initialMissingTargets.filter(")
        self.assertLess(live, missing, "必须先用实时列表建集合，再过滤快照")
        self.assertIn("!liveUmos.has(u) &&", block)


# ---------------------------------------------------------------------------
# 4. ui_state 边角：删当前书自动切下一本时也要展开其所在折叠分组
# ---------------------------------------------------------------------------


class DeleteBookRevealTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.js = _read(APP_JS)

    def test_auto_switch_calls_reveal(self) -> None:
        block = _block(self.js, "if (!state.books.some((b) => b.id === state.activeBookId))", "} catch (err) {")
        self.assertIn("revealActiveBookGroup();", block)
        self.assertIn("scheduleUiStateSave();", block)
        # reveal 必须在 reloadBook() 之后：那时才知道新书属于哪个分组
        self.assertLess(block.index("await reloadBook();"), block.index("revealActiveBookGroup();"))


# ---------------------------------------------------------------------------
# 5. F-12 边角：筛选「全选」也要展开折叠分组
# ---------------------------------------------------------------------------


class FilterSelectAllUnfoldsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.js = _read(APP_JS)

    def test_select_all_unfolds_collapsed_groups(self) -> None:
        block = _block(self.js, 'document.querySelectorAll("[data-filter]")', 'document.addEventListener("click"')
        self.assertIn("state.collapsedGroups.delete(gid)", block)
        self.assertIn("if (unfolded) scheduleUiStateSave();", block)

    def test_single_group_checkbox_already_unfolds(self) -> None:
        """单选路径是本项的对齐基准：它本来就会展开并持久化。"""
        block = _block(self.js, "function renderFilterList()", "function renderLibPager")
        self.assertIn("state.collapsedGroups.delete(cb.dataset.filterId)", block)
        self.assertIn("scheduleUiStateSave()", block)


# ---------------------------------------------------------------------------
# 6. ui_state 的 ID 上限必须 >= safe_id 上限
# ---------------------------------------------------------------------------


class UiStateIdLimitTests(unittest.TestCase):
    def test_limits_match_safe_id(self) -> None:
        # safe_id 允许 1~80 字符；ui_state 的上限小于它就会「能建但不能记住」
        longest = safe_id("x" * 80)
        self.assertEqual(len(longest), 80)
        self.assertGreaterEqual(UI_STATE_BOOK_ID_MAX_LEN, 80)
        self.assertGreaterEqual(UI_STATE_GROUP_ID_MAX_LEN, 80)

    def test_store_round_trip_keeps_long_ids(self) -> None:
        import tempfile

        from core.storage import WorldInfoStore

        long_id = "b" * 80
        group_id = "g" * 80
        with tempfile.TemporaryDirectory() as directory:
            store = WorldInfoStore(Path(directory))
            state, persisted = store.save_ui_state(
                {"active_book_id": long_id, "collapsed_groups": [group_id]}
            )
            self.assertTrue(persisted)
            self.assertEqual(state["active_book_id"], long_id)
            self.assertEqual(state["collapsed_groups"], [group_id])
            # 落盘后重新读也要还在（不能只在返回值里正确）
            self.assertEqual(store.get_ui_state()["active_book_id"], long_id)


# ---------------------------------------------------------------------------
# 7. 删分组即时清理 collapsedGroups + README 两处过时描述
# ---------------------------------------------------------------------------


class GroupDeleteCleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.js = _read(APP_JS)

    def test_delete_group_prunes_collapsed_state(self) -> None:
        block = _block(self.js, 'await bridge.apiPost("group/delete"', "syncBookViews()")
        self.assertIn("state.collapsedGroups.delete(group.id)", block)
        self.assertIn("scheduleUiStateSave()", block)

    def test_readme_import_result_wording_is_current(self) -> None:
        text = _read(README)
        # 实际实现是「逐个文件失败弹 toast + 全部结束后汇总一次」，不是逐文件结果表
        self.assertNotIn("导入结果会显示每个文件的成功 / 失败 / 跳过状态", text)
        self.assertIn("全部上传结束后", text)

    def test_readme_data_tree_lists_ui_state(self) -> None:
        text = _read(README)
        self.assertIn("ui_state.json", text)


# ---------------------------------------------------------------------------
# 8. _message_parts 判 Mapping 而不是 dict
# ---------------------------------------------------------------------------


class MessagePartsMappingTests(unittest.TestCase):
    def test_plain_dict_still_works(self) -> None:
        role, content, name = _message_parts(
            {"role": "user", "name": "Alice", "content": "dragon"}
        )
        self.assertEqual((role, content, name), ("user", "dragon", "Alice"))

    def test_dict_subclass_behaviour_unchanged(self) -> None:
        class _Msg(dict):
            pass

        role, content, name = _message_parts(_Msg(role="user", name="Bob", content="x"))
        self.assertEqual((role, content, name), ("user", "x", "Bob"))

    def test_readonly_mapping_is_not_silently_dropped(self) -> None:
        """`MappingProxyType` 没有 `.role` 属性，旧写法会返回空片段把消息吞掉。"""
        frozen = MappingProxyType({"role": "user", "name": "Alice", "content": "dragon"})
        role, content, name = _message_parts(frozen)
        self.assertEqual((role, content, name), ("user", "dragon", "Alice"))

    def test_scan_segments_keep_the_message_text(self) -> None:
        req = SimpleNamespace(
            contexts=[MappingProxyType({"role": "user", "name": "Alice", "content": "dragon"})],
            prompt="hello",
        )
        segments, _ = build_scan_segments(req, 3, True, "Bob")
        self.assertIn("dragon", " ".join(segments))

    def test_message_objects_still_go_through_getattr(self) -> None:
        message = SimpleNamespace(role="assistant", name="Bot", content="hi")
        self.assertEqual(_message_parts(message), ("assistant", "hi", "Bot"))


# ---------------------------------------------------------------------------
# 不做的 1 项：理由必须仍然成立
# ---------------------------------------------------------------------------


class RejectedItemsTests(unittest.TestCase):
    def test_save_ui_state_still_has_no_serial_queue(self) -> None:
        """第 9 项（防抖 POST 加串行队列）按报告建议不做。

        判据：后端 `save_ui_state()` 是整份替换 + 立即原子落盘，前端 500ms 防抖
        远大于本机写盘耗时，后到请求用的 payload 已是更新后的快照。
        如果将来真加了 `uiStateChain`，这条会红，提醒同步改文档里的「不做」理由。
        """
        js = _read(APP_JS)
        self.assertNotIn("uiStateChain", js)
        # 但仍必须是「整份替换」语义，否则加队列也无意义
        self.assertIn("function uiStatePayload()", js)
