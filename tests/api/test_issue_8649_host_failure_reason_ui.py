import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VIEW = ROOT / "src" / "api" / "frontend" / "app" / "src" / "views" / "ReposView.vue"
LOCALES = ROOT / "src" / "api" / "frontend" / "shell" / "locales"


def test_repos_view_maps_structured_host_failure_reasons():
    src = VIEW.read_text(encoding="utf-8")
    for needle in (
        "reason", "invite_permission_denied", "invite_rate_limited",
        "invite_upstream_error", "accept_failed", "bot_username",
        "retryable", "provider",
    ):
        assert needle in src, f"ReposView 未消费 409 detail.{needle}"
    assert "repos.host.reason." in src
    assert "repos.card.repair_host_failed" in src
    for reason in ("invite_member_conflict", "missing_credentials", "host_token_missing"):
        assert reason in src, f"ReposView reason 白名单缺 {reason}"


def test_host_failure_reason_locales_have_zh_en_parity():
    keys = (
        "invite_permission_denied", "invite_not_found", "invite_invalid",
        "invite_member_conflict", "invite_rate_limited", "invite_upstream_error",
        "invite_failed", "accept_failed", "insufficient_permission",
        "permission_probe_failed", "missing_credentials",
        "credentials_unavailable", "owner_token", "host_token_missing",
        "default", "default_retryable",
    )
    for lang in ("zh", "en"):
        data = json.loads((LOCALES / lang / "repos.json").read_text(encoding="utf-8"))
        reason_map = data.get("host", {}).get("reason", {})
        missing = [k for k in keys if not reason_map.get(k)]
        assert not missing, f"{lang} repos.host.reason 缺词条: {missing}"