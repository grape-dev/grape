from __future__ import annotations

import os
import shlex

from src.domains.runtime.agents.materializer.asset_paths import REPO_DIR

from ._agentsphere_common import (
    _GIT_CRED_CONFIG_TIMEOUT_S,
    _GIT_CRED_CURL_MAX_TIME_S,
    _GIT_CRED_MKDIR_TIMEOUT_S,
    _REPO_INIT_TIMEOUT_S,
    _REPO_PROBE_TIMEOUT_S,
    _REPO_SETUP_TIMEOUT_S,
    _UPLOAD_SKILL_MAX_TIME_S,
    _UPLOAD_SKILL_RETRY,
    _UPLOAD_SKILL_TIMEOUT_S,
    AgentSphereError,
    AgentSphereRuntimeError,
    log,
)


class AgentSphereGitCredentials:
    """Sandbox git credential/askpass and git proxy resolution."""

    def __init__(self, host) -> None:
        self._host = host


    def _persist_git_credential(self, username: str, password: str) -> None:
        """Leave working git credentials for the agent inside the sandbox.

        Only proxy-mode one-shot ``gcred_`` grants are persisted; the askpass
        helper refreshes a fresh grant from the Grape credential endpoint on
        each password query, falling back to the initial grant file.
        """
        cred = str(password or "")
        if not cred.startswith("gcred_"):
            log.warning(
                "[agentsphere] skip git credential persist: only one-shot "
                "gcred_ credentials may be stored in the sandbox")
            return
        cred_dir = "/home/user/.grape"
        token_path = f"{cred_dir}/git-token"
        askpass_path = f"{cred_dir}/git-askpass.sh"
        refresh_log = f"{cred_dir}/git-credential-refresh.log"
        refresh_url = self._resolve_credential_refresh_url()
        script = self._build_git_askpass_script(
            username, token_path, refresh_log, refresh_url)
        self._write_git_credential_files(
            cred_dir, token_path, askpass_path, script, cred)


    def _resolve_credential_refresh_url(self) -> str:
        try:
            from src.kernel.repo_key import parse_repo_key
            provider, owner, repo = parse_repo_key(
                str(getattr(self._host, "repo_key", "") or ""))
            base = self._git_proxy_base()
            if base and owner and repo:
                return (
                    f"{base.rstrip('/')}/api/repos/{provider}:{owner}/{repo}"
                    "/git-credential?one_shot=true")
        except (AgentSphereError, OSError, RuntimeError, TimeoutError, ValueError) as exc:
            log.warning(
                f"[agentsphere] git credential refresh url resolve failed: {exc}")
        return ""


    def _build_git_askpass_script(self, username: str, token_path: str,
                                  refresh_log: str, refresh_url: str) -> str:
        if refresh_url:
            sed_prog = r's/.*"password"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p'
            token_env = chr(36) + "GRAPE_" + "SESSION_TOKEN"
            password_cmd = (
                '    _fresh=""\n'
                f'    if [ -n "{token_env}" ] && '
                'command -v curl >/dev/null 2>&1; then\n'
                "      _body=$(curl -fsS --max-time "
                f"{_GIT_CRED_CURL_MAX_TIME_S} -H "
                f'"Authorization: Bearer {token_env}" '
                f"{shlex.quote(refresh_url)} 2>/dev/null)\n"
                '      if [ -n "$_body" ]; then\n'
                '        _fresh=$(printf "%s" "$_body" | sed -n \''
                + sed_prog +
                "')\n"
                '      fi\n'
                '    fi\n'
                '    if [ -n "$_fresh" ]; then echo "$_fresh"; '
                f"else {{ echo \"$(date -u +%FT%TZ 2>/dev/null || echo now) "
                f"refresh failed; using initial grant\" >> {shlex.quote(refresh_log)}; "
                "} 2>/dev/null || true; "
                f"cat {shlex.quote(token_path)}; fi ;;\n"
            )
        else:
            password_cmd = f"    cat {shlex.quote(token_path)} ;;\n"
        return (
            "#!/bin/sh\n"
            "case \"$1\" in\n"
            f"  Username*) echo {shlex.quote(username or 'bot')} ;;\n"
            "  Password*)\n"
            + password_cmd +
            "esac\n"
        )


    def _write_git_credential_files(self, cred_dir: str, token_path: str,
                                    askpass_path: str, script: str,
                                    cred: str) -> None:
        _ec, _out = self._host.run_cmd(
            f"mkdir -p {shlex.quote(cred_dir)} && chmod 700 {shlex.quote(cred_dir)}",
            timeout=_GIT_CRED_MKDIR_TIMEOUT_S)
        if _ec != 0:
            log.error(
                f"[agentsphere] git credential dir setup failed exit={_ec} "
                f"output={(_out or '')[:200]}")
            raise AgentSphereRuntimeError(
                f"git_credential_dir_failed: exit={_ec}")
        self._host.write_file(token_path, cred)
        self._host.write_file(askpass_path, script)
        _ec, _out = self._host.run_cmd(
            f"chmod 600 {shlex.quote(token_path)} && "
            f"chmod 700 {shlex.quote(askpass_path)} && "
            f"git config --global core.askpass {shlex.quote(askpass_path)} && "
            "git config --global credential.helper '' && "
            "git config --global user.name 'Grape Bot' && "
            "git config --global user.email 'bot@grape.local'",
            timeout=_GIT_CRED_CONFIG_TIMEOUT_S)
        if _ec != 0:
            log.error(
                f"[agentsphere] git credential config failed exit={_ec} "
                f"output={(_out or '')[:200]}")
            raise AgentSphereRuntimeError(
                f"git_credential_config_failed: exit={_ec}")


    def _git_proxy_base(self) -> str:
        """Resolve the Grape Git proxy base for this sandbox.

        Provider config wins so a single provider can be pinned to a proxy,
        with the process environment as the fleet-wide default.
        """
        explicit = str(getattr(self._host, "_proxy_base", "") or "").strip()
        if explicit:
            return explicit
        cfg = getattr(self._host, "_config", None) or {}
        for key in ("git_proxy_base", "git_proxy_url"):
            val = str(cfg.get(key) or "").strip()
            if val:
                return val
        return str(os.environ.get("GRAPE_GIT_PROXY_BASE") or "").strip()


    def _ensure_git_askpass(self) -> None:
        script = (
            "#!/bin/sh\n"
            "case \"$1\" in\n"
            "  Username*) echo \"$GIT_BOT_USERNAME\" ;;\n"
            "  Password*) echo \"$GIT_BOT_TOKEN\" ;;\n"
            "esac\n"
        )
        self._host.write_file("/tmp/_grape_git_askpass.sh", script)
        _ec, _out = self._host.run_cmd(
            "chmod +x /tmp/_grape_git_askpass.sh", timeout=_REPO_SETUP_TIMEOUT_S)
        if _ec != 0:
            raise AgentSphereRuntimeError(
                f"git askpass setup failed (exit={_ec}): {_out[:200]}")



