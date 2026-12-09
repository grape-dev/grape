"""Issue #6158：任务提交绑定（commit binding）写入 / 权威读回。

背景
----
Worker/控制端完成认领并建好隔离工作区后，平台需要把「任务 ↔ 工作区 ↔ 提交」
三元组落成权威记录：``grape tasks current --json-out`` 只返回任务身份，
``runtime_binding`` 恒为 ``unverified`` 且缺 ``task_sha``，QA/SRE 无法独立验收。
本模块提供：

- ``write_commit_binding()``：按 ``expected_old_sha`` 做 CAS 写入（冲突抛
  ``CommitBindingConflict``，API 层映射为结构化 409），防并发丢失更新；
- ``read_commit_binding()``：读回 task_id/workspace_id/task_sha/head_ref/base_ref；
- ``commit_binding_view()``：读回 + 绑定状态（verified/unverified + 根因 + 恢复路径），
  供 ``tasks current`` 与 ``GET /api/tasks/commit-binding`` 共用同一口径；
- ``record_commit_binding_from_workspace()``：认领/建树成功后从工作区实时解析
  HEAD sha 与分支并写入，Worker 与 direct 两个入口共用。

数据归属 runtime（``grape_t_task_commit_bindings``），读写统一走
``db_registry`` 的 runtime 路由游标（单库/测试拓扑回落进程库），不直连他域库。
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

from src.kernel import db_registry
from src.kernel.config import log

TABLE = "grape_t_task_commit_bindings"

#: CAS 冲突结构化错误码（API 409）。
CONFLICT_CODE = "COMMIT_BINDING_CONFLICT"
#: 请求参数非法（API 400）。
INVALID_CODE = "COMMIT_BINDING_INVALID"
#: 绑定读取失败（DB/连接故障，API 503）——与「绑定不存在」区分，不得误报 missing。
READ_ERROR_CODE = "COMMIT_BINDING_READ_ERROR"

STATUS_VERIFIED = "verified"
STATUS_UNVERIFIED = "unverified"

#: unverified 根因（可区分、稳定，供客户端/告警分流）。
REASON_BINDING_MISSING = "commit_binding_missing"
REASON_WORKSPACE_MISSING = "workspace_id_missing"
REASON_WORKSPACE_ABSENT = "workspace_path_absent"
REASON_TASK_SHA_MISSING = "task_sha_missing"
#: 绑定读取失败（内部自省口径，与 API 503 的 READ_ERROR_CODE 同义）。
REASON_READ_ERROR = "commit_binding_read_error"

_RECOVERY = {
    REASON_BINDING_MISSING: (
        "认领建树成功后会自动写入绑定；在飞任务可先 POST "
        "/api/tasks/commit-binding（expected_old_sha=\"\"）登记 workspace_id/task_sha。"),
    REASON_WORKSPACE_MISSING: (
        "绑定行缺 workspace_id：重新认领以生成隔离工作区，或携 workspace_id 重新 "
        "POST /api/tasks/commit-binding。"),
    REASON_WORKSPACE_ABSENT: (
        "隔离工作区目录已不存在（终态清理/被重置）：重新认领，或调用 "
        "POST /api/tasks/commit-binding 指向新建工作区。"),
    REASON_TASK_SHA_MISSING: (
        "绑定行缺 task_sha：在任务工作区提交并 push 后，携新 task_sha 与 "
        "expected_old_sha=<当前值> POST /api/tasks/commit-binding。"),
    REASON_READ_ERROR: (
        "绑定读取失败（DB/连接故障）：重试读取；仍失败请检查 "
        "GET /api/tasks/commit-binding 与运行时数据库连通性。"),
}


class CommitBindingConflict(Exception):
    """CAS 写入冲突（expected_old_sha 与当前 task_sha 不一致 / 首写已存在）。"""

    def __init__(self, *, current_task_sha: str = "", expected_old_sha: str = "",
                 reason: str = "stale_expected_old_sha"):
        self.current_task_sha = current_task_sha or ""
        self.expected_old_sha = expected_old_sha or ""
        self.reason = reason
        super().__init__(
            f"{CONFLICT_CODE}: expected_old_sha={self.expected_old_sha!r} "
            f"current_task_sha={self.current_task_sha!r} reason={reason}")


class CommitBindingReadError(RuntimeError):
    """绑定行读取失败（DB/连接故障）。

    与「绑定不存在」（``read_commit_binding`` 返回 ``None``）区分：DB 故障必须
    fail-loud，不能被状态层误报成 ``commit_binding_missing``。
    """

    def __init__(self, task_id: str = "", detail: str = ""):
        self.task_id = task_id or ""
        self.detail = detail or ""
        super().__init__(
            f"{READ_ERROR_CODE}: read task={self.task_id!r} failed: {self.detail}")


def _obs_counter(anchor: str, name: str, doc: str, labels=None):
    """注册 Counter 并以 registry 属性作锚点（重导入复用同一实例）。"""
    from src.domains.insight import public as _obs_public
    _reg = _obs_public.prometheus_registry()
    _existing = getattr(_reg, anchor, None)
    if _existing is not None:
        return _existing
    from prometheus_client import Counter
    _counter = Counter(name, doc, labels or [], registry=_reg)
    try:
        setattr(_reg, anchor, _counter)
    except Exception:  # noqa: BLE001
        pass
    return _counter


_COMMIT_BINDING_ANCHOR = "_grape_runtime_commit_binding_total"

_commit_binding_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    _commit_binding_total = _obs_counter(
        _COMMIT_BINDING_ANCHOR,
        "grape_runtime_commit_binding_total",
        "task commit binding outcomes (issue #6158): bound/applied/conflict/read_error",
        ["outcome"])
except Exception as _e:  # noqa: BLE001
    _commit_binding_total = None
    log.warning(f"commit binding counter unavailable: {type(_e).__name__}: {_e}")


def metrics_commit_binding_inc(outcome: str) -> None:
    """埋点失败不影响绑定写入（Metrics 不可用 = 降级观测）。"""
    if _commit_binding_total is not None:
        try:
            _commit_binding_total.labels(outcome=outcome).inc()
        except Exception:  # noqa: BLE001
            pass


class _ConflictSignal(Exception):
    """事务内检测到 CAS 冲突：先回滚，再由外层重读最新值生成结构化冲突。"""

    def __init__(self, reason: str, expected_old_sha: str):
        self.reason = reason
        self.expected_old_sha = expected_old_sha or ""
        super().__init__(reason)


def _is_unique_violation(exc: Exception) -> bool:
    """判定异常是否为唯一键/主键冲突（仅此一类可归一为 CAS 冲突）。

    缺表、锁超时、连接断开等真实 DB 故障必须原样上抛，不能被伪装成并发冲突。
    """
    msg = str(exc).lower()
    args = getattr(exc, "args", ()) or ()
    code = args[0] if args and isinstance(args[0], int) else None
    if code == 1062 or "duplicate entry" in msg:
        return True
    if "unique constraint" in msg or "primary key" in msg:
        return True
    try:
        import sqlite3

        if isinstance(exc, sqlite3.IntegrityError):
            return "unique" in msg or "primary key" in msg
    except Exception as e:  # noqa: BLE001 - 无 sqlite 驱动时按上面文本判据
        log.debug(f"commit_binding: sqlite3 probe unavailable: {e}")
    try:
        from pymysql import err as _perr

        if isinstance(exc, _perr.IntegrityError):
            return code == 1062 or "duplicate entry" in msg
    except Exception as e:  # noqa: BLE001 - 无 pymysql 驱动时按上面文本判据
        log.debug(f"commit_binding: pymysql probe unavailable: {e}")
    return False


def _utc_now() -> str:
    # 微秒精度：CAS 更新后用它校验「本次 UPDATE 是否命中当前行」
    # （MySQL 对同值 UPDATE 的 rowcount 不可靠，不能只靠 rowcount 判成功）。
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _row_to_binding(row, cols) -> dict | None:
    if not row:
        return None
    data = dict(zip(cols, row))
    return {
        "task_id": str(data.get("task_id") or ""),
        "repo_key": str(data.get("repo_key") or ""),
        "workspace_id": str(data.get("workspace_id") or ""),
        "task_sha": str(data.get("task_sha") or ""),
        "head_ref": str(data.get("head_ref") or ""),
        "base_ref": str(data.get("base_ref") or ""),
        "created_at": str(data.get("created_at") or ""),
        "updated_at": str(data.get("updated_at") or ""),
    }


def read_commit_binding(task_id: str) -> dict | None:
    """读回单任务绑定行：不存在返回 None；DB/连接故障抛 ``CommitBindingReadError``。

    只在「行不存在」时返回 None——读失败绝不能伪装成 missing，否则任务自省会
    把 DB 故障报成 ``commit_binding_missing``。
    """
    if not task_id:
        return None
    try:
        with db_registry.cursor_for("runtime") as c:
            c.execute(
                "SELECT task_id, repo_key, workspace_id, task_sha, head_ref, base_ref, "
                "created_at, updated_at FROM grape_t_task_commit_bindings WHERE task_id=?",
                (task_id,))
            row = c.fetchone()
            cols = [d[0] for d in (c.description or [])]
        return _row_to_binding(row, cols)
    except Exception as e:  # noqa: BLE001 - 转成可区分异常，调用方据此 fail-loud
        log.warning(f"commit_binding: read failed task={task_id}: {e}")
        metrics_commit_binding_inc("read_error")
        raise CommitBindingReadError(task_id, str(e)) from e


def _write_commit_binding_inner(
    *, task_id: str, workspace_id: str, task_sha: str, head_ref: str,
    base_ref: str, repo_key: str, expected_old_sha: str | None, now: str,
) -> None:
    """在单个事务内完成原子 CAS 写入；冲突抛 ``_ConflictSignal`` 由外层回滚后重读。"""
    with db_registry.transaction_for("runtime") as c:
        c.execute(
            "SELECT task_id, task_sha, repo_key FROM grape_t_task_commit_bindings "
            "WHERE task_id=?", (task_id,))
        row = c.fetchone()

        if row is None:
            if expected_old_sha is not None and expected_old_sha:
                # 期望更新一条不存在的绑定 → fail-closed（不静默首写覆盖）。
                raise _ConflictSignal("binding_not_found", expected_old_sha)
            try:
                c.execute(
                    "INSERT INTO grape_t_task_commit_bindings "
                    "(task_id, repo_key, workspace_id, task_sha, head_ref, base_ref, "
                    "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                    (task_id, repo_key, workspace_id, task_sha, head_ref, base_ref,
                     now, now))
            except Exception as e:
                # 只有唯一键冲突才是「并发首写」，其余 DB 故障原样上抛。
                if not _is_unique_violation(e):
                    raise
                # 首写哨兵是空串 ""（非 None）：并发首写败者必须报冲突，绝不能因
                # `if expected_old_sha:` 把空串当假而退化成无条件 UPDATE 覆盖胜者
                # （丢失更新）。
                if expected_old_sha is not None:
                    raise _ConflictSignal("concurrent_insert", expected_old_sha) from e
                # 无 CAS（认领侧刷新，expected_old_sha=None）：他进程刚插入 → 刷新其行。
                c.execute(
                    "UPDATE grape_t_task_commit_bindings SET repo_key=?, workspace_id=?, "
                    "task_sha=?, head_ref=?, base_ref=?, updated_at=? WHERE task_id=?",
                    (repo_key, workspace_id, task_sha, head_ref, base_ref, now, task_id))
            return

        if not repo_key:
            repo_key = str(row[2] or "")

        if expected_old_sha is None:
            c.execute(
                "UPDATE grape_t_task_commit_bindings SET repo_key=?, workspace_id=?, "
                "task_sha=?, head_ref=?, base_ref=?, updated_at=? WHERE task_id=?",
                (repo_key, workspace_id, task_sha, head_ref, base_ref, now, task_id))
            return

        if expected_old_sha == "":
            # 首写哨兵=""：仅当行不存在时允许。行已存在（即便当前 task_sha 也是空串，
            # 如认领解析失败写入空 sha）一律冲突，禁止 WHERE task_sha="" 命中覆盖。
            raise _ConflictSignal("binding_already_exists", expected_old_sha)

        # 原子 CAS：把比较条件放进 UPDATE 的 WHERE，避免「先 SELECT 再 UPDATE」的
        # 跨进程丢失更新；WHERE 未命中即说明期间被其他写者推进。
        c.execute(
            "UPDATE grape_t_task_commit_bindings SET repo_key=?, workspace_id=?, "
            "task_sha=?, head_ref=?, base_ref=?, updated_at=? "
            "WHERE task_id=? AND task_sha=?",
            (repo_key, workspace_id, task_sha, head_ref, base_ref, now,
             task_id, expected_old_sha))
        # 用本次写入的微秒时间戳校验 UPDATE 命中（MySQL rowcount 对同值更新不可靠）。
        c.execute(
            "SELECT task_sha, updated_at FROM grape_t_task_commit_bindings WHERE task_id=?",
            (task_id,))
        vrow = c.fetchone()
        if (not vrow or str(vrow[0] or "") != task_sha
                or str(vrow[1] or "") != now):
            raise _ConflictSignal("stale_expected_old_sha", expected_old_sha)


def write_commit_binding(
    *,
    task_id: str,
    workspace_id: str,
    task_sha: str,
    head_ref: str = "",
    base_ref: str = "",
    repo_key: str = "",
    expected_old_sha: str | None = None,
    _metric_outcome: str = "bound",
) -> dict:
    """写入/更新任务提交绑定。

    ``expected_old_sha``:
      - ``None``：无 CAS（认领侧自动写入/刷新场景）；
      - 字符串：CAS，必须等于当前 ``task_sha``（空串表示「首次写入」）。

    成功返回写入后的绑定行；CAS 冲突抛 ``CommitBindingConflict``。
    认领侧入口（``record_commit_binding_from_workspace``）传
    ``_metric_outcome="applied"``，观测面区分「引擎自动登记」与「API 显式写入」。
    """
    now = _utc_now()
    try:
        _write_commit_binding_inner(
            task_id=task_id, workspace_id=workspace_id, task_sha=task_sha,
            head_ref=head_ref, base_ref=base_ref, repo_key=repo_key,
            expected_old_sha=expected_old_sha, now=now)
    except _ConflictSignal as sig:
        metrics_commit_binding_inc("conflict")
        # 已在事务内回滚，此处重新读取最新已提交值，保证冲突回报的
        # current_task_sha 不是事务快照里的陈旧值。
        try:
            latest = read_commit_binding(task_id) or {}
        except CommitBindingReadError:
            latest = {}
        raise CommitBindingConflict(
            current_task_sha=latest.get("task_sha", ""),
            expected_old_sha=sig.expected_old_sha,
            reason=sig.reason) from None

    metrics_commit_binding_inc(_metric_outcome)

    try:
        return read_commit_binding(task_id) or {
            "task_id": task_id, "repo_key": repo_key, "workspace_id": workspace_id,
            "task_sha": task_sha, "head_ref": head_ref, "base_ref": base_ref,
            "created_at": now, "updated_at": now,
        }
    except CommitBindingReadError:
        # 写入已成功落库，读回失败不应把成功写成失败；返回本次写入值。
        return {
            "task_id": task_id, "repo_key": repo_key, "workspace_id": workspace_id,
            "task_sha": task_sha, "head_ref": head_ref, "base_ref": base_ref,
            "created_at": now, "updated_at": now,
        }


def _workspace_dir_present(path: str) -> bool:
    return bool(path) and os.path.isdir(path)


def commit_on_ref(workspace_dir: str, sha: str, ref: str, token: str = "") -> bool:
    """校验 ``sha`` 位于 ``ref``（目标分支）上：``git merge-base --is-ancestor``。

    供 QA/SRE 验收 ``merged_sha`` 是否落在目标分支（Issue #6158）。任何无法判定
    （空参数 / 非 git / 对象不在本地库 / 超时）一律返回 False（fail-closed），
    不把「拿不准」放大成通过。
    """
    if not workspace_dir or not sha or not ref:
        return False
    try:
        from src.domains.runtime.engine import repogit

        r = repogit._run_git(
            ["-C", workspace_dir, "merge-base", "--is-ancestor",
             str(sha), str(ref)], token=token, timeout=15)
    except Exception as e:  # noqa: BLE001 - 无法判定按 fail-closed
        log.warning(
            f"commit_binding: is-ancestor check failed "
            f"{str(sha)[:12]}..{str(ref)}: {e}")
        return False
    return bool(r is not None and r.returncode == 0)


def binding_status(binding: dict | None) -> dict:
    """由绑定行派生 verified/unverified + 可区分根因 + 恢复路径。"""
    if not binding:
        reason = REASON_BINDING_MISSING
    elif not binding.get("workspace_id"):
        reason = REASON_WORKSPACE_MISSING
    elif not _workspace_dir_present(binding.get("workspace_id") or ""):
        reason = REASON_WORKSPACE_ABSENT
    elif not binding.get("task_sha"):
        reason = REASON_TASK_SHA_MISSING
    else:
        return {"runtime_binding": STATUS_VERIFIED,
                "runtime_binding_reason": "",
                "runtime_binding_recovery": ""}
    return {"runtime_binding": STATUS_UNVERIFIED,
            "runtime_binding_reason": reason,
            "runtime_binding_recovery": _RECOVERY.get(reason, "")}


def _derive_workspace_id(repo_key: str, issue_id: str, agent_type: str,
                         pr_number="") -> str:
    """无绑定行时按工作区布局反推隔离工作区路径（存在才返回）。"""
    if not repo_key or not agent_type:
        return ""
    try:
        from src.domains.runtime.engine import repogit

        num = repogit.issue_num_from(issue_id or "")
        if not num:
            return ""
        path = repogit.issue_dir_for(repo_key, agent_type, num, pr_number=pr_number)
        return os.path.realpath(path) if _workspace_dir_present(path) else ""
    except Exception as e:  # noqa: BLE001
        log.debug(f"commit_binding: derive workspace failed: {e}")
        return ""


def commit_binding_view(task_id: str, *, repo_key: str = "", issue_id: str = "",
                        agent_type: str = "", pr_number="") -> dict:
    """统一读回视图：绑定字段 + 状态（verified/unverified/根因/恢复路径）。

    绑定行缺失但能按任务上下文反推已存在的工作区时，仍回填 ``workspace_id``
    （``workspace_id_source=derived``），避免自省面同时丢工作区与根因。
    """
    binding = read_commit_binding(task_id)
    source = "binding" if binding else ""
    if binding is None:
        derived = _derive_workspace_id(repo_key, issue_id, agent_type,
                                       pr_number=pr_number)
        if derived:
            binding = {
                "task_id": task_id, "repo_key": repo_key, "workspace_id": derived,
                "task_sha": "", "head_ref": "", "base_ref": "",
                "created_at": "", "updated_at": "",
            }
            source = "derived"
    status = binding_status(binding)
    _b = binding or {}
    out = {
        "task_id": task_id,
        "found": bool(binding and source == "binding"),
        "workspace_id_source": source,
        "workspace_id": _b.get("workspace_id") or "",
        "task_sha": _b.get("task_sha") or "",
        "head_ref": _b.get("head_ref") or "",
        "base_ref": _b.get("base_ref") or "",
        "binding": binding,
    }
    out.update(status)
    return out


def record_commit_binding_from_workspace(
    *,
    task_id: str,
    repo_key: str,
    workspace_dir: str,
    base_ref: str = "",
    token: str = "",
    expected_old_sha: str | None = None,
) -> dict | None:
    """从工作区实时解析 HEAD sha/分支并写入绑定。

    认领/建树成功后的 Worker 与 direct 两个入口共用；解析失败不抛异常
    （仍写入 workspace_id，状态层据此输出可区分根因）。
    """
    if not task_id or not workspace_dir:
        return None
    workspace_id = os.path.realpath(workspace_dir)
    task_sha = ""
    head_ref = ""
    try:
        from src.domains.runtime.engine import repogit

        task_sha = repogit.worktree_head_sha(workspace_dir, token=token)
        head_ref = repogit.worktree_head_ref(workspace_dir, token=token)
    except Exception as e:  # noqa: BLE001 - 绑定写入不应阻断任务执行
        log.warning(f"commit_binding: resolve HEAD failed task={task_id}: {e}")
    return write_commit_binding(
        task_id=task_id, repo_key=repo_key, workspace_id=workspace_id,
        task_sha=task_sha, head_ref=head_ref, base_ref=base_ref,
        expected_old_sha=expected_old_sha, _metric_outcome="applied")
