#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for scripts/check_scene_variables.py (platform variable gate)."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
import check_scene_variables as cv  # noqa: E402


def stub(fields=None, exit_code=0):
    def _g(args, timeout=90):
        if exit_code != 0:
            return exit_code, {"error": "boom"}
        return 0, {"work_branch": "main", "custom_fields": fields or [],
                   "linked_repos": []}
    return _g


class SceneVarsTest(unittest.TestCase):
    def run_check(self, g, required=cv.DEFAULT_REQUIRED):
        orig = cv.grape
        cv.grape = g
        try:
            return cv.check("s-1", "acme/demo", required)
        finally:
            cv.grape = orig

    def test_configured_token_passes(self):
        rec = self.run_check(stub([{"name": "TOKEN", "has_value": True, "is_secret": True}]))
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["missing"], [])
        self.assertEqual(rec["advice"], "")

    def test_absent_token_is_a_human_gate(self):
        rec = self.run_check(stub([]))
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["missing"][0]["reason"], "not declared")
        self.assertIn("未配置平台变量", rec["advice"])

    def test_declared_but_empty_token_is_missing(self):
        rec = self.run_check(stub([{"name": "TOKEN", "has_value": False}]))
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["missing"][0]["reason"], "has_value is false")

    def test_multiple_required(self):
        g = stub([{"name": "TOKEN", "has_value": True},
                  {"name": "FEISHU_WEBHOOK", "has_value": False}])
        rec = self.run_check(g, ("TOKEN", "FEISHU_WEBHOOK"))
        self.assertFalse(rec["ok"])
        self.assertEqual([m["name"] for m in rec["missing"]], ["FEISHU_WEBHOOK"])

    def test_cli_failure_is_not_a_variable_verdict(self):
        rec = self.run_check(stub(exit_code=403))
        self.assertEqual(rec["findings"][0]["code"], "V1")
        self.assertFalse(rec["ok"])

    def test_missing_inputs(self):
        rec = cv.check("", "acme/demo")
        self.assertEqual(rec["findings"][0]["code"], "V0")

    def test_exit_codes(self):
        orig = cv.grape
        try:
            cv.grape = stub([])
            self.assertEqual(cv.main(["--scene-id", "s-1", "--repo", "acme/demo"]), 3)
            cv.grape = stub([{"name": "TOKEN", "has_value": True}])
            self.assertEqual(cv.main(["--scene-id", "s-1", "--repo", "acme/demo"]), 0)
            cv.grape = stub(exit_code=403)
            self.assertEqual(cv.main(["--scene-id", "s-1", "--repo", "acme/demo"]), 1)
        finally:
            cv.grape = orig


if __name__ == "__main__":
    unittest.main()