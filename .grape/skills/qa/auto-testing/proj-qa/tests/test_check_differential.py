#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_differential.py 三态 fixtures 自测（C1）。

仅使用 Python 标准库；构造临时树，不依赖 git 工作树与网络。
"""
import importlib.util
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURE_DIR = os.path.join(HERE, "fixtures", "diff")
SCRIPT = os.path.join(os.path.dirname(HERE), "scripts", "check_differential.py")


def load_module():
    spec = importlib.util.spec_from_file_location("check_differential", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULE = load_module()


class DifferentialFixturesTest(unittest.TestCase):
    def run_fixture(self, name):
        payload, code = MODULE.run_fixture(os.path.join(FIXTURE_DIR, name + ".json"))
        self.assertEqual(payload.get("expect_match"), True, payload)
        return payload, code

    def test_discriminative(self):
        payload, code = self.run_fixture("discriminative")
        self.assertEqual(code, 0)
        self.assertEqual(payload["result"], "discriminative")
        self.assertEqual(payload["base_exit"], 1)
        self.assertEqual(payload["head_exit"], 0)
        self.assertFalse(payload["observation_equal"])

    def test_non_discriminative(self):
        payload, code = self.run_fixture("non_discriminative")
        self.assertEqual(code, 3)
        self.assertEqual(payload["result"], "non_discriminative")
        self.assertEqual(payload["base_exit"], 0)
        self.assertEqual(payload["head_exit"], 0)
        self.assertTrue(payload["observation_equal"])

    def test_claim_unresolved(self):
        payload, code = self.run_fixture("claim_unresolved")
        self.assertEqual(code, 5)
        self.assertEqual(payload["result"], "claim_unresolved")
        self.assertEqual(payload["claim"]["hits"], 0)

    def test_case_pr33_metadata(self):
        case = MODULE.load_case(os.path.join(FIXTURE_DIR, "case_pr33.json"))
        self.assertEqual(
            case["base_sha"], "ed1925a0dd623abb4b9d8f08604c92bb96a65064")
        self.assertEqual(case["head_sha"], "cdb3343e")
        self.assertEqual(case["expect"]["result"], "non_discriminative")

    def test_cli_selftest_exit_zero(self):
        proc = subprocess.run(
            [sys.executable, SCRIPT, "--selftest"], capture_output=True,
            text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)