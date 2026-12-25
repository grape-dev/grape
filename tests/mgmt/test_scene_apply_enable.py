import asyncio
import os
import sys
import uuid

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.routes.scenes import apply_scene, ApplySceneRequest
from src.api.session_store import (
    get_agent_type_enable,
    get_or_create_agent_session,
    is_agent_enabled,
)

SCENE_ID = "default"


def _unique_repo() -> str:
    return f"scene-enable-{uuid.uuid4().hex[:10]}"


def _apply(owner: str, repo: str):
    return asyncio.run(apply_scene(owner, repo, ApplySceneRequest(scene_id=SCENE_ID), {}))


def _session_enable(repo_key: str, agent_type: str):
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT enable FROM devops_agent_session WHERE repo_key=? AND agent_type=?",
            (repo_key, agent_type)).fetchone()
        return row[0] if row else None


def _set_session_enable(repo_key: str, agent_type: str, enable: int):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE devops_agent_session SET enable=? WHERE repo_key=? AND agent_type=?",
                  (enable, repo_key, agent_type))
        db.commit()


def _cleanup(repo_key: str):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_agent_session WHERE repo_key=?", (repo_key,))
        db.commit()


class TestApplySceneKeepsEnable:
    def test_fresh_repo_sre_inherits_default_enabled(self):
        owner, repo = "sceneowner", _unique_repo()
        repo_key = f"gitcode:{owner}/{repo}"
        try:
            _apply(owner, repo)
            for at in ("vod", "issue", "coding", "qa", "sre"):
                assert _session_enable(repo_key, at) is not None, f"{at} session 未创建"
            sre_enable = _session_enable(repo_key, "sre")
            default_enable = get_agent_type_enable("sre")
            assert sre_enable == default_enable, (
                f"sre enable 应继承 agent_type 默认（{default_enable}），实际 {sre_enable}")
            assert sre_enable == 1, "agent-description.json 中 sre enable=true，默认应为开"
            assert is_agent_enabled(repo_key, "sre") is True, "sre 全局默认开，应可用（是否处理由订阅事件控制）"
        finally:
            _cleanup(repo_key)

    def test_preserves_user_disabled_sre(self):
        owner, repo = "sceneowner", _unique_repo()
        repo_key = f"gitcode:{owner}/{repo}"
        try:
            get_or_create_agent_session(repo_key, "sre", "opencode")
            _set_session_enable(repo_key, "sre", 0)
            _apply(owner, repo)
            assert _session_enable(repo_key, "sre") == 0, "仓库级已关闭的 sre 不应被场景重置"
            assert is_agent_enabled(repo_key, "sre") is False
        finally:
            _cleanup(repo_key)

    def test_preserves_user_disabled_issue(self):
        owner, repo = "sceneowner", _unique_repo()
        repo_key = f"gitcode:{owner}/{repo}"
        try:
            get_or_create_agent_session(repo_key, "issue", "opencode")
            _set_session_enable(repo_key, "issue", 0)
            _apply(owner, repo)
            assert _session_enable(repo_key, "issue") == 0, "仓库级已关闭的 issue 不应被场景重置"
            assert is_agent_enabled(repo_key, "issue") is False
        finally:
            _cleanup(repo_key)

    def test_other_agents_stay_enabled_on_fresh_repo(self):
        owner, repo = "sceneowner", _unique_repo()
        repo_key = f"gitcode:{owner}/{repo}"
        try:
            _apply(owner, repo)
            for at in ("vod", "issue", "coding", "qa", "sre"):
                assert _session_enable(repo_key, at) == 1, f"{at} 默认应启用"
                assert is_agent_enabled(repo_key, at) is True
        finally:
            _cleanup(repo_key)
