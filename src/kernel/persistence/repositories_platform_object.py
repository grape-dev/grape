from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Iterable, Sequence

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from src.kernel.config import log
from src.kernel.id_gen import uuid7_str
from src.kernel.persistence.models_platform_object import (
    ChannelRepoLinkModel,
    OAuthChannelModel,
    RepoPlatformModel,
    UserRepoPlatformLinkModel,
)

_PROTECTED = {"enabled", "client_id_enc", "client_secret_enc", "created_at",
              "bot_token_enc", "bot_username", "bot_token_status", "bot_checked_at"}
_SEEDABLE_PROTECTED = {"bot_token_enc", "bot_username"}
_SEED_ONCE_DEFINITION = frozenset({
    "webhook_action_map", "webhook_body_paths", "webhook_content_key_paths",
    "webhook_redact_keys", "webhook_object_family_paths",
})
_JSON_TEXT_COLUMNS = _SEED_ONCE_DEFINITION
# 新装平台行的默认可见性（UC-D110-18：可见性写在初始化代码，平台卡不承载）。
# gitlab：历来默认不展示，部署方按需在管理台开启。
# gitea / azuredevops：跨方言扩展卡。它们的 api_base 依赖「实例/组织」而不是固定 SaaS
# （Gitea 自建实例域名各异，Azure DevOps 还多一层 org/project 路径），引导页直接放出会
# 产生"点了就能绑、绑完全是 404"的假可用平台，所以默认关闭，由管理员在管理台确认
# 主机与凭据形态后开启（管理台列表不受本集合影响，始终能看到全部平台行）。
DEFAULT_HIDDEN_PLATFORMS = frozenset({"gitlab", "gitea", "azuredevops"})


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


_COLUMN_CACHE: dict[str, set[str]] = {}


def _column_names(model) -> set[str]:
    name = model.__tablename__
    cols = _COLUMN_CACHE.get(name)
    if cols is None:
        cols = {c.key for c in model.__mapper__.columns}
        _COLUMN_CACHE[name] = cols
    return cols


def _default_enabled(provider: str) -> int:
    return 0 if str(provider) in DEFAULT_HIDDEN_PLATFORMS else 1


def _encode_json_column(key: str, value):
    if key in _JSON_TEXT_COLUMNS and isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return value


def _apply_fields(row, fields: dict, seed_only: frozenset = frozenset()) -> None:
    cols = _column_names(type(row))
    for key, value in fields.items():
        if key in _PROTECTED:
            if key in _SEEDABLE_PROTECTED and not (getattr(row, key, "") or ""):
                setattr(row, key, _encode_json_column(key, value))
            continue
        if key not in cols:
            raise ValueError(f"未知配置键 {key!r}（表 {row.__tablename__}, provider={row.provider}）——整条拒绝")
        if key in seed_only and (getattr(row, key, "") or ""):
            continue
        setattr(row, key, _encode_json_column(key, value))


def _upsert_config_row(
    session: Session,
    model,
    provider: str,
    fields: dict,
    config_hash: str,
    *,
    default_source: str = "config",
) -> str:
    row = session.execute(
        select(model).where(model.provider == provider)
    ).scalar_one_or_none()
    now = _now()
    if row is None:
        row = model(id=uuid7_str(), provider=provider, source=default_source, config_hash=config_hash)
        if "enabled" in getattr(model, "__table__").columns:
            row.enabled = _default_enabled(provider)
        _apply_fields(row, fields, seed_only=_SEED_ONCE_DEFINITION)
        session.add(row)
        session.flush()
        return "inserted"
    if row.source == "manual":
        return "manual_kept"
    if row.source == "orphaned":
        row.source = default_source
        row.enabled = 1
        row.config_hash = config_hash
        _apply_fields(row, fields, seed_only=_SEED_ONCE_DEFINITION)
        row.updated_at = now
        session.flush()
        return "restored"
    if (row.config_hash or "") == config_hash:
        return "skipped"
    _apply_fields(row, fields, seed_only=_SEED_ONCE_DEFINITION)
    row.config_hash = config_hash
    row.updated_at = now
    session.flush()
    return "updated"


def _mark_orphaned(session: Session, model, present_providers: Iterable[str]) -> list[str]:
    present = set(present_providers)
    rows = session.execute(select(model)).scalars().all()
    changed: list[str] = []
    for row in rows:
        if row.source == "manual" or row.provider in present:
            continue
        if row.source != "orphaned":
            row.source = "orphaned"
            row.enabled = 0
            row.updated_at = _now()
            changed.append(row.provider)
    session.flush()
    return changed


