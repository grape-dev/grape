"""内测申请邮箱：本地留痕 + 建号/登录时认领同步（Issue #4481）。

背景：内测申请表单填写的邮箱此前只留在 Admin Console 的申请记录里，与账号安全
（`grape_accounts.email`）不同源——用户拿申请邮箱登录或找回密码时账号并未绑定它，
表现为「账号或密码错误」「收不到验证码」。本模块负责 Grape 侧的那一半闭环：

1. **留痕**（`record_application`）：申请提交并成功转发 Admin Console 后写入
   `grape_t_beta_apply_email`。只有通过验证码验证的邮箱（`email_verified=1`）才允许
   进入自动绑定，未验证/无邮件服务场景不写可同步记录——避免把填错的邮箱写进账号安全。
2. **认领**（`sync_beta_apply_email`）：OAuth 首次建号成功、或已有账号 OAuth 登录成功后，
   按 `(account_type=provider, account_name_key=lower(external_login))` 找 30 天内最新
   未消费的已验证记录，**并先过所有权闸**：
   - 平台没回传该账号的邮箱 → 无法证明「这个平台账号拥有这个邮箱」，保持 `pending`
     不绑定（不猜、不拿申请人自填身份当凭据）；
   - 平台回传的邮箱与申请邮箱不一致 → 记 `conflict`（reason `oauth_email_mismatch`），
     **绝不改写账号邮箱**。申请入口是匿名的、`accountName` 由申请人自填，没有这道闸
     就可以提交「他人平台账号名 + 自己的邮箱」并通过验证码，等对方 OAuth 登录时把
     攻击者邮箱写成对方的账号安全邮箱，再经邮箱登录/找回密码接管账号（PR #2378
     Critical）。
   - 闸通过后再按账号现状收敛：账号邮箱为空或仍是「占位/中转」形态，且申请邮箱未被
     其他账号占用 → `update_email`（一次性写 `email_source='user'` / `email_verified=1`
     / `email_is_placeholder=0`），记录置 `synced`；
   - 账号已有其他真实邮箱，或申请邮箱已被别的账号占用 → 不动账号邮箱，记录置 `conflict`。
3. **查询**（`get_beta_apply_email_status`）：`/auth/me` 用，返回脱敏邮箱 + 状态，
   前端在账号安全页给出「已同步 / 未覆盖」提示。`oauth_email_mismatch` 的冲突记录
   不是该账号的邮箱（多半是他人伪造的申请），不回给账号本人，见该函数说明。

约束：
- 同步是 fail-safe 的：任何异常只记 WARNING，绝不阻断登录（调用点在 `grape_auth`）。
- 申请邮箱是 PII：只存邮箱本身与关联键，不存验证码明文（验证码仍由
  `verification_codes` 管理）；30 天 TTL 由查询条件表达（不做后台删除）。
- 表的唯一 SQL 落点就是本模块（mgmt 域内同库读写）。
"""
from __future__ import annotations

import time

from src.kernel.config import log
from src.kernel.crypto import decrypt as crypto_decrypt
from src.kernel.crypto import encrypt as crypto_encrypt
from src.kernel.crypto import hmac_sha256 as crypto_hmac_sha256
from src.kernel.crypto import key_status as crypto_key_status
from src.kernel.id_gen import uuid7_str
from src.kernel.owner_db import db_pair

#: 申请邮箱在账号建号/登录后可被认领的有效期（秒）。30 天：申请到建号通常数日内，
#: 再久则陈旧邮箱被误绑的风险高于收益。
BETA_APPLY_EMAIL_TTL_SECONDS = 30 * 24 * 3600

TABLE = "grape_t_beta_apply_email"

STATUS_PENDING = "pending"
STATUS_SYNCED = "synced"
STATUS_CONFLICT = "conflict"

