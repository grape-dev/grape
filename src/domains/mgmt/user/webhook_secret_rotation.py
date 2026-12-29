from __future__ import annotations

import contextvars
import os
import time
import uuid

from src.kernel.config import log

_BATCH_CONTEXT: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "webhook_secret_rotation_batch_ctx", default=None)




def _log_upstream(method: str, url: str, status, started: float, *, ok: bool = True) -> None:
    elapsed_ms = max(0.0, (time.monotonic() - started) * 1000)
    safe_url = str(url).split("?", 1)[0]
    msg = (f"webhook secret rotation upstream {method} {safe_url} -> {status} "
           f"({elapsed_ms:.0f}ms)")
    if ok:
        log.info(msg)
    else:
        log.warning(msg)


def _repo_token(repo_key: str) -> str:
    try:
        from src.domains.mgmt.public import create_provider_from_repo_key
        from src.kernel.token_resolver import TokenResolver

        provider = create_provider_from_repo_key(repo_key)
        return TokenResolver(provider).get_token(repo_key) or ""
    except Exception as e:
        log.warning(f"webhook secret rotation: resolve token failed ({repo_key}): {e}")
        return ""


def _owner_token(repo_key: str) -> str:
    ctx = _BATCH_CONTEXT.get()
    if ctx and repo_key in (ctx.get("owner_tokens") or {}):
        return ctx["owner_tokens"][repo_key]
    provider_prefix = str(repo_key).split(":", 1)[0].strip().lower()
    if not provider_prefix:
        return ""
    try:
        from src.domains.mgmt.user.db import get_credentials
        from src.kernel.session_manager import db, db_lock

        with db_lock:
            c = db.cursor()
            cur = c.execute(
                "SELECT user_id FROM user_repos WHERE repo_key=?", (repo_key,))
        users = [r[0] for r in cur.fetchall()]
        for uid in users:
            try:
                creds = get_credentials(str(uid))
            except Exception as e:
                log.warning(f"webhook secret rotation: owner credential read failed "
                            f"({repo_key} user={uid}): {type(e).__name__}: {e}")
                continue
            for cred in creds:
                cred_provider = str(cred.get("provider") or "").lower()
                if not cred_provider.startswith(provider_prefix):
                    continue
                cfg = cred.get("config") or {}
                tok = cfg.get("token") or cfg.get("access_token") or ""
                if tok:
                    return tok
    except Exception as e:
        log.warning(f"webhook secret rotation: owner token lookup failed ({repo_key}): {e}")
    return ""


def _upstream_hook_password(provider_name: str, token: str, owner: str, repo: str,
                            hook_id: int, api_base: str = "") -> "str | None":
    """GET hooks 读回某条 hook 的 password。

    GitCode/Gitee v5 会明文回显 password（这也是本单的成因），可用于判定"上游到底
    是不是库内那个值"。GitHub 不回显 secret → 返回 None 表示不可判定。
    """
    # Issue #5993 能力位：v5 家族（gitcode/gitee）hooks 明文回显 password（本单
    # 成因），可判定上游值；GitHub 不回显 secret → None 表示不可判定。读平台卡
    # 能力位，不写 provider 白名单。
    from src.domains.runtime.public import get_platform_card
    _pc = get_platform_card(provider_name)
    if not (getattr(_pc, "webhook_password_echo", False) if _pc is not None else False):
        return None
    from src.domains.mgmt.user import repo_manager as rm

    base = (api_base or rm.API_BASE).rstrip("/")
    url = f"{base}/repos/{owner}/{repo}/hooks"
    started = time.monotonic()
    pw = rm.get_webhook_password(token, owner, repo, int(hook_id), api_base=base)
    if pw is None:
        _log_upstream("GET", url, "unavailable", started, ok=False)
        return None
    _log_upstream("GET", url, 200, started)
    return pw


def _upstream_hook_password_any(provider_name: str, tokens: list, owner: str, repo: str,
                                hook_id: int, api_base: str = "") -> "str | None":
    for tok in tokens:
        pw = _upstream_hook_password(provider_name, tok, owner, repo, hook_id, api_base)
        if pw is not None:
            return pw
    return None


def _remove_hook(token: str, owner: str, repo: str, hook_id: int, api_base: str = "") -> bool:
    from src.domains.mgmt.user import repo_manager as rm

    base = (api_base or rm.API_BASE).rstrip("/")
    url = f"{base}/repos/{owner}/{repo}/hooks/{int(hook_id)}"
    started = time.monotonic()
    try:
        rm.remove_webhook(token, owner, repo, int(hook_id), api_base=base)
        _log_upstream("DELETE", url, 204, started)
        return True
    except Exception as e:
        if getattr(e, "status_code", None) == 404:
            _log_upstream("DELETE", url, 404, started)
            return False
        _log_upstream("DELETE", url, getattr(e, "status_code", None) or type(e).__name__,
                      started, ok=False)
        raise


def _remove_hook_any(tokens: list[str], owner: str, repo: str, hook_id: int,
                     api_base: str = "") -> bool:
    last_error: Exception | None = None
    for tok in tokens:
        try:
            return _remove_hook(tok, owner, repo, hook_id, api_base)
        except Exception as e:
            last_error = e
            continue
    if last_error is not None:
        raise last_error
    return False