class OAuthChannelRepo:

    model = OAuthChannelModel

    @staticmethod
    def get(session: Session, provider: str) -> OAuthChannelModel | None:
        return session.execute(
            select(OAuthChannelModel).where(OAuthChannelModel.provider == provider)
        ).scalar_one_or_none()

    @staticmethod
    def list_all(session: Session, *, enabled_only: bool = False) -> Sequence[OAuthChannelModel]:
        stmt = select(OAuthChannelModel).order_by(OAuthChannelModel.provider)
        if enabled_only:
            stmt = stmt.where(OAuthChannelModel.enabled == 1)
        return session.execute(stmt).scalars().all()

    @staticmethod
    def upsert_from_config(session: Session, provider: str, fields: dict, config_hash: str) -> str:
        if "repo_links" in fields:
            fields = dict(fields)
            fields["repo_links_json"] = json.dumps(
                fields.pop("repo_links"), ensure_ascii=False, sort_keys=True
            )
        return _upsert_config_row(session, OAuthChannelModel, provider, fields, config_hash)

    @staticmethod
    def mark_orphaned(session: Session, present_providers: Iterable[str]) -> list[str]:
        return _mark_orphaned(session, OAuthChannelModel, present_providers)

    @staticmethod
    def set_enabled(session: Session, provider: str, enabled: bool) -> bool:
        res = session.execute(
            update(OAuthChannelModel)
            .where(OAuthChannelModel.provider == provider)
            .values(enabled=1 if enabled else 0, updated_at=_now())
        )
        return bool(getattr(res, "rowcount", 0))

    @staticmethod
    def set_client_credentials(session: Session, provider: str, client_id_enc: str, client_secret_enc: str) -> bool:
        res = session.execute(
            update(OAuthChannelModel)
            .where(OAuthChannelModel.provider == provider)
            .values(
                client_id_enc=client_id_enc,
                client_secret_enc=client_secret_enc,
                updated_at=_now(),
            )
        )
        return bool(getattr(res, "rowcount", 0))


class RepoPlatformRepo:

    model = RepoPlatformModel

    @staticmethod
    def get(session: Session, provider: str) -> RepoPlatformModel | None:
        return session.execute(
            select(RepoPlatformModel).where(RepoPlatformModel.provider == provider)
        ).scalar_one_or_none()

    @staticmethod
    def list_all(session: Session, *, enabled_only: bool = False) -> Sequence[RepoPlatformModel]:
        stmt = select(RepoPlatformModel).order_by(RepoPlatformModel.provider)
        if enabled_only:
            stmt = stmt.where(RepoPlatformModel.enabled == 1)
        return session.execute(stmt).scalars().all()

    @staticmethod
    def upsert_from_config(session: Session, provider: str, fields: dict, config_hash: str) -> str:
        return _upsert_config_row(session, RepoPlatformModel, provider, fields, config_hash)

    @staticmethod
    def upsert_manual(session: Session, provider: str, fields: dict) -> str:
        row = session.execute(
            select(RepoPlatformModel).where(RepoPlatformModel.provider == provider)
        ).scalar_one_or_none()
        if row is None:
            row = RepoPlatformModel(id=uuid7_str(), provider=provider,
                                    source="manual", config_hash="")
            setattr(row, "enabled", _default_enabled(provider))
            _apply_fields(row, fields)
            session.add(row)
            session.flush()
            return "inserted"
        if str(getattr(row, "source", "") or "") != "manual":
            return "config_owned"
        _apply_fields(row, fields)
        setattr(row, "updated_at", _now())
        session.flush()
        return "updated"

    @staticmethod
    def upsert_admin(session: Session, provider: str, fields: dict) -> str:
        row = session.execute(
            select(RepoPlatformModel).where(RepoPlatformModel.provider == provider)
        ).scalar_one_or_none()
        if row is None:
            row = RepoPlatformModel(id=uuid7_str(), provider=provider,
                                    source="manual", config_hash="")
            setattr(row, "enabled", _default_enabled(provider))
            _apply_fields(row, fields)
            session.add(row)
            session.flush()
            return "inserted"
        promoted = str(getattr(row, "source", "") or "") != "manual"
        if promoted:
            setattr(row, "source", "manual")
            setattr(row, "config_hash", "")
        _apply_fields(row, fields)
        setattr(row, "updated_at", _now())
        session.flush()
        return "promoted" if promoted else "updated"

    @staticmethod
    def mark_orphaned(session: Session, present_providers: Iterable[str]) -> list[str]:
        return _mark_orphaned(session, RepoPlatformModel, present_providers)

    @staticmethod
    def set_enabled(session: Session, provider: str, enabled: bool) -> bool:
        res = session.execute(
            update(RepoPlatformModel)
            .where(RepoPlatformModel.provider == provider)
            .values(enabled=1 if enabled else 0, updated_at=_now())
        )
        return bool(getattr(res, "rowcount", 0))


    @staticmethod
    def get_bot_token_enc(session: Session, provider: str) -> str:
        row = RepoPlatformRepo.get(session, provider)
        return (getattr(row, "bot_token_enc", "") or "") if row is not None else ""

    @staticmethod
    def get_bot(provider: str) -> dict:
        try:
            from sqlalchemy.orm import Session

            from src.kernel.persistence.engine import get_engine

            with Session(get_engine()) as s:
                row = RepoPlatformRepo.get(s, provider)
                if row is None:
                    return {}
                return {
                    "provider": row.provider,
                    "username": getattr(row, "bot_username", "") or "",
                    "token_present": bool(getattr(row, "bot_token_enc", "") or ""),
                    "token_status": getattr(row, "bot_token_status", "") or "unknown",
                    "checked_at": getattr(row, "bot_checked_at", "") or "",
                }
        except Exception:
            return {}

    @staticmethod
    def set_bot(session: Session, provider: str, *, username: str | None = None,
                token_enc: str | None = None) -> bool:
        values = {"updated_at": _now()}
        if username is not None:
            values["bot_username"] = username
        if token_enc is not None:
            values["bot_token_enc"] = token_enc
            values["bot_token_status"] = "unknown" if token_enc else ""
        res = session.execute(
            update(RepoPlatformModel).where(RepoPlatformModel.provider == provider).values(**values)
        )
        return bool(getattr(res, "rowcount", 0))

    @staticmethod
    def mark_bot_status(session: Session, provider: str, token_status: str, checked_at: str = "") -> bool:
        res = session.execute(
            update(RepoPlatformModel)
            .where(RepoPlatformModel.provider == provider)
            .values(bot_token_status=token_status, bot_checked_at=checked_at or _now(),
                    updated_at=_now())
        )
        return bool(getattr(res, "rowcount", 0))



