import re

import pytest


def test_s77_im_binding_provider_not_hardcoded():
    src = open("src/domains/runtime/im/handler_async.py", encoding="utf-8").read()
    hits = [l.strip() for l in src.splitlines()
            if re.search(r'upsert_repo_im_binding\([^)]*repo_key,\s*"gitcode"', l)]
    assert not hits, f"IM 绑定仍硬编码 provider: {hits}"
    assert src.count("upsert_repo_im_binding(") >= 3


def test_s77_im_provider_derivation():
    from src.kernel.repo_key import parse_repo_key
    for rk, expect in (("gitee:acme/web", "gitee"),
                       ("gitcode:acme/web", "gitcode"),
                       ("github:acme/web", "github"),
                       ("acme/web", "gitcode")):
        got = parse_repo_key(rk)[0] or "gitcode"
        assert got == expect, f"{rk}: {got!r} != {expect!r}"