def _stored_token_values(repo_key: str) -> list[str]:
    values: list[str] = []
    try:
        from src.domains.mgmt.user.db import (
            get_global_bot_token_for, get_platform_webhook_token,
            get_repo_bot_token_no_global,
        )
        provider = str(repo_key).split(":", 1)[0]
        for getter in (lambda: get_platform_webhook_token(repo_key),
                       lambda: get_repo_bot_token_no_global(repo_key),
                       lambda: get_global_bot_token_for(provider)):
            try:
                tok = getter() or ""
            except Exception as e:
                log.warning(f"webhook secret rotation: read stored token failed "
                            f"({repo_key}): {type(e).__name__}: {e}")
                continue
            if tok and tok not in values:
                values.append(tok)
    except Exception as e:
        log.warning(f"webhook secret rotation: stored token lookup failed "
                    f"({repo_key}): {type(e).__name__}: {e}")
    return values


def _token_candidates(repo_key: str) -> list[str]:
    ctx = _BATCH_CONTEXT.get()
    if ctx and repo_key in (ctx.get("tokens") or {}):
        return list(ctx["tokens"][repo_key])
    out: list[str] = []
    for tok in (_repo_token(repo_key), _owner_token(repo_key),
                *_stored_token_values(repo_key)):
        if tok and tok not in out:
            out.append(tok)
    return out


def _row(repo_key: str) -> dict:
    ctx = _BATCH_CONTEXT.get()
    if ctx and repo_key in (ctx.get("rows") or {}) and ctx["rows"][repo_key]:
        return dict(ctx["rows"][repo_key])
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("SELECT repo_key, webhook_id, webhook_secret, COALESCE(webhook_url,'') "
                  "FROM managed_repos WHERE repo_key=?", (repo_key,))
        r = c.fetchone()
        db.commit()
    if not r:
        return {}
    return {"repo_key": r[0], "webhook_id": r[1] or 0, "webhook_secret": r[2] or "",
            "webhook_url": r[3] or ""}


def _chunked(seq: list, size: int = 200):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def _provider_token_columns(provider_name: str) -> tuple[str, str]:
    import re as _re

    try:
        from src.domains.mgmt.vcs import create_provider

        provider = create_provider(provider_name)
        wh = str(provider.webhook_token_field() or "")
        bot = str(provider.token_storage_field() or "")
        safe = lambda n: n if _re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", n) else ""
        return safe(wh), safe(bot)
    except (KeyError, ValueError, LookupError, RuntimeError) as e:
        log.warning(f"webhook secret rotation: provider card unavailable "
                    f"({provider_name}): {type(e).__name__}: {e}")
        return "", ""


def _prefetch_context(keys: list[str], *, rows: list | None = None,
                      provider_name: str = "") -> dict:
    if not keys:
        return {"rows": {}, "owner_tokens": {}, "tokens": {}}
    ctx = {"rows": {}, "owner_tokens": {}, "tokens": {}}
    key_set = set(keys)
    stored_tokens: dict[str, list[str]] = {k: [] for k in keys}

    for r in rows or []:
        if len(r) >= 4 and r[0] in key_set:
            ctx["rows"][r[0]] = {
                "repo_key": r[0], "webhook_id": r[1] or 0,
                "webhook_secret": r[2] or "", "webhook_url": r[3] or "",
            }
        if len(r) >= 6 and r[0] in key_set:
            try:
                from src.domains.mgmt.user.db import _decrypt_repo_secret
                for raw in (r[4], r[5]):
                    tok = _decrypt_repo_secret(raw or "") if raw else ""
                    if tok and tok not in stored_tokens.setdefault(r[0], []):
                        stored_tokens[r[0]].append(tok)
            except Exception as e:
                log.warning(f"webhook secret rotation: decrypt stored token failed "
                            f"({r[0]}): {type(e).__name__}: {e}")

    try:
        from src.domains.mgmt.user.db import get_global_bot_token_for
        if provider_name:
            gt = get_global_bot_token_for(provider_name) or ""
            if gt:
                for k in keys:
                    stored_tokens.setdefault(k, []).append(gt)
    except Exception as e:
        log.warning(f"webhook secret rotation: prefetch global token failed: {type(e).__name__}: {e}")

    repo_users: dict[str, list] = {}
    try:
        from src.kernel.session_manager import db, db_lock

        for part in _chunked(keys):
            placeholders = ",".join("?" for _ in part)
            with db_lock:
                c = db.cursor()
                cur = c.execute(
                    f"SELECT repo_key, user_id FROM user_repos "
                    f"WHERE repo_key IN ({placeholders})", tuple(part))
                db.commit()
            for r in cur.fetchall() or []:
                repo_users.setdefault(r[0], []).append(r[1])
    except Exception as e:
        log.warning(f"webhook secret rotation: prefetch owners failed: {type(e).__name__}: {e}")
        repo_users = {}

    try:
        from src.domains.mgmt.user.db import get_credentials

        cred_by_user: dict = {}
        for uid in {u for users in repo_users.values() for u in users}:
            try:
                cred_by_user[uid] = get_credentials(str(uid))
            except Exception as e:
                log.warning(f"webhook secret rotation: prefetch credential failed "
                            f"(user={uid}): {type(e).__name__}: {e}")
        for rk, users in repo_users.items():
            prefix = str(rk).split(":", 1)[0].strip().lower()
            for uid in users:
                tok = ""
                for cred in cred_by_user.get(uid, []) or []:
                    provider = str(cred.get("provider") or "").lower()
                    if not provider.startswith(prefix):
                        continue
                    cfg = cred.get("config") or {}
                    tok = cfg.get("token") or cfg.get("access_token") or ""
                    if tok:
                        break
                if tok:
                    ctx["owner_tokens"][rk] = tok
                    break
    except Exception as e:
        log.warning(f"webhook secret rotation: prefetch credentials failed: {type(e).__name__}: {e}")

    try:
        from src.domains.insight.public import repo_credential_values_map
        from src.domains.mgmt.user.db import _decrypt_repo_secret
        for part in _chunked(keys, 500):
            for rk, raw in (repo_credential_values_map(part, "bot") or {}).items():
                if rk not in key_set or not raw:
                    continue
                try:
                    tok = _decrypt_repo_secret(raw)
                except Exception as e:
                    log.warning(f"webhook secret rotation: prefetch rc decrypt failed "
                                f"({rk}): {type(e).__name__}: {e}")
                    continue
                if tok and tok not in stored_tokens.setdefault(rk, []):
                    stored_tokens[rk].append(tok)
    except Exception as e:
        log.warning(f"webhook secret rotation: prefetch repo credentials failed: "
                    f"{type(e).__name__}: {e}")

    for k in keys:
        toks: list[str] = []
        for tok in (ctx["owner_tokens"].get(k, ""), *stored_tokens.get(k, [])):
            if tok and tok not in toks:
                toks.append(tok)
        ctx["tokens"][k] = toks
    return ctx


