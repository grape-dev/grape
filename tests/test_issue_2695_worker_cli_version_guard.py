import pathlib

from src.kernel.cli_version import GRAPE_CLI_MIN_VERSION, parse_version, version_below
from src.domains.runtime.engine import cli_version_guard as guard

REPO = pathlib.Path(__file__).parent.parent


def test_parse_version_handles_probe_output_forms():
    assert parse_version("grape 0.3.3") == (0, 3, 3)
    assert parse_version("0.3.4") == (0, 3, 4)
    assert parse_version("0.4") == (0, 4)
    assert parse_version("") == ()
    assert parse_version("garbage") == ()


def test_version_below_is_numeric_not_lexical():
    assert version_below("0.3.3", "0.3.4") is True
    assert version_below("0.3.10", "0.3.9") is False
    assert version_below("1.0", "0.9.9") is False
    assert version_below("0.3.3", "0.3.3") is False


def test_version_gate_is_single_source_of_truth():
    from src.kernel import worker_package as wp

    assert wp.GRAPE_CLI_MIN_VERSION is GRAPE_CLI_MIN_VERSION, \
        "worker_package 应复用 src.cli_version 的同一常量对象"
    assert guard.GRAPE_CLI_MIN_VERSION is GRAPE_CLI_MIN_VERSION, \
        "worker 侧版本核对应复用 src.cli_version 的同一常量对象（含同一比较函数）"
    assert guard.version_below is version_below, "版本比较函数须复用，不得二次实现"

    assert wp.GRAPE_CLI_MIN_VERSION == GRAPE_CLI_MIN_VERSION, \
        "打包侧部署门常量与单一事实源同值（arch11 脚本不携带字面量为正当形态）"


def test_cli_version_module_is_packaged_for_worker():
    from src.kernel import worker_package as wp

    assert any(m in ("src/kernel/", "src/cli_version.py") for m in wp.MANIFEST), \
        "src/kernel/（含 cli_version.py）必须随 worker 包（否则启动核对 ModuleNotFoundError）"


def test_hint_when_cli_lacks_issue_id_interception():
    hint = guard.issue_id_intercept_hint("grape 0.3.3", floor=(0, 3, 4))
    assert hint, "低于门禁必须给出升级提示"
    assert "0.3.3" in hint and "0.3.4" in hint, hint
    assert "issues detail" in hint and "issue_id" in hint
    assert "#1634" in hint


def test_no_hint_when_cli_is_new_enough():
    assert guard.issue_id_intercept_hint("0.3.4", floor=(0, 3, 4)) is None
    assert guard.issue_id_intercept_hint("0.4.0", floor=(0, 3, 4)) is None


def test_no_hint_when_version_unknown():
    assert guard.issue_id_intercept_hint("", floor=(0, 3, 4)) is None
    assert guard.issue_id_intercept_hint("unknown", floor=(0, 3, 4)) is None


def test_check_reports_and_logs_hint_without_raising(monkeypatch):
    monkeypatch.setenv("GRAPE_CLI_ISSUE_ID_INTERCEPT_VERSION", "0.3.4")
    lines = []
    out = guard.check(log=lines.append, version="0.3.3")
    assert out["status"] == "stale"
    assert any("issues detail" in ln for ln in lines), lines

    lines2 = []
    ok = guard.check(log=lines2.append, version="0.3.4")
    assert ok["status"] == "ok"
    assert lines2 == []


def test_check_stays_quiet_while_intercept_release_unpublished(monkeypatch):
    monkeypatch.delenv("GRAPE_CLI_ISSUE_ID_INTERCEPT_VERSION", raising=False)
    monkeypatch.setattr(guard, "intercept_floor", lambda: None)

    lines = []
    out = guard.check(log=lines.append, version="0.3.3")
    assert out["status"] == "ok", out
    assert lines == [], "门禁未发布时不得输出升级告警"


def test_check_never_raises_when_probe_fails():
    def _boom(*a, **k):
        raise OSError("no grape binary")

    out = guard.check(probe=_boom)
    assert out["status"] == "unknown"


def test_worker_startup_runs_check_off_the_critical_path(monkeypatch):
    from src.domains.runtime.engine import agent as ra

    calls = []
    monkeypatch.setattr(guard, "check", lambda **k: calls.append(k) or {"status": "ok", "version": "0.3.3"})

    t = ra._start_cli_version_check(log_sink=lambda m: None)
    assert t is not None and t.daemon is True, "版本核对须为 daemon 线程（不阻塞/不持住退出）"
    t.join(timeout=5)
    assert calls, "后台线程必须实际触发版本核对"
