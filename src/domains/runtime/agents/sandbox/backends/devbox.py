from __future__ import annotations

import logging
import os
import threading
import time
import weakref
from typing import Any, Callable, Iterator

from ..types import (
    ExecutionMode, Capability, CredentialMode, CommandResult,
    ExecHandle, HealthStatus, UnsupportedCapability,
)
from src.kernel.git_limits import resolve_clone_timeout
from .cloud_base import (
    CloudSandboxBase, CloudProviderBase, E2BAdapterBase,
    HEALTH_FAILURE_CHECKER, HEALTH_FAILURE_UNREACHABLE,
    health_failure_reason,
)
from .api import TransportError, TransportTimeout, TransportClosed, coerce_provider_id  # noqa: F401

log = logging.getLogger(__name__)

# [B2 数值来源登记 · 闸二条件] devbox 维护命令超时秒数——命名常量替代裸字面量。
# 来源：沿用 devbox 沙箱维护链（bash 检查/DNS 修复/公网探测/env 探针/工作区状态与刷新等）
# 的历史实测值（15/5/10/15/30/10）；环境变量可覆盖（与 agent.py _ACP_PROBE_TIMEOUT 同惯例，
# 5~600s 合法窗，30s 级维护命令与 10s 级探针同窗放宽）。
def _maint_timeout(raw_env: str, default: float) -> float:
    raw = (os.environ.get(raw_env) or '').strip()
    try:
        val = float(raw) if raw else default
        if 5 <= val <= 600:
            return val
        log.warning(f"{raw_env}={raw!r} out of 5~600s, using default {default}s")
    except ValueError:
        log.warning(f"{raw_env}={raw!r} not numeric, using default {default}s")
    return default

_MAINT_CMD_TIMEOUT = _maint_timeout("DEVBOX_MAINT_CMD_TIMEOUT", 15)
_MAINT_BASH_CHECK_TIMEOUT = _maint_timeout("DEVBOX_MAINT_BASH_CHECK_TIMEOUT", 5)
_MAINT_DNS_FIX_TIMEOUT = _maint_timeout("DEVBOX_MAINT_DNS_FIX_TIMEOUT", 10)
_MAINT_NET_PROBE_TIMEOUT = _maint_timeout("DEVBOX_MAINT_NET_PROBE_TIMEOUT", 15)
_MAINT_GIT_OP_TIMEOUT = _maint_timeout("DEVBOX_MAINT_GIT_OP_TIMEOUT", 30)
_MAINT_ORIGIN_CHECK_TIMEOUT = _maint_timeout("DEVBOX_MAINT_ORIGIN_CHECK_TIMEOUT", 10)

# 同 repo 的工作区更新/克隆串行化——两个任务在同一工作区互踩的代价
# 高于少量排队。锁按 repo_key 弱引用持有：有等待者的 key 复用同一把锁，队列排空后
# 条目随最后一个引用消失，长驻 worker 的锁表不随处理过的 repo 数增长。
_REPO_CLONE_LOCKS: "weakref.WeakValueDictionary[str, threading.Lock]" = (
    weakref.WeakValueDictionary())
_REPO_CLONE_LOCKS_GUARD = threading.Lock()

_GIT_ASKPASS_SCRIPT = (
    '#!/bin/sh\ncase "$1" in\nUsername*) echo "$GIT_BOT_USERNAME";; \n'
    'Password*) echo "$GIT_BOT_TOKEN";; \nesac\n'
)


def _repo_clone_lock(key: str) -> threading.Lock:
    with _REPO_CLONE_LOCKS_GUARD:
        lock = _REPO_CLONE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REPO_CLONE_LOCKS[key] = lock
        return lock


