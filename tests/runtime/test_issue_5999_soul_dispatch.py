# -*- coding: utf-8 -*-
"""Issue #5999：Soul 派发链路 —— PR 订阅匹配/去重、soul-only 物化跳过（AC4/AC6）。"""
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

_REPO = "gitcode:o/r"


def test_soul_pseudo_key_stable_and_distinct():
    from src.domains.runtime.pipeline.event_pipeline import soul_pseudo_key
    k1 = soul_pseudo_key("审查人格 A")
    k2 = soul_pseudo_key("审查人格 A")
    k3 = soul_pseudo_key("审查人格 B")
    assert k1 == k2 != k3
    assert k1.startswith("soul:") and len(k1) == len("soul:") + 8
    assert soul_pseudo_key("   ") == ""


def test_pr_subscription_matches_soul_only_qa(monkeypatch):
    import src.domains.mgmt.public as mgmt_public
    import src.domains.runtime.pipeline.event_pipeline as ep
    nodes = [{"tag": "qa", "enabled": True, "skill": "", "soul": "严格审查"}]
    monkeypatch.setattr(mgmt_public, "list_pr_subscription_scenes_any",
                        lambda repo_key: [("scene-soul", json.dumps(nodes),
                                           json.dumps({"work_branch": "dev"}))])
    matches = ep._match_pr_subscription(_REPO, {}, "pull_request_opened", "dev")
    assert len(matches) == 1
    assert matches[0][0] == "scene-soul"
    assert matches[0][1] == ep.soul_pseudo_key("严格审查")


def test_pr_dedupe_keeps_different_souls_and_merges_same_soul():
    from src.domains.runtime.pipeline.event_pipeline import (
        _filter_pr_sub_matches, soul_pseudo_key)
    same = soul_pseudo_key("同一个人格")
    a = soul_pseudo_key("人格 A")
    b = soul_pseudo_key("人格 B")
    matches = [("s1", a, [], "", []), ("s2", b, [], "", []),
               ("s3", same, [], "", []), ("s4", same, [], "", [])]
    out = _filter_pr_sub_matches(matches, "", False, "")
    keys = [m[1] for m in out]
    assert a in keys and b in keys, "不同 Soul 不得被合并"
    assert keys.count(same) == 1, "同一 Soul 重复订阅仍要去重"
    # 绑定 Issue 时按同伪键排除 Issue 场景 QA
    out2 = _filter_pr_sub_matches(matches, "s1", True, a)
    assert all(m[0] != "s1" for m in out2)
    assert all(m[1] != a for m in out2)


def test_scene_qa_skill_returns_soul_key(monkeypatch):
    import src.domains.mgmt.public as mgmt_public
    import src.domains.runtime.pipeline.event_pipeline as ep
    nodes = [{"tag": "qa", "enabled": True, "skill": "", "soul": "复核口径"}]
    monkeypatch.setattr(mgmt_public, "scene_nodes_any",
                        lambda repo_key, scene_id: json.dumps(nodes))
    got = ep._scene_qa_skill(_REPO, "scene-x", [])
    assert got == ep.soul_pseudo_key("复核口径")


def test_worker_materialize_skips_soul_only_with_log(tmp_path, caplog):
    from src.domains.runtime.engine.agent import _materialize_worker_skill
    task = {"id": "t1", "agent_type": "coding", "skill": ""}
    env = {"GRAPE_SOUL_NODE": "1", "GRAPE_SOUL_HASH": "soul:abcd1234"}
    prompt = "PROMPT"
    out = _materialize_worker_skill(task, env, prompt, str(tmp_path))
    # Issue #6523 合并后：soul-only 仍跳过技能物化（meta 为空、skip 日志在），
    # 但会物化本职责 CLI 命令卡并追加一行指针——prompt 以原文本开头且带指针行。
    assert out.startswith(prompt)
    assert "cli-reference" in out
    assert task["_skill_materialize_meta"] == {}
    assert "soul_node_skip_materialize" in caplog.text


def test_direct_materialize_skip_branch_present():
    import inspect
    import src.domains.runtime.pipeline.event_pipeline as ep
    src = inspect.getsource(ep._materialize_direct_workdir)
    assert "soul_node_skip_materialize" in src
    # agent_type_fallback 只在 `if skill_name:` 分支内安装 → soul-only 不会触发回退
    i_skill = src.index("if skill_name:")
    i_soul = src.index('elif str(evt.get("_soul") or "").strip():')
    segment = src[i_skill:i_soul]
    assert "agent_type_fallback" in segment
    assert "materialize_skill_with_fallback" in segment


def test_enqueue_normalizes_soul_pseudo_key_source_guard():
    import inspect
    import src.domains.runtime.pipeline.event_pipeline as ep
    src = inspect.getsource(ep._enqueue_pipeline_task)
    assert 'startswith("soul:")' in src
    assert "resolve_soul_from_pipeline" in src
    assert 'env_extra["GRAPE_SOUL_NODE"] = "1"' in src
    assert "soul=_soul_text" in src


def test_a2a_legacy_path_resolves_soul_and_avoids_agent_type_skill_source_guard():
    import inspect
    import src.domains.runtime.a2a_dispatch as ad
    src = inspect.getsource(ad.run_a2a_dispatch)
    assert "resolve_soul_from_pipeline" in src
    assert "_a2a_effective_skill" in src
    assert "skill_name or agent_name" not in src, "soul-only 不得把 agent_type 当技能名"


def test_webhook_a2a_soul_only_skips_default_skill_fallback_source_guard():
    import inspect
    import src.domains.runtime.routes.webhook as wh
    # a2a endpoint is an inner function; scan module source for the guard.
    src = inspect.getsource(wh)
    assert "Issue #5999：场景节点 Soul 解析" in src
    # soul-only 跳过默认技能回退按解析出的局部变量判定，不得读构建前的 evt。
    assert "if not skill_name and not _a2a_soul:" in src
    _i_resolve = src.index("_a2a_soul, _pair_name = _rsoul_pair")
    _i_evt = src.index("evt = {", _i_resolve)
    _i_backfill = src.index('evt["_soul"] = _a2a_soul', _i_evt)
    assert _i_resolve < _i_evt < _i_backfill, "soul 不得在 evt 构建前写入 evt[...]"
