"""admin_accounts 数据访问——与 user_accounts 完全独立。

- 面向 /api/admin/* 与 /admin 前端
- 复用餐桌 session_manager.db / db_lock
- 默认账号种子在 db_setup._seed_admin_accounts() 完成
"""
import threading

from src.kernel.session_manager import db, db_lock
from src.kernel.config import log


def _hash_password_bcrypt(password: str) -> str:
    """bcrypt 哈希（与 grape_accounts 对齐，rounds=12）。"""
    from src.domains.mgmt.auth.password import hash_password
    return hash_password(password)


def get_admin_by_username(username: str) -> dict | None:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, username, password_hash, is_super, token_version, created_at, last_login_at "
                  "FROM admin_accounts WHERE LOWER(username)=LOWER(?)", (username,))
        row = c.fetchone()
    if not row:
        return None
    return {
        "id": row[0], "username": row[1], "password_hash": row[2],
        "is_super": row[3], "token_version": row[4],
        "created_at": row[5], "last_login_at": row[6],
    }


#: 文档化默认管理员口令——种子、登录受限判定、启动门禁三处共用这一个值。
#: 任何一处另写字面量都会让「门禁把库判为默认口令、登录却发全权 token」分叉。
DEFAULT_ADMIN_PASSWORD = "admin123"


def is_default_password_hash(password_hash: str) -> bool:
    """口令哈希是否仍等于 sha256(默认口令)（兼容 meta 缺失的存量库）。"""
    import hashlib
    return (password_hash or "") == hashlib.sha256(DEFAULT_ADMIN_PASSWORD.encode()).hexdigest()


def admin_default_password_active(username: str = "admin") -> bool:
    """当前库的 admin 是否仍在使用初始/默认口令（meta 为主、哈希只为存量兜底）。

    判据（与启动门禁、登录、刷新共用同一份）：
    - meta `admin_pwd_initial == "1"` → 在用；
    - meta 显式为 `"0"` → 已改密（不入哈希兜底：改了密却留着默认哈希是脏态，
      按仓库既有约定以 meta 为准）；
    - meta 缺失/空（#452 种子以前的老库）→ 用口令哈希兜底，命中即视为在用。

    兜底只对「meta 缺失」生效：`verify_admin()` 登录成功会把 sha256 透明升级成
    bcrypt，哈希兜底本身不可持久，所以登录侧命中兜底时必须把 meta 落成 "1"
    （`mark_default_password_initial`），否则第二次登录会签出全权 token。
    """
    from src.domains.mgmt.user.db import get_meta_value
    meta = (get_meta_value("admin_pwd_initial") or "").strip()
    if meta:
        return pwd_initial_from_snapshot(meta, "")
    admin = get_admin_by_username(username)
    return pwd_initial_from_snapshot(meta, (admin or {}).get("password_hash") or "")


def pwd_initial_from_snapshot(meta: str, password_hash: str) -> bool:
    """默认口令判据的**单一实现**（登录侧传 verify_admin 的升级前快照）。

    meta=1 在用；meta 显式 0 已改密；meta 缺失才用口令哈希兜底。
    登录与 `admin_default_password_active` 共用本函数，避免同一套三分支两份拷贝。
    """
    m = (meta or "").strip()
    if m == "1":
        return True
    if m:
        return False
    return is_default_password_hash(password_hash)


def mark_default_password_initial(username: str = "admin") -> None:
    """把「默认口令在用」落成持久 meta——首登哈希升级后判据仍成立（复审 R5-1）。"""
    from src.domains.mgmt.user.db import set_meta_value
    set_meta_value("admin_pwd_initial", "1")
    log.info(f"admin default password detected for {username}; meta admin_pwd_initial=1 persisted")


