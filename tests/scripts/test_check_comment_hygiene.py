from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_comment_hygiene.py"
spec = importlib.util.spec_from_file_location("check_comment_hygiene", _SCRIPT)
gate = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(gate)


def test_issue_ref_and_undecided_in_line_comments_are_detected():
    text = 'x = 1  # Issue #1234\n# <undecided> later\ny = "Issue #999"\n'
    result = gate.analyze_text(text)
    assert result["issue_refs"] == [1]
    assert result["undecided"] == [2]


def test_undecided_with_detail_is_detected():
    text = '# <undecided: pending threshold>\nx = 1  # <UNDECIDED: another>\n'
    result = gate.analyze_text(text)
    assert result["undecided"] == [1, 2]


def test_docstring_is_not_scanned():
    text = '"""Issue #123 <undecided>"""\nx = "Issue #456"\n'
    result = gate.analyze_text(text)
    assert result["issue_refs"] == []
    assert result["undecided"] == []


def test_long_block_boundary():
    block10 = "# a\n" * 10 + "x = 1\n"
    block9 = "# a\n" * 9 + "x = 1\n"
    assert gate.counts(block10)["long_blocks"] == 1
    assert gate.counts(block9)["long_blocks"] == 0


def test_ratchet_allows_decrease_and_rejects_increase():
    baseline = {"src/a.py": {"issue_refs": 2, "undecided": 1, "long_blocks": 1}}
    decreased = {"src/a.py": {"issue_refs": 1, "undecided": 0, "long_blocks": 0}}
    increased = {"src/a.py": {"issue_refs": 3, "undecided": 1, "long_blocks": 1}}
    assert gate.evaluate(decreased, baseline) == []
    assert {v["rule"] for v in gate.evaluate(increased, baseline)} == {"issue_refs"}


def test_governed_file_must_stay_at_zero():
    current = {gate.GOVERNED_FILES[0]: {"issue_refs": 1, "undecided": 0, "long_blocks": 0}}
    baseline = {gate.GOVERNED_FILES[0]: {"issue_refs": 1, "undecided": 0, "long_blocks": 0}}
    assert [v["rule"] for v in gate.evaluate(current, baseline)] == ["issue_refs"]


def test_device_domain_paths_must_stay_at_zero():
    paths = [
        "src/domains/runtime/agents/executor.py",
        "src/domains/runtime/engine/agent.py",
        "src/domains/runtime/routes/runtime.py",
    ]
    current = {p: {"issue_refs": 1, "undecided": 0, "long_blocks": 0} for p in paths}
    violations = gate.evaluate(current, current)
    assert {v["path"] for v in violations} == set(paths)
    assert {v["rule"] for v in violations} == {"issue_refs"}


def test_governed_files_covers_device_domain():
    repo = Path(__file__).resolve().parents[2]
    files = set(gate.governed_files(repo))
    assert "src/domains/runtime/agents/executor.py" in files
    assert "src/domains/runtime/engine/agent.py" in files
    assert "src/domains/runtime/routes/runtime.py" in files


def test_undecided_registered_in_pending_ledger_is_exempt(tmp_path):
    ledger = tmp_path / "docs" / "issue-9999"
    ledger.mkdir(parents=True)
    (ledger / "pending-values.md").write_text(
        "# Issue #9999 Pending Values\n\n## Pending values\n\n"
        "| v | 5 | `src/domains/runtime/engine/registered.py` | x | y | z |\n",
        encoding="utf-8")
    src = tmp_path / "src" / "domains" / "runtime" / "engine"
    src.mkdir(parents=True)
    registered = src / "registered.py"
    registered.write_text(
        "# 来源=五源登记：<undecided: pending measurement>。\nVALUE = 5\n",
        encoding="utf-8")
    unregistered = src / "unregistered.py"
    unregistered.write_text("# <undecided: not registered>\nVALUE = 5\n",
                           encoding="utf-8")
    files = [
        "src/domains/runtime/engine/registered.py",
        "src/domains/runtime/engine/unregistered.py",
    ]
    current = gate.analyze_files(tmp_path, files)
    assert current["src/domains/runtime/engine/registered.py"]["undecided"] == 0
    assert current["src/domains/runtime/engine/registered.py"]["undecided_registered"] == 1
    assert current["src/domains/runtime/engine/unregistered.py"]["undecided"] == 1
    violations = gate.evaluate(current, {})
    assert [v["path"] for v in violations] == [
        "src/domains/runtime/engine/unregistered.py"
    ]


def test_registered_file_plain_undecided_still_violates(tmp_path):
    ledger = tmp_path / "docs" / "issue-9999"
    ledger.mkdir(parents=True)
    (ledger / "pending-values.md").write_text(
        "## Pending values\n\n| v | 5 | `src/domains/runtime/engine/registered.py` | x | y | z |\n",
        encoding="utf-8")
    path = "src/domains/runtime/engine/registered.py"
    src = tmp_path / "src" / "domains" / "runtime" / "engine"
    src.mkdir(parents=True)
    (src / "registered.py").write_text(
        "# 来源=五源登记：<undecided: pending measurement>。\n"
        "# <undecided: totally-new-value>\n"
        "# Issue #12345 leaked reference\n"
        "VALUE = 5\n",
        encoding="utf-8")
    current = gate.analyze_files(tmp_path, [path])
    assert current[path]["undecided"] == 1
    assert current[path]["undecided_registered"] == 1
    assert current[path]["issue_refs"] == 1
    violations = gate.evaluate(current, {})
    assert {(v["path"], v["rule"]) for v in violations} == {
        (path, "undecided"), (path, "issue_refs")}


