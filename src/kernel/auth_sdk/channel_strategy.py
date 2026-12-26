from __future__ import annotations
from src.kernel.config import log
from src.kernel.ports import oauth as _oauth

from dataclasses import dataclass


@dataclass(frozen=True)
class IdentityClaims:

    provider: str
    external_id: str
    login: str = ""
    name: str = ""
    email: str = ""
    tokens: dict = None


class ChannelAuthError(Exception):
    pass


class LoginChannelStrategy:

    channel_type: str = ""
    needs_oauth_client: bool = True
    post_callback: bool = False

    def validate_card(self, card: dict) -> None:
        return

    def initiate_auth(self, state: str, redirect_uri: str, card: dict,
                      extra_state: "dict | None" = None) -> dict:
        raise NotImplementedError

    def handle_callback(self, callback_input: dict, card: dict) -> IdentityClaims:
        raise NotImplementedError

    def refresh(self, tokens: dict, card: dict) -> dict:
        raise ChannelAuthError(f"channel type {self.channel_type} has no refresh")



_CHANNEL_STRATEGIES: dict[str, LoginChannelStrategy] = {}
_BUILTIN_TYPES = ("oauth2", "oidc", "saml")


def register_channel_strategy(channel_type: str, strategy: LoginChannelStrategy) -> None:
    if channel_type in _BUILTIN_TYPES and _CHANNEL_STRATEGIES.get(channel_type) is not None:
        raise ChannelAuthError(f"builtin channel type {channel_type!r} cannot be overridden")
    if not channel_type or not channel_type.replace("_", "").replace("-", "").isalnum():
        raise ChannelAuthError(f"invalid channel type: {channel_type!r}")
    strategy.channel_type = channel_type
    _CHANNEL_STRATEGIES[channel_type] = strategy


def get_channel_strategy(channel_type: str) -> "LoginChannelStrategy | None":
    if channel_type == "oauth2":
        return _CHANNEL_STRATEGIES.get("oauth2")
    return _CHANNEL_STRATEGIES.get(channel_type)


def build_channel_strategy(provider: str) -> "LoginChannelStrategy":
    card = _oauth.get_provider(provider) or {}
    ctype = str(card.get("type") or "oauth2")
    strategy = get_channel_strategy(ctype)
    if strategy is None:
        raise ChannelAuthError(
            f"channel type {ctype!r} not registered (provider={provider!r}); "
            f"register via register_channel_strategy before configuring the card")
    _card_with_key = {**card, "provider_key": provider}
    strategy.validate_card(_card_with_key)
    return strategy



class OAuth2ChannelStrategy(LoginChannelStrategy):

    channel_type = "oauth2"

    _REQUIRED_FIELDS = ("auth_url", "token_url", "user_url")

    def validate_card(self, card: dict) -> None:
        missing = [f for f in self._REQUIRED_FIELDS if not str(card.get(f) or "")]
        if missing:
            raise ChannelAuthError(
                f"oauth2 channel card missing fields: {', '.join(missing)} "
                f"(provider={card.get('provider_key', '?')})")

    def initiate_auth(self, state: str, redirect_uri: str, card: dict,
                      extra_state: "dict | None" = None) -> dict:
        provider = card.get("provider_key") or ""
        out = _oauth.build_auth_url(provider, state, redirect_uri,
                                    extra_state_data=extra_state) or {}
        return {"redirect_url": out.get("redirect_url", "")}

    def handle_callback(self, callback_input: dict, card: dict) -> IdentityClaims:
        provider = card.get("provider_key") or ""
        code = str(callback_input.get("code") or "")
        redirect_uri = str(callback_input.get("redirect_uri") or "")
        if not code:
            raise ChannelAuthError("oauth2 callback missing code")
        tokens, _err = _oauth.exchange_token(provider, code, redirect_uri) or (None, "")
        tokens = tokens or {}
        access_token = str(tokens.get("access_token") or "")
        if not access_token:
            raise ChannelAuthError("oauth2 token exchange returned no access_token")
        user = _oauth.get_user_info(provider, access_token) or {}
        return normalize_identity_claims(provider, user, {
            "id_field": card.get("id_field", "id"),
            "login_field": card.get("login_field", "login"),
            "name_field": card.get("name_field", "nickname"),
            "email_field": card.get("email_field", "email"),
        }, tokens=tokens)