def verify_admin(username: str, password: str) -> dict | None:
    """校验 admin 用户名密码，成功返回含 token_version 的信息。

    P1-1: 渐进迁移——支持 bcrypt 和旧 SHA-256 两种格式。
    旧 SHA-256 验证成功后透明升级为 bcrypt。
    """
    from src.domains.mgmt.auth.password import verify_password, needs_upgrade
    admin = get_admin_by_username(username)
    if not admin:
        return None
    if not verify_password(password, admin["password_hash"]):
        return None
    # 透明升级：旧 SHA-256 → bcrypt
    if needs_upgrade(admin["password_hash"]):
        try:
            new_hash = _hash_password_bcrypt(password)
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE admin_accounts SET password_hash=? WHERE id=?",
                          (new_hash, admin["id"]))
                db.commit()
            log.info(f"Admin password hash upgraded to bcrypt for user: {username}")
        except Exception as e:
            log.warning(f"Admin password hash upgrade failed (login still succeeds): {e}")
    return admin


def get_admin_token_version(admin_id: int) -> int:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_version FROM admin_accounts WHERE id=?", (admin_id,))
        row = c.fetchone()
    return row[0] if row else -1


def get_admin_auth_state(admin_id: int) -> dict | None:
    """require_admin 的查库锚点：账号存在性 + token_version（权威值）。

    账号不存在返回 None（调用方 fail-closed 401）；不再只凭 token_version 数字比对
    （-1 与缺失都视为不存在）。
    """
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_version, username, is_super FROM admin_accounts WHERE id=?",
                  (admin_id,))
        row = c.fetchone()
    if not row:
        return None
    return {"token_version": row[0] if row[0] is not None else 0,
            "username": row[1] or "",
            "is_super": bool(row[2])}


def verify_admin_password_by_id(admin_id: int, password: str) -> bool:
    """管理员当前密码校验（敏感操作 step-up 用，按 admin_accounts.id）。"""
    if not password:
        return False
    from src.domains.mgmt.auth.password import verify_password
    with db_lock:
        c = db.cursor()
        c.execute("SELECT password_hash FROM admin_accounts WHERE id=?", (admin_id,))
        row = c.fetchone()
    if not row or not row[0]:
        return False
    # 只把 verify_password 明确判定的「口令不匹配/坏哈希」当 False；后端异常
    # 向上抛给路由按 503 处理，不能伪装成管理员密码错误。
    return bool(verify_password(password, row[0]))


def increment_admin_token_version(admin_id: int) -> int:
    """改密/logout 时 +1——旧 admin JWT 全部失效，返回新版本号"""
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE admin_accounts SET token_version=token_version+1 WHERE id=?", (admin_id,))
        c.execute("SELECT token_version FROM admin_accounts WHERE id=?", (admin_id,))
        new_ver = c.fetchone()[0]
        db.commit()
    return new_ver


def update_admin_password(admin_id: int, new_password: str) -> bool:
    """P1-1: 改用 bcrypt 哈希（与 grape_accounts 对齐）。"""
    new_hash = _hash_password_bcrypt(new_password)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE admin_accounts SET password_hash=? WHERE id=?",
                  (new_hash, admin_id))
        db.commit()
    return True


def touch_admin_login(admin_id: int):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE admin_accounts SET last_login_at=datetime('now') WHERE id=?", (admin_id,))
        db.commit()

# ===========================================================================
# D6: grape_accounts 用户管理查询 + 白名单 CRUD（需求 21）
# ===========================================================================

def list_grape_users(page: int = 1, per_page: int = 20, q: str = "") -> dict:
    """分页查询 grape_accounts（排除 status=2 已注销）。"""
    from src.kernel.session_manager import db, db_lock
    import time
    offset = (page - 1) * per_page
    try:
        with db_lock:
            c = db.cursor()
            where = "WHERE status != 2"
            params = []
            if q:
                where += " AND (username LIKE ? OR email LIKE ?)"
                params.extend([f"%{q}%", f"%{q}%"])
            c.execute(f"SELECT COUNT(*) FROM grape_accounts {where}", params)
            total = c.fetchone()[0]
            c.execute(
                f"SELECT id, username, email, nickname, status, token_version, "
                f"last_login_at, created_at, updated_at "
                f"FROM grape_accounts {where} "
                f"ORDER BY created_at DESC LIMIT ? OFFSET ?",
                params + [per_page, offset],
            )
            rows = c.fetchall()
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"List grape users failed: {e}")
        return {"users": [], "total": 0, "page": page, "per_page": per_page}
    return {
        "users": [
            {"id": r[0], "username": r[1], "email": r[2] or "", "nickname": r[3] or "",
             "status": r[4], "token_version": r[5], "last_login_at": r[6],
             "created_at": r[7], "updated_at": r[8]}
            for r in rows
        ],
        "total": total, "page": page, "per_page": per_page,
    }