#: 冲突/待定原因（`status_reason` 列）。与 status 分开存：`conflict` 的成因不同，
#: 展示与审计口径也不同——尤其 `oauth_email_mismatch` 的邮箱不属于该账号。
REASON_EXISTING_EMAIL = "existing_email"      # 账号已有可用真实邮箱，不覆盖
REASON_EMAIL_TAKEN = "email_taken"            # 申请邮箱已被其他账号占用
REASON_UPDATE_FAILED = "update_failed"        # 写库故障（非冲突）
REASON_ALREADY_BOUND = "already_bound"        # 申请邮箱就是当前安全邮箱（幂等）
REASON_OAUTH_MISMATCH = "oauth_email_mismatch"  # OAuth 平台邮箱与申请邮箱不一致
REASON_PROVIDER_NO_EMAIL = "provider_email_missing"  # 平台没下发邮箱，无法证明所有权

#: 这些原因下的 `conflict` 记录不展示给账号本人：邮箱归属本身不成立（他人伪造的申请）。
_HIDDEN_REASONS = frozenset({REASON_OAUTH_MISMATCH})

_db, _db_lock = db_pair("mgmt")


def _utc_str(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts if ts is not None else time.time()))


def _normalize_name(account_name: str) -> str:
    return (account_name or "").strip().lower()


def _normalize_email(email: str) -> str:
    return (email or "").strip().lower()


#: 邮箱等值哈希的域分隔串（改值等于让旧行全部失配，只在换哈希算法时才动）。
_EMAIL_HASH_PURPOSE = "beta_apply_email:v1"


def _hash_email(email: str) -> str:
    """邮箱等值哈希（HMAC-SHA256）。用来做所有权闸比对与重复检测，不可逆。"""
    return crypto_hmac_sha256(_normalize_email(email), _EMAIL_HASH_PURPOSE)


def _encrypt_email(email: str) -> str:
    """邮箱加密（AES-256-GCM）。密钥不可用时抛异常，调用方按「留痕失败」处理。"""
    return crypto_encrypt(_normalize_email(email))


def _decrypt_email(cipher: str) -> str:
    """邮箱解密。密文损坏/密钥轮换后返回空串——展示侧只损失提示，不影响登录。"""
    cipher = (cipher or "").strip()
    if not cipher:
        return ""
    try:
        return crypto_decrypt(cipher)
    except Exception as e:  # noqa: BLE001 - 单行密文坏掉不该让 /auth/me 或同步链路抛错
        log.warning(f"beta_apply_email decrypt failed: {e}")
        return ""


def email_crypto_ready() -> bool:
    """申请邮箱的加密密钥是否可用（入口前置检查：不可用就明确报错，不降级存明文）。"""
    try:
        return bool(crypto_key_status().get("configured"))
    except Exception:  # noqa: BLE001 - 探测失败按不可用处理
        return False


# ---------------------------------------------------------------------------
# 留痕
# ---------------------------------------------------------------------------

