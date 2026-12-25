"""Loop 编辑信息「AI 快速编辑」的异步作业登记（PR #4659 / QA A4）。

为什么不是同步调用：新增开放接口的架构要求是 <200ms 返回，而一次 LLM 生成
通常要数秒（提示词 + 结构化 JSON 输出；**未测量**，无 P50/P95 记录），同步实现
必然超时并被判 A4 不符合。

形态：POST 提交拿 `job_id`（202），GET 轮询取结果。作业表是**进程内**的短生命周期
登记（保留期与容量来自 env 配置；**两者都未配置时不按时间过期、每次提交先清空
终态作业**，见下面 `JOB_*` 配置项），只承载一次 UI 交互的结果：

- 结果是可重新生成的（同一 Loop 再点一次即可），因此不做持久化，也不需要迁移表；
- 多进程部署下轮询可能落到别的进程（job 查不到 → 前端重新提交一次，语义安全）；
- 进程重启丢失进行中的作业，同样由前端重提交兜底。

容量控制（QA CS7-07）：执行走**有界线程池**（并发/排队来自 env 配置；未配置时串行
执行且不排队），排队超限
直接拒绝（`Busy` → HTTP 429），避免高并发把线程与外部 LLM 打满；淘汰只挑**终态**
作业，进行中的作业不会被清理，线程结束时也一定找得到自己的登记项。

模块只依赖标准库，避免给场景路由带额外的 DB/异步框架依赖。
"""
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

# B2（架构守护 PR #4659 / QA 第 10 轮）：TTL / 容量 / 并发 / 排队 / 错误截断五项都没有
# 实测或带编号的业务要求支撑，因此**代码里不再落最终值**——全部改成配置项，未配置时走
# 保守语义（不发明数字）；台账见 docs/10-design/grape-context/pending-values.md。
#
#   GRAPE_SCENE_AI_JOB_TTL_SECONDS   未配置 → 不按时间淘汰终态作业
#   GRAPE_SCENE_AI_JOB_MAX_ENTRIES   未配置 → 每次提交前清空全部终态作业（只留进行中）
#   GRAPE_SCENE_AI_JOB_MAX_RUNNING   未配置 → 串行（线程池 max_workers=1）
#   GRAPE_SCENE_AI_JOB_MAX_PENDING   未配置 → 不排队（饱和即 429）
#   GRAPE_SCENE_AI_ERROR_MAX_CHARS   未配置 → 不截断错误文本
#
# 需要测量才能定的仍是同一件事：<undecided: 需要单次 LLM 生成耗时分布（P50/P95）、
# 并发提交速率与 LLM 网关限流阈值实测>。
def _env_number(name: str) -> "float | None":
    """读非负数值配置；缺省/非法一律返回 None（= 未配置，走保守语义）。"""
    raw = str(os.environ.get(name, "")).strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


JOB_TTL_SECONDS: "float | None" = _env_number("GRAPE_SCENE_AI_JOB_TTL_SECONDS")
JOB_MAX_ENTRIES: "int | None" = None if (v := _env_number("GRAPE_SCENE_AI_JOB_MAX_ENTRIES")) is None else int(v)
JOB_MAX_RUNNING: "int | None" = None if (v := _env_number("GRAPE_SCENE_AI_JOB_MAX_RUNNING")) is None else max(1, int(v))
JOB_MAX_PENDING: "int | None" = None if (v := _env_number("GRAPE_SCENE_AI_JOB_MAX_PENDING")) is None else int(v)
ERROR_MAX_CHARS: "int | None" = None if (v := _env_number("GRAPE_SCENE_AI_ERROR_MAX_CHARS")) is None else int(v)


def _running_limit() -> int:
    """并发上限；未配置 → 1（串行，结构性最小值，不是并发测量值）。"""
    return JOB_MAX_RUNNING if JOB_MAX_RUNNING is not None else 1


