from __future__ import annotations

import json
from typing import Any

from src.kernel import db_registry, session_manager
from src.kernel.db import t_mgmt
from src.kernel.security_keyring_store import (
    META_KEY as _KEYRING_META_KEY,
    TABLE_DDL as _KEYRING_TABLE_DDL,
    TABLE_NAME as _KEYRING_TABLE_NAME,
    verify_table as _verify_keyring_table_on_conn,
)

_DOMAIN = "mgmt"


def _t(name: str) -> str:
    return name if db_registry.uses_own_dsn(_DOMAIN) else t_mgmt(name)
from src.kernel import db_registry, session_manager
from src.kernel.config import log
from src.domains.contracts.mgmt_service import MgmtService


def _provider_of_repo_key(repo_key: str) -> str:
    try:
        from src.kernel.repo_key import parse_repo_key
        return parse_repo_key(repo_key or "")[0] or ""
    except Exception as e:
        log.warning(f"mgmt_local: parse_repo_key({repo_key!r}) failed: {e}")
        return ""


def _provider_credential_columns(provider: str) -> tuple[str, str]:
    tok_col = wh_col = ""
    try:
        from src.domains.runtime.public import get_platform_card
        card = get_platform_card(provider) if provider else None
        if card is not None:
            tok_col = card.token_storage_field or ""
            wh_col = card.webhook_token_field or ""
    except Exception as e:
        log.warning(f"mgmt_local: platform card lookup failed for {provider!r}: {e}")
    if not tok_col and provider:
        tok_col = f"bot_{provider}_token"
    if not wh_col and provider:
        wh_col = f"{provider}_webhook_token"
    return tok_col, wh_col


def _repo_credential(repo_key: str, cred_type: str) -> str:
    try:
        from src.domains.insight import public as _insight_public
        raw = _insight_public.repo_credential_value(repo_key, cred_type)
    except Exception as e:
        log.warning(f"mgmt_local: grape_t_repo_credentials read failed ({repo_key}, {cred_type}): {e}")
        return ""
    if not raw:
        return ""
    from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
    return decrypt_field_or_empty(raw, field=cred_type, repo_key=repo_key)


def _as_int(value, default: int = 0) -> int:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


_DUAL_READ_LOG_AT: dict[str, float] = {}
_DUAL_READ_LOG_INTERVAL_SEC = 3600
_DUAL_READ_LOG_MAX = 2048


def _dual_read_log_due(repo_key: str) -> bool:
    import time as _time

    now = _time.time()
    last = _DUAL_READ_LOG_AT.get(repo_key, 0.0)
    if now - last < _DUAL_READ_LOG_INTERVAL_SEC:
        return False
    _DUAL_READ_LOG_AT[repo_key] = now
    if len(_DUAL_READ_LOG_AT) > _DUAL_READ_LOG_MAX:
        _cut = now - _DUAL_READ_LOG_INTERVAL_SEC
        for k in [k for k, v in list(_DUAL_READ_LOG_AT.items()) if v < _cut]:
            _DUAL_READ_LOG_AT.pop(k, None)
        if len(_DUAL_READ_LOG_AT) > _DUAL_READ_LOG_MAX:
            _overflow = len(_DUAL_READ_LOG_AT) - _DUAL_READ_LOG_MAX
            for _k, _ in sorted(_DUAL_READ_LOG_AT.items(), key=lambda kv: kv[1])[:_overflow]:
                _DUAL_READ_LOG_AT.pop(_k, None)
    return True


