"""Issue #5428：GrapeTaskQueueBacklog 求值口径 = 跨 source（agent_type）全平台总积压。

`grape_task_queued` 带 source（agent_type）标签，且同一 DB 快照会被多个业务进程
（mgmt/event/worker/insight）的 /metrics 重复导出（实测 8 条 series）。旧 expr
`grape_task_queued > 10` 是「单类 agent 队列 > 10」语义，积压分散时被少报 2~3 倍。
修正后口径统一为：先 `max by (source)` 去重多进程重复上报，再 `sum` 得全平台总积压。

口径边界（与应用侧种子规则并行、语义不同）：
- Prometheus 规则（本文件守卫对象）：全平台按 agent_type 维总积压，阈值 10 / for 10m。
- 应用侧 `task_queue_backlog`（src/domains/insight/observability/alerts.py）：
  按仓库维 sum（metric=task_queued，阈值 10 / for 600s），单仓口径。
  两者并行不替代，见 Issue #5428 Spec。
"""
import json
import os
import re

import promql_parser
import yaml

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
ALERTS = os.path.join(ROOT, "deploy", "alerts.yml")
DASHBOARD = os.path.join(ROOT, "deploy", "grafana", "dashboards", "grape-task-pipeline.json")
BACKLOG = "GrapeTaskQueueBacklog"
STUCK = "GrapeTaskStuck"


def _rules():
    with open(ALERTS, encoding="utf-8") as f:
        return {r["alert"]: r for g in yaml.safe_load(f)["groups"] for r in g["rules"]}


def _dashboard_target_exprs(title):
    with open(DASHBOARD, encoding="utf-8") as f:
        dash = json.load(f)
    panels = [p for p in dash.get("panels", []) if p.get("title") == title]
    assert panels, f"dashboard 缺少面板：{title}"
    return {t.get("refId"): t.get("expr") for t in panels[0].get("targets", [])}


def _compact(expr):
    return re.sub(r"\s+", "", expr)


class TestQueueBacklogRule:
    def test_expr_is_total_backlog_across_sources(self):
        """总量语义 = 先 max by (source) 去重多进程重复上报，再 sum；阈值 10 保持。"""
        expr = _rules()[BACKLOG]["expr"].strip()
        assert _compact(expr) == "sum(maxby(source)(grape_task_queued))>10", expr

    def test_description_matches_total_semantics(self):
        desc = _rules()[BACKLOG]["annotations"]["description"]
        assert "total" in desc.lower(), desc
        assert "across all agent types" in desc, f"description 须与总积压口径一致：{desc}"


class TestTaskStuckRule:
    def test_expr_dedups_per_source_keeps_existence_semantics(self):
        """存在性语义不变（任一 source 有卡住任务即触发），仅加 max by (source) 去重防重复实例。"""
        expr = _rules()[STUCK]["expr"].strip()
        assert _compact(expr) == "maxby(source)(grape_task_stuck)>0", expr


class TestDashboardQueries:
    def test_total_queued_stat_panel_deduped(self):
        expr = _dashboard_target_exprs("当前排队")["A"]
        assert _compact(expr) == _compact('sum(max by (source)(grape_task_queued{env=~"$env"}))'), expr

    def test_by_source_panel_deduped(self):
        """按来源面板：max 去重后单序列即真实值，不得再叠加 sum 按进程放大。"""
        exprs = _dashboard_target_exprs("队列深度（按来源）")
        assert _compact(exprs["A"]) == _compact('max by (source)(grape_task_queued{env=~"$env"})'), exprs["A"]
        assert _compact(exprs["B"]) == _compact('max by (source)(grape_task_running{env=~"$env"})'), exprs["B"]
        assert _compact(exprs["C"]) == _compact('max by (source)(grape_task_stuck{env=~"$env"})'), exprs["C"]

    def test_all_rule_exprs_and_dashboard_queries_are_valid_promql(self):
        """PromQL 语法校验（promql-parser 为 dev 依赖，缺失即失败不跳过）。

        dashboard 表达式中的 Grafana 变量 $env 用占位值替换后解析。
        """
        with open(ALERTS, encoding="utf-8") as f:
            for g in yaml.safe_load(f)["groups"]:
                for r in g["rules"]:
                    promql_parser.parse(r["expr"])
        with open(DASHBOARD, encoding="utf-8") as f:
            for panel in json.load(f).get("panels", []):
                for t in panel.get("targets", []):
                    expr = (t.get("expr") or "").replace("$env", "placeholder")
                    if expr:
                        promql_parser.parse(expr)
