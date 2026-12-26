import asyncio
import os
import sys
import unittest
import uuid

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from src.kernel.session_manager import db, db_lock
from src.api.session_store import upsert_agent_session


def _unique() -> str:
    return f"sess-id-{uuid.uuid4().hex[:10]}"


def _cleanup(repo_key: str):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_agent_session WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM vod_conversations WHERE agent_session_id NOT IN "
                  "(SELECT id FROM devops_agent_session)")
        db.commit()


def _get_session(repo_key: str, agent_type: str):
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT id, enable, subscribe_events "
            "FROM devops_agent_session WHERE repo_key=? AND agent_type=?",
            (repo_key, agent_type)).fetchone()


class TestUpsertKeepsSessionId:
    def test_update_preserves_id(self):
        repo = _unique()
        try:
            sid1 = upsert_agent_session(
                repo_key=repo, agent_type="vod", runtime_id=1, skill="vod")
            sid2 = upsert_agent_session(
                repo_key=repo, agent_type="vod", runtime_id=2, skill="vod-new")
            assert sid1 == sid2, "重复 upsert 不得更换会话 id"
            row = _get_session(repo, "vod")
            assert row[0] == sid1
            with db_lock:
                c = db.cursor()
                r = c.execute("SELECT runtime_id, skill FROM devops_agent_session WHERE id=?", (sid1,)).fetchone()
            assert r[0] == 2 and r[1] == "vod-new", "显式传入字段应更新"
        finally:
            _cleanup(repo)

    def test_conversation_stays_valid_after_reupsert(self):
        repo = _unique()
        try:
            sid = upsert_agent_session(repo_key=repo, agent_type="vod")
            with db_lock:
                c = db.cursor()
                c.execute("INSERT INTO vod_conversations (agent_session_id, im_chat_id) VALUES (?,?)",
                          (sid, "oc_regression"))
                db.commit()
            upsert_agent_session(repo_key=repo, agent_type="vod", runtime_id=3, skill="vod")
            with db_lock:
                c = db.cursor()
                conv = c.execute("SELECT agent_session_id FROM vod_conversations WHERE im_chat_id='oc_regression'").fetchone()
            assert conv and conv[0] == sid, "vod_conversations.agent_session_id 不应悬空"
        finally:
            _cleanup(repo)


class TestApplySceneKeepsSessionId:
    def _apply(self, owner: str, repo: str):
        from src.domains.mgmt.routes.scenes import apply_scene, ApplySceneRequest
        return apply_scene(owner, repo, ApplySceneRequest(scene_id="default"), {})

    def test_apply_twice_keeps_id_and_settings(self):
        owner, repo = "sessowner", _unique()
        repo_key = f"gitcode:{owner}/{repo}"
        try:
            sid = upsert_agent_session(
                repo_key=repo_key, agent_type="vod", runtime_id=1, skill="vod",
                enable=0, subscribe_events='[{"event_type":"push"}]')
            self._apply(owner, repo)
            self._apply(owner, repo)
            row = _get_session(repo_key, "vod")
            assert row[0] == sid, "apply_scene 后会话 id 应保持不变"
            assert row[1] == 0, "apply_scene 不得重置仓库级 enable（用户开关为准）"
            assert row[2] == '[{"event_type":"push"}]', "apply_scene 不得清空订阅配置"
            for at in ("issue", "coding", "qa", "sre"):
                assert _get_session(repo_key, at) is not None, f"{at} 会话未创建"
        finally:
            _cleanup(repo_key)

    def test_fresh_repo_creates_sessions(self):
        owner, repo = "sessowner", _unique()
        repo_key = f"gitcode:{owner}/{repo}"
        try:
            self._apply(owner, repo)
            ids = {at: _get_session(repo_key, at)[0] for at in ("vod", "issue", "coding", "qa", "sre")}
            self._apply(owner, repo)
            for at, sid in ids.items():
                assert _get_session(repo_key, at)[0] == sid, f"apply_scene 二次应用后 {at} id 变化"
        finally:
            _cleanup(repo_key)


class TestEnsureDefaultKeepsSessionId:
    def _ensure(self, repo_key: str):
        from src.api import session_store
        import json as _json
        from unittest.mock import patch
        fake_cfg = {"scenes": {"default": {"mapping": {
            "vod": "vod", "issue": "issue", "coding": "implementation",
            "qa": "pr", "sre": "cloud-deploy"}}}}
        with patch("builtins.open", unittest.mock.mock_open(read_data=_json.dumps(fake_cfg))):
            session_store.ensure_default_agent_sessions(repo_key)

    def test_ensure_twice_keeps_id(self):
        repo_key = f"gitcode:ensowner/{_unique()}"
        try:
            sid = upsert_agent_session(repo_key=repo_key, agent_type="vod")
            self._ensure(repo_key)
            self._ensure(repo_key)
            row = _get_session(repo_key, "vod")
            assert row[0] == sid, "ensure_default 重复执行后 id 应保持不变"
            for at in ("issue", "coding", "qa", "sre"):
                assert _get_session(repo_key, at) is not None, f"{at} 会话未创建"
        finally:
            _cleanup(repo_key)
