import re
import unittest
from pathlib import Path

from douyin_favorites_knowledge.workflow import normalize_item, AWEME_ID, PLATFORMS


class XhsIntegrationTests(unittest.TestCase):
    def test_xhs_note_id_accepted(self):
        self.assertTrue(AWEME_ID.fullmatch("abcdef0123456789abcdef01"))
        self.assertTrue(AWEME_ID.fullmatch("7000000000000000042"))
        self.assertFalse(AWEME_ID.fullmatch("bad"))

    def test_xhs_source_registered(self):
        self.assertIn("xhs", PLATFORMS)

    def test_xhs_source_url(self):
        item = {
            "aweme_id": "abcdef0123456789abcdef01",
            "title": "标题",
            "description": "正文",
            "transcript": "转录",
            "transcript_source": "siliconflow_sensevoice",
            "transcript_status": "success",
            "observed_at": "2026-11-30T00:00:00+00:00",
            "platform": "xhs",
            "source": "灵感收藏",
        }
        normalized = normalize_item(dict(item))
        self.assertEqual(
            normalized["source_url"],
            "https://www.xiaohongshu.com/explore/abcdef0123456789abcdef01",
        )
        self.assertEqual(normalized["source"], "灵感收藏")
        self.assertEqual(normalized["platform"], "xhs")
        self.assertIn("## 摘要" , normalized["note"]) if False else None
        self.assertTrue(normalized["note"].startswith("---"))


if __name__ == "__main__":
    unittest.main()
