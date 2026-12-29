import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

GC = Path(__file__).resolve().parent.parent / "gc.py"

STUB = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
mode = os.environ.get("STUB_MODE", "ok")
cap = os.environ.get("STUB_CAPTURE", "")

def capture():
    if cap and "--json" in args:
        val = args[args.index("--json") + 1]
        if val.startswith("@"):
            open(cap, "w", encoding="utf-8").write(open(val[1:], encoding="utf-8").read())
        else:
            open(cap, "w", encoding="utf-8").write(val)

if "scenes" in args and "detail" in args:
    if mode == "scene_empty":
        print(json.dumps({}))
    elif mode == "scene_no_target":
        print(json.dumps({"nodes": [{"tag": "issue"}]}))
    elif mode == "scene_unresolvable":
        print(json.dumps({"nodes": [{"tag": "qa", "resolvable": False}]}))
    else:
        print(json.dumps({"nodes": [{"tag": "issue"}, {"tag": "qa"}]}))
elif "a2a" in args and "handoff" in args:
    if mode == "handoff_fail":
        sys.stderr.write("handoff denied\n")
        sys.exit(1)
    capture()
    print(json.dumps({"seq": 11}))
elif "tasks" in args and "complete" in args:
    if mode == "done_fail":
        sys.stderr.write("complete failed\n")
        sys.exit(5)
    capture()
    print(json.dumps({"ok": True}))
elif "git-repo" in args and "pulls" in args and "comments" in args and "create" in args:
    capture()
    print(json.dumps({"data": {"id": 77}}))
elif "git-repo" in args and "issues" in args and "comments" in args and "create" in args:
    capture()
    print(json.dumps({"data": {"id": 88}}))
elif "git-repo" in args and "issues" in args and "comments" in args and "list" in args:
    print(json.dumps({"data": []}))
elif "issues" in args and "detail" in args:
    if mode == "forbidden":
        sys.stderr.write("HTTP 403 Forbidden\n")
    elif mode == "not_found":
        sys.stderr.write("HTTP 404 Not Found\n")
    elif mode == "conflict":
        sys.stderr.write("HTTP 409 Conflict\n")
    elif mode == "server_error":
        sys.stderr.write("HTTP 500 Internal Server Error\n")
    else:
        print(json.dumps({"number": 2, "title": "demo"}))
    if mode in ("forbidden", "not_found", "conflict", "server_error"):
        sys.exit(1)
else:
    print(json.dumps({}))
