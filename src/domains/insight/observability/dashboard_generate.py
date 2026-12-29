"""档 2 对话生成：自然语言 → 看板布局声明（设计文档 §4.1 档 2 / §6 第 4 步）。

生成引擎：本机 hermes CLI（`hermes chat -q <prompt> --yolo -Q --source obs-dashboard-gen`），
与 engine_probe 同模式；-Q 把 session_id 写 stderr 便于清理，--source 打来源标。

可靠性兜底（强断言，不软化）：
1. 生成的 JSON 必须通过 dashboard_store.validate_layout 的**全部**保存校验
   （metric 可见性、组件白名单、坐标、组件数、repo 过滤值）——LLM 不能越权
2. 解析失败 / 校验失败 → 抛 GenerateError（路由层 422 + 原因），**不静默降级**
   ——前端把错误带回档 1 编辑器由用户手动修正，这是设计 §4.1 的回退路径
3. 组件 type / metric 一律按 catalog 建议；LLM 只决定"哪些指标、什么组件、怎么摆"
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

from src.kernel.config import log

from src.domains.insight.observability import dashboard_catalog
from src.domains.insight.observability import dashboard_store as store

# 生成超时、prompt 长度上限与会话清理超时均由部署环境显式配置（无隐藏默认值；
# 缺失或非法时生成显式失败 422，端点能力等价禁用）。变量清单见
# help/usage/server-environment-variables.md。
GENERATE_TIMEOUT_ENV = "GRAPE_OBS_DASHBOARD_GENERATE_TIMEOUT_SECONDS"
MAX_PROMPT_CHARS_ENV = "GRAPE_OBS_DASHBOARD_GENERATE_MAX_PROMPT_CHARS"
SESSION_DELETE_TIMEOUT_ENV = "GRAPE_OBS_DASHBOARD_GENERATE_SESSION_DELETE_TIMEOUT_SECONDS"
JOB_TTL_SECONDS_ENV = "GRAPE_OBS_DASHBOARD_GENERATE_JOB_TTL_SECONDS"
JOB_MAX_ENTRIES_ENV = "GRAPE_OBS_DASHBOARD_GENERATE_JOB_MAX_ENTRIES"
JOB_MAX_RUNNING_ENV = "GRAPE_OBS_DASHBOARD_GENERATE_JOB_MAX_RUNNING"
JOB_MAX_PENDING_ENV = "GRAPE_OBS_DASHBOARD_GENERATE_JOB_MAX_PENDING"
ERROR_MAX_CHARS_ENV = "GRAPE_OBS_DASHBOARD_GENERATE_ERROR_MAX_CHARS"
_MAX_COMPONENTS = store.MAX_COMPONENTS

JOB_STATE_OK = "ok"
JOB_STATE_NOT_FOUND = "not_found"
JOB_STATE_FORBIDDEN = "forbidden"

_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()
_EXECUTOR: Optional[ThreadPoolExecutor] = None


class GenerateBusy(RuntimeError):
    pass


class GenerateError(Exception):
    """生成失败（解析/校验/引擎），路由层 422 + 原因。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _required_positive_int(name: str) -> int:
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        raise GenerateError(f"生成能力未配置：缺少环境变量 {name}")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise GenerateError(f"生成能力配置非法：{name} 必须为正整数")
    if value <= 0:
        raise GenerateError(f"生成能力配置非法：{name} 必须为正整数")
    return value


def _optional_positive_int(name: str) -> Optional[int]:
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        log.warning(f"dashboard_generate: invalid {name}={raw!r}; cleanup disabled")
        return None
    if value <= 0:
        log.warning(f"dashboard_generate: invalid {name}={raw!r}; cleanup disabled")
        return None
    return value


def _non_negative_number(name: str) -> Optional[float]:
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def _non_negative_int(name: str) -> Optional[int]:
    value = _non_negative_number(name)
    if value is None or not value.is_integer():
        return None
    return int(value)


def _job_ttl_seconds() -> Optional[float]:
    return _non_negative_number(JOB_TTL_SECONDS_ENV)


def _job_max_entries() -> Optional[int]:
    return _non_negative_int(JOB_MAX_ENTRIES_ENV)


def _job_max_running() -> int:
    raw = _non_negative_int(JOB_MAX_RUNNING_ENV)
    return 1 if raw is None else max(1, raw)


def _job_max_pending() -> int:
    raw = _non_negative_int(JOB_MAX_PENDING_ENV)
    return 0 if raw is None else raw


def _error_max_chars() -> Optional[int]:
    return _non_negative_int(ERROR_MAX_CHARS_ENV)


def _executor() -> ThreadPoolExecutor:
    global _EXECUTOR
    if _EXECUTOR is None:
        with _JOBS_LOCK:
            if _EXECUTOR is None:
                _EXECUTOR = ThreadPoolExecutor(
                    max_workers=_job_max_running(),
                    thread_name_prefix="obs-dashboard-generate")
    return _EXECUTOR


