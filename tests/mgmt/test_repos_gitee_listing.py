import os

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(SRC_DIR, "data", "test_sessions.db"))
os.environ.setdefault("OBS_LOG_DB", "0")
os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
REPOS_PY = REPO_ROOT / "src/domains/mgmt/routes/repos.py"


def test_listable_providers_follow_platform_cards():
    from src.domains.mgmt.routes import repos

    assert "gitee" in repos._repo_listable_providers()
    src = REPOS_PY.read_text(encoding="utf-8")
    assert '("gitcode", "github")' not in src
    assert 'in ("gitcode", "github")' not in src


def test_fetch_and_cache_delegates_to_provider_port():
    from src.domains.mgmt.routes import repos

    mock_prov = MagicMock()
    mock_prov.fetch_repos_with_role.return_value = [
        {"full_name": "acme/web", "name": "web", "owner": "acme", "is_admin": True}]
    with patch("src.domains.mgmt.vcs.create_provider", return_value=mock_prov) as m_factory:
        out = repos._fetch_and_cache(1, "T", "gitee")
    m_factory.assert_called_once_with("gitee")
    mock_prov.fetch_repos_with_role.assert_called_once_with("T")
    assert out[0]["repo_key"] == "gitee:acme/web"


def test_repo_key_matches():
    from src.domains.mgmt.routes import repos

    assert repos._repo_key_matches("gitee:a/x", "gitee")
    assert not repos._repo_key_matches("gitee:a/x", "gitcode")
    assert repos._repo_key_matches("gitcode:a/x", "gitcode")
    assert repos._repo_key_matches("a/x", "gitcode")
    assert not repos._repo_key_matches("a/x", "gitee")
    assert not repos._repo_key_matches("gitlab:a/x", "gitcode")
