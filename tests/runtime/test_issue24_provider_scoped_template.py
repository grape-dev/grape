"""Issue #24：模板解析按 provider 作用域 + 失效模板不再拖垮任务。

事故链路：DevBox 任务建箱后引擎被驱逐 → sandbox_resource 回池（runtime_id=0）→
Cube 次 provider 抢到任务 → 用它 runtime_info 里已被平台删除的模板建箱 →
`sandbox setup failed ... [reason=user_config]` → 整条任务 failed。

本文件锁定四段修复：
1. 模板解析按 provider 作用域，无同 provider 候选时不再跨 provider 兜底；
2. 注册表 + 绑定就绪判定（失效模板/停用绑定 → 不可调度）；
3. setup 失败归类 provider_template_unavailable → 收敛 provider 并回池换引擎；
4. 认领闸门：回池任务的次 provider 必须模板就绪；
5. DevBox clone 目标残留（无 .git 的非空目录）→ 清理后重试一次。
"""
from __future__ import annotations

import contextlib

import pytest

from src.domains.mgmt import public as mgmt_public
from src.domains.runtime import public as runtime_public
from src.domains.runtime.agents.sandbox import backends
from src.domains.runtime.agents.sandbox.backends.devbox import DevBoxSandbox
from src.domains.runtime.agents.sandbox.repository import SandboxRepository
from src.domains.runtime.engine import sandbox_setup_retry as ssr


class _Cursor:
    def __init__(self, template_row=None, binding_rows=None):
        self.template_row = template_row
        self.binding_rows = binding_rows or []
        self._result = None

    def execute(self, sql, params=None):
        if "FROM grape_t_sandbox_templates" in sql:
            self._result = self.template_row
        elif "FROM grape_t_engine_template_binding" in sql:
            self._result = self.binding_rows
        else:
            self._result = None
        return self

    def fetchone(self):
        if isinstance(self._result, list):
            return self._result[0] if self._result else None
        return self._result

    def fetchall(self):
        return list(self._result or []) if isinstance(self._result, list) else []


def _patch_cursor(monkeypatch, cursor):
    monkeypatch.setattr(mgmt_public.db_registry, "cursor",
                        lambda domain: contextlib.nullcontext(cursor))
    monkeypatch.setattr(mgmt_public.db_registry, "cursor_for",
                        lambda domain, write=False: contextlib.nullcontext(cursor))


# ── 1. 模板解析按 provider 作用域 ────────────────────────────────────────────

class _Adapter:
    priority = 10


def _repo(monkeypatch, candidates):
    class _DB:
        def cursor(self):
            return None

    monkeypatch.setattr(backends, "get_cloud_platforms", lambda: ["cubesandbox"])
    monkeypatch.setattr(backends, "get_adapter", lambda _p: _Adapter())
    monkeypatch.setattr(mgmt_public, "sandbox_template_candidates",
                        lambda _like: list(candidates))
    monkeypatch.setattr(mgmt_public, "sandbox_provider_platform",
                        lambda _pid: "cubesandbox")
    return SandboxRepository(session_factory=lambda: (_DB(), contextlib.nullcontext()))


def test_template_resolution_is_provider_scoped(monkeypatch):
    repo = _repo(monkeypatch, [
        ("tpl-devbox", "pid-devbox", '["hermes"]', "2026-01-01"),
        ("tpl-cube", "pid-cube", '["hermes"]', "2026-01-02"),
    ])
    assert repo.query_sandbox_template("hermes", 1, provider_id="pid-cube") == (
        "tpl-cube", "cubesandbox")


def test_template_resolution_never_crosses_provider(monkeypatch):
    """作用域内没有候选时必须返回空，不能拿别的 provider 的模板 id。"""
    repo = _repo(monkeypatch, [
        ("tpl-cube", "pid-cube", '["hermes"]', "2026-01-02"),
    ])
    assert repo.query_sandbox_template("hermes", 1, provider_id="pid-devbox") == ("", "")


# ── 2. 模板/绑定就绪判定 ────────────────────────────────────────────────────

_OK_ROW = ("row-1", 1, "ok", "")


def test_template_ready_requires_active_binding(monkeypatch):
    _patch_cursor(monkeypatch, _Cursor(_OK_ROW, [("row-1", "active")]))
    assert mgmt_public.sandbox_template_ready("pid-a", "hermes", "tpl-1") == (True, "ready")

    _patch_cursor(monkeypatch, _Cursor(_OK_ROW, [("row-1", "disabled")]))
    ready, why = mgmt_public.sandbox_template_ready("pid-a", "hermes", "tpl-1")
    assert ready is False and why == "binding_disabled"


def test_template_ready_rejects_disabled_missing_or_absent(monkeypatch):
    _patch_cursor(monkeypatch, _Cursor(("row-1", 0, "ok", ""), []))
    assert mgmt_public.sandbox_template_ready("pid-a", "hermes", "tpl-1")[0] is False

    _patch_cursor(monkeypatch, _Cursor(("row-1", 1, "not_found", ""), []))
    assert mgmt_public.sandbox_template_ready("pid-a", "hermes", "tpl-1")[0] is False

    _patch_cursor(monkeypatch, _Cursor(("row-1", 1, "ok", "2026-01-01"), []))
    assert mgmt_public.sandbox_template_ready("pid-a", "hermes", "tpl-1")[0] is False

    _patch_cursor(monkeypatch, _Cursor(None, []))
    ready, why = mgmt_public.sandbox_template_ready("pid-a", "hermes", "tpl-1")
    assert ready is False and why == "template_not_registered"


