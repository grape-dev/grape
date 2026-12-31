import inspect
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.agents.sandbox.isolation import resource as res


def _limiter(tmp_path=None, **kwargs):
    root = str(tmp_path / "cgroup") if tmp_path is not None else "/sys/fs/cgroup"
    kwargs.setdefault("strict", False)
    return res.CgroupLimiter("codex", cgroup_root=root, **kwargs)


@pytest.mark.parametrize("path", [
    "/sys/fs/cgroup/grape-sandbox-codex-abcd1234/../evil",
    "/sys/fs/cgroup/grape-sandbox-codex-abcd1234/../../etc/passwd",
    "/sys/fs/cgroup/grape-sandbox-codex-abcd1234/evil",
    "/sys/fs/cgroup/other/grape-sandbox-codex-abcd1234/memory.max",
    "/sys/fs/cgroup/grape-sandbox-codex-abcd1234/sub/memory.max",
    "/etc/passwd",
    "relative/path/memory.max",
])
def test_write_rejects_illegal_paths(monkeypatch, path):
    limiter = _limiter()
    calls = []
    monkeypatch.setattr(limiter, "_sudo", lambda *a, **k: calls.append((a, k)))
    with pytest.raises(ValueError):
        limiter._write(path, "1024")
    assert calls == []


@pytest.mark.parametrize("fname,value", [
    ("memory.max", "1024; rm -rf /"),
    ("memory.max", "1G"),
    ("memory.high", "-1"),
    ("cpu.max", "10000 100000 1"),
    ("cpu.max", "10000 0"),
    ("cpu.max", "$(id)"),
    ("pids.max", "abc"),
    ("cgroup.procs", "12;id"),
    ("tasks", "-3"),
    ("cpu.cfs_period_us", "0"),
    ("cpu.cfs_quota_us", "-2"),
])
def test_write_rejects_unexpected_values(monkeypatch, fname, value):
    limiter = _limiter()
    calls = []
    monkeypatch.setattr(limiter, "_sudo", lambda *a, **k: calls.append((a, k)))
    if fname in ("cpu.cfs_period_us", "cpu.cfs_quota_us"):
        path = f"/sys/fs/cgroup/cpu/grape-sandbox-codex-abcd1234/{fname}"
    elif fname in ("cgroup.procs", "tasks"):
        path = f"/sys/fs/cgroup/grape-sandbox-codex-abcd1234/{fname}"
    else:
        path = f"/sys/fs/cgroup/grape-sandbox-codex-abcd1234/{fname}"
    with pytest.raises(ValueError):
        limiter._write(path, value)
    assert calls == []


def test_write_uses_fixed_tee_without_shell(monkeypatch):
    limiter = _limiter()
    calls = []

    def fake_sudo(*args, input_data=None):
        calls.append((args, input_data))

    monkeypatch.setattr(limiter, "_sudo", fake_sudo)
    path = "/sys/fs/cgroup/grape-sandbox-codex-abcd1234/memory.max"
    limiter._write(path, "1073741824")
    assert calls == [(("tee", "--", path), "1073741824\n")]
    src = inspect.getsource(res.CgroupLimiter._write)
    assert '"sh"' not in src and "'-c'" not in src


def test_disable_shell_call_removed_from_source():
    src = inspect.getsource(res)
    assert '_sudo("sh"' not in src
    assert "_sudo('sh'" not in src


def test_sudo_rejects_shell_invocation():
    limiter = _limiter()
    with pytest.raises(ValueError):
        limiter._sudo("sh", "-c", "echo hi")
    with pytest.raises(ValueError):
        limiter._sudo("bash", "-c", "echo hi")


def test_strict_prepare_fails_closed_without_sudo(monkeypatch):
    limiter = _limiter(strict=True)
    limiter._has_sudo = False
    with pytest.raises(RuntimeError):
        limiter.prepare()


