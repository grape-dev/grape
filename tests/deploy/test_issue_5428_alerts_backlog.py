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
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
ALERTS = os.path.join(ROOT, "deploy", "alerts.yml")
DASHBOARD = os.path.join(ROOT, "deploy", "grafana", "dashboards", "grape-task-pipeline.json")
BACKLOG = "GrapeTaskQueueBacklog"
STUCK = "GrapeTaskStuck"


def _rules():
    pytest.importorskip("yaml")
    import yaml
    with open(ALERTS, encoding="utf-8") as f:
        return {r["alert"]: r for g in yaml.safe_load(f)["groups"] for r in g["rules"]}


def _rule_block(alert):
    """取规则原文块（含其上方整段连续注释），供注释口径断言。"""
    with open(ALERTS, encoding="utf-8") as f:
        lines = f.read().splitlines(keepends=True)
    idx = next(i for i, ln in enumerate(lines) if f"- alert: {alert}" in ln)
    start = idx
    while start > 0 and lines[start - 1].lstrip().startswith("#"):
        start -= 1
    return "".join(lines[start:idx + 1])


def _dashboard_target_exprs(title):
    with open(DASHBOARD, encoding="utf-8") as f:
        dash = json.load(f)
    panels = [p for p in dash.get("panels", []) if p.get("title") == title]
    assert panels, f"dashboard 缺少面板：{title}"
    return {t.get("refId"): t.get("expr") for t in panels[0].get("targets", [])}


class TestQueueBacklogRule:
    def test_expr_is_total_backlog_across_sources(self):
        """总量语义 = 先 max by (source) 去重多进程重复上报，再 sum；阈值 10 保持。"""
        expr = _rules()[BACKLOG]["expr"].strip()
        assert expr.startswith("sum(max by (source)(grape_task_queued))"), expr
        assert expr.endswith("> 10"), expr
        # 禁止退化为两种已知错误口径
        assert expr != "grape_task_queued > 10", "单类 agent 队列语义（少报 2~3 倍）"
        assert expr != "sum(grape_task_queued) > 10", "裸 sum 按进程数放大（实测 8 条 series）"

    def test_dispersion_scenario_old_vs_new(self):
        """分散积压差异记录（静态推导）：vod=8 / issue=9 / coding=7，总 24。

        - 旧口径 `grape_task_queued > 10`：每条序列最大 9 ≤ 10，不触发（少报）。
        - 新口径 `sum(max by (source)(grape_task_queued))`：去重求和 = 24 > 10，触发。
        多进程重复上报在 max by (source) 处塌缩，值不随 series 数翻倍。
        """
        series = [
            ("vod", "mgmt", 8), ("vod", "event", 8), ("vod", "worker", 8), ("vod", "insight", 8),
            ("issue", "mgmt", 9), ("issue", "event", 9), ("issue", "worker", 9), ("issue", "insight", 9),
            ("coding", "mgmt", 7), ("coding", "event", 7), ("coding", "worker", 7), ("coding", "insight", 7),
        ]
        per_series = [v for _, _, v in series]
        assert max(per_series) <= 10, "旧口径：单条序列 ≤ 10 不触发"
        dedup_by_source = {src: max(v for s, _, v in series if s == src) for src, _, _ in series}
        assert sum(dedup_by_source.values()) == 24, "新口径：总积压 24 > 10 触发"

    def test_description_matches_total_semantics(self):
        desc = _rules()[BACKLOG]["annotations"]["description"]
        assert "total" in desc.lower(), desc
        assert "across all agent types" in desc, f"description 须与总积压口径一致：{desc}"

    def test_rule_comment_documents_scope_and_seed_boundary(self):
        """注释须含：多进程去重口径说明 + 与应用侧按仓库维种子规则的边界。"""
        block = _rule_block(BACKLOG)
        assert "max by (source)" in block, "注释须说明先按 source 去重再求和的口径"
        assert "task_queue_backlog" in block, "注释须与应用侧种子规则 task_queue_backlog 划清边界"
        assert "仓库" in block, "应用侧种子规则是单仓库维度，边界须可读"


class TestTaskStuckRule:
    def test_expr_dedups_per_source_keeps_existence_semantics(self):
        """存在性语义不变（任一 source 有卡住任务即触发），仅加 max by (source) 去重防重复实例。"""
        expr = _rules()[STUCK]["expr"].strip()
        assert expr == "max by (source)(grape_task_stuck) > 0", expr


class TestDashboardQueries:
    def test_total_queued_stat_panel_deduped(self):
        expr = _dashboard_target_exprs("当前排队")["A"]
        assert expr == 'sum(max by (source)(grape_task_queued{env=~"$env"}))', expr

    def test_by_source_panel_deduped(self):
        """按来源面板：max 去重后单序列即真实值，不得再叠加 sum 按进程放大。"""
        exprs = _dashboard_target_exprs("队列深度（按来源）")
        assert exprs["A"] == 'max by (source)(grape_task_queued{env=~"$env"})', exprs["A"]
        assert exprs["B"] == 'max by (source)(grape_task_running{env=~"$env"})', exprs["B"]
        assert exprs["C"] == 'max by (source)(grape_task_stuck{env=~"$env"})', exprs["C"]

    def test_all_rule_exprs_and_dashboard_queries_are_valid_promql(self):
        """PromQL 语法校验（promtool 不可用环境下的结构化兜底；QA/SRE 可用 promtool 复核）。

        dashboard 表达式中的 Grafana 变量 $env 用占位值替换后解析。
        """
        promql_parser = pytest.importorskip("promql_parser")
        yaml_mod = pytest.importorskip("yaml")
        with open(ALERTS, encoding="utf-8") as f:
            for g in yaml_mod.safe_load(f)["groups"]:
                for r in g["rules"]:
                    promql_parser.parse(r["expr"])
        with open(DASHBOARD, encoding="utf-8") as f:
            for panel in json.load(f).get("panels", []):
                for t in panel.get("targets", []):
                    expr = (t.get("expr") or "").replace("$env", "placeholder")
                    if expr:
                        promql_parser.parse(expr)

    def test_dashboard_json_and_alerts_yaml_parse(self):
        pytest.importorskip("yaml")
        import yaml
        with open(DASHBOARD, encoding="utf-8") as f:
            json.load(f)
        with open(ALERTS, encoding="utf-8") as f:
            yaml.safe_load(f)