# ── 3. setup 失败归类与回池换引擎 ────────────────────────────────────────────

def test_template_not_found_is_provider_scope_not_user_config():
    cls = ssr.classify_setup_error(
        "sandbox setup failed: template tpl-9ab1503 not found: failed to get "
        "template param from store: template not found [reason=user_config]")
    assert cls["reason"] == ssr.REASON_PROVIDER_TEMPLATE
    assert cls["retryable"] is True


def test_credential_error_stays_user_config():
    cls = ssr.classify_setup_error("api_key invalid: 401 unauthorized")
    assert cls["reason"] == ssr.REASON_USER_CONFIG


def test_provider_template_failure_converges_and_requeues(monkeypatch):
    seen = {"converged": None, "requeued": None}

    monkeypatch.setattr(ssr, "_provider_template_context",
                        lambda _task: ("pid-bad", "hermes", "tpl-gone"))
    monkeypatch.setattr(mgmt_public, "sandbox_template_unavailable",
                        lambda pid, tid, err="": seen.__setitem__("converged", (pid, tid)) or 1)
    monkeypatch.setattr(ssr, "record_setup_failure", lambda *a, **k: {})
    monkeypatch.setattr(ssr, "_requeue_for_retry",
                        lambda tid, reason, attempt, gen=None: seen.__setitem__(
                            "requeued", (tid, reason, attempt)))

    task = {"status": "running", "runtime_id": 2319, "attempts": 0,
            "sandbox_provider": "cubesandbox"}
    out = ssr.handle_task_failure(
        "t-1", task,
        "sandbox setup failed: template tpl-gone not found [reason=provider_template_unavailable]")
    assert out == "requeued"
    assert seen["converged"] == ("pid-bad", "tpl-gone")
    assert seen["requeued"][1] == ssr.REASON_PROVIDER_TEMPLATE


# ── 4. 认领闸门：次 provider 模板未就绪不抢单 ───────────────────────────────

def test_claim_gate_skips_unready_secondary_provider(monkeypatch):
    from src.domains.runtime.engine import service

    monkeypatch.setattr(runtime_public, "engine_provider_template",
                        lambda _rid: ("pid-bad", "hermes", "tpl-gone"))
    monkeypatch.setattr(mgmt_public, "sandbox_template_ready",
                        lambda *_a, **_k: (False, "binding_disabled"))
    assert service._runtime_provider_template_ready(2319) is False

    monkeypatch.setattr(mgmt_public, "sandbox_template_ready",
                        lambda *_a, **_k: (True, "ready"))
    assert service._runtime_provider_template_ready(2319) is True

    # 认领闸门接线：快照判定为未就绪时，回池（runtime_id=0）候选必须被跳过；
    # 就绪后才放行。仅断言 helper 布尔不足以覆盖「不被 claim」的实际行为。
    _row = {"id": "task-24", "status": "queued", "runtime_id": 0,
            "pool_agent_type": "coding"}
    _snap = {"provider_template_ready": False, "tags": set(), "disk": None,
             "cloud": None, "active_issue": set(), "active_agent": set()}
    assert service._claim_row_skip_reason(_row, 2319, True, _snap) == \
        "provider_template_not_ready", "未 ready 的次 Provider 不得被 claim"
    _snap["provider_template_ready"] = True
    assert service._claim_row_skip_reason(_row, 2319, True, _snap) == ""


# ── 5. DevBox clone 残留目录重试 ────────────────────────────────────────────

class _Files:
    def write(self, path, content):
        return None


class _CloneProbe(DevBoxSandbox):
    def __init__(self):
        self.commands = []
        self.clone_calls = 0
        self._sandbox = type("_S", (), {"files": _Files()})()
        self._sandbox_id = "sid-probe"
        self._repo_url = "https://gitcode.com/o/r.git"
        self._bot_token = "tok"
        self._work_branch = ""
        self._clone_username = "bot"

    def _ensure_git_askpass(self):
        pass

    def run_cmd(self, cmd, timeout=60, envs=None):
        self.commands.append(cmd)
        if "test -d" in cmd:
            return (1, "")
        if "git clone" in cmd:
            self.clone_calls += 1
            if self.clone_calls == 1:
                return (128, "fatal: destination path '/home/devbox/repo' already "
                             "exists and is not an empty directory.")
            return (0, "")
        return (0, "")


def test_devbox_clone_cleans_stale_non_git_dir_and_retries():
    sb = _CloneProbe()
    sb._clone_repo_locked()
    assert sb.clone_calls == 2
    assert any(c.startswith("rm -rf /home/devbox/repo") for c in sb.commands)


def test_devbox_clone_does_not_delete_on_transport_error():
    """网络/鉴权类失败不得触发删目录（避免把用户工作区误删）。"""

    class _NetFail(_CloneProbe):
        def run_cmd(self, cmd, timeout=60, envs=None):
            self.commands.append(cmd)
            if "test -d" in cmd:
                return (1, "")
            if "git clone" in cmd:
                self.clone_calls += 1
                return (128, "fatal: could not resolve host: gitcode.com")
            return (0, "")

    sb = _NetFail()
    with pytest.raises(RuntimeError):
        sb._clone_repo_locked()
    assert sb.clone_calls == 1
    assert not any(c.startswith("rm -rf") for c in sb.commands)