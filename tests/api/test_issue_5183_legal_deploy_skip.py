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

BLOG_NODES = [
    {"id": "vod", "next": "issue"},
    {"id": "issue", "next": "coding"},
    {"id": "coding", "next": "sre", "skip": ["qa"]},
    {"id": "qa", "next": "sre"},
    {"id": "sre", "next": "done"},
]


def test_issue_to_sre_with_deploy_label_is_legal():
    assert is_legal_forward_skip(
        DEFAULT_NODES, "issue", "sre", labels=["deploy"]) is True


def test_issue_to_sre_without_deploy_evidence_stays_illegal():
    assert is_legal_forward_skip(DEFAULT_NODES, "issue", "sre") is False
    assert is_legal_forward_skip(
        DEFAULT_NODES, "issue", "sre", labels=["bug"]) is False
    assert is_legal_forward_skip(
        DEFAULT_NODES, "issue", "sre", issue_title="#5183 修复登录失败") is False


def test_deploy_label_makes_upstream_to_sre_legal():
    assert is_legal_forward_skip(
        DEFAULT_NODES, "vod", "sre", labels=["deploy"]) is True
    assert is_legal_forward_skip(
        DEFAULT_NODES, "vod", "sre", issue_title="#5183 部署上线") is True


def test_non_deploy_upstream_to_sre_is_illegal():
    assert is_legal_forward_skip(
        DEFAULT_NODES, "vod", "sre", labels=["bug"]) is False


def test_illegal_forward_skip_vod_to_qa_stays_illegal():
    assert is_legal_forward_skip(DEFAULT_NODES, "vod", "qa") is False


def test_declared_scene_skip_is_legal():
    assert is_legal_forward_skip(BLOG_NODES, "coding", "sre") is True


def test_rollback_is_not_legal_forward_skip():
    assert is_legal_forward_skip(DEFAULT_NODES, "qa", "coding") is False
    assert is_legal_forward_skip(DEFAULT_NODES, "qa", "vod") is False


def test_adjacent_and_unresolvable_are_not_legal_forward_skip():
    assert is_legal_forward_skip(DEFAULT_NODES, "vod", "issue") is False
    assert is_legal_forward_skip(DEFAULT_NODES, "", "sre") is False
    assert is_legal_forward_skip(DEFAULT_NODES, "vod", "deploy") is False


@pytest.mark.parametrize("label", ["deploy", "Deployment", "release", "publish", "发布", "部署"])
def test_deploy_class_hint_variants(label):
    assert is_legal_forward_skip(
        DEFAULT_NODES, "vod", "sre", labels=[label]) is True


@pytest.mark.parametrize("label", [
    "undeploy", "no-deploy", "undeployment", "release notes", "发布说明",
])
def test_non_deploy_lookalikes_are_not_legal(label):
    assert is_legal_forward_skip(
        DEFAULT_NODES, "vod", "sre", labels=[label]) is False
    assert is_legal_forward_skip(
        DEFAULT_NODES, "vod", "sre", issue_title=label) is False
