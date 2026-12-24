

class VerificationStoreError(Exception):
    pass


def _default_connection():
    from src.kernel.session_manager import db, db_lock
    return db, db_lock


class VerificationCodeStore:

    def __init__(self, connection_provider=None):
        self._connection_provider = connection_provider or _default_connection

    def _connection(self):
        return self._connection_provider()

    def _run(self, work):
        db, db_lock = self._connection()
        try:
            with db_lock:
                c = db.cursor()
                result = work(c)
                db.commit()
                return result
        except VerificationStoreError:
            raise
        except Exception as e:
            raise VerificationStoreError(str(e)) from e

    def _query(self, work):
        db, db_lock = self._connection()
        try:
            with db_lock:
                return work(db.cursor())
        except VerificationStoreError:
            raise
        except Exception as e:
            raise VerificationStoreError(str(e)) from e

    def insert(self, email: str, code_hash: str, scene: str, ip: str,
               expires_at: str, created_at: str) -> None:
        def _work(c):
            c.execute(
                "INSERT INTO verification_codes "
                "(email, code_hash, scene, ip, attempts, used, expires_at, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (email, code_hash, scene, ip, 0, 0, expires_at, created_at),
            )
        self._run(_work)

    def insert_shadow(self, email: str, scene: str, ip: str, created_at: str) -> None:
        def _work(c):
            c.execute(
                "INSERT INTO verification_codes "
                "(email, code_hash, scene, ip, attempts, used, expires_at, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (email, "", scene, ip, 0, 1, created_at, created_at),
            )
        self._run(_work)

    def mark_all_used(self, email: str, scene: str) -> bool:
        def _work(c):
            c.execute(
                "UPDATE verification_codes SET used=1 WHERE email=? AND scene=? AND used=0",
                (email, scene),
            )
            return c.rowcount > 0
        return self._run(_work)

    def mark_used(self, vc_id: int) -> bool:
        def _work(c):
            c.execute(
                "UPDATE verification_codes SET used=1 WHERE id=? AND used=0",
                (vc_id,),
            )
            return c.rowcount > 0
        return self._run(_work)

    def increment_attempts(self, vc_id: int, max_attempts: int) -> None:
        def _work(c):
            c.execute(
                "UPDATE verification_codes "
                "SET used = CASE WHEN attempts + 1 >= ? THEN 1 ELSE used END, "
                "    attempts = attempts + 1 "
                "WHERE id = ? AND used = 0",
                (max_attempts, vc_id),
            )
        self._run(_work)

    def purge_expired(self, now: str, shadow_cutoff: str) -> None:
        def _work(c):
            c.execute(
                "DELETE FROM verification_codes "
                "WHERE (code_hash <> '' AND expires_at < ?) "
                "   OR (code_hash = '' AND created_at < ?)",
                (now, shadow_cutoff),
            )
        self._run(_work)

    def active_rows(self, email: str, scene: str) -> list:
        def _work(c):
            c.execute(
                "SELECT id, code_hash, attempts, expires_at FROM verification_codes "
                "WHERE email=? AND scene=? AND used=0 "
                "ORDER BY created_at DESC, id DESC",
                (email, scene),
            )
            return list(c.fetchall() or [])
        return self._query(_work)

    def has_any_code(self, email: str, scene: str) -> bool:
        def _work(c):
            c.execute(
                "SELECT COUNT(*) FROM verification_codes "
                "WHERE email=? AND scene=? AND code_hash <> ''",
                (email, scene),
            )
            row = c.fetchone()
            return bool(row and row[0] > 0)
        return self._query(_work)

    def count_sends_since(self, email: str, scene: str, since: str) -> int:
        def _work(c):
            if scene:
                c.execute(
                    "SELECT COUNT(*) FROM verification_codes "
                    "WHERE email=? AND scene=? AND created_at>=?",
                    (email, scene, since),
                )
            else:
                c.execute(
                    "SELECT COUNT(*) FROM verification_codes "
                    "WHERE email=? AND created_at>=?",
                    (email, since),
                )
            return c.fetchone()[0]
        return self._query(_work)

    def count_ip_since(self, ip: str, since: str) -> int:
        def _work(c):
            c.execute(
                "SELECT COUNT(*) FROM verification_codes "
                "WHERE ip=? AND created_at>=? "
                "AND NOT (scene='change_email' AND COALESCE(code_hash,'')='')",
                (ip, since),
            )
            return c.fetchone()[0]
        return self._query(_work)

    def last_created_at(self, email: str, scene: str):
        def _work(c):
            c.execute(
                "SELECT created_at FROM verification_codes "
                "WHERE email=? AND scene=? ORDER BY created_at DESC LIMIT 1",
                (email, scene),
            )
            row = c.fetchone()
            return row[0] if row else None
        return self._query(_work)
