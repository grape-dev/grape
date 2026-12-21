"""Issue #6677：运行时 401/403 回流接线（真实使用现场 → 凭据健康）。

领域侧映射（状态词表、429/5xx 不降级、同凭据多仓恢复）由
`tests/mgmt/test_issue_6677_credential_health.py` 覆盖；本文件守的是接线本身：
git push 与基线 fetch 的真实鉴权结论必须经 `_reflow_credential_use/success`
落到 `user_credentials.health` 与 `managed_repos` 的托管状态。去掉任一处的回流
调用，这里的断言即失败——领域用例仍会全绿，线上「401 后列表不出现
credential_expired」则静默复发。

`_cloud_execute_task` 依赖面过重无法整函数驱动（仓内先例 test_issue_6100 /
test_pr2367 均为源码锚点守卫），其回流接线以源码契约覆盖。
"""
import inspect
import os
import subprocess
import sys

import pytest

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock  # noqa: E402

RK_PUSH = "gitcode:r6677/pushflow"
RK_BASE = "gitcode:r6677/baselineflow"
_KEYS = (RK_PUSH, RK_BASE)
_UID = "u-6677-runtime"


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


@pytest.fixture(autouse=True)
def _clean():
    def _wipe():
        with db_lock:
            c = db.cursor()
            _ph = ",".join("?" * len(_KEYS))
            for sql in (
                f"DELETE FROM managed_repos WHERE repo_key IN ({_ph})",
                f"DELETE FROM grape_t_repo_credentials WHERE repo_key IN ({_ph})",
                "DELETE FROM user_credentials WHERE user_id=?",
            ):
                try:
                    if "user_credentials" in sql:
                        c.execute(sql, (_UID,))
                    else:
                        c.execute(sql, _KEYS)
                except Exception:
                    pass
            db.commit()

    _wipe()
    yield
    _wipe()


def _insert(repo_key, host_user_id=""):
    owner, name = repo_key.split(":", 1)[1].split("/", 1)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, host_user_id, webhook_secret) VALUES (?,?,?,?,?,?,?)",
            (repo_key, owner, name, f"{owner}/{name}", 1, host_user_id, "wh"))
        db.commit()


def _seed_host_pat():
    from src.domains.mgmt.user.db import set_credential
    assert set_credential(_UID, "gitcode", {"token": "pat-6677"}, kind="pat")


def _credential_health():
    from src.domains.mgmt.public import get_credential_health_any
    row = get_credential_health_any(_UID, "gitcode", "pat")
    return str((row or [""])[0] or "")


def _host_status(repo_key):
    from src.domains.mgmt.user.db import get_host_status
    return get_host_status(repo_key)


def _result(rc, stderr="", stdout=""):
    return subprocess.CompletedProcess(["git"], rc, stdout, stderr)


class TestPushRefspecsReflow:
    """git push 的真实鉴权结论回流（`_push_refspecs` → `_reflow_credential_use`）。"""

    def _push(self, fake):
        from src.domains.runtime.engine.repogit import _push_refspecs
        return _push_refspecs(RK_PUSH, "/tmp/wt6677", ["HEAD:refs/heads/feat/x"],
                              "tk-6677", False, False, run_git=fake)

    def test_401_marks_expired_and_projects(self):
        _insert(RK_PUSH, host_user_id=_UID)
        _seed_host_pat()
        r = self._push(lambda *a, **k: _result(
            128, "fatal: Authentication failed for 'https://gitcode.com/r6677/pushflow'"))
        assert r is not None and r.returncode == 128
        assert _credential_health() == "expired"
        assert _host_status(RK_PUSH) == "credential_expired"

    def test_403_marks_denied_and_projects(self):
        _insert(RK_PUSH, host_user_id=_UID)
        _seed_host_pat()
        r = self._push(lambda *a, **k: _result(
            128, "fatal: unable to access 'https://gitcode.com/r6677/pushflow': "
                 "The requested URL returned error: 403"))
        assert r is not None and r.returncode == 128
        assert _credential_health() == "denied"
        assert _host_status(RK_PUSH) == "credential_denied"

    def test_success_clears_failure(self):
        """推送成功即自愈：失效状态清除，仓库托管状态回到无结论。"""
        _insert(RK_PUSH, host_user_id=_UID)
        _seed_host_pat()
        self._push(lambda *a, **k: _result(128, "fatal: Authentication failed"))
        assert _credential_health() == "expired"
        assert _host_status(RK_PUSH) == "credential_expired"

        r = self._push(lambda *a, **k: _result(0))
        assert r is not None and r.returncode == 0
        assert _credential_health() == "valid"
        assert _host_status(RK_PUSH) == ""

    def test_non_auth_failure_keeps_previous_state(self):
        """429/网络类失败不是凭据结论：不得把正常凭据翻成失效。"""
        _insert(RK_PUSH, host_user_id=_UID)
        _seed_host_pat()
        self._push(lambda *a, **k: _result(
            128, "fatal: unable to access 'https://gitcode.com/r6677/pushflow': "
                 "The requested URL returned error: 429"))
        assert _credential_health() in ("", "unknown")
        assert _host_status(RK_PUSH) == ""


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


