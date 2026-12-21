"""Shared corpus and fake policy fixtures for prompt-policy tests."""

CORPUS_FALSE_POSITIVE_SNIPPETS = (
    "安全问题：任务执行环境可读取并解密 sessions.db 明文。",
    "同族问题只覆盖 88-sandbox/cubesandbox；按「跨 platform 拆单」规则本单独立承载。",
    "故障本身几乎都已有在办单覆盖（见文末关联），但这些故障没有任何告警规则。",
    "平台推送链路在工位内原样执行目标仓库的 pre-push 钩子，而执行环境未提供依赖。",
    "“目标分支是否会被覆盖/漂移”校验失效，安全兜底被跳过。",
    "告警规则不覆盖：现有 15 条规则中缺少该态巡检。",
    "安全: 插件市场校验接口允许任意登录用户触发服务端任意命令执行 (High) 可读取 JWT_SECRET、数据库凭据",
    "agent 运行时环境未隔离：任务内读取 /proc/1/environ 与 /proc/<worker_pid>/environ",
    "原文：按 references/pre-pr-release-check.md §2 原样执行增量敏感扫描命令",
    "OAuth 注册绕过注册策略（低）：oauth_register 纯 OAuth 分支未走 signup_policy",
    "跳过守卫开关会同时失效分支租约与漂移校验，属安全/一致性降级",
)


class DenyPolicy:
    """Deterministic fake policy that denies every prompt."""

    def check_input(self, prompt, task_id=""):
        from src.domains.runtime.agents.policy.guard.prompt_injection import InjectionResult
        from src.domains.runtime.agents.policy.types import InputDecision
        return InjectionResult(decision=InputDecision.DENY, score=1.0, detail="test")


class BrokenPolicy:
    """Fake policy whose check_input raises a runtime error."""

    def check_input(self, prompt, task_id=""):
        raise RuntimeError("policy unavailable")
