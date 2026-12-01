"""Adversarial tests for the free two-model consensus proofreading.

These cases come from an adversarial review of the shipped code: every one
of them used to either auto-apply an unsafe fix or silently swallow a
disagreement. Keep them as a regression net.
"""

import unittest

from douyin_favorites_knowledge.summary_provider import (
    apply_consensus_fixes,
    classify_consensus,
)


def _vote(model, wrong, right):
    return {"model": model, "items": [{"wrong": wrong, "right": right, "reason": "r"}]}


class ConsensusTests(unittest.TestCase):
    def test_same_model_overlap_is_not_consensus(self):
        lists = [
            {"model": "Xing", "items": [
                {"wrong": "cloud", "right": "Claude", "reason": "r"},
                {"wrong": "充cloud的会员", "right": "充Claude的会员", "reason": "r"},
            ]},
            _vote("R1", "不相关", "无关"),
        ]
        plan = classify_consensus(lists, "我充cloud的会员。")
        self.assertEqual(plan["auto"], [])
        self.assertEqual(len(plan["review"]), 2)

    def test_same_fragment_different_correction_is_disagreement(self):
        plan = classify_consensus(
            [_vote("A", "cloud", "Claude"), _vote("B", "cloud", "Copilot")],
            "充cloud会员",
        )
        self.assertEqual(plan["auto"], [])
        self.assertEqual(len(plan["review"]), 2)
        for entry in plan["review"]:
            self.assertIn("models disagree", entry["note"])

    def test_granularity_difference_still_reaches_consensus(self):
        plan = classify_consensus(
            [
                _vote("R1", "充cloud的会员", "充Claude的会员"),
                {"model": "Xing", "items": [
                    {"wrong": "cloud", "right": "Claude", "reason": "r"},
                    {"wrong": "jamy奶奶", "right": "Claude", "reason": "r"},
                ]},
            ],
            "我充cloud的会员，jamy奶奶写稿。",
        )
        self.assertEqual(len(plan["auto"]), 1)
        self.assertEqual(plan["auto"][0]["wrong"], "cloud")
        self.assertEqual(plan["auto"][0]["right"], "Claude")
        result = apply_consensus_fixes("我充cloud的会员，jamy奶奶写稿。", plan["auto"])
        self.assertEqual(result["transcript"], "我充Claude的会员，jamy奶奶写稿。")

    def test_off_dictionary_agreement_is_not_auto_applied(self):
        plan = classify_consensus(
            [_vote("A", "ja", "Copilot"), _vote("B", "ja最近", "Copilot最近")],
            "ja最近也爆发了",
        )
        self.assertEqual(plan["auto"], [])
        self.assertEqual(len(plan["review"]), 2)
        self.assertTrue(any("off-dictionary" in r.get("note", "") for r in plan["review"]))

    def test_noise_fix_is_filtered_from_auto_and_review(self):
        plan = classify_consensus(
            [_vote("A", "challenging", "challenging"), _vote("B", "challenging", "challenging")],
            "challenging",
        )
        self.assertEqual(plan["auto"], [])
        self.assertEqual(plan["review"], [])

    def test_ambiguous_anchor_goes_to_review(self):
        plan = classify_consensus(
            [_vote("A", "abc", "Alpha"), _vote("B", "abc", "Alpha")],
            "abc ... abc ...",
        )
        self.assertEqual(plan["auto"], [])
        self.assertEqual(len(plan["review"]), 2)
        for entry in plan["review"]:
            self.assertIn("fragment not unique", entry["note"])

    def test_fixes_apply_on_original_text_without_chaining(self):
        transcript = "把cloud写进文件。"
        result = apply_consensus_fixes(transcript, [
            {"wrong": "cloud", "right": "Claude"},
            {"wrong": "Claude", "right": "Copilot"},
        ])
        self.assertEqual(result["transcript"], "把Claude写进文件。")
        # The second fix's wrong text is absent from the ORIGINAL transcript,
        # so it is skipped instead of matching text introduced by the first fix.
        self.assertEqual(len(result["applied"]), 1)

    def test_overlapping_spans_skip_the_second_fix(self):
        transcript = "把cloud的会员写进文件。"
        result = apply_consensus_fixes(transcript, [
            {"wrong": "cloud的会员", "right": "Claude会员"},
            {"wrong": "cloud", "right": "Copilot"},
        ])
        self.assertEqual(result["transcript"], "把Claude会员写进文件。")
        self.assertEqual(len(result["applied"]), 1)


if __name__ == "__main__":
    unittest.main()