def test_undecided_only_registered_form_matches_credit():
    registered_form = "# 来源=五源登记：<undecided: pending measurement>。\n"
    assert gate.counts(registered_form, True) == {
        "issue_refs": 0, "undecided": 0, "long_blocks": 0, "undecided_registered": 1}
    assert gate.counts(registered_form, False)["undecided"] == 1
    plain = "# <undecided: plain>\n"
    assert gate.counts(plain, True)["undecided"] == 1


def test_source_backed_and_non_pending_sections_do_not_register(tmp_path):
    ledger = tmp_path / "docs" / "issue-9999"
    ledger.mkdir(parents=True)
    (ledger / "pending-values.md").write_text(
        "# Issue #9999 Pending Evidence\n\n"
        "## Source-backed values (not pending)\n\n"
        "| v | 5 | `src/domains/runtime/engine/source_backed.py` | x | y | z |\n\n"
        "## 已定案数值\n\n"
        "| v | 5 | `src/domains/runtime/engine/finalized.py` | x | y | z |\n\n"
        "## Pending values (INSUFFICIENT DATA TO VERIFY)\n\n"
        "| v | 5 | `src/domains/runtime/engine/pending.py` | x | y | z |\n",
        encoding="utf-8")
    registered = gate.registered_undecided_paths(tmp_path)
    assert "src/domains/runtime/engine/pending.py" in registered
    assert "src/domains/runtime/engine/source_backed.py" not in registered
    assert "src/domains/runtime/engine/finalized.py" not in registered


def test_removing_ledger_row_reverts_exemption(tmp_path):
    path = "src/domains/runtime/engine/registered.py"
    src = tmp_path / "src" / "domains" / "runtime" / "engine"
    src.mkdir(parents=True)
    (src / "registered.py").write_text(
        "# 来源=五源登记：<undecided: pending measurement>。\nVALUE = 5\n",
        encoding="utf-8")
    assert gate.analyze_files(tmp_path, [path])[path]["undecided"] == 1
    ledger = tmp_path / "docs" / "issue-9999"
    ledger.mkdir(parents=True)
    ledger_file = ledger / "pending-values.md"
    ledger_file.write_text(
        "## Pending values\n\n| v | 5 | `src/domains/runtime/engine/registered.py` | x | y | z |\n",
        encoding="utf-8")
    assert gate.analyze_files(tmp_path, [path])[path]["undecided"] == 0
    ledger_file.write_text("## Pending values\n\n| v | 5 | `src/other.py` | x | y | z |\n",
                           encoding="utf-8")
    assert gate.analyze_files(tmp_path, [path])[path]["undecided"] == 1


def test_is_governed_path_normalization_boundaries():
    assert gate.is_governed("./src/domains/runtime/engine/agent.py")
    assert gate.is_governed("src\\domains\\runtime\\engine\\agent.py")
    assert gate.is_governed("src/domains/runtime/routes/runtime.py")
    assert not gate.is_governed("src/domains/runtime/engine2/agent.py")
    assert not gate.is_governed("src/domains/runtime/routes/runtime_extra.py")
    assert not gate.is_governed("src/domains/runtime/agents_extra/x.py")


def test_collect_diff_mode_and_main_exit_codes(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "config", "user.name", "t"], check=True)
    target = repo / "src" / "domains" / "runtime" / "engine"
    target.mkdir(parents=True)
    (target / "agent.py").write_text("# clean\ndef f():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], check=True)
    subprocess.run(["git", "commit", "-qm", "base"], check=True)
    assert gate.main(["--base", "HEAD", "--head", "HEAD"]) == 0
    (target / "agent.py").write_text(
        "# Issue #99999\ndef f():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], check=True)
    subprocess.run(["git", "commit", "-qm", "bad"], check=True)
    result = gate.collect("HEAD~1", "HEAD")
    assert result["mode"] == "diff"
    assert {(v["path"], v["rule"]) for v in result["violations"]} == {
        ("src/domains/runtime/engine/agent.py", "issue_refs")}
    assert gate.main(["--base", "HEAD~1", "--head", "HEAD"]) == 1
    assert gate.main(["--base", "HEAD", "--head", "HEAD"]) == 0


def test_real_governed_files_have_zero_violations(monkeypatch):
    repo = Path(__file__).resolve().parents[2]
    monkeypatch.chdir(repo)
    result = gate.collect("")
    assert result["violations"] == []
    assert len(result["current"]) >= 262
    assert "src/domains/runtime/engine/jq_guard.py" in result["current"]
    assert result["current"]["src/domains/runtime/engine/jq_guard.py"]["undecided"] == 0
    assert "src/domains/runtime/routes/runtime.py" in result["current"]
