import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "favorites.json"
PYTHONPATH = str(ROOT / "src")
sys.path.insert(0, PYTHONPATH)

from douyin_favorites_knowledge import summary_provider  # noqa: E402
from douyin_favorites_knowledge.cli import main  # noqa: E402
from douyin_favorites_knowledge.config import default_config_path, load_config  # noqa: E402
from douyin_favorites_knowledge.workflow import (  # noqa: E402
    normalize_item,
    note_has_summary,
    note_transcript,
)


def cli(config: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = PYTHONPATH
    return subprocess.run(
        [sys.executable, "-m", "douyin_favorites_knowledge", "--config", str(config), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


class SummaryProviderTests(unittest.TestCase):
    def setUp(self):
        self.key_patch = patch.dict(os.environ, {"SILICONFLOW_API_KEY": "test-key-1234567890"}, clear=False)
        self.key_patch.start()

    def tearDown(self):
        self.key_patch.stop()

    def test_post_payload_and_clean_output(self):
        seen: dict = {}

        def fake_post(endpoint, key, payload):
            seen.update({"endpoint": endpoint, "key": key, "payload": payload})
            return "<think>internal</think>\n这是一段客观摘要。\n"

        result = summary_provider.generate_summary(
            "测试标题", "转录正文内容", model="test/model", post=fake_post
        )
        self.assertEqual(seen["key"], "test-key-1234567890")
        self.assertEqual(seen["payload"]["model"], "test/model")
        self.assertIs(seen["payload"]["enable_thinking"], False)
        self.assertIn("测试标题", seen["payload"]["messages"][1]["content"])
        self.assertIn("转录正文内容", seen["payload"]["messages"][1]["content"])
        self.assertEqual(result["summary"], "这是一段客观摘要。")
        self.assertFalse(result["truncated"])

    def test_truncation_reports_flag(self):
        seen: dict = {}

        def fake_post(endpoint, key, payload):
            seen["body"] = payload["messages"][1]["content"]
            return "摘要。"

        result = summary_provider.generate_summary(
            "标题", "字" * 100, max_chars=10, post=fake_post
        )
        self.assertTrue(result["truncated"])
        self.assertIn("转录已截断", seen["body"])

    def test_missing_key_and_empty_transcript(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                summary_provider.generate_summary("标题", "转录", post=lambda *a: "摘要。")
        with self.assertRaises(ValueError):
            summary_provider.generate_summary("标题", "   ", post=lambda *a: "摘要。")

    def test_unsafe_model_output_rejected(self):
        with self.assertRaises(ValueError):
            summary_provider.generate_summary("标题", "转录", post=lambda *a: "<think>未闭合的摘要。")
        with self.assertRaises(ValueError):
            summary_provider.generate_summary("标题", "转录", post=lambda *a: "   ")

    def test_check_environment(self):
        self.assertTrue(summary_provider.check_environment()["ready"])
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(summary_provider.check_environment()["ready"])


class AnalyzeAutoCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config_path = self.root / "config.json"
        self.knowledge = self.root / "notes"
        self.knowledge.mkdir()
        payload = {
            "schema_version": 1,
            "knowledge_dir": "notes",
            "ledger_path": "ledger.sqlite3",
        }
        self.config_path.write_text(json.dumps(payload), encoding="utf-8")
        self.config = load_config(self.config_path)
        self.item = normalize_item(
            {
                "aweme_id": "7000000000000000099",
                "title": "测试标题",
                "author": "作者",
                "description": "描述",
                "transcript": "这是口播转录正文。",
                "transcript_source": "provided",
                "transcript_status": "success",
                "tags": [],
                "observed_at": "2026-11-28T00:00:00+00:00",
                "source": "import",
            }
        )
        self.note_path = self.knowledge / "note.md"
        self.note_path.write_text(self.item["note"], encoding="utf-8")
        self.key_patch = patch.dict(os.environ, {"SILICONFLOW_API_KEY": "test-key-1234567890"})
        self.key_patch.start()

    def tearDown(self):
        self.key_patch.stop()
        self.temp.cleanup()

    def _run(self, *args):
        out = StringIO()
        with redirect_stdout(out):
            code = main(["--config", str(self.config_path), "analyze-auto", *args])
        return code, json.loads(out.getvalue())

    @patch("douyin_favorites_knowledge.cli.generate_summary")
    def test_auto_writes_summary(self, mock_generate):
        mock_generate.return_value = {
            "summary": "自动生成的摘要。",
            "model": "test/model",
            "chars_used": 9,
            "truncated": False,
        }
        code, payload = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(payload["written"], 1)
        text = self.note_path.read_text(encoding="utf-8")
        self.assertTrue(note_has_summary(text))
        self.assertIn("自动生成的摘要。", text)
        self.assertEqual(note_transcript(text), "这是口播转录正文。")

    @patch("douyin_favorites_knowledge.cli.generate_summary")
    def test_auto_dry_run_does_not_write(self, mock_generate):
        mock_generate.return_value = {
            "summary": "预览摘要。", "model": "m", "chars_used": 9, "truncated": False
        }
        code, payload = self._run("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(payload["results"][0]["status"], "dry_run")
        self.assertFalse(note_has_summary(self.note_path.read_text(encoding="utf-8")))

    @patch("douyin_favorites_knowledge.cli.generate_summary")
    def test_auto_skips_summarized_unless_force(self, mock_generate):
        from douyin_favorites_knowledge.workflow import apply_summary

        self.note_path.write_text(apply_summary(self.item["note"], "旧摘要。"), encoding="utf-8")
        code, payload = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(payload["processed"], 0)

        mock_generate.return_value = {
            "summary": "新摘要。", "model": "m", "chars_used": 9, "truncated": False
        }
        code, payload = self._run("--force")
        self.assertEqual(code, 0)
        self.assertEqual(payload["written"], 1)
        self.assertIn("新摘要。", self.note_path.read_text(encoding="utf-8"))

    @patch("douyin_favorites_knowledge.cli.generate_summary")
    def test_auto_error_is_isolated(self, mock_generate):
        mock_generate.side_effect = RuntimeError("summary API http error 401")
        code, payload = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(payload["errors"], 1)
        self.assertIn("401", payload["results"][0]["error"])
        self.assertFalse(note_has_summary(self.note_path.read_text(encoding="utf-8")))

    def test_auto_requires_key(self):
        with patch.dict(os.environ, {}, clear=True):
            out = StringIO()
            with redirect_stdout(out):
                code = main(["--config", str(self.config_path), "analyze-auto"])
            self.assertEqual(code, 1)


class SyncAutoSummaryTests(unittest.TestCase):
    """Sync promotes first, then writes summaries without touching the ledger."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.config_path = self.root / "config.json"
        self.knowledge = self.root / "notes"
        self.knowledge.mkdir()
        self.config_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "knowledge_dir": "notes",
                    "ledger_path": "ledger.sqlite3",
                }
            ),
            encoding="utf-8",
        )
        self.items = json.loads(FIXTURE.read_text(encoding="utf-8"))["items"]
        self.env_patch = patch.dict(os.environ, {"SILICONFLOW_API_KEY": "test-key-1234567890"})
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.temp.cleanup()

    def _run_sync(self, *args):
        out = StringIO()
        with patch(
            "douyin_favorites_knowledge.cli.collect_browser_favorites",
            return_value=self.items,
        ), redirect_stdout(out):
            code = main(["--config", str(self.config_path), "sync", *args])
        return code, (json.loads(out.getvalue()) if out.getvalue().strip() else {})

    @patch("douyin_favorites_knowledge.cli.generate_summary")
    def test_sync_writes_summary_after_promote(self, mock_generate):
        mock_generate.return_value = {
            "summary": "同步时生成的摘要。", "model": "m", "chars_used": 71, "truncated": False
        }
        code, payload = self._run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "committed")
        self.assertEqual(payload["promoted_count"], 2)
        self.assertEqual(payload["summary_written"], 2)
        self.assertEqual(payload["summary_errors"], 0)
        for path in self.knowledge.glob("*.md"):
            self.assertIn("同步时生成的摘要。", path.read_text(encoding="utf-8"))

    @patch("douyin_favorites_knowledge.cli.generate_summary")
    def test_no_summary_flag_skips_api(self, mock_generate):
        code, payload = self._run_sync("--no-summary")
        self.assertEqual(code, 0)
        mock_generate.assert_not_called()
        self.assertNotIn("summary_written", payload)
        for path in self.knowledge.glob("*.md"):
            self.assertFalse(note_has_summary(path.read_text(encoding="utf-8")))

    @patch("douyin_favorites_knowledge.cli.generate_summary")
    def test_summary_failure_does_not_rollback_promote(self, mock_generate):
        mock_generate.side_effect = RuntimeError("summary API http error 401")
        code, payload = self._run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "committed")
        self.assertEqual(payload["promoted_count"], 2)
        self.assertEqual(payload["summary_errors"], 2)
        self.assertEqual(len(list(self.knowledge.glob("*.md"))), 2)

    @patch("douyin_favorites_knowledge.cli.generate_summary")
    def test_dry_run_does_not_generate(self, mock_generate):
        code, payload = self._run_sync("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "dry_run")
        mock_generate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
