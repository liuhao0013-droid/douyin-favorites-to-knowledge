"""Regression tests for the three maintenance gaps found in review."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from douyin_favorites_knowledge import cli, summary_provider as sp


class UserTermsTests(unittest.TestCase):
    def tearDown(self):
        sp._USER_TERMS_PATH = None
        sp._USER_TERMS = frozenset()

    def test_confirmed_term_leaves_review_and_blocks_off_dictionary_auto(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "canonical_terms.json"
            sp.set_user_terms_path(path)
            self.assertTrue(sp._canonical_check("LlamaIndex")[1] == ["llamaindex"])

            added = sp.add_user_terms(["LlamaIndex"])
            self.assertEqual(added, ["llamaindex"])
            self.assertEqual(sp._canonical_check("LlamaIndex"), (True, []))

            # Reload simulates the next process reading the persisted dictionary.
            sp.set_user_terms_path(path)
            self.assertEqual(sp._canonical_check("LlamaIndex"), (True, []))

    def test_builtin_terms_are_not_persisted_as_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "canonical_terms.json"
            sp.set_user_terms_path(path)
            self.assertEqual(sp.add_user_terms(["Claude", "AGENTS.md"]), [])


class AcceptedReviewTests(unittest.TestCase):
    def test_detects_applied_suggestion_only(self):
        note = """---\ntitle: t\n---\n\n### 转录\n\n我看到nebius和LlamaIndex。\n\n### 校对建议\n\n以下改动来自免费模型清单校对：\n\n- 「nebus」→「nebius」（来源: Xing；理由: 厂商名）\n- 「cloud」→「Claude」（来源: R1；理由: 未采纳）\n\n## Source\n"""
        transcript = "我看到nebius和LlamaIndex。"
        terms = cli._accepted_review_terms(note, transcript)
        self.assertIn("nebius", terms)
        self.assertNotIn("Claude", terms)

    def test_no_review_section(self):
        self.assertEqual(cli._accepted_review_terms("### 转录\n\n正文", "正文"), [])


class FreshProofreadFailureTests(unittest.TestCase):
    def test_errors_are_reported_as_pending(self):
        config = SimpleNamespace(
            proofreading_stage=lambda: SimpleNamespace(enabled=True, provider="free_consensus"),
            ledger_path=Path("unused-ledger.sqlite3"),
        )
        item = {
            "aweme_id": "123", "title": "t", "transcript": "正文",
            "transcript_status": "success", "transcript_source": "siliconflow_sensevoice",
        }
        result = {
            "transcript": "正文", "auto_fixes": [], "review": [],
            "errors": ["R1: unavailable"], "models": [],
        }
        emitted = []
        with mock.patch.object(cli, "proofread_free", return_value=result), \
             mock.patch.object(cli, "_print", side_effect=emitted.append), \
             mock.patch.object(sp, "set_user_terms_path"):
            cli._apply_free_proofread([item], config)
        self.assertTrue(emitted, "failed proofread must emit a visible report")
        report = emitted[-1]
        self.assertEqual(report["pending"][0]["aweme_id"], "123")
        self.assertIn("proofread", report["hint"])
        self.assertEqual(item["proofread_errors"], ["R1: unavailable"])


if __name__ == "__main__":
    unittest.main()
