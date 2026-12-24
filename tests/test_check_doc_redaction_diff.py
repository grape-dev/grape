"""Issue #5985：check-doc-redaction.py --diff 缺 base 参数不得静默通过。

端到端跑脚本本体（子进程 + 真实 git 仓库），断言退出码、命中行与扫描范围回显。
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-doc-redaction.py"

LEAK_IP = ".".join(["192", "168", "1", "10"])


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), *args],
        cwd=repo, capture_output=True, text=True,
    )


def _repo(path: Path) -> tuple:
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "gate-test@example.com")
    _git(path, "config", "user.name", "gate-test")
    (path / "docs").mkdir()
    page = path / "docs" / "page.md"
    page.write_text("公开文档\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "base")
    return path, page


class CheckDocRedactionDiffTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo, self.page = _repo(Path(tmp.name))

    def _commit_change(self, content: str, message: str = "change") -> None:
        self.page.write_text(content, encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", message)

    def test_diff_without_base_fails_closed(self) -> None:
        result = _run(self.repo, "--diff")
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("docs-redaction: OK", result.stdout)
        self.assertIn("--diff", result.stderr)

    def test_diff_with_blank_base_fails_closed(self) -> None:
        result = _run(self.repo, "--diff", "  ")
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("docs-redaction: OK", result.stdout)

    def test_invalid_base_fails_closed(self) -> None:
        result = _run(self.repo, "--diff", "no-such-base-ref")
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("docs-redaction: OK", result.stdout)
        self.assertIn("FAILED", result.stderr)

    def test_added_internal_ip_is_reported_with_scan_scope(self) -> None:
        self._commit_change(f"公开文档\n内网 {LEAK_IP} 部署\n", "leak")
        result = _run(self.repo, "--diff", "HEAD~1")
        self.assertEqual(result.returncode, 1)
        self.assertIn(LEAK_IP, result.stdout)
        self.assertIn("1 个文件", result.stdout)
        self.assertIn("1 行新增", result.stdout)

    def test_clean_change_reports_scan_scope(self) -> None:
        self._commit_change("公开文档\n新增公开段落\n", "doc")
        result = _run(self.repo, "--diff", "HEAD~1")
        self.assertEqual(result.returncode, 0)
        self.assertIn("1 个文件", result.stdout)
        self.assertIn("1 行新增", result.stdout)

    def test_empty_range_reports_zero_scan(self) -> None:
        result = _run(self.repo, "--diff", "HEAD")
        self.assertEqual(result.returncode, 0)
        self.assertIn("0 个文件", result.stdout)
        self.assertIn("0 行新增", result.stdout)

    def test_deleted_file_counts_as_changed_file(self) -> None:
        self.page.unlink()
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "delete")
        result = _run(self.repo, "--diff", "HEAD~1")
        self.assertEqual(result.returncode, 0)
        self.assertIn("1 个文件", result.stdout)
        self.assertIn("0 行新增", result.stdout)


if __name__ == "__main__":
    unittest.main()