def test_non_strict_prepare_degrades_without_sudo():
    limiter = _limiter(strict=False)
    limiter._has_sudo = False
    limiter.prepare()
    assert limiter._created is False


def _install_fake_sudo(limiter, calls):
    def fake_sudo(*args, input_data=None):
        calls.append((args, input_data))
        op = args[0]
        if op == "mkdir":
            target = args[-1]
            os.makedirs(target, exist_ok=True)
            open(os.path.join(target, "cgroup.procs"), "w").close()
            open(os.path.join(target, "tasks"), "w").close()
        elif op == "tee":
            target = args[-1]
            with open(target, "w") as fh:
                fh.write(input_data or "")
        elif op == "chown":
            pass
        elif op == "rmdir":
            try:
                os.rmdir(args[-1])
            except OSError:
                pass
    limiter._sudo = fake_sudo


def test_prepare_v2_writes_limits_and_delegates_attach_permissions(tmp_path):
    limiter = _limiter(tmp_path, strict=True, worker_uid=1000, worker_gid=1001)
    limiter._has_sudo = True
    limiter._cgroup_version = 2
    calls = []
    _install_fake_sudo(limiter, calls)
    limiter.prepare()
    base = os.path.join(limiter._cgroup_root, limiter._name)
    assert limiter._created is True
    assert open(os.path.join(base, "memory.max")).read().strip() == str(1024 * 1024 * 1024)
    assert open(os.path.join(base, "cpu.max")).read().strip() == "100000 100000"
    assert open(os.path.join(base, "pids.max")).read().strip() == "128"
    chown_calls = [a for a, _ in calls if a[0] == "chown"]
    assert ("chown", "1000:1001", os.path.join(base, "cgroup.procs")) in chown_calls
    assert ("chown", "1000:1001", os.path.join(base, "tasks")) in chown_calls
    assert all("sh" not in a and "-c" not in a for a, _ in calls)


def test_prepare_v1_writes_limits_and_delegates_tasks_permissions(tmp_path):
    limiter = _limiter(tmp_path, strict=True, worker_uid=1000, worker_gid=1001)
    limiter._has_sudo = True
    limiter._cgroup_version = 1
    calls = []
    _install_fake_sudo(limiter, calls)
    limiter.prepare()
    assert limiter._created is True
    mem = os.path.join(limiter._cgroup_root, "memory", limiter._name)
    cpu = os.path.join(limiter._cgroup_root, "cpu", limiter._name)
    pids = os.path.join(limiter._cgroup_root, "pids", limiter._name)
    assert open(os.path.join(mem, "memory.limit_in_bytes")).read().strip() == str(1024 * 1024 * 1024)
    assert open(os.path.join(cpu, "cpu.cfs_quota_us")).read().strip() == "100000"
    assert open(os.path.join(cpu, "cpu.cfs_period_us")).read().strip() == "100000"
    assert open(os.path.join(pids, "pids.max")).read().strip() == "128"
    chown_calls = [a for a, _ in calls if a[0] == "chown"]
    assert ("chown", "1000:1001", os.path.join(mem, "tasks")) in chown_calls
    assert ("chown", "1000:1001", os.path.join(cpu, "tasks")) in chown_calls
    assert ("chown", "1000:1001", os.path.join(pids, "tasks")) in chown_calls
    cmd = limiter.wrap_self_attach(["sh", "-c", "echo $$"])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    child_pid = int(proc.stdout.strip())
    assert open(os.path.join(mem, "tasks")).read().strip() == str(child_pid)
    assert open(os.path.join(cpu, "tasks")).read().strip() == str(child_pid)
    assert open(os.path.join(pids, "tasks")).read().strip() == str(child_pid)


