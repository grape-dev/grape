from __future__ import annotations

import os
import re
import shutil
import tempfile

from src.kernel.config import log

ENV_TASK_TMPDIR = "TASK_TMPDIR"
ENV_SESSION_DIR = "SESSION_DIR"
ENV_SESSION_KEY = "GRAPE_SESSION_TMP_KEY"
ENV_FALLBACK = "GRAPE_SESSION_TMPDIR_FALLBACK"
ENV_SCOPE = "GRAPE_SESSION_TMPDIR_SCOPE"
ENV_ORIGINAL = "GRAPE_TASK_TMPDIR_ORIGINAL"
ENV_WORKSPACE = "GRAPE_SESSION_TMPDIR_WORKSPACE"
STAGING_DIR_NAME = "opencode"
WORKSPACE_TMP_DIR_NAME = ".tmp"
_MARKER_NAME = ".grape-session-tmpdir"
_PERSIST_PROBE_NAME = ".grape-session-persist-probe"
_PERSIST_EXPECT_NAME = ".grape-session-persist-expect"
_NONPERSIST_FLAG_NAME = ".grape-session-nonpersist"
_PROBE_SEEN: dict[str, str] = {}
_EXPECT_DIRS: dict[str, str] = {}
_CREATED: dict[str, str] = {}
_WORKSPACE_CREATED: set[str] = set()


def _worker_temp_root(root: str | None = None) -> str:
    if root:
        return root
    try:
        from src.domains.runtime.engine.os_adapter import temp_dir
        return temp_dir()
    except Exception:
        return tempfile.gettempdir()


def staging_base(root: str | None = None) -> str:
    return os.path.join(_worker_temp_root(root), STAGING_DIR_NAME)


def _safe_name(task_id: str) -> str:
    raw = str(task_id or "").strip()
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", raw).strip("._-")
    return safe or f"anon-{os.getpid()}"


def platform_tmpdir(task_id: str, root: str = "/tmp") -> str:
    return os.path.join(root, STAGING_DIR_NAME, _safe_name(task_id))


def workspace_tmpdir(workspace: str) -> str:
    return os.path.join(str(workspace), WORKSPACE_TMP_DIR_NAME)


def workspace_session_tmpdir(workspace: str, task_id: str) -> str:
    return os.path.join(workspace_tmpdir(workspace), _safe_name(task_id))


def inject_session_tmpdir_env(env: dict, task_id: str, *, root: str | None = None) -> dict:
    if env is None:
        env = {}
    path = platform_tmpdir(task_id, root=root or "/tmp")
    env[ENV_TASK_TMPDIR] = path
    env[ENV_SESSION_DIR] = path
    env[ENV_SESSION_KEY] = _safe_name(task_id)
    return env


def _declared_path(env: dict) -> str:
    for key in (ENV_TASK_TMPDIR, ENV_SESSION_DIR):
        val = str((env or {}).get(key) or "").strip()
        if val:
            return val
    return ""


def _try_prepare(path: str, *, private: bool = False) -> bool:
    if not path:
        return False
    try:
        os.makedirs(path, mode=0o700 if private else 0o777, exist_ok=True)
        if private:
            os.chmod(path, 0o700)
        probe = os.path.join(path, f".grape-write-probe-{os.getpid()}")
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
        marker = os.path.join(path, _MARKER_NAME)
        if not os.path.isfile(marker):
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write("issue-2225\n")
        return True
    except Exception:
        return False


def _apply_fallback(env: dict, key: str, path: str, scope: str) -> dict:
    env[ENV_TASK_TMPDIR] = path
    env[ENV_SESSION_DIR] = path
    env[ENV_SESSION_KEY] = key
    env[ENV_FALLBACK] = "0" if scope == "declared" else "1"
    env[ENV_SCOPE] = scope
    _CREATED[key] = path
    return env


def _new_probe_token() -> str:
    return f"{os.getpid()}-{os.urandom(8).hex()}"


def _try_write_persist_probe(path: str, token: str) -> bool:
    if not path or not token:
        return False
    try:
        probe = os.path.join(path, _PERSIST_PROBE_NAME)
        tmp = probe + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(token)
        os.replace(tmp, probe)
        return True
    except Exception:
        return False


