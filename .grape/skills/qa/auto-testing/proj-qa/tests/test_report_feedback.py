#!/usr/bin/env python3
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import report_feedback as rf  # noqa: E402


def args(**kw):
    class A:
        pass
    a = A()
    a.__dict__.update({"scene": "s", "skill": "proj-qa", "severity": "stability",
                       "phenomenon": "缺 scene.json 时不报 blocker",
                       "repro": "构造空 payload", "expected": "REJECT", "actual": "PASS",
                       "repo": "o/r", "dry_run": True})
    a.__dict__.update(kw)
    return a


class TestFeedback(unittest.TestCase):
    def test_title_prefix_and_skill(self):
        t = rf.title_for("proj-qa", "缺 scene.json 时不报 blocker")
        self.assertTrue(t.startswith("[call_feedback] proj-qa"))

    def test_body_has_scene_skill(self):
        b = rf.body_for(args())
        self.assertIn("场景：s", b)
        self.assertIn("proj-qa", b)
        self.assertIn("期望 vs 实际", b)
        self.assertIn("标签：场景自进化", b)

    def test_duplicate_skip(self):
        def fake_grape(a, timeout=90):
            return 0, json.dumps({"issues": [
                {"number": 9, "title": "[call_feedback] proj-qa 缺scene.json时不报blocker", "state": "open"}]}), ""
        old = rf.grape
        rf.grape = fake_grape
        try:
            dup, _ = rf.find_duplicate("o/r", "proj-qa", "缺 scene.json 时不报 blocker")
        finally:
            rf.grape = old
        self.assertIsNotNone(dup)
        self.assertEqual(dup["number"], 9)

    def test_dry_run(self):
        argv = sys.argv
        sys.argv = ["report_feedback.py", "--scene", "s", "--skill", "proj-qa",
                    "--severity", "stability", "--phenomenon", "p",
                    "--expected", "e", "--actual", "a", "--repo", "o/r", "--dry-run"]
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                rc = rf.main()
        finally:
            sys.argv = argv
        self.assertEqual(rc, 3)
        self.assertTrue(json.loads(buf.getvalue())["title"].startswith("[call_feedback]"))


if __name__ == "__main__":
    unittest.main()