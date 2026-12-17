from __future__ import annotations

import os
import re
import shlex
import shutil
import tempfile

from src.kernel.config import log

ENV_TASK_TMPDIR = "TASK_TMPDIR"
ENV_SESSION_DIR = "SESSION_DIR"
# 标准临时目录变量：`mktemp`、Python `tempfile`、`git` 等默认读 `TMPDIR`（Windows 读
# `TMP`/`TEMP`），只注入 TASK_TMPDIR/SESSION_DIR 时它们仍落到共享 `/tmp`，同主机并行
# 任务会用同一路径互相覆写（Issue #6896）。任务目录必须同时写进这些标准变量，隔离才生效。
ENV_TMPDIR = "TMPDIR"
ENV_TMP_WIN = "TMP"
ENV_TEMP_WIN = "TEMP"
ENV_STANDARD_TMP_KEYS = (ENV_TMPDIR, ENV_TMP_WIN, ENV_TEMP_WIN)
ENV_SESSION_KEY = "GRAPE_SESSION_TMP_KEY"
ENV_FALLBACK = "GRAPE_SESSION_TMPDIR_FALLBACK"
ENV_SCOPE = "GRAPE_SESSION_TMPDIR_SCOPE"
ENV_ORIGINAL = "GRAPE_TASK_TMPDIR_ORIGINAL"
ENV_WORKSPACE = "GRAPE_SESSION_TMPDIR_WORKSPACE"
STAGING_DIR_NAME = "opencode"
WORKSPACE_TMP_DIR_NAME = ".tmp"
_MARKER_NAME = ".grape-session-tmpdir"
# Issue #6285：跨 bash 块持久性探针。`/tmp` 可能「存在且可写」却在两次准备之间被清空，
# 仅在声明路径写标记、下次准备前校验标记，才能识别「可写但不持久」。
_PERSIST_PROBE_NAME = ".grape-session-persist-probe"
_PERSIST_EXPECT_NAME = ".grape-session-persist-expect"
_NONPERSIST_FLAG_NAME = ".grape-session-nonpersist"
# 切换原因字面量：Python（日志/回退）与 shell 复校验尾段共用同一份，避免两处判定分叉。
_REASON_CLEARED = "cleared-between-calls"
_REASON_TMPFS = "sandbox-tmpfs"
# 切换后回写到持久目录的状态文件名（与探针同目录，供外部巡检与下一次调用判读）。
_STATE_NAME = ".grape-session-tmpdir-state"
_PROBE_SEEN: dict[str, str] = {}
_EXPECT_DIRS: dict[str, str] = {}
# 本进程内已创建的会话目录（task key → 实际路径）。worker 结束清理通常直接读 env；
# direct 执行路径的 finally 可能拿不到 env，用该登记表兜底清理，避免回退 mktemp 目录泄漏。
_CREATED: dict[str, str] = {}
# Issue #6017：工作区 `<workspace>/.tmp` 回退路径。它不属于系统临时暂存根，
# 清理白名单需单独登记（真源），且交付判定已把 `.tmp/` 当平台物化产物排除。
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
    # Issue #6872：声明根取 worker 临时根（_worker_temp_root → os_adapter.temp_dir/TMPDIR），
    # 不硬编码 /tmp——否则 TMPDIR 被重定向时注入值与环境里真实临时根不一致。
    path = platform_tmpdir(task_id, root=_worker_temp_root(root))
    env[ENV_TASK_TMPDIR] = path
    env[ENV_SESSION_DIR] = path
    env[ENV_SESSION_KEY] = _safe_name(task_id)
    # 注入即登记初始决策，供跨调用事实源（任务环境文件）落盘，避免下游只看到路径而无 scope/fallback。
    env.setdefault(ENV_SCOPE, "declared")
    env.setdefault(ENV_FALLBACK, "0")
    for key in ENV_STANDARD_TMP_KEYS:
        env[key] = path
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


