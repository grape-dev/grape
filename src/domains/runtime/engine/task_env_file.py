from __future__ import annotations

import logging
import os
import re
import secrets
import shlex
import subprocess

log = logging.getLogger(__name__)

SENSITIVE_NAME_RE = re.compile(r"KEY|PASSWORD|SECRET|TOKEN", re.IGNORECASE)

ENV_FILE_VAR = "GRAPE_TASK_ENV_FILE"

ENV_FILE_PREFIX = ".grape-task-"
ENV_FILE_SUFFIX = ".env"
ENV_FILE_GLOB = ENV_FILE_PREFIX + "*" + ENV_FILE_SUFFIX

_ENV_FILE_MODE = 0o600

_ENV_FILE_SUFFIX_BYTES = 4

_GIT_PATH_TIMEOUT_SECONDS = 5

_KEEP_IN_ENV = frozenset({"GRAPE_SESSION_TOKEN"})

_POSIX_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def is_sensitive_name(name: str) -> bool:
    return bool(SENSITIVE_NAME_RE.search(str(name or "")))


def split_task_env(env: dict | None) -> tuple[dict, dict]:
    plain: dict = {}
    sensitive: dict = {}
    for key, value in (env or {}).items():
        if (is_sensitive_name(key) and str(key) not in _KEEP_IN_ENV
                and _POSIX_NAME_RE.match(str(key))):
            sensitive[str(key)] = "" if value is None else str(value)
        else:
            plain[key] = value
    return plain, sensitive


def render_env_lines(items: dict) -> str:
    lines: list[str] = []
    for key, value in (items or {}).items():
        if not _POSIX_NAME_RE.match(str(key)):
            log.warning("task_env_file: skip non-POSIX env name %r (cannot be sourced from shell)", key)
            continue
        lines.append("export %s=%s" % (key, shlex.quote("" if value is None else str(value))))
    return "\n".join(lines) + ("\n" if lines else "")


def parse_env_lines(text: str) -> dict:
    result: dict = {}
    pending_key = None
    pending_value = ""
    for raw in (text or "").splitlines():
        if pending_key is not None:
            pending_value += "\n" + raw
            try:
                parts = shlex.split(pending_value)
            except ValueError as exc:
                if "quotation" in str(exc).lower():
                    continue
                log.warning("task_env_file: unparsable line for key %s: %s", pending_key, exc)
                pending_key, pending_value = None, ""
                continue
            result[pending_key] = " ".join(parts)
            pending_key, pending_value = None, ""
            continue
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not _POSIX_NAME_RE.match(key):
            continue
        try:
            parts = shlex.split(value)
        except ValueError as exc:
            if "quotation" in str(exc).lower():
                pending_key, pending_value = key, value
                continue
            log.warning("task_env_file: unparsable line for key %s: %s", key, exc)
            continue
        result[key] = " ".join(parts)
    if pending_key is not None:
        log.warning("task_env_file: unparsable trailing block for key %s (unclosed quote), dropped",
                    pending_key)
    return result


def _resolve_exclude_path(cwd: str) -> str:
    try:
        proc = subprocess.run(["git", "-C", cwd, "rev-parse", "--git-path", "info/exclude"],
                              capture_output=True, text=True, timeout=_GIT_PATH_TIMEOUT_SECONDS)
    except Exception as exc:
        log.warning("task_env_file: git rev-parse failed for cwd=%s: %s", cwd, exc)
        return ""
    path = (proc.stdout or "").strip()
    if not path:
        log.warning("task_env_file: git-path info/exclude empty for cwd=%s (proc rc=%s)",
                    cwd, proc.returncode)
        return ""
    if not os.path.isabs(path):
        path = os.path.join(cwd, path)
    return path


def register_git_exclude(cwd: str, patterns) -> bool:
    if not cwd:
        return False
    excl_path = _resolve_exclude_path(cwd)
    if not excl_path:
        return False
    try:
        os.makedirs(os.path.dirname(excl_path), exist_ok=True)
        existing: list[str] = []
        if os.path.isfile(excl_path):
            with open(excl_path, encoding="utf-8") as fh:
                existing = fh.read().splitlines()
        missing = [p for p in patterns if p and p not in existing]
        if not missing:
            return True
        with open(excl_path, "a", encoding="utf-8") as fh:
            fh.write("".join("\n%s\n" % p for p in missing))
        return True
    except Exception as exc:
        log.warning("task_env_file: failed to register .git/info/exclude for cwd=%s: %s",
                    cwd, exc)
        return False


def write_task_env_file(cwd: str, items: dict, suffix: str = "",
                        prefix: str = "") -> "str | None":
    if not items and not suffix and not prefix:
        return None
    content = prefix + render_env_lines(items)
    if suffix:
        content = content + ("\n" if content else "") + suffix
    if not content:
        return None
    try:
        if cwd:
            os.makedirs(cwd, exist_ok=True)
            path = os.path.join(cwd, "%s%s%s" % (ENV_FILE_PREFIX, secrets.token_hex(_ENV_FILE_SUFFIX_BYTES), ENV_FILE_SUFFIX))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _ENV_FILE_MODE)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            register_git_exclude(cwd, [ENV_FILE_GLOB])
            try:
                from src.domains.runtime.engine.session_token_env import audit_credential_file_event
                audit_credential_file_event("task_env_file_write", source="task_env_file",
                                            task_id=os.environ.get("GRAPE_TASK_ID", ""),
                                            path=path, result="ok")
            except Exception:
                pass
            return path
        import tempfile
        fd, path = tempfile.mkstemp(prefix=ENV_FILE_PREFIX, suffix=ENV_FILE_SUFFIX)
        try:
            os.write(fd, content.encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(path, _ENV_FILE_MODE)
        try:
            from src.domains.runtime.engine.session_token_env import audit_credential_file_event
            audit_credential_file_event("task_env_file_write", source="task_env_file",
                                        task_id=os.environ.get("GRAPE_TASK_ID", ""),
                                        path=path, result="ok")
        except Exception:
            pass
        return path
    except Exception as exc:
        log.warning("task_env_file: write failed (fallback to env): %s", exc)
        return None


def apply_task_env_channel(env: dict, cwd: str, items: dict) -> "str | None":
    items = dict(items or {})
    fact_src = dict(items)
    fact_src.update(env or {})
    suffix = ""
    try:
        from src.domains.runtime.engine.session_tmpdir import (
            render_session_tmpdir_guard, session_tmpdir_fact_items)
        for key, value in session_tmpdir_fact_items(fact_src).items():
            items.setdefault(key, value)
        suffix = render_session_tmpdir_guard(fact_src)
    except Exception as exc:
        log.warning("task_env_file: session tmpdir fact source failed: %s", exc)
    if not items and not suffix:
        return None
    existing = str(env.get("BASH_ENV") or "").strip()
    prefix = ""
    if suffix and existing and not os.path.basename(existing).startswith(ENV_FILE_PREFIX):
        prefix = "if [ -r %s ]; then . %s 2>/dev/null || true; fi\n" % (
            shlex.quote(existing), shlex.quote(existing))
    path = write_task_env_file(cwd, items, suffix=suffix, prefix=prefix)
    if not path:
        env.update(items)
        return None
    env[ENV_FILE_VAR] = path
    if not existing or suffix:
        env["BASH_ENV"] = path
    return path