class DevBoxSandbox(CloudSandboxBase):

    execution_mode = ExecutionMode.CLOUD_SDK

    _REPO_DIR = "/home/devbox/repo"
    _SKILL_DIR = "/home/devbox/repo/.skills"
    _TMP_SKILL_ZIP = "/tmp/skill.zip"

    def __init__(
        self,
        *,
        issue_id: str,
        repo_key: str,
        user_id: int = 0,
        devbox_client: Any = None,
        template: str = "default",
        timeout: int = 3600,
        envs: dict[str, str] | None = None,
        repo_url: str = "",
        bot_token: str = "",
        work_branch: str = "",
        grape_server_url: str = "",
        grape_cli_token: str = "",
        engine_type: str = "",
        state_reporter=None,
        # 台账 attribution：每个状态上报都会把该值写进 grape_t_cloud_sandboxes.provider_id，
        # 而认领容量闸、僵尸箱回收、吊销级联、平台列改名跟随都按这列定位 Provider。
        # 缺省 0 会让台账行无归属，Provider 的 max_sandboxes 就数不到自己在跑的箱。
        provider_id: "int | str" = 0,
    ):
        super().__init__(
            issue_id=issue_id,
            repo_key=repo_key,
            provider_name="devbox",
            platform="devbox",
            user_id=user_id,
            engine_type=engine_type,
            state_reporter=state_reporter,
            provider_id=provider_id,
        )
        self._devbox = devbox_client
        self._template = template
        self._timeout = timeout
        self._init_envs = envs or {}
        self._sandbox: Any = None
        self._repo_url = repo_url
        self._bot_token = bot_token
        self._work_branch = work_branch
        self._grape_server_url = grape_server_url
        self._grape_cli_token = grape_cli_token


    def _do_create(self) -> str:
        sandboxes = self._devbox.sandboxes
        sb = sandboxes.create(
            template=self._template,
            timeout=self._timeout,
            envs=self._init_envs,
        )
        self._sandbox = sb
        return sb.sandbox_id

    def _do_connect(self, sandbox_id: str) -> None:
        self._sandbox = self._devbox.sandboxes.connect(sandbox_id)

    def _do_kill(self) -> bool:
        if self._sandbox:
            return self._sandbox.kill()
        return False

    def _do_refresh(self, duration: int | None = None) -> None:
        if self._sandbox:
            self._sandbox.refresh(duration=duration or 300)

    def _do_is_running(self) -> bool:
        if self._sandbox:
            return self._sandbox.is_running()
        return False

    def _do_reconnect(self) -> None:
        if self._sandbox_id:
            self._sandbox = self._devbox.sandboxes.connect(self._sandbox_id)


    @property
    def supports_long_cmd(self) -> bool:
        return False

    @property
    def needs_entry_point_wrapper(self) -> bool:
        return True


    def check_environment(self) -> None:
        if not self._sandbox:
            return
        cmds = self._sandbox.commands

        def _safe_run(cmd: str, timeout: float = _MAINT_CMD_TIMEOUT, check: bool = False):
            handle = cmds.run(cmd, background=True, timeout=timeout)
            try:
                return handle.wait(check=check)
            except Exception as e:
                if "stream ended" not in str(e).lower():
                    raise
                log.debug(f"[devbox] _safe_run stream ended, reconnecting pid={handle.pid}")
                if hasattr(handle, '_events'):
                    handle._events = None
                return handle.wait(check=check)

        _bash_check = _safe_run("test -x /bin/bash && echo ok || echo missing",
                                 timeout=_MAINT_BASH_CHECK_TIMEOUT)
        if "ok" not in (getattr(_bash_check, 'stdout', '') or ""):
            log.warning(f"[devbox] /bin/bash missing or not executable, creating wrapper")
            try:
                self._sandbox.files.write("/tmp/bash_wrapper", "#!/bin/sh\nexec /bin/sh \"$@\"\n")
                _safe_run("cp /tmp/bash_wrapper /bin/bash && chmod +x /bin/bash",
                          timeout=_MAINT_BASH_CHECK_TIMEOUT)
            except Exception as _be:
                log.warning(f"[devbox] create /bin/bash wrapper failed: {_be}")

        # DNS 修复——国内 DNS 优先（阿里 + 腾讯），8.8.8.8 备用
        _safe_run(
            'rm -f /etc/resolv.conf && '
            'echo "nameserver 223.5.5.5" > /etc/resolv.conf && '
            'echo "nameserver 119.29.29.29" >> /etc/resolv.conf && '
            'echo "nameserver 8.8.8.8" >> /etc/resolv.conf',
            timeout=_MAINT_DNS_FIX_TIMEOUT,
        )
        r = _safe_run(
            "curl -s --connect-timeout 5 -o /dev/null -w '%{http_code}' https://pypi.tuna.tsinghua.edu.cn/simple/ ",
            timeout=_MAINT_NET_PROBE_TIMEOUT,
        )
        if "200" not in (getattr(r, 'stdout', '') or ""):
            raise RuntimeError(f"devbox sandbox public network unreachable: {getattr(r, 'stdout', '')}")
        log.info(f"[devbox] DNS fixed, public network OK for {self._sandbox_id}")

        r = _safe_run("which python3 2>/dev/null || which python 2>/dev/null",
                        timeout=_MAINT_BASH_CHECK_TIMEOUT)
        _py = (getattr(r, 'stdout', '') or '').strip() or 'python3'
        r = _safe_run(f"{_py} --version 2>&1",
                       timeout=_MAINT_BASH_CHECK_TIMEOUT)
        _py_ver = (getattr(r, 'stdout', '') or getattr(r, 'stderr', '') or '').strip()
        if not _py_ver:
            raise RuntimeError("Python not found in devbox sandbox (tried python3/python)")
        log.info(f"[devbox] Python detected: {_py} ({_py_ver})")

        r = _safe_run("df -m --output=avail /tmp | tail -1",
                       timeout=_MAINT_BASH_CHECK_TIMEOUT)
        _avail_mb = 0
        try:
            _avail_mb = int((getattr(r, 'stdout', '') or '0').strip())
        except (TypeError, ValueError) as _de:
            log.warning(f"[devbox] disk-space probe unparsable, treating as 0MB: {_de}")
            _avail_mb = 0
        if _avail_mb < 300:
            raise RuntimeError(
                f"devbox sandbox disk space insufficient: {_avail_mb}MB available on /tmp, "
                f"need ~300MB for hermes-agent + grape-cli. "
                f"Check sandbox disk_size_mb config or pre-install agents in image."
            )
        log.info(f"[devbox] disk space OK: {_avail_mb}MB available on /tmp")

    def run_cmd(self, cmd: str, timeout: int = 60, envs: dict | None = None) -> tuple[int, str]:
        handle = self._sandbox.commands.run(cmd, background=True, timeout=timeout, envs=envs or {})
        try:
            r = handle.wait(check=False)
            return (getattr(r, "exit_code", -1), getattr(r, "stdout", "") or "")
        except Exception as e:
            if "stream ended" not in str(e).lower():
                raise
            log.debug(f"[devbox] run_cmd stream ended, reconnecting pid={handle.pid}")
            if hasattr(handle, '_events'):
                handle._events = None
            try:
                r = handle.wait(check=False)
                return (getattr(r, "exit_code", -1), getattr(r, "stdout", "") or "")
            except Exception:
                # 重连也失败——返回 -1 不阻断（_install_grape_cli 等有 try/except 包着）
                log.warning(f"[devbox] run_cmd reconnect failed for pid={handle.pid}")
                return (-1, "")


    def write_file(self, path: str, content: str | bytes) -> None:
        self._sandbox.files.write(path, content)

    def get_home(self) -> str:
        r = self._sandbox.commands.run("echo $HOME", timeout=_MAINT_BASH_CHECK_TIMEOUT, background=True, check=False).wait(check=False)
        return getattr(r, "stdout", "").strip() or "/root"

    def upload_skill(self, obs_url: str) -> None:
        if not self._sandbox or not obs_url:
            return
        import shlex as _shlex
        ec, out = self.run_cmd(
            f'curl -sSL {_shlex.quote(obs_url)} -o {self._TMP_SKILL_ZIP} && '
            f'mkdir -p {self._SKILL_DIR} && '
            f'unzip -q {self._TMP_SKILL_ZIP} -d {self._SKILL_DIR} && rm {self._TMP_SKILL_ZIP}',
            timeout=60,
        )
        if ec != 0:
            raise RuntimeError(f"upload_skill failed (exit={ec}): {out[:200]}")
        log.info(f"[devbox] skill zip downloaded for {self._sandbox_id}")

    def _configure_grape_cli(self) -> None:
        if not self._sandbox or not self._grape_server_url:
            return
        import shlex as _shlex
        # P1-6 修复：先写 PATH export 到 rc 文件，再执行 grape 命令
        # （grape 可能装在 /tmp/pylibs/bin，PATH export 前不在搜索路径中）
        _path_export = "export PATH=$PATH:/tmp/pylibs/bin"
        for _rc_file in ("~/.bashrc", "~/.bash_profile", "~/.profile"):
            self.run_cmd(
                f"grep -q '/tmp/pylibs/bin' {_rc_file} 2>/dev/null || echo '{_path_export}' >> {_rc_file}",
                timeout=5,
            )
        # P1-1 修复：走 run_cmd（background=True + 重连），不走 cmds.run
        self.run_cmd(
            f"grape config set-server {_shlex.quote(self._grape_server_url)}",
            timeout=10,
        )
        if self._grape_cli_token:
            _ec, _ = self.run_cmd("grape config set-token $GRAPE_TOKEN",
                                  envs={"GRAPE_TOKEN": self._grape_cli_token}, timeout=10)
            if _ec != 0:
                log.warning(f"[devbox] grape config set-token failed exit={_ec}")

        log.info(f"[devbox] grape-cli configured for {self._sandbox_id}")

    def _clone_repo(self) -> None:
        if not self._sandbox or not self._repo_url or not self._bot_token:
            return
        _lock = _repo_clone_lock(getattr(self, "repo_key", "") or self._repo_url or self._REPO_DIR)
        with _lock:
            self._clone_repo_locked()

    def _ensure_git_askpass(self) -> None:
        """fetch 与 clone 共用一份 askpass；接管/回连时 /tmp 可能已无此脚本。"""
        self._sandbox.files.write("/tmp/_git_askpass.sh", _GIT_ASKPASS_SCRIPT)
        self.run_cmd("chmod +x /tmp/_git_askpass.sh", timeout=5)

    def _clone_repo_locked(self) -> None:
        import shlex as _shlex
        # 已有工作区（接管/回连同一沙箱）走增量更新，避免重建整棵历史。
        _ec, _out = self.run_cmd(f"test -d {self._REPO_DIR}/.git && echo exists", timeout=5)
        if "exists" in _out:
            _outcome = self._refresh_workspace()
            if _outcome != "rebuild":
                return
            # fetch 在干净工作树上失败（远端分支删除/浅历史损坏）→ 清理后重 clone。
            self.run_cmd(f"rm -rf {_shlex.quote(self._REPO_DIR)}",
                         timeout=_MAINT_GIT_OP_TIMEOUT)
        # 写 GIT_ASKPASS 脚本——git 调用时从环境变量读用户名与 token（都不落脚本/命令行）
        # 用户名不能写死 "bot"：gitee 的 clone_auth=basic_password 要求真实账号名，
        # 由 executor 经 clone_endpoint.clone_username 派生后传进来（GIT_BOT_USERNAME）。
        self._ensure_git_askpass()
        self.run_cmd(
            'git config --global user.name "Grape Bot" && '
            'git config --global user.email "bot@grape.local"',
            timeout=10,
        )
        branch_arg = f"-b {_shlex.quote(self._work_branch)}" if self._work_branch else ""

        def _clone_once():
            return self.run_cmd(
                # 2>&1 必须留：run_cmd 只回 stdout，而 git 的错误（DNS/TLS/401/
                # 不可达）全部写 stderr。缺了它，现场只剩 `exit=128 output=`，
                # 无法归因（event 复盘：沙箱内 clone 失败无人能判 DNS 还是网络）。
                f"GIT_ASKPASS=/tmp/_git_askpass.sh git clone --depth 1 {branch_arg} {_shlex.quote(self._repo_url)} {self._REPO_DIR} 2>&1",
                timeout=resolve_clone_timeout(),
                envs={"GIT_BOT_TOKEN": self._bot_token,
                      "GIT_BOT_USERNAME": getattr(self, "_clone_username", "") or "bot"},
            )

        _clone_ec, _clone_out = _clone_once()
        if (_clone_ec != 0 and self._REPO_DIR in str(_clone_out)
                and "already exists and is not an empty directory" in str(_clone_out)):
            # 目录存在但没有 .git（模板预置目录 / 上次克隆中断 / 技能先落盘）：
            # 上面 `test -d .git` 不成立，直接 clone 必报 destination exists。
            # 无 git 元数据就没有可保留的提交，清掉后重试一次，幂等收敛。
            log.warning("[devbox] stale non-git workspace at "
                        f"{self._REPO_DIR}; cleaning before retry clone")
            self.run_cmd(f"rm -rf {_shlex.quote(self._REPO_DIR)}",
                         timeout=_MAINT_GIT_OP_TIMEOUT)
            _clone_ec, _clone_out = _clone_once()
        if _clone_ec != 0:
            log.error(f"[devbox] git clone failed exit={_clone_ec} output={_clone_out[:200]}")
            raise RuntimeError(f"git clone failed (exit={_clone_ec}): {_clone_out[:200]}")
        log.info(f"[devbox] repo cloned for {self._sandbox_id}")

    def _refresh_workspace(self) -> str:
        """增量更新已有工作区，返回 updated / kept / rebuild。

        reset --hard 只能在工作树干净时执行：接管/回连同一沙箱时，工作区可能带
        agent 未提交的成果，抹掉即不可逆。无目标分支时也不更新——空 refspec 的
        fetch 加 reset FETCH_HEAD 会落到远端默认分支，非本任务分支。干净工作树
        但本地分支领先任一远端分支时同样不更新——checkout -B 会把那些已提交未
        推送的成果移出分支指针，沙箱收尾后只剩 reflog。以上都保留现有工作区
        （kept），由调用方记录并继续。
        """
        import shlex as _shlex
        if not self._work_branch:
            log.info("[devbox] no work branch; keep existing workspace without fetch")
            return "kept"
        _repo = _shlex.quote(self._REPO_DIR)
        _st_ec, _st_out = self.run_cmd(
            f"git -C {_repo} status --porcelain 2>/dev/null",
                             timeout=_MAINT_GIT_OP_TIMEOUT)
        if _st_ec != 0 or _st_out.strip():
            log.warning("[devbox] workspace has local changes; keep it without update "
                        "to preserve uncommitted work")
            return "kept"
        _ahead_ec, _ahead_out = self.run_cmd(
            f"git -C {_repo} rev-list --count HEAD --not --remotes 2>/dev/null",
                             timeout=_MAINT_GIT_OP_TIMEOUT)
        if _ahead_ec != 0 or _ahead_out.strip() not in ("", "0"):
            log.warning("[devbox] workspace has unpushed commits; keep it without update "
                        "to preserve them")
            return "kept"
        if not self._workspace_origin_matches():
            # 固定工作区跨 repo 复用：origin 指向别的仓库时，同名分支会拉进旧仓库内容。
            # 重建 clone 才能保证工作树属于当前 repo，不静默沿用旧 origin。
            log.warning("[devbox] workspace origin differs from %s; rebuild clone", self._repo_url)
            return "rebuild"
        self._ensure_git_askpass()
        if self._fetch_repo():
            log.info(f"[devbox] repo updated via shallow fetch at {self._REPO_DIR}")
            return "updated"
        return "rebuild"

    def _workspace_origin_matches(self) -> bool:
        """工作区 origin 与当前 repo_url 一致才允许增量 fetch。"""
        import shlex as _shlex
        _ec, _out = self.run_cmd(
            f"git -C {_shlex.quote(self._REPO_DIR)} remote get-url origin 2>/dev/null",
            timeout=_MAINT_ORIGIN_CHECK_TIMEOUT)
        return _ec == 0 and _out.strip() == self._repo_url

    def _fetch_repo(self) -> bool:
        """浅克隆增量更新：fetch --depth 1 --prune 后切到远端分支。

        浅克隆必须带 --depth 1，缺了会把全部历史拉回来（比重建还慢）。
        checkout -B 已把分支与工作树重置到 FETCH_HEAD，无需再 reset。
        调用方保证工作树干净且本地分支不领先远端。返回 False 表示 fetch/切换失败，
        由调用方决定回退。
        """
        import shlex as _shlex
        _repo = _shlex.quote(self._REPO_DIR)
        _branch = _shlex.quote(self._work_branch)
        _envs = {"GIT_BOT_TOKEN": self._bot_token,
                 "GIT_BOT_USERNAME": getattr(self, "_clone_username", "") or "bot"}
        _fetch_ec, _fetch_out = self.run_cmd(
            f"GIT_ASKPASS=/tmp/_git_askpass.sh git -C {_repo} "
            f"fetch --depth 1 --prune origin {_branch} 2>&1",
            timeout=resolve_clone_timeout(), envs=_envs,
        )
        if _fetch_ec != 0:
            log.warning(f"[devbox] git fetch failed exit={_fetch_ec} output={_fetch_out[:200]}")
            return False
        _co_ec, _co_out = self.run_cmd(
            f"GIT_ASKPASS=/tmp/_git_askpass.sh git -C {_repo} "
            f"checkout -B {_branch} FETCH_HEAD 2>&1",
            # 切换紧接 fetch，沿用同一份 git 窗口（git_limits 单一事实源）：单列一个更短的
            # 上限在大仓库上会先超时，随后落到调用方的清理重建路径，同一沙箱反复重建。
            timeout=resolve_clone_timeout(), envs=_envs,
        )
        if _co_ec != 0:
            log.warning(f"[devbox] git checkout failed exit={_co_ec} output={_co_out[:200]}")
            return False
        return True



    @property
    def capabilities(self) -> set[Capability]:
        return {
            Capability.STREAMING_STDOUT,
            Capability.STREAMING_STDERR,
            Capability.INTERACTIVE_STDIN,
            Capability.BACKGROUND,
        }

    @property
    def credential_mode(self) -> CredentialMode:
        return CredentialMode.ENVS


    def _do_run_command(self, cmd: str, **kwargs) -> ExecHandle:
        envs = kwargs.get("envs") or {}
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin", False)
        timeout = kwargs.get("timeout")
        on_stdout = kwargs.get("on_stdout")
        on_stderr = kwargs.get("on_stderr")
        background = kwargs.get("background", False)

        if background:
            handle = self._sandbox.commands.run(
                cmd,
                background=True,
                envs=envs,
                cwd=cwd,
                stdin=stdin,
                timeout=timeout,
            )
            return DevBoxExecHandle(handle, on_stdout=on_stdout, on_stderr=on_stderr)
        else:
            result = self._sandbox.commands.run(
                cmd,
                background=False,
                envs=envs,
                cwd=cwd,
                stdin=stdin,
                timeout=timeout,
                on_stdout=on_stdout,
                on_stderr=on_stderr,
            )
            return DevBoxExecHandle.from_result(result)


    def send_stdin(self, data: str | bytes) -> None:
        if not (self._sandbox and hasattr(self._sandbox.commands, 'send_stdin')):
            # 声明了 INTERACTIVE_STDIN 的 provider 必须能真把正文写进命令通道：
            # 静默返回会让引擎收到空 message，只留 CLI usage 的 exit=1。
            raise RuntimeError(
                "devbox commands.send_stdin unavailable; interactive stdin cannot be delivered")
        self._sandbox.commands.send_stdin(data)

    def close_stdin(self) -> None:
        if self._sandbox and hasattr(self._sandbox.commands, 'close_stdin'):
            self._sandbox.commands.close_stdin()


    def read_file(self, path: str) -> str:
        if self._sandbox:
            return self._sandbox.files.read(path)
        return ""

    def read_file_bytes(self, path: str) -> bytes:
        if self._sandbox:
            return self._sandbox.files.read_bytes(path)
        return b""

    def file_exists(self, path: str) -> bool:
        if self._sandbox:
            return self._sandbox.files.exists(path)
        return False

    def list_files(self, path: str) -> list:
        if self._sandbox:
            return list(self._sandbox.files.list(path))
        return []


    def cleanup(self) -> None:
        if self._sandbox:
            try:
                self._sandbox.close()
            except Exception as _ce:
                log.warning(f"[devbox] sandbox close failed: {_ce}")
            self._sandbox = None

    # ---- 仓库配置 override ----
    # P2-5 说明：create_sandbox 不传 repo_url/bot_token/work_branch 是设计如此——
    # repo 信息在 _run_cloud_sandbox 的 configure_repo 调用时才设置（executor.py:1220），
    # 之后 _clone_repo 在 configure_repo 内部触发。create_sandbox 阶段沙箱刚创建，
    # repo 信息尚未可用。

    def configure_repo(self, *, repo_url, bot_token, work_branch, username=""):
        super().configure_repo(
            repo_url=repo_url, bot_token=bot_token,
            work_branch=work_branch, username=username,
        )
        # grape-cli 配置在 _init_sandbox step5 已完成（__enter__ 阶段），此处不重复调用
        if self._sandbox and self._repo_url and self._bot_token:
            self._clone_repo()

    @property
    def repo_dir(self):
        return self._REPO_DIR

    @property
    def skill_dir(self):
        return self._SKILL_DIR


