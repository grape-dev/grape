"""存量 hook password 轮换：把「token 当 password」收敛为每仓随机密钥。

背景（2026-12-19 安全修复）：
- GitCode v5 的 hooks 列表**会把 password 明文回显**给仓库管理员（已用临时仓实测：
  建 hook 时写入探针 password，GET 列表回读同值）；
- 该方言**不支持原地更新**（PUT /hooks/{id} → 405），所以换 password 只能 delete+create；
- 路径 A 历史实现把全局 bot token 直接当 password → 任何仓库管理员读一次 hook 即可
  拿到跨仓写权限（本单已把新建路径改为随机密钥并 fail-closed，但存量 hook 仍是旧值）。

本模块负责**存量收敛**：逐仓删除旧 hook、用随机密钥重建、把密钥落
``managed_repos.webhook_secret``（信封加密）与 rc ``webhook`` 行，并做上游回读确认。
幂等：库内 secret 非空、不等于任何已知访问凭据、且上游回读一致才跳过；``force=True`` 重做。
可恢复：批量逐仓 try/except，失败只记该仓状态，不阻断整批；重复执行会重试失败仓。

依赖：需要一枚对目标仓有 hooks 管理权限的 token。路径 A 取全局 bot token；
bot token 过期/无效时本函数只报 ``no_token``/``api_error``，不改任何数据。

运行方式：由 15min 的 webhook alignment 调度器自动调用
``run_webhook_rotation_auto_cycle()``，按平台游标每轮处理一小批并自动推进；
同时保留管理端异步任务接口作为人工应急处置/分批放量入口。
"""
from __future__ import annotations

import contextvars
import os
import threading
import time
import uuid

from src.kernel.config import log

#: 批处理预取上下文：批量入口在循环前一次查好行/owner 凭据/token 候选，
#: 单仓循环只做上游 HTTP 调用与必要的写库（避免 N 仓 × 多次查库）。
_BATCH_CONTEXT: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "webhook_secret_rotation_batch_ctx", default=None)


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _log_upstream(method: str, url: str, status, started: float, *, ok: bool = True) -> None:
    """逐次记录外部接口调用（方法/脱敏 URL/状态/耗时；绝不输出 token/password）。"""
    elapsed_ms = max(0.0, (time.monotonic() - started) * 1000)
    safe_url = str(url).split("?", 1)[0]
    msg = (f"webhook secret rotation upstream {method} {safe_url} -> {status} "
           f"({elapsed_ms:.0f}ms)")
    if ok:
        log.info(msg)
    else:
        log.warning(msg)


def _repo_token(repo_key: str) -> str:
    """按统一策略链取 token（不触发 refresh 之外的副作用）。"""
    try:
        from src.domains.mgmt.public import create_provider_from_repo_key
        from src.kernel.token_resolver import TokenResolver

        provider = create_provider_from_repo_key(repo_key)
        return TokenResolver(provider).get_token(repo_key) or ""
    except Exception as e:  # noqa: BLE001
        log.warning(f"webhook secret rotation: resolve token failed ({repo_key}): {e}")
        return ""


def _owner_token(repo_key: str) -> str:
    """仓库所属用户对应平台的凭据（bot token 失效时的替代；有 admin 才建得动 hook）。

    按 ``repo_key`` 的平台前缀匹配凭据 provider（gitcode / gitee 等），不再写死只找
    gitcode。取 ``user_repos`` 里第一个持有该平台凭据的用户。找不到返回空串。
    """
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
            users = [r[0] for r in c.execute(
                "SELECT user_id FROM user_repos WHERE repo_key=?", (repo_key,)).fetchall()]
        for uid in users:
            try:
                creds = get_credentials(str(uid))
            except Exception as e:  # noqa: BLE001 - 单用户凭据读失败跳过，留痕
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
    except Exception as e:  # noqa: BLE001
        log.warning(f"webhook secret rotation: owner token lookup failed ({repo_key}): {e}")
    return ""


def _upstream_hook_password(provider_name: str, token: str, owner: str, repo: str,
                            hook_id: int, api_base: str = "") -> "str | None":
    """GET hooks 读回某条 hook 的 password。

    GitCode/Gitee v5 会明文回显 password（这也是本单的成因），可用于判定"上游到底
    是不是库内那个值"。GitHub 不回显 secret → 返回 None 表示不可判定。
    """
    if provider_name not in ("gitcode", "gitee"):
        return None
    url = ""
    started = time.monotonic()
    try:
        from src.domains.mgmt.user import repo_manager as rm

        base = (api_base or rm.API_BASE).rstrip("/")
        url = f"{base}/repos/{owner}/{repo}/hooks"
        hooks = rm._req("GET", url, token)
        _log_upstream("GET", url, 200, started)
        for h in hooks or []:
            if int(h.get("id") or 0) == int(hook_id or 0):
                return str(h.get("password") or "")
        return ""  # hook 已不存在
    except Exception as e:  # noqa: BLE001 - 读不到 = 不可判定，按「需要重建」处理
        _status = getattr(e, "status_code", None) or getattr(e, "code", None) or type(e).__name__
        if url:
            _log_upstream("GET", url, _status, started, ok=False)
        log.warning(f"webhook secret rotation: read upstream hook failed "
                    f"({provider_name}:{owner}/{repo}#{hook_id}): {type(e).__name__}: {e}")
        return None


