from __future__ import annotations

import logging

log = logging.getLogger(__name__)




def _descriptors_from_tables() -> "list[dict] | None":
    from src.domains.platform.importer import is_table_backed

    if not is_table_backed():
        return None

    from sqlalchemy.orm import Session

    from src.kernel.persistence.engine import get_engine
    from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

    with Session(get_engine()) as s:
        rows = list(RepoPlatformRepo.list_all(s))
    if not rows:
        return None

    from src.domains.runtime.public import platform_scheme_from_endpoints

    out = []
    for r in rows:
        if not bool(getattr(r, "enabled", 1)):
            continue
        provider = str(getattr(r, "provider", "") or "")
        if not provider:
            continue
        host = str(getattr(r, "host", "") or "")
        pat_url = str(getattr(r, "pat_create_url", "") or "")
        scheme = platform_scheme_from_endpoints(
            str(getattr(r, "api_base", "") or ""),
            str(getattr(r, "download_base", "") or ""),
        )
        if not (str(getattr(r, "api_base", "") or "")
                or str(getattr(r, "download_base", "") or "")):
            row_scheme = str(getattr(r, "scheme", "") or "").strip().lower()
            if row_scheme in ("http", "https"):
                scheme = row_scheme
        if not pat_url and host:
            from src.domains.runtime.public import default_pat_create_url
            pat_url = default_pat_create_url(
                str(getattr(r, "dialect", "") or ""), host, scheme)
        out.append({
            "provider": provider,
            "name": str(getattr(r, "name", "") or provider),
            "host": host,
            "scheme": scheme,
            "dialect": str(getattr(r, "dialect", "") or ""),
            "brand_color": str(getattr(r, "brand_color", "") or ""),
            "pat_create_url": pat_url,
        })
    return out


def _descriptors_from_cards() -> "list[dict]":
    from src.domains.runtime.public import (
        default_pat_create_url, get_platform_card, list_vcs_platforms,
    )

    out = []
    for provider in list_vcs_platforms():
        card = get_platform_card(provider)
        if card is None:
            continue
        out.append({
            "provider": provider,
            "name": card.name,
            "host": card.host,
            "scheme": card.scheme,
            "dialect": card.dialect,
            "brand_color": card.brand_color,
            "pat_create_url": card.pat_create_url or (
                default_pat_create_url(card.dialect, card.host, card.scheme)),
        })
    return out


def platform_descriptors() -> "list[dict]":
    try:
        rows = _descriptors_from_tables()
    except Exception as e:
        log.warning(f"repo platform table read failed, fallback to cards: {e}")
        rows = None
    if rows is not None:
        return rows
    try:
        return _descriptors_from_cards()
    except Exception as e:
        log.warning(f"repo platform card read failed: {e}")
        return []


def supported_platforms() -> "list[str]":
    return [str(d["provider"]) for d in platform_descriptors()]
