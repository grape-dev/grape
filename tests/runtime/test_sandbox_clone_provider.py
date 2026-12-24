from __future__ import annotations

import pathlib

from src.domains.runtime.agents.sandbox.sandbox_context import build_context


def _url(repo_key: str) -> str:
    ctx = build_context({"repo_key": repo_key,
                         "env_extra": {"REPO_KEY": repo_key,
                                       "REPO_FULL_NAME": repo_key.split(":", 1)[1]}})
    return getattr(ctx, "repo_url", "") or (ctx.get("repo_url") if isinstance(ctx, dict) else "")


def test_s1_gitee_clones_from_gitee():
    assert _url("gitee:acme/widget") == "https://gitee.com/acme/widget.git"


def test_s2_github_clones_from_github():
    assert _url("github:acme/widget") == "https://github.com/acme/widget.git"


def test_s3_gitlab_clones_from_gitlab():
    assert _url("gitlab:acme/widget") == "https://gitlab.com/acme/widget.git"


def test_s4_even_with_bare_full_name_the_prefixed_key_wins():
    ctx = build_context({"repo_key": "gitee:acme/widget",
                         "env_extra": {"REPO_FULL_NAME": "acme/widget"}})
    url = getattr(ctx, "repo_url", "") or ctx.get("repo_url", "")
    assert url == "https://gitee.com/acme/widget.git"


def test_s5_dispatch_writes_the_prefixed_key():
    src = (pathlib.Path(__file__).resolve().parents[2]
           / "src/domains/runtime/pipeline/event_pipeline.py").read_text(encoding="utf-8")
    assert src.count('"REPO_KEY": repo_key') >= 2


def test_s6_cloud_executor_prefers_the_prefixed_key():
    import pathlib

    src = (pathlib.Path(__file__).resolve().parents[2]
           / "src/domains/runtime/agents/executor.py").read_text(encoding="utf-8")
    assert 'proc_env.get("REPO_KEY") or proc_env.get("REPO_FULL_NAME"' in src
