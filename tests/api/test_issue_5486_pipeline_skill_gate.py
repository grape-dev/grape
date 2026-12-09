"""Issue #5486：发布前置技能物化门禁（configs/pipelines.json 全技能）。

覆盖：缺失技能 → 「场景/节点/技能/reason」+ 非零退出；--warn-only 仅告警；
组织三包交付一致性检查可离线断言。
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "deploy_preflight.py"

_spec = importlib.util.spec_from_file_location("deploy_preflight_5486", SCRIPT)
assert _spec is not None and _spec.loader is not None
dp = importlib.util.module_from_spec(_spec)
sys.modules["deploy_preflight_5486"] = dp
_spec.loader.exec_module(dp)


def _pipelines(tmp_path: Path) -> Path:
    p = tmp_path / "pipelines.json"
    p.write_text(json.dumps({
        "scenes": {
            "org": {"scene_type": "org", "nodes": [
                {"id": "org_intake", "skill": "org-intake-cli"},
                {"id": "org_dispatch", "skill": "org-dispatch-cli"},
            ]},
        }
    }), encoding="utf-8")
    return p


def test_gate_fails_with_scene_node_skill_reason(tmp_path, monkeypatch):
    p = _pipelines(tmp_path)

    def _verify(skill, skill_id=0):
        if skill == "org-dispatch-cli":
            return False, "skill 'org-dispatch-cli' unresolvable (no row, no official bundle)", 0
        return True, "ok", 0

    monkeypatch.setattr(dp, "_verify_skill_materializable", _verify)
    c = dp.check_pipeline_skills(str(p))
    assert c.ok is False
    assert "org / 节点 org_dispatch / 技能 org-dispatch-cli" in c.detail
    assert "unresolvable" in c.detail


def test_gate_warn_only_does_not_fail(tmp_path, monkeypatch):
    p = _pipelines(tmp_path)
    monkeypatch.setattr(dp, "_verify_skill_materializable",
                        lambda skill, skill_id=0: (False, "missing", 0))
    c = dp.check_pipeline_skills(str(p), warn_only=True)
    assert c.ok is True
    assert "WARN" in c.detail
    assert "org-intake-cli" in c.detail


def test_gate_passes_when_all_materializable(tmp_path, monkeypatch):
    p = _pipelines(tmp_path)
    monkeypatch.setattr(dp, "_verify_skill_materializable",
                        lambda skill, skill_id=0: (True, "ok", 0))
    c = dp.check_pipeline_skills(str(p))
    assert c.ok is True
    assert "全部可物化" in c.detail


def test_gate_cli_nonzero_exit_on_missing_skill(tmp_path):
    """发布门禁默认阻断：CLI 退出码 1（不依赖 DB 连通即可先拦技能缺口）。"""
    p = tmp_path / "pipelines.json"
    p.write_text(json.dumps({"scenes": {"org": {"nodes": [
        {"id": "org_intake", "skill": "zzz-5486-ghost-skill"},
    ]}}}), encoding="utf-8")
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "--role", "mgmt",
         "--db-path", str(tmp_path / "none.db"),
         "--pipelines", str(p),
         "--contracts-dir", str(ROOT / "contracts")],
        capture_output=True, text=True, timeout=120,
        env={k: v for k, v in os.environ.items() if not k.startswith("GRAPE_DSN_")})
    assert r.returncode == 1, r.stdout + r.stderr
    assert "pipeline_skills" in r.stdout
    assert "zzz-5486-ghost-skill" in r.stdout


def test_org_bundles_present_in_repo():
    c = dp.check_org_skill_bundles()
    assert c.ok is True, c.detail


def test_org_bundles_check_flags_missing(tmp_path):
    c = dp.check_org_skill_bundles(str(tmp_path))
    assert c.ok is False
    assert "org-intake-cli" in c.detail