def get_grape_user_detail(user_id: str) -> dict | None:
    """获取用户详情（含绑定信息和是否有密码）。"""
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.auth.grape_account_db import get_user_identities, has_password
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT id, username, email, status, token_version, "
                "last_login_at, created_at, updated_at "
                "FROM grape_accounts WHERE id=?",
                (user_id,),
            )
            row = c.fetchone()
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"Get grape user detail failed: {e}")
        return None
    if not row:
        return None
    identities = get_user_identities(user_id)
    return {
        "id": row[0], "username": row[1], "email": row[2] or "", "status": row[3],
        "token_version": row[4], "last_login_at": row[5], "created_at": row[6],
        "updated_at": row[7],
        "has_password": has_password(user_id),
        "identities": identities,
        "bindings": [i["provider"] for i in identities],
    }


def disable_grape_user(user_id: str, reason: str = "") -> bool:
    """禁用用户（status=0）。"""
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_accounts SET status=0, updated_at=datetime('now') "
                "WHERE id=? AND status=1",
                (user_id,),
            )
            db.commit()
            return c.rowcount > 0
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"Disable grape user failed: {e}")
        return False


def restore_grape_user(user_id: str) -> bool:
    """恢复用户（status=0 禁用 或 status=3 冷静期 → status=1）。"""
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_accounts SET status=1, token_version=token_version+1, "
                "updated_at=datetime('now') "
                "WHERE id=? AND status IN (0, 3)",
                (user_id,),
            )
            db.commit()
            return c.rowcount > 0
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"Restore grape user failed: {e}")
        return False


def list_signup_whitelist() -> list[dict]:
    """获取注册白名单列表。"""
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT id, type, value, remark, created_at "
                "FROM signup_whitelist ORDER BY created_at DESC"
            )
            rows = c.fetchall()
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"List signup whitelist failed: {e}")
        return []
    return [
        {"id": r[0], "type": r[1], "value": r[2], "remark": r[3], "created_at": r[4]}
        for r in rows
    ]


def add_signup_whitelist(wtype: str, value: str, remark: str = "") -> bool:
    """添加注册白名单。"""
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR IGNORE INTO signup_whitelist (type, value, remark) VALUES (?,?,?)",
                (wtype, value, remark),
            )
            db.commit()
            return c.rowcount > 0
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"Add signup whitelist failed: {e}")
        return False


def delete_signup_whitelist(item_id: int) -> bool:
    """删除注册白名单。"""
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM signup_whitelist WHERE id=?", (item_id,))
            db.commit()
            return c.rowcount > 0
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"Delete signup whitelist failed: {e}")
        return False


# ===== OAuth Login Whitelist CRUD (Issue #332) =====

def list_login_whitelist() -> list[dict]:
    """List OAuth login whitelist entries.

    2026-11-12 行式化（weekly-11）：统一行形态条目——新模式行直接返回
    (provider, username)；老列式行按 f"{provider}_username" 规律展开成条目
    （legacy=true 标记，供前端展示与删除路由按 provider 清列）。
    新增渠道零 DDL 零卡字段，条目自动出现。
    """
    try:
        with db_lock:
            c = db.cursor()
            cols = [r[1] for r in c.execute("PRAGMA table_info(login_whitelist)").fetchall()]
            whitelist_cols = [col for col in cols
                              if col.endswith("_username") and col != "id"]
            has_row_cols = {"provider", "username"} <= set(cols)
            select_parts = ["id"] + (["provider", "username"] if has_row_cols else []) \
                + whitelist_cols + ["remark", "created_at"]
            c.execute(
                f"SELECT {', '.join(select_parts)} FROM login_whitelist ORDER BY created_at DESC"
            )
            rows = c.fetchall()
    except Exception as e:
        log.warning(f"List login whitelist failed: {e}")
        return []
    out = []
    for r in rows:
        item_id, remark, created_at = r[0], r[-2] or "", r[-1] or ""
        legacy_start = 1
        prov, uname = "", ""
        if has_row_cols:
            prov, uname = r[1], r[2]
            legacy_start = 3
            # 新模式行
            if prov:
                out.append({"id": item_id, "provider": prov, "username": uname or "",
                            "remark": remark, "created_at": created_at,
                            "legacy": False})
        # 老列式行展开（每列非空值一条）
        for i, col in enumerate(whitelist_cols, start=legacy_start):
            val = r[i] or ""
            if val:
                out.append({"id": item_id, "provider": col[:-len("_username")],
                            "username": val, "remark": remark,
                            "created_at": created_at, "legacy": True})
    return out


