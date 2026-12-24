from __future__ import annotations

import json
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.orm import Session

from src.kernel.config import log
from src.kernel.persistence.repositories_platform_object import (
    ChannelRepoLinkRepo,
    OAuthChannelRepo,
    RepoPlatformRepo,
    UserRepoPlatformLinkRepo,
)

_HISTORICAL_BOT_TOKEN_KEYS = {
    "gitcode": "gitcode_api_token",
    "github": "github_bot_token",
}
_HISTORICAL_BOT_USERNAME_KEYS = {
    "github": "github_bot_username",
}
_PAT_SUFFIX = "_pat"


@dataclass
class MigrationStats:
    oauth_channels: int = 0
    platform_bots: int = 0
    pat_links: int = 0
    oauth_links: int = 0
    derived_from: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "oauth_channels": self.oauth_channels,
            "platform_bots": self.platform_bots,
            "pat_links": self.pat_links,
            "oauth_links": self.oauth_links,
            "derived_from": self.derived_from,
            "skipped": self.skipped,
            "errors": list(self.errors),
        }


def _meta(key: str) -> str:
    from src.domains.mgmt.public import get_meta_value

    return (get_meta_value(key) or "").strip()


def _encrypt(value: str) -> str:
    from src.domains.mgmt.public import encrypt

    return encrypt(value) if value else ""


def _decrypt(value: str) -> str:
    from src.domains.mgmt.public import decrypt

    return decrypt(value) if value else ""



def migrate_oauth_client_credentials(session: Session) -> int:
    n = 0
    for row in OAuthChannelRepo.list_all(session):
        if (row.client_secret_enc or "") or (row.client_id_enc or ""):
            continue
        provider = row.provider
        client_id = _meta(f"oauth_{provider}_client_id")
        client_secret = _meta(f"oauth_{provider}_client_secret")
        if not (client_id and client_secret):
            raw = _meta("oauth_providers_config")
            if raw:
                try:
                    card = (json.loads(raw) or {}).get(provider) or {}
                    client_id = client_id or str(card.get("client_id") or "")
                    client_secret = client_secret or str(card.get("client_secret") or "")
                except Exception as e:
                    log.warning("oauth_providers_config 解析失败（%s）: %s", provider, e)
        if not client_secret:
            continue
        OAuthChannelRepo.set_client_credentials(
            session, provider, _encrypt(client_id), _encrypt(client_secret)
        )
        n += 1
    return n



def migrate_platform_bots(session: Session, stats: MigrationStats | None = None) -> int:
    stats = stats or MigrationStats()
    created = 0
    providers = {r.provider for r in RepoPlatformRepo.list_all(session)}
    providers |= set(_HISTORICAL_BOT_TOKEN_KEYS)
    try:
        seen = session.execute(
            text("SELECT key FROM meta WHERE key LIKE 'global_bot_%'")
        ).fetchall()
        for (key,) in seen:
            if key.startswith("global_bot_"):
                rest = key[len("global_bot_"):]
                for suffix, cut in (("_token", 6), ("_username", 9)):
                    if rest.endswith(suffix):
                        providers.add(rest[: -cut])
    except Exception as e:
        log.debug(f"platform migration: meta provider scan failed: {e}")

    for provider in sorted(providers):
        row = RepoPlatformRepo.get(session, provider)
        if row is None:
            stats.skipped += 1
            continue
        token = _meta(f"global_bot_{provider}_token") or _meta(_HISTORICAL_BOT_TOKEN_KEYS.get(provider, ""))
        username = _meta(f"global_bot_{provider}_username") or _meta(_HISTORICAL_BOT_USERNAME_KEYS.get(provider, ""))
        token_enc = _encrypt(token) if token else ""
        changed = False
        if token_enc and not (row.bot_token_enc or ""):
            row.bot_token_enc = token_enc
            changed = True
        if username and not (row.bot_username or ""):
            row.bot_username = username
            changed = True
        if changed:
            created += 1
    session.flush()
    stats.platform_bots += created
    return created


migrate_bot_accounts = migrate_platform_bots



def _pat_pairs(session: Session) -> list[tuple[str, str]]:
    pairs: dict[tuple[str, str], None] = {}
    for uid, prov, kind in session.execute(
        text("SELECT user_id, provider, COALESCE(kind,'') FROM user_credentials")
    ).fetchall():
        p = str(prov or "")
        k = str(kind or "")
        if k == "pat" and p:
            pairs[(str(uid), p)] = None
        elif not k and p.endswith(_PAT_SUFFIX):
            base = p[: -len(_PAT_SUFFIX)]
            if base:
                pairs[(str(uid), base)] = None
    return list(pairs)