class _RotationTransaction:

    def __init__(self, *, repo_key: str, provider_name: str, provider, owner: str, repo: str,
                 url: str, api_base: str, row: dict, tokens: list[str], existing: str,
                 out: dict, audit_webhook_write):
        from src.domains.mgmt.user.repo_manager import new_webhook_secret

        self.repo_key = repo_key
        self.provider_name = provider_name
        self.provider = provider
        self.owner = owner
        self.repo = repo
        self.url = url
        self.api_base = api_base
        self.row = row
        self.tokens = tokens
        self.existing = existing
        self.out = out
        self.audit = audit_webhook_write
        self.old_id = int(row["webhook_id"] or 0)
        self.old_raw_secret = row["webhook_secret"] or ""
        self.secret = new_webhook_secret()
        self.new_id = 0
        self.used_token = ""
        self.deleted_old = False
        self._upstream_read = False
        self._upstream_pw: "str | None" = None
        self.old_upstream_pw: "str | None" = None

    def read_upstream(self) -> "str | None":
        if not self._upstream_read:
            self._upstream_pw = (
                _upstream_hook_password_any(self.provider_name, self.tokens, self.owner,
                                            self.repo, self.old_id, self.api_base)
                if self.old_id else "")
            self._upstream_read = True
        return self._upstream_pw

    def delete_old_hook(self) -> None:
        if not self.old_id:
            return
        try:
            self.deleted_old = _remove_hook_any(self.tokens, self.owner, self.repo,
                                                self.old_id, self.api_base)
        except Exception as e:
            self.out["action"] = "api_error"
            self.out["error"] = f"remove old hook failed: {type(e).__name__}: {str(e)[:120]}"
            self.audit("webhook.rebuild", {"repo_key": self.repo_key, "action": "error",
                                          "reason": "secret_rotation",
                                          "hook_id": self.old_id})
            raise

    def _hook_url(self) -> str:
        base = (self.api_base or "").rstrip("/")
        return f"{base}/repos/{self.owner}/{self.repo}/hooks"

    def create_new_hook(self) -> bool:
        for tok in self.tokens:
            started = time.monotonic()
            try:
                new_id = self.provider.setup_webhook(
                    tok, self.owner, self.repo, self.url, webhook_secret=self.secret)
            except Exception as e:
                _log_upstream("POST", self._hook_url(),
                              getattr(e, "status_code", None) or type(e).__name__,
                              started, ok=False)
                self.out["error"] = f"create failed: {type(e).__name__}: {str(e)[:120]}"
                continue
            if new_id:
                _log_upstream("POST", self._hook_url(), 201, started)
                self.used_token, self.new_id = tok, int(new_id)
                self.out["hook_id"] = self.new_id
                return True
            _log_upstream("POST", self._hook_url(), "empty", started, ok=False)
        return False

    def persist_secret(self) -> bool:
        from src.domains.mgmt.user.db import set_managed_repo_webhook_secret

        return bool(set_managed_repo_webhook_secret(
            self.repo_key, self.secret, actor_user_id="rotation"))

    def persist_hook_id(self) -> bool:
        try:
            from src.kernel.session_manager import db, db_lock

            with db_lock:
                c = db.cursor()
                c.execute("UPDATE managed_repos SET webhook_id=? WHERE repo_key=?",
                          (str(self.new_id), self.repo_key))
                db.commit()
            return True
        except Exception as e:
            self.out["error"] = f"persist hook id failed: {type(e).__name__}: {str(e)[:120]}"
            return False

    def persist_rc(self) -> None:
        from src.domains.mgmt.user.db import _upsert_repo_credential

        try:
            _upsert_repo_credential(None, self.repo_key, "webhook", self.secret)
        except Exception as e:
            log.warning(f"webhook secret rotation: persist rc webhook failed ({self.repo_key}): "
                        f"{type(e).__name__}: {e}")

    def verify_readback(self) -> None:
        tok = self.used_token or (self.tokens[0] if self.tokens else "")
        readback = _upstream_hook_password_any(
            self.provider_name, [tok] if tok else [], self.owner, self.repo,
            self.new_id, self.api_base)
        self.out["verified"] = (readback == self.secret)
        if readback is None:
            self.out["unverifiable"] = True
        elif readback != self.secret:
            log.warning(f"webhook secret rotation: readback mismatch for {self.repo_key} "
                        f"hook={self.new_id}")

    def delete_new_hook(self) -> None:
        if not self.new_id:
            return
        try:
            _remove_hook(self.used_token, self.owner, self.repo, self.new_id, self.api_base)
        except Exception as e:
            log.warning(f"webhook secret rotation: rollback remove failed "
                        f"({self.repo_key} hook={self.new_id}): {type(e).__name__}: {e}")

    def rollback_db(self) -> None:
        try:
            from src.kernel.session_manager import db, db_lock

            with db_lock:
                c = db.cursor()
                c.execute(
                    "UPDATE managed_repos SET webhook_secret=?, webhook_id=? WHERE repo_key=?",
                    (self.old_raw_secret, str(self.old_id), self.repo_key))
                db.commit()
        except Exception as e:
            log.warning(f"webhook secret rotation: rollback db failed ({self.repo_key}): "
                        f"{type(e).__name__}: {e}")

    def restore_old_hook(self) -> None:
        if not self.deleted_old:
            return
        pw_candidates: list[str] = []
        for pw in (self.old_upstream_pw, self.existing, *self.tokens):
            if pw and pw not in pw_candidates:
                pw_candidates.append(pw)
        for tok in self.tokens:
            for pw in pw_candidates:
                started = time.monotonic()
                try:
                    restored = self.provider.setup_webhook(
                        tok, self.owner, self.repo, self.url, webhook_secret=pw)
                except Exception as e:
                    _log_upstream("POST", self._hook_url(),
                                  getattr(e, "status_code", None) or type(e).__name__,
                                  started, ok=False)
                    log.warning(f"webhook secret rotation: restore old hook failed "
                                f"({self.repo_key}): {type(e).__name__}: {e}")
                    continue
                if restored:
                    _log_upstream("POST", self._hook_url(), 201, started)
                    log.warning(f"webhook secret rotation: restored old hook for {self.repo_key} "
                                f"as {restored} (old {self.old_id})")
                    try:
                        from src.kernel.session_manager import db, db_lock

                        with db_lock:
                            c = db.cursor()
                            c.execute("UPDATE managed_repos SET webhook_id=? WHERE repo_key=?",
                                      (str(restored), self.repo_key))
                            db.commit()
                    except Exception as e:
                        log.warning(f"webhook secret rotation: restore old hook id failed "
                                    f"({self.repo_key}): {type(e).__name__}: {e}")
                    return
        log.warning(f"webhook secret rotation: could not restore old hook for {self.repo_key}")

    def rollback(self, error_message: str) -> dict:
        self.delete_new_hook()
        self.rollback_db()
        self.restore_old_hook()
        self.out["action"] = "api_error"
        self.out["error"] = error_message
        self.audit("webhook.rebuild", {"repo_key": self.repo_key, "action": "error",
                                       "reason": "secret_rotation", "hook_id": self.new_id})
        return self.out

    def execute(self) -> dict:
        if self.old_id:
            try:
                self.delete_old_hook()
            except Exception:
                return self.out
        if not self.create_new_hook():
            self.restore_old_hook()
            self.out["action"] = "api_error"
            self.out["error"] = self.out["error"] or "no token could create hook"
            self.audit("webhook.rebuild", {"repo_key": self.repo_key, "action": "error",
                                           "reason": "secret_rotation", "hook_id": 0})
            return self.out
        if not self.persist_secret():
            return self.rollback("persist secret failed (readback mismatch)")
        if not self.persist_hook_id():
            return self.rollback(self.out["error"] or "persist hook id failed")
        self.persist_rc()
        self.out["action"] = "rotated"
        self.out["error"] = ""
        self.verify_readback()
        self.audit("webhook.rebuild", {"repo_key": self.repo_key, "action": "rotated",
                                       "reason": "secret_rotation", "hook_id": self.new_id})
        log.info(f"webhook secret rotation: {self.repo_key} "
                 f"hook {self.old_id} -> {self.new_id}")
        return self.out