def record_application(account_type: str, account_name: str, email: str,
                       *, email_verified: bool, ip: str = "",
                       status: str = STATUS_PENDING, status_reason: str = "") -> bool:
    """写入/更新一条申请邮箱记录（`(account_type, account_name_key)` 唯一）。

    只在转发 Admin Console 成功后调用。`email_verified=False` 时记录仍写（便于后续
    排查），但 `email_verified=0` 的记录永远不会被 `sync_beta_apply_email` 认领。

    重复提交（同一平台 + 用户名）按覆盖语义更新：同一人后来用正确邮箱重新申请时，
    应覆盖此前填错的那条，否则首次错误邮箱会一直占着关联键。

    返回 True=写入成功，False=失败（调用方只记日志，不回滚已完成的转发）。
    """
    account_type = (account_type or "").strip().lower()
    name_key = _normalize_name(account_name)
    email = _normalize_email(email)
    reason = (status_reason or "").strip()
    if status not in (STATUS_PENDING, STATUS_SYNCED, STATUS_CONFLICT):
        raise ValueError(f"invalid beta_apply_email status: {status}")
    if not account_type or not name_key:
        log.warning("beta_apply_email.record_application skipped: empty account_type/name")
        return False
    try:
        with _db_lock:
            c = _db.cursor()
            row = c.execute(
                f"SELECT id FROM {TABLE} WHERE account_type=? AND account_name_key=?",
                (account_type, name_key),
            ).fetchone()
            now = _utc_str()
            if row:
                c.execute(
                    f"UPDATE {TABLE} SET account_name=?, email_cipher=?, email_hash=?, "
                    "email_verified=?, status=?, status_reason=?, ip=?, created_at=?, "
                    "consumed_at=NULL WHERE id=?",
                    ((account_name or "").strip(), _encrypt_email(email), _hash_email(email),
                     1 if email_verified else 0, status, reason, (ip or "")[:64], now,
                     row[0]),
                )
            else:
                c.execute(
                    f"INSERT INTO {TABLE} (id, account_type, account_name_key, account_name, "
                    "email_cipher, email_hash, email_verified, status, status_reason, ip, "
                    "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (uuid7_str(), account_type, name_key, (account_name or "").strip(),
                     _encrypt_email(email), _hash_email(email),
                     1 if email_verified else 0, status, reason, (ip or "")[:64], now),
                )
            _db.commit()
        return True
    except Exception as e:  # noqa: BLE001 - 留痕失败不回滚已完成的申请转发
        log.warning(f"beta_apply_email.record_application failed "
                    f"(type={account_type}, name={account_name!r}): {e}")
        return False


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def _row_to_record(row) -> dict:
    """行 → 记录。`email` 是解密后的明文（只在内存里用），`email_hash` 供等值比对。"""
    return {
        "id": row[0], "account_type": row[1], "account_name": row[3],
        "email": _decrypt_email(row[4]), "email_hash": row[5] or "",
        "email_verified": int(row[6] or 0),
        "status": row[7], "status_reason": row[8] or "", "created_at": row[9],
    }


_COLUMNS = ("id, account_type, account_name_key, account_name, email_cipher, email_hash, "
            "email_verified, status, status_reason, created_at")


def find_claimable(account_type: str, account_name: str, *, now: float | None = None,
                   ttl: int = BETA_APPLY_EMAIL_TTL_SECONDS) -> dict | None:
    """取该关联键 30 天内最新、未消费（pending/conflict）、已验证的记录。

    过期/超出 TTL 的记录不返回（不参与自动同步）；`synced` 也不再参与。
    """
    account_type = (account_type or "").strip().lower()
    name_key = _normalize_name(account_name)
    if not account_type or not name_key:
        return None
    cutoff = _utc_str((now if now is not None else time.time()) - ttl)
    try:
        with _db_lock:
            c = _db.cursor()
            row = c.execute(
                f"SELECT {_COLUMNS} FROM {TABLE} "
                "WHERE account_type=? AND account_name_key=? "
                "AND email_verified=1 AND status IN (?, ?) AND created_at>=? "
                "ORDER BY created_at DESC LIMIT 1",
                (account_type, name_key, STATUS_PENDING, STATUS_CONFLICT, cutoff),
            ).fetchone()
        return _row_to_record(row) if row else None
    except Exception as e:  # noqa: BLE001 - 查询失败按「无可认领记录」处理
        log.warning(f"beta_apply_email.find_claimable failed "
                    f"(type={account_type}, name={account_name!r}): {e}")
        return None