def _upstream_hook_password_any(provider_name: str, tokens: list, owner: str, repo: str,
                                hook_id: int, api_base: str = "") -> "str | None":
    """尝试所有候选 token 读取上游 password；首个可判定结果即返回。"""
    for tok in tokens:
        pw = _upstream_hook_password(provider_name, tok, owner, repo, hook_id, api_base)
        if pw is not None:
            return pw
    return None


def _remove_hook(token: str, owner: str, repo: str, hook_id: int, api_base: str = "") -> bool:
    """删除 hook；返回 True=真的删了，False=结构化 404（本就不存在）；其它失败上抛。

    ``provider.remove_webhook`` 会把所有异常压成 False，调用方无法区分「已不存在」
    与「删失败」；轮换必须用会抛错的删除原语，否则旧 hook 残留仍会被当作成功。
    """
    from src.domains.mgmt.user import repo_manager as rm

    base = (api_base or rm.API_BASE).rstrip("/")
    url = f"{base}/repos/{owner}/{repo}/hooks/{int(hook_id)}"
    started = time.monotonic()
    try:
        rm.remove_webhook(token, owner, repo, int(hook_id), api_base=base)
        _log_upstream("DELETE", url, 204, started)
        return True
    except Exception as e:  # noqa: BLE001
        if getattr(e, "status_code", None) == 404:
            _log_upstream("DELETE", url, 404, started)
            return False
        _log_upstream("DELETE", url, getattr(e, "status_code", None) or type(e).__name__,
                      started, ok=False)
        raise


def _remove_hook_any(tokens: list[str], owner: str, repo: str, hook_id: int,
                     api_base: str = "") -> bool:
    """按候选 token 依次删 hook；只有全部 token 都抛错才算失败。

    现网 ``tokens[0]`` 可能是全局 bot token，它对目标仓未必有 hooks 权限；若只拿它删除，
    会 403 卡死整个轮换。与读上游 password / 建新 hook 一样按候选集逐个尝试。
    任一 token 得到「删了」或结构化 404 即结束；404 表示 hook 已不存在，幂等成功。
    """
    last_error: Exception | None = None
    for tok in tokens:
        try:
            return _remove_hook(tok, owner, repo, hook_id, api_base)
        except Exception as e:  # noqa: BLE001 - 换下一个候选 token
            last_error = e
            continue
    if last_error is not None:
        raise last_error
    return False


def _stored_token_values(repo_key: str) -> list[str]:
    """库内仍可能等同于历史 hook password 的凭据（解密后）。

    旧 hook 的 password 可能是 bot token（平台列 / 全局）或 webhook 列原值。
    ``_token_candidates`` 把它们并进候选集，避免旧 token 因已不在当前策略链里
    而被误判成「随机密钥」并 skip。
    """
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
            except Exception as e:  # noqa: BLE001 - 单个来源不可读不阻断收敛
                log.warning(f"webhook secret rotation: read stored token failed "
                            f"({repo_key}): {type(e).__name__}: {e}")
                continue
            if tok and tok not in values:
                values.append(tok)
    except Exception as e:  # noqa: BLE001
        log.warning(f"webhook secret rotation: stored token lookup failed "
                    f"({repo_key}): {type(e).__name__}: {e}")
    return values


def _token_candidates(repo_key: str) -> list[str]:
    """候选 token：策略链与库内凭据（去重、去空）；批处理时直接取预取结果。"""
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
    """平台卡派生的 managed_repos 两列（webhook / bot token），非法名返回空串。

    只吞可预期的「平台卡缺失/字段配置错误」并留 warning；其它异常原样上抛，
    避免配置/代码错误被静默降级成候选集缺失后整批退化为 no_token。
    """
    import re as _re

    try:
        from src.domains.mgmt.vcs import create_provider

        provider = create_provider(provider_name)
        wh = str(provider.webhook_token_field() or "")
        bot = str(provider.token_storage_field() or "")
        safe = lambda n: n if _re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", n) else ""  # noqa: E731
        return safe(wh), safe(bot)
    except (KeyError, ValueError, LookupError, RuntimeError) as e:
        log.warning(f"webhook secret rotation: provider card unavailable "
                    f"({provider_name}): {type(e).__name__}: {e}")
        return "", ""


