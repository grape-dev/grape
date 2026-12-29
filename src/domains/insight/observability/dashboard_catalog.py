"""指标目录（catalog）：用户自定义看板的「能力边界」（设计文档 §3.2）。

阶段 A 独立设计尚未实施；本模块按设计文档 §3.2 的 v1 口径，在既有
metric_rollup.ALL_METRICS 与 obs_metrics_series 端点实际能力之上声明
metric 目录（dims/单位/聚合/可视化建议/visibility）。阶段 A 上线后，
本目录的 series 取数应切换到 /api/obs/q/*（骨架一致），声明层不动。

边界铁律：
- visibility: user|admin —— admin 级 metric（平台运维面）不进普通用户目录，
  越权查询按 RepoNotVisible 同思路 → 路由层 404
- catalog 本身不含数据；数据鉴权在查询侧实时判定

双语描述：description_zh/description_en 双字段并存——
服务端 LLM 生成（dashboard_generate）用 zh；前端 UserDashboards.vue 按当前
locale（G.I18N.getLang()）选择展示语言，英文界面不再显示中文指标说明。
"""

from __future__ import annotations

from typing import Any, Dict

from src.domains.insight.observability import metric_rollup

# metric → 目录声明。dims 与 obs_metrics_series / 阶段A §2.2 实际参数集一致
# （repo/user/agent/engine）；阶段A不支持多值逗号。
_CATALOG: Dict[str, Dict[str, Any]] = {
    "task_success_rate": {
        "dims": ["repo", "user", "agent", "engine"], "unit": "ratio",
        "aggregation": "mean", "visibility": "user", "kind": "timeseries",
        "viz": {"suggested": ["line", "area", "kpi"],
                "min_bucket_seconds": 60, "description_zh": "任务成功率", "description_en": "Task success rate"},
    },
    "task_done": {
        "dims": ["repo"], "unit": "count", "aggregation": "sum",
        "visibility": "user", "kind": "timeseries",
        "viz": {"suggested": ["line", "bar"], "min_bucket_seconds": 60,
                "description_zh": "完成任务数", "description_en": "Completed tasks"},
    },
    "task_failed": {
        "dims": ["repo"], "unit": "count", "aggregation": "sum",
        "visibility": "user", "kind": "timeseries",
        "viz": {"suggested": ["line", "bar"], "min_bucket_seconds": 60,
                "description_zh": "失败任务数", "description_en": "Failed tasks"},
    },
    "task_enqueued": {
        "dims": ["repo"], "unit": "count", "aggregation": "sum",
        "visibility": "user", "kind": "timeseries",
        "viz": {"suggested": ["line", "bar"], "min_bucket_seconds": 60,
                "description_zh": "入队任务数", "description_en": "Enqueued tasks"},
    },
    "task_cancelled": {
        "dims": ["repo"], "unit": "count", "aggregation": "sum",
        "visibility": "user", "kind": "timeseries",
        "viz": {"suggested": ["line"], "min_bucket_seconds": 60,
                "description_zh": "取消任务数", "description_en": "Cancelled tasks"},
    },
    "task_timeout": {
        "dims": ["repo"], "unit": "count", "aggregation": "sum",
        "visibility": "user", "kind": "timeseries",
        "viz": {"suggested": ["line"], "min_bucket_seconds": 60,
                "description_zh": "超时失败任务数", "description_en": "Timed-out tasks"},
    },
    "task_duration_avg": {
        "dims": ["repo"], "unit": "seconds", "aggregation": "mean",
        "visibility": "user", "kind": "timeseries",
        "viz": {"suggested": ["line"], "min_bucket_seconds": 60,
                "description_zh": "任务平均耗时（秒）", "description_en": "Average task duration (s)"},
    },
    "task_duration_p95": {
        "dims": ["repo"], "unit": "seconds", "aggregation": "p95",
        "visibility": "user", "kind": "timeseries",
        "viz": {"suggested": ["line", "kpi"], "min_bucket_seconds": 60,
                "description_zh": "任务 P95 耗时（秒）", "description_en": "Task duration P95 (s)"},
    },
    "task_queue_wait_avg": {
        "dims": ["repo"], "unit": "seconds", "aggregation": "mean",
        "visibility": "user", "kind": "timeseries",
        "viz": {"suggested": ["line"], "min_bucket_seconds": 60,
                "description_zh": "平均排队等待（秒）", "description_en": "Average queue wait (s)"},
    },
    "task_queue_wait_p95": {
        "dims": ["repo"], "unit": "seconds", "aggregation": "p95",
        "visibility": "user", "kind": "timeseries",
        "viz": {"suggested": ["line", "kpi"], "min_bucket_seconds": 60,
                "description_zh": "排队等待 P95（秒）", "description_en": "Queue wait P95 (s)"},
    },
    "token_total": {
        "dims": ["repo"], "unit": "tokens", "aggregation": "sum",
        "visibility": "user", "kind": "timeseries",
        "viz": {"suggested": ["line", "bar"], "min_bucket_seconds": 3600,
                "description_zh": "Token 总消耗", "description_en": "Total token usage"},
    },
    "token_input": {
        "dims": ["repo"], "unit": "tokens", "aggregation": "sum",
        "visibility": "user", "kind": "timeseries",
        "viz": {"suggested": ["line"], "min_bucket_seconds": 3600,
                "description_zh": "输入 Token", "description_en": "Input tokens"},
    },
    "token_output": {
        "dims": ["repo"], "unit": "tokens", "aggregation": "sum",
        "visibility": "user", "kind": "timeseries",
        "viz": {"suggested": ["line"], "min_bucket_seconds": 3600,
                "description_zh": "输出 Token", "description_en": "Output tokens"},
    },
    "token_cache": {
        "dims": ["repo"], "unit": "tokens", "aggregation": "sum",
        "visibility": "user", "kind": "timeseries",
        "viz": {"suggested": ["line"], "min_bucket_seconds": 3600,
                "description_zh": "缓存命中 Token", "description_en": "Cache-hit tokens"},
    },
    # ---- admin 级（平台运维面，不进普通用户目录） ----
    "runtimes_online": {
        "dims": [], "unit": "count", "aggregation": "gauge",
        "visibility": "admin", "kind": "timeseries",
        "viz": {"suggested": ["line", "kpi"], "min_bucket_seconds": 60,
                "description_zh": "在线引擎数（平台）",
                "description_en": "Online engines (platform)"},
    },
    "engine_avail_online": {
        "dims": [], "unit": "count", "aggregation": "sum",
        "visibility": "admin", "kind": "timeseries",
        "viz": {"suggested": ["line"], "min_bucket_seconds": 3600,
                "description_zh": "引擎可用（在线）样本数（平台）",
                "description_en": "Engine availability samples, online (platform)"},
    },
    "engine_avail_total": {
        "dims": [], "unit": "count", "aggregation": "sum",
        "visibility": "admin", "kind": "timeseries",
        "viz": {"suggested": ["line"], "min_bucket_seconds": 3600,
                "description_zh": "引擎可用性样本总数（平台）",
                "description_en": "Engine availability samples, total (platform)"},
    },
    "cascade_compensation": {
        "dims": ["repo"], "unit": "count", "aggregation": "sum",
        "visibility": "admin", "kind": "timeseries",
        "viz": {"suggested": ["line"], "min_bucket_seconds": 60,
                "description_zh": "事件回报丢失补偿次数（平台）",
                "description_en": "Event-report loss compensations (platform)"},
    },
}

# 与 metric_rollup 对账：目录必须覆盖全部可查 metric（缺失即目录漏报）
for _m in metric_rollup.ALL_METRICS:
    if _m not in _CATALOG:  # pragma: no cover - 对账守卫
        raise RuntimeError(f"dashboard catalog missing metric: {_m}")


def _is_admin_user(user: Dict[str, Any]) -> bool:
    """admin 判定口径：组织 owner/admin（require_org_admin 同判据，不另造）。"""
    return (user.get("org_role") or "") in ("owner", "admin")


def visible_catalog(user: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """调用者可见的 catalog：{metric: spec}。admin 级 metric 仅 admin 可见。"""
    is_admin = _is_admin_user(user)
    return {m: spec for m, spec in _CATALOG.items()
            if spec["visibility"] == "user" or is_admin}


def catalog_payload(user: Dict[str, Any]) -> Dict[str, Any]:
    """catalog 端点响应（§3.2 示例形状）。"""
    vis = visible_catalog(user)
    return {"metrics": [
        {"metric": m, "dims": spec["dims"], "unit": spec["unit"],
         "aggregation": spec["aggregation"], "visibility": spec["visibility"],
         "viz": spec["viz"]}
        for m, spec in sorted(vis.items())
    ]}
