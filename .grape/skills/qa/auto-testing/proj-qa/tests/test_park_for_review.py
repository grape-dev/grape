#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for scripts/park_for_review.py (human review gate, mocked CLI)."""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
import park_for_review as pr  # noqa: E402


class Stub:
    """Answers issues detail with a status queue; records every call."""

    def __init__(self, statuses, semantic_exit=0, status_exit=0):
        self.statuses = list(statuses)
        self.semantic_exit = semantic_exit
        self.status_exit = status_exit
        self.calls = []

    def __call__(self, args, timeout=90):
        key = " ".join(args[:2])
        self.calls.append(key)
        if key == "issues detail":
            st = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            return 0, {"issue": {"status": st}}
        if key in ("issues awaiting-input", "issues pending-review"):
            return self.semantic_exit, ({"ok": True} if self.semantic_exit == 0
                                        else {"error": "403 session-only"})
        if key == "issues status":
            return self.status_exit, {"ok": True}
        return 0, {}

    def verbs(self):
        return [" ".join(c.split()[:2]) for c in self.calls]


def patch_env(**env):
    keep = {k: os.environ.get(k) for k in ("GRAPE_SESSION_TOKEN", "GRAPE_AUTH_FILE",
                                           "GRAPE_API_TOKEN", "TOKEN", "VODTOKEN")}
    for k in list(keep):
        os.environ.pop(k, None)
    for k, v in env.items():
        if v is not None:
            os.environ[k] = v
    return keep


def restore_env(keep):
    for k, v in keep.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


class ParkTest(unittest.TestCase):
    def run_park(self, stub, **kw):
        orig = pr.grape
        pr.grape = stub
        try:
            return pr.park(**kw)
        finally:
            pr.grape = orig

    def test_semantic_path_when_session_token_present(self):
        keep = patch_env(GRAPE_SESSION_TOKEN="tk_test")
        try:
            stub = Stub(["active", "awaiting_input"])
            rec = self.run_park(stub, issue_id="42", repo="acme/demo", number=7,
                                kind="awaiting", reason="请确认 a–g（v1）")
        finally:
            restore_env(keep)
        self.assertEqual(rec["path"], "semantic")
        self.assertEqual(rec["status"], "parked")
        self.assertIn("issues awaiting-input", stub.verbs())

    def test_fallback_to_status_with_api_key(self):
        keep = patch_env(GRAPE_API_TOKEN="grape_key")
        try:
            stub = Stub(["processing", "awaiting_input"])
            rec = self.run_park(stub, issue_id="42", repo="acme/demo", number=7,
                                kind="awaiting", reason="等客户确认")
        finally:
            restore_env(keep)
        self.assertEqual(rec["path"], "status")
        self.assertEqual(rec["status"], "parked")
        self.assertNotIn("issues awaiting-input", stub.verbs())

    def test_semantic_403_falls_back(self):
        keep = patch_env(GRAPE_SESSION_TOKEN="tk_test")
        try:
            stub = Stub(["active", "awaiting_input"], semantic_exit=403)
            rec = self.run_park(stub, issue_id="42", repo="acme/demo", number=7,
                                kind="awaiting", reason="等确认")
        finally:
            restore_env(keep)
        self.assertEqual(rec["path"], "status")
        self.assertEqual(rec["status"], "parked")
        self.assertIn("G1", [f["code"] for f in rec["findings"]])

    def test_pending_review_kind(self):
        keep = patch_env(GRAPE_SESSION_TOKEN="tk_test")
        try:
            stub = Stub(["active", "pending_review"])
            rec = self.run_park(stub, issue_id="42", repo="acme/demo", number=7,
                                kind="pending", reason="两轮 REJECT，转人工")
        finally:
            restore_env(keep)
        self.assertEqual(rec["status"], "parked")
        self.assertIn("issues pending-review", stub.verbs())

    def test_comment_race_retries_once(self):
        keep = patch_env(GRAPE_SESSION_TOKEN="tk_test")
        try:
            stub = Stub(["active", "active", "pending_review"])
            rec = self.run_park(stub, issue_id="42", repo="acme/demo", number=7,
                                kind="pending", reason="x", retries=1)
        finally:
            restore_env(keep)
        self.assertEqual(rec["status"], "parked")
        self.assertEqual(rec["retries"], 1)

    def test_readback_drift_fails(self):
        keep = patch_env(GRAPE_SESSION_TOKEN="tk_test")
        try:
            stub = Stub(["active"])
            rec = self.run_park(stub, issue_id="42", repo="acme/demo", number=7,
                                kind="awaiting", reason="x", retries=1)
        finally:
            restore_env(keep)
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(rec["findings"][-1]["code"], "G3")

    def test_dry_run_has_no_write(self):
        keep = patch_env(GRAPE_SESSION_TOKEN="tk_test")
        try:
            stub = Stub(["active"])
            rec = self.run_park(stub, issue_id="42", repo="acme/demo", number=7,
                                kind="awaiting", reason="x", dry_run=True)
        finally:
            restore_env(keep)
        self.assertEqual(rec["status"], "dry_run")
        self.assertNotIn("issues awaiting-input", stub.verbs())
        self.assertNotIn("issues status", stub.verbs())

    def test_bad_kind_rejected(self):
        rec = self.run_park(Stub(["active"]), issue_id="42", repo="acme/demo", number=7,
                            kind="whatever", reason="x")
        self.assertEqual(rec["findings"][0]["code"], "G0")

    def test_exit_codes(self):
        keep = patch_env(GRAPE_SESSION_TOKEN="tk_test")
        try:
            stub = Stub(["active", "awaiting_input"])
            orig = pr.grape
            pr.grape = stub
            try:
                rc = pr.main(["--issue-id", "42", "--repo", "acme/demo", "--number", "7",
                              "--kind", "awaiting", "--reason", "x", "--json-out"])
            finally:
                pr.grape = orig
        finally:
            restore_env(keep)
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()