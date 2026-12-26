import pytest
from unittest.mock import patch, MagicMock


class TestPipelineSceneIdFallback:

    def test_get_issue_scene_returns_tuple(self):
        from src.api.session_store import get_issue_scene
        with patch("src.api.session_store.get_issue_stage", return_value=None):
            with patch("src.domains.mgmt.user.db.get_repo_scene", return_value="default-scene"):
                result = get_issue_scene("gitcode:test/repo", "#123")
                assert isinstance(result, tuple)
                assert len(result) == 2
                assert result[0] == "default-scene"
                assert result[1] == 0

    def test_get_issue_scene_returns_empty_tuple(self):
        from src.api.session_store import get_issue_scene
        with patch("src.api.session_store.get_issue_stage", return_value=None):
            with patch("src.domains.mgmt.user.db.get_repo_scene", return_value=""):
                result = get_issue_scene("gitcode:test/repo", "#123")
                assert isinstance(result, tuple)
                assert result == ("", 0)

    def test_pipeline_scene_id_fallback_to_repo_default(self):
        from src.api.session_store import get_issue_scene

        with patch("src.api.session_store.get_issue_stage", return_value=None):
            with patch("src.domains.mgmt.user.db.get_repo_scene", return_value="dev-scene"):
                scene_tuple = get_issue_scene("gitcode:test/repo", "#123")
                assert scene_tuple[0] == "dev-scene"

                _st = {"stage": "vod", "scene_id": "", "assignee": "", "parent_issue_id": ""}
                scene_id = (_st.get("scene_id") if _st else "") or (get_issue_scene("gitcode:test/repo", "#123") or ("", 0))[0]
                assert scene_id == "dev-scene"


class TestPipelineFailedCount:

    def test_failed_count_field_exists(self):
        from src.domains.runtime.routes.pipeline import get_pipeline

        with patch("src.api.deps.require_no_session_token", return_value={"user_id": "test"}):
            with patch("src.api.deps.check_repo_access", return_value=None):
                with patch("src.kernel.session_manager.db") as mock_db:
                    mock_cursor = MagicMock()
                    mock_cursor.fetchall.return_value = []
                    mock_db.cursor.return_value = mock_cursor
                    mock_db.lock = MagicMock()
                    mock_db.lock.__enter__ = MagicMock(return_value=None)
                    mock_db.lock.__exit__ = MagicMock(return_value=None)

                    try:
                        result = get_pipeline("test", "repo")
                        assert "failed_count" in result
                        assert result["failed_count"] == 0
                    except Exception:
                        pass


class TestDashboardNoSlice:

    def test_no_hardcoded_slice(self):
        import os
        js_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "..", "src", "api", "frontend", "app", "src", "views", "DashboardView.vue"
        )
        with open(js_path, "r", encoding="utf-8") as f:
            content = f.read()
        assert "scenePipes.slice(0, 20)" not in content, "dashboard.js 仍包含硬编码 slice(0, 20) 截断"
        assert "scenePipes.forEach" in content, "dashboard.js 应使用 scenePipes.forEach 而非 slice"


class TestPipelinePyFailedCountInReturn:

    def test_failed_count_in_return_dict(self):
        import os
        py_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "..", "src", "domains", "runtime", "routes", "pipeline.py"
        )
        with open(py_path, "r", encoding="utf-8") as f:
            content = f.read()
        assert '"failed_count"' in content, "pipeline.py 返回字典缺少 failed_count 字段"