class OidcChannelStrategy(OAuth2ChannelStrategy):

    channel_type = "oidc"

    _DEFAULT_CLAIMS = {
        "id_field": "sub",
        "login_field": "preferred_username",
        "name_field": "name",
        "email_field": "email",
    }

    def handle_callback(self, callback_input: dict, card: dict) -> IdentityClaims:
        provider = card.get("provider_key") or ""
        code = str(callback_input.get("code") or "")
        redirect_uri = str(callback_input.get("redirect_uri") or "")
        tokens = dict(callback_input.get("_tokens") or {})
        if not tokens:
            if not code:
                raise ChannelAuthError("oidc callback missing code")
            tokens, _err = _oauth.exchange_token(provider, code, redirect_uri) or (None, "")
            tokens = tokens or {}
        access_token = str(tokens.get("access_token") or tokens.get("id_token") or "")
        if not access_token:
            raise ChannelAuthError("oidc token exchange returned no access_token")
        claims_map = dict(self._DEFAULT_CLAIMS)
        claims_map.update(card.get("claims_map") or {})
        user = {}
        try:
            user = _oauth.get_user_info(provider, access_token) or {}
        except Exception as e:
            user = {}
        if not user:
            id_token = str(tokens.get("id_token") or "")
            if id_token and id_token.count(".") == 2:
                try:
                    import base64 as _b64
                    import json as _json
                    _payload = id_token.split(".")[1]
                    _payload += "=" * (-len(_payload) % 4)
                    claims = _json.loads(_b64.urlsafe_b64decode(_payload))
                    user = {
                        "sub": str(claims.get("sub") or ""),
                        "preferred_username": str(claims.get("preferred_username")
                                                  or claims.get("sub") or ""),
                        "name": str(claims.get("name") or ""),
                        "email": str(claims.get("email") or ""),
                    }
                    log.info(f"oidc userinfo fallback: id_token claims decoded "
                             f"(provider={provider}, sub={user['sub'][:8]}...)")
                except Exception as e2:
                    log.warning(f"oidc id_token decode fallback failed: {e2}")
        return normalize_identity_claims(provider, user, claims_map, tokens=tokens)



class SamlChannelStrategy(LoginChannelStrategy):

    channel_type = "saml"
    needs_oauth_client = False
    post_callback = True

    def validate_card(self, card: dict) -> None:
        missing = []
        if not str(card.get("idp_sso_url") or ""):
            missing.append("idp_sso_url")
        amap = card.get("attribute_map") or {}
        ext_id_attr = str(amap.get("external_id") or "")
        if not ext_id_attr:
            missing.append("attribute_map.external_id")
        if missing:
            raise ChannelAuthError(
                f"saml channel card missing fields: {', '.join(missing)} "
                f"(provider={card.get('provider_key', '?')})")
        _n = ext_id_attr.lower()
        if any(k in _n for k in ("email", "mail", "transient")):
            raise ChannelAuthError(
                f"saml attribute_map.external_id={ext_id_attr!r} looks like an "
                f"email/transient attribute — binding key must be a persistent "
                f"identifier (S46); map a stable numeric/persistent attribute "
                f"instead (provider={card.get('provider_key', '?')})")

    def __init__(self, verify_assertion=None):
        self._verify_assertion = verify_assertion

    def initiate_auth(self, state: str, redirect_uri: str, card: dict,
                      extra_state: "dict | None" = None) -> dict:
        idp_sso = str(card.get("idp_sso_url") or "")
        if not idp_sso:
            raise ChannelAuthError("saml card missing idp_sso_url")
        _oauth.save_oauth_state(
            state, str(card.get("provider_key") or ""),
            {**(extra_state or {}), "redirect_uri": redirect_uri})
        sep = "&" if "?" in idp_sso else "?"
        return {"redirect_url": f"{idp_sso}{sep}RelayState={state}"}

    def handle_callback(self, callback_input: dict, card: dict) -> IdentityClaims:
        b64 = str(callback_input.get("SAMLResponse") or "")
        if not b64:
            raise ChannelAuthError("saml callback missing SAMLResponse")
        if self._verify_assertion is None:
            raise ChannelAuthError(
                "saml assertion verification not configured (IdP metadata required, S41)")
        attributes = self._verify_assertion(b64, card) or {}
        provider = str(card.get("provider_key") or "")
        amap = card.get("attribute_map") or {}
        return normalize_identity_claims(provider, attributes, {
            "id_field": amap.get("external_id", "external_id"),
            "login_field": amap.get("login", "login"),
            "name_field": amap.get("name", "name"),
            "email_field": amap.get("email", "email"),
        })



def normalize_identity_claims(provider: str, attributes: dict,
                              field_map: dict, tokens: dict | None = None) -> IdentityClaims:
    def _pick(field: str) -> str:
        v = attributes.get(field)
        if isinstance(v, list):
            v = v[0] if v else None
        return str(v).strip() if v is not None else ""

    external_id = _pick(field_map.get("id_field", "id"))
    login = _pick(field_map.get("login_field", "login"))
    if not external_id:
        raise ChannelAuthError(
            f"identity claim missing external_id (provider={provider!r}) — 绑定主键不可缺")
    if "@" in external_id:
        raise ChannelAuthError(
            f"external_id value {external_id!r} looks like an email address — "
            f"binding key must be a stable persistent identifier, not an email "
            f"(S46, provider={provider!r})")
    if not login:
        login = external_id
    return IdentityClaims(
        provider=provider,
        external_id=external_id,
        login=login,
        name=_pick(field_map.get("name_field", "name")),
        email=_pick(field_map.get("email_field", "email")),
        tokens=dict(tokens or {}),
    )


register_channel_strategy("oauth2", OAuth2ChannelStrategy())
register_channel_strategy("oidc", OidcChannelStrategy())
register_channel_strategy("saml", SamlChannelStrategy())
