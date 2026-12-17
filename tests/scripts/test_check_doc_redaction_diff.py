"""Issue #5985：check-doc-redaction.py --diff 缺 base 参数不得静默通过。

端到端跑脚本本体（子进程 + 真实 git 仓库），断言退出码、命中行与扫描范围回显。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check-doc-redaction.py"

# 拆开拼装：用例需要一条 RFC1918 样本证明门禁能报出来，但本文件本身不得带内网 IP 字面量，
# 否则本仓库的敏感增量扫描会指向这份测试代码。
LEAK_IP = ".".join(["192", "168", "1", "10"])


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), *args],
        cwd=repo, capture_output=True, text=True,
    )


def _repo(tmp_path: Path) -> tuple:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "gate-test@example.com")
    _git(tmp_path, "config", "user.name", "gate-test")
    (tmp_path / "docs").mkdir()
    page = tmp_path / "docs" / "page.md"
    page.write_text("公开文档\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path, page


def test_diff_without_base_fails_closed(tmp_path):
    repo, _ = _repo(tmp_path)
    result = _run(repo, "--diff")
    assert result.returncode == 2
    assert "docs-redaction: OK" not in result.stdout
    assert "--diff" in result.stderr


def test_diff_with_blank_base_fails_closed(tmp_path):
    repo, _ = _repo(tmp_path)
    result = _run(repo, "--diff", "  ")
    assert result.returncode == 2
    assert "docs-redaction: OK" not in result.stdout


def test_added_internal_ip_is_reported_with_scan_scope(tmp_path):
    repo, page = _repo(tmp_path)
    page.write_text(f"公开文档\n内网 {LEAK_IP} 部署\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "leak")
    result = _run(repo, "--diff", "HEAD~1")
    assert result.returncode == 1
    assert LEAK_IP in result.stdout
    assert "1 个文件" in result.stdout
    assert "1 行新增" in result.stdout


def test_clean_change_reports_scan_scope(tmp_path):
    repo, page = _repo(tmp_path)
    page.write_text("公开文档\n新增公开段落\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "doc")
    result = _run(repo, "--diff", "HEAD~1")
    assert result.returncode == 0
    assert "1 个文件" in result.stdout
    assert "1 行新增" in result.stdout


def test_empty_range_reports_zero_scan(tmp_path):
    repo, _ = _repo(tmp_path)
    result = _run(repo, "--diff", "HEAD")
    assert result.returncode == 0
    assert "0 个文件" in result.stdout
    assert "0 行新增" in result.stdout