def _apply_fallback(env: dict, key: str, path: str, scope: str, *,
                    task_id: str = "", reason: str = "") -> dict:
    env[ENV_TASK_TMPDIR] = path
    env[ENV_SESSION_DIR] = path
    env[ENV_SESSION_KEY] = key
    for tmp_key in ENV_STANDARD_TMP_KEYS:
        env[tmp_key] = path
    env[ENV_FALLBACK] = "0" if scope == "declared" else "1"
    env[ENV_SCOPE] = scope
    _CREATED[key] = path
    if scope != "declared":
        # Issue #6872 A3：切换必须产结构化告警（task_id + 原路径 + 新路径 + 原因），
        # 不让下游 `cannot stat` 成为第一现场。
        log.warning(
            "session tmpdir switched: task_id=%s original=%s new=%s scope=%s reason=%s "
            "(issue #6872)", task_id or key, env.get(ENV_ORIGINAL) or "", path, scope,
            reason or "unclassified")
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
            fallback_reason = _REASON_TMPFS
        elif _try_prepare(declared):
            # Issue #6285：写入可写探针后再做「执行前校验」——比对工作区持久化的期望
            # 令牌与声明目录探针；不清空则保持既有优先级，清空（跨块/跨进程）则回退。
            if _declared_persistent(declared, _ensure_expect_dir(ws_tmp, key)):
                return _apply_fallback(env, key, declared, "declared", task_id=task_id)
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
    elif fallback_reason == _REASON_TMPFS:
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

    # 第二档（Issue #6017）：平台变量已注入但不可写（典型：只读卷）→ 回退到任务
    # 工作区 `.tmp`。它随 worktree 持久，保证同任务多次 bash 调用共享同一路径。
    # Issue #6285：可写但跨块被清空 / 沙箱 tmpfs 同样回退到此，并留持久标记。
    if declared and workspace:
        if _try_prepare(ws_tmp, private=True):
            _WORKSPACE_CREATED.add(os.path.realpath(ws_tmp))
            if fallback_reason in ("cleared-between-prepares", _REASON_TMPFS):
                _mark_workspace_nonpersist(ws_tmp, declared)
            env[ENV_ORIGINAL] = declared
            log.warning("session tmpdir fallback to workspace dir: %s (task=%s, issue #6017)",
                        ws_tmp, task_id)
            return _apply_fallback(env, key, ws_tmp, "workspace", task_id=task_id,
                                   reason=fallback_reason or "workspace")

    # 第三档：worker 本地确定性会话目录 `{临时目录}/opencode/{task_id}`——会话唯一
    # （不与固定名平铺文件共享），可被 sweeper 覆盖、也可按 task key 清理。
    local = platform_tmpdir(key, root=_worker_temp_root(root))
    if _try_prepare(local):
        if declared:
            env[ENV_ORIGINAL] = declared
        log.warning("session tmpdir fallback to worker-local dir: %s (task=%s, issue #2225)",
                    local, task_id)
        return _apply_fallback(env, key, local, "worker-local", task_id=task_id,
                               reason=fallback_reason or "unusable")

    # 第四档：worker 临时目录不可写时用 mkdtemp（唯一路径仍然满足并发隔离）。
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
        return _apply_fallback(env, key, fallback, "mktemp", task_id=task_id,
                               reason=fallback_reason or "unusable")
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
    return _apply_fallback(env, key, fallback, "workspace", task_id=key,
                           reason=_REASON_CLEARED)


def session_tmpdir_fact_items(env: dict) -> dict:
    """Issue #6872 A1：跨调用事实源（任务环境文件）要落盘的决策项。

    只落已决定好的路径与 scope/fallback，值必须与当次真实目录一致；调用方把它并入
    任务环境文件 items，使 shell 工具调用的 BASH_ENV 与外部巡检读到同一份决策。
    """
    env = env if isinstance(env, dict) else {}
    path = _declared_path(env)
    key = str(env.get(ENV_SESSION_KEY) or "").strip()
    if not path or not key:
        return {}
    items = {
        ENV_TASK_TMPDIR: path,
        ENV_SESSION_DIR: str(env.get(ENV_SESSION_DIR) or path),
        ENV_SESSION_KEY: key,
        ENV_SCOPE: str(env.get(ENV_SCOPE) or "declared"),
        ENV_FALLBACK: str(env.get(ENV_FALLBACK) or "0"),
    }
    ws = str(env.get(ENV_WORKSPACE) or "").strip()
    if ws:
        items[ENV_WORKSPACE] = ws
    original = str(env.get(ENV_ORIGINAL) or "").strip()
    if original:
        items[ENV_ORIGINAL] = original
    return items