def _read_persist_probe(path: str) -> str:
    try:
        with open(os.path.join(path, _PERSIST_PROBE_NAME), encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def _declared_persistent(path: str, expect_dir: str = "") -> bool:
    real = os.path.realpath(path)
    if expect_dir:
        expected = _read_expect(expect_dir)
    else:
        expected = _PROBE_SEEN.get(real, "")
    if not expected:
        token = _new_probe_token()
        if not _try_write_persist_probe(path, token):
            log.warning(
                "session tmpdir persist probe failed, keep declared path: %s "
                "(task dir, issue #6285)", path)
            return True
        if expect_dir:
            if not _write_expect(expect_dir, token):
                log.warning(
                    "session tmpdir persist expect token failed, keep declared path: %s "
                    "(task dir, issue #6285)", expect_dir)
        else:
            _PROBE_SEEN[real] = token
        return True
    if _read_persist_probe(path) == expected:
        return True
    return False


def _expect_path(expect_dir: str) -> str:
    return os.path.join(expect_dir, _PERSIST_EXPECT_NAME)


def _read_expect(expect_dir: str) -> str:
    try:
        with open(_expect_path(expect_dir), encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def _write_expect(expect_dir: str, token: str) -> bool:
    if not expect_dir or not token:
        return False
    try:
        path = _expect_path(expect_dir)
        tmp = path + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(token)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def _ensure_expect_dir(ws_tmp: str, key: str = "") -> str:
    if not ws_tmp:
        return ""
    if _try_prepare(ws_tmp, private=True):
        _WORKSPACE_CREATED.add(os.path.realpath(ws_tmp))
        if key:
            _EXPECT_DIRS[key] = ws_tmp
        return ws_tmp
    return ""


def _sandbox_tmpfs_nonpersistent(path: str) -> bool:
    if not path:
        return False
    raw = (os.environ.get("GRAPE_AGENT_SANDBOX") or "").strip().lower()
    if raw not in ("1", "true", "on", "yes"):
        return False
    try:
        real = os.path.realpath(path)
        tmp_root = os.path.realpath(tempfile.gettempdir())
        return real == tmp_root or real.startswith(tmp_root + os.sep) \
            or real.startswith("/tmp" + os.sep)
    except Exception:
        return False


def _nonpersist_flag_path(ws_tmp: str) -> str:
    return os.path.join(ws_tmp, _NONPERSIST_FLAG_NAME)


def _mark_workspace_nonpersist(ws_tmp: str, declared: str) -> None:
    try:
        with open(_nonpersist_flag_path(ws_tmp), "w", encoding="utf-8") as fh:
            fh.write(declared)
    except Exception as e:
        log.warning("session tmpdir nonpersist flag write failed %s: %s (issue #6285)",
                    ws_tmp, e)


def _workspace_marked_nonpersist(ws_tmp: str) -> bool:
    return bool(ws_tmp) and os.path.isfile(_nonpersist_flag_path(ws_tmp))


def ensure_session_tmpdir(env: dict, task_id: str, *, root: str | None = None,
                          workspace: str | None = None) -> dict:
    env = env if isinstance(env, dict) else {}
    key = _safe_name(task_id)
    declared = _declared_path(env)
    ws_tmp = workspace_session_tmpdir(workspace, key) if (declared and workspace) else ""
    if workspace:
        env[ENV_WORKSPACE] = workspace
    prior_nonpersist = _workspace_marked_nonpersist(ws_tmp)
    fallback_reason = ""

    if declared and not prior_nonpersist:
        if _sandbox_tmpfs_nonpersistent(declared):
            fallback_reason = "sandbox-tmpfs"
        elif _try_prepare(declared):
            if _declared_persistent(declared, _ensure_expect_dir(ws_tmp, key)):
                return _apply_fallback(env, key, declared, "declared")
            fallback_reason = "cleared-between-prepares"
        else:
            fallback_reason = "unusable"
    elif prior_nonpersist:
        fallback_reason = "nonpersistent-previous"

    if not declared:
        log.warning(
            "session tmpdir missing: TASK_TMPDIR/SESSION_DIR not injected, "
            "falling back to worker-local session dir (task=%s, issue #2225)", task_id)
    elif fallback_reason == "cleared-between-prepares":
        log.warning(
            "session tmpdir non-persistent: declared %s was cleared between prepares, "
            "falling back to workspace .tmp (task=%s, issue #6285)", declared, task_id)
    elif fallback_reason == "sandbox-tmpfs":
        log.warning(
            "session tmpdir non-persistent: declared %s lives on sandbox tmpfs (/tmp), "
            "falling back to workspace .tmp (task=%s, issue #6285)", declared, task_id)
    elif fallback_reason == "nonpersistent-previous":
        log.warning(
            "session tmpdir non-persistent: workspace fallback already marked for this task, "
            "keep workspace .tmp instead of declared %s (task=%s, issue #6285)",
            declared, task_id)
    else:
        log.warning(
            "session tmpdir fallback: declared %s unusable, falling back to "
            "workspace .tmp / worker-local session dir (task=%s, issue #6017)",
            declared, task_id)

    if declared and workspace:
        if _try_prepare(ws_tmp, private=True):
            _WORKSPACE_CREATED.add(os.path.realpath(ws_tmp))
            if fallback_reason in ("cleared-between-prepares", "sandbox-tmpfs"):
                _mark_workspace_nonpersist(ws_tmp, declared)
            env[ENV_ORIGINAL] = declared
            log.warning("session tmpdir fallback to workspace dir: %s (task=%s, issue #6017)",
                        ws_tmp, task_id)
            return _apply_fallback(env, key, ws_tmp, "workspace")

    local = platform_tmpdir(key, root=_worker_temp_root(root))
    if _try_prepare(local):
        if declared:
            env[ENV_ORIGINAL] = declared
        log.warning("session tmpdir fallback to worker-local dir: %s (task=%s, issue #2225)",
                    local, task_id)
        return _apply_fallback(env, key, local, "worker-local")

    try:
        fallback = tempfile.mkdtemp(prefix=f"opencode-{key}-")
    except Exception as e:
        log.error("session tmpdir mktemp failed (task=%s): %s", task_id, e)
        return env
    if _try_prepare(fallback):
        if declared:
            env[ENV_ORIGINAL] = declared
        log.warning("session tmpdir fallback to mktemp: %s (task=%s, issue #2225)",
                    fallback, task_id)
        return _apply_fallback(env, key, fallback, "mktemp")
    return env


def verify_session_tmpdir(env: dict, *, root: str | None = None,
                          workspace: str | None = None) -> dict:
    env = env if isinstance(env, dict) else {}
    key = str(env.get(ENV_SESSION_KEY) or "").strip()
    path = _declared_path(env)
    ws = str(workspace or env.get(ENV_WORKSPACE) or "").strip()
    if not (path and key and ws):
        return env
    if str(env.get(ENV_SCOPE) or "") not in ("", "declared"):
        return env
    expect_dir = workspace_session_tmpdir(ws, key)
    expected = _read_expect(expect_dir)
    if not expected:
        return env
    if _read_persist_probe(path) == expected:
        return env
    fallback = _ensure_expect_dir(expect_dir, key)
    if not fallback:
        return env
    _mark_workspace_nonpersist(fallback, path)
    env[ENV_ORIGINAL] = path
    log.warning(
        "session tmpdir non-persistent (pre-exec verify): declared %s cleared, "
        "switch to workspace %s (task=%s, issue #6285)", path, fallback, key)
    return _apply_fallback(env, key, fallback, "workspace")


def _staging_roots(root: str | None = None) -> list[str]:
    roots = {
        os.path.realpath(staging_base(root)),
        os.path.realpath(os.path.join("/tmp", STAGING_DIR_NAME)),
    }
    return [r for r in roots if r]


def is_staging_path(path: str, *, root: str | None = None) -> bool:
    if not path:
        return False
    real = os.path.realpath(path)
    if real in _WORKSPACE_CREATED:
        return True
    if (os.path.basename(os.path.dirname(real)) == WORKSPACE_TMP_DIR_NAME
            and os.path.isfile(os.path.join(real, _MARKER_NAME))):
        return True
    for base in _staging_roots(root):
        if real == base:
            return False
        if real.startswith(base + os.sep):
            return True
    tmp_root = os.path.realpath(tempfile.gettempdir())
    if os.path.dirname(real) == tmp_root and os.path.basename(real).startswith("opencode-"):
        return True
    return False


def _workspace_expect_dir(env: dict) -> str:
    ws = str((env or {}).get(ENV_WORKSPACE) or "").strip()
    key = str((env or {}).get(ENV_SESSION_KEY) or "").strip()
    if not ws or not key:
        return ""
    return workspace_session_tmpdir(ws, key)


def _remove_session_dir(path: str, *, root: str | None = None) -> bool:
    if not path:
        return False
    if not is_staging_path(path, root=root):
        log.warning("session tmpdir cleanup refused outside staging roots: %s (issue #2225)", path)
        return False
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception as e:
        log.warning("session tmpdir cleanup failed %s: %s (issue #2225)", path, e)
        return False
    _WORKSPACE_CREATED.discard(os.path.realpath(path))
    _PROBE_SEEN.pop(os.path.realpath(path), None)
    return True


def cleanup_session_tmpdir(env: dict, *, root: str | None = None) -> bool:
    env = env if isinstance(env, dict) else {}
    path = _declared_path(env)
    ws_expect = _workspace_expect_dir(env)
    cleaned = False
    if path:
        cleaned = _remove_session_dir(path, root=root) or cleaned
    if ws_expect and os.path.realpath(ws_expect) != os.path.realpath(path or ""):
        cleaned = _remove_session_dir(ws_expect, root=root) or cleaned
    _EXPECT_DIRS.pop(str(env.get(ENV_SESSION_KEY) or ""), None)
    _CREATED.pop(str(env.get(ENV_SESSION_KEY)
                    or (_safe_name(os.path.basename(path)) if path else "")), None)
    env.pop(ENV_TASK_TMPDIR, None)
    env.pop(ENV_SESSION_DIR, None)
    env.pop(ENV_SESSION_KEY, None)
    env.pop(ENV_SCOPE, None)
    env.pop(ENV_ORIGINAL, None)
    env.pop(ENV_WORKSPACE, None)
    return cleaned


def cleanup_session_tmpdir_by_key(task_id: str, *, root: str | None = None) -> bool:
    key = _safe_name(task_id)
    path = _CREATED.pop(key, None)
    ws_expect = _EXPECT_DIRS.pop(key, None)
    cleaned = False
    if path:
        cleaned = _remove_session_dir(path, root=root) or cleaned
    if ws_expect and os.path.realpath(ws_expect) != os.path.realpath(path or ""):
        cleaned = _remove_session_dir(ws_expect, root=root) or cleaned
    return cleaned
