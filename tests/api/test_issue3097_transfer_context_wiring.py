from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FRONT = ROOT / "src" / "api" / "frontend"
SHELL = FRONT / "shell"
APP = FRONT / "app" / "src"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="ignore")


def test_shell_and_components_call_transfer_context():
    for rel in ("shell/js/app.js", "app/src/views/AccountView.vue",
                "app/src/components/BindDialog.vue"):
        text = _read(FRONT / rel)
        assert "/auth/transfer-context" in text, (
            f"{rel} 未调用 GET /auth/transfer-context（#3097：popup 模式票据只在服务端）")


def test_no_binding_ticket_from_callback_url():
    app_js = _read(SHELL / "js" / "app.js")
    assert "params.get('binding_ticket')" not in app_js, (
        "app.js 仍从回调 URL 取 binding_ticket（服务端 popup 模式不传，属死分支）")


def test_transfer_expired_copy_is_i18n():
    for lang in ("zh", "en"):
        raw = _read(SHELL / "locales" / lang / "app.json")
        assert "transfer_context_expired" in raw, (
            f"locales/{lang}/app.json 缺 transfer_context_expired（取票失败必须可见）")


def test_frontend_has_no_hardcoded_transfer_failure_text():
    for rel in ("app/src/views/AccountView.vue", "app/src/components/BindDialog.vue"):
        text = _read(FRONT / rel)
        assert "transfer_context_expired" in text, (
            f"{rel} 未使用 i18n key transfer_context_expired")