class DevBoxExecHandle:

    def __init__(self, handle: Any = None, result: CommandResult | None = None,
                 on_stdout=None, on_stderr=None):
        self._handle = handle
        self._result = result
        self._stdout_buffer: list[str] = []
        self._stderr_buffer: list[str] = []
        self._waited = False
        self._on_stdout = on_stdout
        self._on_stderr = on_stderr

    @classmethod
    def from_result(cls, result: Any) -> "DevBoxExecHandle":
        cr = CommandResult(
            exit_code=getattr(result, 'exit_code', -1),
            stdout=getattr(result, 'stdout', ''),
            stderr=getattr(result, 'stderr', ''),
        )
        return cls(result=cr)

    def wait(self, timeout: float | None = None) -> CommandResult:
        if self._result:
            return self._result
        if self._handle:
            # SDK wait() 遍历事件流，通过回调收集 stdout/stderr
            # 优先用外部传入的回调（background 模式下 _do_run_command 传入），否则用 buffer 回调
            _stdout_cb = self._on_stdout
            _stderr_cb = self._on_stderr
            if _stdout_cb is None:
                def _stdout_cb(data: str) -> None:
                    self._stdout_buffer.append(data)
            if _stderr_cb is None:
                def _stderr_cb(data: str) -> None:
                    self._stderr_buffer.append(data)

            # SDK wait() 只接受 on_stdout/on_stderr/check（devbox_sdk 0.1.0 无 timeout 形参）
            # ——透传 timeout 会 TypeError，被外层误判为执行失败并 kill 远端进程。
            # 超时控制由调用方（cloud_worker 线程层）负责。
            _wait_kwargs = {"on_stdout": _stdout_cb, "on_stderr": _stderr_cb, "check": False}
            result = self._handle.wait(**_wait_kwargs)
            self._result = CommandResult(
                exit_code=getattr(result, 'exit_code', -1),
                stdout=getattr(result, 'stdout', '') or "".join(self._stdout_buffer),
                stderr=getattr(result, 'stderr', '') or "".join(self._stderr_buffer),
            )
            self._waited = True
            return self._result
        return CommandResult(exit_code=-1, stdout="", stderr="no handle")

    def stream_stdout(self) -> Iterator[str]:
        if self._result:
            if self._result.stdout:
                yield self._result.stdout
            return

        if not self._handle:
            return

        events = getattr(self._handle, '_events', None)
        if events is None:
            # 事件流已消费或需要 reconnect
            commands = getattr(self._handle, '_commands', None)
            pid = getattr(self._handle, 'pid', 0)
            reconnect_timeout = getattr(self._handle, '_reconnect_timeout', 60)
            if commands and pid:
                events = commands._connect_events(pid, reconnect_timeout)

        if events is None:
            result = self.wait()
            if result.stdout:
                yield result.stdout
            return

        # 事件流遍历 + 断线重连
        # _start 创建的初始事件流没有 keepalive header，网关空闲超时会断开
        # 重连用 _connect_events（带 Keepalive-Ping-Interval: 50）
        # [事件线格式修复 2026-12-01] EnvD 实际线格式与此前假设的
        # {"type":"stdout","data":...} 不同——正典形态（SDK _OutputCollector.add）：
        # {"event":{"data":{"stdout":"<base64>"}}}（stderr 同构，pty 归并 stdout）
        # {"event":{"end":{"exitCode":N}}}（缺 exitCode 默认 0）
        # 旧解析全部 miss → CLI 引擎（opencode run）stdout 全丢、exit_code 恒 -1。
        import base64 as _b64
        import codecs as _codecs
        _out_dec = _codecs.getincrementaldecoder("utf-8")(errors="replace")
        _err_dec = _codecs.getincrementaldecoder("utf-8")(errors="replace")

        def _decode_chunk(decoder, value) -> str:
            try:
                return decoder.decode(_b64.b64decode(str(value), validate=True))
            except ValueError:
                return str(value)

        _MAX_RECONNECTS = 5
        _reconnect_count = 0

        while True:
            try:
                for event in events:
                    evt = event.get("event") if isinstance(event, dict) else None
                    if not isinstance(evt, dict):
                        # 兼容假设格式的旧事件（实际不会出现，防御保留）
                        evt_type = event.get("type", "") if isinstance(event, dict) else ""
                        if evt_type in ("stdout", "stderr", "exit", "end"):
                            evt = event
                        else:
                            continue
                    data = evt.get("data")
                    if isinstance(data, dict):
                        _v = data.get("stdout", data.get("pty", ""))
                        if _v:
                            _text = _decode_chunk(_out_dec, _v)
                            if _text:
                                self._stdout_buffer.append(_text)
                                yield _text
                        _v = data.get("stderr", "")
                        if _v:
                            _text = _decode_chunk(_err_dec, _v)
                            if _text:
                                self._stderr_buffer.append(_text)
                    end = evt.get("end")
                    if isinstance(end, dict):
                        _exit_code = int(end.get("exitCode", end.get("exit_code", 0)) or 0)
                        self._event_exit_code = _exit_code
                        self._result = CommandResult(
                            exit_code=_exit_code,
                            stdout="".join(self._stdout_buffer),
                            stderr="".join(self._stderr_buffer),
                        )
                        if hasattr(self._handle, '_events'):
                            self._handle._events = None
                        return
            except Exception as e:
                log.debug(f"[devbox] stream_stdout event iteration interrupted: {e}")

            if hasattr(self._handle, '_events'):
                self._handle._events = None

            if self._result is not None:
                return

            if _reconnect_count >= _MAX_RECONNECTS:
                log.warning(f"[devbox] stream_stdout exhausted {_MAX_RECONNECTS} reconnects, giving up")
                return

            _reconnect_count += 1
            commands = getattr(self._handle, '_commands', None)
            pid = getattr(self._handle, 'pid', 0)
            reconnect_timeout = getattr(self._handle, '_reconnect_timeout', 60)
            if not commands or not pid:
                return

            log.debug(f"[devbox] stream_stdout reconnecting (attempt {_reconnect_count}/{_MAX_RECONNECTS}) pid={pid}")
            try:
                events = commands._connect_events(pid, reconnect_timeout)
            except Exception as e:
                log.warning(f"[devbox] stream_stdout reconnect failed: {e}")
                return

    def send_stdin(self, data: str | bytes) -> None:
        if self._handle is None:
            # 一次性 handle 没有可用命令通道：静默丢弃会让引擎收到空 message，
            # 失败只表现为 CLI usage 的 exit=1。
            raise RuntimeError("devbox exec handle has no live command channel for stdin")
        self._handle.send_stdin(data)

    def close_stdin(self) -> None:
        if self._handle:
            self._handle.close_stdin()

    def kill(self) -> None:
        if self._handle:
            self._handle.kill()

    @property
    def pid(self) -> int | None:
        if self._handle:
            return getattr(self._handle, 'pid', None)
        return None

    @property
    def exit_code(self) -> int | None:
        if self._result:
            return self._result.exit_code
        if self._handle:
            return getattr(self._handle, 'exit_code', None)
        return None