class MgmtServiceLocal(MgmtService):

    @property
    def _own_dsn(self) -> bool:
        return db_registry.uses_own_dsn(_DOMAIN)

    def authz_check(self, payload: dict) -> dict:
        from src.domains.authz import facade
        return facade.check(payload)

    @property
    def _db(self):
        return db_registry.domain_db(_DOMAIN) or session_manager.db

    @property
    def _lock(self):
        return db_registry.domain_lock(_DOMAIN) if self._own_dsn else session_manager.db_lock

    def _managed_repo_row(self, c, repo_key: str) -> dict:
        c.execute(
            f"SELECT * FROM {_t('managed_repos')} WHERE repo_key=?",
            (repo_key,),
        )
        row = c.fetchone()
        if not row:
            return {}
        cols = [d[0] for d in c.description] if c.description else []
        return dict(zip(cols, row)) if cols else dict(row)

    def context_ingest_webhook(self, repo_key: str, provider: str, event_header: str,
                               payload: dict, delivery_id: str = "") -> str:
        from src.domains.context.wiring import get_service
        from src.kernel.repo_key import to_repo_key

        if not repo_key or not delivery_id:
            return ""
        service = get_service()
        if not service.resolve_event(event_header, payload):
            return ""
        scope = f"repo:{to_repo_key(repo_key)}"
        if not service.ingest_delivery(scope, provider or "unknown", event_header, payload, delivery_id):
            return ""
        return delivery_id

    def get_repo_webhook_config(self, repo_key: str) -> dict:
        provider = _provider_of_repo_key(repo_key)
        _, wh_col = _provider_credential_columns(provider)
        with self._lock:
            c = self._db.cursor()
            data = self._managed_repo_row(c, repo_key)
            if not data:
                return {}
            platform_col = str((data.get(wh_col) if wh_col else "") or "")
            if platform_col:
                from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
                platform_col = str(decrypt_field_or_empty(
                    platform_col, field="platform_webhook", repo_key=repo_key) or "")
            webhook_secret = str(data.get("webhook_secret") or "")
            if webhook_secret:
                from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
                webhook_secret = str(decrypt_field_or_empty(
                    webhook_secret, field="webhook_secret", repo_key=repo_key) or "")
            _rc_token = ""
            try:
                _rc_token = str(_repo_credential(repo_key, "webhook") or "")
            except Exception as _e:
                log.warning(f"webhook rc read failed ({repo_key}): {type(_e).__name__}")
            if webhook_secret:
                webhook_token = webhook_secret
                webhook_secret_source = "webhook_secret"
                try:
                    _rc_legacy = _rc_token
                    _legacy = _rc_legacy or platform_col or webhook_secret
                    if _legacy and _legacy != webhook_token:
                        _legacy_src = ("repo_credential" if _rc_legacy
                                       else ("platform_column" if platform_col
                                             else "webhook_secret"))
                        if _dual_read_log_due(repo_key):
                            log.warning(
                                f"webhook dual-read divergence: repo={repo_key} "
                                f"chosen=webhook_secret legacy_source={_legacy_src}")
                except Exception as _e:
                    log.warning(f"webhook dual-read log skipped ({repo_key}): {_e}")
            elif _rc_token:
                webhook_token = _rc_token
                webhook_secret_source = "repo_credential"
            elif platform_col:
                webhook_token = platform_col
                webhook_secret_source = "platform_column"
            else:
                webhook_token = ""
                webhook_secret_source = "none"
        return {
            "repo_key": data.get("repo_key", repo_key),
            "webhook_token": webhook_token,
            "webhook_secret_source": webhook_secret_source,
            "bot_username": data.get("bot_username") or "",
            "org_id": data.get("org_id") or 0,
            "webhook_id": _as_int(data.get("webhook_id")),
        }

    def get_agent_session(self, repo_key: str, agent_type: str) -> dict:
        with self._lock:
            c = self._db.cursor()
            c.execute(
                f"SELECT id, repo_key, agent_type, skill, status "
                f"FROM {_t('devops_agent_session')} "
                f"WHERE repo_key=? AND agent_type=?",
                (repo_key, agent_type),
            )
            row = c.fetchone()
            if not row:
                return {}
            cols = [d[0] for d in c.description] if c.description else []
            data = dict(zip(cols, row)) if cols else dict(row)
            try:
                c.execute(
                    f"SELECT runtime_id FROM {_t('agent_type_runtime_pool')} "
                    f"WHERE agent_type=? AND enabled=1 "
                    f"ORDER BY priority ASC, weight DESC LIMIT 1",
                    (agent_type,),
                )
                pool_row = c.fetchone()
                data["runtime_id"] = pool_row[0] if pool_row else 0
            except Exception:
                data["runtime_id"] = 0
            data["skill_id"] = data.get("skill", "")
            return data

    def get_scene_config(self, repo_key: str) -> list:
        with self._lock:
            c = self._db.cursor()
            c.execute(
                f"SELECT scene_id, nodes_json, name "
                f"FROM {_t('devops_pipeline_scene')} WHERE repo_key=? "
                f"AND is_active=1",
                (repo_key,),
            )
            rows = c.fetchall()
            if not rows:
                return []
            cols = [d[0] for d in c.description] if c.description else []
            return [dict(zip(cols, r)) for r in rows] if cols else [dict(r) for r in rows]

    def get_scene_pool_engine_ids(self, scene_id: str) -> list:
        with self._lock:
            c = self._db.cursor()
            c.execute(
                f"SELECT nodes_json FROM {_t('devops_pipeline_scene')} "
                f"WHERE scene_id=?",
                (scene_id,),
            )
            row = c.fetchone()
            if not row:
                return []
            try:
                nodes = json.loads(row[0]) if row[0] else []
            except (json.JSONDecodeError, TypeError):
                return []
            agent_types = set()
            for node in nodes:
                tag = (node.get("tag") or node.get("skill") or "").lower()
                if tag:
                    agent_types.add(tag)
            if not agent_types:
                return []
            placeholders = ",".join("?" * len(agent_types))
            c.execute(
                f"SELECT DISTINCT runtime_id FROM {_t('agent_type_runtime_pool')} "
                f"WHERE agent_type IN ({placeholders}) AND enabled=1",
                list(agent_types),
            )
            return [r[0] for r in c.fetchall()]

    def verify_session_token(self, token_hash: str) -> dict:
        with self._lock:
            c = self._db.cursor()
            c.execute(
                f"SELECT id, session_key, repo_key, agent_type, user_id, expires_at "
                f"FROM {_t('session_api_tokens')} "
                f"WHERE token_sha256=?",
                (token_hash,),
            )
            row = c.fetchone()
            if not row:
                return {}
            cols = [d[0] for d in c.description] if c.description else []
            data = dict(zip(cols, row)) if cols else dict(row)
            data["credential_id"] = data.get("id")
            data["scope"] = "session"
            data["owner_id"] = data.get("user_id", 0)
            return data

    def get_bot_config(self, repo_key: str) -> dict:
        provider = _provider_of_repo_key(repo_key)
        bot_col, wh_col = _provider_credential_columns(provider)
        with self._lock:
            c = self._db.cursor()
            data = self._managed_repo_row(c, repo_key)
            if not data:
                return {}
            def _platform_decrypt(val) -> str:
                raw = str(val or "")
                if not raw:
                    return ""
                from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
                return str(decrypt_field_or_empty(raw, field="platform_bot", repo_key=repo_key) or "")

            bot_token = (
                _repo_credential(repo_key, "bot")
                or _platform_decrypt(data.get(bot_col) if bot_col else "")
                or ""
            )
            webhook_token = (
                _repo_credential(repo_key, "webhook")
                or _platform_decrypt(data.get(wh_col) if wh_col else "")
                or ""
            )
        return {
            "bot_token": bot_token,
            "bot_username": data.get("bot_username") or "",
            "webhook_token": webhook_token,
        }

    def get_skill(self, skill_id: str) -> Any:
        with self._lock:
            c = self._db.cursor()
            try:
                skill_id_int = int(skill_id)
            except (ValueError, TypeError):
                skill_id_int = 0
            if not skill_id_int:
                c.execute(
                    f"SELECT * FROM {_t('skill')} WHERE skill_name=? LIMIT 1",
                    (skill_id,),
                )
            else:
                c.execute(
                    f"SELECT * FROM {_t('skill')} WHERE id=? LIMIT 1",
                    (skill_id_int,),
                )
            row = c.fetchone()
            if not row:
                return None
            cols = [d[0] for d in c.description] if c.description else []
            return dict(zip(cols, row)) if cols else dict(row)



    _REPO_PUBLIC_COLS = ("repo_key", "repo_owner", "repo_name", "full_name", "webhook_id",
                         "dev_scene", "host_status", "bot_username", "org_id", "deploy_url",
                         "bot_token_status", "host_vcs_username", "created_at", "is_admin")
    _REPO_SECRET_COLS = ("gitcode_webhook_token", "webhook_secret", "bot_gitcode_token",
                         "bot_github_token", "github_webhook_token")
    _MAPPING_COLUMNS = {"feishu": "feishu_open_id", "gitcode": "gitcode_user",
                        "github": "github_login", "dingtalk": "dingtalk_user_id"}

    def get_repo_bundle(self, repo_key: str) -> dict:
        with self._lock:
            c = self._db.cursor()
            c.execute(
                f"SELECT {', '.join(self._REPO_PUBLIC_COLS)} FROM {_t('managed_repos')} "
                f"WHERE repo_key=?", (repo_key,))
            row = c.fetchone()
            if not row:
                return {}
            out = dict(zip(self._REPO_PUBLIC_COLS, row))
            c.execute(
                f"SELECT {', '.join(self._REPO_SECRET_COLS)} FROM {_t('managed_repos')} "
                f"WHERE repo_key=?", (repo_key,))
            flags = c.fetchone() or ()
            out["credentials"] = {
                name.replace("_token", ""): bool(flags[i]) for i, name in enumerate(self._REPO_SECRET_COLS)
            } if flags else {}
            c.execute(
                f"SELECT scene_id, name, is_active FROM {_t('devops_pipeline_scene')} "
                f"WHERE repo_key=? AND is_active=1 ORDER BY name", (repo_key,))
            out["scenes"] = [{"scene_id": r[0], "name": r[1] or r[0], "is_active": r[2]}
                             for r in c.fetchall()]
            return out

    def get_account(self, account_id: str) -> dict:
        with self._lock:
            c = self._db.cursor()
            c.execute(
                f"SELECT id, username, nickname, status FROM {_t('grape_accounts')} WHERE id=?",
                (account_id,))
            row = c.fetchone()
            if not row:
                return {}
            out = {"id": row[0], "username": row[1], "display_name": row[2] or row[1],
                   "status": row[3], "org_id": None}
            try:
                c.execute(f"SELECT org_id FROM {_t('org_member')} WHERE user_id=? "
                          f"ORDER BY org_id LIMIT 1", (account_id,))
                org = c.fetchone()
                out["org_id"] = org[0] if org else None
            except Exception:
                out["org_id"] = None
            return out

    def get_knowledge(self, knowledge_id: int) -> dict:
        cols = ("id", "name", "description", "scope", "repo_key", "agent_type", "issue_num",
                "status", "updated_at", "content_hash", "obs_key", "file_path")
        with self._lock:
            c = self._db.cursor()
            c.execute(
                f"SELECT {', '.join(cols)} FROM {_t('agent_shared_knowledge')} WHERE id=?",
                (int(knowledge_id),))
            row = c.fetchone()
            if not row:
                return {}
            out = dict(zip(cols, row))
        out["display_name"] = out.get("name") or ""
        out["has_content"] = bool(out.pop("obs_key", "") or out.get("file_path"))
        return out

    def get_user_mapping_batch(self, keys: list) -> list:
        keys = list(keys or [])[:200]
        by_platform: dict[str, list] = {}
        for k in keys:
            platform = str((k or {}).get("platform") or "").strip().lower()
            external = str((k or {}).get("external_id") or "").strip()
            by_platform.setdefault(platform, []).append(external)
        found: dict[tuple, str] = {}
        with self._lock:
            c = self._db.cursor()
            for platform, values in by_platform.items():
                column = self._MAPPING_COLUMNS.get(platform)
                if not column:
                    continue
                values = [v for v in dict.fromkeys(values) if v]
                if not values:
                    continue
                marks = ",".join(["?"] * len(values))
                c.execute(
                    f"SELECT {column}, user_id FROM {_t('unified_user_mapping')} "
                    f"WHERE {column} IN ({marks}) AND user_id IS NOT NULL "
                    f"AND user_id NOT IN ('', '0')", tuple(values))
                for ext, uid in c.fetchall():
                    found.setdefault((platform, ext), uid)
        out = []
        for k in keys:
            platform = str((k or {}).get("platform") or "").strip().lower()
            external = str((k or {}).get("external_id") or "").strip()
            uid = found.get((platform, external))
            out.append({"platform": platform, "external_id": external,
                        "user_id": uid, "matched": bool(uid)})
        return out


    def get_repo_platform_cards(self, enabled_only: bool = True) -> list:
        from src.domains.mgmt import public as _public

        return _public.repo_platform_cards(enabled_only=bool(enabled_only))

    @staticmethod
    def _require_keyring_writer(operation: str) -> None:
        from src.kernel.gsb.provider import caller_domain
        from src.kernel.security_audit import (
            KEYRING_LOCAL_ADMIN_ENV,
            KEYRING_LOCAL_ADMIN_VALUE,
            keyring_local_admin_enabled,
        )
        caller = caller_domain()
        if caller == "mgmt":
            return
        if caller is None and keyring_local_admin_enabled():
            return
        raise PermissionError(
            f"{operation} 仅允许 mgmt 域或显式本地运维入口"
            f"（{KEYRING_LOCAL_ADMIN_ENV}={KEYRING_LOCAL_ADMIN_VALUE}）调用（caller={caller}）")

    def get_security_keyring_raw(self) -> dict:
        try:
            from src.kernel import db_registry
            with db_registry.read_cursor_for("mgmt") as c:
                row = c.execute(
                    f"SELECT value FROM {_t(_KEYRING_TABLE_NAME)} WHERE key_name=?",
                    (_KEYRING_META_KEY,)).fetchone()
        except Exception as e:
            return {"state": "unavailable", "raw": "",
                    "error": f"{type(e).__name__}: {e}"}
        if row is None:
            return {"state": "absent", "raw": "", "error": ""}
        raw = str(row[0] or "")
        if not raw:
            return {"state": "absent", "raw": "", "error": ""}
        return {"state": "ok", "raw": raw, "error": ""}

    def save_security_keyring_raw(self, raw: str) -> str:
        self._require_keyring_writer("save_security_keyring_raw")
        import time as _time
        import uuid as _uuid
        from src.kernel import db_registry
        now = _time.strftime("%Y-%m-%d %H:%M:%S", _time.gmtime())
        try:
            with db_registry.cursor_for("mgmt", write=True) as c:
                row = c.execute(
                    f"SELECT id FROM {_t(_KEYRING_TABLE_NAME)} WHERE key_name=?",
                    (_KEYRING_META_KEY,)).fetchone()
                if row is not None:
                    c.execute(
                        f"UPDATE {_t(_KEYRING_TABLE_NAME)} "
                        "SET value=?, updated_at=? WHERE id=?",
                        (raw, now, row[0]))
                else:
                    c.execute(
                        f"INSERT INTO {_t(_KEYRING_TABLE_NAME)} "
                        "(id, key_name, value, updated_at) VALUES (?, ?, ?, ?)",
                        (_uuid.uuid4().hex, _KEYRING_META_KEY, raw, now))
        except Exception as e:
            raise RuntimeError(f"security_keyring 写 DB 失败：{e}") from e
        return raw

    def ensure_security_keyring_table(self) -> None:
        self._require_keyring_writer("ensure_security_keyring_table")
        from src.kernel import db_registry
        with db_registry.cursor_for("mgmt", write=True) as c:
            c.execute(_KEYRING_TABLE_DDL)

    def verify_security_keyring_table(self) -> bool:
        from src.kernel import db_registry
        try:
            with db_registry.read_cursor_for("mgmt") as c:
                return bool(_verify_keyring_table_on_conn(c))
        except Exception as e:
            log.warning(
                "security_keyring table verify failed (%s): %s",
                type(e).__name__, e,
            )
            raise

    def resolve_registered_scene_id(self, scene_id: str, repo_key: str = "") -> str:
        from src.domains.mgmt.pipeline_config import resolve_registered_scene_id
        return resolve_registered_scene_id(scene_id, repo_key)

    def get_repo_scene(self, repo_key: str) -> str:
        from src.domains.mgmt.user.db import get_repo_scene
        return get_repo_scene(repo_key)

    def get_default_fallback_scene(self, repo_key: str) -> str:
        from src.domains.mgmt.user.db import get_default_fallback_scene
        return get_default_fallback_scene(repo_key)

    def trusted_proxies(self) -> list:
        from src.domains.mgmt.auth.client_ip import trusted_proxies
        return trusted_proxies()

    def resolve_client_ip(self, peer: str, forwarded_for: str = "",
                          proxy_mark: str = "") -> str:
        from src.domains.mgmt.auth.client_ip import get_client_ip, PROXY_MARK_HEADER
        import types
        req = types.SimpleNamespace(
            client=types.SimpleNamespace(host=peer or ""),
            headers={PROXY_MARK_HEADER: proxy_mark or "",
                     "X-Forwarded-For": forwarded_for or ""})
        return get_client_ip(req)

    def repo_org_id(self, repo_key: str) -> str:
        from src.domains.mgmt import public as _mgmt_public
        value = _mgmt_public.repo_org_id_any(repo_key)
        return str(value or "")

    def is_org_personal(self, org_id: int) -> bool:
        from src.domains.mgmt.user.org_db import is_org_personal
        return bool(is_org_personal(org_id))

