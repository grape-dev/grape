#!/usr/bin/env python3
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import check_rounds  # noqa: E402


def pipe(summaries):
    return {"segments": [
        {"seq": i, "agent": "qa", "status": "completed",
         "output": {"result_ref": {"summary": s}}} for i, s in enumerate(summaries)
    ]}


class TestRounds(unittest.TestCase):
    def test_count(self):
        rounds = check_rounds.qa_rounds(pipe(["REJECT: a", "PASS", "REJECT(2/2)"]))
        self.assertEqual([r["verdict"] for r in rounds], ["REJECT", "PASS", "REJECT"])

    def test_ignores_non_qa(self):
        p = {"segments": [{"seq": 1, "agent": "coding", "status": "completed",
                           "output": {"result_ref": {"summary": "REJECT"}}}]}
        self.assertEqual(check_rounds.qa_rounds(p), [])


if __name__ == "__main__":
    unittest.main()