def _prune_locked(now: float) -> None:
    ttl = _job_ttl_seconds()
    if ttl is not None:
        for key, job in list(_JOBS.items()):
            if (job.get("status") in ("done", "error")
                    and now - float(job.get("updated_at") or 0) > ttl):
                _JOBS.pop(key, None)
    max_entries = _job_max_entries()
    if max_entries is None:
        for key, job in list(_JOBS.items()):
            if job.get("status") in ("done", "error"):
                _JOBS.pop(key, None)
        return
    overflow = len(_JOBS) - max_entries
    if overflow > 0:
        finished = [(k, v) for k, v in _JOBS.items()
                    if v.get("status") in ("done", "error")]
        for key, _job in sorted(finished, key=lambda kv: kv[1].get("created_at") or 0)[:overflow]:
            _JOBS.pop(key, None)


def _live_locked() -> int:
    return sum(1 for job in _JOBS.values() if job.get("status") == "running")


def start_generate_job(user: Dict[str, Any], user_request: str,
                       repo_key: str = "") -> str:
    request = str(user_request or "").strip()
    if not request:
        raise GenerateError("需求描述为空")
    if not _catalog_prompt_block(user):
        raise GenerateError("指标目录为空（无可绑定指标）")
    _required_positive_int(GENERATE_TIMEOUT_ENV)
    _required_positive_int(MAX_PROMPT_CHARS_ENV)

    job_id = uuid.uuid4().hex
    owner = str(user.get("id") or "")
    now = time.time()
    with _JOBS_LOCK:
        _prune_locked(now)
        if _live_locked() >= _job_max_running() + _job_max_pending():
            raise GenerateBusy("看板生成任务繁忙，请稍后重试")
        _JOBS[job_id] = {
            "job_id": job_id,
            "owner_user_id": owner,
            "status": "running",
            "result": None,
            "error": "",
            "error_status": 200,
            "created_at": now,
            "updated_at": now,
        }

    def _run() -> None:
        try:
            out = generate_dashboard(user, request, repo_key=repo_key)
            status, result, error, error_status = "done", out, "", 200
        except GenerateError as exc:
            status, result, error, error_status = "error", None, exc.reason, 422
        except Exception as exc:  # noqa: BLE001
            log.warning(f"dashboard_generate: async job failed: {exc}")
            status, result, error, error_status = "error", None, str(exc), 500
        limit = _error_max_chars()
        if error and limit is not None:
            error = error[:limit]
        with _JOBS_LOCK:
            job = _JOBS.get(job_id)
            if job is None:
                return
            job.update({
                "status": status,
                "result": result,
                "error": error,
                "error_status": error_status,
                "updated_at": time.time(),
            })

    _executor().submit(_run)
    return job_id


def lookup_generate_job(job_id: str, user: Dict[str, Any]):
    owner = str(user.get("id") or "")
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return JOB_STATE_NOT_FOUND, None
        if str(job.get("owner_user_id") or "") != owner:
            return JOB_STATE_FORBIDDEN, None
        ttl = _job_ttl_seconds()
        if (ttl is not None and job.get("status") in ("done", "error")
                and time.time() - float(job.get("updated_at") or 0) > ttl):
            _JOBS.pop(job_id, None)
            return JOB_STATE_NOT_FOUND, None
        return JOB_STATE_OK, dict(job)


def _catalog_prompt_block(user: Dict[str, Any]) -> str:
    """把调用者可见 catalog 压成 prompt 用的紧凑清单。"""
    lines: List[str] = []
    for m, spec in sorted(dashboard_catalog.visible_catalog(user).items()):
        zh = (spec.get("viz") or {}).get("description_zh") or m
        dims = ",".join(spec.get("dims") or []) or "-"
        sug = ",".join((spec.get("viz") or {}).get("suggested") or ["line"])
        lines.append(f"- {m}（{zh}；维度:{dims}；建议组件:{sug}）")
    return "\n".join(lines)


def _prompt(user_request: str, catalog_block: str, max_prompt_chars: int) -> str:
    return f"""你是可观测性看板生成器。根据指标目录和用户需求，输出一个自定义看板的 JSON 布局。

【指标目录】
{catalog_block}

【组件类型】line（折线）、area（面积）、bar（柱状）、kpi（单值大数字）、table（明细表，source=logs|events）
【时间范围】只能是 1h / 6h / 24h / 7d
【网格】12 列；layout 用 {{x,y,w,h}}，x+w 不得超 12，w>=3，h 建议 4 或 8；组件数量不超过 {_MAX_COMPONENTS} 个
【用户需求】{user_request[:max_prompt_chars]}

【输出要求】只输出一个 JSON 对象，不要 markdown 代码块标记，不要解释文字。格式：
{{"title": "看板标题", "components": [{{"id": "c1", "type": "line", "binding": {{"metric": "指标名", "range": "24h"}}, "layout": {{"x": 0, "y": 0, "w": 6, "h": 8}}}}]}}
binding.metric 必须来自上面的指标目录；binding.type=table 时 binding.source 填 logs 或 events。"""


