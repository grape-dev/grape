from __future__ import annotations

import ipaddress
import logging
import os
import time
from urllib.parse import urlparse
import threading
import shlex
from typing import Any, Iterator

from src.kernel.git_limits import resolve_clone_timeout
from src.domains.runtime.agents.common.audit import AUDIT_TEXT_MAX_LEN

from .cloud_base import (
    CloudSandboxBase, CloudProviderBase, E2BAdapterBase, ExecSession, _now_iso,
    HEALTH_FAILURE_CHECKER, health_failure_reason, health_from_probe_result,
)
from .api import TransportError, TransportTimeout, TransportClosed, coerce_provider_id
from ..types import Capability, ExecutionMode

log = logging.getLogger("devops-bot")


class CubeSandboxExecHandle:
    def __init__(self, result):
        self._result = result
        self._exit_code = getattr(result, 'exit_code', -1)
        self._stdout = getattr(result, 'stdout', '') or ''
        self._stderr = getattr(result, 'stderr', '') or getattr(result, 'error', '') or ''

    def wait(self, timeout: float | None = None):
        from src.domains.runtime.agents.sandbox.types import CommandResult
        return CommandResult(
            exit_code=self._exit_code,
            stdout=self._stdout,
            stderr=self._stderr,
        )

    def stream_stdout(self):
        return iter([])

    def send_stdin(self, data):
        pass

    def close_stdin(self):
        pass

    def kill(self):
        pass

    @property
    def pid(self):
        return None

    @property
    def exit_code(self):
        return self._exit_code


