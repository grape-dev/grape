"""Issue #6680：compose 拓扑应用日志采集链路与断流告警的配置契约。

beta（compose 五容器）应用日志在 Loki 30 天零条的根因是栈内无采集路径。本测试钉死
配置层的公开契约：compose 有 alloy 采集服务、compose 配置含 docker 发现与标签映射、
断流告警按 (env, service_name) 显式覆盖 beta/prod × 四服务、README 有可复现的 Loki
自检命令；宿主机四进程版保持等价（非回归）。

审查修正（PR #3657 复审意见）：GRAPE_ENV/GRAPE_JOB/GRAPE_LOKI_URL 统一经栈级
../.env 注入（alloy 与四应用服务同一 env_file 口径），beta 缺省回落收进 alloy 配置的
coalesce——compose environment 插值默认会覆盖 env_file 注入，是覆盖路径断裂的根因。
"""
import json
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
COMPOSE = os.path.join(ROOT, "deploy", "docker-compose.yml")
ALLOY_COMPOSE = os.path.join(ROOT, "deploy", "alloy-config.compose.alloy")
ALLOY_HOST = os.path.join(ROOT, "deploy", "alloy-config.alloy")
ALERTS_GRAFANA = os.path.join(ROOT, "deploy", "grafana", "alerts", "alerts-grape-logstream.json")
DEPLOY_README = os.path.join(ROOT, "deploy", "README.md")
GRAFANA_README = os.path.join(ROOT, "deploy", "grafana", "README.md")

APP_SERVICES = ("grape-mgmt", "grape-event", "grape-worker", "grape-insight")
GATEWAY_SERVICE = "nginx-gateway"
SERVICES = APP_SERVICES + (GATEWAY_SERVICE,)
ENVS = ("beta", "prod")

CONTAINER_TO_SERVICE = {
    "grape-server": "grape-mgmt",
    "grape-event-server": "grape-event",
    "grape-worker-server": "grape-worker",
    "grape-insight-server": "grape-insight",
    "grape-nginx": "nginx-gateway",
}

LOKI_DEFAULT = "http://172.16.12.78:3100/loki/api/v1/push"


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


def _service_name_rule_pairs(cfg):
    """按 rule 块提取 (regex, replacement) 对：容器名→service_name 的映射契约。"""
    pairs = []
    for block in re.findall(r"rule\s*\{([^{}]+)\}", cfg, re.S):
        if "service_name" not in block:
            continue
        m = re.search(r'regex\s*=\s*"([^"]+)"', block)
        t = re.search(r'replacement\s*=\s*"([^"]+)"', block)
        if m and t:
            pairs.append((m.group(1), t.group(1)))
    return pairs


def _apply_rules(pairs, container):
    """模拟 relabel 顺序求值：返回容器名经 (regex, replacement) 规则映射出的 service_name。"""
    for pattern, replacement in pairs:
        m = re.fullmatch(pattern, "/" + container)
        if m:
            return re.sub(r"\$(\d)", lambda g: m.group(int(g.group(1))), replacement)
    return None


class TestComposeAlloyService:
    def test_alloy_service_present_with_readonly_mounts(self):
        svc = _compose()["services"]["alloy"]
        volumes = svc.get("volumes", [])
        joined = " ".join(v if isinstance(v, str) else json.dumps(v) for v in volumes)
        assert "/var/run/docker.sock" in joined, "alloy 需挂 docker socket 才能发现/直读容器日志"
        assert "/var/lib/docker/containers" in joined, "compose 容器为 json-file，目录须只读可见"
        # 短语法 "- host:container:ro" 与长语法 {mode: ro} 都认
        assert ":ro" in joined or '"mode": "ro"' in joined, "socket 与容器目录必须只读挂载"

    def test_alloy_loads_stack_env_file_like_app_services(self):
        # 审查硬违规：alloy 此前缺 env_file ../.env，GRAPE_LOKI_URL 写入栈级 .env 读不到，
        # 日志会静默送错 Loki。须与四个应用服务同一挂载（nginx 为纯反代镜像，不参与）。
        compose = _compose()
        for name in ("grape-server", "grape-event-server", "grape-worker-server",
                     "grape-insight-server", "alloy"):
            env_files = compose["services"][name].get("env_file", [])
            assert any(e.get("path") == "../.env" for e in env_files), \
                f"{name} 缺栈级 ../.env：栈级 .env 的覆盖值对该服务不可达"

    def test_alloy_does_not_shadow_env_file_with_interpolation_defaults(self):
        # environment 里的 ${VAR:-default} 插值不读 ../.env，且 environment 优先级高于
        # env_file——同一变量挂两处时 env_file 注入值被插值默认覆盖（覆盖路径断裂的根因）。
        # GRAPE_* 标签变量必须只走 env_file，缺省回落放 alloy 配置的 coalesce。
        svc = _compose()["services"]["alloy"]
        for entry in svc.get("environment", []):
            name = entry.split("=")[0]
            assert name not in ("GRAPE_ENV", "GRAPE_JOB", "GRAPE_LOKI_URL"), \
                f"GRAPE_* 变量不得在 environment 插值（{name} 会覆盖 ../.env 注入值）"

    def test_alloy_mounts_compose_config(self):
        svc = _compose()["services"]["alloy"]
        mounts = " ".join(str(m) for m in svc.get("volumes", []))
        assert "/etc/alloy/config.alloy" in mounts, "compose 版配置须挂载进容器"
        assert svc.get("restart") == "unless-stopped", "alloy 随栈自愈"

    def test_alloy_command_has_no_unused_listen_addr(self):
        # 审查判断：12345 是宿主机版自抓取端口（alloy /metrics），compose 栈内无人消费、
        # 也未映射到宿主机——属从宿主机版带过来的残留，不得出现在 compose 命令里。
        svc = _compose()["services"]["alloy"]
        command = " ".join(str(c) for c in svc.get("command", []))
        assert "listen-addr" not in command, "listen-addr 在 compose 栈内无消费者，属残留"


