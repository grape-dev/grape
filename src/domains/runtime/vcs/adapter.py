from .base import VcsBackend
from .gitcode import GitCodeBackend
from .github import GitHubBackend
from .gitlab import GitLabBackend


_BACKENDS = {
    "gitcode": GitCodeBackend(),
    "github": GitHubBackend(),
    "gitlab": GitLabBackend(),
}

_WEBHOOK_PATH_MAP = {
    "/webhook/gitcode": "gitcode",
    "/webhook/github": "github",
    "/webhook/gitlab": "gitlab",
}


def register_vcs_backend(name: str, backend):
    _BACKENDS[name] = backend
    _WEBHOOK_PATH_MAP[backend.webhook_path] = name


def _generic_backend_for(provider: str):
    try:
        from .platform_card import get_platform_card
        from .dialects import get_dialect, GenericBackend
        card = get_platform_card(provider)
        if not card:
            return None
        dialect = get_dialect(card.dialect)
        if not dialect:
            return None
        return GenericBackend(card, dialect)
    except Exception:
        return None


def get_backend(source: str):
    if not source:
        return None
    backend = _BACKENDS.get(source)
    if backend is not None:
        return backend
    return _generic_backend_for(source)


def list_webhook_providers() -> "list[tuple[str, str]]":
    out = [(name, b.webhook_path) for name, b in _BACKENDS.items()]
    try:
        from .platform_card import list_vcs_platforms
        for provider in list_vcs_platforms():
            if provider in _BACKENDS:
                continue
            gb = _generic_backend_for(provider)
            if gb is not None:
                out.append((provider, gb.webhook_path))
    except Exception:
        pass
    return out


def normalize_event(raw, event_header, source: str = "gitcode") -> dict:
    backend = get_backend(source) or _BACKENDS["gitcode"]
    return backend.normalize(raw, event_header)


def get_event_header(headers: dict) -> tuple[str, str]:
    headers_lower = {k.lower(): v for k, v in headers.items()}
    for source, backend in ((s, get_backend(s)) for s, _ in list_webhook_providers()):
        if backend is None:
            continue
        header_value = headers_lower.get(backend.event_header_key.lower())
        if header_value:
            return header_value, source
    return headers_lower.get("x-gitcode-event", "unknown"), "gitcode"


def resolve_source_by_path(path: str) -> str:
    if path in _WEBHOOK_PATH_MAP:
        return _WEBHOOK_PATH_MAP[path]
    for provider, webhook_path in list_webhook_providers():
        if webhook_path == path:
            return provider
    return "gitcode"