def _pending_limit() -> int:
    """排队上限；未配置 → 0（不排队，饱和直接 429）。"""
    return JOB_MAX_PENDING if JOB_MAX_PENDING is not None else 0

_TERMINAL = ("done", "failed")

_JOBS: "dict[str, dict]" = {}
_LOCK = threading.Lock()
_EXECUTOR: "ThreadPoolExecutor | None" = None


class Busy(RuntimeError):
    """提交量超过并发/排队上限：调用方应返回 429 让用户稍后重试。"""


def _executor() -> ThreadPoolExecutor:
    """进程内单例线程池（首次使用时创建，避免 import 期起线程）。"""
    global _EXECUTOR
    if _EXECUTOR is None:
        with _LOCK:
            if _EXECUTOR is None:
                _EXECUTOR = ThreadPoolExecutor(max_workers=_running_limit(),
                                               thread_name_prefix="scene-ai-fill")
    return _EXECUTOR


def _prune_locked(now: float) -> None:
    """清理过期与超限的**终态**作业；running 一律保留（否则线程回来找不到登记项）。"""
    if JOB_TTL_SECONDS is not None:
        for k, v in list(_JOBS.items()):
            if (v.get("status") in _TERMINAL
                    and now - float(v.get("updated_at") or 0) > JOB_TTL_SECONDS):
                _JOBS.pop(k, None)
    if JOB_MAX_ENTRIES is None:
        # 未配置容量上限：提交前清空全部终态作业（只保留进行中的），不发明条数上限
        for k, v in list(_JOBS.items()):
            if v.get("status") in _TERMINAL:
                _JOBS.pop(k, None)
        return
    overflow = len(_JOBS) - JOB_MAX_ENTRIES
    if overflow > 0:
        finished = [(k, v) for k, v in _JOBS.items() if v.get("status") in _TERMINAL]
        for k, _v in sorted(finished, key=lambda kv: kv[1].get("created_at") or 0)[:overflow]:
            _JOBS.pop(k, None)


def _live_locked() -> int:
    return sum(1 for v in _JOBS.values() if v.get("status") == "running")


def submit(fn, *, kind: str = "") -> str:
    """登记并启动一个后台作业，返回 job_id。

    `fn` 是零参可调用对象，返回值将作为 `result` 暴露给轮询方；抛出的异常记入
    `error`（HTTPException 取 `detail`，其余取异常文本）。
    """
    job_id = uuid.uuid4().hex
    now = time.time()
    with _LOCK:
        _prune_locked(now)
        if _live_locked() >= _running_limit() + _pending_limit():
            raise Busy("AI 生成任务繁忙，请稍后重试")
        _JOBS[job_id] = {"job_id": job_id, "kind": kind, "status": "running",
                         "created_at": now, "updated_at": now,
                         "result": None, "error": ""}

    def _run() -> None:
        try:
            out = fn()
            payload = {"status": "done", "result": out, "error": ""}
        except Exception as exc:  # noqa: BLE001 - 作业失败必须落到 error 而不是吞掉
            detail = getattr(exc, "detail", None)
            if isinstance(detail, dict):
                msg = str(detail.get("message") or detail.get("error_code") or detail)
            else:
                msg = str(detail or exc)
            # 错误文本截断由 GRAPE_SCENE_AI_ERROR_MAX_CHARS 决定，未配置时不截断
            # （<undecided: 需要网关/LLM 异常串长度分布实测> 才能定上界）。
            payload = {"status": "failed", "result": None,
                       "error": msg if ERROR_MAX_CHARS is None else msg[:ERROR_MAX_CHARS]}
        with _LOCK:
            job = _JOBS.get(job_id)
            if job is None:
                return
            job.update(payload)
            job["updated_at"] = time.time()

    _executor().submit(_run)
    return job_id


def result(job_id: str) -> "dict | None":
    """读作业状态；不存在（过期/别的进程）返回 None。"""
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return None
        return {"job_id": job["job_id"], "status": job["status"],
                "result": job.get("result"), "error": job.get("error") or ""}