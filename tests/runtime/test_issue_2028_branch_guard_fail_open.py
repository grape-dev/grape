"""Issue #2028：worker 包漏发 src/lock.py + pre-push 守卫 fail-open/版本升级回归。

背景：worker 包只下发 src/kernel/ 未下发顶层 src/lock.py，branch_guard 的
``from src import lock`` 在 worker 侧 ImportError；且钩子模板把 ``hook_main()``
置于 try/except 之外，守卫自身异常逃逸 → fail-open 退化 fail-closed，阻断所有 push。
"""
import importlib
import io
import os
import subprocess
import sys
import tarfile

import pytest

from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-2028"


def _clear_guard_state():
    from src.session_manager import db
    try:
        db.execute("DELETE FROM distributed_locks WHERE lock_key LIKE 'branch_guard:%'")
        db.execute("DELETE FROM branch_guard_state")
        db.commit()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _isolate_guard_state():
    _clear_guard_state()
    yield
    _clear_guard_state()


def _ref_line(branch=BRANCH, local="local-sha", remote="old-sha"):
    return f"refs/heads/{branch} {local} refs/heads/{branch} {remote}\n"


# ===================== 发布闭包 =====================

def test_worker_package_manifest_includes_lock():
    # #2010 kernel 布局后无顶层 src/lock.py；`from src import lock` 由
    # src/__init__.py 别名解析到 src.kernel.lock。保障改为：lock 的 canonical
    # 实现与别名入口都进 worker 包。
    from src.kernel.worker_package import MANIFEST, ROOT
    assert "src/__init__.py" in MANIFEST
    assert "src/kernel/" in MANIFEST
    assert os.path.isfile(os.path.join(ROOT, "src", "kernel", "lock.py"))
    assert "src.lock" in open(os.path.join(ROOT, "src", "__init__.py")).read()


def test_release_pack_manifest_includes_lock(tmp_path, monkeypatch):
    from scripts import release_pack
    monkeypatch.setattr(release_pack, "OUT_DIR", str(tmp_path))
    pkg = release_pack.pack_tools("test")
    assert pkg and os.path.isfile(pkg)
    with tarfile.open(pkg) as tf:
        names = tf.getnames()
    # #2010 kernel 布局：lock 的 canonical 实现与 src/__init__.py 别名入口
    # 必须都在工具包里（`from src import lock` 在 worker 侧才可用）。
    assert "src/kernel/lock.py" in names, names
    assert "src/__init__.py" in names, names


# ===================== 钩子模板 fail-open =====================

def test_hook_template_module_path_points_to_existing_canonical_file():
    module_path = bg._hook_module_path()
    assert os.path.isfile(module_path), module_path
    assert module_path.endswith(os.path.join("src", "domains", "runtime", "engine",
                                             "branch_guard.py"))
    root = bg._hook_root()
    assert os.path.isfile(os.path.join(root, "src", "domains", "runtime", "engine",
                                       "branch_guard.py"))


def test_hook_entry_code_fail_open_when_hook_main_raises(tmp_path):
    fake = tmp_path / "fake_guard.py"
    fake.write_text("def hook_main():\n    raise RuntimeError('cannot import name lock')\n",
                    encoding="utf-8")
    code = bg._hook_entry_code(str(tmp_path), str(fake))
    r = subprocess.run([sys.executable, "-c", code, REPO_KEY],
                       input="", text=True, capture_output=True)
    assert r.returncode == 1, r.stderr
    # Issue #7595：守卫自身异常一律 fail-closed；stderr 不给原始异常文案。
    assert "[branch-guard] BLOCKED" in r.stderr
    assert "守卫自身异常" in r.stderr
    assert "reason_code=dependency-unavailable" in r.stderr
    assert "cannot import name lock" not in r.stderr


def test_hook_entry_code_fail_open_when_module_missing(tmp_path):
    missing = str(tmp_path / "does_not_exist.py")
    code = bg._hook_entry_code(str(tmp_path), missing)
    r = subprocess.run([sys.executable, "-c", code, REPO_KEY],
                       input="", text=True, capture_output=True)
    assert r.returncode == 1, r.stderr
    assert "[branch-guard] BLOCKED" in r.stderr
    # Issue #2923：不再向 stderr 打印模块路径/原始异常。
    assert "does_not_exist.py" not in r.stderr


