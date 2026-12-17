"""article-qa CLI 回归用例（Issue #13445）。

覆盖验收：
  - 同路径（同 realpath / 同 inode）git_archive 幂等跳过，不抛 shutil.SameFileError
  - 不同路径正常复制
  - 重复执行不报错
  - done --stage qa 只建 PR，无任何 merge 命令

Run: python3 -m unittest discover -s skills/qa/code-quality/article-qa/scripts/tests -v
"""

import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

TEST_DIR = Path(__file__).resolve().parent
SKILL_DIR = TEST_DIR.parent.parent
SCRIPT = SKILL_DIR / "scripts" / "article_qa_cli.py"

_spec = importlib.util.spec_from_file_location("article_qa_cli", SCRIPT)
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)


class GitArchiveTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        cli.DIAGNOSTICS.clear()

    def tearDown(self):
        self._tmp.cleanup()

    def test_same_file_is_skipped(self):
        src = self.root / "article.md"
        src.write_text("hello\n", encoding="utf-8")
        result = cli.git_archive(str(src), str(src))
        self.assertEqual(result.action, "skipped")
        self.assertEqual(result.skipped, 1)
        self.assertEqual(src.read_text(encoding="utf-8"), "hello\n")

    def test_same_inode_is_skipped(self):
        src = self.root / "article.md"
        src.write_text("hello\n", encoding="utf-8")
        hardlink = self.root / "article-hardlink.md"
        os.link(src, hardlink)
        result = cli.git_archive(str(src), str(hardlink))
        self.assertEqual(result.action, "skipped")

    def test_same_directory_is_skipped(self):
        workdir = self.root / ".grape" / "article"
        workdir.mkdir(parents=True)
        (workdir / "post.md").write_text("post\n", encoding="utf-8")
        result = cli.git_archive(str(workdir), str(workdir))
        self.assertEqual(result.action, "skipped")

    def test_different_file_is_copied(self):
        src = self.root / "src" / "article.md"
        dst = self.root / "dst" / "article.md"
        src.parent.mkdir(parents=True)
        src.write_text("hello\n", encoding="utf-8")
        result = cli.git_archive(str(src), str(dst))
        self.assertEqual(result.action, "copied")
        self.assertEqual(result.copied, 1)
        self.assertEqual(dst.read_text(encoding="utf-8"), "hello\n")

    def test_directory_copy_and_repeat_is_idempotent(self):
        src = self.root / "work"
        dst = self.root / "archive"
        (src / "assets").mkdir(parents=True)
        (src / "post.md").write_text("post\n", encoding="utf-8")
        (src / "assets" / "cover.png").write_bytes(b"\x89PNG")

        first = cli.git_archive(str(src), str(dst))
        self.assertEqual(first.action, "copied")
        self.assertEqual(first.copied, 2)
        self.assertTrue((dst / "post.md").is_file())

        second = cli.git_archive(str(src), str(dst))
        self.assertEqual(second.action, "skipped")
        self.assertEqual(second.copied, 0)
        self.assertEqual(second.skipped, 2)

    def test_archive_into_child_of_source_does_not_recurse(self):
        src = self.root / "work"
        dst = src / "archive"
        src.mkdir()
        (src / "post.md").write_text("post\n", encoding="utf-8")
        result = cli.git_archive(str(src), str(dst))
        self.assertEqual(result.copied, 1)
        self.assertTrue((dst / "post.md").is_file())


