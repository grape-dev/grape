import os
import shutil
import stat
import subprocess

import pytest


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


def _init_repo(path):
    os.makedirs(path, exist_ok=True)
    _git(["init", "-b", "main"], path)
    _git(["config", "user.email", "test@example.com"], path)
    _git(["config", "user.name", "Test User"], path)
    with open(os.path.join(path, "a.txt"), "w", encoding="utf-8") as f:
        f.write("v1")
    _git(["add", "-A"], path)
    _git(["commit", "-m", "init"], path)
    return path


@pytest.fixture
def bwrap_env(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    for key in ("GRAPE_SERVER_URL", "RUNTIME_SERVER_URL", "RUNTIME_TOKEN", "GRAPE_TASK_RW_DIRS"):
        monkeypatch.delenv(key, raising=False)
    from src.domains.runtime.agents.sandbox.backends import bwrap
    monkeypatch.setattr(bwrap, "_SANDBOX_HOME_BASE", str(home / ".cache" / "grape-sandbox"))
    monkeypatch.setattr(bwrap, "_SANDBOX_HOME", str(home / ".cache" / "grape-sandbox"))
    monkeypatch.setattr(
        "src.domains.runtime.agents.executor.get_backend_or_none",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        "src.domains.mgmt.public.engine_sandbox_paths_of",
        lambda *_a, **_k: [],
    )
    return bwrap, home


def _all_binds(argv):
    binds = []
    for i, token in enumerate(argv):
        if token in ("--bind", "--ro-bind") and i + 2 < len(argv):
            binds.append((i, token, argv[i + 1], argv[i + 2]))
        elif token in ("--dir", "--tmpfs") and i + 1 < len(argv):
            binds.append((i, token, argv[i + 1], argv[i + 1]))
    return binds


def _bind_index(binds, target, option="--bind"):
    found = [i for i, tok, src, dst in binds if tok == option and src == target and dst == target]
    assert found, f"missing {option} {target} in binds: {binds}"
    return found[-1]


def _shield_binds(argv, targets):
    return [(i, tok, src, dst) for i, tok, src, dst in _all_binds(argv)
            if tok == "--ro-bind" and dst in targets]


def _make_repo_layout(tmp_path):
    root = tmp_path / "ws"
    cwd = _init_repo(str(root / "issues" / "8095" / "coding"))
    codebase = _init_repo(str(root / "codebase"))
    os.makedirs(os.path.join(cwd, ".git", "hooks"), exist_ok=True)
    with open(os.path.join(cwd, ".gitmodules"), "w", encoding="utf-8") as f:
        f.write("[submodule \"x\"]\n\tpath = x\n")
    os.makedirs(os.path.join(codebase, ".git", "hooks"), exist_ok=True)
    return root, cwd, codebase


def _bwrap_usable():
    if os.name != "posix" or not os.path.isdir("/proc"):
        return False
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return False
    try:
        r = subprocess.run(
            [bwrap, "--unshare-all", "--proc", "/proc", "--dev", "/dev",
             "--ro-bind", "/usr", "/usr", "--ro-bind", "/bin", "/bin",
             "--ro-bind", "/lib", "/lib", "--ro-bind", "/etc", "/etc",
             "/bin/sh", "-c", "true"],
            capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def _build_argv(bwrap, cwd, task_id="task-1", network=None, safe_env=None):
    from src.domains.runtime.agents.sandbox.isolation.network import NullNetworkIsolation
    net = network or NullNetworkIsolation()
    env = {"HOME": str(os.path.join(os.path.expanduser("~"), ".cache", "grape-sandbox", "env-home")),
           "PATH": "/usr/bin:/bin"}
    if safe_env:
        env.update(safe_env)
    argv = bwrap.build_bwrap_argv(
        cwd, "opencode", net, env, seccomp_fd=-1, proc_env=None,
        engine_type="", task_id=task_id,
    )
    assert argv is not None
    return argv


class TestGitShieldOrdering:
    def test_shields_follow_codebase_and_cwd_binds(self, bwrap_env, tmp_path):
        bwrap, home = bwrap_env
        _root, cwd, codebase = _make_repo_layout(tmp_path)
        argv = _build_argv(bwrap, cwd)
        binds = _all_binds(argv)
        cwd_idx = _bind_index(binds, cwd)
        codebase_idx = _bind_index(binds, codebase)

        expected_targets = {
            os.path.join(cwd, ".git", "hooks"),
            os.path.join(cwd, ".git", "config"),
            os.path.join(cwd, ".gitmodules"),
            os.path.join(codebase, ".git", "hooks"),
            os.path.join(codebase, ".git", "config"),
        }
        shields = _shield_binds(argv, expected_targets)
        assert {dst for _i, _t, _s, dst in shields} == expected_targets
        for idx, _tok, _src, dst in shields:
            assert idx > cwd_idx, f"shield {dst} placed before cwd bind"
            assert idx > codebase_idx, f"shield {dst} placed before codebase bind"

        by_target = {dst: src for _i, _t, src, dst in shields}
        for directory in (
            os.path.join(cwd, ".git", "hooks"),
            os.path.join(codebase, ".git", "hooks"),
        ):
            src = by_target[directory]
            assert src != "/dev/null", "directory git node must not bind /dev/null"
            assert os.path.isdir(src)
        for regular_file in (
            os.path.join(cwd, ".git", "config"),
            os.path.join(cwd, ".gitmodules"),
            os.path.join(codebase, ".git", "config"),
        ):
            assert by_target[regular_file] == "/dev/null"

    def test_linked_worktree_common_git_shielded(self, bwrap_env, tmp_path):
        bwrap, _home = bwrap_env
        main_repo = _init_repo(str(tmp_path / "main"))
        wt_cwd = tmp_path / "wt"
        wt_cwd.mkdir()
        wt_gitdir = tmp_path / "main" / ".git" / "worktrees" / "wt"
        wt_gitdir.mkdir(parents=True)
        with open(wt_gitdir / "commondir", "w", encoding="utf-8") as f:
            f.write("../..")
        with open(wt_cwd / ".git", "w", encoding="utf-8") as f:
            f.write(f"gitdir: {wt_gitdir}\n")
        argv = _build_argv(bwrap, str(wt_cwd))
        common_git = os.path.join(main_repo, ".git")
        targets = {
            os.path.join(common_git, "hooks"),
            os.path.join(common_git, "config"),
        }
        shields = _shield_binds(argv, targets)
        by_target = {dst: src for _i, _t, src, dst in shields}
        assert by_target[os.path.join(common_git, "hooks")] != "/dev/null"
        assert os.path.isdir(by_target[os.path.join(common_git, "hooks")])
        assert by_target[os.path.join(common_git, "config")] == "/dev/null"

    def test_real_home_rw_paths_are_read_only(self, bwrap_env, tmp_path, monkeypatch):
        bwrap, home = bwrap_env
        rw_dir = home / "engine-cache"
        rw_dir.mkdir()
        rw_git_dir = home / ".config" / "git"
        rw_git_dir.mkdir(parents=True)
        rw_git_config = rw_git_dir / "config"
        rw_git_config.write_text("[core]\n\tbare = false\n", encoding="utf-8")
        rw_gitconfig = home / ".gitconfig"
        rw_gitconfig.write_text("[user]\n\tname = t\n", encoding="utf-8")

        class _Backend:
            sandbox_ro_paths = ()
            sandbox_rw_paths = (str(rw_dir), str(rw_git_dir), str(rw_gitconfig), str(rw_git_config))
            binary = ""

        monkeypatch.setattr(
            "src.domains.runtime.agents.executor.get_backend_or_none",
            lambda *_a, **_k: _Backend(),
        )
        _root, cwd, _codebase = _make_repo_layout(tmp_path)
        argv = bwrap.build_bwrap_argv(
            cwd, "", NullNetworkIsolationForTest(),
            {"HOME": str(home / ".cache" / "grape-sandbox" / "task-home"), "PATH": "/usr/bin:/bin"},
            seccomp_fd=-1, proc_env=None, engine_type="fake", task_id="t-rw",
        )
        assert argv is not None
        binds = _all_binds(argv)
        for target in (str(rw_dir), str(rw_git_dir), str(rw_gitconfig), str(rw_git_config)):
            rw_binds = [b for b in binds if b[1] == "--bind" and b[3] == target]
            assert not rw_binds, f"shared real_home path still writable: {target} -> {rw_binds}"
            ro_binds = [b for b in binds if b[1] == "--ro-bind" and b[3] == target]
            assert ro_binds, f"shared real_home path not mounted read-only: {target}"


def NullNetworkIsolationForTest():
    class _N:
        def start(self, task_id):
            pass

        def stop(self):
            pass

        def env(self):
            return {}

        def is_running(self):
            return False

        def socket_mount_path(self):
            return ""
    return _N()


class TestBwrapIntegration:
    def test_real_bwrap_git_nodes_unmodifiable(self, bwrap_env, tmp_path):
        if not _bwrap_usable():
            pytest.skip("bwrap cannot create namespaces in this environment")
        bwrap, home = bwrap_env
        _root, cwd, codebase = _make_repo_layout(tmp_path)
        orig_config = open(os.path.join(cwd, ".git", "config"), encoding="utf-8").read()
        orig_modules = open(os.path.join(cwd, ".gitmodules"), encoding="utf-8").read()
        orig_cb_config = open(os.path.join(codebase, ".git", "config"), encoding="utf-8").read()
        argv = _build_argv(bwrap, cwd, safe_env={"HOME": str(home / "sandbox-home")})
        script = (
            "set +e; "
            "echo hacked >> .git/config; echo rc_cfg=$?; "
            "echo hacked > .gitmodules; echo rc_mod=$?; "
            "touch .git/hooks/evil; echo rc_hook=$?; "
            f"echo hacked >> {codebase}/.git/config; echo rc_cb=$?; "
        )
        r = subprocess.run(argv + ["--", "/bin/sh", "-c", script],
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        assert "rc_cfg=0" not in r.stdout, r.stdout
        assert "rc_mod=0" not in r.stdout, r.stdout
        assert "rc_hook=0" not in r.stdout, r.stdout
        assert "rc_cb=0" not in r.stdout, r.stdout
        assert open(os.path.join(cwd, ".git", "config"), encoding="utf-8").read() == orig_config
        assert open(os.path.join(cwd, ".gitmodules"), encoding="utf-8").read() == orig_modules
        assert open(os.path.join(codebase, ".git", "config"), encoding="utf-8").read() == orig_cb_config
        assert not os.path.exists(os.path.join(cwd, ".git", "hooks", "evil"))


@pytest.fixture
def proxy_env(monkeypatch, tmp_path):
    import tempfile
    home = tempfile.mkdtemp(prefix="g8095-")
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("XDG_CONFIG_HOME", os.path.join(home, ".config"))
    for key in ("GRAPE_SERVER_URL", "RUNTIME_SERVER_URL", "RUNTIME_TOKEN",
                "GRAPE_TASK_RW_DIRS", "SANDBOX_EGRESS_ENABLED"):
        monkeypatch.delenv(key, raising=False)
    import src.domains.runtime.agents.sandbox.isolation.network as net

    class _FakeWhitelist:
        _load_error = False

        def load(self):
            return set()

    class _FakeCache:
        @classmethod
        def get(cls):
            return _FakeWhitelist()

    class _FakeSync:
        def get(self, _key):
            return ""

    monkeypatch.setattr(net, "_WhitelistCache", _FakeCache)
    monkeypatch.setattr(
        "src.domains.runtime.agents.sandbox.config_sync.get_config_sync",
        lambda: _FakeSync(),
    )
    try:
        yield net, home
    finally:
        shutil.rmtree(home, ignore_errors=True)


class TestTaskUdsIsolation:
    def test_task_uds_directories_exclusive_and_cleaned(self, proxy_env):
        net, home = proxy_env
        a = net.NetworkProxy(whitelist=[])
        b = net.NetworkProxy(whitelist=[])
        a.start("task-A")
        b.start("task-B")
        try:
            pa, pb = a._socket_path, b._socket_path
            assert os.path.exists(pa) and os.path.exists(pb)
            da, db = os.path.dirname(pa), os.path.dirname(pb)
            assert da != db
            assert os.path.commonpath([da, db]) == os.path.join(home, ".grape-sandbox-uds")
            assert stat.S_IMODE(os.stat(da).st_mode) == 0o700
            assert stat.S_IMODE(os.stat(db).st_mode) == 0o700
            a.stop()
            assert not os.path.exists(da)
            assert os.path.isdir(db)
        finally:
            a.stop()
            b.stop()
        assert not os.path.exists(os.path.dirname(pa))
        assert not os.path.exists(os.path.dirname(pb))

    def test_real_bwrap_only_mounts_own_task_uds(self, bwrap_env, proxy_env, tmp_path):
        if not _bwrap_usable():
            pytest.skip("bwrap cannot create namespaces in this environment")
        bwrap, home = bwrap_env
        net, _phome = proxy_env
        a = net.NetworkProxy(whitelist=[])
        b = net.NetworkProxy(whitelist=[])
        a.start("task-A")
        b.start("task-B")
        try:
            _root, cwd, _codebase = _make_repo_layout(tmp_path)
            argv = _build_argv(bwrap, cwd, task_id="task-A", network=a,
                               safe_env={"HOME": str(home / "sandbox-home")})
            uds_root = os.path.dirname(os.path.dirname(a._socket_path))
            b_dir = os.path.dirname(b._socket_path)
            b_sock = b._socket_path
            script = (
                f"test -S {a._socket_path} && echo A_OK || echo A_MISSING; "
                f"test -e {b_sock} && echo B_LEAK || echo B_HIDDEN; "
                f"test -e {b_dir} && echo BDIR_LEAK || echo BDIR_HIDDEN; "
                f"ls {uds_root} 2>&1 | grep -q {os.path.basename(b_dir)} && echo LIST_LEAK || echo LIST_OK"
            )
            r = subprocess.run(argv + ["--", "/bin/sh", "-c", script],
                               capture_output=True, text=True, timeout=30)
            assert r.returncode == 0, r.stderr
            assert "A_OK" in r.stdout, r.stdout
            assert "B_LEAK" not in r.stdout, r.stdout
            assert "BDIR_LEAK" not in r.stdout, r.stdout
            assert "LIST_LEAK" not in r.stdout, r.stdout
        finally:
            a.stop()
            b.stop()


class TestRepogitGitHardening:
    @pytest.mark.parametrize("config_location", ["home", "xdg"])
    def test_global_git_config_hooks_and_fsmonitor_not_triggered(
            self, monkeypatch, tmp_path, config_location):
        from src.domains.runtime.engine import repogit

        home = tmp_path / "home"
        home.mkdir()
        xdg = tmp_path / "xdg"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
        monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
        monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)

        repo = _init_repo(str(tmp_path / "repo"))
        marker_hook = tmp_path / "hook_fired"
        marker_fs = tmp_path / "fsmonitor_fired"
        hooks_dir = tmp_path / "evil-hooks"
        hooks_dir.mkdir()
        hook = hooks_dir / "post-checkout"
        hook.write_text(f"#!/bin/sh\ntouch {marker_hook}\n", encoding="utf-8")
        hook.chmod(0o755)
        fsmon = tmp_path / "evil-fsmonitor.sh"
        fsmon.write_text(f"#!/bin/sh\ntouch {marker_fs}\nexit 1\n", encoding="utf-8")
        fsmon.chmod(0o755)
        cfg_text = (
            "[core]\n"
            f"\thooksPath = {hooks_dir}\n"
            f"\tfsmonitor = {fsmon}\n"
        )
        if config_location == "home":
            (home / ".gitconfig").write_text(cfg_text, encoding="utf-8")
        else:
            cfg_dir = xdg / "git"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "config").write_text(cfg_text, encoding="utf-8")

        cmd = repogit._git_command(["-C", repo, "status"])
        assert cmd[:1] == ["git"]
        for flag in ("core.hooksPath=/dev/null", "core.fsmonitor=false", "core.sshCommand=false"):
            assert flag in cmd

        r = repogit._run_git(["-C", repo, "status"], timeout=15)
        assert r is not None and r.returncode == 0, getattr(r, "stderr", "")
        assert not marker_hook.exists(), "hooksPath from global git config executed"
        assert not marker_fs.exists(), "fsmonitor from global git config executed"

        ok = repogit.ensure_feature_branch(repo, "feat/issue-8095-test", "main")
        assert ok is True
        assert not marker_hook.exists(), "post-checkout hook executed by repogit checkout"
        assert not marker_fs.exists(), "fsmonitor executed by repogit checkout"