def mark_status(record_id: str, status: str, reason: str = "") -> bool:
    """标记记录状态（synced/conflict）与原因。`consumed_at` 只在终态写入。

    幂等判据是「状态 + 原因」：同一结论重复写入不刷时间戳（每次登录都会重判一次），
    但原因变了（如从 `email_taken` 变成 `oauth_email_mismatch`）必须落库——原因决定
    这条记录要不要展示给账号本人（见 `_HIDDEN_REASONS`）。
    """
    if status not in (STATUS_PENDING, STATUS_SYNCED, STATUS_CONFLICT):
        raise ValueError(f"invalid beta_apply_email status: {status}")
    reason = (reason or "").strip()
    current = get_record(record_id)
    if current and current["status"] == status and current.get("status_reason", "") == reason \
            and status != STATUS_PENDING:
        return True
    try:
        with _db_lock:
            c = _db.cursor()
            c.execute(
                f"UPDATE {TABLE} SET status=?, status_reason=?, consumed_at=? WHERE id=?",
                (status, reason, _utc_str() if status != STATUS_PENDING else None, record_id),
            )
            _db.commit()
            return c.rowcount > 0
    except Exception as e:  # noqa: BLE001
        log.warning(f"beta_apply_email.mark_status failed (id={record_id}, status={status}): {e}")
        return False


def get_record(record_id: str) -> dict | None:
    """按 id 取一条记录（状态写入前的幂等判定用）。"""
    try:
        with _db_lock:
            row = _db.cursor().execute(
                f"SELECT {_COLUMNS} FROM {TABLE} WHERE id=?", (record_id,)).fetchone()
        return _row_to_record(row) if row else None
    except Exception as e:  # noqa: BLE001 - 读失败按「未知状态」处理，走正常写入
        log.debug(f"beta_apply_email.get_record failed (id={record_id}): {e}")
        return None


def find_latest(account_type: str, account_name: str, *, now: float | None = None,
                ttl: int = BETA_APPLY_EMAIL_TTL_SECONDS) -> dict | None:
    """取该关联键最近一条记录（**不限状态**，仍按 TTL 限定）。

    与 `find_claimable` 的区别：认领只认 `pending`/`conflict`，而账号安全页要展示
    「已同步 / 未覆盖」的**结论**——已 `synced` 的记录也必须能被 `/auth/me` 读到，
    否则同步成功后前端提示永远消失（用户不知道申请邮箱已成为安全邮箱）。
    过 TTL 的记录不再展示：陈旧结论只是噪音。
    """
    account_type = (account_type or "").strip().lower()
    name_key = _normalize_name(account_name)
    if not account_type or not name_key:
        return None
    cutoff = _utc_str((now if now is not None else time.time()) - ttl)
    try:
        with _db_lock:
            c = _db.cursor()
            row = c.execute(
                f"SELECT {_COLUMNS} FROM {TABLE} "
                "WHERE account_type=? AND account_name_key=? AND created_at>=? "
                "ORDER BY created_at DESC LIMIT 1",
                (account_type, name_key, cutoff),
            ).fetchone()
        return _row_to_record(row) if row else None
    except Exception as e:  # noqa: BLE001 - 状态提示缺失不影响 /auth/me
        log.warning(f"beta_apply_email.find_latest failed "
                    f"(type={account_type}, name={account_name!r}): {e}")
        return None


def get_beta_apply_email_status(user_id: str, provider: str = "",
                                account_name: str = "",
                                identities: list[dict] | None = None) -> dict | None:
    """账号安全的申请邮箱提示（`/auth/me` 消费）。

    优先按调用方给的 `(provider, account_name)` 找；未给时遍历该用户活跃绑定的身份，
    取第一条命中的记录（同平台一人一行，语义等价）。`identities` 可由调用方传入
    已有的身份列表，避免 `/auth/me` 同一次请求重复读身份表。

    返回 `{"status", "email_masked", "account_type"}` 或 None（无记录 / 读失败）。
    只看 30 天内的最新记录（含已 `synced` 的终态）：同步成功后前端仍要给出「已同步」
    结论，冲突要给出「未覆盖」提示。

    **不回 `oauth_email_mismatch` 的冲突**：该原因代表「申请里填的邮箱不是这个平台
    账号的邮箱」（多半是他人伪造的申请），把它的脱敏邮箱展示给账号本人既误导又会
    变成钓鱼线索；这类记录只在服务端审计里留痕。
    """
    pairs: list[tuple[str, str]] = []
    if provider and account_name:
        pairs.append((provider, account_name))
    if not pairs:
        idents = identities
        if idents is None:
            try:
                from src.domains.mgmt.auth.grape_account_db import get_user_identities
                idents = get_user_identities(user_id)
            except Exception as e:  # noqa: BLE001 - 提示信息缺失不影响 /auth/me
                log.debug(f"beta_apply_email status: identities unavailable: {e}")
                idents = []
        for ident in idents or []:
            pairs.append((ident.get("provider", ""), ident.get("external_login", "")))
    for prov, name in pairs:
        record = find_latest(prov, name)
        if record and record.get("status_reason") not in _HIDDEN_REASONS:
            from src.domains.mgmt.auth.audit import mask_email
            return {"status": record["status"],
                    "email_masked": mask_email(record["email"]),
                    "account_type": record["account_type"]}
    return None