class AgentSphereSkillUploader:
    """Fetch and unpack skill archives into the sandbox workspace."""

    def __init__(self, host) -> None:
        self._host = host

    def upload_skill(self, obs_url: str) -> None:
        """Fetch a skill archive and unpack it into :attr:`skill_dir`.

        Mirrors the cube/devbox contract.  Differences are deliberate:
        ``curl -f`` so an auth/404 response fails instead of writing an error
        page into the archive, a size check, and a ``python3 -m zipfile``
        fallback for images without ``unzip``.
        """
        if self._host._sandbox is None or not obs_url:
            return
        target = shlex.quote(self._host.skill_dir)
        tmp = "/tmp/_grape_skill.zip"
        qtmp = shlex.quote(tmp)
        _ec, _out = self._host.run_cmd(
            f"set -e; mkdir -p {target}; "
            f"curl -fsSL --retry {_UPLOAD_SKILL_RETRY} --max-time {_UPLOAD_SKILL_MAX_TIME_S} {shlex.quote(obs_url)} -o {qtmp}; "
            f"test -s {qtmp}; "
            f"head -c2 {qtmp} | grep -q PK || "
            f"{{ echo 'not_a_zip: archive head is not PK'; exit 3; }}; "
            f"(unzip -oq {qtmp} -d {target} || python3 -m zipfile -e {qtmp} {target}); "
            f"rm -f {qtmp}",
            timeout=_UPLOAD_SKILL_TIMEOUT_S)
        if _ec != 0:
            _detail = (_out or "").strip()[:200]
            if "not_a_zip" in _detail:
                raise RuntimeError(
                    f"upload_skill: {obs_url[:80]} did not return a zip archive "
                    f"(auth page or redirect?)")
            raise RuntimeError(
                f"upload_skill failed (exit={_ec}): {_detail}")
        _ec2, _out2 = self._host.run_cmd(
            f"find {target} -type f | head -1 | grep -q . && echo nonempty || echo empty",
            timeout=_REPO_PROBE_TIMEOUT_S)
        if "nonempty" not in (_out2 or ""):
            raise RuntimeError(
                f"upload_skill extracted nothing into {self._host.skill_dir}")
        log.info(f"[agentsphere] skill archive unpacked for {self._host._sandbox_id}")



