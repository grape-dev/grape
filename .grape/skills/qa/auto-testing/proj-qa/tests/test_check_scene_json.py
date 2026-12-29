#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for scripts/check_scene_json.py (S1–S4 blocking, S5 note only)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "scripts", "check_scene_json.py")
REPO = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
ASSET = os.path.join(REPO, "scenes", "create-project", "scene.json")


def run(d):
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    try:
        p = subprocess.run([sys.executable, SCRIPT, path], capture_output=True, text=True,
                           encoding="utf-8", env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    finally:
        os.unlink(path)
    return p.returncode, p.stdout


def node(role, skill="s", next_="done", handoff="complete", **kw):
    n = {"id": role, "skill": skill, "next": next_, "handoff": handoff}
    n.update(kw)
    return n


BASE = {"name": "demo-scene", "display_name": "演示", "description": "d",
        "nodes": [node("issue"), node("coding", next_="issue")]}


class S5NoteTest(unittest.TestCase):
    def test_null_skill_id_is_a_note_not_a_finding(self):
        rc, out = run(BASE)
        self.assertEqual(rc, 0, out)
        self.assertIn("findings=0", out)
        self.assertIn("[S5-note]", out)
        self.assertNotIn("[S5]", out.replace("[S5-note]", ""))

    def test_skill_id_positive_int_still_passes(self):
        d = json.loads(json.dumps(BASE))
        d["nodes"][0]["skill_id"] = 42
        rc, out = run(d)
        self.assertEqual(rc, 0, out)
        self.assertIn("[S5-note]", out)  # the second node still has no id

    def test_bad_skill_id_type_still_blocks(self):
        d = json.loads(json.dumps(BASE))
        d["nodes"][0]["skill_id"] = "abc"
        rc, out = run(d)
        self.assertEqual(rc, 1)
        self.assertIn("[S3]", out)


class BlockingRulesTest(unittest.TestCase):
    def test_name_and_nodes_block(self):
        rc, out = run({"name": "Bad Name", "display_name": "", "description": "",
                       "nodes": []})
        self.assertEqual(rc, 1)
        for code in ("S1", "S2"):
            self.assertIn("[%s]" % code, out)

    def test_dangling_next_and_handoff_block(self):
        d = {"name": "demo", "display_name": "d", "description": "d",
             "nodes": [node("issue", next_="sre")]}
        d["nodes"][0]["handoff"] = "a2a"
        rc, out = run(d)
        self.assertEqual(rc, 1)
        self.assertIn("[S4]", out)

    def test_duplicate_role_blocks(self):
        d = {"name": "demo", "display_name": "d", "description": "d",
             "nodes": [node("issue"), node("issue")]}
        rc, out = run(d)
        self.assertEqual(rc, 1)
        self.assertIn("duplicate", out)


class RepoAssetTest(unittest.TestCase):
    def test_repo_scene_asset_passes_its_own_gate(self):
        self.assertTrue(os.path.exists(ASSET), ASSET)
        p = subprocess.run([sys.executable, SCRIPT, ASSET], capture_output=True, text=True,
                           encoding="utf-8", env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("findings=0", p.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)