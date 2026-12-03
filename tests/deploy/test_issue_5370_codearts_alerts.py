"""Issue #5370（PR #2879 第 4 轮复审 F1）：codearts 残留指标的数据通路门禁。

远端 worker 上没有 prometheus_client、agent 进程也没有 /metrics —— 节点序列只能由心跳
落库后由控制面采样（grape_node_codearts_tasks_residual_*）。若告警继续写进程内
grape_codearts_tasks_residual_*（无 host 标签），远端节点会「永远不触发」，这里钉住
该告警必须走心跳派生的节点序列。
"""
from pathlib import Path

import yaml

ALERTS = Path(__file__).resolve().parents[2] / "deploy" / "alerts.yml"


def _rules() -> dict:
    doc = yaml.safe_load(ALERTS.read_text(encoding="utf-8"))
    out = {}
    for group in doc.get("groups", []):
        for rule in group.get("rules", []):
            if rule.get("alert"):
                out[rule["alert"]] = rule
    return out


def test_residual_alert_uses_heartbeat_derived_node_series():
    rules = _rules()
    rule = rules["GrapeCodeartsTasksResidualHigh"]
    # 必须走心跳落库 → 控制面按 host 采样得到的 node 序列，而非 worker 进程内 gauge
    assert "grape_node_codearts_tasks_residual_dirs" in rule["expr"]
    assert "grape_node_codearts_tasks_residual_bytes" in rule["expr"]
    # 阈值口径：>50 目录 或 >20GiB 占用
    assert "> 50" in rule["expr"]
    assert "(20 * 1024 * 1024 * 1024)" in rule["expr"]
    assert rule["labels"]["severity"] == "warning"
