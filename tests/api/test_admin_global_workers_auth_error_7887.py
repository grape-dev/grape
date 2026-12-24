"""兼容修复：401/403 认证失效与 scan 软入队行为回归（Node 执行真实 composable）。"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
JS_TEST = ROOT / "tests/api/js/test_admin_global_workers_auth_7887.mjs"


def test_admin_global_workers_auth_and_scan_behavior():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    if not (ROOT / "src/api/frontend/app/node_modules/vue").exists():
        pytest.skip("frontend node_modules not installed")
    proc = subprocess.run(
        [node, str(JS_TEST)], cwd=str(ROOT),
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, f"node behavior test failed:\n{proc.stdout}\n{proc.stderr}"
    assert "OK: admin global workers auth behavior" in proc.stdout


def test_locale_keys_present_in_both_languages():
    for lang in ("zh", "en"):
        p = ROOT / f"src/api/frontend/shell/locales/{lang}/admin.json"
        gw = json.loads(p.read_text(encoding="utf-8"))["global_workers"]
        for key in ("auth_expired_title", "auth_expired_hint", "relogin",
                    "overview_loading", "overview_error_title",
                    "scan_queued_for_worker", "scan_queue_tip"):
            assert isinstance(gw.get(key), str) and gw[key].strip(), (lang, key)