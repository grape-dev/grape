#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Doc guard: the station keeps the Agent feedback review right before handoff / tasks complete."""
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def read(rel):
    with open(os.path.join(ROOT, rel), "r", encoding="utf-8") as f:
        return f.read()


class FeedbackReviewDocTest(unittest.TestCase):
    def test_skill_md_keeps_review_step_before_complete(self):
        text = read("SKILL.md")
        self.assertIn("Agent feedback 审视", text)
        self.assertIn("references/feedback-review.md", text)
        self.assertLess(text.index("Agent feedback 审视"), text.index("grape tasks complete"))

    def test_skill_md_states_the_limits(self):
        text = read("SKILL.md")
        for token in ("≤2 条", "429 即停", "失败静默"):
            self.assertIn(token, text)

    def test_reference_carries_template_and_traceability(self):
        ref = read(os.path.join("references", "feedback-review.md"))
        for token in (
            "grape feedback submit --json",
            "--json-out",
            "feedback-submitted:env-scope",
            "source_agent",
            "skill_version",
            "repro",
            "expected",
            "actual",
            "Agent feedback 审视：已提交 #{feedback_id}",
        ):
            self.assertIn(token, ref)

    def test_skill_md_within_size_gate(self):
        self.assertLessEqual(len(read("SKILL.md").splitlines()), 130)


if __name__ == "__main__":
    unittest.main()
