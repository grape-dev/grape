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


def test_annotations_render_with_prometheus_builtin_templates_only():
    """PR #2851 架构第 5 轮 F-1 回归钉：注解只允许 Prometheus 内建模板。

    ``GrapeCodeartsTasksResidualHigh`` 的 summary 曾用 Helm/Sprig 的 ``default``
    管道函数——Prometheus 模板函数集没有它，触发时注解渲染抛
    ``function "default" not defined``、通知不可送达、``promtool check rules`` 红。
    """
    rule = _rules()["GrapeCodeartsTasksResidualHigh"]
    #: Prometheus/Alertmanager 模板没有的 Helm(Sprig) 扩展函数——出现即渲染失败。
    forbidden = ("default ", "toYaml", "b64enc", "required ")
    for field in ("summary", "description"):
        tpl = str(rule["annotations"].get(field, ""))
        for fn in forbidden:
            assert fn not in tpl, f"{field} 使用了非法模板函数 {fn.strip()!r}"
