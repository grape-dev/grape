from __future__ import annotations

import os

# Issue #7358：跳过前端预渲染的显式降级开关。默认关闭；开启时任务输出必须带降级
# 标注，避免把「产物缺失」误判成构建成功。

SKIP_ENV = "GRAPE_SKIP_PRERENDER"
DEGRADED_ENV = "GRAPE_DEGRADED_PRERENDER"
DEGRADED_REASON_ENV = "GRAPE_PRERENDER_SKIP_REASON"
DEGRADED_STEPS_ENV = "GRAPE_PRERENDER_SKIP_STEPS"

_TRUTHY = ("1", "true", "yes", "on", "y")
AFFECTED_STEPS = ("frontend-prerender",)

DEGRADE_REASON = (
    f"{SKIP_ENV} 已开启：本次跳过前端预渲染步骤，产物可能不含预渲染页面；"
    "任务输出与结果摘要必须标注该降级原因及受影响步骤。"
)
SKIP_DIRECTIVE = (
    f"跳过受影响步骤 {','.join(AFFECTED_STEPS)}（不要运行 puppeteer/playwright "
    "或其它前端预渲染构建）；在最终 conclusion 与 issue_summary 中写明降级原因与 "
    "affected_steps。"
)


def skip_enabled(env: dict | None = None) -> bool:
    raw = (env or {}).get(SKIP_ENV)
    if raw is None:
        raw = os.environ.get(SKIP_ENV, "")
    return str(raw or "").strip().lower() in _TRUTHY


def degradation_note(env: dict | None = None) -> str:
    env = env if isinstance(env, dict) else {}
    marked = str(env.get(DEGRADED_ENV) or "").strip().lower() in _TRUTHY
    if not skip_enabled(env) and not marked:
        return ""
    reason = str(env.get(DEGRADED_REASON_ENV) or DEGRADE_REASON)
    return f"[degraded] {reason} affected_steps={','.join(AFFECTED_STEPS)}"


def annotate_result_text(env: dict | None, text: str) -> str:
    """Prefix the degrade marker so every reported result carries the skip reason."""
    note = degradation_note(env)
    if not note:
        return text or ""
    body = text or ""
    if note in body:
        return body
    return f"{note}\n\n{body}" if body else note


def apply_skip_prerender(env: dict | None, prompt: str = "") -> dict:
    """Mark the task env/prompt when prerender is explicitly skipped."""
    env = env if isinstance(env, dict) else {}
    out = {"enabled": False, "reason": "", "prompt": prompt, "note": ""}
    if not skip_enabled(env):
        return out
    out["enabled"] = True
    out["reason"] = DEGRADE_REASON
    env[DEGRADED_ENV] = "true"
    env[DEGRADED_REASON_ENV] = DEGRADE_REASON
    env[DEGRADED_STEPS_ENV] = ",".join(AFFECTED_STEPS)
    note = degradation_note(env)
    out["note"] = note
    block = f"{note}\n{SKIP_DIRECTIVE}"
    out["prompt"] = prompt if note in (prompt or "") else f"{prompt or ''}\n\n{block}"
    return out


TASK_ENV_KEY = "_prerender_skip_env"
_DEGRADE_KEYS = (SKIP_ENV, DEGRADED_ENV, DEGRADED_REASON_ENV, DEGRADED_STEPS_ENV)


def apply_skip_prerender_to_task(task, env: dict | None, prompt: str = "") -> dict:
    """Apply the skip marker and keep the degrade env on the task for reporting.

    The worker reports completion and failure from a different scope than the one
    that assembles the task env, so the degrade fields must ride on the task dict
    for ``annotate_task_result_text`` to find them.
    """
    out = apply_skip_prerender(env, prompt)
    if isinstance(task, dict):
        task[TASK_ENV_KEY] = {key: (env or {}).get(key) for key in _DEGRADE_KEYS}
    return out


def annotate_task_result_text(task, text: str) -> str:
    """Prefix the degrade marker on a terminal report using the task's stored env."""
    env = task.get(TASK_ENV_KEY) if isinstance(task, dict) else None
    return annotate_result_text(env if isinstance(env, dict) else None, text)


def apply_skip_prerender_logged(task, env: dict | None, prompt: str,
                                log, tag: str) -> str:
    """Wire the skip marker into a task with one log line, never raising."""
    try:
        out = apply_skip_prerender_to_task(task, env, prompt)
        if out["enabled"]:
            log.warning(f"{tag}: prerender skipped (degrade): {out['reason']}")
        return out["prompt"]
    except Exception as exc:
        log.warning(f"{tag}: prerender degrade marker skipped: {exc}")
        return prompt