class DiagnosticsFallbackTest(unittest.TestCase):
    """异常回退分支必须留痕：不得静默吞掉 OSError/ValueError。

    覆盖 Issue #13445 缺陷门 exception_swallowed：samefile/exists/内容比对/commonpath
    探针抛错时，语义保持不变（各自回退到 realpath / 正常复制 / 判定不在内部），
    但诊断记录必须出现在返回值与 CLI 输出中。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        cli.DIAGNOSTICS.clear()

    def tearDown(self):
        self._tmp.cleanup()
        cli.DIAGNOSTICS.clear()

    def _events(self, entries):
        return [entry["event"] for entry in entries]

    def test_samefile_oserror_uses_realpath_fallback_and_is_observable(self):
        src = self.root / "article.md"
        src.write_text("hello\n", encoding="utf-8")
        alias = str(self.root / "." / "article.md")  # 不同字面路径，realpath 相同

        with mock.patch.object(cli.os.path, "samefile", side_effect=OSError("samefile boom")):
            result = cli.git_archive(str(src), alias)

        self.assertEqual(result.action, "skipped")
        self.assertEqual(result.skipped, 1)
        events = self._events(result.diagnostics)
        self.assertIn("same_file.samefile_probe_failed", events)
        entry = result.diagnostics[events.index("same_file.samefile_probe_failed")]
        self.assertEqual(entry["fallback"], "realpath")
        self.assertIn("samefile boom", entry["exception"])
        self.assertEqual(result.as_dict()["diagnostics"], result.diagnostics)

    def test_samefile_oserror_on_different_files_still_copies(self):
        src = self.root / "a.md"
        dst = self.root / "b.md"
        src.write_text("hello\n", encoding="utf-8")
        dst.write_text("other\n", encoding="utf-8")

        with mock.patch.object(cli.os.path, "samefile", side_effect=OSError("samefile boom")):
            result = cli.git_archive(str(src), str(dst))

        self.assertEqual(result.action, "copied")
        self.assertEqual(dst.read_text(encoding="utf-8"), "hello\n")
        self.assertIn("same_file.samefile_probe_failed", self._events(result.diagnostics))

    def test_exists_probe_oserror_falls_back_to_realpath_and_is_observable(self):
        src = self.root / "article.md"
        src.write_text("hello\n", encoding="utf-8")

        with mock.patch.object(cli.os.path, "exists", side_effect=OSError("stat boom")):
            same = cli._same_file(str(src), str(src))

        self.assertTrue(same)
        entry = cli.DIAGNOSTICS.snapshot()[-1]
        self.assertEqual(entry["event"], "same_file.exists_probe_failed")
        self.assertEqual(entry["fallback"], "realpath")

    def test_same_content_oserror_is_observable_and_copies(self):
        src = self.root / "a.md"
        dst = self.root / "b.md"
        src.write_text("hello\n", encoding="utf-8")
        dst.write_text("world\n", encoding="utf-8")

        with mock.patch.object(cli.filecmp, "cmp", side_effect=OSError("cmp boom")):
            same = cli._same_content(str(src), str(dst))

        self.assertFalse(same)
        entry = cli.DIAGNOSTICS.snapshot()[-1]
        self.assertEqual(entry["event"], "same_content.compare_failed")
        self.assertEqual(entry["fallback"], "copy")

    def test_is_within_valueerror_is_observable(self):
        with mock.patch.object(cli.os.path, "commonpath", side_effect=ValueError("mixed drives")):
            inside = cli._is_within(str(self.root), str(self.root))

        self.assertFalse(inside)
        entry = cli.DIAGNOSTICS.snapshot()[-1]
        self.assertEqual(entry["event"], "is_within.commonpath_failed")
        self.assertEqual(entry["fallback"], "not_within")

    def test_no_diagnostic_when_all_probes_succeed(self):
        src = self.root / "article.md"
        src.write_text("hello\n", encoding="utf-8")
        result = cli.git_archive(str(src), str(src))
        self.assertEqual(result.action, "skipped")
        self.assertEqual(result.diagnostics, [])

    def test_archive_cli_outputs_diagnostic_warning_and_json_field(self):
        src = self.root / "article.md"
        src.write_text("hello\n", encoding="utf-8")
        alias = str(self.root / "." / "article.md")

        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(cli.os.path, "samefile", side_effect=OSError("samefile boom")):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                rc = cli.main([
                    "archive", "--workdir", str(src), "--repo-root", str(self.root),
                    "--archive-dir", alias, "--json-out",
                ])

        self.assertEqual(rc, cli.EXIT_OK)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["action"], "skipped")
        self.assertEqual(payload["diagnostics"][0]["event"], "same_file.samefile_probe_failed")
        self.assertIn("warning: same_file.samefile_probe_failed", stderr.getvalue())


class DoneStageTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workdir = self.root / ".grape" / "article"
        self.workdir.mkdir(parents=True)
        (self.workdir / "post.md").write_text("post\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_done_qa_plan_has_create_but_no_merge(self):
        result = cli.run_done(
            stage="qa",
            workdir=".grape/article",
            repo_root=str(self.root),
            branch="feat/article-x",
            base="weekly-11-zhn",
            title="docs(article): x",
            dry_run=True,
            repo_owner="owner",
            repo_name="repo",
        )
        flattened = [" ".join(cmd) for cmd in result["commands"]]
        self.assertTrue(any("pulls create" in c for c in flattened))
        self.assertFalse(any("merge" in c for c in flattened))
        self.assertEqual(result["archive"]["action"], "skipped")
        self.assertEqual(result["action"], "planned")

    def test_done_workdir_equal_archive_does_not_raise_same_file_error(self):
        result = cli.run_done(
            stage="qa",
            workdir=".grape/article",
            repo_root=str(self.root),
            archive_dir=".grape/article",
            dry_run=True,
            repo_owner="owner",
            repo_name="repo",
        )
        self.assertEqual(result["archive"]["action"], "skipped")

    def test_done_executes_create_only(self):
        calls = []

        def fake_runner(args):
            calls.append(" ".join(args))
            if "pulls" in args and "list" in args:
                return json.dumps({"pulls": []})
            return json.dumps({"number": 42})

        result = cli.run_done(
            stage="qa",
            workdir=".grape/article",
            repo_root=str(self.root),
            branch="feat/article-x",
            base="weekly-11-zhn",
            title="docs(article): x",
            repo_owner="owner",
            repo_name="repo",
            runner=fake_runner,
        )
        self.assertEqual(result["pr_number"], 42)
        self.assertEqual(result["action"], "created")
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0].startswith("git-repo pulls list"))
        self.assertTrue(calls[1].startswith("git-repo pulls create"))
        self.assertFalse(any("merge" in c for c in calls))

    def test_done_pages_all_open_pulls(self):
        calls = []

        def fake_runner(args):
            calls.append(" ".join(args))
            if "--page" not in args:
                return json.dumps({"pulls": [{"number": 1, "head": {"ref": "other"}}],
                                   "has_more": True})
            return json.dumps({"pulls": [{"number": 9, "head": {"ref": "feat/article-x"}}],
                               "has_more": False})

        result = cli.run_done(
            stage="qa",
            workdir=".grape/article",
            repo_root=str(self.root),
            branch="feat/article-x",
            base="weekly-11-zhn",
            title="docs(article): x",
            repo_owner="owner",
            repo_name="repo",
            runner=fake_runner,
        )
        self.assertEqual(result["pr_number"], 9)
        self.assertEqual(result["action"], "reused")
        self.assertEqual(len(calls), 2)
        self.assertIn("--per_page 100", calls[0])

    def test_parse_json_output_tolerates_control_chars(self):
        raw = '{"pulls": [{"head": {"ref": "feat/article-x"}, "note": "a\x01b"}]}'
        data = cli._parse_json_output(raw)
        self.assertIsInstance(data, dict)
        self.assertEqual(data["pulls"][0]["head"]["ref"], "feat/article-x")

    def test_done_reuses_existing_open_pr(self):
        calls = []

        def fake_runner(args):
            calls.append(" ".join(args))
            return json.dumps({"pulls": [{"number": 7, "head": {"ref": "feat/article-x"}}]})

        result = cli.run_done(
            stage="qa",
            workdir=".grape/article",
            repo_root=str(self.root),
            branch="feat/article-x",
            base="weekly-11-zhn",
            title="docs(article): x",
            repo_owner="owner",
            repo_name="repo",
            runner=fake_runner,
        )
        self.assertEqual(result["pr_number"], 7)
        self.assertEqual(result["action"], "reused")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()