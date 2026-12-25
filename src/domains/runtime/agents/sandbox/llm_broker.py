"""LLM Broker 模式（阶段 0）：真实 key 不进沙箱。

cloud_worker 在建箱前把 env 里的 `_LLM_API_KEY`（服务端解密后的真实 key）
换成任务票据（**仍写入 `_LLM_API_KEY`**，形态 tkh1.*，is_ticket 判读），
`_LLM_BASE_URL` 换成指向主控 `/api/llm-proxy/` 的中转 URL。沙箱内引擎拿到
的只有 65min 到期即废的票据。

开关：GRAPE_LLM_BROKER=on（默认 off，直连模式零变化）。

阶段 1 会把本模块的数据面抽成独立进程契约——保持纯函数、不引依赖。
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


def broker_enabled() -> bool:
    return os.environ.get("GRAPE_LLM_BROKER", "").lower() in ("on", "1", "true")


def broker_mode() -> str:
    """数据面形态（阶段 1 §6.1）：embedded（grape 进程内路由）| external（独立第五进程）。

    embedded|external 两档共用同一代码与契约回归断言（防行为分叉）；
    external 需要 GRAPE_LLM_BROKER_URL 指向独立进程入口。
    """
    mode = (os.environ.get("GRAPE_LLM_BROKER_MODE", "") or "embedded").strip().lower()
    return mode if mode in ("embedded", "external") else "embedded"


def broker_external_url() -> str:
    """external 形态下独立数据面进程的入口 URL（如 http://127.0.0.1:8095）。"""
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

    URL 只含 task_id——真实上游（域名+base_path）不进沙箱，路由权威在数据面
    的凭据解析（token→task→credential）。t1 与票面 tkh1 同代语义：制式再演进
    走 t2 并行，旧 URL 自然过期淘汰。
    例：task_42 + https://g.example.com → https://g.example.com/api/llm-proxy/t1/task_42
    """
    server = target.rstrip("/")
    return f"{server}/api/llm-proxy/t1/{task_id}"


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
    """把 env 中的真实 LLM key/base_url 原地换成任务票据 + 中转 URL。

    返回 True = 已切换（broker 模式生效）；False = 未开启或缺前置（env 不动）。
    """
    if not broker_enabled() or not token or not server_url:
        return False
    if not env.get("_LLM_API_KEY"):
        return False
    env["_LLM_API_KEY"] = token
    env["_LLM_BASE_URL"] = broker_base_url(task_id, server_url)
    return True