def prepare_rotation(repo_key: str, *, dry_run: bool = True, force: bool = False) -> dict:
    from src.domains.mgmt.user.repo_manager import (
        audit_webhook_write, get_hosting_provider_config,
    )
    from src.domains.mgmt.user.db import get_webhook_url, _rebuild_webhook_url_for_provider
    from src.domains.mgmt.vcs import create_provider_from_repo_key
    from src.domains.mgmt.public import repo_secret_decrypt
    from src.kernel.repo_key import split_owner_repo

    out = {"repo_key": repo_key, "action": "", "hook_id": 0, "verified": False, "error": ""}
    provider_name = str(repo_key).split(":", 1)[0]
    # Issue #5993 能力位（原 provider 白名单收敛）：轮换重建只面向 v5 hooks
    # 回显 password 的平台（gitee_v5 家族=gitcode/gitee），读平台卡能力位，
    # 不写 provider 二元分支；未知/未配卡平台同样按不支持处理。
    from src.domains.runtime.public import get_platform_card
    _pc = get_platform_card(provider_name)
    if not (getattr(_pc, "webhook_secret_rotation", False) if _pc is not None else False):
        out["action"] = "unsupported_platform"
        return out
    row = _row(repo_key)
    if not row or not row["webhook_id"]:
        out["action"] = "no_hook"
        return out
    tokens = _token_candidates(repo_key)
    if not tokens:
        out["action"] = "no_token"
        out["error"] = "no usable token (bot token expired and no owner credential)"
        return out
    provider = create_provider_from_repo_key(repo_key)
    get_hosting_provider_config(provider_name)
    owner, repo = split_owner_repo(repo_key)
    api_base = (getattr(getattr(provider, "_card", None), "api_base", "") or "").rstrip("/")
    url = row["webhook_url"] or _rebuild_webhook_url_for_provider(
        get_webhook_url(), provider_name)
    if not url:
        out["action"] = "api_error"
        out["error"] = "webhook_url not configured"
        return out
    existing = repo_secret_decrypt(row["webhook_secret"]) if row["webhook_secret"] else ""
    tx = _RotationTransaction(
        repo_key=repo_key, provider_name=provider_name, provider=provider,
        owner=owner, repo=repo, url=url, api_base=api_base, row=row,
        tokens=tokens, existing=existing, out=out, audit_webhook_write=audit_webhook_write)

    if existing and existing not in tokens and not force:
        current = tx.read_upstream()
        if current == existing:
            out["action"] = "skip_ok"
            out["verified"] = True
            return out
        if current is None:
            out["unverifiable"] = True
        out["error"] = "upstream mismatch" if current not in (None, "") else "upstream missing"

    out["action"] = "plan"
    if dry_run:
        out["hook_id"] = tx.old_id
        return out
    tx.old_upstream_pw = tx.read_upstream()
    return tx.execute()