def _prefetch_context(keys: list[str], *, rows: list | None = None,
                      provider_name: str = "") -> dict:
    """批处理预取：行数据、owner 凭据、每仓 token 候选。

    - 行数据复用批量入口的查询结果（不重复查 managed_repos）；
    - user_repos 按 key 集合分片一次查询；凭据按用户去重一次读取；
    - 平台存量 token 候选由批量行集合直接解出，不再逐仓调用三个 getter；
    - 单批 IN 查询分片（200），避免 limit=0 时占位符数量不受限。
    """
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
            except Exception as e:  # noqa: BLE001
                log.warning(f"webhook secret rotation: decrypt stored token failed "
                            f"({r[0]}): {type(e).__name__}: {e}")

    try:
        from src.domains.mgmt.user.db import get_global_bot_token_for
        if provider_name:
            gt = get_global_bot_token_for(provider_name) or ""
            if gt:
                for k in keys:
                    stored_tokens.setdefault(k, []).append(gt)
    except Exception as e:  # noqa: BLE001
        log.warning(f"webhook secret rotation: prefetch global token failed: {type(e).__name__}: {e}")

    repo_users: dict[str, list] = {}
    try:
        from src.kernel.session_manager import db, db_lock

        for part in _chunked(keys):
            placeholders = ",".join("?" for _ in part)
            with db_lock:
                c = db.cursor()
                for r in c.execute(
                        f"SELECT repo_key, user_id FROM user_repos "
                        f"WHERE repo_key IN ({placeholders})", tuple(part)).fetchall() or []:
                    repo_users.setdefault(r[0], []).append(r[1])
                db.commit()
    except Exception as e:  # noqa: BLE001 - 预取失败回退逐仓读取，不影响正确性
        log.warning(f"webhook secret rotation: prefetch owners failed: {type(e).__name__}: {e}")
        repo_users = {}

    try:
        from src.domains.mgmt.user.db import get_credentials

        cred_by_user: dict = {}
        for uid in {u for users in repo_users.values() for u in users}:
            try:
                cred_by_user[uid] = get_credentials(str(uid))
            except Exception as e:  # noqa: BLE001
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
    except Exception as e:  # noqa: BLE001
        log.warning(f"webhook secret rotation: prefetch credentials failed: {type(e).__name__}: {e}")

    # 仓库级 rc bot 行批量解码，补齐 TokenResolver 链首的 rc 候选；
    # 至此全局 token / 平台列 / rc / owner 凭据全部在循环外一次取齐，不再逐仓
    # 调用 _repo_token(k)（避免 N 仓 × TokenResolver 查库）。
    try:
        from src.domains.insight.public import repo_credential_values_map
        from src.domains.mgmt.user.db import _decrypt_repo_secret
        for part in _chunked(keys, 500):
            # 只取 rc bot 作为访问凭据候选；rc webhook 行在轮换后就是随机密钥本身，
            # 混进 tokens 会让 existing in tokens 恒真、幂等跳过失效，每轮重建全部 hook。
            for rk, raw in (repo_credential_values_map(part, "bot") or {}).items():
                if rk not in key_set or not raw:
                    continue
                try:
                    tok = _decrypt_repo_secret(raw)
                except Exception as e:  # noqa: BLE001 - 单行坏密文不影响其余仓
                    log.warning(f"webhook secret rotation: prefetch rc decrypt failed "
                                f"({rk}): {type(e).__name__}: {e}")
                    continue
                if tok and tok not in stored_tokens.setdefault(rk, []):
                    stored_tokens[rk].append(tok)
    except Exception as e:  # noqa: BLE001 - rc 批量读取失败不阻断，存量候选仍可用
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
    """单仓轮换的执行与补偿三段式组件。

    - 计划由 ``prepare_rotation`` 计算（幂等判定 / dry-run）；
    - 本类负责显式动作：读上游、删旧、建新、落库；
    - 任一步失败由 ``rollback`` 按固定顺序补偿：删新 hook → 回滚 DB → 恢复旧 hook。
    """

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
        #: 删旧前显式预读并冻结的上游 password（补偿恢复只消费该快照，
        #: 不依赖删除之后再次读取上游的时序）。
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
        except Exception as e:  # noqa: BLE001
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
            except Exception as e:  # noqa: BLE001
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
        except Exception as e:  # noqa: BLE001
            self.out["error"] = f"persist hook id failed: {type(e).__name__}: {str(e)[:120]}"
            return False

    def persist_rc(self) -> None:
        from src.domains.mgmt.user.db import _upsert_repo_credential

        try:
            _upsert_repo_credential(None, self.repo_key, "webhook", self.secret)
        except Exception as e:  # noqa: BLE001 - 主读源是 managed_repos.webhook_secret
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
        except Exception as e:  # noqa: BLE001 - 回滚失败必须留痕（双 hook 会双投递）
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
        except Exception as e:  # noqa: BLE001
            log.warning(f"webhook secret rotation: rollback db failed ({self.repo_key}): "
                        f"{type(e).__name__}: {e}")

    def restore_old_hook(self) -> None:
        """删除旧 hook 后新增失败时，尽力用旧 password 恢复。"""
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
                except Exception as e:  # noqa: BLE001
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
                    except Exception as e:  # noqa: BLE001
                        log.warning(f"webhook secret rotation: restore old hook id failed "
                                    f"({self.repo_key}): {type(e).__name__}: {e}")
                    return
        log.warning(f"webhook secret rotation: could not restore old hook for {self.repo_key}")

    def rollback(self, error_message: str) -> dict:
        """失败补偿固定顺序：删新 hook → 回滚 DB → 恢复旧 hook。"""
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
    """计划段：读取行/候选 token，做平台与幂等判定，返回计划或终态。"""
    from src.domains.mgmt.user.repo_manager import (
        audit_webhook_write, get_hosting_provider_config,
    )
    from src.domains.mgmt.user.db import get_webhook_url, _rebuild_webhook_url_for_provider
    from src.domains.mgmt.vcs import create_provider_from_repo_key
    from src.domains.mgmt.public import repo_secret_decrypt
    from src.kernel.repo_key import split_owner_repo

    out = {"repo_key": repo_key, "action": "", "hook_id": 0, "verified": False, "error": ""}
    provider_name = str(repo_key).split(":", 1)[0]
    if provider_name not in ("gitcode", "gitee"):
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

    # 幂等判定：库内有随机密钥 **且** 上游 hook 的 password 与它一致才跳过。
    # 只看库会漏掉「库里有值、上游还是旧 token」的错位仓（本单存量的主要形态）。
    if existing and existing not in tokens and not force:
        current = tx.read_upstream()
        if current == existing:
            out["action"] = "skip_ok"
            out["verified"] = True
            return out
        # 上游不一致 → 重建；上游读不到（None）→ 同样重建（本单目的就是收敛存量，
        # 宁可多建一次也不让"读不到"的仓永远不修），但在结果里显式标记不可判定。
        if current is None:
            out["unverifiable"] = True
        out["error"] = "upstream mismatch" if current not in (None, "") else "upstream missing"

    out["action"] = "plan"
    if dry_run:
        out["hook_id"] = tx.old_id
        return out
    # 删旧前显式预读并冻结上游 password：补偿恢复只消费该快照，不依赖懒缓存时序。
    tx.old_upstream_pw = tx.read_upstream()
    return tx.execute()


