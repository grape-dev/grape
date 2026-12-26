import time

from src.domains.insight import public as _insight_public
from src.kernel.config import log
from src.kernel.domain_db import cursor as _domain_cursor
from src.kernel.id_gen import uuid7_str


def _commit(c) -> None:
    conn = getattr(c, "connection", None)
    if conn is not None:
        conn.commit()
        return
    from src.kernel.session_manager import db

    db.commit()


def _is_plaintext_credential(config_json: str) -> bool:
    if not config_json:
        return False
    if config_json.lstrip().startswith("{"):
        return True
    return len(config_json.split(":", 2)) != 3


def backfill_uuid() -> None:
    with _domain_cursor("mgmt") as c:
        for _ddl in ("ALTER TABLE user_credentials ADD COLUMN id TEXT DEFAULT ''",
                     "ALTER TABLE user_credentials ADD COLUMN created_at TEXT DEFAULT ''"):
            try:
                c.execute(_ddl)
            except Exception:
                pass
        try:
            now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
            c.execute(
                "SELECT user_id, provider, COALESCE(kind,'') FROM user_credentials "
                "WHERE id IS NULL OR id=''")
            need = c.fetchall()
            for user_id, provider, kind in need:
                c.execute(
                    "UPDATE user_credentials SET id=?, "
                    "created_at=CASE WHEN created_at IS NULL OR created_at='' THEN ? ELSE created_at END "
                    "WHERE user_id=? AND provider=? AND COALESCE(kind,'')=?",
                    (uuid7_str(), now, user_id, provider, kind))
            if need:
                _commit(c)
                log.info(f"user_credentials UUID backfill: {len(need)} rows")
        except Exception as e:
            from src.kernel.db_errors import missing_schema
            if missing_schema(e):
                log.debug(f"user_credentials UUID backfill skipped (no local schema): {e}")
            else:
                log.warning(f"user_credentials UUID backfill failed: {e}")


def backfill_encryption() -> None:
    try:
        from src.domains.mgmt.auth.credential_crypto import encrypt

        with _domain_cursor("mgmt") as c:
            c.execute(
                "SELECT user_id, provider, COALESCE(kind,''), config_json FROM user_credentials")
            rows = c.fetchall()
            plain = [(uid, prov, kind, cfg) for uid, prov, kind, cfg in rows
                     if _is_plaintext_credential(cfg)]
            for uid, prov, kind, cfg in plain:
                c.execute(
                    "UPDATE user_credentials SET config_json=? "
                    "WHERE user_id=? AND provider=? AND COALESCE(kind,'')=?",
                    (encrypt(cfg), uid, prov, kind))
            if plain:
                _commit(c)
                log.info(f"user_credentials plaintext encryption backfill: {len(plain)} rows")
    except Exception as e:
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            log.debug(f"user_credentials encrypt backfill skipped (no local schema): {e}")
        else:
            log.warning(f"user_credentials encrypt backfill failed: {e}")


def backfill_repo_credentials_encrypt() -> int:
    try:
        from src.domains.mgmt.auth.credential_crypto import encrypt

        rows = _insight_public.list_repo_credentials_with_nonempty_value()
        plain = [(rk, ct, val) for rk, ct, val in rows
                 if ":" not in val]
        if plain:
            _insight_public.update_repo_credential_values(
                [(rk, ct, encrypt(val)) for rk, ct, val in plain])
            log.info(f"grape_t_repo_credentials encryption backfill: {len(plain)} rows")
        return len(plain)
    except Exception as e:
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            log.debug(f"grape_t_repo_credentials encrypt backfill skipped (no local schema): {e}")
        else:
            log.warning(f"grape_t_repo_credentials encrypt backfill failed: {e}")
        return 0


def backfill_repo_credentials_uuid() -> int:
    try:
        need = _insight_public.list_repo_credentials_without_id()
        if need:
            log.warning(f"grape_t_repo_credentials: {len(need)} rows with empty id "
                        f"(D99 主键化后不应出现，检查库版本): {need[:3]}")
        return len(need)
    except Exception as e:
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            log.debug(f"grape_t_repo_credentials UUID backfill skipped (no local schema): {e}")
        else:
            log.warning(f"grape_t_repo_credentials UUID backfill failed: {e}")
        return 0

def run() -> None:
    backfill_uuid()
    backfill_encryption()
    backfill_repo_credentials_encrypt()
    backfill_repo_credentials_uuid()
