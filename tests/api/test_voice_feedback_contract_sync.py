import json
from pathlib import Path

from src.api.main import app
from src.api.openapi import custom_openapi

ROOT = Path(__file__).resolve().parents[2]
FEEDBACK_BODY = "src__domains__mgmt__routes__feedback__FeedbackBody"
TARGET_OPS = (
    ("/api/feedback", "post"),
    ("/api/feedback/mine", "get"),
    ("/api/feedback/{fid}", "delete"),
    ("/api/track/voice", "post"),
)


def _live():
    return custom_openapi(app, check_baseline=False)


def test_live_contract_exposes_voice_fields_and_retired_track_voice():
    schema = _live()
    props = schema["components"]["schemas"][FEEDBACK_BODY]["properties"]
    assert {"app_id", "origin", "kind"} <= set(props)
    op = schema["paths"]["/api/feedback"]["post"]
    assert "Voice feedback" in op.get("description", "")
    mine = schema["paths"]["/api/feedback/mine"]["get"]
    params = {p.get("name") for p in (mine.get("parameters") or [])
              if isinstance(p, dict)}
    assert {"app_id", "origin"} <= params
    assert "app_id/origin" in mine.get("description", "")
    del_op = schema["paths"]["/api/feedback/{fid}"]["delete"]
    assert "Voice feedback withdrawal" in del_op.get("description", "")
    voice = schema["paths"]["/api/track/voice"]["post"]
    assert "已下线" in voice.get("summary", "")
    assert "410" in voice.get("responses", {})
    assert "202" not in voice.get("responses", {})
    assert "413" not in voice.get("responses", {})
    assert "503" not in voice.get("responses", {})


def test_checked_in_contract_copies_match_live_target_operations():
    schema = _live()
    for rel in ("help/api/openapi-baseline.json",
                "src/api/frontend/shell/openapi.json"):
        data = json.loads((ROOT / rel).read_text(encoding="utf-8"))
        for path, method in TARGET_OPS:
            assert data["paths"][path][method] == schema["paths"][path][method], (
                f"{rel} {method.upper()} {path} 与实时渲染契约漂移")
        assert data["components"]["schemas"][FEEDBACK_BODY] == \
            schema["components"]["schemas"][FEEDBACK_BODY], f"{rel} FeedbackBody schema 漂移"


def test_feedback_docs_sync_voice_fields_and_retired_track_voice():
    for rel in ("docs/openapi/17-feedback.md", "help/api/17-feedback.md"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        for token in ("`app_id`", "`origin`", "`kind`", "complaint", "error_report",
                      "status: \"withdrawn\"", "VOICE_INGEST_RETIRED", "30 天"):
            assert token in text, f"{rel} 缺契约说明: {token}"
    for rel in ("docs/openapi/08-events.md", "help/api/08-events.md"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "VOICE_INGEST_RETIRED" in text, rel
        assert "410" in text, rel
        assert "/api/feedback" in text, rel


def test_contract_baselines_record_issue_change():
    integrity = json.loads((ROOT / "contracts/openapi_baseline.json").read_text(encoding="utf-8"))
    assert "8142" in integrity.get("change_reason", "")
    assert integrity.get("contract_version") == "2.3.1rc1"