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
STAGING_DIR_NAME = "opencode"
WORKSPACE_TMP_DIR_NAME = ".tmp"
_MARKER_NAME = ".grape-session-tmpdir"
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

    if declared and _try_prepare(declared):
        return _apply_fallback(env, key, declared, "declared")

    if not declared:
        log.warning(
            "session tmpdir missing: TASK_TMPDIR/SESSION_DIR not injected, "
            "falling back to worker-local session dir (task=%s, issue #2225)", task_id)
    else:
        log.warning(
            "session tmpdir fallback: declared %s unusable, falling back to "
            "workspace .tmp / worker-local session dir (task=%s, issue #6017)",
            declared, task_id)

    # 第二档（Issue #6017）：平台变量已注入但不可写（典型：只读卷）→ 回退到任务
    # 工作区 `.tmp`。它随 worktree 持久，保证同任务多次 bash 调用共享同一路径。
    if declared and workspace:
        ws_tmp = workspace_session_tmpdir(workspace, key)
        if _try_prepare(ws_tmp, private=True):
            _WORKSPACE_CREATED.add(os.path.realpath(ws_tmp))
            log.warning("session tmpdir fallback to workspace dir: %s (task=%s, issue #6017)",
                        ws_tmp, task_id)
            return _apply_fallback(env, key, ws_tmp, "workspace")

    # 第三档：worker 本地确定性会话目录 `{临时目录}/opencode/{task_id}`——会话唯一
    # （不与固定名平铺文件共享），可被 sweeper 覆盖、也可按 task key 清理。
    local = platform_tmpdir(key, root=_worker_temp_root(root))
    if _try_prepare(local):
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
        log.warning("session tmpdir fallback to mktemp: %s (task=%s, issue #2225)",
                    fallback, task_id)
        return _apply_fallback(env, key, fallback, "mktemp")
    return env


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


def cleanup_session_tmpdir(env: dict, *, root: str | None = None) -> bool:
    """会话结束清理自身暂存子目录；非白名单路径拒绝删除。"""
    env = env if isinstance(env, dict) else {}
    path = _declared_path(env)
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
    _CREATED.pop(str(env.get(ENV_SESSION_KEY) or _safe_name(os.path.basename(path))), None)
    env.pop(ENV_TASK_TMPDIR, None)
    env.pop(ENV_SESSION_DIR, None)
    env.pop(ENV_SESSION_KEY, None)
    env.pop(ENV_SCOPE, None)
    return True


def cleanup_session_tmpdir_by_key(task_id: str, *, root: str | None = None) -> bool:
    """按 task key 清理（供拿不到 env 的执行路径 finally 兜底）。"""
    key = _safe_name(task_id)
    path = _CREATED.pop(key, None)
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
    return True
