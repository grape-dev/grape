"""影子差异报表解析 · 只读聚合。"""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "authz_shadow_report.py"

SAMPLE = "\n".join([
    "2026-12-07T20:00:00 [AUTHZ] shadow deny subject=grape:1 cap=repo.code.push scope=org:acme/repo:A reason=TIER_INSUFFICIENT",
    "2026-12-07T20:00:01 [AUTHZ] shadow deny subject=grape:2 cap=repo.code.read scope=org:acme/repo:A reason=ORG_DEFAULT_NONE",
    "2026-12-07T20:00:02 [AUTHZ] shadow deny subject=grape:1 cap=repo.code.push scope=org:acme/repo:B reason=TIER_INSUFFICIENT",
    "2026-12-07T20:00:03 unrelated log line",
])


def test_report_from_file(tmp_path):
    log = tmp_path / "shadow.log"
    log.write_text(SAMPLE, encoding="utf-8")
    res = subprocess.run(
        [sys.executable, str(SCRIPT), "--file", str(log), "--json"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr
    report = json.loads(res.stdout)
    assert report["total"] == 3
    assert report["by_reason"] == {"TIER_INSUFFICIENT": 2, "ORG_DEFAULT_NONE": 1}
    assert report["top_capabilities"]["repo.code.push"] == 2
    assert report["top_scopes"]["org:acme/repo:A"] == 2


def test_report_from_stdin():
    res = subprocess.run(
        [sys.executable, str(SCRIPT), "--json"],
        cwd=str(ROOT), input=SAMPLE, capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["total"] == 3