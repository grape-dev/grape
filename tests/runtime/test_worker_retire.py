"""[pull worker 自退役 12-07] 凭据被删的 worker 必须停止，而不是靠 Restart=always
无限重试把控制台的按地址鉴权预算刷爆（#4347）。

红证见各用例 docstring：删掉 pull_worker 里的 retire_unit 调用、或把
`systemctl disable --now` 改成只 disable，对应用例即失败。
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..")))

from src.domains.runtime.engine import pull_worker, worker_retire


# ===== 单元名解析 =====


def test_unit_from_cgroup(tmp_path):
    """/proc/self/cgroup 里 systemd 写的是 .../<unit>.service；取最后一个。"""
    p = tmp_path / "cgroup"
    p.write_text("0::/system.slice/grape-pull-worker-35372428.service\n", encoding="utf-8")
    assert worker_retire._unit_from_cgroup(str(p)) == \
        "grape-pull-worker-35372428.service"


def test_unit_from_cgroup_missing(tmp_path):
    assert worker_retire._unit_from_cgroup(str(tmp_path / "nope")) == ""


def test_unit_falls_back_to_credential_uid(monkeypatch, tmp_path):
    """手工跑（无 systemd cgroup）时用 credential_uid[:8] 拼——与 install-pull.sh
    写 unit 时的 instance key 同一个口径。"""
    monkeypatch.setattr(worker_retire, "_unit_from_cgroup", lambda path="/proc/self/cgroup": "")
    monkeypatch.delenv("CLOUD_WORKER_CREDENTIAL_UID", raising=False)
    monkeypatch.setenv("PULL_WORKER_CREDENTIAL_UID", "35372428-53c0-452a-bd0a-358f81305a4d")
    assert worker_retire.resolve_unit_name() == "grape-pull-worker-35372428"


# ===== retire 动作 =====


def test_retire_disables_and_stops_own_unit(monkeypatch):
    """必须是 `disable --now`（先 disable 再 stop）：只 disable 挡不住 Restart=always，
    只 stop 会在下次开机复活。"""
    calls = []
    monkeypatch.setattr(worker_retire, "resolve_unit_name",
                        lambda: "grape-pull-worker-35372428")
    monkeypatch.setattr(worker_retire.shutil, "which", lambda _n: "/usr/bin/systemctl")

    class _Proc:
        returncode = 0

    monkeypatch.setattr(worker_retire.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or _Proc())
    assert worker_retire.retire_unit("test") is True
    assert calls == [["systemctl", "disable", "--now", "grape-pull-worker-35372428"]]


def test_retire_nonzero_exit_reports_not_retired(monkeypatch):
    """CS3-06：systemctl 非零退出（无异常）不得谎报退役成功——Restart=always 会把
    worker 拉回来继续喂 401 失败预算，直到整源被 ban。红证：把 returncode 判定
    改回无条件 return True 本用例即红。"""
    monkeypatch.setattr(worker_retire, "resolve_unit_name",
                        lambda: "grape-pull-worker-35372428")
    monkeypatch.setattr(worker_retire.shutil, "which", lambda _n: "/usr/bin/systemctl")

    class _Proc:
        returncode = 1

    monkeypatch.setattr(worker_retire.subprocess, "run", lambda cmd, **kw: _Proc())
    assert worker_retire.retire_unit("test") is False


def test_retire_zero_exit_still_succeeds(monkeypatch):
    """rc=0 时维持 True（避免上一用例把成功路径一并改红）。"""
    monkeypatch.setattr(worker_retire, "resolve_unit_name",
                        lambda: "grape-pull-worker-35372428")
    monkeypatch.setattr(worker_retire.shutil, "which", lambda _n: "/usr/bin/systemctl")

    class _Proc:
        returncode = 0

    monkeypatch.setattr(worker_retire.subprocess, "run", lambda cmd, **kw: _Proc())
    assert worker_retire.retire_unit("test") is True


def test_retire_without_systemctl_is_reported_not_crashing(monkeypatch):
    monkeypatch.setattr(worker_retire, "resolve_unit_name",
                        lambda: "grape-pull-worker-x")
    monkeypatch.setattr(worker_retire.shutil, "which", lambda _n: None)
    assert worker_retire.retire_unit("test") is False


def test_retire_without_unit_name_is_reported(monkeypatch):
    monkeypatch.setattr(worker_retire, "resolve_unit_name", lambda: "")
    assert worker_retire.retire_unit("test") is False


# ===== 接线：两条自杀路径都要退役 =====


def test_both_suicide_paths_call_retire():
    """heartbeat 循环（os._exit）与 claim 循环（return 1）都必须先退役，
    少一处就留着一条永远重试的 zombie 链路。"""
    src = open(pull_worker.__file__, encoding="utf-8").read()
    assert "worker_retire import retire_unit" in src, "retire_unit not wired in"
    assert src.count("retire_unit(") == 2, (
        "expected one retire_unit() call in the heartbeat loop and one in the claim loop, "
        f"got {src.count('retire_unit(')} (a path that exits without retiring leaves a "
        "worker that retries until the controller bans the whole address)")


def test_claim_loop_retires_on_revoked_streak(monkeypatch):
    """行为级：第 5 轮 401 时调用 retire_unit 并返回 1（不再继续轮询）。"""
    retired = []

    class _Revoked(Exception):
        pass

    _Revoked.__name__ = "CredentialRevokedError"

    class _C:
        base = "https://ctrl.test"
        token = "rta_machine_x"

        async def install_pending(self, resources=None):
            raise _Revoked("401")

    async def _run():
        task = asyncio.ensure_future(pull_worker._claim_loop(_C()))
        return await asyncio.wait_for(task, timeout=10)

    monkeypatch.setattr(pull_worker, "retire_unit", lambda reason: retired.append(reason) or True)
    monkeypatch.setattr(pull_worker, "POLL_INTERVAL", 0.01, raising=False)
    rc = asyncio.run(_run())
    assert rc == 1
    assert retired and "revoked" in retired[0]

def test_claim_loop_resets_revoked_streak_after_success(monkeypatch):
    """[撤销计数复位 12-08] 成功一轮后 revoked_streak 必须复位，与心跳环同口径：
    「连续 401 x5」才退役；非连续撤销（4 次撤销 + 1 次成功 + 4 次撤销）不得触发
    retire_unit，否则整个进程生命周期内的零散 401 会累积误退役。"""
    retired = []
    calls = {"n": 0}

    class _Revoked(Exception):
        pass

    _Revoked.__name__ = "CredentialRevokedError"

    class _C:
        base = "https://ctrl.test"
        token = "rta_machine_x"

        async def install_pending(self, resources=None):
            calls["n"] += 1
            n = calls["n"]
            if n == 5:
                return {"task": None}  # 成功一轮（idle poll）→ 计数应复位
            if n <= 4 or 6 <= n <= 9:
                raise _Revoked("401")
            raise RuntimeError("transient")  # 兜底：不退役，仅按 backoff 重试

    async def _run():
        task = asyncio.ensure_future(pull_worker._claim_loop(_C()))
        # R2 收口（原子回归 F2）：超时取消后断言 task 唯一结局是 CancelledError
        # ——claim loop 若因未捕获异常崩溃（或 revoke streak 误满触发 return），
        # await task 抛的不是取消，本用例即红，retired/calls 断言恢复有效看护。
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(task, timeout=1.0)
        with pytest.raises(asyncio.CancelledError):
            await task

    monkeypatch.setattr(pull_worker, "retire_unit",
                        lambda reason: retired.append(reason) or True)
    monkeypatch.setattr(pull_worker, "POLL_INTERVAL", 0.01, raising=False)
    asyncio.run(_run())
    assert calls["n"] >= 9, "loop should keep polling past the non-consecutive revokes"
    assert retired == [], (
        "revoked_streak not reset after a successful round: 4+1+4 non-consecutive "
        "revokes wrongly retired the worker")


# ===== cloud worker：同一套退役，凭据吊销后不再开机自启 =====
#
# 红证：把 cloud_worker 里的退役调用删掉，test_cloud_worker_* 对应用例即红——
# 那是 .154 上两具 enabled+failed 僵尸 unit 的形态（只 exit 不 disable，
# 主控重启后又拉起一轮失败）。


def test_unit_prefix_follows_cloud_env(monkeypatch):
    """cloud worker 的 unit 是 sandbox-worker-<uid8>（install-worker.sh 的实例键），
    env 键也与其他键同前缀——不能只认 pull 那一套。"""
    monkeypatch.setattr(worker_retire, "_unit_from_cgroup",
                        lambda path="/proc/self/cgroup": "")
    monkeypatch.delenv("PULL_WORKER_CREDENTIAL_UID", raising=False)
    monkeypatch.setenv("CLOUD_WORKER_CREDENTIAL_UID", "3562a8c1-4bd5-4f60-9b4f-1cd1e2f3a4b5")
    assert worker_retire.resolve_unit_name() == "sandbox-worker-3562a8c1"


def test_cloud_worker_suicide_paths_retire():
    """whoami 与 template-refresh 两条吊销路径都要先落终态、再退役、再退出。"""
    from src.domains.runtime.engine import cloud_worker
    src = open(cloud_worker.__file__, encoding="utf-8").read()
    assert "_retire_revoked_credential(" in src, "cloud worker does not import the retire path"
    assert src.count("credential revoked") >= 2
    # 每个 401 自杀点都必须在其 sys.exit 之前落终态 + 退役（同口径出口共用 helper）
    for marker in ("whoami 401/403 x5", "refresh 401 x5"):
        i = src.find(marker)
        assert i > 0, f"suicide marker {marker!r} disappeared"
        window = src[i:i + 1200]
        assert "_note_credential_invalid(" in window, (
            f"{marker}: exits without persisting the terminal state -- a restart replays "
            "the same 401 instead of exiting at the startup gate")
        assert "_retire_revoked_credential(" in window, (
            f"{marker}: exits without retiring -- the unit keeps its boot-time wants link, "
            "so a controller reboot relaunches a revoked credential (zombie unit)")


def test_cloud_run_loop_retires_when_revocation_escapes(monkeypatch, tmp_path):
    """claim / 心跳 / 执行期的 401 从 run_loop 穿出时必须先退役再抛出。

    红证：去掉 _cloud_run_loop 的 except CredentialRevokedError，retired 断言即红
    ——这正是一条只退出不 disable 的链路，Restart=on-failure 会把它反复拉起来。
    终态落盘也是该出口的一部分：路径必须落 tmp_path，否则会写宿主家目录 ~/.grape。
    """
    from src.domains.runtime.engine import agent, cloud_worker
    from src.domains.runtime.engine.client import CredentialRevokedError

    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("GRAPE_CONFIG_DIR", str(tmp_path / "grape-home"))

    retired = []

    async def _escaped(*_a, **_kw):
        raise CredentialRevokedError("/runtimes/x/tasks/claim")

    monkeypatch.setattr(agent, "_run_loop", _escaped)
    monkeypatch.setattr(worker_retire, "retire_unit",
                        lambda reason: retired.append(reason) or True)

    with pytest.raises(CredentialRevokedError):
        asyncio.run(cloud_worker._cloud_run_loop(
            object(), ["rid-1"],
            {"poll_interval": 1, "heartbeat_interval": 1, "max_concurrent": 1},
            {"rid-1": "s-engine"}, [], "dev-host"))
    assert retired and "revoked" in retired[0]


def test_cloud_worker_startup_revocation_retires():
    """启动期 401（get_templates / register）同口径退役。

    重启后第一个请求就是 get_templates：那里只 return 4 的话，进程退出但 unit
    仍 enabled，等于把僵尸链路从注册路径又开了一条。
    """
    from src.domains.runtime.engine import cloud_worker

    src = open(cloud_worker.__file__, encoding="utf-8").read()
    for marker in ("templates = await client.get_templates()",
                   "ids, probe_url = await client.register("):
        i = src.rfind(marker)
        assert i > 0, f"startup call {marker!r} disappeared"
        window = src[i:i + 800]
        assert "except CredentialRevokedError" in window, (
            f"{marker}: a revoked credential is swallowed as a generic failure, "
            "so the unit is never retired")
        assert "_retire_revoked_credential(" in window, (
            f"{marker}: branch does not retire before exiting")