class CubeSandboxInstance(CloudSandboxBase):

    def __init__(self, *, issue_id: str, repo_key: str, user_id: int,
                 config: dict, template_id: str = "", state_reporter=None,
                 engine_type: str = "", work_branch: str = "",
                 purpose: str = "task", task_id: str = "",
                 audit=None, alert_engine=None):
        super().__init__(
            issue_id=issue_id,
            repo_key=repo_key,
            provider_name=config.get("name", "cubesandbox"),
            platform="cubesandbox",
            user_id=user_id,
            engine_type=engine_type,
            state_reporter=state_reporter,
            provider_id=coerce_provider_id(config.get("provider_id", 0)),
            task_id=task_id or "",
            audit=audit,
            alert_engine=alert_engine,
        )
        self._config = config
        self._sandbox: Any = None
        self._sandbox_id: str = ""
        self._template_id = template_id
        self._purpose = (purpose or "task").lower()
        self._task_id = task_id or ""
        self._init_envs: dict = {}
        self._repo_url: str = ""
        self._bot_token: str = ""
        self._work_branch: str = work_branch


    def _install_cert(self) -> None:
        _ca_bundle = self._config.get("_ssl_cert_path", "")
        if _ca_bundle and self._sandbox:
            self._sandbox._session.verify = _ca_bundle

    def _post_create_hook(self) -> None:
        self._install_cert()
        if not self._sandbox or self._purpose != "task":
            return
        _ready = False
        try:
            _ready = self.ensure_repo()
        except Exception as _e:
            log.error(f"[cubesandbox] repo ensure raised for {self._sandbox_id}: {_e}")
        if _ready:
            return
        if not self.kill():
            log.warning(f"[cubesandbox] repo ensure failed and kill failed "
                        f"for {self._sandbox_id} (idle reaper reaps it)")
        raise RuntimeError(
            f"cubesandbox repo ensure failed: work_branch={self._work_branch or '-'} "
            f"repo_dir={self.repo_dir or '-'} for {self._sandbox_id}"
        )

    def _post_connect_hook(self) -> None:
        self._install_cert()
        if not self._sandbox:
            return
        try:
            _dirs_ok = self._ensure_workspace_dirs()
        except Exception as _e:
            _dirs_ok = False
            log.warning(f"[cubesandbox] connect dir readiness raised "
                        f"for {self._sandbox_id}: {_e}")
        if not _dirs_ok:
            log.warning(f"[cubesandbox] connect dir readiness failed "
                        f"for {self._sandbox_id}")

    @property
    def capabilities(self) -> set:
        return {Capability.STREAMING_STDOUT, Capability.FILE_WRITE, Capability.FILE_READ}

    @property
    def credential_mode(self):
        from ..types import CredentialMode
        return CredentialMode.ENVS

    def supports_pty(self) -> bool:
        return True


    def pty_create(self, rows: int = 50, cols: int = 200,
                   cwd=None, envs=None, timeout=None):
        from cubesandbox import PtySize
        _h = self._sandbox.pty.create(
            PtySize(rows=rows, cols=cols),
            cwd=cwd,
            envs=envs or {},
            timeout=timeout,
        )
        return _CubePtySession(_h)


    def _build_egress_network(self) -> dict | None:
        _explicit = self._config.get("egress_allow_out") or None
        if isinstance(_explicit, list) and _explicit:
            return {"allow_out": [str(x) for x in _explicit]}
        try:
            import os as _os
            from urllib.parse import urlparse as _up
            _base = (self._init_envs or {}).get("GRAPE_SERVER_URL", "") or ""
            if not _base:
                _base = _os.environ.get("CLOUD_WORKER_SERVER_URL", "") or ""
            if not _base and _os.environ.get("GRAPE_SERVER_URL"):
                _base = _os.environ.get("GRAPE_SERVER_URL", "")
            if not _base:
                from src.domains.mgmt.public import get_server_base_url
                _base = get_server_base_url()
            _host = (_up(_base).hostname or "") if _base else ""
            import ipaddress as _ipa
            if _host:
                try:
                    _ipa.ip_address(_host)
                    return {"allow_out": [f"{_host}/32"]}
                except ValueError:
                    pass
        except Exception:
            pass
        return None

    def _do_create(self) -> str:
        from cubesandbox import Sandbox, Config
        from ..ledger import get_ledger, owner_tag, PROBE_TTL, TASK_TTL
        _tpl = self._template_id or self._config.get("template_id") or None
        _ttl = PROBE_TTL if self._purpose == "probe" else TASK_TTL
        _owner = owner_tag()
        _row = ""
        _lg = get_ledger()
        if _lg is not None:
            try:
                _row = _lg.create(purpose=self._purpose, task_id=self._task_id,
                                  issue_id=self.issue_id or "",
                                  repo_key=self.repo_key or "",
                                  provider_id=getattr(self, "provider_id", "") or "",
                                  platform=self.platform or "cubesandbox").get("row", "")
            except Exception as _le:
                log.warning(f"[cubesandbox] ledger create failed: {_le}")
        _metadata = {
            "grape_owner": _owner,
            "grape_purpose": self._purpose,
            "grape_task": self._task_id or "",
            "grape_row": _row or "",
        }
        cfg = Config(
            api_url=self._config.get("api_url", ""),
            api_key=self._config.get("api_key") or None,
            sandbox_domain=self._config.get("sandbox_domain", "cube.app"),
            proxy_node_ip=self._config.get("proxy_node_ip") or None,
            proxy_port=int(self._config.get("proxy_port") or 80),
            template_id=_tpl,
            timeout=int(self._config.get("timeout") or (_ttl + 60)),
            request_timeout=self._config.get("request_timeout", 30),
        )
        _effective_timeout = int(cfg.timeout) if hasattr(cfg, "timeout") else int(
            self._config.get("timeout") or (_ttl + 60))
        envs = self._init_envs or None
        _network = self._build_egress_network()
        try:
            sb = Sandbox.create(
                template=_tpl,
                envs=envs,
                config=cfg,
                network=_network,
                metadata=_metadata,
            )
        except Exception as _ce:
            if _lg is not None and _row:
                try:
                    _lg.drop_row(_row, "lost", last_error=f"create failed: {_ce}")
                except Exception:
                    pass
            raise
        self._sandbox = sb
        self._sandbox_id = sb.sandbox_id
        if _lg is not None and _row:
            try:
                _lg.bind(_row, self._sandbox_id)
            except Exception as _be:
                log.warning(f"[cubesandbox] ledger bind failed for {self._sandbox_id}: {_be}")
        log.info(f"[cubesandbox] sandbox created: {self._sandbox_id} "
                 f"purpose={self._purpose} owner={_owner} timeout={_effective_timeout}s")
        return self._sandbox_id

    def _do_connect(self, sandbox_id: str) -> None:
        import time as _t
        _start = _t.monotonic()
        try:
            from cubesandbox import Sandbox, Config
            cfg = Config(
                api_url=self._config.get("api_url", ""),
                api_key=self._config.get("api_key") or None,
                sandbox_domain=self._config.get("sandbox_domain", "cube.app"),
                proxy_node_ip=self._config.get("proxy_node_ip") or None,
                proxy_port=int(self._config.get("proxy_port") or 80),
                request_timeout=self._config.get("request_timeout", 30),
            )
            self._sandbox = Sandbox.connect(sandbox_id, config=cfg)
            self._sandbox_id = sandbox_id
            self._post_connect_hook()
            log.info(f"[cubesandbox] connect ok: sandbox={sandbox_id} "
                     f"duration_ms={int((_t.monotonic() - _start) * 1000)}")
        except Exception as e:
            log.error(f"[cubesandbox] connect failed: sandbox={sandbox_id} "
                      f"duration_ms={int((_t.monotonic() - _start) * 1000)} error={e}")
            raise

    def _do_kill(self) -> bool:
        if not self._sandbox:
            return False
        import time as _t
        _start = _t.monotonic()
        try:
            self._sandbox.kill()
            log.info(f"[cubesandbox] kill ok: sandbox={self._sandbox_id} "
                     f"duration_ms={int((_t.monotonic() - _start) * 1000)}")
            return True
        except Exception as e:
            log.error(f"[cubesandbox] kill failed: sandbox={self._sandbox_id} "
                      f"duration_ms={int((_t.monotonic() - _start) * 1000)} error={e}")
            return False

    def _do_is_running(self) -> bool:
        if not self._sandbox:
            return False
        import time as _t
        _start = _t.monotonic()
        try:
            info = self._sandbox.get_info()
            state = str(info.get("state", "")).upper() if isinstance(info, dict) else str(getattr(info, "state", "")).upper()
            log.info(f"[cubesandbox] get_info: sandbox={self._sandbox_id} state={state} "
                     f"duration_ms={int((_t.monotonic() - _start) * 1000)}")
            return state == "RUNNING"
        except Exception as e:
            log.warning(f"[cubesandbox] get_info failed: sandbox={self._sandbox_id} "
                        f"duration_ms={int((_t.monotonic() - _start) * 1000)} error={e}")
            return False

    def _do_refresh(self, duration: int | None = None) -> None:
        if self._sandbox:
            self._sandbox.set_timeout(duration or self._config.get("timeout", 3600))

    def _do_reconnect(self) -> None:
        if self._sandbox_id:
            self._do_connect(self._sandbox_id)

    def _do_run_command(self, cmd: str, envs: dict | None = None, timeout: float = 600, **kwargs) -> Any:
        if self.apply_security_gate(
                "sandbox_access", "allow",
                detail={"op": "run_command",
                        "command": (cmd or "")[:AUDIT_TEXT_MAX_LEN]}):
            raise RuntimeError("security circuit breaker tripped")
        if not self._sandbox:
            raise RuntimeError("sandbox not connected")
        import time as _t
        _start = _t.monotonic()
        _cmd_summary = (cmd[:200] + "...") if cmd and len(cmd) > 200 else (cmd or "")
        try:
            _result = self._sandbox.commands.run(cmd, envs=envs, timeout=timeout)
            log.info(f"[cubesandbox] run_command ok: sandbox={self._sandbox_id} "
                     f"cmd={_cmd_summary!r} duration_ms={int((_t.monotonic() - _start) * 1000)}")
            return _result
        except Exception as e:
            log.error(f"[cubesandbox] run_command failed: sandbox={self._sandbox_id} "
                      f"cmd={_cmd_summary!r} "
                      f"duration_ms={int((_t.monotonic() - _start) * 1000)} error={e}")
            raise

    def _run_long_command(self, cmd: str, timeout: int = 900, poll_interval: int = 15,
                          envs: dict | None = None) -> tuple[int, str]:
        import time as _time
        import uuid as _uuid
        sb = self._sandbox
        _uid = _uuid.uuid4().hex[:8]
        script_path = f"/tmp/_long_cmd_{_uid}.sh"
        marker_done = f"/tmp/_cmd_done_{_uid}"
        marker_exit = f"/tmp/_cmd_exit_{_uid}"
        log_file = f"/tmp/_cmd_{_uid}.log"

        env_exports = ""
        if envs:
            import shlex as _shlex2
            env_exports = "\n".join(f"export {k}={_shlex2.quote(str(v))}" for k, v in envs.items())
            env_exports += "\n"

        script = f"""#!/bin/bash
{env_exports}{cmd} > {log_file} 2>&1
echo $? > {marker_exit}
touch {marker_done}
"""
        sb.files.write(script_path, script)
        sb.commands.run(f"chmod +x {script_path}", timeout=5)

        sb.commands.run(f"nohup {script_path} </dev/null >/dev/null 2>&1 & echo started", timeout=10)

        max_polls = timeout // poll_interval
        for i in range(max_polls):
            _time.sleep(poll_interval)
            r = sb.commands.run(f"test -f {marker_done} && echo done || echo wait", timeout=10)
            if "done" in (r.stdout or ""):
                ec = sb.commands.run(f"cat {marker_exit}", timeout=10)
                lr = sb.commands.run(f"tail -5 {log_file}", timeout=10)
                exit_code = int(ec.stdout.strip()) if ec.stdout and ec.stdout.strip().isdigit() else -1
                _result = (exit_code, lr.stdout or "")
                for _f in (script_path, marker_done, marker_exit, log_file):
                    try:
                        sb.commands.run(f"rm -f {_f}", timeout=3)
                    except Exception:
                        pass
                return _result
            if i % 4 == 0:
                lr = sb.commands.run(f"tail -1 {log_file} 2>/dev/null", timeout=10)
                log.info(f"[cubesandbox] long command progress [{(i+1)*poll_interval}s]: {lr.stdout.strip() if lr.stdout else '...'}")

        for _f in (script_path, marker_done, marker_exit, log_file):
            try:
                sb.commands.run(f"rm -f {_f}", timeout=3)
            except Exception:
                pass
        return (-1, "timeout")

    def _do_write_file(self, path: str, data: str | bytes) -> None:
        if self._sandbox:
            self._sandbox.files.write(path, data)

    def _do_read_file(self, path: str) -> str:
        if not self._sandbox:
            return ""
        return self._sandbox.files.read(path)


    def read_file(self, path: str) -> str:
        if self.apply_security_gate(
                "sandbox_access", "allow", path=str(path),
                detail={"op": "read_file"}):
            return ""
        return self._do_read_file(path)

    def read_file_bytes(self, path: str) -> bytes:
        if not self._sandbox:
            return b""
        try:
            return bytes(self._sandbox.files.read(path, format="bytes"))
        except TypeError:
            text = self._sandbox.files.read(path)
            return text.encode("utf-8") if isinstance(text, str) else bytes(text)

    def file_exists(self, path: str) -> bool:
        if self._sandbox:
            return self._sandbox.files.exists(path)
        return False

    def list_files(self, path: str) -> list:
        if self._sandbox:
            return self._sandbox.files.list(path)
        return []

    def run_command(self, cmd: str, envs: dict | None = None, timeout: float = 600,
                    background: bool = False, merge_credentials: bool = True, **kwargs) -> Any:
        if merge_credentials:
            _merged_envs = dict(self._credentials or {})
            if self._init_envs:
                _merged_envs.update(self._init_envs)
            if envs:
                _merged_envs.update(envs)
        else:
            _merged_envs = envs or {}
        result = self._do_run_command(cmd, envs=_merged_envs, timeout=timeout)
        return CubeSandboxExecHandle(result)


    def is_active(self) -> bool:
        return self._sandbox is not None and self._do_is_running()

    def cleanup(self) -> None:
        if self._sandbox:
            try:
                self._sandbox.close()
            except Exception as _ce:
                log.warning(f"[cubesandbox] cleanup close failed: {_ce}")
            self._sandbox = None
        super().cleanup()


    def configure_repo(self, *, repo_url, bot_token, work_branch, username=""):
        super().configure_repo(
            repo_url=repo_url, bot_token=bot_token,
            work_branch=work_branch, username=username,
        )
        if self._sandbox and not self.ensure_repo():
            raise RuntimeError(
                f"cubesandbox repo ensure failed: work_branch={self._work_branch or '-'} "
                f"repo_dir={self.repo_dir or '-'} for {self._sandbox_id}"
            )

    @property
    def repo_dir(self):
        return getattr(self, "_REPO_DIR", "")

    @property
    def skill_dir(self):
        return getattr(self, "_SKILL_DIR", "")

    @property
    def asset_dir(self):
        return getattr(self, "_ASSET_DIR", "")

    @property
    def project_info_dir(self):
        return getattr(self, "_PROJECT_INFO_DIR", "")

    @property
    def knowledge_dir(self):
        return getattr(self, "_KNOWLEDGE_DIR", "")

    def upload_skill(self, obs_url: str) -> None:
        if not self._sandbox or not obs_url:
            return
        if not self._ensure_workspace_dirs():
            raise RuntimeError("upload_skill failed: workspace dirs unavailable")
        from ._skill_upload import sanitize_skill_upload_error, skill_upload_shell_command
        _skill_dir = self._SKILL_DIR
        _tmp_zip = "/tmp/skill.zip"
        r = self.run_cmd(
            skill_upload_shell_command(
                obs_url=obs_url, tmp_zip=_tmp_zip, skill_dir=_skill_dir),
            timeout=60,
        )
        _ec = r[0] if isinstance(r, tuple) else getattr(r, "exit_code", -1)
        if _ec != 0:
            _out = r[1] if isinstance(r, tuple) else getattr(r, "stdout", "")
            raise RuntimeError(
                "upload_skill failed "
                + sanitize_skill_upload_error(obs_url, _ec, _out))
        self._SKILL_DIR = _skill_dir
        log.info(f"[cubesandbox] skill zip downloaded for {self._sandbox_id}")

    @property
    def supports_long_cmd(self) -> bool:
        return True

    @property
    def needs_entry_point_wrapper(self) -> bool:
        return False


    def check_environment(self) -> None:
        pass

    def run_cmd(self, cmd: str, timeout: int = 60, envs: dict | None = None) -> tuple[int, str]:
        if self.apply_security_gate(
                "sandbox_access", "allow",
                detail={"op": "run_cmd",
                        "command": (cmd or "")[:AUDIT_TEXT_MAX_LEN]}):
            return (-1, "security circuit breaker tripped")
        r = self._sandbox.commands.run(cmd, envs=envs, timeout=timeout)
        return (getattr(r, "exit_code", -1), getattr(r, "stdout", "") or "")

    def run_long_cmd(self, cmd: str, timeout: int, envs: dict | None = None) -> tuple[int, str]:
        if self.apply_security_gate(
                "sandbox_access", "allow",
                detail={"op": "run_long_cmd",
                        "command": (cmd or "")[:AUDIT_TEXT_MAX_LEN]}):
            return (-1, "security circuit breaker tripped")
        return self._run_long_command(cmd, timeout=timeout, envs=envs)

    def write_file(self, path: str, content: str | bytes) -> None:
        if self.apply_security_gate(
                "sandbox_access", "allow", path=str(path),
                detail={"op": "write_file"}):
            return None
        self._sandbox.files.write(path, content)

    def get_home(self) -> str:
        _ec, _out = self.run_cmd("echo $HOME", timeout=5)
        return _out.strip() or "/root"

    def _ensure_workspace_dirs(self) -> bool:
        if getattr(self, "_REPO_DIR", "") and getattr(self, "_SKILL_DIR", ""):
            return True
        from src.domains.runtime.agents.materializer.asset_paths import (
            REPO_DIR, ASSET_ROOT_DIR, SKILLS_DIR, PROJECT_INFO_DIR, KNOWLEDGE_DIR,
        )
        _ec, _out = self.run_cmd(
            f"mkdir -p {ASSET_ROOT_DIR} {SKILLS_DIR} {PROJECT_INFO_DIR} {KNOWLEDGE_DIR} {REPO_DIR} 2>&1",
            timeout=10,
        )
        if _ec != 0:
            log.error(
                f"[cubesandbox] workspace dirs ensure failed exit={_ec} "
                f"output={(_out or '')[:200]} for {self._sandbox_id}"
            )
            return False
        self._REPO_DIR = REPO_DIR
        self._ASSET_DIR = ASSET_ROOT_DIR
        self._SKILL_DIR = SKILLS_DIR
        self._PROJECT_INFO_DIR = PROJECT_INFO_DIR
        self._KNOWLEDGE_DIR = KNOWLEDGE_DIR
        log.info(
            f"[cubesandbox] workspace dirs ensured: repo_dir={REPO_DIR} "
            f"asset_root={ASSET_ROOT_DIR} for {self._sandbox_id}"
        )
        return True

    def _is_repo_cloned(self) -> bool:
        if not self._sandbox:
            return False
        from src.domains.runtime.agents.materializer.asset_paths import REPO_DIR
        _ec, _out = self.run_cmd(f"test -d {REPO_DIR}/.git 2>&1 && echo yes || echo no", timeout=5)
        return "yes" in (_out or "")

    def repo_state(self) -> str:
        if not self._sandbox:
            return "unknown"
        try:
            return "cloned" if self._is_repo_cloned() else "empty"
        except Exception as _e:
            log.warning(f"[cubesandbox] repo state probe failed: {_e}")
            return "unknown"

    def _prepare_empty_repo_dir(self) -> bool:
        from src.domains.runtime.agents.materializer.asset_paths import (
            REPO_DIR, ASSET_ROOT_DIR, LEGACY_REPO_ASSET_DIRS,
        )
        from .migration_scripts import MIGRATE_LEGACY_ASSETS_SH
        _pairs = " ".join(
            f"{old}:{new}" for old, new in LEGACY_REPO_ASSET_DIRS.items()
        )
        _script = (
            f"sh -c {shlex.quote(MIGRATE_LEGACY_ASSETS_SH)} -- "
            f"{REPO_DIR} {ASSET_ROOT_DIR} {_pairs}"
        )
        _ec, _out = self.run_cmd(_script, timeout=_REPO_MIGRATE_TIMEOUT_S)
        if _ec != 0:
            log.error(
                f"[cubesandbox] legacy asset migration failed exit={_ec} "
                f"timeout={_REPO_MIGRATE_TIMEOUT_S}s "
                f"output={(_out or '')[:200]} for {self._sandbox_id}"
            )
            return False
        return True


    def _ensure_work_branch(self) -> bool:
        from src.domains.runtime.agents.materializer.asset_paths import REPO_DIR
        if not self._work_branch:
            return True
        import shlex as _shlex
        _branch = _shlex.quote(self._work_branch)
        _ec, _out = self.run_cmd(
            f"git -C {REPO_DIR} rev-parse --abbrev-ref HEAD 2>&1", timeout=10)
        if _ec == 0 and (_out or "").strip() == self._work_branch:
            return True
        _ec, _out = self.run_cmd(
            f"git -C {REPO_DIR} checkout {_branch} 2>&1",
            timeout=_REPO_CHECKOUT_TIMEOUT_S)
        if _ec != 0:
            _ec, _out = self.run_cmd(
                f"git -C {REPO_DIR} switch {_branch} 2>&1",
                timeout=_REPO_CHECKOUT_TIMEOUT_S)
        if _ec != 0:
            log.error(
                f"[cubesandbox] ensure work branch failed: branch={self._work_branch} "
                f"exit={_ec} timeout={_REPO_CHECKOUT_TIMEOUT_S}s "
                f"output={(_out or '')[:200]} for {self._sandbox_id}")
            return False
        return True


    def _clone_repo(self) -> bool:
        from src.domains.runtime.agents.materializer.asset_paths import REPO_DIR
        if not self._sandbox or not self._repo_url or not self._bot_token:
            return False
        import shlex as _shlex
        _askpass = ('#!/bin/sh\ncase "$1" in\nUsername*) echo "$GIT_BOT_USERNAME";; \n'
                    'Password*) echo "$GIT_BOT_TOKEN";; \nesac\n')
        self._sandbox.files.write("/tmp/_git_askpass.sh", _askpass)
        self.run_cmd("chmod +x /tmp/_git_askpass.sh", timeout=5)
        _branch_arg = f"-b {_shlex.quote(self._work_branch)}" if self._work_branch else ""
        _ec, _out = self.run_cmd(
            f"GIT_ASKPASS=/tmp/_git_askpass.sh git clone --depth 1 {_branch_arg} "
            f"{_shlex.quote(self._repo_url)} {REPO_DIR} 2>&1",
            timeout=resolve_clone_timeout(),
            envs={
                "GIT_BOT_TOKEN": self._bot_token,
                "GIT_BOT_USERNAME": getattr(self, "_clone_username", "") or "bot",
            },
        )
        if _ec != 0:
            log.error(
                f"[cubesandbox] git clone failed exit={_ec} output={(_out or '')[:200]}")
            return False
        log.info(f"[cubesandbox] repo cloned for {self._sandbox_id}")
        return True


    def ensure_repo(self, *, clone: bool = False) -> bool:
        if not self._sandbox:
            return False
        if not self._ensure_workspace_dirs():
            return False
        if self._is_repo_cloned():
            return self._ensure_work_branch()
        if not self._prepare_empty_repo_dir():
            return False
        if not clone:
            return True
        if not self._clone_repo():
            return False
        return self._ensure_work_branch() and self._is_repo_cloned()

    def send_stdin(self, data: str | bytes) -> None:
        raise NotImplementedError("cubesandbox does not support interactive stdin")

    def close_stdin(self) -> None:
        pass

    def __enter__(self):
        return super().__enter__()

    def __exit__(self, *args) -> None:
        super().__exit__(*args)


