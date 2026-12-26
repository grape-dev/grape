
from pathlib import Path

import pytest

FRONTEND_ROOT = Path(__file__).resolve().parents[2] / "src" / "api" / "frontend"

REQUIRED_ENTRIES = (
    "shell/index.html",
    "shell/register.html",
    "shell/forgot.html",
    "shell/admin.html",
    "shell/help.html",
)


def _frontend_html_files():
    return sorted(p for p in FRONTEND_ROOT.rglob("*.html") if p.is_file())


def test_frontend_html_files_discovered_and_entries_present():
    files = _frontend_html_files()
    assert files, f"no HTML found under {FRONTEND_ROOT}"
    rel = {str(p.relative_to(FRONTEND_ROOT)) for p in files}
    for entry in REQUIRED_ENTRIES:
        assert entry in rel, f"required shell entry missing: {entry}"


@pytest.mark.parametrize(
    "html_path", _frontend_html_files(), ids=lambda p: str(p.relative_to(FRONTEND_ROOT))
)
def test_script_open_and_close_tags_balance(html_path):
    text = html_path.read_text(encoding="utf-8")
    opens = text.count("<script")
    closes = text.count("</script")
    assert opens == closes, (
        f"{html_path.relative_to(FRONTEND_ROOT)}: <script open tags ({opens}) "
        f"do not match closing tags ({closes}); an orphan close tag serializes "
        "the JS body as page text and breaks early/i18n inline scripts"
    )