def rotate_repo_webhook_secret(repo_key: str, *, dry_run: bool = True,
                               force: bool = False) -> dict:
    return prepare_rotation(repo_key, dry_run=dry_run, force=force)


REPO_DELAY_DEFAULT_SEC = 0.2
REPO_DELAY_MAX_SEC = 5.0


def _repo_delay_seconds(repo_delay: float | None = None) -> float:
    if repo_delay is not None:
        try:
            return max(0.0, min(float(repo_delay), REPO_DELAY_MAX_SEC))
        except (TypeError, ValueError):
            return 0.0
    raw = str(os.environ.get("WEBHOOK_ROTATION_REPO_DELAY", str(REPO_DELAY_DEFAULT_SEC)) or "").strip()
    try:
        return max(0.0, min(float(raw), REPO_DELAY_MAX_SEC))
    except (TypeError, ValueError):
        return REPO_DELAY_DEFAULT_SEC


def rotate_all_repo_webhook_secrets(*, dry_run: bool = True, provider: str = "gitcode",
                                    limit: int = 0, force: bool = False,
                                    last_key: str = "", on_progress=None,
                                    max_consecutive_errors: int = 0,
                                    repo_delay: float | None = None) -> dict:
    from src.kernel.session_manager import db, db_lock

    wh_col, bot_col = _provider_token_columns(provider)
    if wh_col and bot_col:
        _cols = f", {wh_col}, {bot_col}"
    else:
        _cols = ""
    _raw_lim = int(limit or 0)
    _lim = MAX_ROTATION_BATCH if _raw_lim <= 0 else min(_raw_lim, MAX_ROTATION_BATCH)
    _last_key = str(last_key or "")[:256]
    _where = " FROM managed_repos WHERE repo_key LIKE ? AND COALESCE(webhook_id,0)>0"
    if _last_key:
        _where += " AND repo_key > ?"
        _params = (f"{provider}:%", _last_key)
    else:
        _params = (f"{provider}:%",)
    with db_lock:
        c = db.cursor()
        _sql = ("SELECT repo_key, webhook_id, webhook_secret, COALESCE(webhook_url,'')"
                + _cols + _where + " ORDER BY repo_key LIMIT ?")
        cur = c.execute(_sql, _params + (_lim,))
    rows = cur.fetchall()
    with db_lock:
        c = db.cursor()
        if len(rows) >= _lim:
            _total_row = c.execute("SELECT COUNT(*)" + _where, _params).fetchone()
            total = int((_total_row or (0,))[0] or len(rows))
        else:
            total = len(rows)
        db.commit()
    keys = [r[0] for r in rows]

    prefetch = _prefetch_context(keys, rows=rows, provider_name=provider)
    stats = {"dry_run": bool(dry_run), "provider": provider, "limit": _lim,
             "cursor": _last_key, "next_cursor": "",
             "scanned": 0, "rotated": 0, "skip_ok": 0, "no_token": 0,
             "api_error": 0, "no_hook": 0, "unverifiable": 0,
             "breaker": False, "remaining": 0, "errors": []}
    _max_errors = max(0, int(max_consecutive_errors or 0))
    _consecutive_errors = 0
    _fail_run_start_key = ""
    _breaker_cursor = ""
    _sleep_between = _repo_delay_seconds(repo_delay)
    ctx_token = _BATCH_CONTEXT.set(prefetch)
    try:
        for _idx, k in enumerate(keys):
            stats["scanned"] += 1
            try:
                r = rotate_repo_webhook_secret(k, dry_run=dry_run, force=force)
            except Exception as e:
                log.warning(f"webhook secret rotation: {k} failed: {type(e).__name__}: {e}")
                r = {"repo_key": k, "action": "api_error", "hook_id": 0, "verified": False,
                     "error": f"{type(e).__name__}: {str(e)[:200]}"}
            stats[r["action"]] = stats.get(r["action"], 0) + 1
            if r.get("unverifiable"):
                stats["unverifiable"] += 1
            if r["action"] == "api_error":
                stats["errors"].append({"repo_key": k, "error": r["error"]})
                if _consecutive_errors == 0:
                    _fail_run_start_key = k
                _consecutive_errors += 1
            else:
                _consecutive_errors = 0
                _fail_run_start_key = ""
            if callable(on_progress):
                try:
                    progress_ok = on_progress()
                except RotationLockLost:
                    raise
                except Exception as e:
                    raise RotationLockLost(
                        f"progress callback failed: {type(e).__name__}: {e}") from e
                if progress_ok is False:
                    raise RotationLockLost("distributed lock lost during rotation")
            if _max_errors > 0 and _consecutive_errors >= _max_errors:
                stats["breaker"] = True
                stats["breaker_reason"] = f"consecutive_api_errors>={_max_errors}"
                try:
                    _fail_idx = keys.index(_fail_run_start_key)
                except ValueError:
                    _fail_idx = _idx
                _breaker_cursor = keys[_fail_idx - 1] if _fail_idx > 0 else _last_key
                log.warning(f"webhook secret rotation: breaker tripped for {provider} after "
                            f"{_consecutive_errors} consecutive api_error at {k}; "
                            f"next_cursor={_breaker_cursor!r}")
                break
            if _sleep_between > 0 and _idx < len(keys) - 1:
                time.sleep(_sleep_between)
    finally:
        _BATCH_CONTEXT.reset(ctx_token)
    stats["remaining"] = max(0, total - stats["scanned"])
    if stats["breaker"]:
        stats["next_cursor"] = _breaker_cursor
    elif keys and len(rows) >= _lim and total > stats["scanned"]:
        stats["next_cursor"] = keys[-1]
    log.info(f"webhook secret rotation batch: {stats['scanned']} scanned, "
             f"rotated={stats['rotated']} skip={stats['skip_ok']} "
             f"no_token={stats['no_token']} api_error={stats['api_error']} dry_run={dry_run}")
    return stats