def _extract_json(text: str) -> Dict[str, Any]:
    """从 LLM 输出提取第一个 JSON 对象（容忍 ```json 包裹与前后噪声）。"""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    # 找第一个 { 与最后一个 } 之间
    start = t.find("{")
    end = t.rfind("}")
    if start < 0 or end <= start:
        raise GenerateError("LLM 输出中未找到 JSON 对象")
    try:
        obj = json.loads(t[start:end + 1])
    except Exception as e:
        raise GenerateError(f"LLM 输出 JSON 解析失败: {e}")
    if not isinstance(obj, dict):
        raise GenerateError("LLM 输出不是 JSON 对象")
    return obj


def _hermes_generate(prompt: str) -> str:
    """调 hermes CLI 单轮生成（-Q：session_id 走 stderr；--source 打标）。"""
    timeout = _required_positive_int(GENERATE_TIMEOUT_ENV)
    try:
        r = subprocess.run(
            ["hermes", "chat", "-q", prompt, "--yolo", "-Q",
             "--source", "obs-dashboard-gen"],
            capture_output=True, text=True, timeout=timeout,
            stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise GenerateError("生成引擎不可用（hermes CLI 未安装）")
    except subprocess.TimeoutExpired:
        raise GenerateError(f"生成引擎超时（>{timeout}s）")
    if r.returncode != 0:
        raise GenerateError(f"生成引擎退出码 {r.returncode}: {(r.stderr or '')[:200]}")
    out = (r.stdout or "").strip()
    if not out:
        raise GenerateError("生成引擎返回空输出")
    _cleanup_session(r.stderr or "")
    return out


def _cleanup_session(stderr: str) -> None:
    """-Q 模式 session_id 在 stderr，生成完删掉会话（不污染历史）。"""
    m = re.search(r"^session_id:\s*(\d{8}_\d{6}_[a-f0-9]{6})", stderr, re.MULTILINE)
    if not m:
        return
    timeout = _optional_positive_int(SESSION_DELETE_TIMEOUT_ENV)
    if timeout is None:
        log.debug(f"dashboard_generate: session cleanup disabled; "
                  f"set {SESSION_DELETE_TIMEOUT_ENV} to enable")
        return
    try:
        subprocess.run(["hermes", "sessions", "delete", m.group(1).strip(), "--yes"],
                       capture_output=True, text=True, timeout=timeout,
                       stdin=subprocess.DEVNULL)
    except Exception as _de:  # noqa: BLE001 - 会话清理尽力而为（留痕）
        log.debug(f"dashboard_generate: hermes session cleanup failed: {_de}")


def generate_dashboard(user: Dict[str, Any], user_request: str,
                        repo_key: str = "") -> Dict[str, Any]:
    """对话生成入口：需求 → 校验通过的布局声明（含 name）。

    返回 {name, repo_key, layout}（与 POST /obs/dashboards 的 body 同形状），
    校验用 validate_layout —— 与手动保存同一条规则，无第二口径。
    """
    user_request = str(user_request or "").strip()
    if not user_request:
        raise GenerateError("需求描述为空")
    catalog_block = _catalog_prompt_block(user)
    if not catalog_block:
        raise GenerateError("指标目录为空（无可绑定指标）")

    _required_positive_int(GENERATE_TIMEOUT_ENV)
    max_prompt_chars = _required_positive_int(MAX_PROMPT_CHARS_ENV)
    raw = _hermes_generate(_prompt(user_request, catalog_block, max_prompt_chars))
    obj = _extract_json(raw)

    title = str(obj.get("title") or "").strip() or "生成的看板"
    comps = obj.get("components")
    if not isinstance(comps, list) or not comps:
        raise GenerateError("LLM 未生成任何组件")

    # 手动补齐 id（LLM 常漏）
    for i, c in enumerate(comps):
        if isinstance(c, dict) and not (c.get("id") or "").strip():
            c["id"] = f"c{i + 1}"

    layout = {"schema_version": 1, "title": title,
              "grid": {"cols": store.GRID_COLS}, "components": comps}
    try:
        norm = store.validate_layout(user, layout)
    except store.LayoutValidationError as e:
        raise GenerateError(f"生成结果未通过保存校验: {e.reason}")
    name = title[:store.MAX_TITLE_LEN]
    return {"name": name, "repo_key": repo_key or "", "layout": norm}