class ChannelRepoLinkRepo:

    @staticmethod
    def get(session: Session, oauth_provider: str, repo_provider: str) -> "ChannelRepoLinkModel | None":
        return session.execute(
            select(ChannelRepoLinkModel).where(
                ChannelRepoLinkModel.oauth_provider == oauth_provider,
                ChannelRepoLinkModel.repo_provider == repo_provider,
            )
        ).scalar_one_or_none()

    @staticmethod
    def list_by_oauth(session: Session, oauth_provider: str) -> Sequence[ChannelRepoLinkModel]:
        return session.execute(
            select(ChannelRepoLinkModel)
            .where(ChannelRepoLinkModel.oauth_provider == oauth_provider)
            .order_by(ChannelRepoLinkModel.repo_provider)
        ).scalars().all()

    @staticmethod
    def list_by_repo(session: Session, repo_provider: str) -> Sequence[ChannelRepoLinkModel]:
        return session.execute(
            select(ChannelRepoLinkModel).where(ChannelRepoLinkModel.repo_provider == repo_provider)
        ).scalars().all()

    @staticmethod
    def set_manual(session: Session, oauth_provider: str, repo_provider: str) -> None:
        now = _now()
        row = ChannelRepoLinkRepo.get(session, oauth_provider, repo_provider)
        if row is not None:
            row.source = "manual"
            row.updated_at = now
            session.flush()
            return
        session.add(
            ChannelRepoLinkModel(
                id=uuid7_str(),
                oauth_provider=oauth_provider,
                repo_provider=repo_provider,

                source="manual",
                config_hash="",
                created_at=now,
                updated_at=now,
            )
        )
        session.flush()

    @staticmethod
    def delete_manual(session: Session, oauth_provider: str, repo_provider: str) -> bool:
        row = ChannelRepoLinkRepo.get(session, oauth_provider, repo_provider)
        if row is None or str(row.source) != "manual":
            return False
        session.delete(row)
        session.flush()
        return True

    @staticmethod
    def merge_for_oauth(session: Session, oauth_provider: str, links: Sequence[dict],
                        config_hash: str = "") -> int:
        manual = {
            str(l.repo_provider)
            for l in session.execute(
                select(ChannelRepoLinkModel).where(
                    ChannelRepoLinkModel.oauth_provider == oauth_provider,
                    ChannelRepoLinkModel.source == "manual",
                )
            ).scalars().all()
        }
        session.execute(
            delete(ChannelRepoLinkModel).where(
                ChannelRepoLinkModel.oauth_provider == oauth_provider,
                ChannelRepoLinkModel.source != "manual",
            )
        )
        now = _now()
        n = 0
        for link in links:
            rp = str(link.get("repo_provider") or "")
            if rp in manual:
                continue
            session.add(
                ChannelRepoLinkModel(
                    id=uuid7_str(),
                    oauth_provider=oauth_provider,
                    repo_provider=rp,
                    source=str(link.get("source") or "config"),
                    config_hash=config_hash,
                    created_at=now,
                    updated_at=now,
                )
            )
            n += 1
        session.flush()
        return n


