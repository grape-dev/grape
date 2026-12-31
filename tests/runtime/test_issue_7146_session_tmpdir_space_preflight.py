"""Issue #7146：注入 TASK_TMPDIR 前的剩余空间预检、回退与 fail-fast。

缺陷：声明目录「存在且可写」只证明能写少量字节；tmpfs 接近满盘时写探针仍通过，
编码/测试链路中途才 ENOSPC。注入前须按剩余空间/占用率阈值探测，不足即走既有回退链；
全部候选不可用则启动前结构化失败，不得 return 带病 env；高占用与回退量进快照可告警。
"""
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


@pytest.fixture(autouse=True)
def _sandbox_off(monkeypatch):
    monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "off")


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
    # 声明目录满盘（占用率 100%），其它候选充足——确定性触发回退且工作区块可承接。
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
    # 占用率约 83%（<95%）但剩余仅 100MB（<512MB）——低剩余同样必须回退。
    monkeypatch.setattr(st, "_disk_usage",
                        _fake_usage(declared, total=600 * 1024 ** 2,
                                    free=100 * 1024 ** 2))

    out = st.ensure_session_tmpdir(env, "t_7146_lowfree", workspace=str(workspace))

    assert out[st.ENV_TASK_TMPDIR] != declared
    assert out[st.ENV_FALLBACK] == "1"
    assert st.session_tmpdir_metrics_snapshot()["session_tmpdir_high_usage_total"] == 0


def test_verify_low_space_workspace_falls_through(tmp_path, monkeypatch):
    """执行前切换目标空间不足时继续剩余档位，不直接失败。"""
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_7146_verify", root=str(root))
    declared = env[st.ENV_TASK_TMPDIR]
    monkeypatch.setattr(st, "_disk_usage", _fake_usage(declared))
    st.ensure_session_tmpdir(env, "t_7146_verify", workspace=str(workspace))
    ws_tmp = st.workspace_session_tmpdir(str(workspace), "t_7146_verify")
    # 声明探针被清空 → verify 切换到工作区；工作区近满，须继续回退 worker-local。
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
    """声明确认探针消失触发锚点恢复时，近满工作区不得被注入，须继续剩余档位。"""
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_7146_anchor_low", root=str(root))
    declared = env[st.ENV_TASK_TMPDIR]
    monkeypatch.setattr(st, "_disk_usage", _fake_usage(declared))
    st.ensure_session_tmpdir(env, "t_7146_anchor_low", workspace=str(workspace))
    ws_tmp = st.workspace_session_tmpdir(str(workspace), "t_7146_anchor_low")
    # 声明目录持久探针被清空；工作区 .tmp 剩余 100MB（<512MB）且占用 83%（<95%）。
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
    """工作区与全部剩余档位均空间不足时才在执行前阻断。"""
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
    # 写探针失败的档位也要留明细，否则无法判断是哪一档被拒。
    assert {"workspace", "worker-local", "mktemp"} <= {
        probe["tier"] for probe in exc.detail["probes"]}
    assert st.session_tmpdir_metrics_snapshot()["session_tmpdir_unavailable_total"] == 1


def test_space_threshold_env_override(monkeypatch):
    monkeypatch.setenv(st.ENV_MIN_FREE_MB, "1024")
    monkeypatch.setenv(st.ENV_MAX_USED_PCT, "90")
    assert st._space_thresholds() == (1024 * 1024 * 1024, 90.0)
    # 非法值回落默认阈值（不因运维手误改变判定口径）。
    monkeypatch.setenv(st.ENV_MIN_FREE_MB, "not-a-number")
    monkeypatch.setenv(st.ENV_MAX_USED_PCT, "not-a-percent")
    min_free, max_used = st._space_thresholds()
    assert min_free == st.DEFAULT_MIN_FREE_MB * 1024 * 1024
    assert max_used == st.DEFAULT_MAX_USED_PCT
    # NaN / inf 不是有限正数：不得流入 int() 抛异常而绕过预检。
    for bad in ("nan", "inf", "-inf"):
        monkeypatch.setenv(st.ENV_MIN_FREE_MB, bad)
        monkeypatch.setenv(st.ENV_MAX_USED_PCT, bad)
        min_free, max_used = st._space_thresholds()
        assert min_free == st.DEFAULT_MIN_FREE_MB * 1024 * 1024
        assert max_used == st.DEFAULT_MAX_USED_PCT


def test_space_reasons_classified_separately(monkeypatch):
    """空间预检原因单列一类，便于巡检区分声明目录回收。"""
    for reason in ("low-space", "low-free", "high-used", "space-stat-failed"):
        assert st.failure_class(reason) == st.FAILURE_SPACE_PREFLIGHT
    assert st.failure_class(st._REASON_CLEARED) == st.FAILURE_DECLARED_RECLAIMED
