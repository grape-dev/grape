from __future__ import annotations

import shlex
from urllib.parse import urlsplit

from src.domains.runtime.agents.materializer.asset_paths import REPO_DIR
from src.kernel.git_limits import resolve_clone_timeout

from ._agentsphere_common import (
    _REPO_CONFIG_TIMEOUT_S,
    _REPO_INIT_TIMEOUT_S,
    _REPO_SETUP_TIMEOUT_S,
    AgentSphereError,
    AgentSphereRuntimeError,
    log,
)
from ._agentsphere_repo_parts import (
    AgentSphereEnvironmentChecker,
    AgentSphereGitCredentials,
    AgentSphereSkillUploader,
    AgentSphereWorkspaceState,
)


class AgentSphereRepoManager:
    """Repository materialization orchestration; credentials/skills/env are collaborators."""

    def __init__(self, host) -> None:
        self._host = host
        self.credentials = AgentSphereGitCredentials(host)
        self.skills = AgentSphereSkillUploader(host)
        self.environment = AgentSphereEnvironmentChecker(host)
        self.workspace = AgentSphereWorkspaceState(host)


    def configure_after_base(self) -> None:
        host = self._host
        if host._sandbox is None:
            return
        if not host._repo_url:
            return
        if not host._bot_token:
            log.warning(
                "[agentsphere] repo materialization skipped: bot_token is empty "
                f"for repo={urlsplit(host._repo_url).netloc or '-'}; "
                "repo_dir will stay empty")
            return
        if not self._ensure_repo():
            raise AgentSphereRuntimeError(
                "repo_materialization_failed: AgentSphere sandbox could not "
                f"prepare {REPO_DIR!r} for {host._repo_url} "
                f"(branch={host._work_branch or '-'})"
            )
        host._repo_ready = True


    def _resolve_clone_target(self) -> tuple[str, str, str, str]:
        """Return ``(mode, url, username, password)`` for the repo fetch.

        ``mode`` is ``proxy`` when a Git proxy base **and** a repo-bound
        one-shot credential are available, else ``direct``.  The proxy keeps
        the upstream VCS token off the sandbox and lets the server enforce a
        TTL, but it needs the sandbox to reach the Grape server, so the direct
        endpoint stays the default whenever either piece is missing.
        """
        base = self.credentials._git_proxy_base()
        credential = str(getattr(self._host, "_proxy_credential", "") or "").strip()
        if not base:
            return "direct", self._host._repo_url, self._host._clone_username or "bot", self._host._bot_token
        if not credential:
            log.warning(
                "[agentsphere] git proxy base configured but no one-shot "
                "credential supplied; falling back to direct clone")
            return "direct", self._host._repo_url, self._host._clone_username or "bot", self._host._bot_token
        # Delegate path building to the canonical helper: it is repo_key
        # driven, so subgroup repositories ("gitcode:a/b/c") resolve the same
        # way as the rest of the system instead of collapsing to "b/c".
        url = ""
        try:
            from src.domains.runtime.vcs.clone_endpoint import proxy_clone_url
            rk = str(getattr(self._host, "repo_key", "") or "")
            if rk:
                url = proxy_clone_url(rk, base)
        except (AgentSphereError, OSError, RuntimeError, TimeoutError, ValueError) as exc:
            log.warning(f"[agentsphere] git proxy url resolve failed: {exc}")
        if not url:
            log.warning(
                "[agentsphere] no proxy clone url for this repo; "
                "falling back to direct clone")
            return "direct", self._host._repo_url, self._host._clone_username or "bot", self._host._bot_token
        return "proxy", url, "oauth2", credential


    def _ensure_repo(self) -> bool:
        """Create a checkout in the AgentSphere workspace without deleting
        pre-materialized Grape assets (for example `.project-info`).

        The AgentSphere images already contain `/home/user/repo`; the Grape
        materializer may have written legacy `.project-info` there before this
        method runs.  A plain `git clone` would therefore fail on a non-empty
        directory, so initialize/fetch in place instead.
        """
        if self._host._sandbox is None or not self._host._repo_url or not self._host._bot_token:
            return False
        mode, clone_url, clone_user, clone_secret = self._resolve_clone_target()
        log.info(f"[agentsphere] repo clone target={mode} "
                 f"url_host={urlsplit(clone_url).netloc or '-'}")
        qrepo = shlex.quote(REPO_DIR)
        envs = {
            "GIT_BOT_TOKEN": clone_secret,
            "GIT_BOT_USERNAME": clone_user,
            "GIT_ASKPASS": "/tmp/_grape_git_askpass.sh",
            "GIT_TERMINAL_PROMPT": "0",
        }
        branch = (self._host._work_branch or "").strip()
        try:
            if self._host._repo_ready and self.workspace._is_repo_cloned():
                log.info(f"[agentsphere] repo already materialized for "
                         f"{self._host._sandbox_id}, skipping refetch")
                return True
            self.credentials._ensure_git_askpass()
            if not self._init_repo_dir(qrepo):
                return False
            if not self._configure_repo_remote(qrepo, clone_url):
                return False
            self._write_repo_excludes(qrepo)
            if not self._fetch_and_checkout_repo(qrepo, branch, envs):
                return False
            if mode == "proxy" and str(clone_secret or "").startswith("gcred_"):
                self.credentials._persist_git_credential(clone_user, clone_secret)
            log.info(
                f"[agentsphere] repo materialized for {self._host._sandbox_id}: "
                f"{REPO_DIR} branch={branch or 'HEAD'}")
            return True
        except (AgentSphereError, OSError, RuntimeError, TimeoutError, ValueError) as exc:
            log.error(f"[agentsphere] repo materialization raised: {exc}")
            return False


    def _init_repo_dir(self, qrepo: str) -> bool:
        _ec, _out = self._host.run_cmd(
            f"mkdir -p {qrepo} && cd {qrepo} && "
            "test -d .git || git init -q",
            timeout=_REPO_INIT_TIMEOUT_S,
        )
        if _ec != 0:
            log.error(
                f"[agentsphere] git init failed exit={_ec} "
                f"output={(_out or '')[:200]}")
            return False
        _ec, _out = self._host.run_cmd(
            f"cd {qrepo} && git config user.name 'Grape Bot' && "
            "git config user.email 'bot@grape.local'",
            timeout=_REPO_CONFIG_TIMEOUT_S,
        )
        if _ec != 0:
            log.warning(
                f"[agentsphere] git identity config failed exit={_ec} "
                f"output={(_out or '')[:200]}")
        return True


    def _configure_repo_remote(self, qrepo: str, clone_url: str) -> bool:
        _ec, _out = self._host.run_cmd(
            f"cd {qrepo} && (git remote get-url origin >/dev/null 2>&1 && "
            f"git remote set-url origin {shlex.quote(clone_url)} || "
            f"git remote add origin {shlex.quote(clone_url)})",
            timeout=_REPO_CONFIG_TIMEOUT_S,
        )
        if _ec != 0:
            log.error(
                f"[agentsphere] git remote setup failed exit={_ec} "
                f"output={(_out or '')[:200]}")
            return False
        return True


    def _write_repo_excludes(self, qrepo: str) -> None:
        _ec, _out = self._host.run_cmd(
            f"cd {qrepo} && printf '\\n.project-info\\n.skills\\n"
            ".knowledge\\n' >> .git/info/exclude",
            timeout=_REPO_SETUP_TIMEOUT_S,
        )
        if _ec != 0:
            log.error(
                f"[agentsphere] repo excludes write failed exit={_ec} "
                f"output={(_out or '')[:200]}")
            raise AgentSphereRuntimeError(
                f"repo_excludes_failed: exit={_ec}")


    def _fetch_and_checkout_repo(self, qrepo: str, branch: str,
                                 envs: dict[str, str]) -> bool:
        ref = f"refs/heads/{branch}" if branch else "HEAD"
        timeout = resolve_clone_timeout()
        _ec, _out = self._host.run_cmd(
            f"cd {qrepo} && git fetch --depth 1 --no-tags "
            f"origin {shlex.quote(ref)} 2>&1",
            timeout=timeout,
            envs=envs,
        )
        if _ec != 0:
            log.error(
                f"[agentsphere] git fetch failed exit={_ec} "
                f"output={(_out or '')[:200]}")
            return False
        checkout = (
            f"git checkout -q -B {shlex.quote(branch)} FETCH_HEAD"
            if branch else "git checkout -q --detach FETCH_HEAD"
        )
        _ec, _out = self._host.run_cmd(
            f"cd {qrepo} && {checkout} 2>&1",
            timeout=timeout,
            envs=envs,
        )
        if _ec != 0:
            log.error(
                f"[agentsphere] git checkout failed exit={_ec} "
                f"output={(_out or '')[:200]}")
            return False
        return True