def rotate_repo_webhook_secret(repo_key: str, *, dry_run: bool = True,
                               force: bool = False) -> dict:
    """单仓轮换。返回 ``{repo_key, action, hook_id, verified, error}``。

    action ∈ {skip_ok, plan, rotated, no_hook, no_token, api_error, unsupported_platform}
    """
    return prepare_rotation(repo_key, dry_run=dry_run, force=force)


def rotate_all_repo_webhook_secrets(*, dry_run: bool = True, provider: str = "gitcode",
                                    limit: int = 0, force: bool = False,
                                    last_key: str = "", on_progress=None,
                                    max_consecutive_errors: int = 0) -> dict:
    """批量轮换（默认 dry-run）。只处理 ``provider`` 前缀、有 hook id 的托管仓。

    ``limit`` 服务端封顶 ``MAX_ROTATION_BATCH`` 条；传 0 表示使用上限，不再无限制扫全库。
    ``last_key`` 为 keyset 游标（上一轮 returned ``next_cursor``）；只扫描
    ``repo_key > last_key`` 的行，避免已确认一致的仓长期占满前 N 个名额。
    ``on_progress`` 每仓完成后回调（用于续期分布式锁）。
    """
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
        rows = c.execute(_sql, _params + (_lim,)).fetchall()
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
    _last_processed = ""
    ctx_token = _BATCH_CONTEXT.set(prefetch)
    try:
        for k in keys:
            stats["scanned"] += 1
            try:
                r = rotate_repo_webhook_secret(k, dry_run=dry_run, force=force)
            except Exception as e:  # noqa: BLE001 - 单仓失败不阻断整批
                log.warning(f"webhook secret rotation: {k} failed: {type(e).__name__}: {e}")
                r = {"repo_key": k, "action": "api_error", "hook_id": 0, "verified": False,
                     "error": f"{type(e).__name__}: {str(e)[:200]}"}
            _last_processed = k
            stats[r["action"]] = stats.get(r["action"], 0) + 1
            if r.get("unverifiable"):
                stats["unverifiable"] += 1
            if r["action"] == "api_error":
                stats["errors"].append({"repo_key": k, "error": r["error"]})
                _consecutive_errors += 1
            else:
                _consecutive_errors = 0
            if callable(on_progress):
                try:
                    progress_ok = on_progress()
                except RotationLockLost:
                    raise
                except Exception as e:  # noqa: BLE001 - 续期异常按锁丢失处理，立即中止
                    raise RotationLockLost(
                        f"progress callback failed: {type(e).__name__}: {e}") from e
                if progress_ok is False:
                    raise RotationLockLost("distributed lock lost during rotation")
            if _max_errors > 0 and _consecutive_errors >= _max_errors:
                stats["breaker"] = True
                stats["breaker_reason"] = f"consecutive_api_errors>={_max_errors}"
                log.warning(f"webhook secret rotation: breaker tripped for {provider} after "
                            f"{_consecutive_errors} consecutive api_error at {k}")
                break
    finally:
        _BATCH_CONTEXT.reset(ctx_token)
    stats["remaining"] = max(0, total - stats["scanned"])
    if stats["breaker"] and _last_processed:
        # 熔断只推进到最后一个已处理仓，不跳过未处理的行
        stats["next_cursor"] = _last_processed
    elif keys and len(rows) >= _lim and total > stats["scanned"]:
        stats["next_cursor"] = keys[-1]
    log.info(f"webhook secret rotation batch: {stats['scanned']} scanned, "
             f"rotated={stats['rotated']} skip={stats['skip_ok']} "
             f"no_token={stats['no_token']} api_error={stats['api_error']} dry_run={dry_run}")
    return stats


