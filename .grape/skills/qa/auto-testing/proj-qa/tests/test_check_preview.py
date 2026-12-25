#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for scripts/check_preview.py (deterministic gate, no network)."""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
import check_preview as cp  # noqa: E402


GOOD = {
    "schema": "scene-preview/v1", "repo": "acme/demo", "formal_name": "doc-review-x",
    "preview_name": "doc-review-x-preview", "scene_id": "s-1", "action": "created",
    "nodes": [{"id": "issue", "skill": "a", "skill_id": 1, "resolvable": True, "scope_ok": True},
              {"id": "coding", "skill": "b", "skill_id": 2, "resolvable": True, "scope_ok": True}],
    "e2e_ready": True, "status": "ready", "findings": [],
}


class CheckPreviewTest(unittest.TestCase):
    def test_good_passes(self):
        self.assertEqual(cp.check(GOOD), [])

    def test_missing_file_exit_2(self):
        tmp = os.path.join(tempfile.mkdtemp(), "nope.json")
        self.assertEqual(cp.main(["--preview", tmp]), 2)

    def test_blocked_record_fails(self):
        rec = dict(GOOD, status="blocked")
        codes = [f["code"] for f in cp.check(rec)]
        self.assertIn("V2", codes)

    def test_not_e2e_ready_fails(self):
        rec = dict(GOOD, e2e_ready=False)
        self.assertIn("V3", [f["code"] for f in cp.check(rec)])

    def test_unresolvable_node_fails(self):
        rec = json.loads(json.dumps(GOOD))
        rec["nodes"][0]["resolvable"] = False
        self.assertIn("V7", [f["code"] for f in cp.check(rec)])

    def test_name_without_preview_suffix_fails(self):
        rec = dict(GOOD, preview_name="doc-review-x")
        self.assertIn("V5", [f["code"] for f in cp.check(rec)])

    def test_empty_scene_id_fails(self):
        rec = dict(GOOD, scene_id="")
        self.assertIn("V4", [f["code"] for f in cp.check(rec)])

    def test_repo_mismatch_fails(self):
        self.assertIn("V8", [f["code"] for f in cp.check(GOOD, "other/repo")])

    def test_wrong_schema_fails(self):
        rec = dict(GOOD, schema="scene-publish/v1")
        self.assertIn("V1", [f["code"] for f in cp.check(rec)])

    def test_file_roundtrip_ok(self):
        p = os.path.join(tempfile.mkdtemp(), "preview.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(GOOD, f, ensure_ascii=False)
        self.assertEqual(cp.main(["--preview", p, "--repo", "acme/demo"]), 0)


if __name__ == "__main__":
    unittest.main()