class TestComposeAlloyConfig:
    def test_discovers_and_reads_docker_containers(self):
        cfg = _alloy_compose()
        assert 'discovery.docker' in cfg, "须按 docker API 发现容器"
        assert 'loki.source.docker' in cfg, "须直读容器日志（json-file 经 socket tail）"
        assert "unix:///var/run/docker.sock" in cfg
        assert 'loki.write' in cfg, "须有 Loki 写出端点"

    def test_maps_all_five_container_names_to_service_name(self):
        # 规则级配对校验：每个容器名按 (regex, replacement) 顺序求值必须得到既定
        # service_name——配对写反/写错任一处都会在此失败，而非两侧字符串各自出现即过。
        pairs = _service_name_rule_pairs(_alloy_compose())
        assert pairs, "须存在容器名→service_name 的 relabel 规则"
        for container, service in CONTAINER_TO_SERVICE.items():
            mapped = _apply_rules(pairs, container)
            assert mapped == service, \
                f"容器 {container} 应映射为 service_name={service}，规则求值结果={mapped}"

    def test_regular_trio_shares_one_capture_rule(self):
        # 审查判断：event/worker/insight 三个 -server 后缀容器共用一条捕获规则，
        # 新增同类容器只改一处 regex，不再逐容器复制映射。
        pairs = _service_name_rule_pairs(_alloy_compose())
        assert ("/grape-(event|worker|insight)-server", "grape-$1") in pairs, \
            "三个 grape-<role>-server 容器应收敛为一条正则捕获规则"

    def test_keep_rule_limits_to_mapped_containers(self):
        cfg = re.sub(r"[ \t]+", " ", _alloy_compose())
        assert 'action = "keep"' in cfg, "非五容器的流不得进入 Loki"

    def test_env_job_and_loki_defaults_fall_back_in_config(self):
        # 缺省回落从 compose environment 移到 alloy 配置 coalesce：栈级 ../.env 缺文件
        # 时 beta 默认仍生效（sys.env 未设返回 null，由 coalesce 兜底）。
        cfg = _alloy_compose()
        assert 'coalesce(sys.env("GRAPE_ENV"), "beta")' in cfg, "env 标签缺省回落 beta"
        assert 'coalesce(sys.env("GRAPE_JOB"), "grape-beta")' in cfg, "job 标签缺省回落 grape-beta"
        assert f'coalesce(sys.env("GRAPE_LOKI_URL"), "{LOKI_DEFAULT}")' in cfg, \
            "Loki 写入地址缺省回落 beta 网段"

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
            for service in APP_SERVICES:  # 断流只盯四应用服务，网关已有独立指标
                assert f'{{env="{env}", service_name="{service}"}}' in expr, \
                    f"缺 {env}/{service} 组合"
        for env in ENVS:
            assert f'{{env="{env}", service_name="{GATEWAY_SERVICE}"}}' not in expr, \
                "网关不纳入断流告警（有独立指标，属有意取舍）"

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

    def test_readme_states_prod_label_injection_precondition(self):
        # 审查 Spec 中项：prod 组合依赖部署侧注入 env/service_name（本仓未钉住），
        # 注入缺失时 absent_over_time({env="prod",...}) 恒 1 → prod 组合永久误报。
        # 该前置条件必须在 README 断流节成文。
        readme = open(DEPLOY_README, encoding="utf-8").read()
        assert "前置条件" in readme and "prod" in readme, \
            "README 须注明 prod 标签注入为断流告警的前置条件"

    def test_readme_states_gateway_exclusion_rationale(self):
        readme = open(DEPLOY_README, encoding="utf-8").read()
        assert "网关" in readme, "README 须说明网关不纳入断流告警的取舍理由"

    def test_grafana_readme_notes_execerrstate_divergence(self):
        # 审查判断项：execErrState=Alerting 与 alerts-grape-sre.json 全部 OK 是两种
        # 有意约定（Loki 查询失败不得读作健康），须在 grafana/README 规则表注明。
        readme = open(GRAFANA_README, encoding="utf-8").read()
        assert "execErrState" in readme, \
            "grafana/README 须注明 execErrState=Alerting 为有意设计（与其余规则 OK 相反）"