# 2026-11-12 行式化（weekly-11）：_whitelist_column_for 退役——列名派生已内联到
# 各调用点（is_user_allowed 老列兜底 / delete 清列），渠道卡 whitelist_column 字段删除。
def add_login_whitelist(provider: str, username: str, remark: str = "") -> bool:
    """Add OAuth login whitelist entry.

    2026-11-12 行式化（weekly-11）：只写新模式行 (provider, username)，
    永不写老列（老列=存量只读兜底）。provider 合法性（渠道目录在册）由
    路由层校验；幂等性由部分唯一索引 uq_login_whitelist_row 保证
    （INSERT OR IGNORE + rowcount）。
    """
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR IGNORE INTO login_whitelist (provider, username, remark) VALUES (?, ?, ?)",
                (provider, username, remark),
            )
            db.commit()
            return c.rowcount > 0
    except Exception as e:
        log.warning(f"Add login whitelist failed: {e}")
        return False


def delete_login_whitelist(item_id: int, provider: str = "") -> bool:
    """Delete OAuth login whitelist entry.

    2026-11-12 行式化（weekly-11）：provider 缺省删整行；带 provider 时保
    删除粒度——老列式行只清对应派生列 f"{provider}_username"（一人多平台
    老行互不误伤），新模式行按 (id AND provider) 删。
    """
    import re as _re
    if provider and not _re.match(r'^[a-z0-9_]+$', provider):
        log.warning(f"delete_login_whitelist: invalid provider='{provider}'")
        return False
    try:
        with db_lock:
            c = db.cursor()
            if not provider:
                c.execute("DELETE FROM login_whitelist WHERE id=?", (item_id,))
                db.commit()
                return c.rowcount > 0
            # 新模式行：按 (id, provider) 删
            c.execute(
                "DELETE FROM login_whitelist WHERE id=? AND provider=?",
                (item_id, provider),
            )
            deleted = c.rowcount
            # 老列式行：清对应派生列（列不存在捕获跳过）
            col = f"{provider}_username"
            cleared = 0
            try:
                c.execute(
                    f"UPDATE login_whitelist SET {col}='' WHERE id=? AND {col}!=''",
                    (item_id,),
                )
                cleared = c.rowcount
            except Exception:
                cleared = 0
            db.commit()
            if deleted or cleared:
                # 行全空（无 provider、无任何老列值）则整行删——remark 残留不算
                # 白名单语义数据，留着只会成不可见的僵尸行
                cols = [r[1] for r in c.execute("PRAGMA table_info(login_whitelist)").fetchall()]
                wl_cols = [col for col in cols if col.endswith("_username")]
                sel = ", ".join(["provider"] + wl_cols)
                row = c.execute(
                    f"SELECT {sel} FROM login_whitelist WHERE id=?", (item_id,)
                ).fetchone()
                if row is not None:
                    prov_v = row[0] or ""
                    legacy_empty = all((v or "") == "" for v in row[1:])
                    if not prov_v and legacy_empty:
                        c.execute("DELETE FROM login_whitelist WHERE id=?", (item_id,))
                        db.commit()
                return True
            return False
    except Exception as e:
        log.warning(f"Delete login whitelist failed: {e}")
        return False


def get_login_whitelist_enabled() -> bool:
    """Check if login whitelist is enabled.

    Delegates to config._is_login_whitelist_enabled() to ensure the admin
    panel displays the same state that is_user_allowed() actually enforces.
    """
    try:
        from src.kernel.config import _is_login_whitelist_enabled
        return _is_login_whitelist_enabled()
    except Exception:
        return False


