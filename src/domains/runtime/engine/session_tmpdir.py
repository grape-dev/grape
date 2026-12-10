"""Issue #2225：会话级唯一暂存目录。

背景：共享 worker 上多个 Agent 会话曾共用 `/tmp/opencode/body.md` 等固定名文件，
并发会话互相覆写，导致「把其他 Issue 的正文写进线上 Issue/PR」。

本模块提供四件事：
- 平台侧下发：`inject_session_tmpdir_env` 只把会话唯一路径写入 env（不建目录，
  worker 可能在远端，服务端建目录只会留下本地空目录）。
- worker 侧 ensure：`ensure_session_tmpdir` 创建并校验目录；平台变量缺失或不可写时
  回退 `tempfile.mkdtemp` 并告警，禁止静默退回固定名。
- 会话结束清理：`cleanup_session_tmpdir` 只删自身会话子目录，带根目录白名单校验。
- 存量治理：sweeper 通过 `is_staging_path` 识别可清理的暂存路径（见 cleanup.py）。
"""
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
# Issue #6285：跨 bash 块持久性探针。`/tmp` 可能「存在且可写」却在两次准备之间被清空，
# 仅在声明路径写标记、下次准备前校验标记，才能识别「可写但不持久」。
_PERSIST_PROBE_NAME = ".grape-session-persist-probe"
_PERSIST_EXPECT_NAME = ".grape-session-persist-expect"
_NONPERSIST_FLAG_NAME = ".grape-session-nonpersist"
_PROBE_SEEN: dict[str, str] = {}
# 进程内按 task key 登记工作区期望目录（`<workspace>/.tmp/<task-key>`，仅承载跨进程
# 期望令牌）。声明路径可持久时也会创建它，因此 cleanup 必须能按 key 一并回收。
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
    """会话暂存根目录（worker 本机临时目录下的 opencode/）。"""
    return os.path.join(_worker_temp_root(root), STAGING_DIR_NAME)


def _safe_name(task_id: str) -> str:
    raw = str(task_id or "").strip()
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", raw).strip("._-")
    return safe or f"anon-{os.getpid()}"


def platform_tmpdir(task_id: str, root: str = "/tmp") -> str:
    """平台下发路径（POSIX 约定）；worker 不可用时自行回退。"""
    return os.path.join(root, STAGING_DIR_NAME, _safe_name(task_id))


def workspace_tmpdir(workspace: str) -> str:
    """任务工作区内的持久回退暂存根 `<workspace>/.tmp`（Issue #6017）。"""
    return os.path.join(str(workspace), WORKSPACE_TMP_DIR_NAME)


def workspace_session_tmpdir(workspace: str, task_id: str) -> str:
    """`<workspace>/.tmp/<task-key>`：会话级工作区回退目录（Issue #6017）。

    平台注入的 ``TASK_TMPDIR`` 因只读卷不可写时回退到这里。相比直接复用
    `<workspace>/.tmp` 根，按 task key 隔离可保证清理只删本会话 scratch，
    不会误删共享/复用工作区里其他任务的临时产物。
    """
    return os.path.join(workspace_tmpdir(workspace), _safe_name(task_id))


