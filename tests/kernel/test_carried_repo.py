"""Issue #4996（PR #3137 复审 CS8-02）：carried_context → 实现仓解析单测。

``src/kernel/carried_repo.py`` 是「carried_context 声明的实现仓库」这一授权判据的
单一解析点：解析不出来必须返回空 dict（fail-closed，授权范围只收不放）。此前三处
入口各写一份、各自 ``card[10]`` 取列，无任何单元覆盖。本文件钉住六条分支：

1. dict 载荷 → repo_key / target / branch 三键齐备；
2. JSON 字符串载荷 → 按 JSON 解析；
3. 非法 JSON → 空 dict（不抛）；
4. 非 dict 的 JSON（list / 标量）与非 dict / None 载荷 → 空 dict；
5. repo_key 缺 ``/`` → 空 dict（不猜成裸仓名）；
6. 三键优先级 target_repo_key > target_repository > implementation_repository，
   前键为空才回退下一键。

事件入口另加两条：顶层 carried_context 优先于 payload.carried_context；两者都缺时
返回空 dict。
"""
from __future__ import annotations

from src.kernel.carried_repo import (implementation_repo_from_event,
                                     parse_implementation_repo)


def test_dict_payload_parses_repo_target_and_branch():
    out = parse_implementation_repo({"target_repo_key": "gitcode:Acme/app",
                                     "target_branch": "feat/x"})
    assert out == {"repo_key": "gitcode:Acme/app", "target": True,
                   "branch": "feat/x"}


def test_json_string_payload_is_parsed():
    out = parse_implementation_repo('{"target_repo_key": "github:Acme/app"}')
    assert out["repo_key"] == "github:Acme/app"
    assert out["branch"] == ""
    assert out["target"] is True


def test_invalid_json_string_yields_empty():
    assert parse_implementation_repo("{not json") == {}
    assert parse_implementation_repo("") == {}


def test_non_dict_payload_yields_empty():
    assert parse_implementation_repo("[1, 2, 3]") == {}
    assert parse_implementation_repo('"Acme/app"') == {}
    assert parse_implementation_repo(None) == {}
    assert parse_implementation_repo({"target_repo_key": ["Acme/app"]}) == {}


def test_repo_key_without_slash_yields_empty():
    assert parse_implementation_repo({"target_repo_key": "just-a-name"}) == {}
    assert parse_implementation_repo({"target_repo_key": "   "}) == {}


def test_key_priority_and_blank_fallback():
    out = parse_implementation_repo({
        "target_repo_key": "github:Acme/top",
        "target_repository": "github:Acme/middle",
        "implementation_repository": "gitlab:Acme/bottom",
    })
    assert out["repo_key"] == "github:Acme/top"

    out = parse_implementation_repo({
        "target_repo_key": "",
        "target_repository": "github:Acme/middle",
        "implementation_repository": "gitlab:Acme/bottom",
    })
    assert out["repo_key"] == "github:Acme/middle"

    out = parse_implementation_repo({"implementation_repository": "gitlab:Acme/bottom"})
    assert out["repo_key"] == "gitlab:Acme/bottom"


def test_unprefixed_key_gets_provider_prefix():
    out = parse_implementation_repo({"target_repo_key": "Acme/app"})
    # 前缀补全统一走 kernel.repo_key.to_repo_key（单点），不在这里自拼。
    assert out["repo_key"].endswith(":Acme/app")


def test_event_prefers_top_level_carried_context():
    evt = {"carried_context": {"target_repo_key": "github:Acme/top"},
           "payload": {"carried_context": {"target_repo_key": "github:Acme/inner"}}}
    assert implementation_repo_from_event(evt)["repo_key"] == "github:Acme/top"


def test_event_falls_back_to_payload_and_ignores_non_dict():
    evt = {"payload": {"carried_context": '{"target_repo_key": "github:Acme/inner"}'}}
    assert implementation_repo_from_event(evt)["repo_key"] == "github:Acme/inner"
    assert implementation_repo_from_event(None) == {}
    assert implementation_repo_from_event({"carried_context": None}) == {}