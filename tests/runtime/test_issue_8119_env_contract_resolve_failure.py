import os
import sys
from unittest.mock import patch

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "../..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.agents import executor as ex
from src.domains.runtime.pipeline import event_pipeline as ep
from src.domains.insight.observability import logs as obs_logs
from src.kernel import worker_package as wp

REPO = "gitcode:owner/test-8119"
LABEL = "[Agent:chat|repo:gitcode:owner/test-8119] "


def test_worker_manifest_covers_event_rule():
    assert "src/api/event_rule.py" in wp.MANIFEST
    assert "src.api.event_rule" in wp.WORKER_REQUIRED_IMPORTS
    assert "src.domains.runtime.pipeline.event_pipeline" in wp.WORKER_REQUIRED_IMPORTS
    wp.assert_worker_import_coverage()
    without_rule = [m for m in wp.MANIFEST if m != "src/api/event_rule.py"]
    with pytest.raises(RuntimeError, match="event_rule"):
        wp.assert_worker_import_coverage(manifest=without_rule)


def test_resolve_import_failure_logs_task_backend_and_available_modules():
    warnings = []
    env = {"ISSUE_NUMBER": "8119", "ACCOUNT": "alice",
           "DEVOPS_EVENT_TYPE": "issue_opened", "GRAPE_TASK_ID": "t_deadbeef01"}
    # Base drift: event_pipeline no longer imports src.api.event_rule at module
    # level (now lazy inside functions), so popping the module and masking
    # event_rule no longer raises ImportError. Force the same failure shape.
    err = ImportError("No module named 'src.api.event_rule'",
                      name="src.api.event_rule")
    with patch.object(ep, "fill_issue_id_env", side_effect=err), \
            patch.object(ex.log, "warning", lambda msg, *a, **k: warnings.append(msg)), \
            patch("src.domains.runtime.engine.repogit._read_scene_work_branch",
                  return_value="dev"):
        ex._apply_runtime_env_contract(
            env, event_type="issue_opened", account="alice", repo_key=REPO,
            label=LABEL, backend_name="atomcode", event_seq=42)
    text = " ".join(warnings)
    assert "GRAPE_ISSUE_ID resolve failed" in text
    assert "[task t_deadbeef01]" in text
    assert "seq=42" in text
    assert "backend=atomcode" in text
    assert "missing_module=src.api.event_rule" in text
    assert "available_api_modules=" in text
    task_id, _repo = obs_logs.extract_context(text)
    assert task_id == "t_deadbeef01"


def test_emit_issue_id_env_failure_carries_task_marker():
    warnings = []
    env = {"GRAPE_TASK_ID": "t_cafebabe02"}
    with patch.object(ep.log, "warning", lambda msg, *a, **k: warnings.append(msg)):
        ok = ep.emit_issue_id_env(env, REPO, "", "", "8119", where="unit")
    assert ok is False
    text = " ".join(warnings)
    assert "GRAPE_ISSUE_ID resolve failed" in text
    assert "[task t_cafebabe02]" in text
    task_id, _repo = obs_logs.extract_context(text)
    assert task_id == "t_cafebabe02"