# ---------------------------------------------------------------------------
# 认领同步
# ---------------------------------------------------------------------------

def sync_beta_apply_email(user_id: str, provider: str, account_name: str,
                          *, provider_email: str = "") -> dict | None:
    """把已验证的申请邮箱同步到账号安全邮箱（fail-safe，调用方不感知异常）。

    本函数只做指标埋点（架构闸 A13）：结果落 `grape_beta_apply_sync_total{action,reason}`，
    让「所有权闸是否误伤真实用户」这类信号在 Grafana 可见；实现见
    `_sync_beta_apply_email_impl`（原 docstring 保留在那里）。
    """
    result = _sync_beta_apply_email_impl(user_id, provider, account_name,
                                         provider_email=provider_email)
    try:
        from src.kernel import beta_apply_metrics as ba_metrics

        if result is None:
            ba_metrics.record_sync("noop")
        else:
            ba_metrics.record_sync(result.get("action") or "failed",
                                   result.get("reason") or "")
    except Exception as e:  # noqa: BLE001 - 指标失败绝不影响业务链路
        log.debug(f"beta_apply_email metrics skipped (user={user_id}): {e}")
    return result


def _sync_beta_apply_email_impl(user_id: str, provider: str, account_name: str,
                                *, provider_email: str = "") -> dict | None:
    """把已验证的申请邮箱同步到账号安全邮箱（fail-safe，调用方不感知异常）。

    `provider_email` = OAuth 平台接口回传的、该平台账号自己的邮箱（不是用户在注册
    表单里自填的值）。它是**所有权凭据**：申请入口匿名、`accountName` 自填，缺了它
    就无法区分「本人申请」与「他人拿受害者账号名 + 自己的邮箱申请」，后者在受害者
    OAuth 登录时会被写成受害者账号安全邮箱并可通过邮箱登录/找回密码接管账号
    （PR #2378 Critical）。

    返回 `{"action": "synced"|"conflict"|"pending", "email", "reason"}` 或 None
    （无可认领记录 / 读失败）。永不抛异常——调用点在 OAuth 登录/建号主链路。
    """
    try:
        record = find_claimable(provider, account_name)
        if not record:
            return None
        email = record["email"]

        # ── 所有权闸：只认平台回传的邮箱，且必须与申请邮箱完全一致 ──
        verified_owner_email = _normalize_email(provider_email)
        if not verified_owner_email:
            # 平台没下发邮箱 → 无从证明所有权。保持 pending（不改写、不猜），
            # 平台后续回传邮箱时同一记录仍会被重新判定。
            log.info(f"beta_apply_email pending: provider={provider} gives no email "
                     f"for account_name={account_name!r}; skip auto-bind")
            return {"action": "pending", "email": email,
                    "reason": REASON_PROVIDER_NO_EMAIL}
        # 等值比对走哈希：库里没有明文，平台值也不做二次存储
        if _hash_email(verified_owner_email) != (record.get("email_hash") or ""):
            changed = (record["status"] != STATUS_CONFLICT
                       or record.get("status_reason") != REASON_OAUTH_MISMATCH)
            mark_status(record["id"], STATUS_CONFLICT, reason=REASON_OAUTH_MISMATCH)
            if changed:
                _audit(user_id, record, "conflict", reason=REASON_OAUTH_MISMATCH)
            log.warning(f"beta_apply_email refused: provider email mismatch for "
                        f"user={user_id} provider={provider} "
                        f"(record_id={record['id']}); account email left untouched")
            return {"action": "conflict", "email": email,
                    "reason": REASON_OAUTH_MISMATCH}

        from src.domains.mgmt.auth import grape_account_db as gad
        from src.domains.mgmt.auth.email_change import EmailChangePolicy

        account = gad.get_grape_account_by_id(user_id)
        if not account:
            return None
        current = (account.get("email") or "").strip().lower()
        if current and current == email:
            # 已经是同一个邮箱：无需写入，记录收敛为 synced（幂等）
            mark_status(record["id"], STATUS_SYNCED, reason=REASON_ALREADY_BOUND)
            return {"action": "synced", "email": email, "reason": REASON_ALREADY_BOUND}
        if EmailChangePolicy.is_deliverable(account):
            # 账号已有真实邮箱 → 保留，不静默覆盖
            changed = (record["status"] != STATUS_CONFLICT
                       or record.get("status_reason") != REASON_EXISTING_EMAIL)
            mark_status(record["id"], STATUS_CONFLICT, reason=REASON_EXISTING_EMAIL)
            if changed:
                _audit(user_id, record, "conflict", reason=REASON_EXISTING_EMAIL)
            return {"action": "conflict", "email": email, "reason": REASON_EXISTING_EMAIL}

        if gad.is_email_registered(email):
            # 申请邮箱已被其他账号占用 → 不覆盖
            changed = (record["status"] != STATUS_CONFLICT
                       or record.get("status_reason") != REASON_EMAIL_TAKEN)
            mark_status(record["id"], STATUS_CONFLICT, reason=REASON_EMAIL_TAKEN)
            if changed:
                _audit(user_id, record, "conflict", reason=REASON_EMAIL_TAKEN)
            return {"action": "conflict", "email": email, "reason": REASON_EMAIL_TAKEN}

        result = gad.update_email(user_id, email)
        if result is True:
            mark_status(record["id"], STATUS_SYNCED)
            _audit(user_id, record, "synced")
            log.info(f"beta_apply_email synced: user={user_id} provider={provider}")
            return {"action": "synced", "email": email, "reason": "bound"}
        # "conflict" = 写入瞬间撞 email 唯一键（前置 is_email_registered 之后的并发窗口），
        # 与 update_failed 区分开：前者是「邮箱已被别人占用」，后者是写库故障。
        reason = REASON_EMAIL_TAKEN if result == "conflict" else REASON_UPDATE_FAILED
        mark_status(record["id"], STATUS_CONFLICT, reason=reason)
        _audit(user_id, record, "conflict", reason=reason)
        return {"action": "conflict", "email": email, "reason": reason}
    except Exception as e:  # noqa: BLE001 - 同步失败绝不阻断登录
        log.warning(f"beta_apply_email.sync failed (user={user_id}, provider={provider}): {e}")
        return None


def _audit(user_id: str, record: dict, action: str, reason: str = "") -> None:
    """审计留痕（detail 只记脱敏邮箱与来源，不落其它 PII）。"""
    try:
        from src.domains.mgmt.auth import audit as auth_audit

        auth_audit.log_audit(
            "beta_apply_email_sync", user_id=user_id,
            detail={"action": action, "provider": record["account_type"],
                    "email": auth_audit.mask_email(record["email"]),
                    **({"reason": reason} if reason else {})},
        )
    except Exception as e:  # noqa: BLE001 - 审计失败不影响同步结论
        log.debug(f"beta_apply_email audit skipped: {e}")
