import os, sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, _REPO_ROOT)

from src.domains.runtime.storage import skill_key
from src.kernel.repo_key import to_repo_key, from_repo_key


def test_uc45_user_scope_key_has_no_repo_dimension():
    k1 = skill_key("custom", "24", "my-skill")
    k2 = skill_key("custom", "25", "my-skill")
    assert k1 == "skills/custom/24/my-skill/my-skill.zip" or "custom/24/my-skill" in k1
    assert k1 != k2
    assert "gitee" not in k1 and "github" not in k1


def test_uc46_repo_scope_provider_segment_isolation():
    kg = skill_key("repo", "gitee:acme/example-user", "my-skill")
    kh = skill_key("repo", "github:acme/example-user", "my-skill")
    assert kg != kh, "跨平台同名仓库技能键必须隔离（#444）"
    assert "gitee" in kg and "github" in kh


def test_uc46_repo_key_idempotent_and_default():
    assert to_repo_key("gitee:acme/example-user") == "gitee:acme/example-user"
    assert to_repo_key("acme/example-user") == "gitcode:acme/example-user"
    assert from_repo_key("github:acme/example-user") == "acme/example-user"
    assert from_repo_key("example-user") == "example-user"


def test_uc47_skill_key_rejects_bad_scope_and_name():
    import pytest
    with pytest.raises(ValueError):
        skill_key("user", "24", "my-skill")
    with pytest.raises(ValueError):
        skill_key("custom", "abc", "my-skill")
    with pytest.raises(ValueError):
        skill_key("custom", "24", "../evil")


def test_uc47_upload_scope_validation_semantics():
    src = open(os.path.join(_REPO_ROOT, "src/domains/mgmt/routes/skills.py"), encoding="utf-8").read()
    assert 'scope not in ("user", "repo")' in src, "上传 scope 必须显式二选一"
    assert 'scope == "repo" and not repo' in src, "仓库技能必须指定 repo"
    assert "_resolve_repo_key(repo, strict=True)" in src, "#444：写路径歧义硬拒"
    assert "最后写者胜" in src or "最后写者胜" in open(
        os.path.join(_REPO_ROOT, "src/domains/runtime/storage/__init__.py"), encoding="utf-8").read(), "同键覆盖=最后写者胜（设计行为）"