# ===== 自动定时任务入口（无人工；由 webhook alignment 15min 调度器驱动）=====

AUTO_ROTATION_PROVIDERS = ("gitcode", "gitee")
AUTO_ROTATION_BATCH_DEFAULT = 20
AUTO_ROTATION_MAX_CONSECUTIVE_ERRORS_DEFAULT = 3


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


def run_webhook_rotation_auto_cycle(*, providers=None, limit: int | None = None,
                                    dry_run: bool | None = None,
                                    max_consecutive_errors: int | None = None) -> dict:
    """自动轮换一轮：按平台读 meta 游标，跑一小批并持久化下一游标。

    供 15min webhook alignment 调度器线程调用；每平台使用分布式锁，与人工异步
    任务互斥。单平台失败/锁冲突只记该平台，不阻断其它平台。默认 apply（真实轮换），
    可用 env ``WEBHOOK_ROTATION_AUTO_ENABLED=0`` 关闭、``WEBHOOK_ROTATION_DRY_RUN=1``
    切演练、``WEBHOOK_ROTATION_BATCH`` 调整每轮仓数、``WEBHOOK_ROTATION_PROVIDERS``
    指定平台。
    """
    if not _auto_enabled():
        return {"enabled": False, "providers": {}}
    _providers = tuple(providers or _auto_providers())
    _limit = int(limit) if limit is not None else _auto_batch_limit()
    if dry_run is None:
        dry_run = str(os.environ.get("WEBHOOK_ROTATION_DRY_RUN", "0") or "0").strip().lower() in (
            "1", "true", "yes", "on")
    _max_errors = (int(max_consecutive_errors) if max_consecutive_errors is not None
                   else _auto_max_errors())
    summary = {"enabled": True, "providers": {}}
    for provider in _providers:
        if provider not in AUTO_ROTATION_PROVIDERS:
            summary["providers"][provider] = {"skipped": "unsupported_platform"}
            continue
        lock_key = _rotation_lock_key(provider)
        holder = f"webhook-rotation-auto:{uuid.uuid4().hex}"
        acquired = False
        try:
            from src.kernel.lock import acquire_lock, release_lock, renew_lock
            try:
                acquired = bool(acquire_lock(lock_key, ttl=ROTATION_LOCK_TTL, holder=holder))
            except Exception as e:  # noqa: BLE001 - 锁不可判定 fail-closed
                log.warning(f"webhook rotation auto: lock check failed ({provider}): "
                            f"{type(e).__name__}: {e}")
                acquired = False
            if not acquired:
                summary["providers"][provider] = {"skipped": "locked_elsewhere"}
                continue

            def _renew() -> bool:
                ok = bool(renew_lock(lock_key, ttl=ROTATION_LOCK_TTL, holder=holder))
                if not ok:
                    raise RotationLockLost("auto rotation lock renew returned false")
                return True

            cursor = _load_rotation_cursor(provider, bool(dry_run))
            result = rotate_all_repo_webhook_secrets(
                dry_run=bool(dry_run), provider=provider, limit=_limit,
                last_key=cursor, on_progress=_renew,
                max_consecutive_errors=_max_errors,
            )
            _persist_rotation_cursor(provider, bool(dry_run),
                                     str(result.get("next_cursor") or ""))
            summary["providers"][provider] = result
            log.info(f"webhook rotation auto cycle {provider}: scanned={result.get('scanned')} "
                     f"rotated={result.get('rotated')} skip_ok={result.get('skip_ok')} "
                     f"api_error={result.get('api_error')} breaker={result.get('breaker')} "
                     f"remaining={result.get('remaining')} next_cursor={result.get('next_cursor')}")
            try:
                from src.domains.mgmt.auth.audit import log_audit
                log_audit("webhook_secret_rotation_auto", detail={
                    "phase": "cycle", "provider": provider, "dry_run": bool(dry_run),
                    "cursor": cursor, "next_cursor": result.get("next_cursor") or "",
                    "scanned": result.get("scanned", 0),
                    "rotated": result.get("rotated", 0),
                    "skip_ok": result.get("skip_ok", 0),
                    "api_error": result.get("api_error", 0),
                    "breaker": bool(result.get("breaker")),
                    "remaining": result.get("remaining", 0)})
            except Exception as ae:  # noqa: BLE001 - 审计失败不阻断轮换
                log.warning(f"webhook rotation auto: audit failed ({provider}): {ae}")
        except RotationLockLost as e:
            log.warning(f"webhook rotation auto: lock lost ({provider}): {e}")
            summary["providers"][provider] = {"error": f"lock_lost: {e}"}
        except Exception as e:  # noqa: BLE001 - 单平台失败不阻断其它平台/后续周期
            log.warning(f"webhook rotation auto: cycle failed ({provider}): "
                        f"{type(e).__name__}: {e}")
            summary["providers"][provider] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
        finally:
            if acquired:
                try:
                    from src.kernel.lock import release_lock as _release
                    _release(lock_key, holder=holder)
                except Exception as e:  # noqa: BLE001
                    log.warning(f"webhook rotation auto: release lock failed ({provider}): {e}")
    return summary


