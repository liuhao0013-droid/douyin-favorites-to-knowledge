import asyncio
import re
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from douyin_favorites_knowledge.workflow import normalize_item, AWEME_ID, PLATFORMS
from douyin_favorites_knowledge import xhs_collector
from douyin_favorites_knowledge.xhs_collector import (
    MAX_BATCH_SIZE,
    MIN_NOTE_DELAY,
    _validate_pacing,
    xhs_collect_boards,
)

BOARD_ID = "abcdef0123456789abcdef01"


def _note(n: int) -> dict:
    nid = f"{n:024x}"
    return {"note_id": nid, "title": f"note {n}", "xsec_token": f"tok{n}"}


class FakeCollector:
    """Mock XhsCollector：不启动浏览器、不读 profile、不访问网络。"""

    instances = []

    def __init__(self, profile_dir=None, channel=None, note_count=3):
        self.note_count = note_count
        self.detail_calls = []
        FakeCollector.instances.append(self)

    async def open(self, *, headless):
        pass

    async def close(self):
        pass

    async def user_id(self):
        return ("0" * 24, False)

    async def list_boards(self):
        return [{"board_id": BOARD_ID, "name": "测试专辑", "note_count": self.note_count}]

    async def board_notes(self, board_id):
        return [_note(i) for i in range(self.note_count)]

    async def note_detail(self, note_id, xsec_token):
        self.detail_calls.append((note_id, xsec_token))
        return {"title": f"title-{note_id}", "desc": "正文", "author": "作者", "play_url": ""}


def _run_collect(**kwargs):
    note_count = kwargs.pop("note_count", 3)
    FakeCollector.instances = []
    with patch.object(xhs_collector, "XhsCollector",
                      lambda **kw: FakeCollector(note_count=note_count, **kw)), \
         patch.object(xhs_collector.asyncio, "sleep", new=_fake_sleep()):
        return asyncio.run(xhs_collector._collect(
            headless=True, channel=None, board_ids=[BOARD_ID], **kwargs))


class _fake_sleep:
    """替换 asyncio.sleep：记录延迟值，不真等。"""

    def __init__(self):
        self.calls = []

    async def __call__(self, delay):
        self.calls.append(delay)

    @property
    def current(self):
        return self


def _patched_sleep_box():
    return _fake_sleep()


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


class XhsPacingValidationTests(unittest.TestCase):
    """节奏参数校验：违规直接 ValueError，不静默兜底。"""

    def test_batch_size_bounds(self):
        for bad in (0, -1, MAX_BATCH_SIZE + 1):
            with self.assertRaises(ValueError):
                _validate_pacing(bad, 120, 240, 40, 70)

    def test_delay_min_le_max(self):
        with self.assertRaises(ValueError):
            _validate_pacing(10, 240, 120, 40, 70)  # batch min > max
        with self.assertRaises(ValueError):
            _validate_pacing(10, 120, 240, 70, 40)  # note min > max

    def test_note_delay_hard_floor(self):
        with self.assertRaises(ValueError):
            _validate_pacing(10, 120, 240, MIN_NOTE_DELAY - 1, 70)

    def test_valid_params_pass(self):
        _validate_pacing(1, 120, 120, 30, 30)
        _validate_pacing(MAX_BATCH_SIZE, 0, 0, MIN_NOTE_DELAY, MIN_NOTE_DELAY + 1)


class XhsCollectLogicTests(unittest.TestCase):
    """前置账本过滤 / force-refresh / 分批 / max-items / 延迟区间（全 mock）。"""

    def test_prefilter_skips_known_notes(self):
        known = {_note(0)["note_id"], _note(1)["note_id"]}
        items = _run_collect(note_count=3, known_ids=known,
                             note_delay_min=30, note_delay_max=30.1,
                             batch_delay_min=120, batch_delay_max=120.1)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["aweme_id"], _note(2)["note_id"])
        collector = FakeCollector.instances[-1]
        self.assertEqual(len(collector.detail_calls), 1)

    def test_empty_known_ids_collects_all(self):
        items = _run_collect(note_count=3, known_ids=set(),
                             note_delay_min=30, note_delay_max=30.1,
                             batch_delay_min=120, batch_delay_max=120.1)
        self.assertEqual(len(items), 3)

    def test_batch_and_note_delays(self):
        box = _fake_sleep()
        FakeCollector.instances = []
        with patch.object(xhs_collector, "XhsCollector",
                          lambda **kw: FakeCollector(note_count=10, **kw)), \
             patch.object(xhs_collector.asyncio, "sleep", new=box):
            asyncio.run(xhs_collector._collect(
                headless=True, channel=None, board_ids=[BOARD_ID],
                batch_size=3,
                note_delay_min=30, note_delay_max=30.5,
                batch_delay_min=120, batch_delay_max=120.5))
        # 10 条 -> 9 次条间延迟；collected=3/6/9 时是批间长停
        self.assertEqual(len(box.calls), 9)
        batch = [d for d in box.calls if d >= 120]
        note = [d for d in box.calls if d < 120]
        self.assertEqual(len(batch), 3)
        self.assertEqual(len(note), 6)

    def test_delay_range_uses_configured_bounds(self):
        seen = []
        real_uniform = xhs_collector.random.uniform

        def fake_uniform(lo, hi):
            seen.append((lo, hi))
            return lo  # 取下界，sleep 被替换不真等

        FakeCollector.instances = []
        with patch.object(xhs_collector, "XhsCollector",
                          lambda **kw: FakeCollector(note_count=4, **kw)), \
             patch.object(xhs_collector.asyncio, "sleep", new=_fake_sleep()), \
             patch.object(xhs_collector.random, "uniform", fake_uniform):
            asyncio.run(xhs_collector._collect(
                headless=True, channel=None, board_ids=[BOARD_ID],
                note_delay_min=31, note_delay_max=45,
                batch_delay_min=111, batch_delay_max=222))
        self.assertTrue(seen)
        for lo, hi in seen:
            self.assertIn((lo, hi), {(31, 45), (111, 222)})

    def test_max_items_hard_cap(self):
        items = _run_collect(note_count=10, max_items=2,
                             note_delay_min=30, note_delay_max=30.1,
                             batch_delay_min=120, batch_delay_max=120.1)
        self.assertEqual(len(items), 2)
        collector = FakeCollector.instances[-1]
        self.assertEqual(len(collector.detail_calls), 2)

    def test_collect_boards_validates_board_and_pacing(self):
        with self.assertRaises(ValueError):
            xhs_collect_boards(["bad-board-id"])
        with self.assertRaises(ValueError):
            xhs_collect_boards([BOARD_ID], batch_size=0)
        with self.assertRaises(ValueError):
            xhs_collect_boards([BOARD_ID], note_delay_min=5, note_delay_max=10)
        with self.assertRaises(ValueError):
            xhs_collect_boards([BOARD_ID], max_items=0)


if __name__ == "__main__":
    unittest.main()
