
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TEST_DIR = Path(__file__).resolve().parent
SKILL_DIR = TEST_DIR.parent.parent
REPO_ROOT = SKILL_DIR.parent.parent.parent.parent
SCRIPT = SKILL_DIR / "scripts" / "check_line_refs.py"


def run_cli(md_text, files, extra_args=None, md_rel="doc.md", md_dir=None):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        target_md = root / (md_dir or "") / md_rel
        target_md.parent.mkdir(parents=True, exist_ok=True)
        target_md.write_text(md_text, encoding="utf-8")
        for rel, content in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        cmd = [
            sys.executable,
            str(SCRIPT),
            "--repo-root",
            str(root),
            "--md",
            str(target_md),
        ]
        cmd.extend(extra_args or [])
        proc = subprocess.run(cmd, capture_output=True, text=True)
        return proc.returncode, proc.stdout, proc.stderr


APP_PY = "l1\nl2\nl3\nl4\nl5\n"


class CheckLineRefsPositiveCase(unittest.TestCase):

    def test_overrun_reference_is_critical(self):
        md = "见 `src/app.py:L99` 的实现。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 1)
        self.assertIn("Critical", out)
        self.assertIn("src/app.py", out)
        self.assertIn("99 > 文件实际 5 行", out)
        self.assertIn("❌ 需修改", out)

    def test_dangling_reference_is_required(self):
        md = "见 `src/not_there.py:L7` 的实现。\n"
        rc, out, _ = run_cli(md, {})
        self.assertEqual(rc, 1)
        self.assertIn("Required", out)
        self.assertIn("悬空引用", out)
        self.assertIn("src/not_there.py", out)

    def test_range_end_overrun_is_critical(self):
        md = "区间 `src/app.py:L2-L99`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 1)
        self.assertIn("Critical", out)
        self.assertIn("2/99", out)

    def test_zero_line_number_is_critical(self):
        md = "非法引用 `src/app.py:L0`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 1)
        self.assertIn("Critical", out)
        self.assertIn("行号 <= 0", out)


class CheckLineRefsNegativeCase(unittest.TestCase):

    def test_all_references_valid(self):
        md = (
            "见 `src/app.py:L1` 与 `src/app.py L5` 以及 [链接](src/app.py#L3)。\n"
            "区间 `src/app.py:L1-L5` 也合法。\n"
        )
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 0)
        self.assertIn("✅ 全部通过（4 条引用）", out)
        self.assertIn("Critical 0 / Required 0", out)

    def test_external_url_and_cross_repo_are_downgraded(self):
        md = (
            "[外链](https://example.com/doc.md#L900) 与 `other-org/other-repo:lib/x.py:L900`\n"
            "以及 `src/app.py:L3`。\n"
        )
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 0)
        self.assertIn("Downgrade", out)
        self.assertIn("降级 2", out)
        self.assertIn("✅ 全部通过", out)

    def test_bare_line_number_only_counted(self):
        md = "第 L42 行（无路径）与 `src/app.py:L2`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 0)
        self.assertIn("未绑定裸行号 1 条", out)
        self.assertIn("Critical 0 / Required 0", out)
        self.assertIn("✅ 全部通过", out)

    def test_pure_anchor_link_is_counted_as_unbound(self):

        md = "见 [锚点](#L12) 与 `src/app.py:L2`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 0)
        self.assertIn("未绑定裸行号 1 条", out)
        self.assertIn("✅ 全部通过", out)

    def test_line_refs_ignore_fence_is_exempt(self):
        md = (
            "正常引用 `src/app.py:L2`。\n\n"
            "```text line-refs-ignore\n"
            "| `nope/missing.md:L9999` | nope/missing.md | 9999 | - | Critical | 示例 |\n"
            "```\n"
        )
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 0)
        self.assertIn("✅ 全部通过（1 条引用）", out)

    def test_relative_dot_slash_resolves_from_md_dir(self):
        md = "见 `./sibling.md:L2`。\n"
        rc, out, _ = run_cli(
            md, {"docs/sub/sibling.md": "a\nb\n"}, md_rel="doc.md", md_dir="docs/sub"
        )
        self.assertEqual(rc, 0)
        self.assertIn("✅ 全部通过", out)


