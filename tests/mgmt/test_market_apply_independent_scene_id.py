import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))
os.environ.setdefault("GRAPE_DB_DIR", tempfile.mkdtemp(prefix="grape-t-apply-"))

from fastapi.testclient import TestClient


def _setup() -> int:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "CREATE TABLE IF NOT EXISTS scene_market ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, display_name TEXT, "
            "description TEXT, nodes_json TEXT, onboarding TEXT, preset_custom_fields TEXT)")
        c.execute("DELETE FROM scene_market")
        c.execute(
            "INSERT INTO scene_market (name, display_name, description, nodes_json, onboarding) "
            "VALUES ('vod-template', 'VOD 流水线', 'desc', ?, 'repo-onboarding')",
            (json.dumps([{"id": "n1", "agent_type": "vod"}]),))
        market_id = c.lastrowid
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key LIKE 'gitcode:t/%'")
        db.commit()
    return market_id


def test_apply_generates_unique_scene_id_and_editable_name():
    from src.api.main import app
    from src.api.deps import get_current_user_or_api_key
    from src.kernel.session_manager import db, db_lock

    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": 1, "username": "test_user", "auth_type": "api_key"}
    try:
        client = TestClient(app)
        mid = _setup()
        qs = "?owner=t&repo=r1&repo_key=gitcode:t/r1"

        r1 = client.post(f"/api/scenes/market/{mid}/apply{qs}", json={"display_name": "小明的VOD"})
        assert r1.status_code == 200, r1.text
        sid1 = r1.json()["scene_id"]
        assert sid1.startswith("custom-"), f"scene_id should be custom-*, got {sid1}"
        assert sid1 != "vod-template"

        with db_lock:
            c = db.cursor()
            c.execute("SELECT scene_id, name FROM devops_pipeline_scene WHERE repo_key='gitcode:t/r1'")
            row = c.fetchone()
        assert row and row[0] == sid1 and row[1] == "小明的VOD", row

        r2 = client.post(f"/api/scenes/market/{mid}/apply{qs}", json={"display_name": "小明的VOD2号"})
        assert r2.status_code == 200, r2.text
        body2 = r2.json()
        sid2 = body2["scene_id"]
        assert sid2 != sid1, "重复应用应为全新场景（不是幂等复用）"
        assert sid2.startswith("custom-"), f"scene_id should be custom-*, got {sid2}"
        assert "reused" not in body2, f"重复 apply 不应复用既有场景: {body2}"
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM devops_pipeline_scene WHERE repo_key='gitcode:t/r1'")
            assert c.fetchone()[0] == 2, "同仓库两次应用应各自独立成行"

        r3a = client.post(f"/api/scenes/market/{mid}/apply?owner=t&repo=r2&repo_key=gitcode:t/r2",
                          json={"display_name": "占用名"})
        assert r3a.status_code == 200, r3a.text
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO scene_market (name, display_name, description, nodes_json, onboarding) "
                "VALUES ('tpl-conflict', 'TPL冲突', 'desc', '[]', 'repo-onboarding')")
            mid_c = c.lastrowid
            db.commit()
        r3 = client.post(f"/api/scenes/market/{mid_c}/apply?owner=t&repo=r2&repo_key=gitcode:t/r2",
                         json={"display_name": "占用名"})
        assert r3.status_code == 409, r3.text
        assert "更换名称" in r3.json()["detail"]["message"]

        r4 = client.post(f"/api/scenes/market/{mid}/apply?owner=t&repo=r3&repo_key=gitcode:t/r3")
        assert r4.status_code == 200, r4.text
        sid4 = r4.json()["scene_id"]
        assert sid4 != sid1, "不同仓库应用应为独立行"
        with db_lock:
            c = db.cursor()
            c.execute("SELECT name FROM devops_pipeline_scene WHERE scene_id=?", (sid4,))
            assert c.fetchone()[0] == "VOD 流水线"

        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO scene_market (name, display_name, description, nodes_json, onboarding) "
                "VALUES ('vod-template-2', 'VOD 流水线2', 'desc', '[]', 'repo-onboarding')")
            mid2 = c.lastrowid
            db.commit()
        r5 = client.post(f"/api/scenes/market/{mid2}/apply{qs}", json={"display_name": "小红的VOD"})
        assert r5.status_code == 200, r5.text
        sid5 = r5.json()["scene_id"]
        assert sid5 != sid1 and sid5.startswith("custom-")
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM devops_pipeline_scene WHERE repo_key='gitcode:t/r1'")
            assert c.fetchone()[0] == 3, "r1 仓库应有 3 条独立场景（同模板2次 + 另一模板1次）"

        print("ALL PASS")
    finally:
        app.dependency_overrides.clear()