class AgentSphereEnvironmentChecker:
    """Preflight required and optional sandbox toolchain binaries."""

    def __init__(self, host) -> None:
        self._host = host

    def check_environment(self) -> None:
        """Preflight the toolchain the materializer and agents depend on.

        Non-fatal for optional tools, fatal for ``git``: without it the repo
        can never be materialized, so fail here instead of mid-task.
        """
        if self._host._sandbox is None:
            return
        _ec, _out = self._host.run_cmd(
            "for b in git; do command -v $b >/dev/null 2>&1 || echo missing:$b; done; "
            "for b in curl unzip bash python3; do "
            "command -v $b >/dev/null 2>&1 || echo optional:$b; done; "
            "test -w . 2>/dev/null; echo done", timeout=_REPO_INIT_TIMEOUT_S)
        text = _out or ""
        missing = [ln.split(":", 1)[1].strip()
                   for ln in text.splitlines() if ln.startswith("missing:")]
        optional = [ln.split(":", 1)[1].strip()
                    for ln in text.splitlines() if ln.startswith("optional:")]
        if optional:
            log.warning(f"[agentsphere] optional tools absent in sandbox: "
                        f"{', '.join(optional)}")
        if missing:
            raise AgentSphereRuntimeError(
                f"environment_unready: required tools missing in sandbox: "
                f"{', '.join(missing)}")



class AgentSphereWorkspaceState:
    """Workspace probes and path properties for repo_dir/skill_dir."""

    def __init__(self, host) -> None:
        self._host = host


    @property
    def repo_dir(self) -> str:
        if self._host._repo_ready:
            return REPO_DIR
        # A sandbox reattached via connect_sandbox() already carries the
        # checkout; probe once instead of reporting an empty workspace.
        if self._host._sandbox is not None and self._host._repo_probe is False:
            self._host._repo_probe = True
            try:
                self._host._repo_ready = self._is_repo_cloned()
            except (AgentSphereError, OSError, RuntimeError, TimeoutError, ValueError) as exc:
                log.warning(f"[agentsphere] repo_dir probe failed: {exc}")
        return REPO_DIR if self._host._repo_ready else ""


    @property
    def skill_dir(self) -> str:
        """Skills land next to the checkout so the agent can read them.

        The materializer falls back to ``repo_dir/.skills`` when this returns
        empty; exposing it explicitly keeps OBS-delivered skills and inline
        skill files on the same path, and ``.git/info/exclude`` keeps them out
        of the tracked tree.
        """
        return f"{REPO_DIR}/.skills"


    def _is_repo_cloned(self) -> bool:
        """Cheap probe: does the workspace already hold a git checkout?"""
        if self._host._sandbox is None:
            return False
        _ec, _out = self._host.run_cmd(
            f"test -d {shlex.quote(REPO_DIR)}/.git && echo yes || echo no",
            timeout=_REPO_PROBE_TIMEOUT_S)
        return _ec == 0 and "yes" in (_out or "")


    def repo_state(self) -> str:
        """Report workspace state for the worker's bootstrap log.

        Returning ``cloned``/``empty`` (instead of the base class default)
        lets `cloud_worker._cloud_repo_state()` distinguish a prepared
        checkout from a bare directory before the task starts.
        """
        if self._host._repo_ready:
            return "cloned"
        if self._host._sandbox is None:
            return "unknown"
        try:
            return "cloned" if self._is_repo_cloned() else "empty"
        except (AgentSphereError, OSError, RuntimeError, TimeoutError, ValueError) as exc:
            log.warning(f"[agentsphere] repo state probe failed: {exc}")
            return "unknown"

