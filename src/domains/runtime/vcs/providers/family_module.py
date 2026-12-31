from __future__ import annotations


class FamilyProviderModule:

    def __init__(self, card, family):
        self._card = card
        self._family = family
        self.API_BASE = str(getattr(card, "api_base", "") or "")
        self.provider = str(getattr(card, "provider", "") or "")

    def __getattr__(self, name: str):
        return getattr(self._family, name)

    def request(self, method: str, url: str, token: str, body: dict | None = None,
                timeout: "float | None" = None):
        if timeout is None:
            return self._family.request(method, url, token, body)
        return self._family.request(method, url, token, body, timeout=timeout)

    def __repr__(self) -> str:
        return f"<FamilyProviderModule {self.provider or '?'} api_base={self.API_BASE}>"


def family_module_for(card, family) -> FamilyProviderModule:
    return FamilyProviderModule(card, family)