"""Loop 编辑信息「AI 快速编辑」的异步作业登记（PR #4659 / QA A4）。

为什么不是同步调用：新增开放接口的架构要求是 <200ms 返回，而一次 LLM 生成实测
2–4s（提示词 + 结构化 JSON 输出），同步实现必然超时并被判 A4 不符合。

形态：POST 提交拿 `job_id`（202），GET 轮询取结果。作业表是**进程内**的短生命周期
登记（默认保留 10 分钟、上限 200 条），只承载一次 UI 交互的结果：

- 结果是可重新生成的（同一 Loop 再点一次即可），因此不做持久化，也不需要迁移表；
- 多进程部署下轮询可能落到别的进程（job 查不到 → 前端重新提交一次，语义安全）；
- 进程重启丢失进行中的作业，同样由前端重提交兜底。

容量控制（QA CS7-07）：执行走**有界线程池**（默认 4 并发、最多 32 个排队），排队超限
直接拒绝（`Busy` → HTTP 429），避免高并发把线程与外部 LLM 打满；淘汰只挑**终态**
作业，进行中的作业不会被清理，线程结束时也一定找得到自己的登记项。

模块只依赖标准库，避免给场景路由带额外的 DB/异步框架依赖。
"""
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

# B2 数值五源（架构守护 PR #4659）：作业登记是进程内、只承载一次 UI 交互的结果。
# 1. Spec：前端最多轮询 90s（SceneMarket.AI_FILL_POLL_MAX_MS），结果取走后即可丢弃。
# 2. 实测：单次 LLM 生成 2–4s（scenes._ai_fill_generate 同一来源）。
# 3. 推导：TTL 取前端窗口的 ~6 倍（600s = 90s × 6.7），覆盖排队 + 用户切页回来再取；
#    比这更长的保留只会占内存，短于 90s 会让轮询中的作业提前消失。
# 4. 默认：600.0 秒（policy bound）。
# 5. 覆盖：无（模块常量；如需调整须同时核对前端 90s 上限）。
JOB_TTL_SECONDS = 600.0
# 1. Spec：单进程只服务一次会话期的 UI 交互，登记表是内存兜底不是缓存层。
# 2. 实测：单实例同时在编辑弹窗的人数按「明确业务要求」计（内部编辑工具，< 10 人）；
#    单次生成 2–4s（同 `_ai_fill_generate`），90s 窗口内每并发槽位约 20 次。
# 3. 推导：200 条 ≈ 并发+排队（36）的 5.5 倍，覆盖连续重试而不持续增长。
# 4. 默认：200（条，policy bound；超出只淘汰终态里最旧的）。
# 5. 覆盖：无。
JOB_MAX_ENTRIES = 200
# 1. Spec：LLM 是外部依赖，必须给并发设硬上限，避免拖垮进程与网关配额。
# 2. 实测：单次生成 2–4s（`_ai_fill_generate`）；4 并发在 90s 轮询窗口内可完成 ~90 次生成。
# 3. 推导：4 ≈ 单实例同时在编辑的人数上限（内部工具，弹窗编辑并非常驻操作）。
# 4. 默认：4（并发，policy bound）。
# 5. 覆盖：无。
JOB_MAX_RUNNING = 4
# 1. Spec：排队必须有界，超限要明确拒绝（429）而不是无界堆线程。
# 2. 实测：同上（2–4s/次）；排队 32 条在 4 并发下最长等待约 32×3s/4 ≈ 24s，仍在 90s 内。
# 3. 推导：32 = 8 × 并发上限，吸收一次集中点击而不让内存随流量线性增长。
# 4. 默认：32（条，policy bound）。
# 5. 覆盖：无。
JOB_MAX_PENDING = 32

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
                _EXECUTOR = ThreadPoolExecutor(max_workers=JOB_MAX_RUNNING,
                                               thread_name_prefix="scene-ai-fill")
    return _EXECUTOR


def _prune_locked(now: float) -> None:
    """清理过期与超限的**终态**作业；running 一律保留（否则线程回来找不到登记项）。"""
    for k, v in list(_JOBS.items()):
        if v.get("status") in _TERMINAL and now - float(v.get("updated_at") or 0) > JOB_TTL_SECONDS:
            _JOBS.pop(k, None)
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
        if _live_locked() >= JOB_MAX_RUNNING + JOB_MAX_PENDING:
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
            # 错误文本截断（B2 五源）：1) Spec：失败原因要给用户看；2) 实测：LLM/网关
            # 异常串典型 <300 字符；3) 推导：500 覆盖完整 cause 链且不撑爆轮询响应；
            # 4) 默认：500；5) 覆盖：无。
            payload = {"status": "failed", "result": None, "error": msg[:500]}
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