def set_login_whitelist_enabled(enabled: bool) -> bool:
    """Set login whitelist on/off and invalidate config cache."""
    try:
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value("login_whitelist_enabled", "true" if enabled else "false")
        # Invalidate config.py 60s cache so toggle takes effect immediately
        try:
            from src.kernel.config import invalidate_login_whitelist_cache
            invalidate_login_whitelist_cache()
        except Exception:
            pass  # cache invalidation is best-effort
        return True
    except Exception as e:
        log.warning(f"Set login whitelist enabled failed: {e}")
        return False


# ===== User CRUD (Issue #332) =====

def create_grape_user(username: str, email: str, password: str, nickname: str = "") -> dict | str | None:
    """Manually create a user in grape_accounts.

    Uses bcrypt hashing (auth.password.hash_password) for security parity
    with the registration flow.  email is normalised (lower+strip, empty→NULL)
    and email_source='user' to match grape_account_db convention.

    Returns:
      dict on success;
      "username_conflict" if username already exists;
      "email_conflict" if email already exists;
      None on other errors.
    """
    from src.domains.mgmt.auth.password import hash_password
    pw_hash = hash_password(password)
    email = (email or "").lower().strip() or None
    from src.kernel.id_gen import uuid7_str
    uid = uuid7_str()                   # D105 第二批：主键应用层 UUIDv7
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_accounts (id, username, email, email_source, password_hash, nickname, status, token_version, email_verified) "
                "VALUES (?,?,?, 'user',?,?,1,0,1)",  # P2-3: email_verified=1 (admin-created users are pre-verified)
                (uid, username, email, pw_hash, nickname),
            )
            db.commit()
            return {"id": uid, "username": username, "email": email or "", "nickname": nickname}
    except Exception as e:
        err = str(e).lower()
        if "unique" in err or "duplicate" in err or "1062" in err:
            # Distinguish username vs email conflict by error message content.
            # SQLite: "UNIQUE constraint failed: grape_accounts.email"
            # MySQL: "Duplicate entry 'xxx' for key 'email'"
            if "email" in err:
                return "email_conflict"
            return "username_conflict"
        log.warning(f"Create grape user failed: {e}")
        return None


def update_grape_user(user_id: str, email: str = None, nickname: str = None) -> bool | str:
    """Edit user info (email, nickname).

    email semantics:
      None  → don't update (field omitted from request)
      ""    → clear email (set to NULL)
      "x@y" → update email (normalised: lower+strip, empty→NULL)
    nickname semantics:
      None  → don't update
      str   → update (including "" to clear nickname)

    Returns True on success, "conflict" on email UNIQUE violation, False on other errors.
    """
    fields = []
    params = []
    if email is not None:
        # Normalise: lower+strip, empty string → NULL (clear email)
        norm = (email or "").lower().strip() or None
        fields.append("email=?")
        params.append(norm)
    if nickname is not None:
        fields.append("nickname=?")
        params.append(nickname)
    if not fields:
        return False
    fields.append("updated_at=datetime('now')")
    params.append(user_id)
    try:
        with db_lock:
            c = db.cursor()
            c.execute(f"UPDATE grape_accounts SET {','.join(fields)} WHERE id=?", params)
            db.commit()
            return c.rowcount > 0
    except Exception as e:
        err = str(e).lower()
        if "unique" in err or "duplicate" in err or "1062" in err:
            log.warning(f"Update grape user email conflict: user_id={user_id}")
            return "conflict"
        log.warning(f"Update grape user failed: {e}")
        return False


def reset_grape_user_password(user_id: str, new_password: str) -> bool:
    """Reset user password and invalidate old tokens.

    Uses bcrypt hashing (auth.password.hash_password) for security parity
    with the registration flow.
    """
    from src.domains.mgmt.auth.password import hash_password
    pw_hash = hash_password(new_password)
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_accounts SET password_hash=?, token_version=token_version+1, updated_at=datetime('now') WHERE id=?",
                (pw_hash, user_id),
            )
            db.commit()
            return c.rowcount > 0
    except Exception as e:
        log.warning(f"Reset grape user password failed: {e}")
        return False
