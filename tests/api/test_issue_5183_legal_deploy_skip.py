"""Issue #5183：A2A 前向跳步「合法跳步白名单」纯函数 seam。

Spec：部署/发布类 Issue 由 issue 节点直交 sre 时，不再发「A2A 前向跳步提醒」
评论；`skipped_nodes` 仍照常落事件链。非法前向跳步提醒与回滚/重派零回归。

判定口径：场景 next/skip 声明 > Issue deploy 类证据（标签/标题）；单独
issue→sre 组合不豁免，非部署类 issue→sre 仍保留提醒（避免过度抑制）。
"""
from __future__ import annotations

import pytest

from src.api.a2a_skip_nodes import is_legal_forward_skip

DEFAULT_NODES = [
    {"id": "vod", "next": "issue"},
    {"id": "issue", "next": "coding"},
    {"id": "coding", "next": "qa"},
    {"id": "qa", "next": "sre"},
    {"id": "sre", "next": "done"},
]

# blog-publish 场景：coding→sre 显式跳过中间节点 qa
BLOG_NODES = [
    {"id": "vod", "next": "issue"},
    {"id": "issue", "next": "coding"},
    {"id": "coding", "next": "sre", "skip": ["qa"]},
    {"id": "qa", "next": "sre"},
    {"id": "sre", "next": "done"},
]


def test_issue_to_sre_with_deploy_label_is_legal():
    """issue 直交 sre 且带 deploy 标签：部署类典型合法路径。"""
    assert is_legal_forward_skip(
        DEFAULT_NODES, "issue", "sre", labels=["deploy"]) is True


def test_issue_to_sre_without_deploy_evidence_stays_illegal():
    """非部署类 issue→sre：组合本身不豁免，仍需发提醒（避免过度抑制）。"""
    assert is_legal_forward_skip(DEFAULT_NODES, "issue", "sre") is False
    assert is_legal_forward_skip(
        DEFAULT_NODES, "issue", "sre", labels=["bug"]) is False
    assert is_legal_forward_skip(
        DEFAULT_NODES, "issue", "sre", issue_title="#5183 修复登录失败") is False


def test_deploy_label_makes_upstream_to_sre_legal():
    """deploy 标签 + 目标部署落点 sre：上游节点直交 sre 也属合法。"""
    assert is_legal_forward_skip(
        DEFAULT_NODES, "vod", "sre", labels=["deploy"]) is True
    assert is_legal_forward_skip(
        DEFAULT_NODES, "vod", "sre", issue_title="#5183 部署上线") is True


def test_non_deploy_upstream_to_sre_is_illegal():
    """非 deploy 类且源节点不是 issue：交办 sre 的越站仍属非法（保留提醒）。"""
    assert is_legal_forward_skip(
        DEFAULT_NODES, "vod", "sre", labels=["bug"]) is False


def test_illegal_forward_skip_vod_to_qa_stays_illegal():
    """vod→qa 跳过 issue/coding：非法前向跳步，不得被白名单吞掉。"""
    assert is_legal_forward_skip(DEFAULT_NODES, "vod", "qa") is False


def test_declared_scene_skip_is_legal():
    """场景 next/skip 声明（coding→sre 跳过 qa）：最高优先级，直接合法。"""
    assert is_legal_forward_skip(BLOG_NODES, "coding", "sre") is True


def test_rollback_is_not_legal_forward_skip():
    """回滚/重派方向不是前向跳步：返回 False（不参与白名单，零回归）。"""
    assert is_legal_forward_skip(DEFAULT_NODES, "qa", "coding") is False
    assert is_legal_forward_skip(DEFAULT_NODES, "qa", "vod") is False


def test_adjacent_and_unresolvable_are_not_legal_forward_skip():
    """相邻顺推 / 阶段不可解析 / 目标不在场景：均非前向跳步。"""
    assert is_legal_forward_skip(DEFAULT_NODES, "vod", "issue") is False
    assert is_legal_forward_skip(DEFAULT_NODES, "", "sre") is False
    assert is_legal_forward_skip(DEFAULT_NODES, "vod", "deploy") is False


@pytest.mark.parametrize("label", ["deploy", "Deployment", "release", "publish", "发布", "部署"])
def test_deploy_class_hint_variants(label):
    """deploy 类标签/标题的常见变体都能识别（大小写/中英文）。"""
    assert is_legal_forward_skip(
        DEFAULT_NODES, "vod", "sre", labels=[label]) is True


@pytest.mark.parametrize("label", [
    "undeploy", "no-deploy", "undeployment", "release notes", "发布说明",
])
def test_non_deploy_lookalikes_are_not_legal(label):
    """非部署语义（undeploy/no-deploy/release notes/发布说明）不得误命中。"""
    assert is_legal_forward_skip(
        DEFAULT_NODES, "vod", "sre", labels=[label]) is False
    assert is_legal_forward_skip(
        DEFAULT_NODES, "vod", "sre", issue_title=label) is False
