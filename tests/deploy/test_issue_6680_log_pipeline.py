"""Issue #6680：compose 拓扑应用日志采集链路与断流告警的配置契约。

beta（compose 五容器）应用日志在 Loki 30 天零条的根因是栈内无采集路径。本测试钉死
配置层的公开契约：compose 有 alloy 采集服务、compose 配置含 docker 发现与标签映射、
断流告警按 (env, service_name) 显式覆盖 beta/prod × 四服务、README 有可复现的 Loki
自检命令；宿主机四进程版保持等价（非回归）。
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
COMPOSE = os.path.join(ROOT, "deploy", "docker-compose.yml")
ALLOY_COMPOSE = os.path.join(ROOT, "deploy", "alloy-config.compose.alloy")
ALLOY_HOST = os.path.join(ROOT, "deploy", "alloy-config.alloy")
ALERTS_GRAFANA = os.path.join(ROOT, "deploy", "grafana", "alerts", "alerts-grape-logstream.json")
DEPLOY_README = os.path.join(ROOT, "deploy", "README.md")

SERVICES = ("grape-mgmt", "grape-event", "grape-worker", "grape-insight", "nginx-gateway")
ENVS = ("beta", "prod")


def _compose():
    pytest.importorskip("yaml")
    import yaml
    with open(COMPOSE, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _alloy_compose():
    return open(ALLOY_COMPOSE, encoding="utf-8").read()


def _alert_rules():
    with open(ALERTS_GRAFANA, encoding="utf-8") as f:
        return json.load(f)["rules"]


class TestComposeAlloyService:
    def test_alloy_service_present_with_readonly_mounts(self):
        svc = _compose()["services"]["alloy"]
        volumes = svc.get("volumes", [])
        joined = " ".join(v if isinstance(v, str) else json.dumps(v) for v in volumes)
        assert "/var/run/docker.sock" in joined, "alloy 需挂 docker socket 才能发现/直读容器日志"
        assert "/var/lib/docker/containers" in joined, "compose 容器为 json-file，目录须只读可见"
        # 短语法 "- host:container:ro" 与长语法 {mode: ro} 都认
        assert ":ro" in joined or '"mode": "ro"' in joined, "socket 与容器目录必须只读挂载"

    def test_alloy_mounts_compose_config_and_env_defaults(self):
        svc = _compose()["services"]["alloy"]
        mounts = " ".join(str(m) for m in svc.get("volumes", []))
        assert "/etc/alloy/config.alloy" in mounts, "compose 版配置须挂载进容器"
        envs = {e.split("=")[0]: e for e in svc.get("environment", [])}
        assert "GRAPE_ENV" in envs and "beta" in envs["GRAPE_ENV"], "env 标签默认 beta"
        assert "GRAPE_JOB" in envs, "job 标签须可注入（与现网 job=grape-beta 对齐）"
        assert "GRAPE_LOKI_URL" in envs, "Loki 写入地址须可配置"
        assert svc.get("restart") == "unless-stopped", "alloy 随栈自愈"


class TestComposeAlloyConfig:
    def test_discovers_and_reads_docker_containers(self):
        cfg = _alloy_compose()
        assert 'discovery.docker' in cfg, "须按 docker API 发现容器"
        assert 'loki.source.docker' in cfg, "须直读容器日志（json-file 经 socket tail）"
        assert "unix:///var/run/docker.sock" in cfg
        assert 'loki.write' in cfg, "须有 Loki 写出端点"

    def test_maps_all_five_container_names_to_service_name(self):
        cfg = _alloy_compose()
        for container, service in [
            ("grape-server", "grape-mgmt"),
            ("grape-event-server", "grape-event"),
            ("grape-worker-server", "grape-worker"),
            ("grape-insight-server", "grape-insight"),
            ("grape-nginx", "nginx-gateway"),
        ]:
            assert container in cfg and f'"{service}"' in cfg, \
                f"容器 {container} 须映射为 service_name={service}"

    def test_keep_rule_limits_to_mapped_containers(self):
        import re
        cfg = re.sub(r"[ \t]+", " ", _alloy_compose())
        assert 'action = "keep"' in cfg, "非五容器的流不得进入 Loki"

    def test_env_label_injected_from_environment(self):
        cfg = _alloy_compose()
        assert 'GRAPE_ENV' in cfg, "env 标签从容器环境变量注入（默认 beta）"

    def test_host_config_stays_equivalent(self):
        # 四进程宿主机版非回归：本 Issue 不得改动其采集与派生链路
        cfg = open(ALLOY_HOST, encoding="utf-8").read()
        for role in ("mgmt", "event", "worker", "insight"):
            assert f"/tmp/grape-{role}.log" in cfg
        assert "/var/log/nginx/access.log" in cfg and "/var/log/nginx/error.log" in cfg
        assert 'nginx_upstream_502_total' in cfg, "502 派生指标链路不得破坏"


class TestLogStreamAlert:
    def test_single_rule_covers_all_env_service_combinations(self):
        rules = _alert_rules()
        assert len(rules) == 1, "断流检测一条规则承担全部 (env, service_name) 组合"
        expr = " ".join(rules[0]["data"][0]["model"]["expr"].split())
        for env in ENVS:
            for service in SERVICES[:-1]:  # 断流只盯四应用服务，网关已有独立指标
                assert f'{{env="{env}", service_name="{service}"}}' in expr, \
                    f"缺 {env}/{service} 组合"

    def test_uses_absent_over_time_not_bare_count(self):
        expr = " ".join(_alert_rules()[0]["data"][0]["model"]["expr"].split())
        assert "absent_over_time" in expr, \
            "count_over_time 对窗口内无数据的流不产样本，==0 永不触发；须用 absent_over_time"
        assert ' or ' in expr, "多组合须并集进一条规则，告警实例自带 (env, service_name)"

    def test_nodata_and_error_states_are_explicit(self):
        rule = _alert_rules()[0]
        assert rule["noDataState"] == "OK", "无序列=全部正常流动，不得误报"
        assert rule["execErrState"] == "Alerting", "查询失败不得静默成 OK"
        assert rule["for"] == "2m", "须有 for 抑制瞬时抖动"
        assert rule["condition"] == "C"
        assert rule["data"][1]["model"]["expression"].replace(" ", "") == "$A>0"

    def test_uses_loki_datasource_and_existing_group(self):
        rule = _alert_rules()[0]
        assert rule["data"][0]["datasourceUid"] == "loki", "走 Loki 数据源（导入脚本按类型映射 uid）"
        assert rule["ruleGroup"] == "grape-sre", "与现有告警同组，走同一供给脚本"

    def test_query_window_matches_documented_sla(self):
        expr = _alert_rules()[0]["data"][0]["model"]["expr"]
        assert "[10m]" in expr, "断流窗口 10 分钟（README 口径：连续 10 分钟无新增行）"


class TestReadmeSelfCheck:
    def test_documents_pipeline_and_curl_loki_check(self):
        readme = open(DEPLOY_README, encoding="utf-8").read()
        assert "Issue #6680" in readme
        assert "/loki/api/v1/query" in readme, "须给 curl 查询 Loki 的自检命令"
        assert "alloy-config.compose.alloy" in readme, "compose 链路须成文"
        assert "alloy-config.alloy" in readme, "四进程链路须成文"
        assert "断流" in readme, "断流告警的触发/恢复验证须成文"