def test_hook_entry_code_fail_open_when_spec_is_none(tmp_path):
    """Issue #2028 I-3：`spec_from_file_location` 返回 None（无法识别的扩展名等）
    时 `module_from_spec` 抛 AttributeError，必须走 fail-open（exit 0 + 告警），
    不得以非零退出 fail-closed。"""
    bogus = str(tmp_path / "branch_guard")  # 无 .py 扩展名 -> spec is None
    code = bg._hook_entry_code(str(tmp_path), bogus)
    r = subprocess.run([sys.executable, "-c", code, REPO_KEY],
                       input="", text=True, capture_output=True)
    assert r.returncode == 1, r.stderr
    assert "[branch-guard] BLOCKED" in r.stderr


def test_hook_main_fail_open_on_guard_exception(monkeypatch, capsys):
    def _boom(*a, **k):
        raise RuntimeError("cannot import name lock from src")

    monkeypatch.setattr(bg, "acquire_branch_lease", _boom)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "[branch-guard] BLOCKED" in err
    assert "reason_code=runtime-error" in err


def test_hook_main_missing_dependency_reports_locatable_error(monkeypatch, capsys):
    real_import = importlib.import_module

    def _fake_import(name, *a, **k):
        # Issue #2292（同 #2147）/ #3414：自检依赖已迁 canonical ``src.kernel.lock``。
        if name == "src.kernel.lock":
            raise ImportError("cannot import name lock from src.kernel")
        return real_import(name, *a, **k)

    monkeypatch.setattr(bg.importlib, "import_module", _fake_import)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    # Issue #2923：依赖缺失只给可读中文结论，不回传模块名/ImportError 原文；
    # Issue #2292：仍需保留可执行修复指引（重装/升级 worker 包）。
    assert "分支守卫依赖缺失" in err and "推送已阻断" in err
    assert "reason_code=dependency-unavailable" in err
    assert "修复指引" in err
    assert "src.lock" not in err
    assert "cannot import name lock" not in err


def test_hook_main_still_fail_closed_on_real_block(monkeypatch, capsys):
    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape",
                        lambda *a, **k: {"state": "merged", "number": 42,
                                         "base": "arch-weekly-11"})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "PR #42" in err


def test_hook_main_release_failure_keeps_block_verdict(monkeypatch, capsys):
    """租约释放 DB 异常不得把已判定的阻断（return 1）翻转为 fail-open 放行。"""
    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})

    def _boom_release(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(bg, "release_branch_lease", _boom_release)
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape",
                        lambda *a, **k: {"state": "merged", "number": 42,
                                         "base": "arch-weekly-11"})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "release lease failed" in err
    assert "database is locked" in err


# ===================== 存量钩子版本升级 =====================

class _R:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _git(*args, cwd=None):
    env = os.environ.copy()
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, check=True, env=env)


def _init_repo(path):
    path.mkdir()
    _git("init", cwd=path)
    return path