# ===== 异步任务入口（管理台 POST 立即返回 job id，避免同步请求超时/重复点击）=====

_ROTATION_JOBS: dict[str, dict] = {}
_ROTATION_JOBS_LOCK = threading.Lock()
_ROTATION_JOBS_LIMIT = 100
_ROTATION_ACTIVE_JOB = ""
_ROTATION_JOBS_TTL_SECONDS = 7 * 24 * 3600
#: 服务端单次轮换上限：limit=0 不再无限制（预取/上游调用随仓数线性增长）
MAX_ROTATION_BATCH = 200
#: 跨实例分布式锁 TTL（秒）；任务每仓进度回调续期，异常退出由 TTL 兜底回收
ROTATION_LOCK_TTL = 7200


def _rotation_lock_key(provider: str) -> str:
    return f"webhook-secret-rotation:{(provider or '')[:64]}"


class RotationJobConflict(RuntimeError):
    """已有轮换任务在运行（本地单飞或跨实例分布式锁持有中）。"""

    def __init__(self, active_job_id: str, status: str = "running"):
        self.active_job_id = active_job_id
        self.status = status
        super().__init__(f"webhook rotation job already active: {active_job_id} ({status})")


class RotationLockLost(RuntimeError):
    """轮换分布式锁续期失败/丢失，必须中止剩余批次避免与他实例并发改上游。"""


def _job_db():
    from src.kernel.session_manager import db, db_lock
    return db, db_lock


def _ensure_job_table(cur) -> None:
    from src.domains.mgmt.webhook_rotation_jobs_schema import (
        ensure_webhook_rotation_jobs_table,
    )
    ensure_webhook_rotation_jobs_table(cur)


def _job_row_to_dict(row) -> dict:
    """把持久层行映射成 GET 返回的 job 描述。"""
    result = None
    if len(row) > 10 and row[10]:
        try:
            import json as _json
            result = _json.loads(row[10])
        except Exception:  # noqa: BLE001 - 损坏结果按空处理，不影响状态查询
            result = None
    return {
        "job_id": row[0], "status": row[1], "created_at": row[2] or "",
        "started_at": row[3] or "", "finished_at": row[4] or "",
        "dry_run": bool(row[5]), "provider": row[6] or "",
        "limit": int(row[7] or 0), "force": bool(row[8]),
        "operator_id": row[9] or "", "result": result, "error": row[11] or "",
    }


def _db_insert_job(job: dict) -> bool:
    """落库（多 worker 共享 GET/跨重启查询）；失败返回 False 走进程内兜底。"""
    import json as _json
    try:
        db, lock = _job_db()
        with lock:
            c = db.cursor()
            _ensure_job_table(c)
            cutoff = time.strftime(
                "%Y-%m-%d %H:%M:%S",
                time.localtime(time.time() - _ROTATION_JOBS_TTL_SECONDS))
            # 驱逐只针对终态任务，绝不删除 running/queued
            c.execute(
                "DELETE FROM grape_t_webhook_rotation_jobs "
                "WHERE status IN ('completed','failed') AND created_at < ?",
                (cutoff,))
            c.execute(
                "INSERT INTO grape_t_webhook_rotation_jobs "
                "(job_id, status, created_at, started_at, finished_at, dry_run, provider, "
                "batch_limit, force_flag, operator_id, result_json, error) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (job["job_id"], job.get("status") or "queued",
                 job.get("created_at") or "", job.get("started_at") or "",
                 job.get("finished_at") or "", 1 if job.get("dry_run") else 0,
                 job.get("provider") or "", int(job.get("limit") or 0),
                 1 if job.get("force") else 0, str(job.get("operator_id") or ""),
                 _json.dumps(job.get("result"), ensure_ascii=False)
                 if job.get("result") is not None else None,
                 job.get("error") or ""))
            db.commit()
        return True
    except Exception as e:  # noqa: BLE001
        log.warning(f"webhook secret rotation: persist job failed "
                    f"({job.get('job_id')}): {type(e).__name__}: {e}")
        return False


def _db_update_job(job: dict) -> None:
    import json as _json
    try:
        db, lock = _job_db()
        with lock:
            c = db.cursor()
            _ensure_job_table(c)
            c.execute(
                "UPDATE grape_t_webhook_rotation_jobs SET status=?, started_at=?, "
                "finished_at=?, result_json=?, error=? WHERE job_id=?",
                (job.get("status") or "", job.get("started_at") or "",
                 job.get("finished_at") or "",
                 _json.dumps(job.get("result"), ensure_ascii=False)
                 if job.get("result") is not None else None,
                 job.get("error") or "", job["job_id"]))
            db.commit()
    except Exception as e:  # noqa: BLE001
        log.warning(f"webhook secret rotation: update job failed "
                    f"({job.get('job_id')}): {type(e).__name__}: {e}")


