"""LLM Broker 换票辅助（随机串方案，spec docs/design/llm-broker-random-token-spec.md §C）。

服务端在 env 下发前把 `_LLM_API_KEY`（服务端解密后的真实 key）换成
**不透明随机串**（仍写入 `_LLM_API_KEY`，无结构前缀），`_LLM_BASE_URL`
换成指向数据面的中转 URL——真实上游域名/base_path 不进沙箱，路由权威在
数据面的凭据解析（token_hash→task→credential）。

换票与否、票指向哪，唯一权威是 DB 单行表（`llm_broker_settings` 三态
off/embedded/external）——本模块不再读任何开关 env（random-token spec §A：
env 闸退役）。
"""
from __future__ import annotations

import os
from urllib.parse import urlparse, urlunparse

# 域名白名单由数据面在转发前对**解析出的凭据域**校验（llm_proxy._ALLOWED_DOMAINS）。
LLM_DOMAINS = frozenset({
    "opengw.clouddeveloper.club",
    "api.deepseek.com",
    "api.openai.com",
    "api.anthropic.com",
})


def broker_mode() -> str:
    """数据面形态（阶段 1 §6.1）：embedded（grape 进程内路由）| external（独立第五进程）。

    embedded|external 两档共用同一代码与契约回归断言（防行为分叉）；
    external 需要 GRAPE_LLM_BROKER_URL 指向独立进程入口。
    """
    mode = (os.environ.get("GRAPE_LLM_BROKER_MODE", "") or "embedded").strip().lower()
    return mode if mode in ("embedded", "external") else "embedded"


def broker_external_url() -> str:
    """external 形态下独立数据面进程的入口 URL（如 http://127.0.0.1:8085）。"""
    return (os.environ.get("GRAPE_LLM_BROKER_URL", "") or "").strip()


def broker_target_base(server_url: str) -> str:
    """换票时中转 URL 的目标基址：external=独立进程 URL，embedded=本服务 server_url。

    返回空串 = external 形态但未配 URL（调用方按 fail-closed 处理，不得回退 embedded——
    两档形态混跑会造成「部分票指 embedded、部分指 external」的分叉状态）。
    """
    if broker_mode() == "external":
        return broker_external_url()
    return server_url or ""


def broker_base_url(task_id: str, target: str) -> str:
    """换票时中转 URL 的基址：external=独立进程 URL，embedded=本服务 server_url。

    URL 只含 task_id + 固定 /v1 版本段（2026-12-23 实测定版）——真实上游（域名+
    base_path）不进沙箱，路由权威在数据面的凭据解析（token→task→credential）。
    带 /v1 对齐 OpenAI 官方 base_url 惯例（api.openai.com/v1）：标准 SDK 拿到
    带 /v1 的 base 不再补版本段（发 /models、/chat/completions）；会补的客户端
    （opencode 等）多发一层 /v1——数据面白名单层剥版本段 + _join_upstream_url
    循环折叠同名版本段，两种形态都收敛到上游正确 URL。不带 /v1 时 SDK 补不补取决于
    客户端猜版本，行为不可控（实测 t_a97bdf0e91a2 同一客户端 v1/models 与
    chat/completions 并存）。
    例：task_42 + https://g.example.com → https://g.example.com/api/llm-proxy/t1/task_42/v1
    """
    server = target.rstrip("/")
    return f"{server}/api/llm-proxy/t1/{task_id}/v1"


def rebase_broker_url(url: str, new_base: str) -> str:
    """把中转 URL 的 **origin** 换成 new_base，路径原样保留。

    服务端换票（§6.4.5）只能看任务行的 server_url（单进程视角，实测
    `http://127.0.0.1:8090`）——该 host 下发进沙箱后指向沙箱自身，引擎必然
    `Connection error`。worker 侧用自己实测可达的入口（CLOUD_WORKER_SERVER_URL）
    把 origin 重写回来；非中转 URL（路径里既无 `/api/llm-proxy/` 也无 `/llm-gw/`）
    或 new_base 为空时原样返回。

    ⚠️ 早期实现是「从 `/api/llm-proxy/` 处截断再拼新基址」——external 形态的
    基址带 `/llm-gw` 前缀，截断会把它丢掉：真机沙箱实测请求打到
    `http://<worker>:8090/api/llm-proxy/...`（embedded 门），数据面 /llm-gw/
    零请求、审计零行，任务却 completed（静默走错门）。origin 级替换才能同时
    覆盖两种形态。
    """
    base = (new_base or "").strip().rstrip("/")
    u = (url or "").strip()
    if not base or not u:
        return u
    src = urlparse(u)
    if not src.scheme or not src.netloc:
        return u
    if "/api/llm-proxy/" not in src.path and "/llm-gw/" not in src.path:
        return u
    dst = urlparse(base)
    return urlunparse((dst.scheme, dst.netloc, src.path, src.params, src.query, src.fragment))


def apply_broker_env(env: dict, token: str, server_url: str, task_id: str) -> bool:
    """把 env 中的真实 LLM key/base_url 原地换成票据 + 中转 URL。

    换票与否已由服务端 resolve_target 前置（DB 三态），本函数只做机械替换、
    不再判任何开关（random-token spec §A3-4）。返回 True = 已切换；
    False = 缺前置（无真 key 可换 / token/target 为空，env 不动）。
    """
    if not token or not server_url:
        return False
    if not env.get("_LLM_API_KEY"):
        return False
    env["_LLM_API_KEY"] = token
    env["_LLM_BASE_URL"] = broker_base_url(task_id, server_url)
    return True