def test_install_rewrites_outdated_guard_hook(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    stale = hooks / "pre-push"
    stale.write_text("#!/bin/sh\n" + bg.HOOK_MARKER + "\necho stale-template\n",
                     encoding="utf-8")

    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    content = stale.read_text(encoding="utf-8")
    assert bg.HOOK_VERSION_LINE in content
    assert "echo stale-template" not in content
    assert "reason_code=dependency-unavailable" in content


def test_install_preserves_non_guard_hook(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    user_hook = hooks / "pre-push"
    user_hook.write_text("#!/bin/sh\necho user-hook\n", encoding="utf-8")

    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    preserved = hooks / "pre-push.grape-local"
    assert preserved.is_file() and "echo user-hook" in preserved.read_text(encoding="utf-8")
    assert bg.HOOK_VERSION_LINE in (hooks / "pre-push").read_text(encoding="utf-8")


def test_install_is_idempotent_for_current_template(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    hook = repo / ".git" / "hooks" / "pre-push"
    first = hook.read_text(encoding="utf-8")
    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    assert hook.read_text(encoding="utf-8") == first


def _current_version_hook_with(content_replacements, base, seq={"n": 0}):
    """构造「版本指纹命中但固化路径失效」的存量钩子内容。"""
    seq["n"] += 1
    repo = _init_repo(base / f"gen-{seq['n']}")
    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    content = (repo / ".git" / "hooks" / "pre-push").read_text(encoding="utf-8")
    for old, new in content_replacements:
        assert old in content, old
        content = content.replace(old, new)
    return content


def _write_stale_hook(tmp_path, stale):
    """初始化临时 git 仓库并写入失效的当前版本钩子，返回 hooks 目录。"""
    repo = _init_repo(tmp_path / "repo")
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    (hooks / "pre-push").write_text(stale, encoding="utf-8")
    return repo, hooks


def test_install_template_does_not_pin_interpreter_absolute_path(tmp_path):
    """Issue #3579：模板不再固化 sys.executable（worktree 回收后会 exit 127）。"""
    repo = _init_repo(tmp_path / "repo")
    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    content = (repo / ".git" / "hooks" / "pre-push").read_text(encoding="utf-8")
    assert "# hook-interpreter:" not in content
    assert sys.executable not in content
    assert "command -v python3" in content


def test_install_rewrites_hook_when_module_relpath_mismatch(tmp_path):
    """Issue #3579：相对模块路径失配 → 视为不可用并重写升级。"""
    stale = _current_version_hook_with([
        (f"# hook-module-rel: {bg._hook_module_relpath()}",
         "# hook-module-rel: src/runtime/branch_guard.py"),
    ], tmp_path)
    repo, hooks = _write_stale_hook(tmp_path, stale)

    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    content = (hooks / "pre-push").read_text(encoding="utf-8")
    assert "src/runtime/branch_guard.py" not in content
    assert f"# hook-module-rel: {bg._hook_module_relpath()}" in content
    assert bg._hook_module_path() not in content


def test_install_rewrites_hook_when_repo_key_changed(tmp_path):
    stale = _current_version_hook_with([
        (REPO_KEY, "gitcode:other/repo"),
    ], tmp_path)
    repo, hooks = _write_stale_hook(tmp_path, stale)

    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    content = (hooks / "pre-push").read_text(encoding="utf-8")
    assert "gitcode:other/repo" not in content
    assert REPO_KEY in content


def test_existing_hook_usable_accepts_freshly_installed_hook(tmp_path):
    """Issue #2028（QA 第2轮 M-2）：全新安装的钩子必须通过可用性校验。

    2028-02 版解析多行内联代码恒 False，该函数是死代码、幂等跳过分支永不生效；
    本用例直接断言校验路径可达，防止再次退化。
    """
    repo = _init_repo(tmp_path / "repo")
    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    hook = (repo / ".git" / "hooks" / "pre-push").read_text(encoding="utf-8")

    assert bg._existing_hook_usable(hook, REPO_KEY) is True
    # repo_key 不一致 → False（触发重写自愈）
    assert bg._existing_hook_usable(hook, "gitcode:other/repo") is False
    # marker 缺失（旧模板无相对模块 marker）→ False → 重写升级
    assert bg._existing_hook_usable(
        hook.replace("# hook-module-rel: ", "# removed: "), REPO_KEY) is False

# ===================== Issue #4218：cannot-verify（kernel port 未绑定） =====================

class _UnboundPortLock:
    """租约 lock 桩：抢锁抛 PortNotBound（模拟钩子进程未装配 kernel port）。"""

    def __init__(self, fail_times=10 ** 6, holder="fake-lock-holder"):
        self._holder = holder
        self.calls = 0
        self.fail_times = fail_times

    def _raise(self):
        from src.kernel.ports._base import PortNotBound
        raise PortNotBound("pipeline")

    def acquire_lock(self, *a, **k):
        self.calls += 1
        if self.calls <= self.fail_times:
            self._raise()
        return True

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


def _arm_unbound_port(monkeypatch, *, fail_times=10 ** 6):
    fake = _UnboundPortLock(fail_times=fail_times)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: fake)
    return fake


def test_acquire_requires_readonly_degrade_when_cannot_verify_port(monkeypatch, capsys):
    """Issue #6075：PortNotBound 自动装配仍失败时归入依赖未装配，交由只读降级校验。"""
    monkeypatch.delenv(bg.UNVERIFIED_ALLOW_ENV, raising=False)
    _arm_unbound_port(monkeypatch)
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound", lambda: False)
    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is False
    assert lease["reason"] == "guard_unverified"
    assert lease["code"] == bg.ERR_CODE_DEPENDENCY_NOT_ASSEMBLED
    assert lease["port"] == "pipeline"
    msg = lease["message"]
    assert "pipeline" in msg and "kernel port" in msg
    assert "dependency-not-assembled" in msg
    assert "会话内自检清单" in msg


def test_hook_main_allows_cannot_verify_port_after_degrade_verify(monkeypatch, capsys):
    """Issue #6075：钩子层 PortNotBound 只读降级校验通过 → 放行（rc=0）并告警。"""
    monkeypatch.delenv(bg.UNVERIFIED_ALLOW_ENV, raising=False)
    _arm_unbound_port(monkeypatch)
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound", lambda: False)
    monkeypatch.setattr(bg, "_degraded_verify_allowed", lambda *a, **k: (True, ""))
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "pipeline" in err
    assert "kernel port" in err
    assert "dependency-not-assembled" in err
    assert "reason_code=dependency-unavailable" in err
    assert "只读降级校验放行" not in err


def test_acquire_explicit_allow_passes_unverified(monkeypatch, capsys):
    """Issue #4218 AC1 + #4963：显式 env 且分支名与守卫锚点一致时受控降级放行。"""
    monkeypatch.setenv(bg.UNVERIFIED_ALLOW_ENV, "1")
    monkeypatch.setattr(bg, "load_lease_state", lambda *a, **k: {
        "repo_key": REPO_KEY, "head_branch": BRANCH,
        "expected_remote_sha": "anchor-sha"})
    _arm_unbound_port(monkeypatch)
    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is False and lease.get("degraded") is True
    assert lease["reason"] == "guard_unverified"
    assert lease["reason_code"] == bg.REASON_CODE_DEPENDENCY_UNAVAILABLE
    assert lease["port"] == "pipeline"
    assert "会话内自检清单" in lease["message"]


def test_hook_main_explicit_allow_passes_unverified(monkeypatch, capsys):
    """Issue #4218 AC1 + #4963：钩子层显式放行需安全前提（锚点一致）且有可操作告警。"""
    monkeypatch.setenv(bg.UNVERIFIED_ALLOW_ENV, "1")
    monkeypatch.setattr(bg, "load_lease_state", lambda *a, **k: {
        "repo_key": REPO_KEY, "head_branch": BRANCH,
        "expected_remote_sha": "old-sha"})
    _arm_unbound_port(monkeypatch)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "[branch-guard] BLOCKED" in err
    assert bg.REASON_CODE_DEPENDENCY_UNAVAILABLE in err
    assert bg.UNVERIFIED_ALLOW_ENV in err


def test_acquire_self_heals_ports_and_retries(monkeypatch):
    """Issue #4218 根因修复：进程内补齐装配后重试成功，不阻断正常 push。"""
    monkeypatch.delenv(bg.UNVERIFIED_ALLOW_ENV, raising=False)
    fake = _arm_unbound_port(monkeypatch, fail_times=1)
    calls = []
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound",
                        lambda: calls.append(True) or True)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is True
    assert lease.get("degraded") is not True
    assert fake.calls == 2, "PortNotBound 后必须自愈重试一次"
    assert calls, "必须尝试在钩子进程内补齐 kernel port 装配"


def test_hook_main_degrades_port_not_bound_from_other_stage(monkeypatch, capsys):
    """Issue #6075：顶层兜底 PortNotBound 先自动装配，再按只读降级校验放行（rc=0）。"""
    monkeypatch.delenv(bg.UNVERIFIED_ALLOW_ENV, raising=False)
    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "_degraded_verify_allowed", lambda *a, **k: (True, ""))
    calls = []
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound",
                        lambda: calls.append(True) or False)

    def _boom(*a, **k):
        from src.kernel.ports._base import PortNotBound
        raise PortNotBound("pipeline")

    monkeypatch.setattr(bg, "reconcile_pending", _boom)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

    assert bg.hook_main([REPO_KEY]) == 1
    assert calls, "顶层兜底必须先尝试自动装配 kernel port"
    err = capsys.readouterr().err
    assert "pipeline" in err and "kernel port" in err
    assert "reason_code=dependency-unavailable" in err
    assert "只读降级校验放行" not in err


def test_unverified_helpers_from_wrapped_runtime_error():
    """Issue #4218：被包装成 RuntimeError 的 port 未绑定文案也能识别 port 名。"""
    exc = RuntimeError("kernel port 'pipeline' is not bound. assembly ...")
    assert bg._unverified_port_name(exc) == "pipeline"
    assert bg._unverified_port_name(RuntimeError("network down")) == ""