def _db_load_job(job_id: str) -> dict | None:
    try:
        db, lock = _job_db()
        with lock:
            c = db.cursor()
            _ensure_job_table(c)
            row = c.execute(
                "SELECT job_id, status, created_at, started_at, finished_at, dry_run, "
                "provider, batch_limit, force_flag, operator_id, result_json, error "
                "FROM grape_t_webhook_rotation_jobs WHERE job_id=?",
                (str(job_id or ""),)).fetchone()
            db.commit()
        return _job_row_to_dict(row) if row else None
    except Exception as e:  # noqa: BLE001
        log.warning(f"webhook secret rotation: load job failed ({job_id}): "
                    f"{type(e).__name__}: {e}")
        return None


def _job_snapshot(job: dict) -> dict:
    out = {k: job.get(k) for k in (
        "job_id", "status", "created_at", "started_at", "finished_at",
        "dry_run", "provider", "limit", "force", "cursor", "result", "error")}
    return out


def _trim_job_memory_locked() -> None:
    """仅淘汰终态任务；running/queued 永不驱逐（调用方需持 _ROTATION_JOBS_LOCK）。"""
    while len(_ROTATION_JOBS) >= _ROTATION_JOBS_LIMIT:
        oldest = next((jid for jid, j in _ROTATION_JOBS.items()
                       if jid != _ROTATION_ACTIVE_JOB
                       and j.get("status") in ("completed", "failed")), "")
        if not oldest:
            break
        _ROTATION_JOBS.pop(oldest, None)


def _rotation_cursor_meta_key(provider: str, dry_run: bool) -> str:
    mode = "dry" if dry_run else "apply"
    return f"webhook_rotation_cursor:{(provider or '')[:64]}:{mode}"


def _load_rotation_cursor(provider: str, dry_run: bool) -> str:
    """读取该平台该模式上一轮留下的游标；失败按从头扫描处理。"""
    try:
        from src.domains.mgmt.user.db import get_meta_value
        return str(get_meta_value(_rotation_cursor_meta_key(provider, dry_run)) or "")[:256]
    except Exception as e:  # noqa: BLE001
        log.warning(f"webhook secret rotation: load cursor failed ({provider}): {e}")
        return ""


def _persist_rotation_cursor(provider: str, dry_run: bool, next_cursor: str) -> None:
    """任务完成后持久化下一轮游标；写失败只告警，不影响本轮结果。"""
    try:
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value(_rotation_cursor_meta_key(provider, dry_run), str(next_cursor or "")[:256])
    except Exception as e:  # noqa: BLE001
        log.warning(f"webhook secret rotation: persist cursor failed ({provider}): {e}")


def submit_rotation_job(*, dry_run: bool = True, provider: str = "gitcode",
                        limit: int = 20, force: bool = False,
                        cursor: str = "",
                        operator_id: "str | int" = 0) -> dict:
    """提交后台轮换任务，立即返回 job 描述（status=queued）。"""
    job_id = uuid.uuid4().hex
    job = {
        "job_id": job_id, "status": "queued", "created_at": _now(),
        "started_at": "", "finished_at": "", "dry_run": bool(dry_run),
        "provider": provider, "limit": int(limit), "force": bool(force),
        "cursor": str(cursor or "")[:256],
        "operator_id": str(operator_id or ""),
        "result": None, "error": "",
    }
    global _ROTATION_ACTIVE_JOB
    with _ROTATION_JOBS_LOCK:
        active = _ROTATION_JOBS.get(_ROTATION_ACTIVE_JOB) if _ROTATION_ACTIVE_JOB else None
        if active is not None:
            raise RotationJobConflict(active["job_id"], str(active.get("status") or "running"))
        _trim_job_memory_locked()
        # 占位与 active job 必须在同一次加锁内完成，避免并发提交读到空槽
        _ROTATION_JOBS[job_id] = job
        _ROTATION_ACTIVE_JOB = job_id

    lock_key = _rotation_lock_key(provider)
    holder = f"webhook-rotation:{job_id}"
    acquired = False
    try:
        from src.kernel.lock import acquire_lock

        try:
            acquired = bool(acquire_lock(lock_key, ttl=ROTATION_LOCK_TTL, holder=holder))
        except Exception as e:  # noqa: BLE001 - 锁不可判定时 fail-closed，拒绝新任务
            log.warning(f"webhook secret rotation: distributed lock check failed: "
                        f"{type(e).__name__}: {e}")
            acquired = False
        if not acquired:
            raise RotationJobConflict("", "locked_elsewhere")
        job["_lock_key"] = lock_key
        job["_lock_holder"] = holder
        _db_insert_job(job)
        t = threading.Thread(target=_run_rotation_job, args=(job_id, operator_id),
                             daemon=True, name=f"webhook-rotation-{job_id[:8]}")
        t.start()
    except Exception:
        with _ROTATION_JOBS_LOCK:
            if _ROTATION_ACTIVE_JOB == job_id:
                _ROTATION_ACTIVE_JOB = ""
            _ROTATION_JOBS.pop(job_id, None)
        if acquired:
            try:
                from src.kernel.lock import release_lock
                release_lock(lock_key, holder=holder)
            except Exception:  # noqa: BLE001
                pass
        raise
    return _job_snapshot(job)