class RotationLockLost(RuntimeError):
    pass


def _rotation_cursor_meta_key(provider: str, dry_run: bool) -> str:
    mode = "dry" if dry_run else "apply"
    return f"webhook_rotation_cursor:{(provider or '')[:64]}:{mode}"


def _load_rotation_cursor(provider: str, dry_run: bool) -> str:
    try:
        from src.domains.mgmt.user.db import get_meta_value
        return str(get_meta_value(_rotation_cursor_meta_key(provider, dry_run)) or "")[:256]
    except Exception as e:
        log.warning(f"webhook secret rotation: load cursor failed ({provider}): {e}")
        return ""


def _persist_rotation_cursor(provider: str, dry_run: bool, next_cursor: str) -> None:
    try:
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value(_rotation_cursor_meta_key(provider, dry_run), str(next_cursor or "")[:256])
    except Exception as e:
        log.warning(f"webhook secret rotation: persist cursor failed ({provider}): {e}")



AUTO_ROTATION_PROVIDERS = ("gitcode", "gitee")
AUTO_ROTATION_BATCH_DEFAULT = 20
AUTO_ROTATION_MAX_CONSECUTIVE_ERRORS_DEFAULT = 3


def _rotation_complete_meta_key(provider: str, dry_run: bool) -> str:
    return f"webhook_rotation_complete:{(provider or '')[:64]}:{'dry' if dry_run else 'apply'}"


def _rotation_cooldown_meta_key(provider: str, dry_run: bool) -> str:
    return f"webhook_rotation_cooldown_until:{(provider or '')[:64]}:{'dry' if dry_run else 'apply'}"


def _is_rotation_complete(provider: str, dry_run: bool) -> bool:
    if str(os.environ.get("WEBHOOK_ROTATION_RECHECK", "") or "").strip().lower() in (
            "1", "true", "yes", "on"):
        return False
    try:
        from src.domains.mgmt.user.db import get_meta_value
        return str(get_meta_value(_rotation_complete_meta_key(provider, dry_run)) or "") == "1"
    except Exception as e:
        log.warning(f"webhook secret rotation: read complete marker failed ({provider}): {e}")
        return False