def _expire_loaded_link(session: Session, user_id: str, repo_provider: str) -> None:
    try:
        row = session.execute(
            select(UserRepoPlatformLinkModel).where(
                UserRepoPlatformLinkModel.user_id == user_id,
                UserRepoPlatformLinkModel.repo_provider == repo_provider,
            )
        ).scalar_one_or_none()
        if row is not None:
            session.expire(row)
    except Exception as e:
        log.warning("_expire_loaded_link failed (%s/%s): %s", user_id, repo_provider, e)


class UserRepoPlatformLinkRepo:

    @staticmethod
    def get(session: Session, user_id: str, repo_provider: str) -> "UserRepoPlatformLinkModel | None":
        return session.execute(
            select(UserRepoPlatformLinkModel).where(
                UserRepoPlatformLinkModel.user_id == str(user_id),
                UserRepoPlatformLinkModel.repo_provider == repo_provider,
            )
        ).scalar_one_or_none()

    @staticmethod
    def list_by_user(session: Session, user_id: str) -> Sequence["UserRepoPlatformLinkModel"]:
        return session.execute(
            select(UserRepoPlatformLinkModel)
            .where(UserRepoPlatformLinkModel.user_id == str(user_id))
            .order_by(UserRepoPlatformLinkModel.repo_provider)
        ).scalars().all()

    @staticmethod
    def list_active_by_user(session: Session, user_id: str) -> Sequence["UserRepoPlatformLinkModel"]:
        return session.execute(
            select(UserRepoPlatformLinkModel).where(
                UserRepoPlatformLinkModel.user_id == str(user_id),
                UserRepoPlatformLinkModel.revoked_at == "",
            )
        ).scalars().all()

    @staticmethod
    def link(session: Session, user_id: str, repo_provider: str) -> None:
        now = _now()
        uid = str(user_id)
        vals = {
            "revoked_at": "", "revoked_reason": "", "updated_at": now,
            "linked_at": now, "created_at": now,
        }
        dialect = getattr(getattr(session, "bind", None), "dialect", None)
        name = getattr(dialect, "name", "")
        try:
            if name == "sqlite":
                from sqlalchemy.dialects.sqlite import insert as _ins

                stmt = _ins(UserRepoPlatformLinkModel).values(
                    id=uuid7_str(), user_id=uid, repo_provider=repo_provider, **vals)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["user_id", "repo_provider"],
                    set_={k: vals[k] for k in ("revoked_at", "revoked_reason", "updated_at")},
                )
                session.execute(stmt)
                session.flush()
                _expire_loaded_link(session, uid, repo_provider)
                return
            if name in ("mysql", "mariadb"):
                from sqlalchemy.dialects.mysql import insert as _ins

                stmt = _ins(UserRepoPlatformLinkModel).values(
                    id=uuid7_str(), user_id=uid, repo_provider=repo_provider, **vals)
                stmt = stmt.on_duplicate_key_update(
                    revoked_at="", revoked_reason="", updated_at=now)
                session.execute(stmt)
                session.flush()
                _expire_loaded_link(session, uid, repo_provider)
                return
        except Exception as e:
            log.warning("link upsert 失败，回落 UPDATE/INSERT（非致命）: %s", e)

        res = session.execute(
            update(UserRepoPlatformLinkModel)
            .where(
                UserRepoPlatformLinkModel.user_id == uid,
                UserRepoPlatformLinkModel.repo_provider == repo_provider,
            )
            .values(revoked_at="", revoked_reason="", updated_at=now)
        )
        if getattr(res, "rowcount", 0):
            session.flush()
            return
        session.add(
            UserRepoPlatformLinkModel(
                id=uuid7_str(), user_id=uid, repo_provider=repo_provider,
                linked_at=now, created_at=now, updated_at=now,
            )
        )
        session.flush()

    @staticmethod
    def revoke(session: Session, user_id: str, repo_provider: str, reason: str) -> None:
        now = _now()
        session.execute(
            update(UserRepoPlatformLinkModel)
            .where(
                UserRepoPlatformLinkModel.user_id == str(user_id),
                UserRepoPlatformLinkModel.repo_provider == repo_provider,
            )
            .values(revoked_at=now, revoked_reason=reason, updated_at=now)
        )
        session.flush()