def inject_session_tmpdir_env(env: dict, task_id: str, *, root: str | None = None) -> dict:
    """平台侧：把会话级路径写入 env（不创建目录）。"""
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
    """创建目录并做一次可写探针（原子、失败即返回 False）。

    ``private=True`` 用于工作区 `.tmp` 回退目录：按 Spec 要求设置仅本人可访问
    权限（0o700），对已存在目录同样 chmod 收敛，避免 umask 022 留下 0755。
    """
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
    """统一回填会话目录四键 + 进程内登记，避免各回退档重复赋值漂移。"""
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
    """在声明目录写持久性探针（先写临时名再 rename，避免半截文件）。"""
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
    """「存在且可写 ≠ 跨准备持久」的执行前校验：期望令牌持久化到工作区再比对。

    旧行为只在本进程 `_PROBE_SEEN` 缓存里记期望，生产每任务只调用一次
    `ensure_session_tmpdir`，新进程缓存为空会盲目信任声明路径。现把期望令牌持久到
    工作区，**任何进程的首个 prepare（真正单次 prepare）**即可比对：令牌存在但探针
    丢失/不匹配（两次 bash 块之间被清空）判非持久，回退工作区。首次准备（无期望令牌）
    写探针 + 期望令牌并信任声明路径；写标记失败时 fail-open 回退旧行为，不阻断任务。
    """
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
    """在工作区写持久化期望令牌（先写临时名再 rename，避免半截文件）。"""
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
    """沙箱把 `/tmp` 挂成私有 tmpfs（任务结束/重置即丢），声明路径在沙箱内不可持久。

    Issue #6285：`GRAPE_AGENT_SANDBOX` 开启时 `/tmp` 为 tmpfs 隔离，宿主侧创建的
    会话目录与沙箱内 `/tmp` 不是同一份；此时直接按非持久处理，回退工作区 `.tmp`。
    """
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
    """在持久工作区回退目录留标记：后续（含新进程）准备直接沿用回退，不再信任 `/tmp`。"""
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
    """worker 侧：保证会话暂存目录存在且可写，返回回填后的 env。

    优先级（与实现逐档对应）：
    平台注入路径 → 工作区 `<workspace>/.tmp`（仅当平台变量已注入但不可写）
    → worker 本地 `{临时目录}/opencode/{task_id}` → `mkdtemp`。
    平台变量缺失或路径不可写时告警，绝不静默退回固定名。

    Issue #6017：反馈环境里 `/tmp`、``HOME/.cache`` 均为只读卷，原实现三档全失败后
    env 仍指向不可写的声明路径，临时产物只能落进仓库工作区。新增工作区 `.tmp`
    回退——位于任务 worktree 内、任务生命周期内持久、跨 bash 调用可达，且交付判定
    已把 `.tmp/` 当平台物化产物排除。
    """
    env = env if isinstance(env, dict) else {}
    key = _safe_name(task_id)
    declared = _declared_path(env)
    ws_tmp = workspace_session_tmpdir(workspace, key) if (declared and workspace) else ""
    if workspace:
        # Issue #6285：登记工作区根，cleanup 时据此回收 `<workspace>/.tmp/<task-key>`
        # 期望目录（声明路径可持久时也会创建，必须与会话目录一并删除）。
        env[ENV_WORKSPACE] = workspace
    prior_nonpersist = _workspace_marked_nonpersist(ws_tmp)
    fallback_reason = ""

    if declared and not prior_nonpersist:
        if _sandbox_tmpfs_nonpersistent(declared):
            fallback_reason = "sandbox-tmpfs"
        elif _try_prepare(declared):
            # Issue #6285：写入可写探针后再做「执行前校验」——比对工作区持久化的期望
            # 令牌与声明目录探针；不清空则保持既有优先级，清空（跨块/跨进程）则回退。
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

    # 第二档（Issue #6017）：平台变量已注入但不可写（典型：只读卷）→ 回退到任务
    # 工作区 `.tmp`。它随 worktree 持久，保证同任务多次 bash 调用共享同一路径。
    # Issue #6285：可写但跨块被清空 / 沙箱 tmpfs 同样回退到此，并留持久标记。
    if declared and workspace:
        if _try_prepare(ws_tmp, private=True):
            _WORKSPACE_CREATED.add(os.path.realpath(ws_tmp))
            if fallback_reason in ("cleared-between-prepares", "sandbox-tmpfs"):
                _mark_workspace_nonpersist(ws_tmp, declared)
            env[ENV_ORIGINAL] = declared
            log.warning("session tmpdir fallback to workspace dir: %s (task=%s, issue #6017)",
                        ws_tmp, task_id)
            return _apply_fallback(env, key, ws_tmp, "workspace")

    # 第三档：worker 本地确定性会话目录 `{临时目录}/opencode/{task_id}`——会话唯一
    # （不与固定名平铺文件共享），可被 sweeper 覆盖、也可按 task key 清理。
    local = platform_tmpdir(key, root=_worker_temp_root(root))
    if _try_prepare(local):
        if declared:
            env[ENV_ORIGINAL] = declared
        log.warning("session tmpdir fallback to worker-local dir: %s (task=%s, issue #2225)",
                    local, task_id)
        return _apply_fallback(env, key, local, "worker-local")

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
        return _apply_fallback(env, key, fallback, "mktemp")
    return env


def verify_session_tmpdir(env: dict, *, root: str | None = None,
                          workspace: str | None = None) -> dict:
    """执行前校验：复核当前会话目录的跨块持久性，清空则切到工作区回退。

    与 `ensure_session_tmpdir` 的「任务准备（首次建立/写入首个令牌）」不同，本函数只做
    校验、不写首个令牌：若 env 当前指向声明路径，且工作区存在此前准备的期望令牌，但声明
    目录探针丢失/不匹配（两次 bash 块之间被清空），立即把 env 切到工作区
    `<workspace>/.tmp/<task-key>` 回退；其余情况原样返回（幂等），供执行器在真正执行
    任务/读取锚点前再校验一次（Spec「每次任务准备 + 执行前校验」）。
    """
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
    """路径是否属于本模块创建/下发的暂存目录（且不是根本身）。

    只允许两类：`{临时目录}/opencode/...`（含 /tmp/opencode），以及 mktemp 回退
    直接落在临时目录下的 `opencode-*`。其它路径一律拒绝，避免误删系统文件。
    """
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
    """从 env 反查工作区期望目录 `<workspace>/.tmp/<task-key>`（用于会话结束清理）。"""
    ws = str((env or {}).get(ENV_WORKSPACE) or "").strip()
    key = str((env or {}).get(ENV_SESSION_KEY) or "").strip()
    if not ws or not key:
        return ""
    return workspace_session_tmpdir(ws, key)


def _remove_session_dir(path: str, *, root: str | None = None) -> bool:
    """删除单个会话暂存子目录，带根目录白名单校验与进程内登记回收。"""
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
    """会话结束清理自身暂存子目录；非白名单路径拒绝删除。

    Issue #6285：声明路径可持久时，工作区 `<workspace>/.tmp/<task-key>` 仅承载跨进程
    持久性期望令牌；会话结束必须与声明路径一并清理，避免每个任务在工作树留下未跟踪目录。
    """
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
    """按 task key 清理（供拿不到 env 的执行路径 finally 兜底）。

    Issue #6285：同时回收按 key 登记的工作区期望目录，避免声明路径可持久时遗留
    `<workspace>/.tmp/<task-key>` 未跟踪目录。
    """
    key = _safe_name(task_id)
    path = _CREATED.pop(key, None)
    ws_expect = _EXPECT_DIRS.pop(key, None)
    cleaned = False
    if path:
        cleaned = _remove_session_dir(path, root=root) or cleaned
    if ws_expect and os.path.realpath(ws_expect) != os.path.realpath(path or ""):
        cleaned = _remove_session_dir(ws_expect, root=root) or cleaned
    return cleaned
