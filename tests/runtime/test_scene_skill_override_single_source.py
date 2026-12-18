"""场景节点的技能覆盖：任务行的技能名、id 与包必须来自同一条解析命中行。

会话表里的 skill 属于 Agent 配置；节点只覆盖名字、id 仍取会话表时，
任务按会话的 id 物化技能包、worker 又按节点的名字核对，开工自检即判
技能与绑定不一致并拒绝执行。节点名字与 id 自相矛盾时同理。

每条用例驱动 run_pipeline，断言它交给入队的 skill_name / skill_id /
skill_path 三者同源——skill_path 决定物化出的包目录，skill_name 是
worker 核对的名字。
"""

import json
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402

from src.kernel.session_manager import db, db_lock  # noqa: E402

import src.domains.runtime.pipeline.event_pipeline as ep  # noqa: E402

SCENE = "scene-skill-bind"
AGENT = "issue"


def _repo():
    return "gitcode:0620/%s" % uuid.uuid4().hex[:10]


def _clean(repo):
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "event_skipped", "event_active_guard",
                  "issue", "issue_state", "devops_agent_session", "devops_pipeline_scene",
                  "managed_repos", "agent_runtimes"):
            c.execute("DELETE FROM %s WHERE repo_key=?" % t, (repo,))
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'rt-%'")
        c.execute("DELETE FROM skill WHERE skill_name LIKE 'sb-%'")
        db.commit()


def _skill(name, path, package):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO skill (skill_name, agent_type, skill_path, file_path, "
                  "scope, owner_id, is_active) VALUES (?,?,?,?,'official','',1)",
                  (name, AGENT, path, "grape/skills/official/%s/%s.zip" % (package, package)))
        db.commit()
        return c.lastrowid


def _seed(repo, node_skill, node_skill_id, session_skill, session_skill_id):
    """会话带 runtime（backend 非空）——backend 为空时另一条 fallback 会掩盖覆盖分支。"""
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
                  "webhook_id, dev_scene, bot_gitcode_token, gitcode_webhook_token, bot_username) "
                  "VALUES (?, '0620', 'x', '0620/x', 0, ?, '', '', 'grape_bot')",
                  (repo, SCENE))
        nodes = [{"tag": AGENT, "skill": node_skill, "skill_id": node_skill_id,
                  "soul": "", "mode": "emit", "next": "done", "enabled": True}]
        c.execute("INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, "
                  "is_active) VALUES (?,?,?,?,1)", (SCENE, SCENE, repo, json.dumps(nodes)))
        c.execute("INSERT INTO agent_runtimes (name, display_name, credential_id, status, "
                  "last_seen_at, scope, owner_id, installed, healthy) "
                  "VALUES (?,?,'','online',datetime('now'),'global','social',1,1)",
                  ("rt-%s" % repo[-6:], "rt-%s" % repo[-6:]))
        rid = c.lastrowid
        c.execute("INSERT INTO devops_agent_session (id, repo_key, agent_type, runtime_id, "
                  "status, enable, skill, skill_id, repo_gitcode_token) "
                  "VALUES (?,?,?,?,'idle',1,?,?,'')",
                  ("sess-%s" % repo[-6:], repo, AGENT, rid, session_skill, session_skill_id))
        c.execute("INSERT OR REPLACE INTO event_route_config (repo_key, event_type, skill) "
                  "VALUES ('','issue_opened',?)", (AGENT,))
        c.execute("INSERT OR REPLACE INTO agent_type (agent_type, display_name, enable, "
                  "order_num, subscribe_events) VALUES (?,'Issue Agent',1,2,'[\"issue_opened\"]')",
                  (AGENT,))
        db.commit()


@pytest.fixture()
def captured(monkeypatch):
    box = {}

    def _enqueue(repo_key, seq, agent_type, backend, skill_name, evt, skill_id, skill_path,
                 *a, **kw):
        box.update(skill_name=skill_name, skill_id=skill_id, skill_path=skill_path)
        return "t-test"

    monkeypatch.setattr(ep, "_enqueue_pipeline_task", _enqueue)
    from src.domains.runtime.engine import engine_select as _es
    monkeypatch.setattr(_es, "pick_engine", lambda *a, **kw: 1)
    monkeypatch.setattr(_es, "engine_name", lambda *a, **kw: "opencode")
    return box


def _run(repo):
    payload = {"object_kind": "issue",
               "project": {"path_with_namespace": "0620/x"},
               "object_attributes": {"id": 1, "iid": 1, "title": "t", "action": "open",
                                     "description": ""},
               "user": {"username": "someone"}}
    return ep.run_pipeline(json.dumps(payload).encode(), {"X-GitCode-Event": "issue_opened"},
                           account="0620/x", repo_key_override=repo)


def test_node_id_wins_and_name_follows_it(captured):
    """节点名字与 id 指向不同技能行：名字跟着 id 那条走，任务不会名字 A + 包 B。"""
    repo = _repo()
    try:
        sid = _skill("sb-vod", "vod/vod", "sb-vod")
        other = _skill("sb-other", "vod/sb-other", "sb-other")
        _seed(repo, node_skill="sb-vod-cli", node_skill_id=sid,
              session_skill="sb-other", session_skill_id=other)
        _run(repo)
        assert captured["skill_id"] == sid
        assert captured["skill_name"] == "sb-vod"
        assert captured["skill_path"] == "vod/vod"
    finally:
        _clean(repo)


def test_node_name_resolves_when_node_has_no_id(captured):
    """节点只给名字：按名降级命中该行，名字与 id 同源。"""
    repo = _repo()
    try:
        sid = _skill("sb-cli", "vod/sb-cli", "sb-cli")
        other = _skill("sb-other", "vod/sb-other", "sb-other")
        _seed(repo, node_skill="sb-cli", node_skill_id=0,
              session_skill="sb-other", session_skill_id=other)
        _run(repo)
        assert captured["skill_id"] == sid
        assert captured["skill_name"] == "sb-cli"
        assert captured["skill_path"] == "vod/sb-cli"
    finally:
        _clean(repo)


def test_unresolved_node_skill_keeps_node_name_for_both(captured):
    """节点技能解析不到：名字与路径都是节点名，不得回落到会话技能名。"""
    repo = _repo()
    try:
        sess = _skill("sb-session", "vod/sb-session", "sb-session")
        _seed(repo, node_skill="sb-missing", node_skill_id=0,
              session_skill="sb-session", session_skill_id=sess)
        _run(repo)
        assert captured["skill_name"] == "sb-missing"
        assert captured["skill_path"] == "sb-missing"
        assert captured["skill_id"] == 0
    finally:
        _clean(repo)