def _mark_rotation_complete(provider: str, dry_run: bool, done: bool) -> None:
    try:
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value(_rotation_complete_meta_key(provider, dry_run), "1" if done else "")
    except Exception as e:
        log.warning(f"webhook secret rotation: persist complete marker failed ({provider}): {e}")


def _breaker_cooldown_seconds() -> float:
    raw = str(os.environ.get("WEBHOOK_ROTATION_BREAKER_COOLDOWN", "3600") or "").strip()
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 3600.0


def _rotation_cooldown_remaining(provider: str, dry_run: bool) -> float:
    try:
        from src.domains.mgmt.user.db import get_meta_value
        raw = str(get_meta_value(_rotation_cooldown_meta_key(provider, dry_run)) or "")
    except Exception as e:
        log.warning(f"webhook secret rotation: read cooldown failed ({provider}): {e}; "
                    f"treating as cooling down")
        return _breaker_cooldown_seconds()
    if not raw:
        return 0.0
    try:
        until = float(raw)
    except (TypeError, ValueError) as e:
        log.warning(f"webhook secret rotation: invalid cooldown marker ({provider}): {e}")
        return 0.0
    return max(0.0, until - time.time())


def _set_rotation_cooldown(provider: str, dry_run: bool, seconds: float) -> None:
    try:
        from src.domains.mgmt.user.db import set_meta_value
        until = time.time() + max(0.0, seconds)
        set_meta_value(_rotation_cooldown_meta_key(provider, dry_run),
                       str(int(until)) if seconds > 0 else "")
    except Exception as e:
        log.warning(f"webhook secret rotation: persist cooldown failed ({provider}): {e}")