class CubeSandboxProvider(CloudProviderBase):

    name = "cubesandbox"
    provider_name = "cubesandbox"
    execution_mode = ExecutionMode.CLOUD_SDK

    def __init__(self, *, audit=None, credential=None, alert_engine=None,
                 config: dict | None = None):
        super().__init__(audit=audit, credential=credential, alert_engine=alert_engine)
        self._config = config or self._load_config()
        from src.domains.runtime.agents.sandbox.backends.api import cert_artifact_key
        _artifact_key = cert_artifact_key(self._config.get("provider_id", 0), self._config)
        _ca_bundle = ""
        if self._config.get("ssl_cert_content"):
            if _artifact_key:
                _ca_bundle = f"/var/lib/grape/cloud-worker/cube-rootCA-{_artifact_key}.pem"
            else:
                _ca_bundle = "/var/lib/grape/cloud-worker/cube-rootCA.pem"
            if not os.path.isfile(_ca_bundle):
                log.warning(f"[cubesandbox] ssl_cert file not materialized yet at {_ca_bundle}, SSL may fail")
        elif self._config.get("ssl_cert_file"):
            _ca_bundle = self._config.get("ssl_cert_file")
        if _ca_bundle:
            self._config["_ssl_cert_path"] = _ca_bundle

    @staticmethod
    def _load_config() -> dict:
        import json
        from pathlib import Path
        for p in [
            Path("configs/cubesandbox-config.json"),
            Path.home() / "grape" / "configs" / "cubesandbox-config.json",
            Path(__file__).resolve().parent.parent.parent.parent.parent / "configs" / "cubesandbox-config.json",
        ]:
            if p.is_file():
                with open(p, encoding="utf-8") as f:
                    log.info(f"[cubesandbox] config loaded from {p}")
                    return json.load(f)
        log.warning("[cubesandbox] config not found, using defaults")
        return {}

    def is_configured(self) -> bool:
        return bool(self._config.get("api_url"))

    def _health_target(self) -> str:
        return str(self._config.get("api_url") or "").strip()

    def _do_health_check(self):
        _api_url = self._health_target()
        if not _api_url:
            return (False, f"{HEALTH_FAILURE_CHECKER}: missing_config: "
                           f"api_url/endpoint 未配置 (platform=cubesandbox)")
        try:
            from cubesandbox import Sandbox, Config
        except ImportError as e:
            log.warning(f"[cubesandbox] health check SDK unavailable: {e}")
            return (False, health_failure_reason(e, target_url=_api_url))
        try:
            cfg = Config(
                api_url=_api_url,
                api_key=self._config.get("api_key") or None,
                sandbox_domain=self._config.get("sandbox_domain", "cube.app"),
                proxy_node_ip=self._config.get("proxy_node_ip") or None,
                proxy_port=int(self._config.get("proxy_port") or 80),
                request_timeout=3,
            )
            result = Sandbox.health(config=cfg)
        except Exception as e:
            _reason = health_failure_reason(e, target_url=_api_url)
            log.warning(f"[cubesandbox] health check failed: {_reason}")
            return (False, _reason)
        return health_from_probe_result(result, target_url=_api_url)

    def create_sandbox(self, cwd="", exec_backend="", task_id="", runtime_id=None, template_id="", **kwargs) -> CubeSandboxInstance:
        issue_id = kwargs.get("issue_id", task_id)
        repo_key = kwargs.get("repo_key", "")
        user_id = kwargs.get("user_id", 0)
        inst = CubeSandboxInstance(
            issue_id=issue_id,
            repo_key=repo_key,
            user_id=user_id,
            config=self._config,
            template_id=template_id or self._config.get("template_id", ""),
            state_reporter=kwargs.get("state_reporter"),
            engine_type=kwargs.get("engine_type", ""),
            purpose=kwargs.get("purpose", "task"),
            task_id=kwargs.get("task_id", "") or task_id,
            audit=self._audit,
            alert_engine=self._alert_engine,
        )
        return inst

    def connect_sandbox(self, sandbox_id: str, issue_id: str = "", repo_key: str = "") -> CubeSandboxInstance:
        import time as _t
        _start = _t.monotonic()
        try:
            inst = CubeSandboxInstance(
                issue_id=issue_id,
                repo_key=repo_key,
                user_id=0,
                config=self._config,
                audit=self._audit,
                alert_engine=self._alert_engine,
            )
            inst._sandbox_id = sandbox_id
            inst._do_connect(sandbox_id)
            self._audit_external_call("connect_sandbox", issue_id, "allow",
                                      int((_t.monotonic() - _start) * 1000),
                                      {"sandbox_id": sandbox_id})
            return inst
        except Exception as e:
            self._audit_external_call("connect_sandbox", issue_id, "deny",
                                      int((_t.monotonic() - _start) * 1000),
                                      {"sandbox_id": sandbox_id, "error": str(e)[:200]})
            raise

    def _do_kill_sandbox(self, sandbox_id: str) -> bool:
        import time as _t
        _start = _t.monotonic()
        try:
            from cubesandbox import Sandbox, Config
            cfg = Config(
                api_url=self._config.get("api_url", ""),
                api_key=self._config.get("api_key") or None,
                sandbox_domain=self._config.get("sandbox_domain", "cube.app"),
                proxy_node_ip=self._config.get("proxy_node_ip") or None,
                proxy_port=int(self._config.get("proxy_port") or 80),
                request_timeout=10,
            )
            sb = Sandbox.connect(sandbox_id, config=cfg)
            info = sb.get_info()
            state = str(info.get("state", "")).upper() if isinstance(info, dict) else str(getattr(info, "state", "")).upper()
            if state in ("STOPPED", "KILLED", "EXPIRED", "DELETED", "PAUSED"):
                log.info(f"[cubesandbox] kill_sandbox: {sandbox_id} already {state}")
                self._audit_external_call("kill_sandbox", sandbox_id, "stopped",
                                          int((_t.monotonic() - _start) * 1000),
                                          {"sandbox_id": sandbox_id, "state": state})
                return True
            sb.kill()
            self._audit_external_call("kill_sandbox", sandbox_id, "allow",
                                      int((_t.monotonic() - _start) * 1000),
                                      {"sandbox_id": sandbox_id})
            return True
        except Exception as e:
            self._audit_external_call("kill_sandbox", sandbox_id, "deny",
                                      int((_t.monotonic() - _start) * 1000),
                                      {"sandbox_id": sandbox_id, "error": str(e)[:200]})
            raise


