import json
import logging
import os
from types import SimpleNamespace

import pytest

from src.domains.runtime.engine import session_tmpdir as st


@pytest.fixture(autouse=True)
def _reset_space_metrics(monkeypatch):
    monkeypatch.setattr(st, "_SPACE_FALLBACK_TOTAL", 0)
    monkeypatch.setattr(st, "_HIGH_USAGE_TOTAL", 0)
    monkeypatch.setattr(st, "_UNAVAILABLE_TOTAL", 0)


def _dirs(tmp_path):
    root = tmp_path / "tmp"
    root.mkdir()
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    return root, workspace


def _usage(total, free):
    return SimpleNamespace(total=total, used=max(total - free, 0), free=free)


def _fake_usage(declared, *, total=4 * 1024 ** 3, free=3 * 1024 ** 3):
    declared_real = os.path.realpath(declared)

    def _usage_for(path):
        if os.path.realpath(str(path)) == declared_real:
            return _usage(total, free)
        return _usage(4 * 1024 ** 3, 3 * 1024 ** 3)

    return _usage_for


def test_ample_space_keeps_declared_path(tmp_path, monkeypatch):
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_7146_ok", root=str(root))
    declared = env[st.ENV_TASK_TMPDIR]
    monkeypatch.setattr(st, "_disk_usage", _fake_usage(declared))

    out = st.ensure_session_tmpdir(env, "t_7146_ok", workspace=str(workspace))

    assert out[st.ENV_TASK_TMPDIR] == declared
    assert out[st.ENV_SCOPE] == "declared"
    assert out[st.ENV_FALLBACK] == "0"
    assert st.session_tmpdir_metrics_snapshot()["session_tmpdir_space_fallback_total"] == 0
    assert st.cleanup_session_tmpdir(out, root=str(root)) is True


def test_full_disk_triggers_fallback_and_high_usage_event(tmp_path, monkeypatch, caplog):
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_7146_full", root=str(root))
    declared = env[st.ENV_TASK_TMPDIR]
    monkeypatch.setattr(st, "_disk_usage", _fake_usage(declared, free=0))
    caplog.set_level(logging.WARNING)

    out = st.ensure_session_tmpdir(env, "t_7146_full", workspace=str(workspace))

    assert out[st.ENV_TASK_TMPDIR] != declared
    assert out[st.ENV_SCOPE] == "workspace"
    assert out[st.ENV_FALLBACK] == "1"
    assert os.path.isdir(out[st.ENV_TASK_TMPDIR])

    events = [r.getMessage() for r in caplog.records
              if "session tmpdir space preflight" in r.getMessage()]
    assert events, "满盘必须输出结构化高占用事件"
    payload = json.loads(events[0])
    assert payload["reason"] == "high-used"
    assert payload["used_pct"] == 100.0
    assert payload["path"] == declared
    snap = st.session_tmpdir_metrics_snapshot()
    assert snap["session_tmpdir_space_fallback_total"] == 1
    assert snap["session_tmpdir_high_usage_total"] == 1


def test_low_free_below_threshold_triggers_fallback(tmp_path, monkeypatch):
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_7146_lowfree", root=str(root))
    declared = env[st.ENV_TASK_TMPDIR]
    monkeypatch.setattr(st, "_disk_usage",
                        _fake_usage(declared, total=600 * 1024 ** 2,
                                    free=100 * 1024 ** 2))

    out = st.ensure_session_tmpdir(env, "t_7146_lowfree", workspace=str(workspace))

    assert out[st.ENV_TASK_TMPDIR] != declared
    assert out[st.ENV_FALLBACK] == "1"
    assert st.session_tmpdir_metrics_snapshot()["session_tmpdir_high_usage_total"] == 0


def test_verify_low_space_workspace_falls_through(tmp_path, monkeypatch):
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_7146_verify", root=str(root))
    declared = env[st.ENV_TASK_TMPDIR]
    monkeypatch.setattr(st, "_disk_usage", _fake_usage(declared))
    st.ensure_session_tmpdir(env, "t_7146_verify", workspace=str(workspace))
    ws_tmp = st.workspace_session_tmpdir(str(workspace), "t_7146_verify")
    os.remove(os.path.join(declared, st._PERSIST_PROBE_NAME))
    monkeypatch.setattr(st, "_disk_usage",
                        _fake_usage(ws_tmp, total=600 * 1024 ** 2,
                                    free=100 * 1024 ** 2))

    out = st.verify_session_tmpdir(env, workspace=str(workspace))

    assert out[st.ENV_SCOPE] == "worker-local"
    assert out[st.ENV_FALLBACK] == "1"
    assert out[st.ENV_TASK_TMPDIR] != ws_tmp
    assert os.path.isdir(out[st.ENV_TASK_TMPDIR])
    assert st.session_tmpdir_metrics_snapshot()["session_tmpdir_unavailable_total"] == 0