def test_wrap_self_attach_removes_silent_redirect_and_fails_closed_in_strict(tmp_path):
    limiter = _limiter(tmp_path, strict=True)
    limiter._created = True
    limiter._cgroup_version = 2
    attach = os.path.join(limiter._cgroup_root, limiter._name, "cgroup.procs")
    os.makedirs(os.path.dirname(attach), exist_ok=True)
    open(attach, "w").close()
    cmd = limiter.wrap_self_attach(["true"])
    script = cmd[2]
    assert f"echo $$ > {attach} ||" in script
    assert f"echo $$ > {attach} 2>/dev/null" not in script
    assert "exit 1" in script


def test_wrap_self_attach_non_strict_warns_without_exit(tmp_path):
    limiter = _limiter(tmp_path, strict=False)
    limiter._created = True
    limiter._cgroup_version = 2
    attach = os.path.join(limiter._cgroup_root, limiter._name, "cgroup.procs")
    os.makedirs(os.path.dirname(attach), exist_ok=True)
    open(attach, "w").close()
    script = limiter.wrap_self_attach(["true"])[2]
    assert "self-attach failed" in script
    assert "exit 1" not in script


def test_wrap_self_attach_v2_child_pid_lands_in_cgroup_procs(tmp_path):
    limiter = _limiter(tmp_path, strict=True)
    limiter._created = True
    limiter._cgroup_version = 2
    attach = os.path.join(limiter._cgroup_root, limiter._name, "cgroup.procs")
    os.makedirs(os.path.dirname(attach), exist_ok=True)
    open(attach, "w").close()
    cmd = limiter.wrap_self_attach(["sh", "-c", "echo $$"])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    child_pid = int(proc.stdout.strip())
    assert open(attach).read().strip() == str(child_pid)


def test_wrap_self_attach_v1_child_pid_lands_in_tasks(tmp_path):
    limiter = _limiter(tmp_path, strict=True)
    limiter._created = True
    limiter._cgroup_version = 1
    attaches = [os.path.join(limiter._cgroup_root, sub, limiter._name, "tasks")
                for sub in ("memory", "cpu", "pids")]
    for attach in attaches:
        os.makedirs(os.path.dirname(attach), exist_ok=True)
        open(attach, "w").close()
    cmd = limiter.wrap_self_attach(["sh", "-c", "echo $$"])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    child_pid = int(proc.stdout.strip())
    assert [open(attach).read().strip() for attach in attaches] == [str(child_pid)] * 3


def test_wrap_self_attach_v1_strict_exits_nonzero_when_one_target_unwritable(tmp_path):
    limiter = _limiter(tmp_path, strict=True)
    limiter._created = True
    limiter._cgroup_version = 1
    attaches = [os.path.join(limiter._cgroup_root, sub, limiter._name, "tasks")
                for sub in ("memory", "cpu")]
    for attach in attaches:
        os.makedirs(os.path.dirname(attach), exist_ok=True)
        open(attach, "w").close()
    bad = os.path.join(limiter._cgroup_root, "pids", limiter._name, "tasks")
    os.makedirs(bad)
    cmd = limiter.wrap_self_attach(["sh", "-c", "echo $$"])
    proc = subprocess.run(cmd, capture_output=True, text=True)
    assert proc.returncode != 0
    assert "cgroup: self-attach failed" in proc.stderr


def test_wrap_self_attach_v1_missing_subsystem_fails_closed_in_strict(tmp_path):
    limiter = _limiter(tmp_path, strict=True)
    limiter._created = True
    limiter._cgroup_version = 1
    for sub in ("memory", "cpu"):
        d = os.path.join(limiter._cgroup_root, sub, limiter._name)
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, "tasks"), "w").close()
    with pytest.raises(RuntimeError):
        limiter.wrap_self_attach(["true"])


def test_wrap_self_attach_missing_path_fails_closed_in_strict(tmp_path):
    limiter = _limiter(tmp_path, strict=True)
    limiter._created = True
    limiter._cgroup_version = 2
    with pytest.raises(RuntimeError):
        limiter.wrap_self_attach(["true"])
