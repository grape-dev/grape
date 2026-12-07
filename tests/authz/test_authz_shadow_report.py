"""影子差异报表解析 · 只读聚合。"""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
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


def test_report_from_decisions(tmp_path):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    env = dict(os.environ, GRAPE_AUTHZ_DB=str(tmp_path / "authz.sqlite"))
    proc = subprocess.Popen([sys.executable, "apps/authz/main.py", "--port", str(port)],
                            cwd=str(ROOT), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if urllib.request.urlopen(base + "/health", timeout=1).status == 200:
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.15)
        payload = json.dumps({"subject": "grape:none", "capability": "repo.code.read",
                              "scope": "org:a/repo:b"}).encode()
        req = urllib.request.Request(base + "/v1/check", data=payload, method="POST",
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5).read()

        res = subprocess.run(
            [sys.executable, str(SCRIPT), "--decisions", "--authz-url", base, "--json"],
            cwd=str(ROOT), capture_output=True, text=True,
        )
        assert res.returncode == 0, res.stderr
        report = json.loads(res.stdout)
        assert report["total"] >= 1
        assert "SUBJECT_DISABLED" in report["by_reason"]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # noqa: PERF203
            proc.kill()