def render_session_tmpdir_guard(env: dict) -> str:
    """Issue #6872 A2/A3/A5：供任务环境文件（BASH_ENV）在**每次** shell 工具调用前复校验。

    执行准备阶段的 verify 只跑一次；跨 bash 块的私有 tmpfs / 每次调用新命名空间要
    在每个调用进程内部重新识别，才能发现声明目录消失并切到工作区持久目录。这里渲染一段
    POSIX sh：用持久探针令牌 + `stat -f` 文件系统类型判定（不依赖 GRAPE_AGENT_SANDBOX
    单一开关），切换时向 stderr 输出结构化告警并回写状态文件；对 agent 透明（仅改环境变量）。
    """
    env = env if isinstance(env, dict) else {}
    key = str(env.get(ENV_SESSION_KEY) or "").strip()
    ws = str(env.get(ENV_WORKSPACE) or "").strip()
    path = _declared_path(env)
    if not (key and ws and path):
        return ""
    declared = str(env.get(ENV_ORIGINAL) or path)
    fallback = workspace_session_tmpdir(ws, key)
    expect = _read_expect(fallback)
    scope = str(env.get(ENV_SCOPE) or "declared")
    probe_file = os.path.join(declared, _PERSIST_PROBE_NAME)
    state_file = os.path.join(fallback, _STATE_NAME)
    q = shlex.quote
    # 每一行都以 if/fi 收口（不用 `[ ] && cmd`），避免复校验段在 `set -e` 的 shell 里
    # 因条件为假返回非零而中断本次工具调用。
    lines = [
        "# Issue #6872: re-verify session tmpdir before every shell tool call (sourced via BASH_ENV).",
        "__grape_task_id=%s" % q(key),
        "__grape_declared=%s" % q(declared),
        "__grape_fallback=%s" % q(fallback),
        "__grape_expect=%s" % q(expect),
        "__grape_scope=%s" % q(scope),
        "__grape_probe_file=%s" % q(probe_file),
        'if [ "$__grape_scope" = "workspace" ]; then',
        '  if [ ! -d "$__grape_fallback" ]; then mkdir -p -m 700 "$__grape_fallback" 2>/dev/null || true; fi',
        "else",
        '  __grape_probe=""',
        '  if [ -f "$__grape_probe_file" ]; then __grape_probe="$(cat "$__grape_probe_file" 2>/dev/null)"; fi',
        '  __grape_fstype="$(stat -f -c %T "$__grape_declared" 2>/dev/null || true)"',
        '  if [ "$__grape_probe" != "$__grape_expect" ] || [ "$__grape_expect" = "" ] '
        '|| [ "$__grape_fstype" = "tmpfs" ]; then',
        '    __grape_reason=%s' % q(_REASON_CLEARED),
        '    if [ "$__grape_fstype" = "tmpfs" ]; then __grape_reason=%s; fi' % q(_REASON_TMPFS),
        '    if mkdir -p -m 700 "$__grape_fallback" 2>/dev/null; then',
        "      printf '{\"event\":\"session tmpdir switched\",\"task_id\":\"%s\","
        "\"original\":\"%s\",\"new\":\"%s\",\"reason\":\"%s\"}\\n' "
        '"$__grape_task_id" "$__grape_declared" "$__grape_fallback" "$__grape_reason" >&2',
        '      export TASK_TMPDIR="$__grape_fallback" SESSION_DIR="$__grape_fallback" '
        'GRAPE_TASK_TMPDIR_ORIGINAL="$__grape_declared" GRAPE_SESSION_TMPDIR_SCOPE=workspace '
        "GRAPE_SESSION_TMPDIR_FALLBACK=1",
        "      printf 'TASK_TMPDIR=%s\\nSESSION_DIR=%s\\nGRAPE_SESSION_TMPDIR_SCOPE=workspace\\n"
        "GRAPE_SESSION_TMPDIR_FALLBACK=1\\nGRAPE_TASK_TMPDIR_ORIGINAL=%s\\n' "
        '"$__grape_fallback" "$__grape_fallback" "$__grape_declared" '
        "> " + q(state_file) + " 2>/dev/null || true",
        "    else",
        "      printf '{\"event\":\"session tmpdir switch failed\",\"task_id\":\"%s\","
        "\"original\":\"%s\",\"new\":\"%s\",\"reason\":\"%s\",\"detail\":\"fallback dir not creatable\"}\\n' "
        '"$__grape_task_id" "$__grape_declared" "$__grape_fallback" "$__grape_reason" >&2',
        "    fi",
        "  fi",
        "fi",
        "unset __grape_task_id __grape_declared __grape_fallback __grape_expect "
        "__grape_scope __grape_probe __grape_probe_file __grape_fstype __grape_reason 2>/dev/null || true",
    ]
    return "\n".join(lines) + "\n"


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
    # Issue #6017：工作区 `.tmp` 回退目录由本模块创建并登记，允许清理（仅限登记过的
    # 确切路径，避免把工作区里其它 `.tmp` 内容误删）。`_WORKSPACE_CREATED` 是进程内
    # 登记，跨进程/重启后为空；此时仅允许清理 `<workspace>/.tmp/<task-key>` 这种带
    # 本模块 marker 的会话子目录（父目录名为 `.tmp`），不碰 `.tmp` 根与其它内容。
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
    for tmp_key in ENV_STANDARD_TMP_KEYS:
        env.pop(tmp_key, None)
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