class CheckLineRefsLineCountBasis(unittest.TestCase):

    def test_no_trailing_newline_last_line_is_in_range(self):

        md = "见 `src/noeol.py:L3`。\n"
        rc, out, _ = run_cli(md, {"src/noeol.py": "a\nb\nc"})
        self.assertEqual(rc, 0)
        self.assertIn("3", out)
        self.assertIn("✅ 全部通过", out)

    def test_no_trailing_newline_first_beyond_last_is_critical(self):
        md = "见 `src/noeol.py:L4`。\n"
        rc, out, _ = run_cli(md, {"src/noeol.py": "a\nb\nc"})
        self.assertEqual(rc, 1)
        self.assertIn("4 > 文件实际 3 行", out)

    def test_trailing_newline_not_double_counted(self):

        md = "见 `src/tail.py:L6`。\n"
        rc, out, _ = run_cli(md, {"src/tail.py": APP_PY})
        self.assertEqual(rc, 1)
        self.assertIn("6 > 文件实际 5 行", out)

    def test_in_range_reference_prints_source_line_text(self):
        md = "见 `src/app.py:L3`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 0)
        self.assertIn("| 引用原文 | 被引路径 | 行号 | 实际行数 | 等级 | 说明 |", out)
        self.assertIn("待核语义 → l3", out)


