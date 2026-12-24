"""Loop 编辑信息「AI 快速编辑」的异步作业登记（PR #4659 / QA A4）。

为什么不是同步调用：新增开放接口的架构要求是 <200ms 返回，而一次 LLM 生成实测
2–4s（提示词 + 结构化 JSON 输出），同步实现必然超时并被判 A4 不符合。

形态：POST 提交拿 `job_id`（202），GET 轮询取结果。作业表是**进程内**的短生命周期
登记（默认保留 10 分钟、上限 200 条），只承载一次 UI 交互的结果：

- 结果是可重新生成的（同一 Loop 再点一次即可），因此不做持久化，也不需要迁移表；
- 多进程部署下轮询可能落到别的进程（job 查不到 → 前端重新提交一次，语义安全）；
- 进程重启丢失进行中的作业，同样由前端重提交兜底。

模块只依赖标准库，避免给场景路由带额外的 DB/异步框架依赖。
"""
import threading
import time
import uuid

#: 作业保留时长（秒）：一次 UI 交互的结果，够前端轮询取走即可。
JOB_TTL_SECONDS = 600.0
#: 进程内最多保留的作业条数（防泄漏；超出按写入时间淘汰最旧的）。
JOB_MAX_ENTRIES = 200

_JOBS: "dict[str, dict]" = {}
_LOCK = threading.Lock()


def _prune_locked(now: float) -> None:
    stale = [k for k, v in _JOBS.items() if now - float(v.get("updated_at") or 0) > JOB_TTL_SECONDS]
    for k in stale:
        _JOBS.pop(k, None)
    if len(_JOBS) > JOB_MAX_ENTRIES:
        for k, _v in sorted(_JOBS.items(), key=lambda kv: kv[1].get("created_at") or 0)[
                : len(_JOBS) - JOB_MAX_ENTRIES]:
            _JOBS.pop(k, None)


def submit(fn, *, kind: str = "") -> str:
    """登记并启动一个后台作业，返回 job_id。

    `fn` 是零参可调用对象，返回值将作为 `result` 暴露给轮询方；抛出的异常记入
    `error`（HTTPException 取 `detail`，其余取异常文本）。
    """
    job_id = uuid.uuid4().hex
    now = time.time()
    with _LOCK:
        _prune_locked(now)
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
            payload = {"status": "failed", "result": None, "error": msg[:500]}
        with _LOCK:
            job = _JOBS.get(job_id)
            if job is None:
                return
            job.update(payload)
            job["updated_at"] = time.time()

    threading.Thread(target=_run, name=f"scene-ai-fill-{job_id[:8]}", daemon=True).start()
    return job_id


def result(job_id: str) -> "dict | None":
    """读作业状态；不存在（过期/别的进程）返回 None。"""
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return None
        return {"job_id": job["job_id"], "status": job["status"],
                "result": job.get("result"), "error": job.get("error") or ""}