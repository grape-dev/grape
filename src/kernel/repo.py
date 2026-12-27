
from src.kernel.ports import vcs_cards as _vcs_cards
from src.kernel.repo_key import parse_repo_key

_HOSTS = {"gitcode": "gitcode.com", "github": "github.com"}
_API_BASES = {"gitcode": "https://gitcode.com/api/v5", "github": "https://api.github.com"}


def _card_for(provider: str):
    try:
        return _vcs_cards.get_platform_card(provider)
    except Exception:
        return None


class Repo:

    def __init__(self, repo_key: str):
        self.repo_key = repo_key
        self.provider, self.owner, self.name = parse_repo_key(repo_key)

    @property
    def api_base(self) -> str:
        _card = _card_for(self.provider)
        if _card is not None and _card.api_base:
            return _card.api_base
        return _API_BASES.get(self.provider, _API_BASES["gitcode"])

    @property
    def clone_url(self) -> str:
        _card = _card_for(self.provider)
        host = _card.host if (_card is not None and _card.host) else \
            _HOSTS.get(self.provider, _HOSTS["gitcode"])
        from src.kernel.repo_key import normalize_scheme
        scheme = normalize_scheme(
            getattr(_card, "scheme", "") if _card is not None else "", "https")
        return f"{scheme}://{host}/{self.owner}/{self.name}.git"

    @property
    def bot_token(self) -> str:
        from src.kernel.token_service import get_repo_bot_token
        return get_repo_bot_token(self.repo_key)