class CheckLineRefsUsageErrors(unittest.TestCase):

    def test_missing_md_argument(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo-root", "."],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("未提供 --md", proc.stderr)

    def test_md_file_not_found(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--md", "definitely/not/here.md"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("不存在", proc.stderr)

    def test_ref_without_repo_is_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            md = Path(tmp) / "doc.md"
            md.write_text("x\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "--md", str(md), "--ref", "deadbeef"],
                capture_output=True,
                text=True,
            )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--repo", proc.stderr)


class CheckLineRefsSelfScan(unittest.TestCase):

    def test_skill_docs_scan_clean(self):
        docs = [
            SKILL_DIR / "SKILL.md",
            SKILL_DIR / "references" / "qa-runbook.md",
        ]
        cmd = [sys.executable, str(SCRIPT), "--repo-root", str(REPO_ROOT)]
        for doc in docs:
            cmd.extend(["--md", str(doc)])
        proc = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("✅ 全部通过", proc.stdout)


class CheckLineRefsAtRef(unittest.TestCase):

    def test_at_ref_in_range_is_valid(self):
        md = "见 `src/app.py@dev#L3`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 0, out)
        self.assertIn("✅ 全部通过（1 条引用）", out)
        self.assertIn("src/app.py@dev", out)

    def test_at_ref_not_double_counted_as_bare(self):
        md = "见 `src/app.py@dev#L3`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 0, out)
        self.assertIn("未绑定裸行号 0 条", out)

    def test_at_ref_overrun_is_critical(self):
        md = "见 `src/app.py@dev#L99`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 1)
        self.assertIn("Critical", out)
        self.assertIn("99 > 文件实际 5 行", out)
        self.assertIn("src/app.py@dev", out)

    def test_at_ref_dangling_is_required(self):
        md = "见 `src/nope.py@dev#L2`。\n"
        rc, out, _ = run_cli(md, {})
        self.assertEqual(rc, 1)
        self.assertIn("Required", out)
        self.assertIn("悬空引用：目标文件在 dev 不存在", out)
        self.assertIn("src/nope.py@dev", out)
        self.assertIn("本地模式按工作区内容近似校验", out)

    def test_at_ref_range_end_overrun_is_critical(self):
        md = "区间 `src/app.py@dev#L1-L99`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 1)
        self.assertIn("Critical", out)
        self.assertIn("1/99", out)

    def test_local_mode_marks_at_ref_as_approximate(self):
        md = "见 `src/app.py@dev#L3`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 0, out)
        self.assertIn("本地模式按工作区内容近似校验", out)

    def test_require_ref_flags_reference_without_ref(self):
        md = "见 `src/app.py:L3` 与 `src/app.py@dev#L3`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY}, extra_args=["--require-ref"])
        self.assertEqual(rc, 1)
        self.assertIn("Required", out)
        self.assertIn("缺 @ref", out)
        rc2, out2, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc2, 0, out2)
        self.assertNotIn("缺 @ref", out2)

    def _run_remote(self, md_text, fake_grape, ref="dev"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            md = root / "doc.md"
            md.write_text(md_text, encoding="utf-8")
            cmd = [
                sys.executable,
                str(SCRIPT),
                "--repo-root", str(root),
                "--md", str(md),
                "--repo", "grape-dev/grape-skills",
                "--ref", ref,
                "--grape-bin", str(fake_grape),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True)
            return proc.returncode, proc.stdout, proc.stderr

    def _fake_grape(self, tmp_dir):
        log = Path(tmp_dir) / "refs.log"
        script = Path(tmp_dir) / "fake-grape.py"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import base64, json, sys\n"
            "args = sys.argv[1:]\n"
            "def val(f):\n"
            "    return args[args.index(f) + 1] if f in args else ''\n"
            "ref, path = val('--ref'), val('--path')\n"
            "open(%r, 'a').write(ref + ':' + path + '\\n')\n"
            "files = {('dev', 'src/app.py'): 'a\\nb\\nc\\nd\\ne\\n',\n"
            "         ('2f1ec3e', 'src/app.py'): 'a\\nb\\nc\\nd\\ne\\n',\n"
            "         ('other', 'src/app.py'): 'a\\nb\\n'}\n"
            "if (ref, path) not in files:\n"
            "    sys.stderr.write('HTTP 404: not found\\n')\n"
            "    sys.exit(1)\n"
            "print(json.dumps({'content': base64.b64encode(files[(ref, path)].encode()).decode(),\n"
            "                  'encoding': 'base64'}))\n" % str(log),
            encoding="utf-8",
        )
        script.chmod(0o755)
        return script, log

    def test_remote_mode_uses_each_reference_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            script, log = self._fake_grape(tmp)
            md = "见 `src/app.py@dev#L5` 与 `src/app.py@other#L2`。\n"
            rc, out, _ = self._run_remote(md, script)
            self.assertEqual(rc, 0, out)
            self.assertIn("✅ 全部通过（2 条引用）", out)
            refs = log.read_text(encoding="utf-8").splitlines()
            self.assertIn("dev:src/app.py", refs)
            self.assertIn("other:src/app.py", refs)

    def test_remote_mode_at_ref_overrides_cli_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            script, _ = self._fake_grape(tmp)
            md = "见 `src/app.py@other#L4`。\n"
            rc, out, _ = self._run_remote(md, script)
            self.assertEqual(rc, 1)
            self.assertIn("4 > 文件实际 2 行", out)
            self.assertIn("src/app.py@other", out)

    def test_remote_mode_accepts_sha_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            script, log = self._fake_grape(tmp)
            md = "见 `src/app.py@2f1ec3e#L5`。\n"
            rc, out, _ = self._run_remote(md, script)
            self.assertEqual(rc, 0, out)
            self.assertIn("2f1ec3e:src/app.py", log.read_text(encoding="utf-8"))

    def test_remote_mode_at_ref_dangling(self):
        with tempfile.TemporaryDirectory() as tmp:
            script, _ = self._fake_grape(tmp)
            md = "见 `src/app.py@missingref#L1`。\n"
            rc, out, _ = self._run_remote(md, script)
            self.assertEqual(rc, 1)
            self.assertIn("悬空引用：目标文件在 missingref 不存在", out)


if __name__ == "__main__":
    unittest.main()