class DevBoxProvider(CloudProviderBase):

    name = "devbox"
    execution_mode = ExecutionMode.CLOUD_SDK

    def __init__(
        self,
        *,
        audit=None,
        credential=None,
        alert_engine=None,
        config: dict | None = None,
    ):
        super().__init__(audit=audit, credential=credential, alert_engine=alert_engine)
        self._config = config or self._load_config()
        self.provider_name = self._config.get("name", "devbox") or "devbox"
        self._devbox_client: Any = None
        self._client_lock = threading.Lock()

    def _load_config(self) -> dict:
        import json
        config_path = os.path.join(
            os.environ.get("GRAPE_CONFIG_DIR", "configs"),
            "devbox-config.json",
        )
        try:
            with open(config_path, "r") as f:
                return json.load(f)
        except FileNotFoundError:
            log.warning(f"[devbox] config not found: {config_path}")
            return {}
        except Exception as e:
            log.error(f"[devbox] config load error: {e}")
            return {}

    def is_configured(self) -> bool:
        return bool(self._config.get("api_key") and self._config.get("api_url"))

    def _health_target(self) -> str:
        return str(self._config.get("api_url") or self._config.get("gateway_url") or "").strip()

    def _do_health_check(self):
        result = {"ok": False, "reason": ""}
        _target = self._health_target()
        if not _target:
            return (False, f"{HEALTH_FAILURE_CHECKER}: missing_config: "
                           f"api_url/gateway_url 未配置 (platform=devbox)")

        def _ping():
            try:
                client = self._get_client()
                client.sandboxes.list(limit=1)
                result["ok"] = True
            except Exception as e:  # noqa: BLE001 - 分类后写入 reason
                result["reason"] = health_failure_reason(e, target_url=_target)
        t = threading.Thread(target=_ping, daemon=True)
        t.start()
        t.join(timeout=3)
        if not result["ok"] and not result["reason"]:
            result["reason"] = (f"{HEALTH_FAILURE_UNREACHABLE}: Timeout"
                                f"{f' @ {_target}' if _target else ''}: "
                                f"health probe did not return within 3s")
        return (result["ok"], "" if result["ok"] else result["reason"])

    def _get_client(self) -> Any:
        if self._devbox_client is None:
            with self._client_lock:
                if self._devbox_client is None:
                    from devbox import DevBox
                    gateway_ip = self._config.get("gateway_ip", "")
                    if gateway_ip:
                        from src.kernel.devbox_dns import init_dns_override
                        init_dns_override(gateway_ip)
                    skip_tls = bool(self._config.get("gateway_skip_tls_verify"))
                    if skip_tls:
                        import os as _os
                        _os.environ["DEVBOX_GATEWAY_SKIP_TLS_VERIFY"] = "true"
                    http_transport = None
                    if skip_tls:
                        import httpx
                        http_transport = httpx.HTTPTransport(verify=False)
                    self._devbox_client = DevBox(
                        api_key=self._config.get("api_key"),
                        api_url=self._config.get("api_url"),
                        gateway_url=self._config.get("gateway_url"),
                        http_transport=http_transport,
                    )
        return self._devbox_client

    def create_sandbox(
        self,
        cwd: str = "",
        exec_backend: str = "",
        task_id: str = "",
        runtime_id: int | None = None,
        **kwargs,
    ) -> DevBoxSandbox:
        issue_id = kwargs.get("issue_id", task_id)
        repo_key = kwargs.get("repo_key", "")
        user_id = kwargs.get("user_id", 0)
        envs = kwargs.get("envs")
        timeout = kwargs.get("timeout", self._config.get("timeout", 3600))
        template = kwargs.get("template_id", self._config.get("template", "default"))

        return DevBoxSandbox(
            issue_id=issue_id,
            repo_key=repo_key,
            user_id=user_id,
            devbox_client=self._get_client(),
            template=template,
            timeout=timeout,
            envs=envs,
            engine_type=kwargs.get("engine_type", ""),
            state_reporter=kwargs.get("state_reporter"),
            provider_id=coerce_provider_id(self._config.get("provider_id", 0)),
            grape_server_url=self._config.get("grape_server_url", ""),
            grape_cli_token=self._config.get("grape_cli_token", ""),
        )

    def connect_sandbox(self, sandbox_id: str, issue_id: str = "", repo_key: str = "") -> DevBoxSandbox:
        sb = DevBoxSandbox(
            issue_id=issue_id,
            repo_key=repo_key,
            devbox_client=self._get_client(),
            provider_id=coerce_provider_id(self._config.get("provider_id", 0)),
        )
        sb._sandbox_id = sandbox_id
        sb._do_connect(sandbox_id)
        return sb


    def _do_kill_sandbox(self, sandbox_id: str) -> bool:
        client = self._get_client()
        sb = client.sandboxes.connect(sandbox_id)
        if not sb.is_running():
            log.info(f"[devbox] kill_sandbox: {sandbox_id} not running, marking as killed")
            return True
        return sb.kill()

    def cleanup(self) -> None:
        from src.kernel.devbox_dns import cleanup_dns_override
        cleanup_dns_override()


