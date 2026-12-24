"""模板开通策略（不是第二套模型）。

模型只有一个：SandboxTemplate。
Scope 只决定“开通策略”和“可见性”，不决定另一套状态机。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TemplateProvisioningPolicy:
    scope: str
    initial_review_status: str
    initial_source_status: str
    initial_enabled: int
    auto_probe: bool
    admin_visible: bool
    self_service_actions: bool


_GLOBAL = TemplateProvisioningPolicy(
    scope="global",
    initial_review_status="draft",
    initial_source_status="unknown",
    initial_enabled=0,
    auto_probe=False,
    admin_visible=True,
    self_service_actions=False,
)

_USER = TemplateProvisioningPolicy(
    scope="user",
    initial_review_status="published",
    initial_source_status="ready",
    initial_enabled=1,
    auto_probe=True,
    admin_visible=False,
    self_service_actions=True,
)

_REPO = TemplateProvisioningPolicy(
    scope="repo",
    initial_review_status="published",
    initial_source_status="ready",
    initial_enabled=1,
    auto_probe=True,
    admin_visible=False,
    self_service_actions=True,
)


def policy_for_scope(scope: str | None) -> TemplateProvisioningPolicy:
    s = str(scope or "").strip().lower()
    if s == "user":
        return _USER
    if s == "repo":
        return _REPO
    # 历史空 scope / system 视为 global（管理台治理）
    return _GLOBAL