from __future__ import annotations

import importlib.util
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


def test_real_governed_files_have_zero_violations(monkeypatch):
    repo = Path(__file__).resolve().parents[2]
    monkeypatch.chdir(repo)
    result = gate.collect("")
    assert result["violations"] == []
    assert len(result["current"]) >= 262
    assert "src/domains/runtime/engine/jq_guard.py" in result["current"]
    assert result["current"]["src/domains/runtime/engine/jq_guard.py"]["undecided"] == 0
    assert "src/domains/runtime/routes/runtime.py" in result["current"]