def _auto_enabled() -> bool:
    raw = str(os.environ.get("WEBHOOK_ROTATION_AUTO_ENABLED", "1") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _auto_batch_limit() -> int:
    raw = str(os.environ.get("WEBHOOK_ROTATION_BATCH", "") or "").strip()
    if not raw:
        return AUTO_ROTATION_BATCH_DEFAULT
    try:
        n = int(raw)
    except (TypeError, ValueError):
        log.warning(f"WEBHOOK_ROTATION_BATCH invalid {raw!r}; using default "
                    f"{AUTO_ROTATION_BATCH_DEFAULT}")
        return AUTO_ROTATION_BATCH_DEFAULT
    if n <= 0:
        log.warning(f"WEBHOOK_ROTATION_BATCH invalid {n}; using default "
                    f"{AUTO_ROTATION_BATCH_DEFAULT}")
        return AUTO_ROTATION_BATCH_DEFAULT
    return min(n, MAX_ROTATION_BATCH)


def _auto_max_errors() -> int:
    raw = str(os.environ.get("WEBHOOK_ROTATION_MAX_CONSECUTIVE_ERRORS", "") or "").strip()
    if not raw:
        return AUTO_ROTATION_MAX_CONSECUTIVE_ERRORS_DEFAULT
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return AUTO_ROTATION_MAX_CONSECUTIVE_ERRORS_DEFAULT


def _auto_providers() -> tuple[str, ...]:
    raw = str(os.environ.get("WEBHOOK_ROTATION_PROVIDERS", "") or "").strip()
    if not raw:
        return AUTO_ROTATION_PROVIDERS
    out = tuple(p.strip() for p in raw.split(",") if p.strip())
    return out or AUTO_ROTATION_PROVIDERS


def _run_provider_auto_cycle(provider: str, *, limit: int, dry_run: bool,
                             max_errors: int) -> dict:
    if _is_rotation_complete(provider, dry_run):
        return {"skipped": "completed"}
    _cool = _rotation_cooldown_remaining(provider, dry_run)
    if _cool > 0:
        return {"skipped": "breaker_cooldown", "cooldown_remaining": int(_cool)}
    lock_key = _rotation_lock_key(provider)
    holder = f"webhook-rotation-auto:{uuid.uuid4().hex}"
    acquired = False
    try:
        from src.kernel.lock import acquire_lock, renew_lock
        try:
            acquired = bool(acquire_lock(lock_key, ttl=ROTATION_LOCK_TTL, holder=holder))
        except Exception as e:
            log.warning(f"webhook rotation auto: lock check failed ({provider}): "
                        f"{type(e).__name__}: {e}")
            acquired = False
        if not acquired:
            return {"skipped": "locked_elsewhere"}

        def _renew() -> bool:
            ok = bool(renew_lock(lock_key, ttl=ROTATION_LOCK_TTL, holder=holder))
            if not ok:
                raise RotationLockLost("auto rotation lock renew returned false")
            return True

        cursor = _load_rotation_cursor(provider, dry_run)
        result = rotate_all_repo_webhook_secrets(
            dry_run=dry_run, provider=provider, limit=limit,
            last_key=cursor, on_progress=_renew,
            max_consecutive_errors=max_errors,
        )
        _persist_rotation_cursor(provider, dry_run, str(result.get("next_cursor") or ""))
        if result.get("breaker"):
            _set_rotation_cooldown(provider, dry_run, _breaker_cooldown_seconds())
        elif (int(result.get("api_error") or 0) == 0
              and int(result.get("no_token") or 0) == 0
              and int(result.get("remaining") or 0) == 0):
            _mark_rotation_complete(provider, dry_run, True)
            _set_rotation_cooldown(provider, dry_run, 0)
            result["completed"] = True
            log.info(f"webhook rotation auto completed for {provider} "
                     f"(dry_run={dry_run}, unverifiable={result.get('unverifiable', 0)})")
        else:
            _set_rotation_cooldown(provider, dry_run, 0)
        log.info(f"webhook rotation auto cycle {provider}: scanned={result.get('scanned')} "
                 f"rotated={result.get('rotated')} skip_ok={result.get('skip_ok')} "
                 f"api_error={result.get('api_error')} breaker={result.get('breaker')} "
                 f"remaining={result.get('remaining')} next_cursor={result.get('next_cursor')}")
        try:
            from src.domains.mgmt.auth.audit import log_audit
            log_audit("webhook_secret_rotation_auto", detail={
                "phase": "cycle", "provider": provider, "dry_run": dry_run,
                "cursor": cursor, "next_cursor": result.get("next_cursor") or "",
                "scanned": result.get("scanned", 0),
                "rotated": result.get("rotated", 0),
                "skip_ok": result.get("skip_ok", 0),
                "api_error": result.get("api_error", 0),
                "no_token": result.get("no_token", 0),
                "unverifiable": result.get("unverifiable", 0),
                "breaker": bool(result.get("breaker")),
                "remaining": result.get("remaining", 0)})
        except Exception as ae:
            log.warning(f"webhook rotation auto: audit failed ({provider}): {ae}")
        return result
    except RotationLockLost as e:
        log.warning(f"webhook rotation auto: lock lost ({provider}): {e}")
        return {"error": f"lock_lost: {e}"}
    except Exception as e:
        log.warning(f"webhook rotation auto: cycle failed ({provider}): "
                    f"{type(e).__name__}: {e}")
        return {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    finally:
        if acquired:
            try:
                from src.kernel.lock import release_lock as _release
                _release(lock_key, holder=holder)
            except Exception as e:
                log.warning(f"webhook rotation auto: release lock failed ({provider}): {e}")


def run_webhook_rotation_auto_cycle(*, providers=None, limit: int | None = None,
                                    dry_run: bool | None = None,
                                    max_consecutive_errors: int | None = None) -> dict:
    if not _auto_enabled():
        return {"enabled": False, "providers": {}}
    _providers = tuple(providers or _auto_providers())
    _limit = int(limit) if limit is not None else _auto_batch_limit()
    if dry_run is None:
        dry_run = str(os.environ.get("WEBHOOK_ROTATION_DRY_RUN", "1") or "1").strip().lower() in (
            "1", "true", "yes", "on")
    _max_errors = (int(max_consecutive_errors) if max_consecutive_errors is not None
                   else _auto_max_errors())
    summary = {"enabled": True, "providers": {}}
    for provider in _providers:
        if provider not in AUTO_ROTATION_PROVIDERS:
            summary["providers"][provider] = {"skipped": "unsupported_platform"}
            continue
        summary["providers"][provider] = _run_provider_auto_cycle(
            provider, limit=_limit, dry_run=bool(dry_run), max_errors=_max_errors)
    return summary


MAX_ROTATION_BATCH = 200
ROTATION_LOCK_TTL = 7200
AUTO_ROTATION_INTERVAL_SEC = 900
_AUTO_INITIAL_DELAY_SEC = 20
_BG_TASKS: set = set()


def _rotation_lock_key(provider: str) -> str:
    return f"webhook-secret-rotation:{(provider or '')[:64]}"


def _auto_interval() -> float:
    raw = str(os.environ.get("WEBHOOK_ROTATION_INTERVAL", "") or "").strip()
    if not raw:
        return float(AUTO_ROTATION_INTERVAL_SEC)
    try:
        val = float(raw)
        if val >= 60:
            return val
    except (TypeError, ValueError):
        pass
    log.warning(f"WEBHOOK_ROTATION_INTERVAL invalid {raw!r}; using {AUTO_ROTATION_INTERVAL_SEC}s")
    return float(AUTO_ROTATION_INTERVAL_SEC)


async def _webhook_rotation_auto_worker(interval: float = AUTO_ROTATION_INTERVAL_SEC):
    from src.domains.mgmt.user.periodic_worker import run_blocking_cycle, run_periodic_loop

    async def _cycle():
        summary = await run_blocking_cycle(run_webhook_rotation_auto_cycle)
        if summary.get("enabled"):
            log.info(f"webhook rotation scheduler cycle: {summary.get('providers')}")

    await run_periodic_loop("webhook rotation scheduler", interval,
                            _AUTO_INITIAL_DELAY_SEC, _cycle)


def start_webhook_rotation_scheduler(interval: float | None = None):
    from src.domains.mgmt.user.periodic_worker import start_periodic_task
    _interval = float(interval) if interval is not None else _auto_interval()
    t = start_periodic_task(
        "webhook-rotation-auto",
        lambda: _webhook_rotation_auto_worker(_interval),
        _BG_TASKS,
        f"Webhook rotation scheduler (interval={_interval}s)",
    )
    return t


async def stop_webhook_rotation_scheduler():
    from src.domains.mgmt.user.periodic_worker import stop_periodic_tasks
    await stop_periodic_tasks(_BG_TASKS, "Webhook rotation scheduler")