class DevBoxAdapter(E2BAdapterBase):
    platform = "devbox"
    display_name = "DevBox"
    priority = 100
    is_cloud = True
    # 建箱期 configure_repo → _clone_repo 真会 git clone，工作目录存在
    # `.git`，PR 订阅 QA 可在该 head 上检出并只读取证——不得按「无 worktree」降级。
    materializes_repo = True

    # [USP] 能力声明（docs/sandbox/usp-sandbox-protocol-spec.md §4）。
    # 无 pty（文件轮询 transport）；list_templates 有实现（SDK 未装返回 None）。
    # [probe_engines 补声明 2026-12-01] 探测三件套上提 E2BAdapterBase（详见
    # cloud_base.E2BAdapterBase docstring）——此前缺声明导致 worker 探测批
    # 静默跳过 devbox、engines_detected 恒 0（演示期靠手动 bind-engine 兜底）。
    MANIFEST = {
        "platform": "devbox",
        "display_name": "DevBox",
        "capabilities": ["create", "kill", "exec", "file_io",
                         "list_templates", "health_check", "probe_engines"],
        "config_schema": None,
        "sdk": {"package": "devbox-sdk", "lazy": True},
        "priority": 100,
        "min_worker_version": "",
    }

    _COMMON_FIELDS = {
        "api_url", "api_key", "max_sandboxes", "templates",
        "grape_server_url", "grape_cli_token",
        "request_timeout", "timeout", "pool_size",
        "_comment", "_fields",
    }

    _PROVIDER_FIELDS = {
        "platform", "name", "api_url", "api_key", "max_sandboxes", "provider_id",
        "gateway_url", "gateway_ip", "gateway_skip_tls_verify",
        "timeout", "grape_server_url", "grape_cli_token",
        # 沙箱回连地址（provider 级、可由运维显式配置）。历史白名单漏了它，
        # normalize_db_config/validate_extra_config 会以 "unknown field" 丢弃 →
        # worker 候选链永远看不到 provider 声明的可达地址（2026-12-24 e2e 实测）。
        "sandbox_server_url",
        # 换发档案（第四卡自动换发链写入，吊销时凭此回收 relay Key）——非运行配置，
        # 但必须过 validate_extra_config 白名单，否则入参层被静默丢弃后
        # revoke_relay_key_for_credential 恒拿不到 key_id（回收链断，Key 配额泄漏）。
        "relay_key_id", "relay_key_name",
    }

    def build_provider(self, *, audit, credential, seccomp, alert_engine, config):
        return DevBoxProvider(
            audit=audit, credential=credential,
            alert_engine=alert_engine, config=config)

    def parse_config_file(self, raw: dict):
        from .api import ParsedConfig
        endpoint = raw.get("api_url", "")
        api_key = raw.get("api_key", "")
        max_sandboxes = int(raw.get("max_sandboxes", 10))
        templates = raw.get("templates", [])
        extra = {}
        for key, val in raw.items():
            if key in self._COMMON_FIELDS:
                continue
            if val is None:
                continue
            extra[key] = val
        return ParsedConfig(endpoint=endpoint, api_key=api_key,
                            max_sandboxes=max_sandboxes,
                            extra_config=extra, templates=templates)

    def normalize_db_config(self, db_row: dict):
        import logging as _log
        _log = _log.getLogger("sandbox-backends")
        schema = self.ui_schema()
        ui_fields = {f.name for g in schema.groups for f in g.fields}
        known = self._PROVIDER_FIELDS | ui_fields
        _extra = db_row.get("extra_config", {})
        if isinstance(_extra, str):
            import json as _json
            try:
                _extra = _json.loads(_extra)
            except Exception:
                _extra = {}
        if not isinstance(_extra, dict):
            _extra = {}
        cfg = {
            "platform": db_row.get("platform", "devbox"),
            "name": db_row.get("name", "devbox"),
            "api_url": db_row.get("endpoint", ""),
            "api_key": db_row.get("api_key", ""),
            "max_sandboxes": db_row.get("max_sandboxes", 10),
            "provider_id": coerce_provider_id(db_row.get("provider_id", 0) or db_row.get("id", 0)),
        }
        cfg.update(_extra)
        for key in list(cfg.keys()):
            if key not in known:
                _log.warning(f"[devbox] unknown field '{key}' in db config, discarding")
                del cfg[key]
        return cfg

    def prepare_artifacts(self, config, workdir, provider_id) -> None:
        pass

    def validate_extra_config(self, raw: dict) -> dict:
        import logging as _log
        _log = _log.getLogger("sandbox-backends")
        schema = self.ui_schema()
        ui_field_defs = {f.name: f for g in schema.groups for f in g.fields}
        known = self._PROVIDER_FIELDS | set(ui_field_defs.keys())
        result = {}
        for f in ui_field_defs.values():
            val = (raw or {}).get(f.name)
            if f.required and (val is None or val == ""):
                raise ValueError(f"字段 '{f.label or f.name}' 不能为空")
            if val is not None and val != "":
                if f.type == "bool" and not isinstance(val, bool):
                    raise ValueError(f"字段 '{f.label}' 必须是布尔值")
                if f.type == "number" and not isinstance(val, (int, float)):
                    raise ValueError(f"字段 '{f.label}' 必须是数字")
                result[f.name] = val
        for key, val in (raw or {}).items():
            if key in known and key not in result and val is not None and val != "":
                result[key] = val
        for key in (raw or {}):
            if key not in known:
                _log.warning(f"[devbox] unknown extra_config field '{key}' discarded")
        return result

    def list_templates(self, config: dict) -> list[dict] | None:
        try:
            from devbox import DevBox
        except ImportError:
            return None
        try:
            client = DevBox(
                api_key=config.get("api_key") or None,
                api_url=config.get("api_url") or None,
                gateway_url=config.get("gateway_url") or None,
            )
            infos = client.templates.list()
            out = []
            for ti in infos:
                def _g(o, k, d=""):
                    v = getattr(o, k, None) if not isinstance(o, dict) else o.get(k)
                    return v if v is not None else d
                out.append({
                    "template_id": str(_g(ti, "template_id") or _g(ti, "templateID")),
                    "name": str(_g(ti, "name") or ""),
                    "status": "ready",
                    "description": str(_g(ti, "build_id") or _g(ti, "buildID") or ""),
                })
            return out
        except Exception as e:
            log.warning(f"[devbox] list_templates failed: {e}")
            raise

    def list_sandboxes(self, config: dict) -> list[dict] | None:
        """列出本 Provider 的沙箱（cleanup 维护 job 用）。

        返回 None 表示「该适配器/环境不支持枚举」（SDK 未安装）；调用方
        （worker cleanup）据此判定 unsupported 并结束 job，而不是抛
        AttributeError 让 job 反复重试进死信。SDK 侧分页按 next_token 取到完。
        """
        try:
            from devbox import DevBox
        except ImportError:
            return None
        try:
            client = DevBox(
                api_key=config.get("api_key") or None,
                api_url=config.get("api_url") or None,
                gateway_url=config.get("gateway_url") or None,
            )

            def _g(o, k, d=""):
                v = getattr(o, k, None) if not isinstance(o, dict) else o.get(k)
                return v if v is not None else d

            out = []
            token = None
            for _ in range(50):          # 防御性上限：5000 箱，够清理探针残留
                page = client.sandboxes.list(limit=100, next_token=token)
                items = getattr(page, "items", None)
                if items is None:
                    items = page
                for sb in (items or []):
                    state = _g(sb, "state", "")
                    state = str(getattr(state, "value", state) or "")
                    md = _g(sb, "metadata", {}) or {}
                    out.append({
                        "sandbox_id": str(_g(sb, "sandbox_id") or _g(sb, "sandboxId")
                                          or _g(sb, "sandboxID") or _g(sb, "id") or ""),
                        "state": state.lower(),
                        "metadata": dict(md) if isinstance(md, dict) else {},
                    })
                token = getattr(page, "next_token", None)
                if not token:
                    break
            return out
        except Exception as e:  # noqa: BLE001 - 网络/鉴权错误交给 job 重试
            log.warning(f"[devbox] list_sandboxes failed: {e}")
            raise

    def health_check(self, config: dict) -> tuple:
        _cfg = config or {}
        _target = str(_cfg.get("api_url") or _cfg.get("gateway_url") or "").strip()
        if not _target:
            return (False, f"{HEALTH_FAILURE_CHECKER}: missing_config: "
                           f"api_url/gateway_url 未配置 (platform=devbox)")
        try:
            _prov = DevBoxProvider(config=_cfg)
            result = _prov.health()
            if hasattr(result, "healthy"):
                _reason = str(getattr(result, "reason", "") or "")
                return (result.healthy is True, "" if result.healthy else _reason)
            return (bool(result), "")
        except Exception as e:
            _reason = health_failure_reason(e, target_url=_target)
            log.warning(f"[devbox] health_check failed: {_reason}")
            return (False, _reason)

    def kill_sandbox(self, config: dict, sandbox_id: str) -> bool:
        try:
            _prov = DevBoxProvider(config=config)
            return bool(_prov.kill_sandbox(sandbox_id))
        except Exception as e:
            log.warning(f"[devbox] kill {sandbox_id} failed: {e}")
            return False

    def ui_schema(self):
        from .api import FormSchema, FormGroup, FormField
        return FormSchema(groups=[
            FormGroup(title="网关", fields=[
                FormField(name="gateway_url", type="text", label="Gateway URL",
                          placeholder="https://{tunnel_id}-{port}...",
                          help="仅平台返回内网域名或需走隧道时填写（支持 {tunnel_id}/{port} 占位符）；生产环境通常留空，SDK 自动使用沙箱返回的端点"),
                FormField(name="gateway_ip", type="text", label="Gateway IP",
                          help="仅 hwtunnel 隧道形态需要：将 *.devbox-s2.hwtunnel.com 解析指向该 IP"),
            ]),
            FormGroup(title="TLS", fields=[
                FormField(name="gateway_skip_tls_verify", type="bool",
                          label="跳过 TLS 验证", default=False),
            ]),
        ])

    def cleanup(self, provider_id: "int | str", workdir: str) -> None:
        pass

    def build_transport(self, sandbox, hermes_bin: str, envs: dict):
        return DevBoxTransport(sandbox, hermes_bin=hermes_bin, envs=envs)


