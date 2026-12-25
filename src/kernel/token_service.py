from src.kernel.config import log
from src.kernel.ports import vcs_provider as _vcs_provider
from src.kernel.token_resolver import TokenResolver

try:
    from src.kernel.ports._base import PortNotBound as _PortNotBound
except Exception:
    class _PortNotBound(RuntimeError):
        pass


_PORT_UNBOUND_WARNED = False


def _provider_or_none(repo_key: str):
    try:
        return _vcs_provider.create_provider_from_repo_key(repo_key)
    except _PortNotBound:
        global _PORT_UNBOUND_WARNED
        if not _PORT_UNBOUND_WARNED:
            _PORT_UNBOUND_WARNED = True
            import os as _os
            log.warning(
                "vcs_provider 端口未绑定：本进程拿不到平台适配器，"
                "仓库 bot token / 回执身份归因在本进程不可用"
                f"（pid={_os.getpid()} 进程={_os.environ.get('GRAPE_PROCESS') or _os.path.basename(_os.sys.argv[0] or '?')}）")
        return None


AUTH_401_KEYWORDS = [
    "401 unauthorized", "token invalid", "token expired",
    "authentication failed", "invalid username or token",
    "could not read username", "fatal: authentication",
]


def is_auth_401_error(error_detail: str) -> bool:
    if not error_detail:
        return False
    _lower = error_detail.lower()
    return any(kw in _lower for kw in AUTH_401_KEYWORDS)


def get_bot_identity_token(repo_key: str) -> str:
    from src.kernel.token_resolver import get_bot_identity_token as _impl
    return _impl(repo_key)


def get_repo_bot_token(repo_key: str) -> str:
    if not repo_key:
        return ""
    provider = _provider_or_none(repo_key)
    if provider is None:
        return ""
    return TokenResolver(provider).get_token(repo_key)


def resolve_repo_token(repo_key: str):
    if not repo_key:
        from src.kernel.token_resolver import TokenResult
        return TokenResult(token="", level="", provider=None, repo_key="")
    provider = _provider_or_none(repo_key)
    if provider is None:
        from src.kernel.token_resolver import TokenResult
        return TokenResult(token="", level="", provider=None, repo_key=repo_key)
    return TokenResolver(provider).resolve(repo_key)


def resolve_repo_config_level(repo_key: str):
    if not repo_key:
        from src.kernel.token_resolver import TokenResult
        return TokenResult(token="", level="", provider=None, repo_key="")
    provider = _provider_or_none(repo_key)
    if provider is None:
        from src.kernel.token_resolver import TokenResult
        return TokenResult(token="", level="", provider=None, repo_key=repo_key)
    return TokenResolver(provider).resolve_config_level(repo_key)


def detect_and_mark_repo_token_expired(repo_key: str) -> str:
    if not repo_key:
        return ""
    provider = _provider_or_none(repo_key)
    if provider is None:
        return ""
    return TokenResolver(provider).detect_and_mark_expired(repo_key)


