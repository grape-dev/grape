"""Issue #5221：场景自定义环境变量仓库绑定契约。

bind_repo 归一化 / 校验 / 伴生名：
1. normalize_bind_repo 只接受 owner/repo 两段（大小写不敏感、容忍首尾斜杠）；
2. bind_repo_error 校验非法输入并返回错误描述；
3. companion_repo_name 生成 `<NAME>_REPO` 伴生变量名；
4. normalize_custom_field 透传 bind_repo 字段。
"""
from __future__ import annotations

import pytest

from src.kernel.scene_custom_env import (
    bind_repo_error,
    companion_repo_name,
    normalize_bind_repo,
    normalize_custom_field,
)


@pytest.mark.parametrize("value", [
    "owner/repo",
    "Owner/Repo",
    "  owner/repo  ",
    "/owner/repo/",
    "owner/repo/",
    "owner/re.po",
    "owner/re-po_1",
])
def test_normalize_bind_repo_reduces_owner_repo(value):
    assert normalize_bind_repo(value) == value.strip().strip("/")


@pytest.mark.parametrize("value", [
    None,
    "",
    "   ",
    "/",
    "owner",
    "owner/repo/extra",
    1,
    ["owner/repo"],
])
def test_normalize_bind_repo_rejects_invalid(value):
    assert normalize_bind_repo(value) == ""


def test_bind_repo_error_empty_is_ok():
    assert bind_repo_error(None) == ""
    assert bind_repo_error("") == ""
    assert bind_repo_error("   ") == ""


def test_bind_repo_error_valid_is_ok():
    assert bind_repo_error("owner/repo") == ""


@pytest.mark.parametrize("value", ["owner", "owner/repo/extra", 1, ["x"]])
def test_bind_repo_error_invalid_reports(value):
    assert bind_repo_error(value) != ""


def test_companion_repo_name():
    assert companion_repo_name("VOD") == "VOD_REPO"
    assert companion_repo_name(" vod ") == "vod_REPO"
    assert companion_repo_name("") == "_REPO"


def test_normalize_custom_field_carries_bind_repo():
    out = normalize_custom_field({"name": "BLOG_HOST", "bind_repo": "/Owner/Repo/"})
    assert out["bind_repo"] == "Owner/Repo"


def test_normalize_custom_field_unbound_defaults_empty():
    out = normalize_custom_field({"name": "BLOG_HOST", "bind_repo": "invalid"})
    assert out["bind_repo"] == ""