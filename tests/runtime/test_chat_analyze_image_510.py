from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app


def _client():
    app.dependency_overrides[get_current_user_or_api_key] = (
        lambda: {"id": 10510, "username": "analyze_tester"})
    return TestClient(app)


class TestAnalyzeImageMissingUrl:
    def teardown_method(self, method):
        app.dependency_overrides.pop(get_current_user_or_api_key, None)

    def test_analyze_image_missing_url(self):
        c = _client()
        r = c.get("/api/chat/analyze-image")
        assert r.status_code == 400, r.text
        body = r.json()
        assert body.get("detail", {}).get("code") == 400
        assert body.get("detail", {}).get("message") == "missing url parameter"

    def test_url_param_obs_signature_url_still_parsed(self):
        c = _client()
        obs_url = "http://example.com/img.png?AccessKeyId=AKIDEXAMPLE&Signature=sig%3D%3D&x=1&y=2"
        r = c.get("/api/chat/analyze-image?url=" + obs_url)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("error") == "domain not allowed"
        assert body.get("url") == obs_url
