"""Shell HTML <script> tag balance guard.

PR #3405 root cause: the repo-side shell/index.html lost two <script>
open tags during a batch merge (open 44 / close 46). The JS body was
serialized as page text, window.__I18N_CACHE_VER__ never executed and
i18n fell back to bare keys. All existing frontend ratchets (bundle /
cache / i18n) lock version numbers and fingerprints only — none of them
parse HTML, so tag imbalance sailed through every static gate.

This suite asserts, for every checked-in HTML under src/api/frontend,
that the count of '<script' equals the count of '</script' so a lost
open tag fails fast instead of surfacing as "source text renders as
page body + i18n broken" in a real browser.
"""

from pathlib import Path

import pytest

FRONTEND_ROOT = Path(__file__).resolve().parents[2] / "src" / "api" / "frontend"

# Entrypoints that must exist; a renamed/moved page without an updated
# list here should fail loudly rather than pass by silence.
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
    """Guard the guard: zero files collected would be a silent pass."""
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