def _repo_timeout_s(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except Exception:
        return default


_REPO_MIGRATE_TIMEOUT_S = _repo_timeout_s(
    "GRAPE_SANDBOX_REPO_MIGRATE_TIMEOUT_S", 15)
_REPO_CHECKOUT_TIMEOUT_S = _repo_timeout_s(
    "GRAPE_SANDBOX_REPO_CHECKOUT_TIMEOUT_S", 30)

class CubeSandboxAdapter(E2BAdapterBase):
    platform = "cubesandbox"
    display_name = "CubeSandbox"
    priority = 50
    is_cloud = True
    materializes_repo = False

    MANIFEST = {
        "platform": "cubesandbox",
        "display_name": "CubeSandbox",
        "capabilities": ["create", "kill", "exec", "pty", "file_io",
                         "list_templates", "health_check", "egress_control",
                         "probe_engines"],
        "config_schema": None,
        "sdk": {"package": "cubesandbox>=0.7", "lazy": True},
        "priority": 50,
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
        "ssl_cert_content", "sandbox_domain", "proxy_node_ip", "proxy_port",
        "timeout", "request_timeout",
        "grape_server_url", "grape_cli_token",
        "egress_allow_out",
        "sandbox_server_url",
    }

    def build_provider(self, *, audit, credential, seccomp, alert_engine, config):
        return CubeSandboxProvider(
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
        if "ssl_cert_file" in extra:
            try:
                with open(extra["ssl_cert_file"], "r", encoding="utf-8") as f:
                    extra["ssl_cert_content"] = f.read()
                del extra["ssl_cert_file"]
            except Exception:
                pass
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
            "platform": db_row.get("platform", "cubesandbox"),
            "name": db_row.get("name", "cubesandbox"),
            "api_url": db_row.get("endpoint", ""),
            "api_key": db_row.get("api_key", ""),
            "max_sandboxes": db_row.get("max_sandboxes", 10),
            "provider_id": coerce_provider_id(db_row.get("provider_id", 0) or db_row.get("id", 0)),
        }
        cfg.update(_extra)
        for key in list(cfg.keys()):
            if key not in known:
                _log.warning(f"[cubesandbox] unknown field '{key}' in db config, discarding")
                del cfg[key]
        return cfg

    def prepare_artifacts(self, config, workdir: str, provider_id: "int | str") -> None:
        cert_content = config.get("ssl_cert_content", "")
        if not cert_content:
            return
        cert_path = os.path.join(workdir, f"cube-rootCA-{provider_id}.pem")
        try:
            os.makedirs(workdir, exist_ok=True)
            old_umask = os.umask(0o077)
            try:
                with open(cert_path, "w", encoding="utf-8") as f:
                    f.write(cert_content)
                os.chmod(cert_path, 0o600)
            finally:
                os.umask(old_umask)
            config["_ssl_cert_path"] = cert_path
            log.info(f"[cubesandbox] ssl_cert materialized to {cert_path} for provider_id={provider_id}")
        except Exception as e:
            log.warning(f"[cubesandbox] ssl_cert materialize failed for provider_id={provider_id}: {e}")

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
                _log.warning(f"[cubesandbox] unknown extra_config field '{key}' discarded")
        self._validate_proxy_fields(result)
        return result

    @staticmethod
    def _validate_proxy_fields(result: dict) -> None:
        proxy = str(result.get("proxy_node_ip") or "").strip()
        if proxy:
            if "://" in proxy or any(ch in proxy for ch in ("/", "?", "#")):
                raise ValueError("CubeProxy 地址只填 IP 或域名，不要带协议或路径")
            if any(ch.isspace() for ch in proxy):
                raise ValueError("CubeProxy 地址不能包含空格")
            try:
                ipaddress.ip_address(proxy)
            except ValueError:
                if not CubeSandboxAdapter._is_valid_hostname(proxy):
                    raise ValueError("CubeProxy 地址不是合法 IP 或域名")
            result["proxy_node_ip"] = proxy
        domain = str(result.get("sandbox_domain") or "").strip().rstrip(".")
        if domain:
            if "://" in domain or any(ch in domain for ch in ("/", "?", "#")):
                raise ValueError("沙箱域名不要带协议或路径")
            if not CubeSandboxAdapter._is_valid_hostname(domain):
                raise ValueError("沙箱域名不是合法域名")
            result["sandbox_domain"] = domain
        if result.get("proxy_port") not in (None, ""):
            port = int(result["proxy_port"])
            if port < 1 or port > 65535:
                raise ValueError("CubeProxy 端口必须在 1~65535")
            result["proxy_port"] = port

    @staticmethod
    def _is_valid_hostname(value: str) -> bool:
        import re
        if not value or len(value) > 253:
            return False
        labels = value.split(".")
        if any(not label or len(label) > 63 for label in labels):
            return False
        return all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", label) for label in labels)

    def health_check(self, config: dict) -> tuple:
        _cfg = config or {}
        _api_url = str(_cfg.get("api_url") or "").strip()
        if not _api_url:
            return (False, f"{HEALTH_FAILURE_CHECKER}: missing_config: "
                           f"api_url/endpoint 未配置 (platform=cubesandbox)")
        try:
            _prov = CubeSandboxProvider(config=_cfg)
            result = _prov.health()
            if hasattr(result, "healthy"):
                _reason = str(getattr(result, "reason", "") or "")
                return (result.healthy is True, "" if result.healthy else _reason)
            return (bool(result), "")
        except Exception as e:
            _reason = health_failure_reason(e, target_url=_api_url)
            log.warning(f"[cubesandbox] health_check failed: {_reason}")
            return (False, _reason)

    def list_templates(self, config: dict) -> list[dict] | None:
        try:
            from cubesandbox import Config, Template
            cfg = Config(
                api_url=config.get("api_url", ""),
                api_key=config.get("api_key") or None,
                sandbox_domain=config.get("sandbox_domain", "cube.app"),
                proxy_node_ip=config.get("proxy_node_ip") or None,
                proxy_port=int(config.get("proxy_port") or 80),
                request_timeout=int(config.get("request_timeout", 10)),
            )
            infos = Template.list(config=cfg)
            out = []
            for ti in infos:
                def _g(o, k, d=""):
                    v = getattr(o, k, None) if not isinstance(o, dict) else o.get(k)
                    return v if v is not None else d
                out.append({
                    "template_id": str(_g(ti, "template_id") or _g(ti, "templateID")),
                    "name": str(_g(ti, "name") or ""),
                    "status": str(_g(ti, "status") or "").lower(),
                    "description": str(_g(ti, "image_info") or ""),
                })
            return out
        except ImportError:
            return None

    def list_sandboxes(self, config: dict) -> list[dict] | None:
        try:
            from cubesandbox import Config, Sandbox
            cfg = Config(
                api_url=config.get("api_url", ""),
                api_key=config.get("api_key") or None,
                sandbox_domain=config.get("sandbox_domain", "cube.app"),
                proxy_node_ip=config.get("proxy_node_ip") or None,
                proxy_port=int(config.get("proxy_port") or 80),
                request_timeout=int(
                    os.environ.get("CUBESANDBOX_LIST_TIMEOUT_S")
                    or config.get("request_timeout") or 20),
            )
            items = Sandbox.list(cfg)
            if not isinstance(items, list):
                items = (items or {}).get("sandboxes") or []
            out = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                _sid = it.get("sandboxID") or it.get("sandbox_id") or ""
                if not _sid:
                    continue
                _md = dict(it.get("metadata") or {})
                out.append({
                    "sandbox_id": str(_sid),
                    "state": str(it.get("state") or "").lower(),
                    "metadata": _md,
                    "template_id": str(it.get("templateID") or it.get("template_id")
                                       or _md.get("grape_template_id") or _md.get("template_id") or ""),
                    "template_name": str(it.get("templateName") or it.get("template_name")
                                         or it.get("templateAlias") or it.get("alias")
                                         or _md.get("grape_template_name") or ""),
                    "engine_type": str(it.get("engineType") or it.get("engine_type")
                                       or _md.get("grape_engine_type") or ""),
                })
            return out
        except ImportError:
            return None
        except Exception as e:
            log.warning(f"[cubesandbox] list_sandboxes failed: {e}")
            raise

    def sandbox_metadata(self, config: dict, sandbox_id: str) -> dict | None:
        try:
            from cubesandbox import Config, Sandbox
            cfg = Config(
                api_url=config.get("api_url", ""),
                api_key=config.get("api_key") or None,
                sandbox_domain=config.get("sandbox_domain", "cube.app"),
                request_timeout=int(config.get("request_timeout", 10)),
            )
            info = Sandbox.connect(sandbox_id, config=cfg).get_info()
            _md = getattr(info, "metadata", None)
            if _md is None:
                _md = (info or {}).get("metadata") if isinstance(info, dict) else None
            return dict(_md or {})
        except ImportError:
            return None
        except Exception as e:
            _msg = str(e).lower()
            if "404" in _msg or "not found" in _msg or "does not exist" in _msg:
                return None
            log.debug(f"[cubesandbox] sandbox_metadata {sandbox_id} failed: {e}")
            return None

    def kill_sandbox(self, config: dict, sandbox_id: str) -> bool:
        try:
            _prov = CubeSandboxProvider(config=config)
            return bool(_prov.kill_sandbox(sandbox_id))
        except Exception as e:
            log.warning(f"[cubesandbox] kill {sandbox_id} failed: {e}")
            return False

    def ui_schema(self):
        from .api import FormSchema, FormGroup, FormField
        return FormSchema(groups=[
            FormGroup(title="SSL", fields=[
                FormField(name="ssl_cert_content", type="textarea",
                          label="SSL 证书 (PEM)", help="粘贴 CA 证书内容",
                          placeholder="-----BEGIN CERTIFICATE-----"),
            ]),
            FormGroup(title="CubeProxy", fields=[
                FormField(name="sandbox_domain", type="text",
                          label="沙箱域名", default="cube.app",
                          help="沙箱访问域名，例如 cube.app 或 a.example；有通配 DNS 时必填"),
                FormField(name="proxy_node_ip", type="text",
                          label="CubeProxy 地址（IP / 域名）", default="",
                          help="无通配 DNS 时填 CubeProxy IP 或可解析的域名；有通配 DNS 时留空"),
                FormField(name="proxy_port", type="number", default=80,
                          label="CubeProxy 端口",
                          help="HTTP 数据面默认 80；当前 SDK 数据面只发 http，HTTPS 需 CubeProxy/网关终止 TLS，不能只把端口改成 443"),
            ]),
        ])

    def cleanup(self, provider_id: "int | str", workdir: str) -> None:
        from src.domains.runtime.agents.sandbox.backends.api import cert_artifact_key
        cert_path = os.path.join(workdir, f"cube-rootCA-{cert_artifact_key(provider_id, self._config)}.pem")
        try:
            os.remove(cert_path)
            log.info(f"[cubesandbox] cleaned up {cert_path}")
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning(f"[cubesandbox] cleanup {cert_path} failed: {e}")

    def build_transport(self, sandbox, hermes_bin: str, envs: dict):
        return CubeSandboxTransport(sandbox, hermes_bin=hermes_bin, envs=envs)


PROVIDER = CubeSandboxProvider
ADAPTER = CubeSandboxAdapter()



import re as _re


class _CubePtySession(ExecSession):

    def __init__(self, pty_handle):
        self._h = pty_handle

    def send_stdin(self, data):
        self._h.send_stdin(data)

    def close_stdin(self):
        closer = getattr(self._h, "close_stdin", None)
        if closer is None:
            return
        try:
            closer()
        except Exception:
            pass

    def __iter__(self):
        return iter(self._h)

    def wait(self, timeout=None):
        try:
            return int(self._h.wait() or 0)
        except Exception as e:
            m = _re.search(r'exit (?:status|code) (\d+)', str(e))
            return int(m.group(1)) if m else -1

    def kill(self):
        self._h.kill()

    @property
    def pid(self):
        return self._h.pid



class CubeSandboxTransport:

    _MAX_LINE = 10 * 1024 * 1024

    def __init__(self, sandbox, hermes_bin="hermes",
                 workdir="/tmp/_grape_acp", envs=None):
        self.sandbox = sandbox
        self.hermes_bin = hermes_bin
        self.workdir = workdir
        self.out_path = f"{workdir}/out.jsonl"
        self.err_path = f"{workdir}/err.log"
        self.fifo_path = f"{workdir}/hermes_in"
        self.exit_code_path = f"{workdir}/exit_code"
        self.bridge_path = "/tmp/bridge.py"
        self.read_offset = 0
        self.buf = b""
        self.pty_handle = None
        self._started = False
        self._write_lock = threading.Lock()
        self._envs = envs or {}

    def start(self):
        if self._started:
            raise RuntimeError("already started; call close() first")

        from pathlib import Path as _Path
        _bridge_src = (_Path(__file__).resolve().parent.parent / "wrappers" / "bridge.py")
        try:
            _bridge_code = _bridge_src.read_text(encoding="utf-8")
        except Exception as e:
            raise RuntimeError(f"bridge.py not found: {e}")
        self.sandbox.write_file(self.bridge_path, _bridge_code)

        _env_exports = " ".join(f"{k}={shlex.quote(str(v))}" for k, v in self._envs.items())

        _start_script = (
            "#!/bin/sh\n"
            f"export PATH=$PATH:/usr/local/bin:/tmp/pylibs/bin\n"
            f"export {_env_exports}\n"
            "stty raw -echo 2>/dev/null\n"
            f"D={self.workdir}\n"
            "mkdir -p $D\n"
            "rm -f $D/hermes_in $D/acp_out $D/exit_code $D/out.jsonl $D/err.log $D/bridge_rx.txt\n"
            "mkfifo $D/hermes_in $D/acp_out\n"
            "cat $D/acp_out > $D/out.jsonl &\n"
            "CPID=$!\n"
            f"PYTHONUNBUFFERED=1 {self.hermes_bin} acp < $D/hermes_in > $D/acp_out 2> $D/err.log &\n"
            "HPID=$!\n"
            "TTY_PATH=$(tty 2>/dev/null || echo /dev/tty)\n"
            f"python3 {self.bridge_path} $TTY_PATH < /dev/null &\n"
            "BPID=$!\n"
            "wait $HPID\n"
            'echo $? > $D/exit_code.tmp && mv $D/exit_code.tmp $D/exit_code\n'
            "kill $CPID 2>/dev/null\n"
            "wait $BPID 2>/dev/null\n"
        )
        self.sandbox.write_file("/tmp/start_hermes.sh", _start_script)

        try:
            _pty_envs = {k: str(v) for k, v in (self._envs or {}).items()}
            self.pty_handle = self.sandbox.pty_create(
                rows=50, cols=200,
                cwd=None,
                envs=_pty_envs,
                timeout=None,
            )
            self.pty_handle.send_stdin("sh /tmp/start_hermes.sh\n")
            time.sleep(1.0)

            _stderr = self._tail_stderr()
            if "Traceback" in _stderr or "Error" in _stderr:
                raise RuntimeError(f"hermes acp startup error; stderr: {_stderr[:500]}")

            self._started = True
            log.info("CubeSandboxTransport started (PTY + fifo bridge)")
        except Exception:
            self.close()
            raise

    def write(self, data: bytes) -> None:
        with self._write_lock:
            if isinstance(data, str):
                data = data.encode("utf-8")
            self.pty_handle.send_stdin(data)

    def readline(self, timeout: float = 30.0) -> str:
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buf:
            if len(self.buf) > self._MAX_LINE:
                raise TransportClosed(f"line exceeds {self._MAX_LINE} bytes")
            chunk = self._read_new()
            if not chunk:
                if self._exited():
                    chunk = self._read_new()
                    self.buf += chunk
                    if b"\n" not in self.buf:
                        raise TransportClosed(self._tail_stderr())
                    break
                if time.monotonic() > deadline:
                    raise TransportTimeout(
                        f"readline timeout after {timeout}s silent; "
                        f"stderr: {self._tail_stderr()}"
                    )
                time.sleep(0.5)
                continue
            self.buf += chunk
            deadline = time.monotonic() + timeout
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode("utf-8") + "\n"

    def _read_new(self) -> bytes:
        try:
            data = self.sandbox.read_file_bytes(self.out_path)
        except Exception as e:
            log.warning(f"[cubesandbox] _read_new failed: {e}")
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
            log.warning(f"[cubesandbox] _tail_stderr failed: {e}")
            return ""

    def close(self):
        if self.pty_handle:
            try:
                self.pty_handle.kill()
            except Exception:
                pass
            self.pty_handle = None
        try:
            self.sandbox.run_command(
                f"rm -rf {self.workdir}", timeout=5, background=False, merge_credentials=False
            )
        except Exception:
            pass
        self._started = False
        self.read_offset = 0
        self.buf = b""