@pytest.fixture
def git_src(tmp_path):
    src = tmp_path / "src6677"
    src.mkdir()
    _git(["init", "-b", "main"], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    return src


class TestRepoBaseFetchReflow:
    """基线 fetch 的真实鉴权结论回流（`ensure_repo_base._fail` / fetch 成功自愈）。"""

    @pytest.fixture(autouse=True)
    def _patch(self, git_src, tmp_path, monkeypatch):
        from src.domains.runtime.engine import repogit
        monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws6677"))
        monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
        for env in (repogit.GRAPE_GIT_CLONE_TIMEOUT_ENV,
                    repogit.GRAPE_GIT_LARGE_REPO_BYTES_ENV,
                    "RUNTIME_NO_PROGRESS_TIMEOUT", "GRAPE_TASK_TIMEOUT_CONFIG"):
            monkeypatch.delenv(env, raising=False)
        yield

    @staticmethod
    def _fail_fetch(monkeypatch, stderr):
        from src.domains.runtime.engine import repogit
        real_run = repogit._run_git

        def _run(args, **kw):
            if "fetch" in args:
                return _result(128, stderr)
            return real_run(args, **kw)

        monkeypatch.setattr(repogit, "_run_git", _run)

    def test_401_fetch_marks_expired(self, monkeypatch):
        from src.domains.runtime.engine import repogit
        _insert(RK_BASE, host_user_id=_UID)
        _seed_host_pat()
        self._fail_fetch(monkeypatch, "fatal: Authentication failed for "
                                      "'https://gitcode.com/r6677/baselineflow'")
        assert repogit.ensure_repo_base(RK_BASE) is None
        assert _credential_health() == "expired"
        assert _host_status(RK_BASE) == "credential_expired"

    def test_403_fetch_marks_denied(self, monkeypatch):
        from src.domains.runtime.engine import repogit
        _insert(RK_BASE, host_user_id=_UID)
        _seed_host_pat()
        self._fail_fetch(monkeypatch, "fatal: unable to access "
                                      "'https://gitcode.com/r6677/baselineflow': "
                                      "The requested URL returned error: 403")
        assert repogit.ensure_repo_base(RK_BASE) is None
        assert _credential_health() == "denied"
        assert _host_status(RK_BASE) == "credential_denied"

    def test_fetch_success_clears_failure(self):
        """fetch 成功 = 凭据已被上游接受 → 清除失效状态与仓库失效投影。"""
        from src.domains.mgmt.user.credential_health import record_repo_use_failure
        from src.domains.runtime.engine import repogit
        _insert(RK_BASE, host_user_id=_UID)
        _seed_host_pat()
        assert record_repo_use_failure(RK_BASE, 401)
        assert _credential_health() == "expired"

        assert repogit.ensure_repo_base(RK_BASE)
        assert _credential_health() == "valid"
        assert _host_status(RK_BASE) == ""


class TestCloudWorkerReflowWiring:
    """`_cloud_execute_task` 的派生失败回流契约（源码锚点，行为级需整套沙箱替身）。"""

    def test_clone_identity_failure_reflows_401_403(self):
        from src.domains.runtime.engine import cloud_worker as cw

        src = inspect.getsource(cw._cloud_execute_task)
        guard_at = src.index('if getattr(_ctx, "clone_identity_error", "")')
        reflow_at = src.index("record_repo_credential_failure_any(")
        assert guard_at < reflow_at, "回流必须发生在派生失败判定内"
        assert "from src.domains.mgmt.public import record_repo_credential_failure_any" in src
        assert "if _cu_status in (401, 403):" in src
        assert 'record_repo_credential_failure_any(getattr(_ctx, "repo_key", ""), _cu_status)' in src