def _oauth_pairs(session: Session) -> list[tuple[str, str]]:
    rows = session.execute(
        text(
            "SELECT grape_user_id, provider FROM external_identities "
            "WHERE COALESCE(unbound_at,'')='' AND COALESCE(status,1)=1"
        )
    ).fetchall()
    return [(str(u), str(p or "")) for u, p in rows if u and p]


def backfill_user_platform_links(session: Session) -> MigrationStats:
    stats = MigrationStats()
    platform_set = {r.provider for r in RepoPlatformRepo.list_all(session)}

    for uid, provider in _pat_pairs(session):
        if provider not in platform_set:
            stats.skipped += 1
            continue
        UserRepoPlatformLinkRepo.link(session, uid, provider)
        stats.pat_links += 1

    for uid, oauth_provider in _oauth_pairs(session):
        links = ChannelRepoLinkRepo.list_by_oauth(session, oauth_provider)
        targets = [str(l.repo_provider) for l in links]
        if not targets and oauth_provider in platform_set:
            targets = [oauth_provider]
        if not targets:
            stats.skipped += 1
            continue
        for repo_provider in targets:
            if repo_provider not in platform_set:
                continue
            UserRepoPlatformLinkRepo.link(session, uid, repo_provider)
            stats.oauth_links += 1
    return stats


def reconcile_visible_platforms(session: Session) -> dict:
    platform_set = {r.provider for r in RepoPlatformRepo.list_all(session)}
    expected: set[tuple[str, str]] = set()
    for uid, provider in _pat_pairs(session):
        if provider in platform_set:
            expected.add((uid, provider))
    for uid, oauth_provider in _oauth_pairs(session):
        links = ChannelRepoLinkRepo.list_by_oauth(session, oauth_provider)
        targets = [str(l.repo_provider) for l in links] or (
            [oauth_provider] if oauth_provider in platform_set else []
        )
        for rp in targets:
            if rp in platform_set:
                expected.add((uid, rp))
    actual = {
        (str(r.user_id), str(r.repo_provider))
        for r in session.execute(
            text("SELECT user_id, repo_provider FROM grape_t_user_repo_platform_link")
        ).fetchall()
    }
    missing = sorted(expected - actual)
    return {
        "expected": len(expected),
        "actual": len(actual),
        "missing": missing[:50],
        "missing_count": len(missing),
        "ok": not missing,
    }



def estimate_derived_from(session: Session) -> int:
    plain: dict[str, tuple[str, str]] = {}
    from sqlalchemy import select

    from src.kernel.persistence.models_platform_object import RepoPlatformModel

    for row in session.execute(select(RepoPlatformModel)).scalars().all():
        enc = getattr(row, "bot_token_enc", "") or ""
        if not enc:
            continue
        try:
            plain[_decrypt(enc)] = (row.provider, getattr(row, "bot_username", "") or "")
        except Exception as e:
            log.warning(f"platform migration: decrypt platform bot token failed provider={row.provider}: {e}")
            continue
    if not plain:
        return 0
    n = 0
    for cred_id, repo_key, value in session.execute(
        text("SELECT id, repo_key, value FROM grape_t_repo_credentials WHERE cred_type='bot'")
    ).fetchall():
        if not value:
            continue
        try:
            token = _decrypt(str(value))
        except Exception as e:
            log.warning(f"platform migration: decrypt repo bot credential failed id={cred_id}: {e}")
            continue
        hit = plain.get(token)
        if not hit:
            continue
        prov, username = hit
        from src.domains.insight.public import set_repo_credential_derived_from

        set_repo_credential_derived_from(cred_id, f"{prov}:{username}".rstrip(":"))
        n += 1
    return n



def run_all(session: Session) -> dict:
    stats = MigrationStats()
    report: dict = {"ok": False, "missing": [], "missing_count": -1}
    try:
        stats.oauth_channels = migrate_oauth_client_credentials(session)
        migrate_platform_bots(session, stats)
        back = backfill_user_platform_links(session)
        stats.pat_links = back.pat_links
        stats.oauth_links = back.oauth_links
        stats.skipped += back.skipped
        stats.derived_from = estimate_derived_from(session)
        report = reconcile_visible_platforms(session)
    except Exception as e:
        stats.errors.append(f"{type(e).__name__}: {e}")
        raise
    finally:
        log.info("D109 migration: %s | reconcile ok=%s missing=%s",
                 stats.as_dict(), report.get("ok"), report.get("missing_count"))
    return {"stats": stats.as_dict(), "reconcile": report}
