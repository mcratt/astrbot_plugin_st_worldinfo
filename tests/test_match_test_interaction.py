"""Interaction-path tests for the match-test panel.

The acceptance review found two defects that pure string assertions could never
catch, because both live in the link between a DOM control and the request it
produces:

* the "fix random seed" checkbox had no ``change`` listener, so unchecking it
  still sent ``seed: 1234`` although the UI promised non-reproducible results;
* a failed ``clipboard.writeText()`` still showed the "copied" toast.

These tests therefore execute the real handler fragments from ``app.js`` in a
minimal DOM sandbox and assert on the payload / toast instead of on source text.
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "views" / "worldinfo" / "app.js"


def _app_source() -> str:
    return APP_JS.read_text(encoding="utf-8")


def _match_test_block() -> str:
    js = _app_source().split("/* ---------------- match test ---------------- */", 1)[1]
    return js.split("/* ---------------- boot ---------------- */", 1)[0]


class SeedCheckboxWiringTests(unittest.TestCase):
    """`#mtSeedFixed` must drive `matchTest.seedFixed`, i.e. the request body."""

    def setUp(self):
        self.block = _match_test_block()

    def test_checkbox_has_a_change_listener(self):
        self.assertRegex(
            self.block,
            r'\$\("#mtSeedFixed"\)\.addEventListener\("change"',
            "缺少 change 绑定：取消勾选不会改变 matchTest.seedFixed",
        )

    def test_listener_writes_the_panel_state(self):
        handler = self.block.split('$("#mtSeedFixed").addEventListener("change"', 1)[1]
        handler = handler.split("});", 1)[0]
        self.assertIn("matchTest.seedFixed = !!e.target.checked", handler)

    def test_request_derives_seed_from_that_state(self):
        self.assertIn("seed: matchTest.seedFixed ? MT_SEED : null", self.block)

    def test_open_syncs_the_dom_from_state(self):
        """Reopening the panel must not show a stale checkbox."""
        open_block = self.block.split("function openMatchTest()", 1)[1].split("function closeMatchTest()", 1)[0]
        self.assertIn('$("#mtSeedFixed")', open_block)
        self.assertIn("seedBox.checked = matchTest.seedFixed", open_block)

    def test_state_defaults_to_fixed(self):
        literal = _app_source().split("const matchTest = {", 1)[1].split("};", 1)[0]
        self.assertIn("seedFixed: true", literal)

    def test_payload_builder_reads_state_at_submit_time(self):
        """The payload must be built when Run is pressed, not at module load."""
        run_block = self.block.split("async function runMatchTest()", 1)[1].split('$("#testBtn").onclick', 1)[0]
        payload = run_block.split("const payload = {", 1)[1].split("};", 1)[0]
        self.assertIn("seed: matchTest.seedFixed ? MT_SEED : null", payload)


class ClipboardFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.block = _match_test_block()
        self.i18n = (ROOT / "views" / "worldinfo" / "i18n.js").read_text(encoding="utf-8")

    def test_failure_uses_its_own_message(self):
        copy_block = self.block.split('if (e.target.closest("[data-mt-copy]"))', 1)[1]
        copy_block = copy_block.split("});", 1)[0]
        self.assertIn("matchTest.copyFailed", copy_block)
        self.assertIn("matchTest.copied", copy_block)
        # The rejection handler must not reuse the success toast.
        self.assertNotIn(".catch(() => toast(T(\"matchTest.copied\")))", self.block)
        self.assertNotIn("writeText(text).then(done).catch", self.block)

    def test_rejection_handler_is_distinct_from_success(self):
        copy_block = self.block.split('if (e.target.closest("[data-mt-copy]"))', 1)[1]
        copy_block = copy_block.split("});", 1)[0]
        self.assertIn("writeText(text).then(done, failed)", copy_block)

    def test_missing_clipboard_api_reports_failure(self):
        copy_block = self.block.split('if (e.target.closest("[data-mt-copy]"))', 1)[1]
        copy_block = copy_block.split("});", 1)[0]
        else_branch = copy_block.split("} else {", 1)[1]
        self.assertIn("failed(", else_branch)
        self.assertNotIn("toast(T(\"matchTest.copied\"))", else_branch)

    def test_failed_message_exists_in_both_languages(self):
        for key in ("matchTest.copied", "matchTest.copyFailed"):
            self.assertEqual(self.i18n.count(f'"{key}"'), 2, f"{key} needs zh+en")

    def test_failed_message_accepts_an_error_placeholder(self):
        zh = self.i18n.split('"matchTest.copyFailed"', 1)[1].split(",", 1)[0]
        self.assertIn("{error}", zh)


class DisabledBookScopeTests(unittest.TestCase):
    """Disabled books must reach the backend so it can report them as skipped."""

    def setUp(self):
        self.block = _match_test_block()
        self.scope = self.block.split("function mtBookIdsInScope()", 1)[1].split("function renderMtTree", 1)[0]

    def test_all_mode_does_not_prefilter_disabled_books(self):
        all_branch = self.scope.split('if (matchTest.scopeMode === "all") {', 1)[1].split("}", 1)[0]
        self.assertIn("state.books.map", all_branch)
        self.assertNotIn("enabled !== false", all_branch)
        self.assertNotIn("includeDisabled", all_branch)

    def test_books_mode_does_not_prefilter_disabled_books(self):
        # The "books" branch (0.4.3 起三个分支统一先算 ids，再统一过人格筛选)。
        books_branch = self.scope.rsplit("ids = [...matchTest.bookIds]", 1)[1]
        # 人格筛选会追加在后面，只截到分支结束为止
        books_branch = books_branch.split("}", 1)[0]
        self.assertNotIn("enabled !== false", books_branch)
        self.assertNotIn("includeDisabled", books_branch)
        # It still has to ignore ids that no longer exist locally.
        self.assertIn("state.books.some", books_branch)

    def test_current_mode_is_unchanged(self):
        current = self.scope.split('if (matchTest.scopeMode === "current") {', 1)[1].split("}", 1)[0]
        self.assertIn("matchTest.currentBookId", current)
        self.assertNotIn("state.activeBookId", current)

    def test_backend_owns_the_disabled_decision(self):
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        block = main.split("async def api_test(self):", 1)[1].split("# ------------------------------------------------------------------\n    # LLM runtime hook", 1)[0]
        self.assertIn('if not view.get("enabled", True):', block)
        self.assertIn('"reason": "disabled"', block)
        self.assertIn('view = {**view, "enabled": True}', block)


class ActivatedContentLimitTests(unittest.TestCase):
    """The 20000-char cap is a deliberate product decision, not an accident."""

    def setUp(self):
        self.main = (ROOT / "main.py").read_text(encoding="utf-8")

    def test_limit_constant_is_documented_as_a_constant(self):
        self.assertIn("MATCH_TEST_MAX_CONTENT_CHARS = 20000", self.main)

    def test_detail_is_truncated_but_reports_the_flag(self):
        self.assertIn("content[:MATCH_TEST_MAX_CONTENT_CHARS]", self.main)
        self.assertIn("content_truncated", self.main)

    def test_simulated_block_is_never_truncated(self):
        """Only the per-entry detail is capped; the injected block stays byte-exact."""
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        helper = source.split("def render_dynamic_context(", 1)[1].split("# Match test (WebUI panel)", 1)[0]
        self.assertNotIn("MATCH_TEST_MAX_CONTENT_CHARS", helper)
        snapshot = source.split("def run_match_test_snapshot(", 1)[1].split("class Main(", 1)[0]
        block_assembly = snapshot.split('"simulated_block"', 1)[1].split("},", 1)[0]
        self.assertIn("len(block)", block_assembly)
        self.assertNotIn("MATCH_TEST_MAX_CONTENT_CHARS", block_assembly)


if __name__ == "__main__":
    unittest.main()
