import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

from src.kernel.session_manager import db, db_lock

try:
    from src.kernel.prompt_builder import _inject_vod_scenes
except ImportError:
    _inject_vod_scenes = None


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


@pytest.fixture(autouse=True)
def _clean_scene(data=None):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM devops_pipeline_scene")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM issue_state WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/test%' OR repo_key LIKE 'gitcode:org/pipeline-test%' OR repo_key LIKE 'gitcode:owner/repo%' OR repo_key LIKE 'owner/repo%'")
        except Exception:
            pass
        db.commit()
    yield


def _add_repo_scene(repo_key, scene_id, name="自定义场景", nodes=None):
    from src.domains.mgmt.pipeline_config import create_custom_scene
    create_custom_scene(scene_id, name, "", repo_key, nodes or [{"id": "issue", "skill": "issue-v2", "tag": "issue"}])
    return scene_id


class TestVodPromptScenes:
    @pytest.mark.skipif(_inject_vod_scenes is None,
                        reason="_inject_vod_scenes removed in weekly-02 refactor")
    def test_inject_repo_scenes(self):
        _add_repo_scene("gitcode:o/r", "grape-scene", "grape需求")
        lines = []
        _inject_vod_scenes(lines, "vod", "gitcode:o/r")
        text = "\n".join(lines)
        assert "grape需求" in text, f"repo scene not injected: {text}"
        assert "没有 `default` 场景" in text, f"'no default' constraint missing: {text}"
        assert "grape-scene" in text, f"scene table row missing: {text}"

    @pytest.mark.skipif(_inject_vod_scenes is None,
                        reason="_inject_vod_scenes removed in weekly-02 refactor")
    def test_inject_no_scenes_terminate(self):
        lines = []
        _inject_vod_scenes(lines, "vod", "gitcode:empty/repo")
        text = "\n".join(lines)
        assert "未配置任何开发场景" in text, f"terminate hint missing: {text}"
        assert "terminate" in text, f"terminate JSON schema missing: {text}"

    @pytest.mark.skipif(_inject_vod_scenes is None,
                        reason="_inject_vod_scenes removed in weekly-02 refactor")
    def test_inject_non_vod_skip(self):
        lines = []
        _inject_vod_scenes(lines, "coding", "gitcode:o/r")
        assert lines == [], f"non-vod should not inject: {lines}"




def _parse_vod_and_update(repo_key, issue_id, final_text, allow_override=True):
    import re as _re
    from src.api.session_store import set_scene_override_flag, get_scene_override_flag, set_issue_scene, get_issue_scene
    from src.domains.runtime.engine.engine_select import _repo_user_id
    from src.domains.runtime.event_store import parse_agent_output_json
    set_scene_override_flag(repo_key, issue_id, allow_override)
    if not get_scene_override_flag(repo_key, issue_id):
        return None
    _scene_out = parse_agent_output_json(final_text) or {}
    if "recommended_scene" not in _scene_out and _scene_out.get("terminate") is None:
        _m_term = _re.search(r'"terminate"\s*:\s*true', final_text)
        _m_rec = _re.search(r'"recommended_scene"\s*:\s*"([^"]+)"', final_text)
        if _m_term:
            _scene_out["terminate"] = True
        if _m_rec:
            _scene_out["recommended_scene"] = _m_rec.group(1)
        _m_reason = _re.search(r'"reason"\s*:\s*"([^"]+)"', final_text)
        if _m_reason:
            _scene_out["reason"] = _m_reason.group(1)
    if _scene_out.get("terminate") or _scene_out.get("reason") == "未配置场景":
        _vod_uid = _repo_user_id(repo_key)
        set_issue_scene(repo_key, issue_id, "", scene_user_id=_vod_uid)
        return ""
    _rec_scene = _scene_out.get("recommended_scene", "") or ""
    if _rec_scene in ("", "default"):
        return get_issue_scene(repo_key, issue_id)[0]
    _vod_uid = _repo_user_id(repo_key)
    set_issue_scene(repo_key, issue_id, _rec_scene, scene_user_id=_vod_uid)
    return _rec_scene


class TestVodDoneScene:
    def test_vod_recommended_uses_repo_scene(self):
        _add_repo_scene("gitcode:o/r", "custom-abc", "grape需求")
        from src.domains.mgmt.user.db import add_managed_repo
        add_managed_repo("gitcode:o/r", "o", "r")
        out = _parse_vod_and_update(
            "gitcode:o/r", "#1",
            '{"recommended_scene": "custom-abc", "scene_reason": "匹配"}')
        assert out == "custom-abc"

    def test_vod_terminate_no_scene(self):
        from src.domains.mgmt.user.db import add_managed_repo
        add_managed_repo("gitcode:o/r", "o", "r")
        out = _parse_vod_and_update(
            "gitcode:o/r", "#1",
            '{"terminate": true, "reason": "未配置场景"}')
        assert out == ""

    def test_vod_default_never_written(self):
        from src.domains.mgmt.user.db import add_managed_repo, set_repo_scene
        add_managed_repo("gitcode:o/r", "o", "r")
        set_repo_scene("gitcode:o/r", "custom-keep")
        out = _parse_vod_and_update(
            "gitcode:o/r", "#1",
            '{"recommended_scene": "default", "scene_reason": "通用"}')
        assert out != "default"
        from src.api.session_store import get_issue_scene
        scene, _ = get_issue_scene("gitcode:o/r", "#1")
        assert scene != "default"
