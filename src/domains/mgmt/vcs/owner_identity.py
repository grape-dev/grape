from __future__ import annotations

from src.kernel.config import log

PROBE_TIMEOUT_SECONDS = 5


def _owner_fact_from_repo_info(info: dict, provider: str = "") -> "tuple[str, str]":
    if not isinstance(info, dict):
        return "", ""
    _keys = ("namespace", "owner") if str(provider or "").strip().lower().startswith("gitlab") \
        else ("owner", "namespace")
    raw = {}
    for _k in _keys:
        _v = info.get(_k)
        if isinstance(_v, dict) and _v:
            raw = _v
            break
    oid = str(raw.get("id") or "").strip()
    otype = str(raw.get("type") or raw.get("kind") or "").strip().lower()
    return oid, otype


def _user_fact(user: dict) -> "tuple[str, str]":
    if not isinstance(user, dict):
        return "", ""
    uid = str(user.get("id") or "").strip()
    utype = str(user.get("type") or user.get("kind") or "").strip().lower()
    if not utype and user.get("bot") is True:
        utype = "bot"
    return uid, utype


def resolve_owner_account(provider: str, owner: str, repo: str = "",
                          token: str = "") -> "dict | None":
    _provider = str(provider or "").strip()
    _owner = str(owner or "").strip()
    _repo = str(repo or "").strip()
    if not _provider or not _owner or not _repo:
        log.debug(f"owner account fact: missing required segment "
                  f"(provider={_provider!r} owner={_owner!r} repo={_repo!r}) -> fail-open")
        return None
    _token = str(token or "")
    if not _token:
        try:
            from src.domains.mgmt.user.db import get_global_bot_token_for

            _token = get_global_bot_token_for(_provider) or ""
        except Exception as e:
            log.debug(f"owner account fact: bot token lookup failed "
                      f"(provider={_provider} owner={_owner} repo={_repo}): "
                      f"{type(e).__name__}: {e}")
            return None
    if not _token:
        log.debug(f"owner account fact: no bot token configured "
                  f"(provider={_provider} owner={_owner} repo={_repo})")
        return None
    try:
        from src.domains.runtime.public import VcsApiClient

        client = VcsApiClient(_provider, _token, _owner, _repo)
    except Exception as e:
        log.debug(f"owner account fact: client build failed "
                  f"(provider={_provider} owner={_owner} repo={_repo}): "
                  f"{type(e).__name__}: {e}")
        return None
    try:
        info = client.get_repo_info(timeout=PROBE_TIMEOUT_SECONDS) or {}
    except Exception as e:
        log.debug(f"owner account fact: repo metadata probe failed "
                  f"(provider={_provider} owner={_owner} repo={_repo}): "
                  f"{type(e).__name__}: {e}")
        return None
    if not isinstance(info, dict):
        log.debug(f"owner account fact: unexpected repo metadata payload "
                  f"(provider={_provider} owner={_owner} repo={_repo} "
                  f"type={type(info).__name__})")
        return None
    if not str(info.get("error") or "").strip():
        oid, otype = _owner_fact_from_repo_info(info, _provider)
        return {"username": _owner, "id": oid, "type": otype,
                "owns_repo": True, "source": "repo_metadata"}
    if info.get("status_code") != 404:
        log.debug(f"owner account fact: repo metadata unavailable "
                  f"(provider={_provider} owner={_owner} repo={_repo} "
                  f"error={str(info.get('error') or '')[:120]!r})")
        return None
    try:
        user = client.get_user(_owner, timeout=PROBE_TIMEOUT_SECONDS) or {}
    except Exception as e:
        log.debug(f"owner account fact: account endpoint probe failed "
                  f"(provider={_provider} owner={_owner}): {type(e).__name__}: {e}")
        return {"username": _owner, "id": "", "type": "",
                "owns_repo": False, "source": "user_endpoint"}
    if not isinstance(user, dict) or str(user.get("error") or "").strip():
        _err = str(user.get("error") or "")[:120] if isinstance(user, dict) else ""
        log.debug(f"owner account fact: account endpoint returned no identity "
                  f"(provider={_provider} owner={_owner} error={_err!r})")
        return {"username": _owner, "id": "", "type": "",
                "owns_repo": False, "source": "user_endpoint"}
    uid, utype = _user_fact(user)
    return {"username": _owner, "id": uid, "type": utype,
            "owns_repo": False, "source": "user_endpoint"}