PROVIDER = DevBoxProvider
ADAPTER = DevBoxAdapter()



class DevBoxTransport:

    _MAX_LINE = 10 * 1024 * 1024

    def __init__(self, sandbox, hermes_bin="/tmp/hermes/bin/hermes",
                 workdir="/tmp/_grape_acp", envs=None):
        self.sandbox = sandbox
        self.hermes_bin = hermes_bin
        self.workdir = workdir
        self.out_path = f"{workdir}/out.jsonl"
        self.err_path = f"{workdir}/err.log"
        self.fifo_path = f"{workdir}/acp_stdout.fifo"
        self.exit_code_path = f"{workdir}/exit_code"
        self.read_offset = 0
        self.buf = b""
        self.handle = None
        self._started = False
        self._write_lock = threading.Lock()
        self._envs = envs or {}

    def start(self):
        if self._started:
            raise RuntimeError("already started; call close() first")

        try:
            self.sandbox.run_command(
                f"rm -f {self.out_path} {self.err_path} {self.fifo_path} {self.exit_code_path} && mkdir -p {self.workdir}",
                timeout=5, background=False, merge_credentials=False,
            )

            self.sandbox.run_command(
                f"mkfifo -m 600 {self.fifo_path}",
                timeout=5, background=False, merge_credentials=False,
            )

            self.sandbox.run_command(
                f"cat {self.fifo_path} > {self.out_path} &",
                timeout=5, background=False, merge_credentials=False,
            )

            self.handle = self.sandbox.run_command(
                f"PYTHONUNBUFFERED=1 {self.hermes_bin} acp > {self.fifo_path} 2> {self.err_path}; "
                f"ec=$?; echo $ec > {self.exit_code_path}.tmp && mv {self.exit_code_path}.tmp {self.exit_code_path}",
                stdin=True,
                background=True,
                timeout=600,
                envs=self._envs,
            )

            time.sleep(0.5)
            if not self.handle.pid:
                raise RuntimeError(f"hermes acp failed to start; stderr: {self._tail_stderr()}")
            result = self.sandbox.run_command(
                f"kill -0 {self.handle.pid} 2>/dev/null && echo 1 || echo 0",
                timeout=5, background=False, merge_credentials=False,
            )
            cr = result.wait() if hasattr(result, 'wait') else result
            out = getattr(cr, 'stdout', '') or ''
            if out.strip() != "1":
                raise RuntimeError(f"hermes acp died at startup; stderr: {self._tail_stderr()}")
            self._started = True
        except Exception:
            self.close()
            raise

    def write(self, data: bytes) -> None:
        with self._write_lock:
            self.handle.send_stdin(data if isinstance(data, (bytes, str)) else str(data))

    def readline(self, timeout: float = 30.0) -> str:
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buf:
            if len(self.buf) > self._MAX_LINE:
                raise TransportClosed(f"line exceeds {self._MAX_LINE} bytes")
            chunk = self._read_new()
            if not chunk:
                if self._exited():
                    # 进程已退出：把剩余字节读干净
                    chunk = self._read_new()
                    self.buf += chunk
                    if b"\n" not in self.buf:
                        raise TransportClosed(self._tail_stderr())
                    break
                # 只有"没数据"时才判超时——静默超时可恢复
                if time.monotonic() > deadline:
                    raise TransportTimeout(
                        f"readline timeout after {timeout}s silent; "
                        f"stderr: {self._tail_stderr()}"
                    )
                time.sleep(0.5)
                continue
            self.buf += chunk
            # 有数据就重置 deadline——持续输出不超时
            deadline = time.monotonic() + timeout
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode("utf-8") + "\n"

    def _read_new(self) -> bytes:
        try:
            data = self.sandbox.read_file_bytes(self.out_path)
        except Exception:
            return b""
        if not data:
            return b""
        if self.read_offset >= len(data):
            return b""
        new_data = data[self.read_offset:]
        self.read_offset = len(data)
        return new_data

    def _exited(self) -> bool:
        try:
            return self.sandbox.file_exists(self.exit_code_path)
        except Exception:
            return False

    def _tail_stderr(self, n=2000) -> str:
        try:
            data = self.sandbox.read_file_bytes(self.err_path)
            if isinstance(data, bytes):
                text = data.decode("utf-8", errors="replace")
            else:
                text = str(data)
            return text[-n:] if len(text) > n else text
        except Exception as e:
            log.warning(f"[devbox] _tail_stderr failed: {e}")
            return ""

    def close(self):
        if self.handle:
            try:
                self.handle.close_stdin()
            except Exception:
                pass
            try:
                self.handle.kill()
            except Exception:
                pass
            self.handle = None
        try:
            self.sandbox.run_command(
                f"rm -rf {self.workdir}", timeout=5, background=False, merge_credentials=False
            )
        except Exception as _re:
            log.warning(f"[devbox] workdir cleanup failed path={self.workdir}: {_re}")
        self._started = False
        self.read_offset = 0
        self.buf = b""