def test_ensure_anchor_recovery_low_space_workspace_falls_through(tmp_path, monkeypatch):
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_7146_anchor_low", root=str(root))
    declared = env[st.ENV_TASK_TMPDIR]
    monkeypatch.setattr(st, "_disk_usage", _fake_usage(declared))
    st.ensure_session_tmpdir(env, "t_7146_anchor_low", workspace=str(workspace))
    ws_tmp = st.workspace_session_tmpdir(str(workspace), "t_7146_anchor_low")
    os.remove(os.path.join(declared, st._PERSIST_PROBE_NAME))
    monkeypatch.setattr(st, "_disk_usage",
                        _fake_usage(ws_tmp, total=600 * 1024 ** 2,
                                    free=100 * 1024 ** 2))

    out = st.ensure_session_tmpdir(env, "t_7146_anchor_low", workspace=str(workspace))

    assert out[st.ENV_SCOPE] == "worker-local"
    assert out[st.ENV_TASK_TMPDIR] != ws_tmp
    assert out[st.ENV_TASK_TMPDIR] != declared
    assert out[st.ENV_FALLBACK] == "1"
    assert os.path.isdir(out[st.ENV_TASK_TMPDIR])
    assert st.session_tmpdir_metrics_snapshot()["session_tmpdir_unavailable_total"] == 0


def test_verify_all_tiers_low_space_fails_fast(tmp_path, monkeypatch):
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_7146_verify_fail", root=str(root))
    declared = env[st.ENV_TASK_TMPDIR]
    monkeypatch.setattr(st, "_disk_usage", _fake_usage(declared))
    st.ensure_session_tmpdir(env, "t_7146_verify_fail", workspace=str(workspace))
    ws_tmp = st.workspace_session_tmpdir(str(workspace), "t_7146_verify_fail")
    os.remove(os.path.join(declared, st._PERSIST_PROBE_NAME))
    monkeypatch.setattr(st, "_disk_usage", lambda path: _usage(600 * 1024 ** 2,
                                                              100 * 1024 ** 2))

    with pytest.raises(st.SessionTmpdirFallbackError) as ei:
        st.verify_session_tmpdir(env, workspace=str(workspace))

    assert ei.value.probes[0]["tier"] == "workspace"
    assert ei.value.probes[0]["reason"] == "low-free"
    assert st.session_tmpdir_metrics_snapshot()["session_tmpdir_unavailable_total"] == 1


def test_all_fallbacks_unusable_fail_fast(tmp_path, monkeypatch):
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_7146_fail", root=str(root))
    declared = env[st.ENV_TASK_TMPDIR]
    monkeypatch.setattr(st, "_try_prepare", lambda *a, **k: False)

    def _boom(*a, **k):
        raise OSError("no space left on device")

    monkeypatch.setattr(st.tempfile, "mkdtemp", _boom)

    with pytest.raises(st.SessionTmpdirFallbackError) as ei:
        st.ensure_session_tmpdir(env, "t_7146_fail", workspace=str(workspace))

    exc = ei.value
    assert exc.original == declared
    assert exc.reason
    assert exc.detail["event"] == "session tmpdir unavailable"
    assert exc.detail["probes"], "结构化失败必须携带探测明细"
    assert {"workspace", "worker-local", "mktemp"} <= {
        probe["tier"] for probe in exc.detail["probes"]}
    assert st.session_tmpdir_metrics_snapshot()["session_tmpdir_unavailable_total"] == 1


def test_space_threshold_env_override(monkeypatch):
    monkeypatch.setenv(st.ENV_MIN_FREE_MB, "1024")
    monkeypatch.setenv(st.ENV_MAX_USED_PCT, "90")
    assert st._space_thresholds() == (1024 * 1024 * 1024, 90.0)
    monkeypatch.setenv(st.ENV_MIN_FREE_MB, "not-a-number")
    monkeypatch.setenv(st.ENV_MAX_USED_PCT, "not-a-percent")
    min_free, max_used = st._space_thresholds()
    assert min_free == st.DEFAULT_MIN_FREE_MB * 1024 * 1024
    assert max_used == st.DEFAULT_MAX_USED_PCT
    for bad in ("nan", "inf", "-inf"):
        monkeypatch.setenv(st.ENV_MIN_FREE_MB, bad)
        monkeypatch.setenv(st.ENV_MAX_USED_PCT, bad)
        min_free, max_used = st._space_thresholds()
        assert min_free == st.DEFAULT_MIN_FREE_MB * 1024 * 1024
        assert max_used == st.DEFAULT_MAX_USED_PCT


def test_space_reasons_classified_separately(monkeypatch):
    for reason in ("low-space", "low-free", "high-used", "space-stat-failed"):
        assert st.failure_class(reason) == st.FAILURE_SPACE_PREFLIGHT
    assert st.failure_class(st._REASON_CLEARED) == st.FAILURE_DECLARED_RECLAIMED
