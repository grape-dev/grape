"""数据作用域标识（Issue #3944）。

背景：同一 `(repo_key, issue_number)` 在多部署/多数据域场景下会解析出不同内部
`issue.id`（runtime A/B 互不可见，跨域 id 只有裸 404）。与其让调用方拿 id 猜
作用域，不如服务端在返回体显式标注数据域/部署标识：

- `data_domain`：逻辑数据域。优先 `GRAPE_DATA_DOMAIN` 显式配置；否则从
  server_base_url 提取 host（两套独立部署基址不同 → 域不同）；兜底 "default"。
- `deployment_id`：部署实例标识。优先 `GRAPE_DEPLOYMENT_ID`；否则
  engine_host()（容器化部署用 GRAPE_HOSTNAME 固定服务名）；兜底 "unknown"。

设计约束：
- 纯读、无副作用、不落库——按次快照，配置变更后下次调用即可见；
- 所有异常吞掉并回退兜底值：作用域标注是诊断信息，绝不能因为它让主链路 5xx；
- 不在此处引入对 issue 表的查询（避免读写耦合与锁竞争）；
- R1 约束：kernel 不得 import `src.domains.*`——server_base_url 经内核端口
  `src.kernel.ports.tokens`（装配层绑定 mgmt 实现）读取，不在本模块直连域实现。
"""
from __future__ import annotations

import os

try:  # engine_host 自带兜底，异常仅发生在极端导入期
    from src.kernel.host_identity import engine_host
except Exception:  # pragma: no cover - 导入期兜底
    def engine_host() -> str:  # type: ignore[misc]
        return "unknown"


def _server_base_url() -> str:
    """读取 server_base_url（内核侧通道：server-config.json > tokens 端口 meta）。

    与 mgmt 的 `get_server_base_url()` 同优先级前两档（显式配置文件 > meta），
    不依赖端口未绑定时返回空串——调用方按兜底值降级，绝不阻断主链路。
    """
    try:
        from src.kernel.config import read_server_config
        base = (read_server_config().get("server_base_url") or "").strip().rstrip("/")
        if base:
            return base
    except Exception:
        pass
    try:
        from src.kernel.ports import tokens as _tokens
        base = (_tokens.get_meta_value("server_base_url") or "").strip().rstrip("/")
        if base:
            return base
        wu = (_tokens.get_meta_value("webhook_url") or "").strip().rstrip("/")
        for suffix in ("/webhook/gitcode", "/webhook"):
            if wu.endswith(suffix):
                return wu[: -len(suffix)]
        if wu:
            return wu
    except Exception:
        pass
    return ""


def _domain_from_base_url() -> str:
    """从 server_base_url 提取 host 作为数据域标识（两套独立部署基址不同即域不同）。"""
    try:
        base = _server_base_url()
        if not base:
            return ""
        # 形态 http(s)://host[:port][/path]——取 netloc 再去端口（端口属部署细节，
        # 同域不同端口不应被视为两个数据域）
        rest = base.split("://", 1)[-1]
        host = rest.split("/", 1)[0].split(":", 1)[0].strip()
        return host or ""
    except Exception:
        return ""


def data_domain() -> str:
    """逻辑数据域标识（GRAPE_DATA_DOMAIN > server_base_url host > "default"）。"""
    explicit = (os.environ.get("GRAPE_DATA_DOMAIN") or "").strip()
    if explicit:
        return explicit
    from_url = _domain_from_base_url()
    return from_url or "default"


def deployment_id() -> str:
    """部署实例标识（GRAPE_DEPLOYMENT_ID > engine_host() > "unknown"）。"""
    explicit = (os.environ.get("GRAPE_DEPLOYMENT_ID") or "").strip()
    if explicit:
        return explicit
    try:
        return (engine_host() or "").strip() or "unknown"
    except Exception:
        return "unknown"


def data_scope() -> dict:
    """issues detail / status get 返回体的作用域标注块（按次快照，读侧无缓存）。"""
    return {
        "data_domain": data_domain(),
        "deployment_id": deployment_id(),
    }