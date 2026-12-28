
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

TEST_DIR = Path(__file__).resolve().parent
SKILL_DIR = TEST_DIR.parent.parent
RUNBOOK = SKILL_DIR / "references" / "qa-runbook.md"
REVIEW_POINT = SKILL_DIR / "references" / "review-point.md"
STEPS_DIR = SKILL_DIR / "scripts" / "steps"

SCRIPTS = [
    ("step1_capability_probe.sh", "L113-L167"),
    ("step4_workflow_review.sh", "L279-L313"),
    ("step4a_rerun_tests.sh", "L326-L373"),
    ("step6_post_comment.sh", "L522-L570"),
]


class ExternalizedStepScripts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runbook = RUNBOOK.read_text(encoding="utf-8")

    def test_scripts_exist_with_five_line_comment_header(self):
        for name, source in SCRIPTS:
            path = STEPS_DIR / name
            with self.subTest(script=name):
                self.assertTrue(path.is_file(), f"missing {path}")
                lines = path.read_text(encoding="utf-8").splitlines()
                self.assertGreaterEqual(len(lines), 6)
                header = lines[:5]
                self.assertTrue(all(line.startswith("#") for line in header), header)
                joined = "\n".join(header)
                self.assertIn(source, joined)
                self.assertIn("入参", joined)
                self.assertIn("退出码", joined)

    def test_bash_syntax(self):
        for name, _ in SCRIPTS:
            path = STEPS_DIR / name
            with self.subTest(script=name):
                proc = subprocess.run(
                    ["bash", "-n", str(path)], capture_output=True, text=True, timeout=30
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_runbook_invokes_each_script_once_with_failure_branch(self):
        for name, _ in SCRIPTS:
            with self.subTest(script=name):
                pattern = re.compile(
                    r"skills/qa/code-quality/qa-cli/scripts/steps/" + re.escape(name)
                )
                matches = pattern.findall(self.runbook)
                self.assertEqual(len(matches), 1, f"{name} call count={len(matches)}")
                line = next(
                    ln for ln in self.runbook.splitlines() if f"scripts/steps/{name}" in ln
                )
                context = self.runbook.split(line, 1)[1].splitlines()[:3]
                self.assertTrue(
                    any("失败" in c or "RC" in c for c in context),
                    f"{name} missing failure branch context: {context}",
                )

    def test_step6_publish_failure_not_silently_skipped(self):
        self.assertIn("发布失败不得静默跳过", self.runbook)

    def test_review_point_migrated_with_index(self):
        self.assertTrue(REVIEW_POINT.is_file())
        rp = REVIEW_POINT.read_text(encoding="utf-8")
        for literal in [
            "Step 6b · 审核点",
            "`changed` 字段语义",
            "pending-review",
            "合入内容核验",
            "verify_merge_content.sh",
        ]:
            self.assertIn(literal, rp)
        self.assertIn("references/review-point.md", self.runbook)
        step6b_start = self.runbook.index("### Step 6b ·")
        step6b_end = self.runbook.index("### Step 6c ·")
        self.assertLessEqual(self.runbook[step6b_start:step6b_end].count("\n"), 9)

    def test_inline_temp_dir_snippets_removed_from_runbook(self):
        self.assertNotIn(".grape-write-probe.", self.runbook)
        self.assertIn("references/temp-dir-snippet.md", self.runbook)
        self.assertLessEqual(len(self.runbook.splitlines()), 560)

    def test_package_temp_dir_snippet_is_byte_copy(self):
        canonical = SKILL_DIR.parent.parent.parent.parent / "references" / "temp-dir-snippet.md"
        local = SKILL_DIR / "references" / "temp-dir-snippet.md"
        self.assertTrue(local.is_file())
        self.assertEqual(local.read_bytes(), canonical.read_bytes())


STUB = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
mode = os.environ.get("STUB_MODE", "ok")
if "pulls" in args and "get" in args:
    print(json.dumps({"head": {"sha": "a" * 40}}))
elif "pulls" in args and "files" in args:
    if mode == "pulls_fail":
        sys.stderr.write("pulls files failed\\n")
        sys.exit(1)
    if mode == "unknown":
        print(json.dumps({"weird": {"x": 1}}))
    else:
        print(json.dumps({"data": [{"filename": "scripts/run-checks.sh"}, {"filename": "a.txt"}]}))
elif "pulls" in args and "comments" in args and "create" in args:
    cap = os.environ.get("STUB_CAPTURE", "")
    if cap and "--json" in args:
        val = args[args.index("--json") + 1]
        if val.startswith("@"):
            open(cap, "w", encoding="utf-8").write(open(val[1:], encoding="utf-8").read())
    print(json.dumps({"data": {"id": 321}}))
elif "pulls" in args and "comments" in args and "list" in args:
    print(json.dumps({"data": []}))
elif "contents" in args and "--path" in args:
    p = args[args.index("--path") + 1]
    if p.startswith("scripts/"):
        sys.stdout.write("#!/usr/bin/env bash\\necho ok\\n")
    else:
        sys.stdout.write("data\\n")
elif "tree" in args:
    print(json.dumps({"data": []}))
elif "issues" in args and "get" in args:
    print(json.dumps({"comments": 1}))
else:
    print(json.dumps({}))
"""


class StepScriptsBehavior(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        stub = self.bin / "grape"
        stub.write_text(STUB, encoding="utf-8")
        stub.chmod(0o755)
        self.run_dir = self.tmp / "run"
        self.run_dir.mkdir()
        self.env = os.environ.copy()
        self.env.update({
            "PATH": str(self.bin) + os.pathsep + self.env.get("PATH", ""),
            "RUN": str(self.run_dir),
            "REPO_OWNER": "o",
            "REPO_NAME": "r",
            "PR_NUMBER": "1",
            "ISSUE_NUMBER": "2",
            "WORK_BRANCH": "dev",
            "HEAD_SHA": "a" * 40,
            "AGENT_NAME": "QA Agent",
        })

    def tearDown(self):
        self._tmp.cleanup()

    def run_script(self, name, args=None, env=None):
        e = self.env.copy()
        if env:
            e.update(env)
        return subprocess.run(
            ["bash", str(STEPS_DIR / name)] + (args or []),
            capture_output=True, text=True, timeout=60, env=e,
        )

    def test_step4a_rerun_tests_observed_with_stub_grape(self):
        proc = self.run_script("step4a_rerun_tests.sh")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("observed（证据=local-recompute:scripts/run-checks.sh", proc.stdout)
        self.assertEqual(list(self.run_dir.glob("repro.*")), [])

    def test_step4a_rerun_tests_unknown_files_shape_unobserved(self):
        proc = self.run_script("step4a_rerun_tests.sh", env={"STUB_MODE": "unknown"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("unobserved（原因：pulls-files-unparsable）", proc.stdout)
        self.assertIn("未知出参形态", proc.stderr)

    def test_step4a_rerun_tests_pulls_files_failure_reports_stderr(self):
        proc = self.run_script("step4a_rerun_tests.sh", env={"STUB_MODE": "pulls_fail"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("pulls files 失败", proc.stderr)
        self.assertIn("unobserved（原因：pulls-files-unparsable）", proc.stdout)

    def test_step4a_rerun_tests_requires_run_dir(self):
        proc = self.run_script("step4a_rerun_tests.sh", env={"RUN": ""})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("RUN 未设置或目录不存在", proc.stderr)

    def test_step1_requires_run_dir(self):
        proc = self.run_script("step1_capability_probe.sh", env={"RUN": ""})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("RUN 未设置或目录不存在", proc.stderr)

    def test_step4_reports_files_json_error_stderr(self):
        proc = self.run_script("step4_workflow_review.sh", env={"STUB_MODE": "unknown"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("未知出参形态", proc.stderr)

    def test_step6_posts_body_from_body_file(self):
        body = "[QA Agent] 审查报告\n\n## 结论\n✅ 通过\n"
        body_file = self.run_dir / "review-body.md"
        body_file.write_text(body, encoding="utf-8")
        capture = self.tmp / "captured.json"
        proc = self.run_script(
            "step6_post_comment.sh",
            args=["--body-file", str(body_file)],
            env={"STUB_CAPTURE": str(capture)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("comment_id=321 id_kind=numeric", proc.stdout)
        payload = json.loads(capture.read_text(encoding="utf-8"))
        self.assertEqual(payload["body"], body)
        self.assertNotIn("...\n", payload["body"])

    def test_step6_rejects_body_without_agent_prefix(self):
        body_file = self.run_dir / "review-body.md"
        body_file.write_text("没有前缀的正文\n", encoding="utf-8")
        capture = self.tmp / "captured.json"
        proc = self.run_script(
            "step6_post_comment.sh",
            args=["--body-file", str(body_file)],
            env={"STUB_CAPTURE": str(capture)},
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("未以 [QA Agent] 开头", proc.stderr)
        self.assertFalse(capture.exists())

    def test_step6_rejects_empty_body(self):
        body_file = self.run_dir / "review-body.md"
        body_file.write_text("", encoding="utf-8")
        proc = self.run_script("step6_post_comment.sh", args=["--body-file", str(body_file)])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("审查正文为空", proc.stderr)

    def test_step6_reuses_parent_run_dir(self):
        body_file = self.run_dir / "review-body.md"
        body_file.write_text("[QA Agent] ok\n", encoding="utf-8")
        proc = self.run_script("step6_post_comment.sh")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.run_dir / "qa-comment-payload.json").is_file())
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["bin", "run"])


if __name__ == "__main__":
    unittest.main()