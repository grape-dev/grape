import json
import os
import re

import pytest

_REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")

_SPLIT_CONFS = (
    "deploy/nginx-grape-compose.conf",
    "deploy/nginx-grape-four-process.conf",
)

_SPEC = os.path.join(_REPO_ROOT, "src", "api", "frontend", "shell", "openapi.json")

_ALLOWLIST_RE = re.compile(r"location\s+~\s+\^/api/chat/\(([^)]*)\)\s*\{")


def _read(rel: str) -> str:
    with open(os.path.join(_REPO_ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _chat_get_paths() -> list:
    with open(_SPEC, encoding="utf-8") as f:
        spec = json.load(f)
    return sorted(
        p for p, item in (spec.get("paths") or {}).items()
        if p.startswith("/api/chat/") and "get" in item
    )


def _allowlist(conf: str) -> re.Pattern:
    match = _ALLOWLIST_RE.search(conf)
    assert match, "chat 读端点白名单 location 不存在（网关会把 GET 全打到 Worker）"
    return re.compile("^/api/chat/(" + match.group(1) + ")")


def _sample(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "x", path)


@pytest.mark.parametrize("conf_rel", _SPLIT_CONFS)
def test_every_chat_get_route_hits_mgmt(conf_rel):
    conf = _read(conf_rel)
    if "location /api/chat/" not in conf:
        pytest.skip(f"{conf_rel} 不做 chat 读/写分流")

    allow = _allowlist(conf)
    missed = [p for p in _chat_get_paths() if not allow.match(_sample(p))]

    assert not missed, (
        f"{conf_rel} 的 /api/chat/ 白名单漏了这些 GET 端点，"
        f"网关会把它们转给只挂 POST 的 Worker，表现为裸 404: {missed}"
    )


@pytest.mark.parametrize("conf_rel", _SPLIT_CONFS)
def test_chat_attachment_and_wechat_status_stay_on_mgmt(conf_rel):
    conf = _read(conf_rel)
    if "location /api/chat/" not in conf:
        pytest.skip(f"{conf_rel} 不做 chat 读/写分流")

    allow = _allowlist(conf)
    for path in ("/api/chat/file/conv/note.txt", "/api/chat/im/wechat/login/status"):
        assert allow.match(path), f"{conf_rel}: {path} 必须留在 Mgmt 进程"


def test_allowlist_covers_whole_im_namespace():
    conf = _read(_SPLIT_CONFS[0])
    allow = _allowlist(conf)
    assert allow.match("/api/chat/im/wechat/login/start"), (
        "微信扫码 start(POST) 与 status(GET) 共用进程内 login manager，"
        "必须同进程，否则开了会话却查不到"
    )