def _run_rotation_job(job_id: str, operator_id: "str | int" = 0) -> None:
    global _ROTATION_ACTIVE_JOB
    with _ROTATION_JOBS_LOCK:
        job = _ROTATION_JOBS.get(job_id)
    if not job:
        job = _db_load_job(job_id)
        if job:
            with _ROTATION_JOBS_LOCK:
                _ROTATION_JOBS[job_id] = job
    if not job:
        # 任务记录已被驱逐/丢失：留日志与失败审计，不静默返回
        log.error(f"webhook secret rotation: job vanished before start ({job_id})")
        try:
            from src.domains.mgmt.auth.audit import log_audit
            log_audit("admin_webhook_secret_rotation", operator_id=operator_id, detail={
                "phase": "failed", "job_id": job_id, "reason": "job_missing"})
        except Exception as e:  # noqa: BLE001
            log.warning(f"webhook secret rotation: audit missing failed ({job_id}): {e}")
        with _ROTATION_JOBS_LOCK:
            if _ROTATION_ACTIVE_JOB == job_id:
                _ROTATION_ACTIVE_JOB = ""
        return
    with _ROTATION_JOBS_LOCK:
        _provider = job.get("provider") or ""
        _dry_run = bool(job.get("dry_run"))
        _cursor = str(job.get("cursor") or "")[:256]
    # CS7-02：游标读库（get_meta_value）不得在 _ROTATION_JOBS_LOCK 内执行
    if not _cursor:
        _cursor = _load_rotation_cursor(_provider, _dry_run)
    with _ROTATION_JOBS_LOCK:
        job["status"] = "running"
        job["started_at"] = _now()
        params = {k: job[k] for k in ("dry_run", "provider", "limit", "force")}
        params["last_key"] = _cursor
        lock_key = job.get("_lock_key") or _rotation_lock_key(job.get("provider") or "")
        lock_holder = job.get("_lock_holder") or f"webhook-rotation:{job_id}"
    _db_update_job(job)

    def _renew():
        if not lock_key or not lock_holder:
            return True
        from src.kernel.lock import renew_lock
        try:
            ok = bool(renew_lock(lock_key, ttl=ROTATION_LOCK_TTL, holder=lock_holder))
        except Exception as e:  # noqa: BLE001 - 锁续期异常按丢失处理，fail-closed
            log.warning(f"webhook secret rotation: lock renew failed ({job_id}): "
                        f"{type(e).__name__}: {e}")
            raise RotationLockLost(f"lock renew failed: {type(e).__name__}: {e}") from e
        if not ok:
            log.warning(f"webhook secret rotation: lock renew returned false ({job_id})")
            raise RotationLockLost("lock renew returned false")
        return True
    try:
        result = rotate_all_repo_webhook_secrets(**params, on_progress=_renew)
        _persist_rotation_cursor(params["provider"], bool(params["dry_run"]),
                                 str(result.get("next_cursor") or ""))
        with _ROTATION_JOBS_LOCK:
            job["result"] = result
            job["status"] = "completed"
            job["finished_at"] = _now()
        _db_update_job(job)
        try:
            from src.domains.mgmt.auth.audit import log_audit

            log_audit("admin_webhook_secret_rotation", operator_id=operator_id, detail={
                "phase": "completed", "job_id": job_id,
                "dry_run": params["dry_run"], "provider": params["provider"],
                "limit": params["limit"], "scanned": result.get("scanned", 0),
                "rotated": result.get("rotated", 0), "skip_ok": result.get("skip_ok", 0),
                "unverifiable": result.get("unverifiable", 0),
                "remaining": result.get("remaining", 0),
                "no_token": result.get("no_token", 0),
                "api_error": result.get("api_error", 0)})
        except Exception as e:  # noqa: BLE001
            log.warning(f"webhook secret rotation: audit failed ({job_id}): {e}")
    except Exception as e:  # noqa: BLE001
        with _ROTATION_JOBS_LOCK:
            job["status"] = "failed"
            job["error"] = f"{type(e).__name__}: {str(e)[:300]}"
            job["finished_at"] = _now()
        _db_update_job(job)
        try:
            from src.domains.mgmt.auth.audit import log_audit
            log_audit("admin_webhook_secret_rotation", operator_id=operator_id, detail={
                "phase": "failed", "job_id": job_id, "reason": job["error"]})
        except Exception as ae:  # noqa: BLE001
            log.warning(f"webhook secret rotation: audit failed ({job_id}): {ae}")
        log.warning(f"webhook secret rotation job failed ({job_id}): {type(e).__name__}: {e}")
    finally:
        if lock_key and lock_holder:
            try:
                from src.kernel.lock import release_lock
                release_lock(lock_key, holder=lock_holder)
            except Exception as e:  # noqa: BLE001
                log.warning(f"webhook secret rotation: release lock failed ({job_id}): {e}")
        with _ROTATION_JOBS_LOCK:
            if _ROTATION_ACTIVE_JOB == job_id:
                _ROTATION_ACTIVE_JOB = ""


def get_rotation_job(job_id: str) -> dict | None:
    jid = str(job_id or "")
    with _ROTATION_JOBS_LOCK:
        job = _ROTATION_JOBS.get(jid)
        if job:
            return _job_snapshot(job)
    persisted = _db_load_job(jid)
    return _job_snapshot(persisted) if persisted else None