'''


class GCBehavior(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        stub = self.bin / "grape"
        stub.write_text(STUB, encoding="utf-8")
        stub.chmod(0o755)
        self.capture = self.tmp / "capture.json"
        self.env = os.environ.copy()
        self.env.update({
            "PATH": str(self.bin) + os.pathsep + self.env.get("PATH", ""),
            "TMPDIR": str(self.tmp),
            "REPO_FULL_NAME": "gitcode:o/r",
            "ISSUE_NUMBER": "2",
            "PR_NUMBER": "9",
            "GRAPE_WORK_BRANCH": "weekly-1",
            "GRAPE_SCENE_ID": "s1",
            "ACCOUNT": "actor",
            "AGENT_NAME": "QA Agent",
            "STUB_CAPTURE": str(self.capture),
        })
        self.env.pop("TASK_TMPDIR", None)

    def tearDown(self):
        self._tmp.cleanup()

    def run_gc(self, args, env=None):
        e = self.env.copy()
        if env:
            e.update(env)
        return subprocess.run(
            [sys.executable, str(GC)] + args,
            capture_output=True, text=True, timeout=60, env=e,
        )

    def payload(self):
        return json.loads(self.capture.read_text(encoding="utf-8"))

    def test_ctx_resolves_repo_and_warns_without_branch(self):
        proc = self.run_gc(["ctx"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual((data["owner"], data["repo"], data["source"]), ("o", "r", "REPO_FULL_NAME"))
        self.assertTrue(data["branch_ok"])
        proc = self.run_gc(["ctx"], env={"GRAPE_WORK_BRANCH": "", "WORK_BRANCH": ""})
        data = json.loads(proc.stdout)
        self.assertFalse(data["branch_ok"])
        self.assertIn("warn", data)

    def test_ctx_unresolved_repo_exits_one(self):
        proc = self.run_gc(["ctx"], env={"REPO_FULL_NAME": "", "REPO_OWNER": "", "REPO_NAME": ""})
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(json.loads(proc.stdout)["ok"])

    def test_issue_detail_error_code_mapping(self):
        for mode, expected in (
            ("forbidden", 2),
            ("not_found", 3),
            ("conflict", 4),
            ("server_error", 5),
        ):
            with self.subTest(mode=mode):
                proc = self.run_gc(["issue"], env={"STUB_MODE": mode})
                self.assertEqual(proc.returncode, expected)
                self.assertFalse(json.loads(proc.stdout)["ok"])

    def test_comment_prefix_and_file_body(self):
        body = self.tmp / "body.txt"
        body.write_text("hello world", encoding="utf-8")
        proc = self.run_gc(["comment", "--issue", "2", "--file", str(body)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.payload()["body"], "[QA Agent] hello world")

    def test_comment_keeps_existing_prefix(self):
        proc = self.run_gc(["comment", "--pr", "9", "--text", "[Coding Agent] done"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.payload()["body"], "[Coding Agent] done")

    def test_handoff_dispatches_when_scene_contains_target(self):
        ctx = self.tmp / "ctx.txt"
        ctx.write_text("review again", encoding="utf-8")
        proc = self.run_gc(["handoff", "--to", "qa", "--context-file", str(ctx)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = self.payload()
        self.assertEqual(data["agent"], "qa")
        self.assertEqual(data["payload"]["issue_number"], 2)
        self.assertEqual(data["payload"]["pr_number"], 9)
        self.assertEqual(data["payload"]["context"], "review again")

    def test_handoff_blocks_unknown_target_node(self):
        proc = self.run_gc(["handoff", "--to", "qa", "--context", "x"],
                           env={"STUB_MODE": "scene_no_target"})
        self.assertEqual(proc.returncode, 3)
        self.assertIn("不在场景节点集合内", json.loads(proc.stdout)["error"])

    def test_handoff_blocks_unresolvable_node(self):
        proc = self.run_gc(["handoff", "--to", "qa", "--context", "x"],
                           env={"STUB_MODE": "scene_unresolvable"})
        self.assertEqual(proc.returncode, 3)
        self.assertIn("不可解析", json.loads(proc.stdout)["error"])

    def test_handoff_blocks_missing_scene(self):
        proc = self.run_gc(["handoff", "--to", "qa", "--context", "x"],
                           env={"STUB_MODE": "scene_empty"})
        self.assertEqual(proc.returncode, 3)

    def test_handoff_requires_issue_number(self):
        proc = self.run_gc(["handoff", "--to", "qa", "--context", "x"],
                           env={"ISSUE_NUMBER": ""})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("issue_number", json.loads(proc.stdout)["error"])

    def test_handoff_rejects_unknown_agent(self):
        proc = self.run_gc(["handoff", "--to", "nobody", "--context", "x"])
        self.assertEqual(proc.returncode, 1)

    def test_handoff_failure_is_reported(self):
        proc = self.run_gc(["handoff", "--to", "qa", "--context", "x"],
                           env={"STUB_MODE": "handoff_fail"})
        self.assertEqual(proc.returncode, 5)
        self.assertFalse(json.loads(proc.stdout)["ok"])

    def test_done_splits_actions_and_artifacts(self):
        proc = self.run_gc([
            "done", "--result", "finished", "--next", "a2a_qa",
            "--actions", "a; b", "--artifacts", "PR #1\nPR #2",
            "--conclusion", "ok", "--summary", "summary",
        ])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = self.payload()
        self.assertEqual(data["actions"], ["a", "b"])
        self.assertEqual(data["artifacts"], ["PR #1", "PR #2"])
        self.assertEqual(data["next_step"], "a2a_qa")

    def test_done_failure_exits_nonzero(self):
        proc = self.run_gc(["done", "--result", "x"], env={"STUB_MODE": "done_fail"})
        self.assertEqual(proc.returncode, 5)

    def _mutation_fixture(self, test_exit_expr):
        sample = self.tmp / "sample.py"
        sample.write_text("def check(x):\n    return x >= 2\n", encoding="utf-8")
        test = self.tmp / "test_check.py"
        test.write_text(
            "import sys\n"
            "sys.path.insert(0, '.')\n"
            "from sample import check\n"
            f"ok = {test_exit_expr}\n"
            "sys.exit(0 if ok else 1)\n",
            encoding="utf-8",
        )
        return sample, test

    def test_mutate_pass_reports_and_restores_file(self):
        sample, test = self._mutation_fixture("check(2) is True")
        original = sample.read_text(encoding="utf-8")
        proc = self.run_gc(["mutate", "--file", str(sample), "--line", "2",
                            "--test", f"cd {self.tmp} && {sys.executable} test_check.py"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["verdict"], "PASS")
        self.assertEqual(data["mutated"], "    return x > 2")
        self.assertEqual(sample.read_text(encoding="utf-8"), original)
        self.assertFalse(Path(str(sample) + ".gc-bak").exists())

    def test_mutate_weak_when_test_always_passes(self):
        sample, test = self._mutation_fixture("True")
        proc = self.run_gc(["mutate", "--file", str(sample), "--line", "2",
                            "--test", f"cd {self.tmp} && {sys.executable} test_check.py"])
        self.assertEqual(proc.returncode, 6)
        data = json.loads(proc.stdout)
        self.assertEqual(data["verdict"], "WEAK")

    def test_mutate_broken_when_test_always_fails(self):
        sample, test = self._mutation_fixture("False")
        proc = self.run_gc(["mutate", "--file", str(sample), "--line", "2",
                            "--test", f"cd {self.tmp} && {sys.executable} test_check.py"])
        self.assertEqual(proc.returncode, 6)
        data = json.loads(proc.stdout)
        self.assertEqual(data["verdict"], "BROKEN")

    def test_mutate_rejects_unmutable_line(self):
        sample = self.tmp / "sample.py"
        sample.write_text("\n", encoding="utf-8")
        proc = self.run_gc(["mutate", "--file", str(sample), "--line", "1", "--test", "true"])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("无法构造变异", json.loads(proc.stdout)["error"])


if __name__ == "__main__":
    unittest.main()