#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for scripts/check_verdict.py (deliverable coverage, worst-case total, result enum)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "scripts", "check_verdict.py")


def run(req, ver):
    tmp = tempfile.mkdtemp()
    a, b = os.path.join(tmp, "req.json"), os.path.join(tmp, "ver.json")
    with open(a, "w", encoding="utf-8") as f:
        json.dump(req, f, ensure_ascii=False)
    with open(b, "w", encoding="utf-8") as f:
        json.dump(ver, f, ensure_ascii=False)
    return subprocess.run([sys.executable, SCRIPT, "--requirement", a, "--verdict", b],
                          capture_output=True, text=True, encoding="utf-8",
                          env=dict(os.environ, PYTHONIOENCODING="utf-8"))


REQ = {"schema": "proj-requirement/v1", "deliverables": [{"id": "A"}, {"id": "B"}]}


def verdict(result="PASS", a=True, b=True, drop=()):
    items = []
    if "A" not in drop:
        items.append({"id": "A", "pass": a, "evidence": "PR #1"})
    if "B" not in drop:
        items.append({"id": "B", "pass": b, "evidence": "PR #2"})
    return {"schema": "qa-verdict/v1", "result": result, "deliverables": items}


class CoverageTest(unittest.TestCase):
    def test_all_pass_with_pass_total_is_ok(self):
        p = run(REQ, verdict())
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_missing_deliverable_blocks(self):
        p = run(REQ, verdict(drop=("B",)))
        self.assertEqual(p.returncode, 1)
        self.assertIn("缺交付项", p.stdout)

    def test_failing_deliverable_cannot_be_pass(self):
        p = run(REQ, verdict(result="PASS", b=False))
        self.assertEqual(p.returncode, 1)
        self.assertIn("最差项", p.stdout)

    def test_reject_total_with_failing_item_is_ok(self):
        p = run(REQ, verdict(result="REJECT", b=False))
        self.assertEqual(p.returncode, 0, p.stdout)

    def test_unknown_result_value_blocks(self):
        for bad in ("PASSED", "OK", "通过", ""):
            p = run(REQ, verdict(result=bad))
            self.assertEqual(p.returncode, 1, bad)
            self.assertIn("result", p.stdout)

    def test_conditional_total_is_accepted(self):
        p = run(REQ, verdict(result="CONDITIONAL"))
        self.assertEqual(p.returncode, 0, p.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)