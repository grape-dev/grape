
import json, hashlib, re, time, os, warnings, threading

from src.kernel.session_manager import db, db_lock

from src.domains.runtime import public as _rt

from src.domains.insight import public as _insight_public

from src.kernel.config import log
from src.kernel.tags import MAX_TAGS, encode_tags, parse_tags


class _OwnedCursor:

    def __init__(self, conn, cursor):
        self._conn = conn
        self._cur = cursor

    def __getattr__(self, item):
        return getattr(self._cur, item)

    def close(self):
        try:
            self._cur.close()
        finally:
            try:
                self._conn.close()
            except Exception as _e:
                log.debug(f"cursor close failed: {_e}")


class _MgmtDbProxy:

    def cursor(self, *a, **kw):
        from src.kernel import db_registry
        if db_registry.route_of("mgmt") == "domain":
            _conn = db_registry.new_connection("mgmt")
            return _OwnedCursor(_conn, _conn.cursor(*a, **kw))
        
        
        db_registry.warn_if_cross_domain_fallback("mgmt")
        from src.kernel.session_manager import db as _main
        return _main.cursor(*a, **kw)

    def commit(self):
        from src.kernel import db_registry
        if db_registry.route_of("mgmt") == "domain":
            return None
        from src.kernel.session_manager import db as _main
        return _main.commit()

    def rollback(self):
        from src.kernel import db_registry
        if db_registry.route_of("mgmt") == "domain":
            try:
                db_registry.domain_db("mgmt").rollback()
            except Exception as _e:
                log.debug(f"domain rollback failed: {_e}")
            return None
        from src.kernel.session_manager import db as _main
        return _main.rollback()

    def __getattr__(self, item):
        from src.kernel.session_manager import db as _main
        return getattr(_main, item)


_mg_db = _MgmtDbProxy()

def _apply_runtime_state_compat(c, runtime_id: int, status: str, last_seen_at: str) -> None:
    from src.domains.runtime.public import apply_runtime_state
    apply_runtime_state(c, runtime_id, status, last_seen_at)


def _hash_password(password: str) -> str:
    return hashlib.sha256(password.encode()).hexdigest()

def batch_update_last_active(uids: list) -> None:
    if not uids:
        return
    with db_lock:
        c = _mg_db.cursor()
        
        for i in range(0, len(uids), 1000):
            batch = uids[i:i+1000]
            placeholders = ",".join(["?"] * len(batch))
            c.execute(
                f"UPDATE grape_accounts SET last_active_at=datetime('now') WHERE id IN ({placeholders})",
                batch,
            )
        _mg_db.commit()



_user_tokens: dict[str, float] = {}

_user_token_map: dict[str, int] = {}  

def create_session_token(user_id: int) -> str:
    token = hashlib.sha256(f"user:{user_id}:{time.time()}:{os.urandom(8).hex()}".encode()).hexdigest()
    _user_tokens[token] = time.time() + 86400
    _user_token_map[token] = user_id
    return token

def validate_token(token: str) -> int | None:
    if token in _user_tokens and time.time() < _user_tokens[token]:
        return _user_token_map.get(token)
    return None

def clear_token(token: str):
    _user_tokens.pop(token, None)
    _user_token_map.pop(token, None)

def _cleanup_expired_oauth_states():
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("DELETE FROM oauth_states WHERE expires < ?", (time.time(),))
            _mg_db.commit()
    except Exception:
        pass

def save_oauth_state(state: str, provider: str, data: dict | None = None):
    import json as _json
    expires = time.time() + 600
    try:
        with db_lock:
            c = _mg_db.cursor()
            
            import random as _rnd
            if _rnd.random() < 0.1:
                c.execute("DELETE FROM oauth_states WHERE expires < ?", (time.time(),))
            
            
            
            c.execute(
                "INSERT INTO oauth_states (state, provider, data_json, expires) VALUES (?,?,?,?)",
                (state, provider, _json.dumps(data or {}), expires),
            )
            _mg_db.commit()
        log.info(f"save_oauth_state: state={state[:20]}... saved OK")
    except Exception as e:
        log.warning(f"save_oauth_state failed: {e}")


def save_exchange_code(code: str, user_id: int, username: str,
                       provider: str, token_version: int, is_new: bool) -> bool:
    import time as _t
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("DELETE FROM exchange_codes WHERE expires < ?", (_t.time(),))
            
            try:
                c.execute(
                    "INSERT INTO exchange_codes "
                    "(code, user_id, username, provider, token_version, is_new, created_at, expires) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (code, user_id, username, provider, token_version,
                     1 if is_new else 0, _t.time(), _t.time() + 60),
                )
            except Exception as _exc:
                
                
                
                
                
                _is_constraint = hasattr(_exc, '__cause__') or 'integrity' in str(_exc).lower() or 'duplicate' in str(_exc).lower() or '1062' in str(_exc)
                if not _is_constraint:
                    raise
                c.execute("DELETE FROM exchange_codes WHERE code=?", (code,))
                c.execute(
                    "INSERT INTO exchange_codes "
                    "(code, user_id, username, provider, token_version, is_new, created_at, expires) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (code, user_id, username, provider, token_version,
                     1 if is_new else 0, _t.time(), _t.time() + 60),
                )
            _mg_db.commit()
        return True
    except Exception as e:
        log.warning(f"save_exchange_code failed: {e}")
        return False

def validate_exchange_code(code: str) -> dict | None:
    import time as _t
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "SELECT user_id, username, provider, token_version, is_new, expires "
                "FROM exchange_codes WHERE code=?", (code,)
            )
            row = c.fetchone()
            if row:
                
                c.execute(
                    "DELETE FROM exchange_codes WHERE code=? AND expires > ?",
                    (code, _t.time()),
                )
                if c.rowcount == 0:
                    
                    _mg_db.commit()
                    return None
            _mg_db.commit()
        if not row:
            return None
        if _t.time() > row[5]:
            return None
        return {
            "user_id": row[0], "username": row[1], "provider": row[2],
            "token_version": row[3], "is_new": bool(row[4]),
        }
    except Exception as e:
        log.warning(f"validate_exchange_code failed: {e}")
        return None

def cleanup_expired_exchange_codes() -> int:
    import time as _t
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("DELETE FROM exchange_codes WHERE expires < ?", (_t.time(),))
            _mg_db.commit()
            return c.rowcount
    except Exception:
        return 0

def validate_oauth_state(state: str, provider: str = "", consume: bool = True) -> dict | None:
    from src.domains.mgmt.auth.auth_guards import OAuthStateStore

    return OAuthStateStore.validate(state, provider, consume=consume)






_CREDENTIALS_DDL = """
CREATE TABLE IF NOT EXISTS user_credentials (
    -- A2b（2026-11-13）：主键改为 (user_id, provider, kind)。同平台的 PAT 与 OAuth
    -- 必须能共存——OAuth 刷新是现役写路径（refresh_oauth_token → kind='oauth'），
    -- 旧 UNIQUE(user_id, provider) 会把 PAT 归位行 upsert 成覆盖，A2 收口删旧键行后
    -- PAT 即丢失（验证库实弹复现）。id 因此退化为普通列，不再承担唯一性。
    -- 默认值写成 VARCHAR + 字面量：MySQL 上 TEXT 列不能带默认（1101），
    -- 翻译器会把 TEXT DEFAULT '' 静默剥掉 → 不写 id/created_at 的 INSERT 严格模式
    -- 报 1364（QA !1372 P3）。VARCHAR(191) 的字面量默认两栈全版本合法，
    -- id 是 UUID(36)、时间戳 19 字符，长度足够；reconcile 已把 VARCHAR(191) 归一为 TEXT，
    -- 不影响 schema drift。
    id VARCHAR(191) NOT NULL DEFAULT '',
    user_id TEXT NOT NULL,                -- D105 第二批：grape_accounts.id（UUID TEXT）
    -- provider 值域三族（动态派生，非固定枚举；平台清单由平台卡驱动）：
    --   云凭据裸名:    huawei_cloud / codearts（settings.py 固定白名单）
    --   PAT:           <platform>_pat（gitcode_pat/github_pat/gitee_pat…，settings.py）
    --   OAuth 副本:    <platform>_oauth（gitcode_oauth/github_oauth…，refresh_oauth_token 迁移期双写）
    provider TEXT NOT NULL,
    -- A2 凭据类型（2026-11-13 对象模型归位）：provider 存纯平台名/纯凭据名，
    -- 类型独立成列——pat | oauth(deprecated) | cloud | api_key，''=未分类。
    -- 写入方向：新写一律带 kind；读取双读（新形态 → 旧复合键 provider=f"{p}_{kind}" 回退）。
    kind TEXT NOT NULL DEFAULT '',
    config_json MEDIUMTEXT NOT NULL,
    created_at VARCHAR(191) DEFAULT '',
    updated_at VARCHAR(191) DEFAULT '',
    -- Issue #6677：凭据级健康（上游 401/403 回流）。空值=未知，存量行不回填；
    -- 读取路径只读三列，不做上游探测。
    health VARCHAR(32),
    health_reason VARCHAR(255),
    checked_at VARCHAR(40),
    PRIMARY KEY (user_id, provider, kind)   -- upsert 语义键：一用户一平台一类型一条
)
"""

def _legacy_credential_key(provider: str, kind: str) -> str:
    return f"{provider}_{kind}" if kind else ""


def set_credential(user_id: "int | str", provider: str, config: dict, kind: str = "") -> bool:
    try:
        from src.domains.mgmt.auth.credential_crypto import encrypt
        from src.kernel.id_gen import uuid7_str
        plaintext = json.dumps(config, ensure_ascii=False)
        import time as _time
        now = _time.strftime("%Y-%m-%d %H:%M:%S", _time.gmtime())
        target = encrypt(plaintext)
        rows = [(uuid7_str(), user_id, provider, kind or "", target, now, now)]
        legacy = _legacy_credential_key(provider, kind)
        if legacy:
            rows.append((uuid7_str(), user_id, legacy, "", target, now, now))
        with db_lock:
            c = _mg_db.cursor()
            
            
            for row in rows:
                c.execute(
                    """INSERT INTO user_credentials (id, user_id, provider, kind, config_json, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?)
                       ON CONFLICT(user_id, provider, kind) DO UPDATE
                       SET config_json=excluded.config_json, updated_at=excluded.updated_at""",
                    row)
            if (kind or "") == "pat":
                
                
                c.execute(
                    "UPDATE user_credentials SET health='', health_reason='', checked_at='' "
                    "WHERE user_id=? AND (provider=? OR provider=?)",
                    (user_id, provider, legacy or f"{provider}_pat"))
            _mg_db.commit()
            if (kind or "") == "pat":
                try:
                    from src.domains.platform.public import on_pat_saved
                    on_pat_saved(str(user_id), str(provider))
                except Exception as _hook_err:
                    log.warning(f"platform-link hook (pat saved) skipped: {_hook_err}")
            return True
    except Exception as e:
        log.warning(f"Set credential failed: {e}")
        return False

def get_credentials(user_id: "int | str", include_unreadable: bool = False,
                    read_only: bool = False) -> list[dict]:
    result = []
    
    if read_only:
        from src.kernel.bulk_read import reader as _reader
        with _reader("mgmt") as c:
            c.execute("SELECT provider, COALESCE(kind,''), config_json, COALESCE(updated_at,'') "
                      "FROM user_credentials WHERE user_id=?", (user_id,))
            rows = c.fetchall()
    else:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("SELECT provider, COALESCE(kind,''), config_json, COALESCE(updated_at,'') "
                      "FROM user_credentials WHERE user_id=?", (user_id,))
            rows = c.fetchall()
    
    
    
    picked = {(str(p), str(k or "")): (str(u or ""), cfg) for p, k, cfg, u in rows}
    for (p, k), (upd, cfg_json) in list(picked.items()):
        if not k and (p.endswith("_pat") or p.endswith("_oauth")):
            base, tail = p.rsplit("_", 1)
            norm = picked.get((base, tail))
            if norm is None:
                continue  
            if norm[0] >= upd:
                picked.pop((p, k))                       
            else:
                picked[(base, tail)] = (upd, cfg_json)   
                picked.pop((p, k))
    for (p, k), (_upd, cfg_json) in picked.items():
        try:
            _err: dict = {}
            cfg = _load_credential_json(cfg_json, errors=_err) if cfg_json else {}
            entry = {"provider": p, "kind": k or "", "config": cfg}
            if _err:
                if not include_unreadable:
                    continue
                entry.update(_err)
            result.append(entry)
        except Exception:
            pass
    
    
    
    try:
        from src.domains.mgmt.auth.grape_account_db import get_user_identities_with_tokens
        
        for ident in get_user_identities_with_tokens(str(user_id), strict=True):
            provider = ident.get("provider", "")
            token = ident.get("access_token", "")
            if provider and token:
                result.append({"provider": provider, "config": {"token": token}})
    except Exception as e:
        log.warning(f"get_credentials: read external_identities failed "
                    f"(credential_unavailable: mgmt_read_failed): {e}")
    return result

def get_credential(user_id: "int | str", provider: str, kind: str = "",
                   diagnostics: "dict | None" = None,
                   read_only: bool = False) -> dict | None:
    cands = [(provider, kind or "", 0)]
    if kind:
        cands += [(f"{provider}_{kind}", "", 1), (provider, "", 2)]
    pick = None  
    if read_only:
        from src.kernel.bulk_read import reader
        with reader("mgmt") as c:
            for prov, k, prio in cands:
                c.execute("SELECT config_json, COALESCE(updated_at,'') FROM user_credentials "
                          "WHERE user_id=? AND provider=? AND COALESCE(kind,'')=?",
                          (user_id, prov, k))
                row = c.fetchone()
                if row and row[0]:
                    cand = (str(row[1] or ""), -prio, row[0])
                    if pick is None or cand[:2] > pick[:2]:
                        pick = cand
    else:
        with db_lock:
            c = _mg_db.cursor()
            try:
                for prov, k, prio in cands:
                    c.execute("SELECT config_json, COALESCE(updated_at,'') FROM user_credentials "
                              "WHERE user_id=? AND provider=? AND COALESCE(kind,'')=?",
                              (user_id, prov, k))
                    row = c.fetchone()
                    if row and row[0]:
                        cand = (str(row[1] or ""), -prio, row[0])
                        if pick is None or cand[:2] > pick[:2]:
                            pick = cand
            finally:
                c.close()
    if pick is None:
        return None
    _err: dict = {}
    cfg = _load_credential_json(pick[2], errors=_err)
    if _err and diagnostics is not None:
        diagnostics.update(_err)
    return cfg or None

def delete_credential(user_id: "int | str", provider: str, kind: str = "") -> bool:
    try:
        keys = [(provider, kind or "")]
        legacy = _legacy_credential_key(provider, kind)
        if legacy:
            keys.append((legacy, ""))
        with db_lock:
            c = _mg_db.cursor()
            deleted = False
            for prov, k in keys:
                c.execute("DELETE FROM user_credentials "
                          "WHERE user_id=? AND provider=? AND COALESCE(kind,'')=?",
                          (user_id, prov, k))
                deleted = deleted or c.rowcount > 0
            _mg_db.commit()
            if (kind or "") == "pat" and deleted:
                try:
                    from src.domains.platform.public import on_pat_deleted
                    on_pat_deleted(str(user_id), str(provider))
                except Exception as _hook_err:
                    log.warning(f"platform-link hook (pat deleted) skipped: {_hook_err}")
            return deleted
    except Exception as e:
        log.warning(f"Delete credential failed: {e}")
        return False

def backfill_credential_kind() -> dict:
    stats = {"pat": 0, "oauth": 0, "skipped": 0}
    try:
        from src.kernel.id_gen import uuid7_str
        with db_lock:
            c = _mg_db.cursor()
            c.execute("SELECT id, user_id, provider, COALESCE(kind,''), config_json "
                      "FROM user_credentials")
            rows = c.fetchall()
            for _row_id, user_id, provider, kind, cfg in rows:
                if kind:
                    continue
                target_provider, target_kind = provider, ""
                for suffix, k in (("_pat", "pat"), ("_oauth", "oauth")):
                    if provider.endswith(suffix):
                        base = provider[:-len(suffix)]
                        if base:
                            target_provider, target_kind = base, k
                        break
                if not target_kind:
                    continue  
                c.execute("SELECT 1 FROM user_credentials WHERE user_id=? AND provider=? "
                          "AND COALESCE(kind,'')=? LIMIT 1",
                          (user_id, target_provider, target_kind))
                if c.fetchone():
                    stats["skipped"] += 1
                    continue
                now = __import__("time").strftime("%Y-%m-%d %H:%M:%S",
                                                  __import__("time").gmtime())
                c.execute(
                    "INSERT INTO user_credentials (id, user_id, provider, kind, config_json, "
                    "created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                    (uuid7_str(), user_id, target_provider, target_kind, cfg, now, now))
                stats[target_kind] += 1
            _mg_db.commit()
        if any(stats.values()):
            log.info(f"credential kind backfill: {stats}")
        return stats
    except Exception as e:
        log.warning(f"backfill_credential_kind failed: {e}")
        try:
            _mg_db.rollback()      
        except Exception:
            pass
        raise  



_MANAGED_REPOS_DDL = """
CREATE TABLE IF NOT EXISTS managed_repos (
    repo_key TEXT PRIMARY KEY,             -- gitcode:owner/repo（跨平台全局唯一键）
    repo_owner TEXT NOT NULL,
    repo_name TEXT NOT NULL,
    full_name TEXT NOT NULL,               -- owner/repo（无前缀，兼容/展示）
    webhook_id INTEGER DEFAULT 0,
    dev_scene TEXT DEFAULT '',      -- 开发场景（仓库已应用场景时写入 scene_id；默认置空=未配置，issue-39 方案 B）
    analysis_branch TEXT DEFAULT '', -- 组织仓库地图分析使用的分支（关联仓库时选择；''=未设置）
    host_status TEXT DEFAULT '',     -- 托管状态（方案 F：''=完整 / bot_missing / webhook_missing / partial）
    host_step TEXT DEFAULT '',       -- Issue #2126: 托管失败步骤（invite_bot / create_webhook / ...）
    host_error TEXT DEFAULT '',      -- Issue #2126: 托管失败可读原因（不含 token/内部 URL）
    host_updated_at TEXT DEFAULT '', -- Issue #2126: host_status 最近更新时间
    bot_gitcode_token TEXT DEFAULT '',
    gitcode_webhook_token TEXT DEFAULT '',
    bot_username TEXT DEFAULT '',
    host_user_id TEXT DEFAULT '',         -- Issue #372: 路径 B 托管用户 ID（无全局 bot token 时；UUID TEXT，D105 后恒 str，''=未配置）
    webhook_secret TEXT DEFAULT '',       -- Issue #372: webhook 验证密钥（与 token 解耦）
    -- Issue #4241：托管/修复成功时实际注册到 VCS 的 hook 全路径（如
    -- https://grape.example.com/webhook/gitcode）。漂移判定基线：与当前权威
    -- get_webhook_url() 前缀不一致即 webhook_stale；存量行空值=unknown（不误报）。
    webhook_url TEXT DEFAULT '',
    is_org_repo INTEGER DEFAULT 0,         -- 组织自动 provisioning 的仓库；禁止解绑/迁移
    linked_by TEXT DEFAULT '',             -- 关联到组织的操作用户（D105 后 user id 恒 TEXT）
    linked_at TEXT DEFAULT '',             -- 关联时间
    -- Issue #3759：仓库级 VCS 存在性熔断台账（孤儿仓库卡的上游 4xx 熔断）。
    -- 事实源在仓库卡（多副本一致/重启不丢），runtime 进程经 mgmt.public 读写。
    vcs_status VARCHAR(255) NOT NULL DEFAULT '',         -- ''=未判定 / ok / vcs_missing
    vcs_missing_since VARCHAR(255) NOT NULL DEFAULT '',  -- 首次判定 vcs_missing 时间
    vcs_last_error_code VARCHAR(255) NOT NULL DEFAULT '',-- 最近一次永久失败状态码
    vcs_last_error_at VARCHAR(255) NOT NULL DEFAULT '',  -- 最近一次永久失败时间
    vcs_probe_result VARCHAR(255) NOT NULL DEFAULT '',   -- exists / missing / unknown
    vcs_probe_at VARCHAR(255) NOT NULL DEFAULT '',       -- 最近一次仓库级探测时间
    vcs_next_probe_at VARCHAR(255) NOT NULL DEFAULT '',  -- 退避后的下一次探测放行时间
    vcs_fail_count INTEGER NOT NULL DEFAULT 0,           -- 连续永久失败计数（退避档位）
    created_at TEXT DEFAULT (datetime('now'))
)
"""

_OAUTH_STATES_DDL = """
CREATE TABLE IF NOT EXISTS oauth_states (
    state TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    data_json MEDIUMTEXT DEFAULT '{}',
    expires REAL NOT NULL
)
"""



_USER_REPOS_DDL = """
CREATE TABLE IF NOT EXISTS user_repos (
    user_id INTEGER NOT NULL,
    repo_key TEXT NOT NULL,               -- gitcode:owner/repo（含平台前缀）
    owner TEXT DEFAULT '',
    name TEXT DEFAULT '',
    description TEXT DEFAULT '',
    role TEXT DEFAULT '',
    is_admin INTEGER DEFAULT 0,
    is_join INTEGER DEFAULT 0,            -- 该用户是否已「加入」该仓库（用户级状态）
    created_at TEXT DEFAULT '',           -- GitCode 仓库创建时间（同级内按新建时间倒序用）
    vcs_role TEXT DEFAULT '',             -- 上游 VCS 角色快照（admin/maintainer/developer/read/none）
    vcs_role_state TEXT DEFAULT '',       -- 快照三态：ok/denied/unknown/none
    vcs_role_at TEXT DEFAULT '',          -- 快照时间
    synced_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, repo_key)
)
"""





_USER_REPO_FAVORITES_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_user_repo_favorites (
    -- 关联以全局唯一标识为锚：主键 user_id 可能是 uuid7（TEXT），不能声明成 INTEGER——
    -- MySQL 会把 '2ec8bad0-…' 强转成 2，把 A 用户的关注写到 id=2 的 B 用户名下。
    user_id TEXT NOT NULL,
    repo_key TEXT NOT NULL,               -- 与 user_repos 同口径（含平台前缀）
    favorite_at TEXT NOT NULL DEFAULT '', -- UTC 'YYYY-MM-DD HH:MM:SS'
    PRIMARY KEY (user_id, repo_key)
)
"""

def _migrate_repo_key_tables():
    with db_lock:
        c = _mg_db.cursor()
        
        try:
            mr_cols = [r[1] for r in c.execute("PRAGMA table_info(managed_repos)").fetchall()]
            if "user_id" in mr_cols and "repo_key" not in mr_cols:
                c.execute("ALTER TABLE managed_repos RENAME TO managed_repos_legacy")
                c.execute(_MANAGED_REPOS_DDL.replace("CREATE TABLE IF NOT EXISTS", "CREATE TABLE"))
                
                def _agg_col(col):
                    return f"MAX(NULLIF({col},''))" if col in mr_cols else "''"
                bt = _agg_col("bot_gitcode_token")
                wt = _agg_col("gitcode_webhook_token")
                bu = _agg_col("bot_username")
                c.execute(
                    f"""INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name,
                               webhook_id, bot_gitcode_token, gitcode_webhook_token, bot_username, created_at)
                       SELECT 'gitcode:' || full_name, repo_owner, repo_name, full_name,
                              MAX(webhook_id), {bt}, {wt}, {bu}, MIN(created_at)
                       FROM managed_repos_legacy GROUP BY full_name""")
                legacy_pairs = c.execute(
                    "SELECT DISTINCT user_id, 'gitcode:' || full_name FROM managed_repos_legacy").fetchall()
                _mg_db.commit()
                try:
                    c.execute("DROP TABLE managed_repos_legacy")
                except Exception:
                    pass
                _mg_db.commit()
                if legacy_pairs:
                    try:
                        for uid, rk in legacy_pairs:
                            c.execute("UPDATE user_repos SET is_join=1 WHERE user_id=? AND repo_key=?", (uid, rk))
                        _mg_db.commit()
                    except Exception as e:
                        log.warning(f"Backfill user_repos.is_join failed: {e}")
        except Exception as e:
            log.warning(f"Migrate managed_repos failed: {e}")

        
        try:
            ur_cols = [r[1] for r in c.execute("PRAGMA table_info(user_repos)").fetchall()]
            if "full_name" in ur_cols and "repo_key" not in ur_cols:
                c.execute("ALTER TABLE user_repos RENAME TO user_repos_legacy")
                c.execute(_USER_REPOS_DDL.replace("CREATE TABLE IF NOT EXISTS", "CREATE TABLE"))
                def _ur_col(col):
                    return col if col in ur_cols else "''"
                _desc = _ur_col("description")
                _role = _ur_col("role")
                _isadmin = _ur_col("is_admin")
                _synced = _ur_col("synced_at")
                c.execute(
                    f"""INSERT INTO user_repos (user_id, repo_key, owner, name, description, role, is_admin, is_join, synced_at)
                       SELECT user_id, 'gitcode:' || full_name, owner, name, {_desc}, {_role}, {_isadmin}, 0, {_synced}
                       FROM user_repos_legacy""")
                try:
                    m_joined = c.execute(
                        "SELECT repo_key FROM managed_repos WHERE webhook_id>0 OR bot_username!=''").fetchall()
                    _mg_db.commit()
                    for (rk,) in m_joined:
                        c.execute("UPDATE user_repos SET is_join=1 WHERE repo_key=?", (rk,))
                    _mg_db.commit()
                except Exception:
                    pass
                try:
                    c.execute("DROP TABLE user_repos_legacy")
                except Exception:
                    pass
                _mg_db.commit()
            ur_cols2 = [r[1] for r in c.execute("PRAGMA table_info(user_repos)").fetchall()]
            if "is_join" not in ur_cols2:
                try:
                    c.execute("ALTER TABLE user_repos ADD COLUMN is_join INTEGER DEFAULT 0")
                    _mg_db.commit()
                except Exception:
                    pass
            if "created_at" not in ur_cols2:
                try:
                    c.execute("ALTER TABLE user_repos ADD COLUMN created_at TEXT DEFAULT ''")
                    _mg_db.commit()
                except Exception:
                    pass
        except Exception as e:
            log.warning(f"Migrate user_repos failed: {e}")

        
        
        
        _REPO_KEY_TABLES = (
            "events", "event_skipped", "devops_agent_session", "tasks",
            "chat_conversations", "chat_agent_session", "repo_im_group_binding",
        )
        for _tbl in _REPO_KEY_TABLES:
            try:
                _rk_cols = [r[1] for r in c.execute(f"PRAGMA table_info({_tbl})").fetchall()]
                if "repo_key" not in _rk_cols:
                    continue
                
                _pk = None
                for _ci in c.execute(f"PRAGMA table_info({_tbl})").fetchall():
                    if _ci[5] == 1:  
                        _pk = _ci[1]
                        break
                _uniq = None
                for _idx in c.execute(f"PRAGMA index_list({_tbl})").fetchall():
                    if _idx[2] == 1:  
                        _cols = [x[2] for x in c.execute(f"PRAGMA index_info({_idx[1]})").fetchall()]
                        if _cols and _cols[0] == "repo_key":
                            _uniq = True
                            break
                if _pk and (_uniq or _pk == "repo_key"):
                    
                    _rows = c.execute(
                        f"SELECT {_pk}, repo_key FROM {_tbl} WHERE repo_key!='' AND repo_key NOT LIKE '%:%'").fetchall()
                    for _rid, _rk in _rows:
                        _newk = "gitcode:" + _rk
                        _conflict = c.execute(
                            f"SELECT 1 FROM {_tbl} WHERE repo_key=? LIMIT 1", (_newk,)).fetchone()
                        if _conflict:
                            c.execute(f"DELETE FROM {_tbl} WHERE {_pk}=?", (_rid,))
                        else:
                            c.execute(f"UPDATE {_tbl} SET repo_key=? WHERE {_pk}=?", (_newk, _rid))
                    _mg_db.commit()
                else:
                    c.execute(
                        f"UPDATE {_tbl} SET repo_key='gitcode:'||repo_key "
                        f"WHERE repo_key!='' AND repo_key NOT LIKE '%:%'"
                    )
                    _mg_db.commit()
            except Exception as e:
                from src.kernel.db_errors import missing_schema
                if missing_schema(e):
                    log.debug(f"Migrate {_tbl} repo_key prefix skipped (no local table): {e}")
                else:
                    log.warning(f"Migrate {_tbl} repo_key prefix failed: {e}")
        
        
        try:
            
            
            from src.domains.runtime import public as _rt  
            _rt.exec_any("skill_repo_owner_prefix")
        except Exception as e:
            from src.kernel.db_errors import missing_schema
            if missing_schema(e):
                log.debug(f"Migrate skill repo_key prefix skipped (no local table): {e}")
            else:
                log.warning(f"Migrate skill repo_key prefix failed: {e}")

        
        try:
            for _leg in ("managed_repos_legacy", "user_repos_legacy"):
                _exists = c.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (_leg,)).fetchone()
                if _exists:
                    c.execute(f"DROP TABLE IF EXISTS {_leg}")
                    _mg_db.commit()
                    log.info(f"Migrate repo_key: dropped leftover {_leg}")
        except Exception as e:
            log.warning(f"Cleanup legacy repo tables failed: {e}")

        
        try:
            _mr_cols = [r[1] for r in c.execute("PRAGMA table_info(managed_repos)").fetchall()]
            if "dev_scene" not in _mr_cols:
                c.execute("ALTER TABLE managed_repos ADD COLUMN dev_scene TEXT DEFAULT 'default'")
                _mg_db.commit()
                log.info("Migrate repo_key: added managed_repos.dev_scene")
        except Exception as e:
            log.warning(f"Add managed_repos.dev_scene failed: {e}")

        
        try:
            _mr_cols = [r[1] for r in c.execute("PRAGMA table_info(managed_repos)").fetchall()]
            if "scene_recommend_config" not in _mr_cols:
                c.execute("ALTER TABLE managed_repos ADD COLUMN scene_recommend_config TEXT DEFAULT ''")
                _mg_db.commit()
                log.info("Migrate repo_key: added managed_repos.scene_recommend_config")
        except Exception as e:
            log.warning(f"Add managed_repos.scene_recommend_config failed: {e}")

def _cleanup_usage_log_retention() -> None:
    try:
        from src.kernel.persistence.credential_usage_log import (
            defer_startup_retention_cleanup)
        defer_startup_retention_cleanup()
    except Exception:
        pass


def _ensure_managed_repo_diagnostic_columns(conn) -> None:
    from src.kernel.ddl_safety import ensure_column
    c = conn.cursor()
    for _col in ("host_step", "host_error", "host_updated_at"):
        try:
            ensure_column(c, "managed_repos", _col, "TEXT DEFAULT ''")
        except Exception as _e:
            log.warning(f"managed_repos 补充诊断列失败 col={_col}: {_e}")


def init_db():
    with db_lock:
        
        
        
        
        from src.kernel import table_ownership as _own_tbl
        for _tbl, _ddl in (("user_credentials", _CREDENTIALS_DDL),
                           ("managed_repos", _MANAGED_REPOS_DDL),
                           ("oauth_states", _OAUTH_STATES_DDL)):
            if _own_tbl.should_skip(_tbl):
                log.info(f"[DDL_SKIP] `{_tbl}`: owner={_own_tbl.owner_of(_tbl)}，非本域进程不建表")
                continue
            db.execute(_ddl)
        
        
        
        
        _mr_is_view = False
        from src.kernel.session_manager import _is_mysql_backend as _mr_is_mysql
        if _mr_is_mysql():
            try:
                _row = _mg_db.cursor().execute(
                    "SELECT TABLE_TYPE FROM information_schema.tables "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='managed_repos'").fetchone()
                _mr_is_view = bool(_row and str(_row[0]).upper() == "VIEW")
            except Exception:
                pass
        if not _mr_is_view and not _own_tbl.should_skip("managed_repos"):
            _ensure_managed_repo_diagnostic_columns(db)
        
        
        
        from src.domains.mgmt.user.legacy_column_migrations import run as _legacy_migrations
        _legacy_migrations()
        from src.domains.mgmt.user.credentials_backfill_n1 import run as _n1_backfill
        _n1_backfill()
        
        _migrate_repo_key_tables()
        
        
        
        
        
        
        try:
            from src.kernel.mysql_compat import get_db_backend as _get_be
            _is_mysql = _get_be() == "mysql"
            while True:
                if _is_mysql:
                    
                    
                    db.execute("""
                        DELETE FROM user_credentials WHERE user_id IN (
                            SELECT user_id FROM (
                                SELECT uc.user_id FROM user_credentials uc
                                LEFT JOIN grape_accounts ga ON uc.user_id = ga.id
                                WHERE ga.id IS NULL
                                LIMIT 100
                            ) AS __to_delete
                        )
                    """)
                else:
                    
                    db.execute("""
                        DELETE FROM user_credentials WHERE user_id NOT IN (SELECT id FROM grape_accounts)
                    """)
                _mg_db.commit()
                
                if _is_mysql:
                    c = _mg_db.cursor()
                    c.execute("""
                        SELECT COUNT(*) FROM user_credentials uc
                        LEFT JOIN grape_accounts ga ON uc.user_id = ga.id
                        WHERE ga.id IS NULL
                    """)
                    _remaining = c.fetchone()[0]
                    if _remaining == 0:
                        break
                else:
                    break
            _mg_db.commit()
        except Exception:
            pass
        try:
            db.execute("ALTER TABLE managed_repos ADD COLUMN is_admin INTEGER DEFAULT 0")
        except Exception:
            pass
        try:
            db.execute("ALTER TABLE managed_repos ADD COLUMN bot_gitcode_token TEXT DEFAULT ''")
        except Exception:
            pass
        try:
            db.execute("ALTER TABLE managed_repos ADD COLUMN gitcode_webhook_token TEXT DEFAULT ''")
        except Exception:
            pass
        try:
            db.execute("ALTER TABLE managed_repos ADD COLUMN bot_username TEXT DEFAULT ''")
        except Exception:
            pass
        
        try:
            db.execute("ALTER TABLE managed_repos ADD COLUMN host_user_id INTEGER DEFAULT 0")
        except Exception:
            pass
        try:
            db.execute("ALTER TABLE managed_repos ADD COLUMN webhook_secret TEXT DEFAULT ''")
        except Exception:
            pass
        
        try:
            db.execute("ALTER TABLE managed_repos ADD COLUMN bot_token_status TEXT DEFAULT ''")
        except Exception:
            pass
        
        try:
            db.execute("ALTER TABLE managed_repos ADD COLUMN host_vcs_username TEXT DEFAULT ''")
        except Exception:
            pass
        _mg_db.commit()
    _cleanup_expired_oauth_states()
    
    try:
        cleanup_expired_exchange_codes()
    except Exception:
        pass
    _cleanup_usage_log_retention()

SKILL_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))), "skills", "custom")

def ensure_skill_dir(user_id: int, skill_name: str) -> str:
    path = os.path.join(SKILL_DIR, str(user_id), skill_name)
    os.makedirs(path, exist_ok=True)
    return path

def ensure_repo_skill_dir(repo_key: str, skill_name: str) -> str:
    from src.kernel.repo_key import from_repo_key
    path = os.path.join(os.path.dirname(SKILL_DIR), "repo", from_repo_key(repo_key), skill_name)
    os.makedirs(path, exist_ok=True)
    return path

def get_skill_by_id(skill_id, *, raise_on_error: bool = False) -> dict | None:
    if not skill_id:
        return None
    try:
        
        
        from src.domains.runtime import public as _rt  
        with db_lock:
            row = _rt.read_one_any("skill_row_by_id", (int(skill_id),))
        if not row:
            return None
        return {
            "id": row[0], "skill_name": row[1], "display_name": row[2] or row[1],
            "description": row[3] or "", "agent_type": row[4] or "",
            "skill_path": row[5] or row[1], "file_path": row[6] or "",
            "scope": row[7] or "official", "owner_id": row[8] or "",
            "content_hash": row[9] or "",
        }
    except Exception as e:
        if raise_on_error:
            raise
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            
            log.debug(f"get_skill_by_id skipped (no local table): {e}")
        else:
            log.warning(f"get_skill_by_id failed: {e}")
        return None

def get_skill_content_hash(skill_name: str, scope: str = "official") -> tuple[int, str, str]:
    import os as _os
    try:
        from src.domains.runtime import public as _rt  
        with db_lock:
            row = _rt.read_one_any("skill_by_name_scope", (skill_name, scope or "official"))
        if not row:
            return (0, "", "")
        return (row[0], row[1] or "", row[2] or "")
    except Exception as e:
        log.warning(f"get_skill_content_hash failed: {e}")
        return (0, "", "")

def get_skill_hash_by_key(skill_name: str, scope: str, owner_id: str = "") -> tuple[int, str, str, int]:
    try:
        from src.domains.runtime import public as _rt  
        with db_lock:
            row = _rt.read_one_any(
                "skill_hash_by_key",
                (skill_name, scope or "official", owner_id or ""))
        if not row:
            return (0, "", "", 0)
        return (row[0], row[1] or "", row[2] or "", row[3] if row[3] is not None else 1)
    except Exception as e:
        log.warning(f"get_skill_hash_by_key failed: {e}")
        return (0, "", "", 0)

def get_skill_hash_by_id(skill_id: int) -> tuple[int, str, str, int]:
    try:
        from src.domains.runtime import public as _rt  
        with db_lock:
            row = _rt.read_one_any("skill_hash_by_id", (skill_id,))
        if not row:
            return (0, "", "", 0)
        return (row[0], row[1] or "", row[2] or "", row[3] if row[3] is not None else 1)
    except Exception as e:
        log.warning(f"get_skill_hash_by_id failed: {e}")
        return (0, "", "", 0)

def get_skill_hashes_by_name_scope(skill_name: str, scope: str) -> list[tuple[str, str]]:
    try:
        from src.domains.runtime import public as _rt  
        with db_lock:
            rows = _rt.read_all_any("skill_hashes_by_name_scope",
                                    (skill_name, scope or "official"))
        return [(r[0] or "", r[1] or "") for r in rows]
    except Exception as e:
        log.warning(f"get_skill_hashes_by_name_scope failed: {e}")
        return []

def update_skill_content_hash(skill_id: int, content_hash: str, file_path: str = "") -> bool:
    try:
        
        from src.kernel.domain_read import runtime_lib as _rt_lib_sch
        from src.kernel import cross_write as _xw_sch
        _sch_n: dict = {}
        _sch_done = False
        _rt_sch = _rt_lib_sch(foreign_only=True)
        if _rt_sch is not None:
            _rt_sch_ok = _rt_sch

            def _apply_sch() -> None:
                _sch_n["n"] = _rt_sch_ok.update_skill_content(int(skill_id), content_hash, file_path)

            _sch_done = _xw_sch.submit_if_lib(
                _rt_sch_ok, "runtime", "skill_content_update",
                f"skill-content:{skill_id}:{(content_hash or '')[:12]}",
                {"skill_id": int(skill_id), "content_hash": content_hash, "file_path": file_path},
                _apply_sch, log)
        if _sch_done:
            return int(_sch_n.get("n") or 0) > 0
        from src.domains.runtime import public as _rt_sch_any  
        with db_lock:
            if file_path:
                _n_upd = _rt_sch_any.exec_any(
                    "skill_update_content_hash", (content_hash, file_path, skill_id))
            else:
                _n_upd = _rt_sch_any.exec_any(
                    "skill_update_content_hash_only", (content_hash, skill_id))
            _mg_db.commit()
            return _n_upd > 0
    except Exception as e:
        log.warning(f"update_skill_content_hash failed: {e}")
        return False

def resolve_skill_id(skill_name: str, owner_id: str = "",
                     repo_key: str = "", user_id: str | int = "",
                     allow_user: bool = False) -> int:
    if not skill_name:
        return 0
    
    if owner_id and not repo_key:
        repo_key = owner_id
    if user_id:
        user_id = str(user_id)
    try:
        from src.domains.runtime import public as _rt  
        with db_lock:
            if user_id and allow_user:
                row = _rt.read_one_any("skill_id_user_owner", (skill_name, user_id))
                if row:
                    log.info(f"resolve_skill_id: '{skill_name}' hit user scope (owner={user_id})")
                    return row[0]
            if repo_key:
                row = _rt.read_one_any("skill_id_repo_owner", (skill_name, repo_key))
                if row:
                    log.info(f"resolve_skill_id: '{skill_name}' hit repo scope (owner={repo_key})")
                    return row[0]
            row = _rt.read_one_any("skill_id_official", (skill_name,))
            if row:
                return row[0]
    except Exception as e:
        log.warning(f"resolve_skill_id failed: {e}")
    return 0


class SkillDispatchBindingError(Exception):
    retryable = True
    error_code = "SKILL_BINDING_MISMATCH"

    def __init__(self, *, binding_name: str, skill_id: int,
                 row_skill_name: str, package_root: str, obs_key: str = ""):
        self.binding_name = binding_name or ""
        self.skill_id = int(skill_id or 0)
        self.row_skill_name = row_skill_name or ""
        self.package_root = package_root or ""
        self.obs_key = obs_key or ""
        super().__init__(
            f"skill binding mismatch: name={self.binding_name!r} "
            f"id={self.skill_id} obs_key={self.obs_key!r} "
            f"(row_skill_name={self.row_skill_name!r} "
            f"package_root={self.package_root!r})")


def resolve_skill_dispatch(skill_name: str, skill_id: int = 0,
                           repo_key: str = "", user_id: str | int = "",
                           scene_id: str = "", node_tag: str = "",
                           agent_type: str = "",
                           allow_user: bool = False) -> dict:
    out = {"skill_id": 0, "skill_name": skill_name or "",
           "skill_path": skill_name or "", "degraded": False, "skill": None,
           "role_mismatch": False, "skill_source": "",
           "scope": "", "owner_id": ""}
    if not skill_name and not skill_id:
        return out
    if skill_id:
        row = get_skill_by_id(skill_id)
        if row:
            _name = row.get("skill_name") or skill_name or ""
            
            
            
            
            
            if skill_name and skill_name != _name:
                raise SkillDispatchBindingError(
                    binding_name=skill_name, skill_id=skill_id,
                    row_skill_name=_name, package_root=_name,
                    obs_key=row.get("file_path") or "")
            out.update(skill_id=int(skill_id), skill_name=_name,
                       skill_path=row.get("skill_path") or _name, skill=row,
                       skill_source="skill_id",
                       scope=row.get("scope") or "",
                       owner_id=row.get("owner_id") or "")
            _role = (row.get("agent_type") or "").strip().lower()
            if agent_type and _role and _role != agent_type.strip().lower():
                out["role_mismatch"] = True
                log.warning(f"resolve_skill_dispatch: skill agent_type mismatch "
                            f"skill={_name} skill_role={_role} node_role={agent_type} "
                            f"(scene={scene_id or '-'} node={node_tag or '-'}, warn only)")
            return out
        log.warning(
            f"resolve_skill_dispatch: skill_id={skill_id} invalid/inactive "
            f"(scene={scene_id or '-'} node={node_tag or '-'} "
            f"skill_name='{skill_name or ''}'), degrade to name resolution")
    elif skill_name:
        log.warning(
            f"resolve_skill_dispatch: node without skill_id "
            f"(scene={scene_id or '-'} node={node_tag or '-'} "
            f"skill_name='{skill_name}'), degrade to name resolution "
            f"(repo→official, skill_source=name_degraded)")
    
    
    
    sid = resolve_skill_id(skill_name, repo_key=repo_key,
                           user_id=user_id if allow_user else "",
                           allow_user=allow_user)
    if sid:
        out["skill_id"] = int(sid)
        out["degraded"] = True
        out["skill_source"] = "name_degraded"
        out["degrade_reason"] = (
            f"节点未绑定有效 skill_id，按名解析到 skill_id={int(sid)}（repo→official）")
        row = get_skill_by_id(sid)
        out["skill"] = row
        if row:
            out["skill_name"] = row.get("skill_name") or skill_name
            out["skill_path"] = row.get("skill_path") or out["skill_name"]
            out["scope"] = row.get("scope") or ""
            out["owner_id"] = row.get("owner_id") or ""
            _role = (row.get("agent_type") or "").strip().lower()
            if agent_type and _role and _role != agent_type.strip().lower():
                out["role_mismatch"] = True
                log.warning(f"resolve_skill_dispatch: skill agent_type mismatch (name path) "
                            f"skill={out['skill_name']} skill_role={_role} node_role={agent_type} "
                            f"(scene={scene_id or '-'} node={node_tag or '-'}, warn only)")
    else:
        
        
        
        out["degraded"] = True
        out["skill_source"] = "unresolved"
        out["degrade_reason"] = (
            f"技能 '{skill_name}' 在技能表（repo→official）中不存在，节点绑定无法解析")
        log.warning(
            f"resolve_skill_dispatch: unresolved skill (scene={scene_id or '-'} "
            f"node={node_tag or '-'} role={agent_type or '-'} "
            f"skill_name='{skill_name}' skill_id={out.get('skill_id') or 0}), "
            f"dispatch degrades with reason instead of falling back silently")
    return out

def get_skill_scope_info(skill_name: str, repo_key: str = "",
                         *, raise_on_error: bool = False) -> dict:
    info = {"found": False, "matched": False, "scope": "", "skill_id": 0, "owner_id": ""}
    if not skill_name:
        return info
    try:
        from src.domains.runtime import public as _rt  
        with db_lock:
            if repo_key:
                row = _rt.read_one_any("skill_scope_repo_owner", (skill_name, repo_key))
                if row:
                    info.update(found=True, matched=True, scope="repo",
                                skill_id=row[0], owner_id=row[1] or "")
                    return info
            row = _rt.read_one_any("skill_scope_official", (skill_name,))
            if row:
                info.update(found=True, matched=True, scope="official",
                            skill_id=row[0], owner_id="")
                return info
            row = _rt.read_one_any("skill_scope_user_any", (skill_name,))
            if row:
                info.update(found=True, matched=False, scope="user",
                            skill_id=row[0], owner_id=row[1] or "")
                return info
    except Exception as e:
        if raise_on_error:
            raise
        log.warning(f"get_skill_scope_info failed: {e}")
    return info

def get_skill_path(skill_id) -> str:
    skill = get_skill_by_id(skill_id)
    if not skill:
        return ""
    from src.kernel.config import SKILLS_DIR
    sp = skill.get("skill_path") or skill.get("skill_name") or ""
    if skill.get("scope") == "user":
        return os.path.join(SKILL_DIR, str(skill.get("owner_id") or ""), sp, "SKILL.md")
    if skill.get("scope") == "repo":
        from src.kernel.repo_key import from_repo_key
        return os.path.join(SKILLS_DIR, "repo", from_repo_key(skill.get("owner_id") or ""), sp, "SKILL.md")
    
    
    from src.kernel.config import resolve_official_skill_path
    resolved = resolve_official_skill_path(skill.get("skill_name") or sp)
    if resolved:
        return resolved
    return os.path.join(SKILLS_DIR, sp, "SKILL.md")

def get_skill_object_key(skill_id) -> str:
    skill = get_skill_by_id(skill_id)
    if not skill:
        return ""
    fp = (skill.get("file_path") or "").strip()
    
    if fp:
        return fp
    
    sp = (skill.get("skill_path") or "").strip()
    if "/skills/" in sp and sp.endswith(".zip"):
        return sp
    return ""

def get_skill_current_version(skill_id) -> int:
    return 0

def upsert_skill_obs(scope: str, owner: str, skill_name: str, agent_type: str,
                     description: str, object_key: str, created_by: str = "",
                     category_id: int = 0, content_hash: str = "",
                     display_name: str | None = None) -> int | None:
    try:
        from src.domains.runtime import public as _rt  
        with db_lock:
            row = _rt.read_one_any(
                "skill_id_by_owner_scope",
                (skill_name, "repo" if scope == "repo" else "user", owner))
            if row:
                
                
                _incoming_name = (display_name or "").strip() if display_name is not None else ""
                if _incoming_name:
                    _target_name = _incoming_name
                else:
                    
                    
                    _current_name = "" if (len(row) <= 1 or row[1] is None) else str(row[1])
                    _target_name = _current_name if _current_name.strip() else skill_name
                
                from src.kernel.domain_read import runtime_lib as _rt_lib_uso
                from src.kernel import cross_write as _xw_uso
                _uso_done = False
                _rt_uso = _rt_lib_uso(foreign_only=True)
                if _rt_uso is not None:
                    _rt_uso_ok = _rt_uso
                    _uso_done = _xw_uso.submit_if_lib(
                        _rt_uso_ok, "runtime", "skill_obs_update",
                        f"skill-obs:{row[0]}:{(content_hash or '')[:12]}",
                        {"skill_id": int(row[0]), "object_key": object_key,
                         "display_name": _target_name, "agent_type": agent_type or "",
                         "description": description or "", "category_id": category_id,
                         "updated_by": created_by or "", "content_hash": content_hash or ""},
                        lambda: _rt_uso_ok.update_skill_obs(
                            int(row[0]), object_key, _target_name, agent_type or "",
                            description or "", category_id, created_by or "",
                            content_hash or ""), log)
                if not _uso_done:
                    _rt.exec_any(
                        "skill_obs_update",
                        (object_key, _target_name, agent_type or "", description or "",
                         category_id, created_by or "", content_hash or "", row[0]))
                _mg_db.commit()
                return int(row[0])
            
            from src.kernel.domain_read import runtime_lib as _rt_lib_usi
            from src.kernel import cross_write as _xw_usi
            _usi_out: dict = {}
            _usi_done = False
            _rt_usi = _rt_lib_usi(foreign_only=True)
            if _rt_usi is not None:
                _rt_usi_ok = _rt_usi

                def _apply_usi() -> None:
                    _usi_out["id"] = _rt_usi_ok.insert_skill(
                        skill_name, (display_name or "").strip() or skill_name,
                        description or "", agent_type or "",
                        object_key, scope, owner, created_by or "", created_by or "",
                        category_id, content_hash or "")

                _usi_done = _xw_usi.submit_if_lib(
                    _rt_usi_ok, "runtime", "skill_obs_insert",
                    f"skill-obs-new:{skill_name}:{scope}:{owner}:{(content_hash or '')[:12]}",
                    {"skill_name": skill_name, "description": description or "",
                     "agent_type": agent_type or "", "file_path": object_key, "scope": scope,
                     "owner_id": owner, "created_by": created_by or "",
                     "category_id": category_id, "content_hash": content_hash or ""},
                    _apply_usi, log)
            if _usi_done:
                _mg_db.commit()
                return int(_usi_out.get("id") or 0)
            _rt.exec_any(
                "skill_obs_insert",
                (skill_name, (display_name or "").strip() or skill_name, description or "",
                 agent_type or "", object_key, scope, owner, created_by or "",
                 created_by or "", category_id, content_hash or ""))
            _mg_db.commit()
            _new = _rt.read_one_any(
                "skill_id_by_owner_scope",
                (skill_name, "repo" if scope == "repo" else "user", owner))
            return int(_new[0]) if _new else 0
    except Exception as e:
        log.warning(f"upsert_skill_obs failed: {e}")
        return None

def create_skill(user_id: int, skill_name: str, agent_type: str = "", description: str = "",
                 parent_agent_type: str = "", scope: str = "user", owner_id: str = "",
                 created_by: str = "") -> bool:
    try:
        with db_lock:
            cb = created_by or str(user_id)
            
            from src.kernel.domain_read import runtime_lib as _rt_lib_csk
            from src.kernel import cross_write as _xw_csk
            _csk_done = False
            _csk_owner = (owner_id or str(user_id)) if scope == "repo" else str(user_id)
            _rt_csk = _rt_lib_csk(foreign_only=True)
            if _rt_csk is not None:
                _rt_csk_ok = _rt_csk
                _csk_done = _xw_csk.submit_if_lib(
                    _rt_csk_ok, "runtime", "skill_row_create",
                    f"skill-create:{skill_name}:{scope}:{_csk_owner}",
                    {"skill_name": skill_name, "description": description,
                     "agent_type": agent_type, "scope": scope, "owner_id": _csk_owner,
                     "created_by": cb},
                    lambda: _rt_csk_ok.create_skill_row(skill_name, description, agent_type,
                                                        scope, _csk_owner, cb), log)
            if not _csk_done:
                from src.domains.runtime import public as _rt_csk_any  
                _rt_csk_any.exec_any(
                    "skill_row_create_ignore",
                    (skill_name, skill_name, description, agent_type, skill_name,
                     scope, _csk_owner, cb, cb))
            _mg_db.commit()
            if scope == "repo":
                ensure_repo_skill_dir(owner_id or str(user_id), skill_name)
            else:
                ensure_skill_dir(user_id, skill_name)
            return True
    except Exception as e:
        log.warning(f"Create skill failed: {e}")
        return False

def delete_skill(user_id: int, skill_name: str, scope: str = "user", owner_id: str = "") -> bool:
    try:
        with db_lock:
            c = _mg_db.cursor()
            
            from src.kernel.domain_read import runtime_lib as _rt_lib_dsk
            from src.kernel import cross_write as _xw_dsk
            _dsk_n: dict = {}
            _dsk_done = False
            _dsk_owner = (owner_id or str(user_id)) if scope == "repo" else str(user_id)
            _rt_dsk = _rt_lib_dsk(foreign_only=True)
            if _rt_dsk is not None:
                _rt_dsk_ok = _rt_dsk

                def _apply_dsk() -> None:
                    _dsk_n["n"] = _rt_dsk_ok.delete_skill_row(skill_name, scope, _dsk_owner)

                _dsk_done = _xw_dsk.submit_if_lib(
                    _rt_dsk_ok, "runtime", "skill_row_delete",
                    f"skill-del:{skill_name}:{scope}:{_dsk_owner}",
                    {"skill_name": skill_name, "scope": scope, "owner_id": _dsk_owner},
                    _apply_dsk, log)
            if _dsk_done:
                deleted = int(_dsk_n.get("n") or 0) > 0
            else:
                
                _dsk_scope = "repo" if scope == "repo" else "user"
                _dsk_target = (owner_id or str(user_id)) if scope == "repo" else str(user_id)
                deleted = _rt.exec_any("skill_delete_by_owner_scope",
                                       (skill_name, _dsk_scope, _dsk_target)) > 0
            _mg_db.commit()
            
            import shutil
            if scope == "repo":
                from src.kernel.repo_key import from_repo_key
                path = os.path.join(os.path.dirname(SKILL_DIR), "repo", from_repo_key(owner_id or str(user_id)), skill_name)
            else:
                path = os.path.join(SKILL_DIR, str(user_id), skill_name)
            if os.path.exists(path):
                shutil.rmtree(path)
            return deleted
    except Exception as e:
        log.warning(f"Delete skill failed: {e}")
        return False

def list_skills(user_id: int) -> list[dict]:
    
    rows = _rt.read_all_any("skills_user_by_owner", (str(user_id),))
    return [{"id": r[0], "skill_name": r[1], "agent_type": r[2] or "", "description": r[3] or "", "scope": r[4], "owner_id": r[5], "file_path": r[6] or "", "category_id": r[7] or 0, "created_at": ""} for r in rows]

def save_skill_md(user_id: int, skill_name: str, content: str) -> bool:
    try:
        path = os.path.join(ensure_skill_dir(user_id, skill_name), "SKILL.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return True
    except Exception as e:
        log.warning(f"Save SKILL.md failed: {e}")
        return False

def get_skill_md(user_id: int, skill_name: str) -> str | None:
    base = os.path.join(SKILL_DIR, str(user_id), skill_name)
    for name in ("SKILL.md", "skill.md", "Skill.md"):
        path = os.path.join(base, name)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return f.read()
    return None

def add_managed_repo(repo_key: str, repo_owner: str, repo_name: str,
                     webhook_id: "int | None" = None,
                     bot_gitcode_token: str = "", gitcode_webhook_token: str = "",
                     bot_username: "str | None" = None, dev_scene: "str | None" = None,
                     github_webhook_token: str = "", bot_github_token: str = "",
                     org_id: str = "", host_user_id: str = "", webhook_secret: str = "",
                     webhook_url: str = "", **extra_cols) -> bool:
    from src.kernel.repo_key import to_repo_key, from_repo_key
    repo_key = to_repo_key(repo_key)
    full_name = from_repo_key(repo_key)
    
    
    
    _path_slug = full_name.rpartition("/")[2]
    if _path_slug:
        repo_name = _path_slug
    
    org_id = "" if org_id in (None, "", 0, "0") else str(org_id)
    
    
    
    
    import re as _re_amr
    _extra = {}
    for _k, _v in (extra_cols or {}).items():
        if not _re_amr.match(r'^[a-z_]+$', _k or ""):
            log.warning(f"add_managed_repo: illegal extra column {_k!r}, rejected")
            raise ValueError(f"add_managed_repo: illegal extra column {_k!r}")
        _extra[_k] = _v
    
    
    
    
    
    
    
    _CRED_COLS = ("bot_gitcode_token", "gitcode_webhook_token",
                  "bot_github_token", "github_webhook_token",
                  "bot_gitee_token", "gitee_webhook_token",
                  "bot_gitlab_token", "gitlab_webhook_token")
    
    
    
    
    
    _LOGICAL_CRED_KEYS = ("bot", "webhook")

    _secret_before = ""
    _final_secret = str(webhook_secret or "")

    def _cred_type_of(_key: str) -> str:
        
        if _key == "bot" or _key.startswith("bot_"):
            return "bot"
        return "webhook"

    _cred_writes = []
    for _k in list(_extra.keys()):
        if _k in _CRED_COLS or _k in _LOGICAL_CRED_KEYS:
            _cred_writes.append((_k, _extra.pop(_k) or ""))
    for _k, _v in (("bot_gitcode_token", bot_gitcode_token),
                   ("gitcode_webhook_token", gitcode_webhook_token),
                   ("bot_github_token", bot_github_token),
                   ("github_webhook_token", github_webhook_token)):
        if _v:
            _cred_writes.append((_k, _v))
    
    
    
    
    _bad_ct = [k for k, _ in _cred_writes if k not in _CRED_COLS and k not in _LOGICAL_CRED_KEYS]
    _bad_ct += [k for k in _extra if k.endswith("_pat")]
    _bad_ct = sorted(set(_bad_ct))
    if _bad_ct:
        raise ValueError(
            f"grape_t_repo_credentials cred_type 越界（bot 级专属，禁 *_pat）: {_bad_ct}——"
            f"用户 PAT 请走 set_credential(user_id, '<p>_pat')；新增 bot 类型须改 "
            f"_CRED_COLS 并走契约评审")
    
    
    _enc_secret_param = _encode_webhook_secret(webhook_secret) if webhook_secret else ""
    try:
        with db_lock:
            c = _mg_db.cursor()
            
            
            
            
            c.execute(
                "SELECT host_user_id, webhook_secret, bot_gitcode_token, bot_github_token, "
                "COALESCE(org_id, ''), COALESCE(webhook_id, 0), "
                "COALESCE(dev_scene, ''), COALESCE(bot_username, '') "
                "FROM managed_repos WHERE repo_key=?", (repo_key,))
            existing = c.fetchone()
            if existing:
                _secret_before = str(existing[1] or "")
                
                
                _hook_id_final = (int(existing[5] or 0) if webhook_id is None
                                  else int(webhook_id or 0))
                _dev_scene_final = (str(existing[6] or "") if dev_scene is None
                                    else (dev_scene or ""))
                _bot_username_final = (str(existing[7] or "") if bot_username is None
                                       else (bot_username or ""))
                
                _existing_host = existing[0] or ""
                
                
                
                if str(host_user_id or "") not in ("", "0"):
                    _final_host = host_user_id
                elif bot_gitcode_token or bot_github_token:
                    
                    _final_host = ""
                else:
                    
                    _final_host = _existing_host
                
                
                _final_secret = (_enc_secret_param if webhook_secret
                                 else (existing[1] or ""))
                
                _final_org = org_id if org_id else str(existing[4] or "")
                
                
                
                _extra_set, _extra_vals, _extra_cols_sql = {}, [], []
                if _extra:
                    try:
                        _ex_row = c.execute(
                            f"SELECT {', '.join(_extra.keys())} FROM managed_repos WHERE repo_key=?",
                            (repo_key,)).fetchone()
                    except Exception:
                        _ex_row = None
                    _ex_existing = dict(zip(_extra.keys(), _ex_row or ()))
                    for _k, _v in _extra.items():
                        _final_v = _v if _v else (_ex_existing.get(_k) or "")
                        _extra_set[_k] = _final_v
                        _extra_cols_sql.append(f"{_k}=?")
                        _extra_vals.append(_final_v)
                try:
                    c.execute(
                        "UPDATE managed_repos SET repo_owner=?, repo_name=?, full_name=?, webhook_id=?, dev_scene=?, "
                        "bot_username=?, org_id=?, host_user_id=?, webhook_secret=?"
                        f"{', ' + ', '.join(_extra_cols_sql) if _extra_cols_sql else ''} WHERE repo_key=?",
                        (repo_owner, repo_name, full_name, _hook_id_final, _dev_scene_final,
                         _bot_username_final, _final_org, _final_host, _final_secret,
                         *_extra_vals, repo_key))
                except Exception:
                    
                    
                    _final_secret = _secret_before
                    c.execute(
                        "UPDATE managed_repos SET repo_owner=?, repo_name=?, full_name=?, webhook_id=?, dev_scene=?, "
                        "bot_username=?, org_id=? WHERE repo_key=?",
                        (repo_owner, repo_name, full_name, _hook_id_final, _dev_scene_final,
                         _bot_username_final, _final_org, repo_key))
            else:
                
                
                _hook_id_insert = 0 if webhook_id is None else int(webhook_id or 0)
                _dev_scene_insert = "" if dev_scene is None else (dev_scene or "")
                _bot_username_insert = "" if bot_username is None else (bot_username or "")
                try:
                    c.execute(
                        "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, webhook_id, dev_scene, bot_gitcode_token, gitcode_webhook_token, bot_username, github_webhook_token, bot_github_token, org_id, host_user_id, webhook_secret"
                        f"{', ' + ', '.join(_extra.keys()) if _extra else ''}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?"
                        f"{', ' + ', '.join(['?'] * len(_extra)) if _extra else ''})",
                        (repo_key, repo_owner, repo_name, full_name, _hook_id_insert, _dev_scene_insert, "", "", _bot_username_insert, "", "", org_id, host_user_id, _enc_secret_param, *(_extra.values())))
                except Exception:
                    
                    _final_secret = _secret_before
                    c.execute(
                        "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, webhook_id, dev_scene, bot_gitcode_token, gitcode_webhook_token, bot_username, github_webhook_token, bot_github_token, org_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (repo_key, repo_owner, repo_name, full_name, _hook_id_insert, _dev_scene_insert, "", "", _bot_username_insert, "", "", org_id))
            
            
            if webhook_url:
                try:
                    c.execute("UPDATE managed_repos SET webhook_url=? WHERE repo_key=?",
                              ((webhook_url or "").strip(), repo_key))
                except Exception as _wu_e:
                    log.warning(f"add_managed_repo: webhook_url write skipped ({_wu_e})")
            
            
            
            for _k, _cv in _cred_writes:
                _upsert_repo_credential(c, repo_key, _cred_type_of(_k), _cv)
            
            
            
            
            
            
            if _cred_writes:
                try:
                    _mr_cols = {r[1] for r in c.execute("PRAGMA table_info(managed_repos)").fetchall()}
                    from src.kernel.repo_key import parse_repo_key as _prk_amr
                    _provider = _prk_amr(repo_key)[0]
                    _written_types = {_cred_type_of(_k) for _k, _ in _cred_writes}
                    _blank_cols = []
                    if "bot" in _written_types and f"bot_{_provider}_token" in _mr_cols:
                        _blank_cols.append(f"bot_{_provider}_token")
                    if "webhook" in _written_types and f"{_provider}_webhook_token" in _mr_cols:
                        _blank_cols.append(f"{_provider}_webhook_token")
                    if _blank_cols:
                        c.execute(
                            "UPDATE managed_repos SET "
                            + ", ".join(f"{_b}=''" for _b in _blank_cols)
                            + " WHERE repo_key=?", (repo_key,))
                except Exception as _be:
                    
                    log.warning(f"add_managed_repo: legacy column blank-out skipped ({_be})")
            _mg_db.commit()
        
        
        
        
        
        
        
        
        _secret_before_plain = _decode_webhook_secret(_secret_before, repo_key=repo_key)
        _secret_after_plain = _decode_webhook_secret(_final_secret, repo_key=repo_key)
        _audit_managed_secret_change(repo_key, _secret_before_plain, _secret_after_plain)
        return True
    except Exception as e:
        
        
        log.warning(f"Add managed repo failed: {e}")
        raise

def set_repo_scene(repo_key: str, scene_id: str) -> str:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    _warning = ""
    if scene_id:
        try:
            from src.domains.mgmt.pipeline_config import scene_pool_binding_warning
            _warning = scene_pool_binding_warning(scene_id, repo_key) or ""
        except Exception as e:
            log.warning(f"Set repo scene: scene pool validation failed: {e}")
        if _warning:
            log.warning(f"Set repo scene: {_warning} (repo={repo_key}, pool_engine_source=scene_missing)")
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("UPDATE managed_repos SET dev_scene=? WHERE repo_key=?", (scene_id or "", repo_key))
            _mg_db.commit()
    except Exception as e:
        log.warning(f"Set repo scene failed: {e}")
    return _warning

def get_repo_scene(repo_key: str) -> str:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    try:
        from src.kernel.bulk_read import reader
        with reader("mgmt") as c:
            c.execute("SELECT dev_scene FROM managed_repos WHERE repo_key=?", (repo_key,))
            row = c.fetchone()
            _scene = (row[0] or "") if row else ""
    except Exception as e:
        log.warning(f"Get repo scene failed: {e}")
        return ""
    if not _scene:
        return ""
    try:
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        _cfg = get_pipeline_config(_scene, repo_key=repo_key, use_cache=False)
        if not _cfg or _cfg.get("fallback"):
            log.warning(f"Repo dev_scene dangling: repo={repo_key} scene={_scene}"
                        f" -> treated as unset")
            return ""
    except Exception as e:
        log.warning(f"Repo dev_scene validity check failed ({repo_key}/{_scene}): {e}")
    return _scene

def get_scene_recommend_config(repo_key: str) -> dict:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    _default = {"fallback_scene": "", "rules": [], "use_fallback_as_default": False}
    try:
        with db_lock:
            c = _mg_db.cursor()
            _cols = [r[1] for r in c.execute("PRAGMA table_info(managed_repos)").fetchall()]
            if "scene_recommend_config" not in _cols:
                return dict(_default)
            c.execute("SELECT scene_recommend_config FROM managed_repos WHERE repo_key=?", (repo_key,))
            row = c.fetchone()
            if row and row[0]:
                import json
                cfg = json.loads(row[0])
                return {
                    "fallback_scene": cfg.get("fallback_scene", "") or "",
                    "rules": cfg.get("rules", []) or [],
                    "use_fallback_as_default": bool(cfg.get("use_fallback_as_default", False)),
                }
    except Exception as e:
        log.warning(f"Get scene recommend config failed: {e}")
    return dict(_default)

def set_scene_recommend_config(repo_key: str, fallback_scene: str, rules: list,
                               use_fallback_as_default: bool = False) -> bool:
    from src.kernel.repo_key import to_repo_key, parse_repo_key
    repo_key = to_repo_key(repo_key)
    import json

    
    from src.domains.mgmt.pipeline_config import get_scenes
    scenes = get_scenes(repo_key=repo_key)
    if not scenes:
        raise ValueError(f"仓库 {repo_key} 场景列表为空，无法保存智能推荐配置")
    valid_ids = {s["id"] for s in scenes}
    rules = [r for r in (rules or []) if isinstance(r, dict) and r.get("scene_id") in valid_ids]
    fallback_scene = (fallback_scene or "").strip()
    if use_fallback_as_default:
        if fallback_scene not in valid_ids:
            raise ValueError("开启默认场景开关时兜底场景必须有效，请选择仓库内已配置的场景")
    elif fallback_scene and fallback_scene not in valid_ids:
        fallback_scene = scenes[0]["id"]
        log.info(f"Set scene recommend config: fallback invalid, reset to {fallback_scene}")

    cfg = json.dumps({"fallback_scene": fallback_scene or "", "rules": rules or [],
                      "use_fallback_as_default": bool(use_fallback_as_default)}, ensure_ascii=False)
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("UPDATE managed_repos SET scene_recommend_config=? WHERE repo_key=?", (cfg, repo_key))
            if not c.rowcount:
                
                _provider, _owner, _name = parse_repo_key(repo_key)
                c.execute("INSERT OR IGNORE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                          "VALUES (?,?,?,?)",
                          (repo_key, _owner, _name, f"{_owner}/{_name}"))
                c.execute("UPDATE managed_repos SET scene_recommend_config=? WHERE repo_key=?", (cfg, repo_key))
                if not c.rowcount:
                    _mg_db.rollback()
                    log.warning(f"Set scene recommend config failed: no managed_repos row for {repo_key}")
                    return False
            _mg_db.commit()
        log.info(f"Scene recommend config saved: repo={repo_key} fallback={fallback_scene} rules={len(rules)}")
        return True
    except Exception as e:
        try:
            _mg_db.rollback()
        except Exception:
            pass
        log.warning(f"Set scene recommend config failed: {e}")
        return False

def get_default_fallback_scene(repo_key: str) -> str:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    try:
        cfg = get_scene_recommend_config(repo_key)
        if not cfg.get("use_fallback_as_default"):
            return ""
        fallback = (cfg.get("fallback_scene") or "").strip()
        if not fallback:
            log.warning(f"use_fallback_as_default_unavailable repo={repo_key} reason=empty")
            return ""
        from src.domains.mgmt.pipeline_config import get_scenes
        valid_ids = {s["id"] for s in get_scenes(repo_key=repo_key)}
        if fallback not in valid_ids:
            log.warning(f"use_fallback_as_default_unavailable repo={repo_key} "
                        f"scene={fallback} reason=not_in_scenes")
            return ""
        return fallback
    except Exception as e:
        log.warning(f"use_fallback_as_default_unavailable repo={repo_key} reason=error:{e}")
        return ""

def set_host_status(repo_key: str, status: str = "", step: str = "", error: str = ""):
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    _status = status or ""
    if not _status:
        step, error = "", ""
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "UPDATE managed_repos SET host_status=?, host_step=?, host_error=?, "
                "host_updated_at=datetime('now') WHERE repo_key=?",
                (_status, step or "", error or "", repo_key))
            _mg_db.commit()
    except Exception as e:
        log.warning(f"Set host status failed: {e}")


def get_managed_repo_owner_row_strict(repo_key: str) -> "dict | None":
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "SELECT repo_key, repo_owner, repo_name, webhook_id, org_id, "
            "host_user_id, host_status FROM managed_repos WHERE repo_key=? LIMIT 1",
            (repo_key,))
        row = c.fetchone()
    if not row:
        return None
    return {"repo_key": row[0], "repo_owner": row[1], "repo_name": row[2],
            "webhook_id": row[3], "org_id": row[4] or "", "host_user_id": row[5] or "",
            "host_status": row[6] or ""}


def upsert_host_failure(repo_key: str, status: str = "", step: str = "",
                        error: str = "", provider: str = "") -> bool:
    from src.kernel.repo_key import parse_repo_key, to_repo_key
    rk = to_repo_key(repo_key) or str(repo_key or "")
    if not rk:
        return False
    if not (status or ""):
        return clear_host_failure(rk) >= 0
    _now = time.strftime("%Y-%m-%d %H:%M:%S")
    _prov = provider or (parse_repo_key(rk)[0] if ":" in rk else "")
    try:
        with db_lock:
            c = _mg_db.cursor()
            cur = c.execute(
                "UPDATE grape_t_repo_host_failures SET provider=?, status=?, step=?, "
                "error=?, updated_at=? WHERE repo_key=?",
                (_prov, status or "", step or "", error or "", _now, rk))
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                try:
                    from src.kernel.id_gen import uuid7_str
                    c.execute(
                        "INSERT INTO grape_t_repo_host_failures "
                        "(id, repo_key, provider, status, step, error, created_at, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (uuid7_str(), rk, _prov, status or "", step or "",
                         error or "", _now, _now))
                except Exception:
                    
                    c.execute(
                        "UPDATE grape_t_repo_host_failures SET provider=?, status=?, step=?, "
                        "error=?, updated_at=? WHERE repo_key=?",
                        (_prov, status or "", step or "", error or "", _now, rk))
            _mg_db.commit()
        return True
    except Exception as e:
        try:
            _mg_db.rollback()
        except Exception:
            pass
        log.warning(f"upsert_host_failure failed repo={rk}: {e}")
        return False


def get_host_failure(repo_key: str) -> "dict | None":
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo_key) or str(repo_key or "")
    if not rk:
        return None
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "SELECT repo_key, provider, status, step, error, updated_at "
                "FROM grape_t_repo_host_failures WHERE repo_key=?", (rk,))
            row = c.fetchone()
    except Exception as e:
        log.warning(f"get_host_failure failed repo={rk}: {e}")
        return None
    if not row:
        return None
    return {"repo_key": row[0], "provider": row[1] or "", "status": row[2] or "",
            "step": row[3] or "", "error": row[4] or "", "updated_at": row[5] or ""}


def clear_host_failure(repo_key: str) -> int:
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo_key) or str(repo_key or "")
    if not rk:
        return 0
    try:
        with db_lock:
            c = _mg_db.cursor()
            cur = c.execute("DELETE FROM grape_t_repo_host_failures WHERE repo_key=?", (rk,))
            _mg_db.commit()
            return int(getattr(cur, "rowcount", 0) or 0)
    except Exception as e:
        try:
            _mg_db.rollback()
        except Exception:
            pass
        log.warning(f"clear_host_failure failed repo={rk}: {e}")
        return -1


def upsert_host_status(repo_key: str, status: str = "", step: str = "", error: str = ""):
    from src.kernel.repo_key import parse_repo_key, to_repo_key
    rk = to_repo_key(repo_key) or ""
    _status = status or ""
    if managed_repo_exists(rk):
        set_host_status(rk, _status, step, error)
        if not _status:
            clear_host_failure(rk)
    elif _status:
        upsert_host_failure(rk, _status, step, error,
                            provider=(parse_repo_key(rk)[0] if rk else ""))
    else:
        clear_host_failure(rk)


def set_host_status_for_host_credential(host_uid: str, provider: str, status: str = "",
                                        step: str = "", error: str = "",
                                        only_from: tuple = ()) -> int:
    uid = str(host_uid or "").strip()
    if not uid or uid == "0" or not provider:
        return 0
    _status = status or ""
    if not _status:
        step, error = "", ""
    _sql = ("UPDATE managed_repos SET host_status=?, host_step=?, host_error=?, "
            "host_updated_at=datetime('now') WHERE host_user_id=? AND repo_key LIKE ?")
    _args = [_status, step or "", error or "", uid, f"{provider}:%"]
    if only_from:
        _sql += f" AND COALESCE(host_status, '') IN ({','.join('?' * len(only_from))})"
        _args.extend(list(only_from))
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(_sql, tuple(_args))
            n = c.rowcount
            _mg_db.commit()
            return n
    except Exception as e:
        log.warning(f"Set host status for host credential failed: {e}")
        return 0

def get_host_status(repo_key: str) -> str:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("SELECT host_status FROM managed_repos WHERE repo_key=?", (repo_key,))
            row = c.fetchone()
            return (row[0] or "") if row else ""
    except Exception as e:
        log.warning(f"Get host status failed: {e}")
        return ""

def _get_managed_webhook_id(repo_key: str) -> int:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("SELECT webhook_id FROM managed_repos WHERE repo_key=?", (repo_key,))
            row = c.fetchone()
            return (row[0] or 0) if row else 0
    except Exception as e:
        log.warning(f"Get managed webhook id failed: {e}")
        return 0

def get_global_bot_credential() -> tuple[str, str]:
    tok = get_global_gitcode_bot_token()
    us = get_global_bot_usernames()
    user = us[0] if us else ""
    return tok, user

def get_managed_repos(user_id: int, org_id: str = "", personal_org: bool = False,
                      include_secrets: bool = True) -> list[dict]:
    from src.kernel.repo_key import from_repo_key
    from src.kernel.bulk_read import reader
    with reader("mgmt") as c:
        _base = (
            "SELECT m.repo_key, m.repo_owner, m.repo_name, m.full_name, m.webhook_id, "
            "m.bot_gitcode_token, m.gitcode_webhook_token, m.bot_username, m.created_at, "
            "COALESCE(u.is_join,0), COALESCE(u.is_admin,0), COALESCE(m.host_status,''), "
            "COALESCE(m.org_id,''), COALESCE(o.name,''), COALESCE(m.is_org_repo,0), "
            
            "COALESCE(m.vcs_status,''), COALESCE(m.vcs_missing_since,''), "
            "COALESCE(m.vcs_last_error_code,''), COALESCE(m.vcs_next_probe_at,''), "
            
            "COALESCE(m.webhook_url,''), "
            
            "COALESCE(m.host_user_id,'') "
            "FROM managed_repos m "
            "LEFT JOIN user_repos u ON u.repo_key=m.repo_key AND u.user_id=? "
            "LEFT JOIN organization o ON o.id=m.org_id "
            "WHERE u.repo_key IS NOT NULL "
        )
        try:
            if org_id and not personal_org:
                
                c.execute(_base + "AND m.org_id=? ORDER BY m.full_name", (user_id, org_id))
            else:
                
                c.execute(_base + "ORDER BY m.full_name", (user_id,))
        except Exception as e:
            log.warning(f"get_managed_repos join failed: {e}")
            c.execute(
                "SELECT repo_key, repo_owner, repo_name, full_name, webhook_id, "
                "bot_gitcode_token, gitcode_webhook_token, bot_username, created_at, 0, 0, "
                "COALESCE(host_status,''), COALESCE(org_id,''), '', COALESCE(is_org_repo,0), "
                "COALESCE(vcs_status,''), COALESCE(vcs_missing_since,''), "
                "COALESCE(vcs_last_error_code,''), COALESCE(vcs_next_probe_at,''), "
                "COALESCE(webhook_url,''), COALESCE(host_user_id,'') "
                "FROM managed_repos ORDER BY full_name")
        rows = c.fetchall()
    
    
    return [{
        "repo_key": r[0], "repo_owner": r[1], "repo_name": r[2],
        "full_name": (r[3] or "").strip() or from_repo_key(r[0]), "webhook_id": r[4],
        
        "bot_gitcode_token": (_decode_webhook_secret(r[5] or "", repo_key=r[0])
                              if include_secrets else ""),
        "gitcode_webhook_token": (_decode_webhook_secret(r[6] or "", repo_key=r[0])
                                  if include_secrets else ""),
        "bot_username": r[7] or "", "created_at": r[8],
        "is_join": bool(r[9]), "is_admin": bool(r[10]),
        "host_status": (r[11] or "") if len(r) > 11 else "",
        "org_id": (r[12] or "") if len(r) > 12 else "",
        "org_name": (r[13] or "") if len(r) > 13 else "",
        "is_org_repo": bool(r[14]) if len(r) > 14 else False,
        
        "vcs_status": (r[15] or "") if len(r) > 15 else "",
        "vcs_missing": ((r[15] or "") == "vcs_missing") if len(r) > 15 else False,
        "vcs_missing_since": (r[16] or "") if len(r) > 16 else "",
        "vcs_last_error_code": (r[17] or "") if len(r) > 17 else "",
        "vcs_next_probe_at": (r[18] or "") if len(r) > 18 else "",
        
        "webhook_url": (r[19] or "") if len(r) > 19 else "",
        
        "host_user_id": (r[20] or "") if len(r) > 20 else "",
    } for r in rows]


def list_owned_managed_repos(owner_names: list[str]) -> list[str]:
    names = sorted({str(n or "").strip().lower() for n in (owner_names or []) if str(n or "").strip()})
    if not names:
        return []
    ph = ",".join("?" * len(names))
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(f"SELECT repo_key FROM managed_repos WHERE LOWER(repo_owner) IN ({ph})",
                      tuple(names))
            rows = c.fetchall()
            _mg_db.commit()
        return sorted({str(r[0]) for r in rows if r and r[0]})
    except Exception as e:
        log.warning(f"list_owned_managed_repos failed: {e}")
        return []


def update_managed_repo_admin(user_id: int, repo_key: str, is_admin: bool) -> bool:
    from src.kernel.repo_key import to_repo_key
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("UPDATE user_repos SET is_admin=? WHERE user_id=? AND repo_key=?", (int(is_admin), user_id, to_repo_key(repo_key)))
            _mg_db.commit()
            return c.rowcount > 0
    except Exception as e:
        log.warning(f"Update managed repo admin failed: {e}")
        return False

def _rebuild_webhook_with_bot_token(repo_key: str, bot_token: str, provider: str) -> str:
    from src.kernel.repo_key import to_repo_key, split_owner_repo
    repo_key = to_repo_key(repo_key)
    _wh_url = _webhook_url_for_provider(get_webhook_url(), provider)
    if not _wh_url:
        log.warning(f"_rebuild_webhook_with_bot_token: webhook_url not configured for {repo_key}")
        return ""
    try:
        owner, repo_name = split_owner_repo(repo_key)
    except Exception:
        log.warning(f"_rebuild_webhook_with_bot_token: cannot split repo_key {repo_key}")
        return ""
    
    from src.domains.mgmt.vcs import create_provider
    _old_hook_id = _get_managed_webhook_id(repo_key)
    if _old_hook_id:
        try:
            _removed = create_provider(provider).remove_webhook(
                bot_token, owner, repo_name, _old_hook_id)
        except Exception as _re:
            log.warning(f"_rebuild_webhook_with_bot_token: remove old webhook failed for {repo_key}: {_re}")
            return ""
        if not _removed:
            log.warning(f"_rebuild_webhook_with_bot_token: remove old webhook returned false for {repo_key}")
            
            return ""
    
    
    
    try:
        from src.domains.mgmt.user.repo_manager import new_webhook_secret
        _secret = new_webhook_secret()
        _prov2 = create_provider(provider)
        _new_hook_id = str(_prov2.setup_repo_webhook(
            bot_token, owner, repo_name, _wh_url, webhook_secret=_secret))
        if _new_hook_id and _secret:
            if not set_managed_repo_webhook_secret(repo_key, _secret, actor_user_id="rebuild"):
                log.error(f"_rebuild_webhook_with_bot_token: persist secret readback mismatch {repo_key}; "
                          f"removing new hook {_new_hook_id}")
                try:
                    _rolled = _prov2.remove_webhook(bot_token, owner, repo_name, int(_new_hook_id))
                except Exception as _rh:
                    log.error(f"_rebuild_webhook_with_bot_token: rollback new hook FAILED for {repo_key}; "
                              f"orphan hook {_new_hook_id} may remain upstream: {_rh}")
                else:
                    if _rolled is False or _rolled is None:
                        log.error(f"_rebuild_webhook_with_bot_token: rollback new hook FAILED for {repo_key}; "
                                  f"remove_webhook returned {_rolled!r} for orphan hook {_new_hook_id}")
                return ""
            _upsert_repo_credential(None, repo_key, "webhook", _secret)
        return _new_hook_id
    except Exception as _se:
        log.error(f"_rebuild_webhook_with_bot_token: setup new webhook FAILED for {repo_key}: {_se}")
        return ""

def update_managed_repo_bot_token(repo_key: str, bot_token: str) -> dict:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("SELECT 1 FROM managed_repos WHERE repo_key=? LIMIT 1", (repo_key,))
            if not c.fetchone():
                return {"ok": False, "warning": "", "related_repos": []}
    except Exception as e:
        log.warning(f"update_managed_repo_bot_token: check existence failed: {e}")
        return {"ok": False, "warning": "", "related_repos": []}
    
    
    
    
    
    from src.kernel.repo_key import parse_repo_key as _prk_umr
    provider = _prk_umr(repo_key)[0]
    
    _related_repos = []
    try:
        
        from src.domains.mgmt.vcs import create_provider
        _bot_token_col = create_provider(provider).token_storage_field()
        import re as _re
        
        
        if not _re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", _bot_token_col or ""):
            _bot_token_col = ""
        with db_lock:
            c = _mg_db.cursor()
            
            
            _enc = _encrypt_repo_secret(bot_token)
            if _bot_token_col:
                _q = (f"SELECT repo_key FROM managed_repos "
                      f"WHERE ({_bot_token_col}=? OR {_bot_token_col}=?) AND repo_key!=?")
                c.execute(_q, (_enc, bot_token, repo_key))
                _related_repos = [r[0] for r in c.fetchall()]
            else:
                
                _related_repos = _insight_public.repo_keys_sharing_value(
                    "bot", (_enc, bot_token), f"{provider}:", repo_key)
    except Exception:
        pass
    if _related_repos:
        log.info(f"update_managed_repo_bot_token: {repo_key} bot token shared with {len(_related_repos)} repos: {_related_repos}")
    
    _new_hook_id = _rebuild_webhook_with_bot_token(repo_key, bot_token, provider)
    _warning = ""
    if not _new_hook_id:
        log.warning(f"update_managed_repo_bot_token: webhook rebuild failed for {repo_key}, "
                    f"DB written but webhook may be stale — user should run repair_host")
        _warning = "webhook 重建失败，请到仓库页执行重检修复"
    
    _update_repo_bot_token(repo_key, bot_token, provider,
                           webhook_token=bot_token, webhook_id=_new_hook_id,
                           
                           preserve_webhook_secret=True,
                           
                           webhook_url=(_webhook_url_for_provider(get_webhook_url(), provider)
                                        if _new_hook_id else ""))
    return {"ok": True, "warning": _warning, "related_repos": _related_repos}


def update_managed_repo_bot_username(repo_key: str, bot_username: str) -> bool:
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("UPDATE managed_repos SET bot_username=? WHERE repo_key=?", (bot_username, repo_key))
            _mg_db.commit()
            return c.rowcount > 0
    except Exception as e:
        log.warning(f"Update managed repo bot username failed: {e}")
        return False


def update_managed_repo_metadata(repo_key: str, repo_owner: str,
                                 repo_name: str, full_name: str) -> bool:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "UPDATE managed_repos SET repo_owner=?, repo_name=?, full_name=? "
                "WHERE repo_key=?",
                (repo_owner, repo_name, full_name, repo_key))
            _mg_db.commit()
            updated = c.rowcount > 0
    except Exception as e:
        log.warning(f"Update managed repo metadata failed for {repo_key}: {e}")
        return False
    
    
    if updated:
        try:
            from src.domains.mgmt.auth.audit import log_audit
            log_audit("managed_repo_metadata_update", user_id=0,
                      detail={"repo_key": repo_key,
                              "changed": ["repo_owner", "repo_name", "full_name"]})
        except Exception as e:  
            log.warning(f"Audit managed_repo_metadata_update failed for {repo_key}: {e}")
    return updated


def get_managed_repo_bot_username(repo_key: str) -> str:
    try:
        with db_lock:
            _row = _mg_db.cursor().execute(
                "SELECT bot_username FROM managed_repos WHERE repo_key=? LIMIT 1",
                (repo_key,)).fetchone()
        return (_row[0] or "") if _row else ""
    except Exception as e:
        log.warning(f"Get managed repo bot username failed: {e}")
        return ""


def resolve_managed_repo_key(repo_owner: str, repo_name: str,
                             provider: str = "", repo_key: str = "") -> str:
    from src.kernel.repo_key import to_repo_key, repo_key_candidates
    if repo_key:
        return repo_key
    if provider:
        return to_repo_key(f"{repo_owner}/{repo_name}", provider=provider)
    repo_key = to_repo_key(f"{repo_owner}/{repo_name}")
    
    
    try:
        _rks = tuple(repo_key_candidates(f"{repo_owner}/{repo_name}"))
        if _rks:
            from src.kernel.bulk_read import reader
            with reader("mgmt") as _c:
                _row = _c.execute(
                    f"SELECT repo_key FROM managed_repos WHERE repo_key IN ({','.join('?' * len(_rks))}) LIMIT 1",
                    _rks).fetchone()
            if _row and _row[0]:
                repo_key = _row[0]
    except Exception:
        pass
    return repo_key


def repo_has_bot_credential(repo_key: str) -> bool:
    return bool(_repo_bot_token_value(repo_key))


def repo_has_bot_credential_bulk(repo_keys) -> dict[str, bool]:
    from src.kernel import ddl_safety as _ddl
    from src.kernel.bulk_read import reader
    from src.kernel.bulk_read import SQL_IN_TERMS
    from src.kernel.repo_key import parse_repo_key, to_repo_key
    keys = sorted({to_repo_key(k) for k in (repo_keys or []) if k})
    out: dict[str, bool] = {k: False for k in keys}
    if not keys:
        return out
    providers = {}
    for k in keys:
        p = parse_repo_key(k)[0] or "gitcode"
        if p not in providers:
            providers[p] = _safe_token_column(p)
    non_host = set()
    host_keys = set()
    with reader("mgmt") as c:
        have = set(_ddl.table_columns(c, "managed_repos") or [])
        col_for = {p: col for p, col in providers.items() if col and col in have}
        cols = sorted(set(col_for.values()))
        select = ["repo_key", "COALESCE(host_user_id,'')"] + [
            f"COALESCE({col},'')" for col in cols]
        col_idx = {col: 2 + i for i, col in enumerate(cols)}
        provider_col = {p: col_idx[col] for p, col in col_for.items()}
        for start in range(0, len(keys), SQL_IN_TERMS):
            chunk = keys[start:start + SQL_IN_TERMS]
            ph = ",".join("?" * len(chunk))
            c.execute(
                f"SELECT {', '.join(select)} FROM managed_repos WHERE repo_key IN ({ph})",
                tuple(chunk),
            )
            for r in c.fetchall():
                rk = str(r[0] or "")
                if not rk:
                    continue
                if r[1] and str(r[1]) not in ("", "0"):
                    out[rk] = False
                    host_keys.add(rk)
                    continue
                p = parse_repo_key(rk)[0] or "gitcode"
                idx = provider_col.get(p)
                if idx is not None and r[idx]:
                    from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
                    if decrypt_field_or_empty(str(r[idx] or ""), field="bot_token", repo_key=rk):
                        out[rk] = True
                        continue
                non_host.add(rk)
    
    
    rc_keys = sorted(non_host | {
        k for k in keys if k not in host_keys and not out.get(k)})
    if rc_keys:
        try:
            from src.domains.insight.public import repo_credential_values_map
            from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
            for _start in range(0, len(rc_keys), SQL_IN_TERMS):
                _chunk = rc_keys[_start:_start + SQL_IN_TERMS]
                vals = repo_credential_values_map(_chunk, "bot")
                for rk, raw in (vals or {}).items():
                    if not raw or out.get(rk):
                        continue
                    if decrypt_field_or_empty(str(raw), field="bot_token", repo_key=rk):
                        out[rk] = True
        except Exception as e:  
            log.warning(f"repo_has_bot_credential_bulk: rc lookup failed: {e}")
    return out


def _repo_bot_token_value(repo_key: str) -> str:
    
    if str(get_host_user_id(repo_key) or "") not in ("", "0"):
        return ""
    from src.kernel.repo_key import parse_repo_key
    provider = parse_repo_key(repo_key or "")[0] or "gitcode"
    
    
    _col = _safe_token_column(provider)
    with db_lock:
        c = _mg_db.cursor()
        try:
            
            if _col:
                try:
                    c.execute(
                        f"SELECT {_col} FROM managed_repos "
                        f"WHERE repo_key=? AND {_col}!='' LIMIT 1", (repo_key,))
                    row = c.fetchone()
                    if row:
                        from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
                        _tok = decrypt_field_or_empty(row[0] or "", field="bot_token", repo_key=repo_key)
                        if _tok:
                            return _tok
                except Exception:
                    pass
            
            try:
                
                row = _insight_public.repo_credential_meta(repo_key, "bot")
                if row:
                    from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
                    _tok = decrypt_field_or_empty(row[0] or "", field="bot_token", repo_key=repo_key)
                    if _tok:
                        return _tok
            except Exception:
                pass
            return ""
        finally:
            c.close()


def get_bot_token_by_repo(repo_owner: str, repo_name: str) -> str:
    repo_key = resolve_managed_repo_key(repo_owner, repo_name)
    
    
    return _repo_bot_token_value(repo_key)

def get_repo_bot_token_no_global(repo_key: str) -> str:
    from src.kernel.token_resolver import ExplicitRepoBotToken, TokenResolver
    from src.domains.mgmt.vcs import create_provider_from_repo_key
    provider = create_provider_from_repo_key(repo_key)
    resolver = TokenResolver(provider)
    
    resolver.strategies = [s for s in resolver.strategies if s.level != "global_bot"]
    _head = ExplicitRepoBotToken(provider)
    
    
    if _head.stage(repo_key) or _head.expired(repo_key):
        resolver.strategies = [s for s in resolver.strategies
                               if s.level not in ("rc_bot", "repo_bot")]
    return resolver.read_stored_token(repo_key)




_global_bot_cache: dict[object, tuple] = {}  


_GLOBAL_BOT_CACHE_TTL = 60

def _cached_get_meta(key: str, file_fallback_fn=None) -> str:
    import time as _t
    now = _t.time()
    cached = _global_bot_cache.get(key)
    if cached:
        val, expire = cached
        if now < expire:
            return val
    val = get_meta_value(key) or ""
    
    if not val and file_fallback_fn:
        try:
            _migrated = get_meta_value("global_bot_token_migrated") == "1"
        except Exception:
            _migrated = False
        if not _migrated:
            val = file_fallback_fn()
            
            
            
            
            if val:
                from src.kernel.config import log
                log.warning(
                    f"global bot token from FILE fallback (meta key={key} empty, "
                    f"migrated={_migrated}): 隐形第二权威源命中——若迁移已完成请检查 "
                    f"meta 值；下线文件 fallback 前需确认此告警不再出现"
                )
    if val:
        _global_bot_cache[key] = (val, now + _GLOBAL_BOT_CACHE_TTL)
        return val
    
    
    _global_bot_cache.pop(key, None)
    return ""

def _invalidate_global_bot_cache():
    _global_bot_cache.clear()

def _bot_seed_value(provider: str, kind: str) -> str:
    try:
        from src.kernel.config import read_bot_seed_file

        return (read_bot_seed_file().get(provider) or {}).get(kind, "") or ""
    except Exception:
        return ""


def _platform_bot_row(provider: str) -> dict:
    import time as _t
    key = ("platform_bot", provider)
    cached = _global_bot_cache.get(key)
    now = _t.time()
    if cached and now < cached[1]:
        return cached[0]
    data: dict = {}
    try:
        from sqlalchemy.orm import Session

        
        
        
        from src.kernel.persistence.engine import get_domain_engine
        from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

        with Session(get_domain_engine("mgmt")) as s:
            row = RepoPlatformRepo.get(s, provider)
            if row is not None:
                data = {
                    "username": getattr(row, "bot_username", "") or "",
                    "token_enc": getattr(row, "bot_token_enc", "") or "",
                    "token_status": getattr(row, "bot_token_status", "") or "unknown",
                    "checked_at": getattr(row, "bot_checked_at", "") or "",
                }
    except Exception:
        data = {}
    if data.get("token_enc") or data.get("username"):
        _global_bot_cache[key] = (data, now + _GLOBAL_BOT_CACHE_TTL)
    else:
        _global_bot_cache.pop(key, None)
    return data


def _platform_bot_token(provider: str) -> str:
    enc = _platform_bot_row(provider).get("token_enc") or ""
    if not enc:
        return ""
    try:
        from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
        return decrypt_field_or_empty(enc, field="bot_token", repo_key=f"{provider}:") or ""
    except Exception:
        return ""


def global_bot_token_decrypt_failed(provider: str) -> bool:
    enc = _platform_bot_row(provider).get("token_enc") or ""
    if not enc:
        return False
    
    try:
        return not (_decrypt_repo_secret(enc) or "")
    except Exception:
        return True


def _legacy_platform_bot_seed(provider: str, kind: str, *,
                              use_cache: bool = True,
                              with_source: bool = False) -> str | tuple[str, str]:
    key = f"global_bot_{provider}_{'token' if kind == 'token' else 'username'}"
    if use_cache and not with_source:
        return _cached_get_meta(
            key, file_fallback_fn=lambda: _bot_seed_value(provider, kind))
    value = get_meta_value(key) or ""
    source = ""
    if value:
        source = "meta"
    else:
        try:
            migrated = get_meta_value("global_bot_token_migrated") == "1"
        except Exception:
            migrated = False
        if not migrated:
            value = _bot_seed_value(provider, kind) or ""
            if value:
                source = "file"
    if with_source:
        return value, source
    return value


def _backfill_platform_bot(provider: str, *, token: str = "", username: str = "") -> None:
    if not token and not username:
        return
    import time as _t

    _attempt_key = ("platform_backfill", provider)
    _now = _t.time()
    _hit = _global_bot_cache.get(_attempt_key)
    if _hit and _now < _hit[1]:
        return
    _global_bot_cache[_attempt_key] = (True, _now + _GLOBAL_BOT_CACHE_TTL)
    try:
        from sqlalchemy.orm import Session

        from src.kernel.persistence.engine import get_domain_engine
        from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

        with Session(get_domain_engine("mgmt")) as s:
            row = RepoPlatformRepo.get(s, provider)
            if row is None:
                return
            changed = False
            _seeded = []
            if token and not (getattr(row, "bot_token_enc", "") or ""):
                row.bot_token_enc = _encrypt_repo_secret(token)
                row.bot_token_status = "unknown"
                changed = True
                _seeded.append("token")
            if username and not (getattr(row, "bot_username", "") or ""):
                row.bot_username = username
                changed = True
                _seeded.append("username")
            if changed:
                s.commit()
                
                
                log.info(f"_backfill_platform_bot({provider}): seeded {','.join(_seeded)} "
                         f"from legacy source into the platform row")
        _global_bot_cache.pop(("platform_bot", provider), None)
    except Exception as e:  
        log.warning(f"_backfill_platform_bot({provider}) failed: {e}")


def _platform_bot_username(provider: str) -> str:
    username = _platform_bot_row(provider).get("username") or ""
    if username:
        return username
    username = _legacy_platform_bot_seed(provider, "username")
    if username:
        _backfill_platform_bot(provider, username=username)
    return username


def _card_bot_username(provider: str) -> str:
    from src.kernel.config import log

    try:
        from src.domains.runtime.public import get_platform_card

        card = get_platform_card(provider)
        return (card.bot_username or "") if card is not None else ""
    except ValueError as e:
        
        
        log.warning(f"_card_bot_username({provider}) 平台卡不可用，按无卡默认处理: {e}")
        return ""
    except (ImportError, AttributeError) as e:
        
        log.warning(f"_card_bot_username({provider}) 卡接口/字段缺失: {e}")
        return ""
    except Exception as e:  
        
        
        log.warning(f"_card_bot_username({provider}) 卡加载异常，按无卡默认处理: {e!r}")
        return ""


def get_global_gitcode_bot_token() -> str:
    return get_global_bot_token_for("gitcode")


def get_global_github_bot_token() -> str:
    return get_global_bot_token_for("github")


def get_global_github_bot_username() -> str:
    return _platform_bot_username("github") or _card_bot_username("github")

def get_global_bot_usernames() -> list[str]:
    out: list[str] = []
    
    try:
        from sqlalchemy.orm import Session

        
        from src.kernel.persistence.engine import get_domain_engine
        from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

        with Session(get_domain_engine("mgmt")) as s:
            for _row in RepoPlatformRepo.list_all(s):
                _u = getattr(_row, "bot_username", "") or ""
                if _u and _u not in out:
                    out.append(_u)
    except Exception:
        pass
    try:
        from src.domains.runtime.public import list_vcs_platforms, get_platform_card
        for _p in list_vcs_platforms():
            _card = get_platform_card(_p)
            if _card is not None and _card.bot_username and _card.bot_username not in out:
                out.append(_card.bot_username)
    except Exception:
        pass
    return out

def _get_global_bot_token() -> str:
    return get_global_gitcode_bot_token()

def get_gitcode_token(repo_key: str = "", user_id: str = "") -> str:
    if repo_key:
        return get_repo_token_with_refresh(repo_key)
    if str(user_id or "") not in ("", "0"):
        return get_user_gitcode_token(user_id)
    return ""

def get_repo_bot_token(repo_key: str = "") -> str:
    if not repo_key:
        return ""
    from src.kernel.token_resolver import TokenResolver
    from src.domains.mgmt.vcs import create_provider_from_repo_key
    provider = create_provider_from_repo_key(repo_key)
    resolver = TokenResolver(provider)
    
    
    
    resolver.strategies = [s for s in resolver.strategies
                           if type(s).__name__ != "DevopsAgentSessionToken"]
    return resolver.get_token(repo_key)

def get_task_token(task: dict) -> str:
    tok = task.get("repo_gitcode_token") or ""
    if tok:
        return tok
    repo_key = task.get("repo_key") or ""
    
    
    
    
    if repo_key:
        try:
            from src.kernel.token_resolver import ExplicitRepoBotToken
            from src.domains.mgmt.vcs import create_provider_from_repo_key

            _head = ExplicitRepoBotToken(create_provider_from_repo_key(repo_key))
            _explicit_token, _explicit_stage = _head.resolve(repo_key)
            if _explicit_token:
                return _explicit_token
            if _explicit_stage:
                log.warning(f"get_task_token: explicit repo bot row unusable "
                            f"({_explicit_stage}) repo={repo_key} —— 继续看派发身份/原链")
        except Exception as e:  
            log.debug(f"get_task_token: explicit repo bot probe skipped: {e}")

    
    try:
        from src.domains.mgmt.user.task_token_identity import user_identity_token

        _identity_token, _ = user_identity_token(task, repo_key)
        if _identity_token:
            return _identity_token
    except Exception as e:  
        log.debug(f"get_task_token: dispatch identity step skipped: {e}")
    if repo_key:
        try:
            if repo_key.startswith("github:"):
                from src.domains.mgmt.user.db import get_github_token
                return get_github_token(repo_key=repo_key) or ""
            else:
                from src.domains.mgmt.user.db import get_repo_token_with_refresh
                return get_repo_token_with_refresh(repo_key) or ""
        except Exception:
            pass
    return ""

def get_host_user_id(repo_key: str) -> "str | int":
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    if not repo_key:
        return 0
    try:
        with db_lock:
            c = _mg_db.cursor()
            try:
                c.execute(
                    "SELECT host_user_id FROM managed_repos WHERE repo_key=? LIMIT 1",
                    (repo_key,),
                )
                row = c.fetchone()
                if row and str(row[0] or "") not in ("", "0"):
                    return str(row[0])
            finally:
                c.close()
    except Exception as e:
        log.warning(f"get_host_user_id: query managed_repos failed: {e}")
    return 0




_BOT_COL_RE = re.compile(r"^bot_([a-z0-9_]+)_token$")


def _platform_token_field(provider: str) -> str:
    try:
        from src.kernel.ports import vcs_cards as _cards
        _card = _cards.get_platform_card(str(provider or "").lower())
        return str(getattr(_card, "token_storage_field", "") or "")
    except Exception as e:  
        log.warning(f"legacy credential columns: platform card unavailable "
                    f"provider={provider!r}: {e}")
        try:
            from src.kernel.repo_bot_observability import observe_judge_degrade
            observe_judge_degrade("card")
        except Exception:
            pass
        return ""


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _safe_token_column(provider: str) -> str:
    _col = _platform_token_field(provider)
    if not _col:
        return ""
    if not _IDENT_RE.fullmatch(_col):
        log.warning(f"token storage column rejected (not an identifier): provider={provider!r}")
        return ""
    return _col


def _legacy_cred_column_map(columns) -> "dict[str, str]":
    picked = {}
    for col in sorted(columns or ()):
        m = _BOT_COL_RE.match(col)
        if not m:
            continue
        provider = m.group(1).lower()
        if _platform_token_field(provider) == col:
            picked[provider] = col
    return picked


def _credential_state_from_row(repo_key: str, webhook_id, host_user_id,
                               has_secret_flag, bot_keys: set, webhook_keys: set,
                               legacy_bot: bool = False,
                               bot_token_usable: bool = True) -> dict:
    legacy_bot = bool(legacy_bot)
    
    
    rc_bot = bool(bot_token_usable) and (repo_key in bot_keys)
    has_webhook = int(webhook_id or 0) > 0
    has_push = (rc_bot or legacy_bot
                or (str(host_user_id or "") not in ("", "0")))
    has_secret = (bool(has_secret_flag) or (repo_key in webhook_keys)
                  or rc_bot or legacy_bot)
    missing = []
    if not has_webhook:
        missing.append("webhook")
    if not has_secret:
        missing.append("webhook_secret")
    if not has_push:
        missing.append("push_credential")
    return {
        "repo_key": repo_key,
        "webhook_id": int(webhook_id or 0),
        "has_webhook": has_webhook,
        "has_secret": has_secret,
        "has_push": has_push,
        "complete": not missing,
        "missing": missing,
    }


def managed_repo_credential_states(repo_keys=None) -> dict:
    from src.kernel.repo_key import to_repo_key
    _keys = []
    for _k in (repo_keys or []):
        _rk = to_repo_key(_k) if _k else ""
        if _rk:
            _keys.append(_rk)
    _keys = sorted(set(_keys))
    if repo_keys is not None and not _keys:
        return {}
    
    
    from src.domains.mgmt.user.credential_health import BOT_STATUS_INACTIVE

    bot_keys: set = set()
    webhook_keys: set = set()
    try:
        if _keys:
            from src.domains.insight.public import repo_credential_values_map
            from src.kernel.bulk_read import SQL_IN_TERMS
            for _start in range(0, len(_keys), SQL_IN_TERMS):
                _chunk = _keys[_start:_start + SQL_IN_TERMS]
                bot_keys |= {k for k, v in repo_credential_values_map(_chunk, "bot").items() if v}
                webhook_keys |= {k for k, v in repo_credential_values_map(_chunk, "webhook").items() if v}
        else:
            from src.domains.insight import public as _insight_public
            bot_keys = set(_insight_public.repo_keys_with_nonempty_credential("bot") or [])
            webhook_keys = set(_insight_public.repo_keys_with_nonempty_credential("webhook") or [])
    except Exception as e:  
        log.warning(f"managed_repo_credential_states: read rc keys failed, "
                    f"falling back to legacy hosting state: {e}")
        return {}

    rows = []
    try:
        
        
        from src.kernel.bulk_read import reader
        with reader("mgmt") as c:
            
            
            
            from src.kernel import ddl_safety as _ddl
            from src.kernel.repo_bot_observability import observe_judge_degrade
            _probe_failed = False
            try:
                _have = set(_ddl.table_columns(c, "managed_repos") or [])
            except Exception as _pe:  
                
                
                log.warning(f"managed_repo_credential_states: managed_repos column probe "
                            f"failed ({_pe}); judging without legacy credential columns")
                observe_judge_degrade("probe")
                _probe_failed = True
                _have = set()
            if not _have and not _probe_failed:
                log.warning("managed_repo_credential_states: managed_repos column probe "
                            "returned no columns; judging without legacy credential columns")
                observe_judge_degrade("probe")
            try:
                _legacy_map = _legacy_cred_column_map(_have) if _have else {}
            except Exception as _ce:  
                log.warning(f"managed_repo_credential_states: legacy column map failed "
                            f"({_ce}); judging without legacy credential columns")
                observe_judge_degrade("card")
                _legacy_map = {}
            _legacy_cols = list(_legacy_map.values())
            _has_status = "bot_token_status" in _have
            
            
            _dead = sorted(BOT_STATUS_INACTIVE) if _has_status else []

            def _stmt(cols, dead) -> "tuple[str, list[str]]":
                _names = ["repo_key", "webhook_id", "host_user_id", "has_secret"]
                _parts = ["repo_key", "webhook_id", "host_user_id",
                          "CASE WHEN COALESCE(webhook_secret, '') <> '' THEN 1 ELSE 0 END"]
                _names.append("is_dead")
                if dead:
                    _ph = ",".join("?" * len(dead))
                    
                    
                    _parts.append(f"CASE WHEN LOWER(TRIM(COALESCE(bot_token_status, ''))) "
                                  f"IN ({_ph}) THEN 1 ELSE 0 END")
                else:
                    _parts.append("0")
                for _c in cols:
                    _names.append(f"legacy:{_c}")
                    _parts.append(f"CASE WHEN COALESCE({_c}, '') <> '' THEN 1 ELSE 0 END")
                return "SELECT " + ", ".join(_parts) + " FROM managed_repos", _names

            _where, _where_args = "", ()
            if _keys:
                _where = f" WHERE repo_key IN ({','.join('?' * len(_keys))})"
                _where_args = tuple(_keys)

            def _exec(cols, dead) -> "list[str]":
                _sql, _names = _stmt(cols, dead)
                args = tuple(_x.lower() for _x in dead) + _where_args
                c.execute(_sql + _where, args)
                return _names

            from src.kernel.repo_bot_observability import observe_judge_degrade
            try:
                _names = _exec(_legacy_cols, _dead)
            except Exception as _qe:  
                log.warning(f"managed_repo_credential_states: statement failed "
                            f"({_qe}); retrying without legacy columns")
                observe_judge_degrade("statement")
                _legacy_cols, _legacy_map = [], {}
                try:
                    
                    
                    _names = _exec([], _dead)
                except Exception as _qe2:  
                    log.warning(f"managed_repo_credential_states: statement still failed "
                                f"without legacy columns ({_qe2}); dropping status filter")
                    observe_judge_degrade("statement")
                    _dead = []
                    _names = _exec([], [])
            rows = c.fetchall() or []
    except Exception as e:
        log.warning(f"managed_repo_credential_states: query managed_repos failed: {e}")
        return {}

    
    _idx = {_n: _i for _i, _n in enumerate(_names)}
    _legacy_pos = {_p: _idx[f"legacy:{_c}"] for _p, _c in _legacy_map.items()
                   if f"legacy:{_c}" in _idx}
    states = {}
    for r in rows:
        _rk = r[_idx["repo_key"]]
        if not _rk:
            continue
        
        
        _dead_row = bool(r[_idx["is_dead"]])
        _legacy_bot = False
        if not _dead_row:
            _pos = _legacy_pos.get(str(_rk).split(":", 1)[0].lower())
            if _pos is not None:
                _legacy_bot = bool(r[_pos])
        states[_rk] = _credential_state_from_row(
            _rk, r[_idx["webhook_id"]], r[_idx["host_user_id"]], r[_idx["has_secret"]],
            bot_keys, webhook_keys, legacy_bot=_legacy_bot,
            bot_token_usable=not _dead_row)
    return states


def managed_repo_credential_state(repo_key: str) -> "dict | None":
    from src.kernel.repo_key import to_repo_key
    _rk = to_repo_key(repo_key) if repo_key else ""
    if not _rk:
        return None
    return managed_repo_credential_states([_rk]).get(_rk)


def credential_state_fields(state: dict | None) -> dict:
    if not state:
        return {
            "is_hosted": False,
            "credential_complete": False,
            "credential_missing": False,
            "credential_missing_fields": [],
        }
    complete = bool(state.get("complete"))
    has_webhook = bool(state.get("has_webhook"))
    missing = list(state.get("missing") or [])
    
    
    legacy_missing = has_webhook and not complete
    return {
        
        "is_hosted": complete,
        "credential_complete": complete,
        "missing": missing,
        "credential_missing": legacy_missing,
        "credential_missing_fields": missing if legacy_missing else [],
    }


def set_managed_repo_host_user(repo_key: str, host_user_id) -> bool:
    from src.kernel.repo_key import to_repo_key
    _rk = to_repo_key(repo_key) if repo_key else ""
    if not _rk:
        return False
    _hid = "" if str(host_user_id or "") in ("", "0") else str(host_user_id)
    try:
        with db_lock:
            c = _mg_db.cursor()
            
            
            
            
            _hit = bool(c.execute(
                "SELECT 1 FROM managed_repos WHERE repo_key=? LIMIT 1", (_rk,)
            ).fetchone())
            if _hit:
                c.execute("UPDATE managed_repos SET host_user_id=? WHERE repo_key=?",
                          (_hid, _rk))
            _mg_db.commit()
            return _hit
    except Exception as e:
        try:
            _mg_db.rollback()
        except Exception:
            pass
        log.warning(f"set_managed_repo_host_user failed repo={_rk}: {e}")
        return False


def reconcile_credential_host_status(repo_key: str) -> "dict | None":
    state = managed_repo_credential_state(repo_key)
    if not state:
        return None
    _rk = state["repo_key"]
    if not state["has_webhook"]:
        return state
    if state["complete"]:
        
        
        if get_host_status(_rk) in ("credential_missing", "credential_expired",
                                    "credential_denied"):
            set_host_status(_rk, "")
    elif not state["has_push"]:
        set_host_status(
            _rk, "credential_missing", "bind_credential",
            "仓库托管缺推送凭据（仓库级 Token 或托管人），写仓任务不可用")
    return state


def clear_managed_repo_webhook_token(repo_key: str, provider: str = "") -> bool:
    from src.kernel.repo_key import to_repo_key, parse_repo_key as _prk
    repo_key = to_repo_key(repo_key)
    _prov = provider or _prk(repo_key)[0]
    try:
        from src.domains.mgmt.vcs import create_provider
        _wt_col = create_provider(_prov).webhook_token_field()
    except Exception as e:
        log.warning(f"clear_managed_repo_webhook_token: resolve column failed ({_prov}): {e}")
        return False
    import re as _re
    if not _re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", _wt_col or ""):
        return False
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(f"UPDATE managed_repos SET {_wt_col}='' WHERE repo_key=?", (repo_key,))
            _mg_db.commit()
        return True
    except Exception as e:
        log.warning(f"clear_managed_repo_webhook_token: clear {_wt_col} failed: {e}")
        return False


def _audit_webhook_secret_write(event_type: str, repo_key: str, action: str,
                               ok: bool, actor_user_id="") -> None:
    try:
        from src.domains.mgmt.auth.audit import log_audit as _log_audit
        from src.kernel.repo_key import parse_repo_key as _parse

        _log_audit(event_type, user_id=0, operator_id=actor_user_id or 0,
                   detail={"repo_key": repo_key,
                           "provider": _parse(repo_key or "")[0],
                           "action": action,
                           "result": "ok" if ok else "failed"})
    except Exception as e:  
        log.warning(f"webhook_secret audit failed ({event_type}/{action}): {e}")


def _audit_managed_secret_change(repo_key: str, before: str, after: str) -> None:
    if str(before or "") == str(after or ""):
        return
    _audit_webhook_secret_write("webhook.rebuild", repo_key,
                                "secret_written" if after else "secret_cleared", True)


def clear_managed_repo_webhook_secret(repo_key: str, actor_user_id="") -> bool:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    if not repo_key:
        return False
    try:
        
        
        
        
        _prev_secret = ""
        with db_lock:
            c = _mg_db.cursor()
            try:
                c.execute("SELECT webhook_secret FROM managed_repos WHERE repo_key=?", (repo_key,))
                _prev_row = c.fetchone()
                _prev_secret = str((_prev_row[0] if _prev_row else "") or "")
            except Exception:  
                _prev_secret = ""
            c.execute("UPDATE managed_repos SET webhook_secret='' WHERE repo_key=?", (repo_key,))
            _mg_db.commit()
        if _prev_secret:
            _audit_webhook_secret_write("webhook.stale_clear", repo_key, "secret_cleared", True,
                                        actor_user_id=actor_user_id)
        return True
    except Exception as e:
        log.warning(f"clear_managed_repo_webhook_secret: clear failed ({repo_key}): {e}")
        _audit_webhook_secret_write("webhook.stale_clear", repo_key, "secret_clear_failed",
                                    False, actor_user_id=actor_user_id)
        return False


def clear_managed_webhook_state(repo_key: str) -> bool:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    if not repo_key:
        return False
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("UPDATE managed_repos SET webhook_id=0, webhook_secret='' WHERE repo_key=?",
                      (repo_key,))
            _mg_db.commit()
        return True
    except Exception as e:
        log.warning(f"clear_managed_webhook_state: clear failed ({repo_key}): {e}")
        return False


def _owner_webhook_provider(provider: str) -> bool:
    try:
        from src.domains.mgmt.user.repo_manager import get_hosting_provider_config
        cfg = get_hosting_provider_config(provider) or {}
        return str(cfg.get("webhook_dialect") or "") == "github_web"
    except Exception as e:  
        log.warning(f"_owner_webhook_provider: resolve dialect failed ({provider}): {e}")
        return False


def get_platform_webhook_token(repo_key: str) -> str:
    from src.kernel.repo_key import to_repo_key, parse_repo_key
    repo_key = to_repo_key(repo_key)
    if not repo_key:
        return ""
    try:
        provider, _, _ = parse_repo_key(repo_key)
        from src.domains.mgmt.vcs import create_provider
        col = str(create_provider(provider).webhook_token_field() or "")
        if not col or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", col):
            return ""
        with db_lock:
            c = _mg_db.cursor()
            c.execute(f"SELECT {col} FROM managed_repos WHERE repo_key=? LIMIT 1", (repo_key,))
            row = c.fetchone()
        if not row:
            return ""
        from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
        return decrypt_field_or_empty(row[0] or "", field="webhook_token", repo_key=repo_key)
    except Exception as e:
        log.warning(f"get_platform_webhook_token: read failed ({repo_key}): {e}")
        return ""


def set_managed_repo_webhook_secret(repo_key: str, secret: str, actor_user_id="") -> bool:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    if not repo_key or not secret:
        return False
    
    
    _enc_secret = _encode_webhook_secret(secret)
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("UPDATE managed_repos SET webhook_secret=? WHERE repo_key=?",
                      (_enc_secret, repo_key))
            c.execute("SELECT webhook_secret FROM managed_repos WHERE repo_key=?", (repo_key,))
            row = c.fetchone()
            _mg_db.commit()
        ok = bool(row and _decode_webhook_secret(str(row[0] or ""), repo_key=repo_key) == str(secret))
        _audit_webhook_secret_write("webhook.rebuild", repo_key, "secret_written", ok,
                                    actor_user_id=actor_user_id)
        return ok
    except Exception as e:
        log.warning(f"set_managed_repo_webhook_secret: write failed ({repo_key}): {e}")
        _audit_webhook_secret_write("webhook.rebuild", repo_key, "secret_write_failed",
                                    False, actor_user_id=actor_user_id)
        return False


def set_managed_repo_webhook_id(repo_key: str, webhook_id: int) -> bool:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    try:
        wid = int(webhook_id or 0)
    except (TypeError, ValueError):
        return False
    if not repo_key or wid <= 0:
        return False
    try:
        with db_lock:
            c = _mg_db.cursor()
            
            
            c.execute("UPDATE managed_repos SET webhook_id=? "
                      "WHERE repo_key=? AND COALESCE(webhook_id,0)=0", (wid, repo_key))
            c.execute("SELECT webhook_id FROM managed_repos WHERE repo_key=?", (repo_key,))
            row = c.fetchone()
            _mg_db.commit()
        return bool(row and int(row[0] or 0) == wid)
    except Exception as e:
        log.warning(f"set_managed_repo_webhook_id: write failed ({repo_key}): {e}")
        return False


def _get_raw_managed_webhook_secret(repo_key: str) -> str:
    try:
        from src.kernel.repo_key import to_repo_key
        repo_key = to_repo_key(repo_key)
        if not repo_key:
            return ""
        with db_lock:
            c = _mg_db.cursor()
            c.execute("SELECT webhook_secret FROM managed_repos WHERE repo_key=? LIMIT 1", (repo_key,))
            row = c.fetchone()
            return str(row[0] or "") if row else ""
    except Exception as e:  
        log.warning(f"_get_raw_managed_webhook_secret failed ({repo_key}): {e}")
        return ""


def get_webhook_secret(repo_key: str) -> str:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    if not repo_key:
        return ""
    _raw_ws = ""
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "SELECT webhook_secret FROM managed_repos WHERE repo_key=? LIMIT 1",
                (repo_key,),
            )
            row = c.fetchone()
            if row and row[0]:
                
                _raw_ws = row[0]
    except Exception as e:
        log.warning(f"get_webhook_secret: query managed_repos failed: {e}")
    return _decode_webhook_secret(_raw_ws, repo_key=repo_key)

def get_webhook_verify_token(repo_key: str) -> str:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    if not repo_key:
        return ""
    
    _raw_ws = ""
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("SELECT webhook_secret FROM managed_repos WHERE repo_key=? LIMIT 1", (repo_key,))
            row = c.fetchone()
            if row and row[0]:
                _raw_ws = row[0]
    except Exception as e:
        log.warning(f"get_webhook_verify_token: query webhook_secret failed: {e}")
    
    if _raw_ws:
        _dec_ws = _decode_webhook_secret(_raw_ws, repo_key=repo_key)
        if _dec_ws:
            return _dec_ws
    
    _is_github = repo_key.startswith("github:")
    _wt_field = "github_webhook_token" if _is_github else "gitcode_webhook_token"
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(f"SELECT {_wt_field} FROM managed_repos WHERE repo_key=? LIMIT 1", (repo_key,))
            row = c.fetchone()
            if row and row[0]:
                
                
                
                from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
                _wt = decrypt_field_or_empty(row[0], field="webhook_token", repo_key=repo_key)
                if _wt:
                    return _wt
                
    except Exception as e:
        log.warning(f"get_webhook_verify_token: query {_wt_field} failed: {e}")
    
    return get_repo_bot_token_no_global(repo_key) or ""

def get_host_vcs_username(repo_key: str, provider: str = "") -> str:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    if not repo_key:
        return ""
    
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("SELECT host_vcs_username FROM managed_repos WHERE repo_key=? LIMIT 1", (repo_key,))
            row = c.fetchone()
            if row and row[0]:
                return row[0]
    except Exception as e:
        log.warning(f"get_host_vcs_username: query managed_repos failed: {e}")
    
    if not provider:
        
        
        
        from src.kernel.repo_key import parse_repo_key
        provider = parse_repo_key(repo_key)[0]
    host_user_id = get_host_user_id(repo_key)
    if str(host_user_id or "") not in ("", "0"):
        try:
            c2 = _mg_db.cursor()
            c2.execute(
                "SELECT external_login FROM external_identities "
                "WHERE grape_user_id=? AND provider=? AND status IN (1, 4) LIMIT 1",
                (host_user_id, provider),
            )
            row = c2.fetchone()
            if row and row[0]:
                return row[0]
        except Exception as e:
            log.warning(f"get_host_vcs_username: query external_identities failed: {e}")
    return ""

def sync_host_vcs_username(repo_key: str, login: str):
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    if not repo_key or not login:
        return
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("UPDATE managed_repos SET host_vcs_username=? WHERE repo_key=? AND (host_user_id IS NOT NULL AND host_user_id != '' AND host_user_id != '0')",
                      (login, repo_key))
            _mg_db.commit()
    except Exception as e:
        log.warning(f"sync_host_vcs_username: update failed: {e}")

def get_repo_token_with_refresh(repo_key: str) -> str:
    from src.kernel.token_resolver import TokenResolver
    from src.domains.mgmt.vcs import create_provider_from_repo_key
    provider = create_provider_from_repo_key(repo_key)
    return TokenResolver(provider).get_token(repo_key)


def get_repo_token_for(repo_key: str) -> str:
    from src.domains.mgmt.vcs import create_provider_from_repo_key
    _prov = create_provider_from_repo_key(repo_key)
    try:
        return _prov.resolve_repo_token(repo_key) or ""
    except Exception as e:
        log.warning(f"get_repo_token_for failed (repo_key={repo_key}): {e}")
        return ""

def _is_user_token_repo(repo_key: str) -> bool:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    if not repo_key:
        return False
    
    
    
    _hid = get_host_user_id(repo_key)
    if str(_hid or "") not in ("", "0"):
        
        pass
    else:
        
        try:
            with db_lock:
                c = _mg_db.cursor()
                
                if _rt.read_one_any("devops_agent_session_repo_token", (repo_key,)):
                    return False
        except Exception:
            pass
    
    
    
    if _hid == 0:
        try:
            with db_lock:
                c = _mg_db.cursor()
                c.execute(
                    "SELECT bot_gitcode_token FROM managed_repos "
                    "WHERE repo_key=? AND bot_gitcode_token IS NOT NULL "
                    "AND bot_gitcode_token!='' LIMIT 1",
                    (repo_key,),
                )
                if c.fetchone():
                    return False
        except Exception:
            pass
    
    
    
    if _hid == 0:
        if _get_global_bot_token():
            return False
    
    return str(_hid or "") not in ("", "0")

def _is_github_user_token_repo(repo_key: str) -> bool:
    from src.kernel.repo_key import to_repo_key, parse_repo_key
    repo_key = to_repo_key(repo_key, provider="github")
    if not repo_key:
        return False
    provider, _, _ = parse_repo_key(repo_key)
    if provider != "github":
        return False
    
    
    _hid = get_host_user_id(repo_key)
    if _hid == 0:
        try:
            with db_lock:
                c = _mg_db.cursor()
                c.execute(
                    "SELECT bot_github_token FROM managed_repos "
                    "WHERE repo_key=? AND bot_github_token!='' LIMIT 1",
                    (repo_key,),
                )
                if c.fetchone():
                    return False
        except Exception:
            pass
    
    
    if _hid == 0:
        try:
            from src.kernel.repo_key import parse_repo_key as _prk
            from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username, get_user_identities_with_tokens
            _prov, owner, _name = _prk(repo_key)
            if owner:
                acc = get_grape_account_by_username(owner)
                if acc:
                    for i in get_user_identities_with_tokens(acc["id"], strict=True):
                        if i.get("provider") == "github" and i.get("access_token"):
                            return False
        except Exception as e:
            
            
            log.warning(f"user token degrade check: read external_identities failed "
                        f"(credential_unavailable: mgmt_read_failed, repo={repo_key}): {e}")
    
    
    
    if _hid == 0:
        if get_global_github_bot_token():
            return False
    
    return str(_hid or "") not in ("", "0")

def get_github_token(repo_key: str = "") -> str:
    from src.kernel.token_resolver import TokenResolver
    from src.domains.mgmt.vcs import create_provider
    token = TokenResolver(create_provider("github")).get_token(repo_key)
    if token:
        return token
    
    try:
        from src.kernel.repo_key import parse_repo_key, to_repo_key
        repo_key = to_repo_key(repo_key, provider="github")
        if not repo_key:
            return ""
        _prov, owner, _name = parse_repo_key(repo_key)
        if owner:
            from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username, get_user_identities_with_tokens
            acc = get_grape_account_by_username(owner)
            if acc:
                for i in get_user_identities_with_tokens(acc["id"], strict=True):
                    if i.get("provider") == "github" and i.get("access_token"):
                        return i["access_token"]
    except Exception as e:
        log.warning(f"get_github_token: D32-patch fallback failed "
                    f"(credential_unavailable: mgmt_read_failed): {e}")
    return ""

def _query_path_b_repos(provider: str = "gitcode") -> list[dict]:
    try:
        with db_lock:
            c = _mg_db.cursor()
            
            
            from src.domains.mgmt.vcs import create_provider as _cp_pb
            _tok_col = _cp_pb(provider).token_storage_field()
            _prefix_clause = _path_b_prefix_clause(provider)
            
            
            
            if not _tok_col:
                
                
                _has_bot = _insight_public.repo_keys_with_nonempty_credential("bot")
                c.execute(
                    "SELECT repo_key, repo_owner, repo_name, host_user_id FROM managed_repos "
                    f"WHERE (host_user_id IS NOT NULL AND host_user_id != '' AND host_user_id != '0') "
                    f"AND {_prefix_clause} "
                )
                rows = [r for r in (c.fetchall() or []) if r[0] not in _has_bot]
                return [
                    {"repo_key": r[0], "repo_owner": r[1], "repo_name": r[2], "host_user_id": r[3]}
                    for r in (rows or [])
                ]
            c.execute(
                "SELECT repo_key, repo_owner, repo_name, host_user_id FROM managed_repos "
                f"WHERE ({_tok_col} IS NULL OR {_tok_col}='') "
                f"AND (host_user_id IS NOT NULL AND host_user_id != '' AND host_user_id != '0') AND {_prefix_clause}"
            )
            rows = c.fetchall()
        return [
            {"repo_key": r[0], "repo_owner": r[1], "repo_name": r[2], "host_user_id": r[3]}
            for r in (rows or [])
        ]
    except Exception as e:
        log.warning(f"_query_path_b_repos: query failed: {e}")
        return []

def _update_repo_bot_token(repo_key: str, bot_token: str, provider: str = "gitcode",
                           webhook_token: str = "", webhook_id: str = "",
                           webhook_url: str = "", preserve_webhook_secret: bool = False):
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    
    
    _wh_id = 0
    if webhook_id:
        try:
            _wh_id = int(webhook_id)
        except (ValueError, TypeError):
            _wh_id = 0
    try:
        from src.domains.mgmt.vcs import create_provider
        _prov = create_provider(provider)
        _tok_col = _prov.token_storage_field()
        _wt_col = _prov.webhook_token_field()
        import re as _re
        
        
        
        
        
        _card_cols = bool(_tok_col and _wt_col)
        if _card_cols:
            for _col in (_tok_col, _wt_col):
                if not _re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", _col or ""):
                    raise ValueError(f"非法存储列名: {_col!r}")
        
        
        
        
        _owner_mode = _owner_webhook_provider(provider)
        
        
        _raw_secret_before = _get_raw_managed_webhook_secret(repo_key) if preserve_webhook_secret else ""
        _current_webhook_secret = _decode_webhook_secret(_raw_secret_before, repo_key=repo_key) if preserve_webhook_secret else ""
        with db_lock:
            c = _mg_db.cursor()
            if _card_cols:
                if _owner_mode:
                    
                    
                    
                    c.execute(
                        f"UPDATE managed_repos SET {_tok_col}=?, host_user_id='', "
                        f"bot_token_status='', {_wt_col}=?, "
                        f"webhook_id=COALESCE(NULLIF(?, 0), webhook_id) WHERE repo_key=?",
                        (_encrypt_repo_secret(bot_token),
                         _encrypt_repo_secret(webhook_token or bot_token),
                         _wh_id, repo_key),
                    )
                else:
                    if preserve_webhook_secret:
                        c.execute(
                            f"UPDATE managed_repos SET {_tok_col}=?, host_user_id='', "
                            f"bot_token_status='', {_wt_col}='', webhook_id=? WHERE repo_key=?",
                            (_encrypt_repo_secret(bot_token), _wh_id, repo_key),
                        )
                    else:
                        
                        c.execute(
                            f"UPDATE managed_repos SET {_tok_col}=?, host_user_id='', webhook_secret='', "
                            f"bot_token_status='', {_wt_col}=?, webhook_id=? WHERE repo_key=?",
                            (_encrypt_repo_secret(bot_token), _encrypt_repo_secret(webhook_token or bot_token),
                             _wh_id, repo_key),
                        )
            else:
                
                if preserve_webhook_secret:
                    c.execute(
                        "UPDATE managed_repos SET host_user_id='', "
                        "bot_token_status='', webhook_id=? WHERE repo_key=?",
                        (_wh_id, repo_key),
                    )
                else:
                    c.execute(
                        "UPDATE managed_repos SET host_user_id='', webhook_secret='', "
                        "bot_token_status='', webhook_id=? WHERE repo_key=?",
                        (_wh_id, repo_key),
                    )
            
            
            
            
            
            
            
            _upsert_repo_credential(c, repo_key, "bot", bot_token)
            
            
            _secret_stable = True
            if preserve_webhook_secret:
                try:
                    _raw_now = c.execute(
                        "SELECT webhook_secret FROM managed_repos WHERE repo_key=? LIMIT 1",
                        (repo_key,)).fetchone()
                    _raw_now = str((_raw_now or ("",))[0] or "")
                    _secret_stable = (_raw_now == _raw_secret_before)
                except Exception as _re:
                    log.warning(f"_update_repo_bot_token: verify webhook_secret snapshot failed "
                                f"({repo_key}): {_re}")
                    _secret_stable = False
                _wv = _current_webhook_secret if _secret_stable else ""
                if not _secret_stable:
                    log.warning(f"_update_repo_bot_token: webhook_secret changed concurrently for "
                                f"{repo_key}; skip stale rc webhook write")
            else:
                _wv = webhook_token or bot_token or ""
            if _wv:
                _upsert_repo_credential(c, repo_key, "webhook", _wv)
            
            
            
            
            if not _card_cols:
                try:
                    _mr_cols = {r[1] for r in c.execute("PRAGMA table_info(managed_repos)").fetchall()}
                    _blank = [f"bot_{provider}_token", f"{provider}_webhook_token"]
                    _blank = [b for b in _blank if b in _mr_cols]
                    if _blank:
                        c.execute(
                            "UPDATE managed_repos SET "
                            + ", ".join(f"{_b}=''" for _b in _blank)
                            + " WHERE repo_key=?", (repo_key,))
                except Exception as _be:
                    log.warning(f"_update_repo_bot_token: legacy column blank-out skipped ({_be})")
            
            
            if webhook_url:
                try:
                    c.execute("UPDATE managed_repos SET webhook_url=? WHERE repo_key=?",
                              ((webhook_url or "").strip(), repo_key))
                except Exception as _wu_e:
                    log.warning(f"_update_repo_bot_token: webhook_url write skipped ({_wu_e})")
            _mg_db.commit()
    except Exception as e:
        log.warning(f"_update_repo_bot_token: update failed: {e}")

def auto_upgrade_path_b_repos(provider: str, bot_token: str, bot_username: str):
    import time
    log.info(f"auto_upgrade_path_b_repos: starting for provider={provider}, repos to check")
    repos = _query_path_b_repos(provider)
    if not repos:
        log.info(f"auto_upgrade_path_b_repos: no path B repos to upgrade for {provider}")
        return
    log.info(f"auto_upgrade_path_b_repos: {len(repos)} path B repos to upgrade for {provider}")
    upgraded = 0
    skipped = 0
    for repo in repos:
        try:
            
            
            
            host_user_id = repo["host_user_id"]
            host_token = ""
            from src.api.deps import get_user_token_for
            from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
            acc = get_grape_account_by_id(host_user_id)
            if acc and acc.get("username"):
                host_token = get_user_token_for(acc["username"], host_user_id, provider=provider) or ""
            if not host_token:
                skipped += 1
                continue  

            
            
            
            owner = repo["repo_owner"]
            repo_name = repo["repo_name"]
            from src.domains.mgmt.vcs import create_provider
            _prov = create_provider(provider)
            if not _prov.add_collaborator(host_token, owner, repo_name, bot_username):
                skipped += 1
                log.warning(f"auto_upgrade: add_collaborator failed for {repo['repo_key']} (provider={provider}), skipping")
                continue
            
            if not _prov.accept_collaborator_invite(bot_token, owner, repo_name):
                skipped += 1
                log.warning(f"auto_upgrade: accept_collaborator_invite failed for {repo['repo_key']} (provider={provider}), skipping")
                continue

            
            
            
            _rk = repo["repo_key"]
            _new_hook_id = _rebuild_webhook_with_bot_token(_rk, bot_token, provider)
            if not _new_hook_id:
                log.warning(f"auto_upgrade: webhook rebuild failed for {_rk}, "
                            f"DB token written but webhook may need manual repair")
                
                
                _update_repo_bot_token(_rk, bot_token, provider,
                                       webhook_token=bot_token, webhook_id="",
                                       preserve_webhook_secret=True)
                upgraded += 1
                _webhook_rebuild_failed = getattr(auto_upgrade_path_b_repos, '_webhook_rebuild_failed', 0) + 1
                setattr(auto_upgrade_path_b_repos, '_webhook_rebuild_failed', _webhook_rebuild_failed)
            else:
                _update_repo_bot_token(_rk, bot_token, provider,
                                       webhook_token=bot_token, webhook_id=_new_hook_id,
                                       preserve_webhook_secret=True,
                                       
                                       webhook_url=_webhook_url_for_provider(get_webhook_url(), provider))
                upgraded += 1
            
            time.sleep(1)
        except Exception as e:
            skipped += 1
            log.warning(f"auto_upgrade_path_b_repos: upgrade failed for {repo.get('repo_key')}: {e}")
            continue
    _wbf = getattr(auto_upgrade_path_b_repos, '_webhook_rebuild_failed', 0)
    if _wbf:
        log.info(f"auto_upgrade_path_b_repos: done for {provider}: upgraded={upgraded}, skipped={skipped}, webhook_rebuild_failed={_wbf}")
        setattr(auto_upgrade_path_b_repos, '_webhook_rebuild_failed', 0)  
    else:
        log.info(f"auto_upgrade_path_b_repos: done for {provider}: upgraded={upgraded}, skipped={skipped}")
    
    if upgraded > 0:
        log.info(f"auto_upgrade_path_b_repos: {upgraded} repos upgraded from path B to path A for {provider}. "
                 f"Host comments will no longer be self-loop filtered. Webhook rebuilt with bot token.")

def get_agent_bot_token(repo_key: str) -> str:
    return get_gitcode_token(repo_key=repo_key)

def get_user_gitcode_token(user_id: str) -> str:
    return get_user_platform_token(user_id, "gitcode")

def get_user_github_token_by_id(user_id: str) -> str:
    return get_user_platform_token(user_id, "github")

def get_user_github_token(user_id: str) -> str:
    return get_user_github_token_by_id(user_id)

def _get_username_by_id(user_id: int) -> str:
    try:
        from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
        acc = get_grape_account_by_id(user_id)
        return acc["username"] if acc else ""
    except Exception:
        return ""

def refresh_gitcode_oauth_token(user_id: int) -> str | None:
    return refresh_oauth_token(user_id, "gitcode")

def get_webhook_token_by_repo(full_name: str, provider: str = "") -> str:
    from src.kernel.repo_key import to_repo_key
    _kind, _raw, _rc_key = "", "", ""
    with db_lock:
        c = _mg_db.cursor()
        if provider:
            _pk = to_repo_key(full_name, provider=provider)
            _rc_key = _pk
            try:
                c.execute("SELECT webhook_secret FROM managed_repos WHERE repo_key=? LIMIT 1", (_pk,))
                row = c.fetchone()
            except Exception:
                row = None
            if row and row[0]:
                _kind, _raw = "secret", row[0]
            else:
                
                
                
                
                try:
                    from src.domains.runtime.public import get_platform_card
                    _wt_col = (getattr(get_platform_card(provider), "webhook_token_field", "") or "") \
                        if provider else ""
                    if _wt_col:
                        c.execute(
                            f"SELECT {_wt_col} FROM managed_repos "
                            "WHERE repo_key=? LIMIT 1", (_pk,))
                        row = c.fetchone()
                        if row and row[0]:
                            _kind, _raw = "column", row[0]
                except Exception:
                    pass
                if not _kind:
                    _kind = "rc"
        
        else:
            gc_key = to_repo_key(full_name)  
            gh_key = to_repo_key(full_name, provider="github")
            _rc_key = gc_key
            _cols = 3
            try:
                c.execute(
                    "SELECT webhook_secret, gitcode_webhook_token, github_webhook_token FROM managed_repos WHERE repo_key IN (?, ?) ORDER BY webhook_secret DESC LIMIT 1",
                    (gc_key, gh_key)
                )
                row = c.fetchone()
            except Exception:
                
                c.execute(
                    "SELECT gitcode_webhook_token, github_webhook_token FROM managed_repos WHERE repo_key IN (?, ?) ORDER BY gitcode_webhook_token DESC LIMIT 1",
                    (gc_key, gh_key)
                )
                row = c.fetchone()
                _cols = 2
            if not row:
                
                _kind = "rc"
            elif _cols == 3:
                
                if row[0]:
                    _kind, _raw = "secret", row[0]
                else:
                    _kind, _raw = "column", (row[2] or row[1] or "")
            else:
                _kind, _raw = "column", (row[1] or row[0] or "")
    
    if _kind == "secret":
        
        _dec = _decode_webhook_secret(_raw, repo_key=_rc_key)
        if _dec:
            return _dec
        return get_repo_credential_value(_rc_key, "webhook") or ""
    if _kind == "column":
        
        from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
        _tok = decrypt_field_or_empty(_raw, field="webhook_token", repo_key=_rc_key)
        if _tok:
            return _tok
        return get_repo_credential_value(_rc_key, "webhook") or ""
    return get_repo_credential_value(_rc_key, "webhook") or ""


class RepoPrecheckError(RuntimeError):
    pass


class RepoManagedRowDeleteError(RuntimeError):
    pass


class RepoCredentialCleanupError(RuntimeError):
    pass


def remove_managed_repo(repo_key: str) -> dict | None:
    from src.kernel.repo_key import from_repo_key
    
    
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("SELECT full_name, webhook_id FROM managed_repos WHERE repo_key=?", (repo_key,))
            row = c.fetchone()
    except Exception as e:
        log.warning(f"Remove managed repo precheck failed: {e}")
        raise RepoPrecheckError(str(e)) from e
    if not row:
        return None
    
    try:
        from src.domains.insight import public as _insight_public
        _insight_public.delete_repo_credentials(repo_key, ("bot", "webhook"))
    except Exception as e:
        log.warning(f"Remove repo credentials failed repo={repo_key}: {e}")
        raise RepoCredentialCleanupError(str(e)) from e
    
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
            c.execute("UPDATE user_repos SET is_join=0 WHERE repo_key=?", (repo_key,))
            
            
            _mg_db.commit()
            return {"full_name": from_repo_key(repo_key), "webhook_id": row[1]}
    except Exception as e:
        log.warning(f"Remove managed repo failed: {e}")
        raise RepoManagedRowDeleteError(str(e)) from e

def get_all_managed_repos() -> list[dict]:
    from src.kernel.repo_key import from_repo_key
    with db_lock:
        c = _mg_db.cursor()
        c.execute("SELECT repo_key, repo_owner, repo_name, full_name, webhook_id, created_at, host_status"
                  " FROM managed_repos ORDER BY full_name")
        return [{"repo_key": r[0], "repo_owner": r[1], "repo_name": r[2],
                 "full_name": from_repo_key(r[0]), "webhook_id": r[4], "created_at": r[5],
                 "host_status": r[6] or ""} for r in c.fetchall()]

def get_all_bot_usernames() -> list[str]:
    result = []
    with db_lock:
        c = _mg_db.cursor()
        try:
            c.execute("SELECT DISTINCT bot_username FROM managed_repos WHERE bot_username IS NOT NULL AND bot_username!=''")
            for row in c.fetchall():
                result.append(row[0])
        except Exception:
            pass
    
    result.extend(get_global_bot_usernames())
    return list(set(r for r in result if r))

def get_meta_value(key: str) -> str:
    
    
    from src.domains.runtime import public as _rt  
    try:
        return _rt.get_meta_value_any(key)
    except Exception as e:  
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            
            log.debug(f"get_meta_value skipped (no local table): {key}: {e}")
        else:
            log.warning(f"get_meta_value failed: {key}: {e}")
        return ""

def set_meta_value(key: str, value: str):
    
    from src.domains.runtime import public as _rt  
    try:
        _rt.set_meta_value_any(key, value)
    except Exception as e:  
        log.warning(f"set_meta_value failed: {key}: {e}")

def get_server_base_url() -> str:
    try:
        from src.kernel.config import read_server_config
        _sb = (read_server_config().get("server_base_url") or "").strip().rstrip("/")
        if _sb:
            return _sb
    except Exception:
        pass
    try:
        base = get_meta_value("server_base_url") or ""
        if base:
            return base.rstrip("/")
        wu = get_webhook_url() or ""
        if wu:
            base = wu.rstrip("/")
            for suffix in ("/webhook/gitcode", "/webhook"):
                if base.endswith(suffix):
                    return base[: -len(suffix)]
            return base
    except Exception:
        pass
    
    _port = os.environ.get("GRAPE_PORT", "3000")
    return f"http://localhost:{_port}"

def _server_base_url_configured_value() -> str:
    try:
        from src.kernel.config import read_server_config
        _sb = (read_server_config().get("server_base_url") or "").strip().rstrip("/")
        if _sb:
            return _sb
    except Exception:
        pass
    try:
        return (get_meta_value("server_base_url") or "").strip().rstrip("/")
    except Exception:
        return ""


def get_configured_server_base_url() -> str:
    return _server_base_url_configured_value()

_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "0.0.0.0", "[::1]", "::1")

def is_server_base_url_configured() -> bool:
    if _split_face_public("browser_callback_url") or _split_face_public("worker_connect_url"):
        return True
    base = _server_base_url_configured_value()
    if not base:
        return False
    _host = base.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower()
    return _host not in _LOOPBACK_HOSTS

def _split_face_public(key: str) -> bool:
    _v = _split_url_configured_value(key)
    if not _v:
        return False
    _host = _v.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower()
    return _host not in _LOOPBACK_HOSTS

def _split_face_warning(key: str) -> str:
    _v = _split_url_configured_value(key)
    _host = _v.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower()
    _usage = "浏览器回调" if key == "browser_callback_url" else "worker 回连"
    return (
        f"{key} 当前指向本机回环地址 {_v}，{_usage}对外不可达；"
        f"请在 configs/server-config.json 配置对外可访问地址后重启。"
    )

def get_server_base_url_warning() -> str:
    
    for _key in ("browser_callback_url", "worker_connect_url"):
        if _split_url_configured_value(_key) and not _split_face_public(_key):
            return _split_face_warning(_key)
    
    if is_server_base_url_configured():
        return ""
    base = _server_base_url_configured_value()
    if base:
        return (
            "server_base_url 当前指向本机回环地址 " + base +
            "，OAuth 回调与安装命令对第三方平台不可达；"
            "请在 configs/server-config.json 配置对外可访问基址（如 https://grape.example.com）后重启。"
        )
    return (
        "未配置对外可访问基址（server_base_url 或拆分项 browser_callback_url/worker_connect_url）："
        "OAuth 回调与安装命令将默认指向 http://localhost:3000，"
        "第三方平台无法回访导致登录/托管不可用；"
        "请在 configs/server-config.json 配置 server_base_url（如 https://grape.example.com）"
        "或分别配置 browser_callback_url / worker_connect_url 后重启。"
        "配置示例见 configs/server-config.example.json。"
    )

def get_webhook_url() -> str:
    global _WEBHOOK_URL_SEEDED, _WEBHOOK_URL_DIVERGENCE_CHECKED
    try:
        _wh = (get_meta_value("webhook_url") or "").strip()
        if _wh:
            
            
            
            if not _WEBHOOK_URL_DIVERGENCE_CHECKED:
                _WEBHOOK_URL_DIVERGENCE_CHECKED = True
                try:
                    from src.kernel.config import read_server_config
                    _file_wh = (read_server_config().get("webhook_url") or "").strip()
                except Exception:
                    _file_wh = ""
                if _file_wh and (normalize_webhook_address(_file_wh)
                                 != normalize_webhook_address(_wh)):
                    log.warning(
                        "get_webhook_url: meta.webhook_url 与 configs/server-config.json "
                        f"不一致（meta={_wh}, server-config={_file_wh}），"
                        "运行时以 meta（Admin 控制台）为准；修改 server-config.json 不再生效")
            return _wh
    except Exception:
        pass
    
    try:
        from src.kernel.config import read_server_config
        _seed = (read_server_config().get("webhook_url") or "").strip()
        if _seed:
            if not _WEBHOOK_URL_SEEDED:
                _WEBHOOK_URL_SEEDED = True
                try:
                    set_meta_value("webhook_url", _seed)
                    log.info("get_webhook_url: seeded meta.webhook_url from server-config.json")
                except Exception as _se:
                    log.warning(f"get_webhook_url: seed meta.webhook_url failed: {_se}")
            return _seed
    except Exception:
        pass
    return ""



_WEBHOOK_URL_SEEDED = False



_WEBHOOK_URL_DIVERGENCE_CHECKED = False


def normalize_webhook_address(url: str) -> str:
    import urllib.parse as _up
    _raw = (url or "").strip()
    if not _raw:
        return ""
    try:
        _u = _up.urlsplit(_raw)
    except Exception:
        return _raw.rstrip("/").lower()
    if not _u.scheme or not _u.netloc:
        return _raw.rstrip("/").lower()
    _scheme = _u.scheme.lower()
    _netloc = _u.netloc.lower()
    
    if (_scheme == "https" and _netloc.endswith(":443")) or \
            (_scheme == "http" and _netloc.endswith(":80")):
        _netloc = _netloc.rsplit(":", 1)[0]
    _path = (_u.path or "").rstrip("/")
    return f"{_scheme}://{_netloc}{_path}"


def webhook_authority_provider(repo_key: str) -> str:
    from src.kernel.repo_key import parse_repo_key
    try:
        return parse_repo_key(repo_key or "")[0] or "gitcode"
    except Exception:  
        return "gitcode"


def webhook_state_for_row(webhook_id: int, registered_url: str,
                          authority_url: str = "", provider: str = "") -> str:
    try:
        _hid = int(webhook_id or 0)
    except (TypeError, ValueError):
        _hid = 0
    if _hid <= 0:
        return "absent"
    _registered = normalize_webhook_address(registered_url)
    if not _registered:
        return "unknown"
    _auth_raw = authority_url if authority_url else get_webhook_url()
    if provider:
        _auth_raw = _rebuild_webhook_url_for_provider(_auth_raw, provider)
    _authority = normalize_webhook_address(_auth_raw)
    if not _authority:
        return "unknown"
    if _registered == _authority or _registered.startswith(_authority + "/"):
        return "ok"
    return "stale"


def get_managed_webhook_url(repo_key: str) -> str:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("SELECT COALESCE(webhook_url,'') FROM managed_repos WHERE repo_key=?", (repo_key,))
            row = c.fetchone()
            return (row[0] or "") if row else ""
    except Exception as e:
        log.warning(f"Get managed webhook url failed: {e}")
        return ""


def webhook_state(repo_key: str) -> str:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("SELECT webhook_id, COALESCE(webhook_url,'') FROM managed_repos "
                      "WHERE repo_key=?", (repo_key,))
            row = c.fetchone()
    except Exception as e:
        log.warning(f"webhook_state: read failed for {repo_key}: {e}")
        return "unknown"
    if not row:
        return "absent"
    return webhook_state_for_row(row[0], row[1], get_webhook_url(),
                                 provider=webhook_authority_provider(repo_key))


_TRUSTED_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _parse_host_port(raw: str) -> tuple[str, str] | None:
    import ipaddress

    if not isinstance(raw, str):
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return None
    raw = raw.strip().lower()
    if not raw or len(raw) > 300:
        return None
    if any(ch in raw for ch in ("@", "/", "\\", "?", "#", ",")):
        return None
    if any(ch.isspace() for ch in raw):
        return None
    host = ""
    port = ""
    if raw.startswith("["):
        _m = re.fullmatch(r"\[([0-9a-f:.]+)\](?::(\d{1,5}))?", raw)
        if not _m:
            return None
        try:
            _ip = ipaddress.ip_address(_m.group(1))
        except ValueError:
            return None
        if _ip.version != 6:
            return None
        host = f"[{_m.group(1)}]"
        port = _m.group(2) or ""
    else:
        if raw.count(":") > 1:
            return None
        if ":" in raw:
            host, port = raw.split(":", 1)
            if not port:
                return None
        else:
            host = raw
        if not host or len(host) > 253:
            return None
        for _label in host.split("."):
            if not _TRUSTED_HOST_LABEL_RE.fullmatch(_label):
                return None
    if port:
        if not port.isdigit() or not (1 <= int(port) <= 65535):
            return None
        port = str(int(port))
    return host, port


def _is_loopback_host(host: str) -> bool:
    import ipaddress

    _h = (host or "").strip("[]").lower()
    if _h == "localhost":
        return True
    try:
        _ip = ipaddress.ip_address(_h)
    except ValueError:
        return False
    return _ip.is_loopback or _ip.is_unspecified


def _trusted_host_entries() -> list[tuple[str, str]]:
    _trusted = os.environ.get("TRUSTED_HOSTS", "").strip()
    if not _trusted:
        return []
    _entries = []
    for _item in _trusted.split(","):
        _parsed = _parse_host_port(_item)
        if _parsed:
            _entries.append(_parsed)
    return _entries


def resolve_trusted_base_url(host: str, forwarded_host: str = "",
                             forwarded_proto: str = "") -> str:
    _entries = _trusted_host_entries()
    if not _entries:
        return ""
    raw = (forwarded_host or host or "")
    _parsed = _parse_host_port(raw)
    if not _parsed:
        log.warning(f"resolve_trusted_base_url: invalid host header, rejected")
        return ""
    _host, _port = _parsed
    if _is_loopback_host(_host):
        return ""
    _matched = False
    for _t_host, _t_port in _entries:
        if _host != _t_host:
            continue
        if _t_port and _t_port != _port:
            continue
        _matched = True
        break
    if not _matched:
        log.warning(f"resolve_trusted_base_url: host '{_host}' not in TRUSTED_HOSTS, rejected")
        return ""
    proto = (forwarded_proto or "").split(",")[0].strip().lower()
    if proto not in ("http", "https"):
        if proto:
            log.warning(f"resolve_trusted_base_url: invalid proto '{proto}', rejected")
            return ""
        proto = "http"
    _authority = f"{_host}:{_port}" if _port else _host
    return f"{proto}://{_authority}"


def detect_webhook_from_host(host: str, forwarded_host: str = "", forwarded_proto: str = "") -> str:
    _base = resolve_trusted_base_url(host, forwarded_host, forwarded_proto)
    if not _base:
        return ""
    return f"{_base}/webhook/gitcode"

def migrate_oauth_providers():
    config_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))), "configs")

    
    new_path = os.path.join(config_dir, "oauth-providers.json")
    if os.path.exists(new_path):
        try:
            with open(new_path, encoding="utf-8") as f:
                data = json.load(f) or {}
        except Exception as e:
            log.warning(f"Failed to load oauth-providers.json: {e}")
            data = {}
        if data:
            try:
                _sync_providers_from_config(data)
            except Exception as e:
                log.warning(f"migrate_oauth_providers: sync from oauth-providers.json failed: {e}")
            return

    
    old_path = os.path.join(config_dir, "global-bot-token.json")
    if not os.path.exists(old_path):
        return
    try:
        with open(old_path, encoding="utf-8") as f:
            data = json.load(f) or {}
    except Exception as e:
        log.warning(f"Failed to load global-bot-token.json: {e}")
        return
    _oauth_keys = [
        ("gitcode_oauth_client_id", "oauth_gitcode_client_id"),
        ("gitcode_oauth_client_secret", "oauth_gitcode_client_secret"),
        ("github_oauth_client_id", "oauth_github_client_id"),
        ("github_oauth_client_secret", "oauth_github_client_secret"),
    ]
    loaded = []
    try:
        from src.domains.runtime import public as _rt  
        for src_key, meta_key in _oauth_keys:
            val = data.get(src_key, "") or ""
            if not val:
                continue
            
            if _rt.set_meta_if_absent(meta_key, val):
                loaded.append(meta_key)
        if loaded:
            log.info(f"Loaded OAuth credentials from global-bot-token.json (fallback): {loaded}")
    except Exception as e:
        log.warning(f"migrate_oauth_providers: fallback sync failed: {e}")

def _sync_providers_from_config(data: dict) -> None:
    from src.domains.platform.public import is_table_backed

    providers = [str(p or "").strip() for p in (data or {}).keys()]
    providers = [p for p in providers if p and not p.startswith("_")]
    if not providers:
        return
    if not is_table_backed():
        
        log.debug("oauth providers: table not ready, keep file cards as source: %s", providers)
        return
    log.info("OAuth providers source of truth is grape_t_oauth_channels "
             "(file cards are the import source); meta sync skipped: %s", providers)


def migrate_accounts_from_json():
    
    migrate_oauth_providers()

def link_user_provider(user_id: int, provider: str, external_id: str,
                        access_token: str, refresh_token: str = "") -> bool:
    provider_key = f"{provider}_oauth"
    try:
        with db_lock:
            c = _mg_db.cursor()
            
            
            c.execute("INSERT OR REPLACE INTO user_credentials (user_id, provider, kind, config_json, updated_at) VALUES (?,?,?,?,datetime('now'))",
                      (user_id, provider_key, "", json.dumps({
                          f"{provider}_id": external_id,
                          "access_token": access_token,
                          "refresh_token": refresh_token,
                          "fetched_at": int(time.time())
                      }, ensure_ascii=False)))
            _mg_db.commit()
            return True
    except Exception as e:
        log.warning(f"Link {provider} user failed: {e}")
        return False

def _read_refresh_token_from_identity(user_id: int, provider: str) -> str:
    try:
        from src.kernel.session_manager import db_lock as _sm_dl
        from src.domains.mgmt.auth.credential_crypto import decrypt
        with _sm_dl:
            c = _mg_db.cursor()
            try:
                c.execute(
                    "SELECT refresh_token FROM external_identities "
                    "WHERE grape_user_id=? AND provider=? AND status IN (1, 4)",
                    (user_id, provider),
                )
                row = c.fetchone()
            finally:
                try:
                    c.close()
                except Exception:
                    pass
        if not row or not row[0]:
            return ""
        try:
            return decrypt(row[0])
        except Exception as e:
            log.warning(f"refresh_oauth: decrypt refresh_token failed for "
                       f"user={user_id}, provider={provider}: {e}")
            return ""
    except Exception as e:
        log.warning(f"_read_refresh_token_from_identity failed: {e}")
        return ""

def _read_refresh_token_from_credentials(user_id: int, provider: str) -> str:
    cred = get_credential(user_id, provider, kind="oauth")
    if not cred or not cred.get("refresh_token"):
        return ""
    return cred["refresh_token"]




_REFRESH_MIN_INTERVAL_S = 60.0
_REFRESH_LAST: "dict[tuple, float]" = {}


def _read_access_token_from_identity(user_id: int, provider: str) -> str:
    try:
        from src.kernel.session_manager import db_lock as _sm_dl
        from src.domains.mgmt.auth.credential_crypto import decrypt
        with _sm_dl:
            c = _mg_db.cursor()
            try:
                c.execute(
                    "SELECT access_token FROM external_identities "
                    "WHERE grape_user_id=? AND provider=? AND status=1",
                    (user_id, provider))
                row = c.fetchone()
            finally:
                try:
                    c.close()
                except Exception:
                    pass
        if not row or not row[0]:
            return ""
        return decrypt(row[0])
    except Exception as e:
        log.warning(f"_read_access_token_from_identity failed: {e}")
        return ""


def mark_identity_reauth_required(user_id: int, provider: str, reason: str = "") -> None:
    try:
        from src.kernel.session_manager import db_lock as _sm_dl
        with _sm_dl:
            db.execute(
                "UPDATE external_identities SET status=4, updated_at=datetime('now') "
                "WHERE grape_user_id=? AND provider=? AND status=1",
                (user_id, provider))
            _mg_db.commit()
        log.warning(f"identity marked reauth-required: user={user_id} provider={provider} {reason}")
    except Exception as e:
        log.warning(f"mark_identity_reauth_required failed: {user_id}/{provider}: {e}")


def refresh_oauth_token(user_id: int, provider: str) -> str | None:
    import urllib.request, urllib.error, urllib.parse, json as _json

    
    rt = _read_refresh_token_from_identity(user_id, provider)
    if not rt:
        
        rt = _read_refresh_token_from_credentials(user_id, provider)
    if not rt:
        log.warning(f"refresh_oauth: no refresh_token for user={user_id}, provider={provider}")
        return None

    
    
    _last = _REFRESH_LAST.get((user_id, provider))
    if _last and (time.monotonic() - _last) < _REFRESH_MIN_INTERVAL_S:
        log.warning(f"refresh_oauth: backoff active ({_REFRESH_MIN_INTERVAL_S:.0f}s) "
                    f"user={user_id}, provider={provider} —— 跳过本轮刷新")
        return _read_access_token_from_identity(user_id, provider) or None

    
    
    
    from src.domains.mgmt.auth.providers import (
        CredentialDecryptError,
        get_client_credentials,
        get_provider,
    )

    try:
        client_id, client_secret = get_client_credentials(provider)
    except CredentialDecryptError as e:
        
        log.error(f"refresh_oauth: credential_decrypt_failed for user={user_id}, "
                  f"provider={provider}: {e}")
        return None
    if not client_id or not client_secret:
        log.warning(f"refresh_oauth: OAuth client_id/secret not configured for {provider}")
        return None

    
    cfg = get_provider(provider)
    if not cfg:
        log.warning(f"refresh_oauth: provider {provider} not configured")
        return None
    token_url = cfg["token_url"]

    
    try:
        req = urllib.request.Request(
            token_url,
            data=urllib.parse.urlencode({
                "grant_type": "refresh_token",
                "refresh_token": rt,
                "client_id": client_id,
                "client_secret": client_secret,
            }).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST"
        )
        resp = urllib.request.urlopen(req, timeout=10)
        token_data = _json.loads(resp.read())
    except urllib.error.HTTPError as e:
        
        
        body = ""
        try:
            body = e.read().decode(errors="replace")[:500]
        except Exception:
            pass
        if e.code == 400 or "invalid_grant" in body:
            log.warning(f"refresh_oauth: invalid_grant/400 → credential expired flow "
                        f"user={user_id}, provider={provider}")
            mark_identity_reauth_required(user_id, provider, "invalid_grant")
            return None
        log.warning(f"refresh_oauth: refresh failed (transient) for user={user_id}, provider={provider}: {e}")
        
        
        _new_rt = _read_refresh_token_from_identity(user_id, provider)
        if _new_rt and _new_rt != rt:
            log.info(f"refresh_oauth: retrying with updated refresh_token for user={user_id}, provider={provider}")
            try:
                req2 = urllib.request.Request(
                    token_url,
                    data=urllib.parse.urlencode({
                        "grant_type": "refresh_token",
                        "refresh_token": _new_rt,
                        "client_id": client_id,
                        "client_secret": client_secret,
                    }).encode(),
                    headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST"
                )
                resp2 = urllib.request.urlopen(req2, timeout=10)
                token_data = _json.loads(resp2.read())
            except Exception as e2:
                log.warning(f"refresh_oauth: retry also failed for user={user_id}, provider={provider}: {e2}")
                return None
        else:
            return None
    except Exception as e:
        log.warning(f"refresh_oauth: refresh failed for user={user_id}, provider={provider}: {e}")
        
        
        _new_rt = _read_refresh_token_from_identity(user_id, provider)
        if _new_rt and _new_rt != rt:
            log.info(f"refresh_oauth: retrying with updated refresh_token for user={user_id}, provider={provider}")
            try:
                req2 = urllib.request.Request(
                    token_url,
                    data=urllib.parse.urlencode({
                        "grant_type": "refresh_token",
                        "refresh_token": _new_rt,
                        "client_id": client_id,
                        "client_secret": client_secret,
                    }).encode(),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    method="POST"
                )
                resp2 = urllib.request.urlopen(req2, timeout=10)
                token_data = _json.loads(resp2.read())
            except Exception as e2:
                log.warning(f"refresh_oauth: retry also failed for user={user_id}, provider={provider}: {e2}")
                return None
        else:
            return None

    new_access = token_data.get("access_token", "")
    new_refresh = token_data.get("refresh_token", "")
    new_expires_in = token_data.get("expires_in", 0)
    if not new_access:
        log.warning(f"refresh_oauth: no access_token in response for user={user_id}, provider={provider}")
        return None

    
    from src.domains.mgmt.auth.grape_account_db import update_external_identity_tokens
    update_external_identity_tokens(
        user_id, provider,
        access_token=new_access,
        refresh_token=new_refresh,
        expires_in=new_expires_in,
    )
    _REFRESH_LAST[(user_id, provider)] = time.monotonic()

    
    
    cred = get_credential(user_id, provider, kind="oauth")
    new_cred = dict(cred) if cred else {}
    new_cred["access_token"] = new_access
    if new_refresh:
        new_cred["refresh_token"] = new_refresh
    new_cred["fetched_at"] = int(time.time())
    if new_expires_in:
        
        
        
        new_cred["token_expires_at"] = int(time.time()) + new_expires_in
        new_cred["expires_in"] = new_expires_in
    set_credential(user_id, provider, new_cred, kind="oauth")

    log.info(f"refresh_oauth: success for user={user_id}, provider={provider}")
    return new_access


init_db()

migrate_accounts_from_json()


_OLD_SKILL_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))), "skills", "custom")

if os.path.isdir(_OLD_SKILL_DIR) and _OLD_SKILL_DIR != SKILL_DIR:
    try:
        import shutil
        for uid_dir in os.listdir(_OLD_SKILL_DIR):
            src = os.path.join(_OLD_SKILL_DIR, uid_dir)
            if os.path.isdir(src):
                dst = os.path.join(SKILL_DIR, uid_dir)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                if not os.path.exists(dst):
                    shutil.move(src, dst)
                    log.info(f"Moved skill dir: {src} -> {dst}")
        if os.path.isdir(_OLD_SKILL_DIR) and not os.listdir(_OLD_SKILL_DIR):
            os.rmdir(_OLD_SKILL_DIR)
    except Exception as e:
        log.warning(f"Skill dir migration failed: {e}")

def init_user_repos_table():
    
    from src.kernel import table_ownership as _own_tbl
    if _own_tbl.should_skip("user_repos"):
        log.info("[DDL_SKIP] `user_repos`: owner=mgmt，非本域进程不建表")
        return
    with db_lock:
        db.execute(_USER_REPOS_DDL)
        for _col, _ddl in (
            ("vcs_role", "ALTER TABLE user_repos ADD COLUMN vcs_role TEXT DEFAULT ''"),
            ("vcs_role_state", "ALTER TABLE user_repos ADD COLUMN vcs_role_state TEXT DEFAULT ''"),
            ("vcs_role_at", "ALTER TABLE user_repos ADD COLUMN vcs_role_at TEXT DEFAULT ''"),
        ):
            try:
                db.execute(_ddl)
            except Exception:  
                pass
        _mg_db.commit()

def _ensure_favorites_user_id_text():
    from src.kernel.mysql_compat import get_db_backend
    if get_db_backend() != "mysql":
        return
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("SHOW COLUMNS FROM grape_t_user_repo_favorites LIKE 'user_id'")
            row = c.fetchone()
            if not row:
                return
            _type = str(row[1] or "").lower()
            if "char" in _type or "text" in _type:
                return
            
            c.execute("ALTER TABLE grape_t_user_repo_favorites "
                      "MODIFY COLUMN user_id VARCHAR(191) NOT NULL")
            _mg_db.commit()
            log.info("[DDL] grape_t_user_repo_favorites.user_id widened to VARCHAR(191) "
                     "(was %s) — Issue #4962 uuid anchor", _type)
    except Exception as e:  
        
        log.error("grape_t_user_repo_favorites.user_id widen FAILED on mysql: %s", e)


def init_user_repo_favorites_table():
    from src.kernel import table_ownership as _own_tbl
    if _own_tbl.should_skip("grape_t_user_repo_favorites"):
        log.info("[DDL_SKIP] `grape_t_user_repo_favorites`: owner=mgmt，非本域进程不建表")
        return
    with db_lock:
        db.execute(_USER_REPO_FAVORITES_DDL)
        _mg_db.commit()
    _ensure_favorites_user_id_text()

def save_user_repos(user_id: int, repos: list[dict], providers: list[str] | None = None,
                    declared_providers: set[str] | None = None):
    from src.kernel.repo_key import to_repo_key, parse_repo_key
    with db_lock:
        c = _mg_db.cursor()
        c.execute("SELECT repo_key FROM user_repos WHERE user_id=? AND is_join=1 AND is_admin=1", (user_id,))
        joined_keys = {row[0] for row in c.fetchall()}
        if providers is None:
            c.execute("DELETE FROM user_repos WHERE user_id=?", (user_id,))
        else:
            for _p in providers:
                
                
                
                _prefix = f"{_p}:"
                c.execute(
                    "DELETE FROM user_repos WHERE user_id=? AND substr(repo_key, 1, ?) = ?",
                    (user_id, len(_prefix), _prefix))
        
        
        
        
        if declared_providers:
            _declared = {str(p) for p in declared_providers}
            c.execute("SELECT DISTINCT repo_key FROM user_repos WHERE user_id=?", (user_id,))
            for (rk,) in c.fetchall():
                if parse_repo_key(rk or "")[0] not in _declared:
                    c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?",
                              (user_id, rk))
        for r in repos:
            full_name = r.get("full_name", "") or r.get("repo_key", "")
            
            repo_key = r.get("repo_key", "") or to_repo_key(full_name)
            is_join = 1 if repo_key in joined_keys else 0
            c.execute(
                "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, description, role, is_admin, is_join, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (user_id, repo_key, r.get("owner", ""), r.get("name", ""),
                 r.get("description", ""), r.get("role", ""), 1 if r.get("is_admin") else 0, is_join,
                 r.get("created_at", "") or "")
            )
        _mg_db.commit()

def get_user_repos(user_id: int | str, org_id: str = "") -> list[dict]:
    from src.kernel.repo_key import from_repo_key
    from src.kernel.bulk_read import reader
    with reader("mgmt") as c:
        c.execute("SELECT repo_key, owner, name, description, role, is_admin, is_join, created_at FROM user_repos WHERE user_id=? ORDER BY repo_key", (user_id,))
        return [
            {"repo_key": r[0], "full_name": from_repo_key(r[0]), "owner": r[1], "name": r[2],
             "description": r[3], "role": r[4], "is_admin": bool(r[5]), "is_join": bool(r[6]),
             "created_at": r[7] or ""}
            for r in c.fetchall()
        ]

def list_user_repo_rows() -> list[tuple[str, str]]:
    with db_lock:
        c = _mg_db.cursor()
        c.execute("SELECT user_id, repo_key FROM user_repos")
        return [(str(r[0]), str(r[1] or "")) for r in c.fetchall()]


def delete_user_repo_keys(keys: list[tuple[str, str]]) -> int:
    if not keys:
        return 0
    removed = 0
    with db_lock:
        c = _mg_db.cursor()
        for uid, rk in keys:
            c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?", (uid, rk))
            removed += c.rowcount if c.rowcount and c.rowcount > 0 else 0
        _mg_db.commit()
    return removed


def has_user_repo_row(user_id: "int | str", repo_key: str) -> bool:
    rk = str(repo_key or "").strip()
    if not rk:
        return False
    with db_lock:
        c = _mg_db.cursor()
        c.execute("SELECT 1 FROM user_repos WHERE user_id=? AND repo_key=? LIMIT 1", (user_id, rk))
        return bool(c.fetchone())


def get_user_repo_favorites(user_id: "int | str") -> dict:
    from src.kernel.bulk_read import reader
    with reader("mgmt") as c:
        c.execute("SELECT repo_key, favorite_at FROM grape_t_user_repo_favorites WHERE user_id=?",
                  (user_id,))
        return {r[0]: (r[1] or "") for r in c.fetchall()}

def set_user_repo_favorite(user_id: "int | str", repo_key: str, favorite: bool = True) -> dict:
    rk = str(repo_key or "").strip()
    if favorite:
        now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "INSERT OR IGNORE INTO grape_t_user_repo_favorites (user_id, repo_key, favorite_at) "
                "VALUES (?,?,?)", (user_id, rk, now))
            _mg_db.commit()
            c.execute(
                "SELECT favorite_at FROM grape_t_user_repo_favorites WHERE user_id=? AND repo_key=?",
                (user_id, rk))
            row = c.fetchone()
        return {"repo_key": rk, "is_favorite": True, "favorite_at": (row[0] if row else now)}
    with db_lock:
        c = _mg_db.cursor()
        c.execute("DELETE FROM grape_t_user_repo_favorites WHERE user_id=? AND repo_key=?",
                  (user_id, rk))
        _mg_db.commit()
    return {"repo_key": rk, "is_favorite": False, "favorite_at": ""}

def clear_user_repo_favorites(user_id: "int | str") -> None:
    with db_lock:
        c = _mg_db.cursor()
        c.execute("DELETE FROM grape_t_user_repo_favorites WHERE user_id=?", (user_id,))
        _mg_db.commit()

def mark_user_repo_join(user_id: int, repo_key: str, is_join: bool = True, is_admin: bool = False):
    from src.kernel.repo_key import parse_repo_key
    provider, owner, repo = parse_repo_key(repo_key)
    with db_lock:
        c = _mg_db.cursor()
        c.execute("UPDATE user_repos SET is_join=?, is_admin=? WHERE user_id=? AND repo_key=?",
                  (int(is_join), int(is_admin), user_id, repo_key))
        if c.rowcount == 0:
            c.execute(
                "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) VALUES (?,?,?,?,?,?)",
                (user_id, repo_key, owner, repo, int(is_admin), int(is_join)))
        _mg_db.commit()

def ensure_local_demo_repo(user_id: "str | int", repo_key: str, description: str) -> None:
    from src.kernel.repo_key import parse_repo_key
    _provider, owner, repo = parse_repo_key(repo_key)
    user_created = False
    user_changed = False
    managed_created = False
    with db_lock:
        c = _mg_db.cursor()
        c.execute("SELECT description, is_join FROM user_repos WHERE user_id=? AND repo_key=?",
                  (user_id, repo_key))
        before = c.fetchone()
        c.execute("SELECT 1 FROM managed_repos WHERE repo_key=?", (repo_key,))
        managed_before = c.fetchone()
        c.execute("UPDATE user_repos SET description=?, is_join=1 WHERE user_id=? AND repo_key=?",
                  (description, user_id, repo_key))
        if c.rowcount == 0:
            user_created = True
            c.execute(
                "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, description, is_admin, is_join) "
                "VALUES (?,?,?,?,?,1,1)", (user_id, repo_key, owner, repo, description))
        elif before is None or before[0] != description or not before[1]:
            user_changed = True
        c.execute(
            "INSERT OR IGNORE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (repo_key, owner, repo, f"{owner}/{repo}"))
        managed_created = managed_before is None and c.rowcount > 0
        _mg_db.commit()
    if user_created or user_changed or managed_created:
        try:
            from src.domains.mgmt.auth.audit import log_audit
            log_audit("repos_local_demo_ensure", user_id=user_id, operator_id=user_id,
                      detail={"repo_key": repo_key,
                              "user_repo": "created" if user_created else ("updated" if user_changed else "unchanged"),
                              "managed_repo": "created" if managed_created else "existing"})
        except Exception:  
            log.warning(f"Audit repos_local_demo_ensure failed for {repo_key}", exc_info=True)


def get_user_repos_synced_at(user_id: int | str) -> str:
    from src.kernel.bulk_read import reader
    with reader("mgmt") as c:
        c.execute("SELECT MAX(synced_at) FROM user_repos WHERE user_id=?", (user_id,))
        row = c.fetchone()
        return row[0] or "" if row else ""


def invalidate_user_repos(user_id: "str | int"):
    with db_lock:
        c = _mg_db.cursor()
        c.execute("UPDATE user_repos SET synced_at=NULL WHERE user_id=?", (user_id,))
        _mg_db.commit()


def clear_user_repos(user_id: "str | int"):
    with db_lock:
        c = _mg_db.cursor()
        c.execute("DELETE FROM user_repos WHERE user_id=?", (user_id,))
        _mg_db.commit()

def has_user_repos(user_id: int) -> bool:
    with db_lock:
        c = _mg_db.cursor()
        c.execute("SELECT COUNT(*) FROM user_repos WHERE user_id=?", (user_id,))
        return c.fetchone()[0] > 0

init_user_repos_table()
init_user_repo_favorites_table()

def save_backend_agents(agents: list[dict], scope: str = "global", owner_id: str = "", host_name: str = ""):
    return save_agent_runtimes(agents, scope, owner_id, host_name)

_NAIVE_DT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(\.\d+)?$")




_AGENT_RUNTIMES_MIGRATE_MIN_INTERVAL = 3600

_agent_runtimes_migrate_throttle_lock = threading.Lock()

_agent_runtimes_migrate_last_mono = 0.0

def migrate_agent_runtimes_utc_caliber(tolerance_seconds: int = 60, throttle_seconds: int | None = None) -> int:
    from src.kernel.time_utils import _db_backend, normalize_event_time
    from datetime import datetime as _dt, timezone as _tz

    if _db_backend() != "mysql":
        return 0
    global _agent_runtimes_migrate_last_mono
    _interval = _AGENT_RUNTIMES_MIGRATE_MIN_INTERVAL if throttle_seconds is None else throttle_seconds
    with _agent_runtimes_migrate_throttle_lock:
        _now_mono = time.monotonic()
        if _now_mono - _agent_runtimes_migrate_last_mono < _interval:
            return 0
        _agent_runtimes_migrate_last_mono = _now_mono
    now_ts = _dt.now(_tz.utc).timestamp()
    changed = 0
    with db_lock:
        try:
            
            for rid, last_seen, updated in _rt.read_all_any("runtime_utc_caliber_rows"):
                new_last, new_updated = last_seen, updated
                for col, val in (("last_seen_at", last_seen), ("updated_at", updated)):
                    if not val or not isinstance(val, str):
                        continue
                    raw = val.strip()
                    if not _NAIVE_DT_RE.match(raw):
                        continue
                    try:
                        ts_utc = _dt.fromisoformat(raw.replace(" ", "T")).replace(tzinfo=_tz.utc).timestamp()
                    except Exception:
                        continue
                    if ts_utc > now_ts + tolerance_seconds:
                        norm = normalize_event_time(raw) or raw
                        if col == "last_seen_at":
                            new_last = norm
                        else:
                            new_updated = norm
                if new_last != last_seen or new_updated != updated:
                    _rt.exec_any("runtime_set_timestamps", (new_last, new_updated, rid))
                    changed += 1
        except Exception as e:
            log.warning(f"migrate_agent_runtimes_utc_caliber failed: {e}")
    return changed


def _columns_exist(c, table: str, cols: tuple) -> bool:
    from src.domains.runtime.public import columns_exist
    return columns_exist(c, table, cols)












_UID_LOOKUP_WARNED: set = set()


def _warn_uid_lookup_once(where: str, exc: BaseException) -> None:
    key = (where, f"{type(exc).__name__}: {str(exc)[:120]}")
    if key in _UID_LOOKUP_WARNED:
        return
    if len(_UID_LOOKUP_WARNED) > 64:
        _UID_LOOKUP_WARNED.clear()
    _UID_LOOKUP_WARNED.add(key)
    log.warning(f"engine uid lookup failed ({where}): {exc}")


def get_engine_uid_by_runtime_id(runtime_id: int) -> str | None:
    if not runtime_id:
        return None
    try:
        row = _rt.read_one_any("agent_runtime_engine_uid_by_id", (int(runtime_id),))
    except Exception as e:
        _warn_uid_lookup_once("get_engine_uid_by_runtime_id", e)
        return None
    uid = row[0] if row else None
    return str(uid) if uid else None


def get_runtime_id_by_engine_uid(engine_uid: str) -> int | None:
    if not engine_uid:
        return None
    _u = str(engine_uid).strip().lower()
    if not _u:
        return None
    try:
        _ids = _rt.runtime_ids_by_engine_uids([_u])
    except Exception as e:
        _warn_uid_lookup_once("get_runtime_id_by_engine_uid", e)
        return None
    rid = int(_ids[0]) if _ids else 0
    return rid or None


def resolve_engine_refs(refs) -> tuple[list, list]:
    from src.kernel.engine_uid import is_uid_str
    _refs = list(refs or [])
    
    _uid_refs = [str(r).strip().lower() for r in _refs
                 if isinstance(r, str) and is_uid_str(str(r).strip())]
    _uid_to_id: dict = {}
    if _uid_refs:
        try:
            for _u, _rid in zip(_uid_refs, _rt.runtime_ids_by_engine_uids(_uid_refs)):
                if _rid:
                    _uid_to_id[_u] = int(_rid)
        except Exception as e:
            _warn_uid_lookup_once("resolve_engine_refs", e)
            _uid_to_id = {}
    ids: list = []
    uids: list = []
    for ref in _refs:
        if isinstance(ref, str) and is_uid_str(ref.strip()):
            _u = ref.strip().lower()
            ids.append(_uid_to_id.get(_u))
            uids.append(_u)
        elif isinstance(ref, int) or (isinstance(ref, str) and ref.strip().isdigit()):
            rid = int(ref)
            ids.append(rid)
            uids.append(get_engine_uid_by_runtime_id(rid))
        else:
            ids.append(None)
            uids.append(None)
    return ids, uids


def engine_ref_snapshot(runtime_id: int, pool_engine_ids: str = "") -> tuple:
    import json as _json
    engine_uid = None
    snapshot = ""
    try:
        row = _rt.read_one_any("agent_runtime_snapshot_by_id", (int(runtime_id),))
        if row:
            engine_uid = row[0] or None
            snapshot = row[1] or row[2] or ""
    except Exception as e:
        _warn_uid_lookup_once("engine_ref_snapshot", e)
        engine_uid, snapshot = None, ""
    pool_uid_json = ""
    if pool_engine_ids:
        try:
            ids = _json.loads(pool_engine_ids)
            _ids, _uids = resolve_engine_refs(ids)
            pool_uid_json = _json.dumps([u for u in _uids if u])
        except Exception:
            pool_uid_json = ""
    return engine_uid, snapshot, pool_uid_json


def ensure_credential_uid(credential_id: int, c=None) -> str:
    from src.domains.runtime import public as _rt_pub
    return _rt_pub.ensure_credential_uid(credential_id, c)


def _session_uid_mirror_sql(tbl: str) -> str:
    from src.domains.runtime.public import session_uid_mirror_sql
    return session_uid_mirror_sql(tbl)


def _rebind_runtime_references(c, dup_ids: list, keep_id: int, reason: str = "") -> dict:
    from src.domains.runtime.public import reconcile_for_caller
    return reconcile_for_caller(c, list(dup_ids or []), keep_id, reason=reason)


def rebind_runtime_references(c, dup_ids: list, keep_id: int, reason: str = "") -> dict:
    return _rebind_runtime_references(c, list(dup_ids or []), keep_id, reason=reason)


def explicit_cleanup_runtime_references(c, runtime_ids: list, reason: str = "") -> dict:
    return _rebind_runtime_references(c, list(runtime_ids or []), 0, reason=reason)







def rebase_engine_uid_references(c, old_uid: str, new_uid: str) -> dict:
    from src.domains.runtime import public as _rt_public
    return _rt_public.rebase_engine_uid_references(c, old_uid, new_uid)


def rebase_engine_uids_by_anchor(c, anchor_rows: list) -> dict:
    from src.kernel.engine_uid import derive_engine_uid
    
    from src.domains.runtime.engine.instances import engine_uid_seed_name
    report = {"engines_rebased": 0, "skipped": 0, "pool_rows": 0, "capability_rows": 0,
              "task_rows": 0, "task_message_rows": 0,
              "devops_sessions": 0, "chat_sessions": 0}
    cred_uid_by_id = {}
    try:
        
        from src.domains.runtime import public as _rt_pub
        cred_uid_by_id = {int(r[0]): (r[1] or "") for r in
                          _rt_pub.credential_id_uid_pairs(c)}
    except Exception:
        cred_uid_by_id = {}
    for row in anchor_rows or []:
        try:
            rid = int(row.get("runtime_id") or 0)
            if not rid:
                report["skipped"] += 1
                continue
            from src.domains.runtime import public as _rt_public2
            erow = _rt_public2.runtime_rebase_row(rid, cursor=c)
            if not erow:
                report["skipped"] += 1
                continue
            cred_id, name, scope, owner_id, host_name, old_uid = erow
            cred_uid = cred_uid_by_id.get(cred_id, "") if cred_id else ""
            new_uid = derive_engine_uid(
                cred_uid, engine_uid_seed_name(name or ""), scope or "", owner_id or "", host_name or "",
                engine_type=str(row.get("engine_type") or ""),
                provider_id=str(row.get("provider_id") or ""),
                template_id=str(row.get("template_id") or ""),
                provider_uid=str(row.get("provider_uid") or ""),
                template_uid=str(row.get("template_uid") or ""))
            sub = rebase_engine_uid_references(c, old_uid, new_uid)
            for k in report:
                if k in sub:
                    report[k] += sub[k]
        except Exception as _e:
            report["skipped"] += 1
            log.warning(f"rebase_engine_uids_by_anchor runtime_id={row.get('runtime_id')}: {_e}")
    log.info("Issue #868 i5合流锚定回填报告: " + json.dumps(report, ensure_ascii=False))
    return report


def save_agent_runtimes(agents: list[dict], scope: str = "global", owner_id: str = "", host_name: str = ""):
    from datetime import datetime as _dt, timezone as _tz

    _now_iso = _dt.now(_tz.utc).isoformat()
    try:
        migrate_agent_runtimes_utc_caliber()
    except Exception as _me:
        log.warning(f"migrate_agent_runtimes_utc_caliber skipped: {_me}")
    
    
    from src.kernel.domain_read import runtime_lib as _rt_lib_sar
    from src.kernel import cross_write as _xw_sar
    _rt_sar = _rt_lib_sar(foreign_only=True)
    if _rt_sar is not None:
        _rt_sar_ok = _rt_sar
        _sar_out: dict = {}

        def _apply_sar() -> None:
            _sar_out.update(_rt_sar_ok.upsert_local_runtimes(
                agents, scope, owner_id, host_name, _now_iso))

        if _xw_sar.submit_if_lib(
                _rt_sar_ok, "runtime", "agent_runtimes_upsert_local",
                f"agent-runtimes-local:{scope}:{owner_id}:{host_name}:{_now_iso}",
                {"agents": agents, "scope": scope, "owner_id": owner_id,
                 "host_name": host_name, "now_iso": _now_iso}, _apply_sar, log):
            log.info(f"save_agent_runtimes via lib: {_sar_out}")
            return
    
    
    _sar_res = _rt.upsert_local_runtimes(agents, scope, owner_id, host_name, _now_iso)
    log.info(f"save_agent_runtimes: {_sar_res}")
    return _sar_res


def get_backend_agents(scope: str = "global", owner_id: str = "") -> list[dict]:
    return get_agent_runtimes(scope, owner_id)

def get_agent_runtimes(scope: str | None = "global", owner_id: str = "") -> list[dict]:
    import os as _os
    from src.kernel.domain_read import switch_on as _dr_switch  
    if _dr_switch("GRAPE_RUNTIMES_VIA_LIB", "runtime"):
        try:
            if _rt.available():
                return _rows_to_runtimes(_rt.list_runtimes_rows(scope, owner_id))
        except Exception as _exc:  
            import logging as _log
            _log.getLogger(__name__).warning(f"runtimes via lib failed, fallback: {_exc}")
    
    if scope is None:
        return _rows_to_runtimes(_rt.read_all_any("runtimes_all"))
    return _rows_to_runtimes(_rt.read_all_any("runtimes_by_scope", (scope, owner_id)))

def _rows_to_runtimes(rows) -> list[dict]:
    
    from src.domains.runtime.public import to_display as _td
    from src.domains.runtime.public import RUNTIME_COL_INDEX as _rci

    def _col(r, name, default=""):
        idx = _rci.get(name)
        if idx is None or len(r) <= idx:
            return default
        value = r[idx]
        return default if value is None else value

    def _json_col(r, name, default):
        raw = _col(r, name)
        return json.loads(raw) if raw else default

    from src.domains.runtime.public import derive_install_state as _install_state
    from src.domains.runtime.public import derive_install_reason_code as _install_reason_code

    return [
        {"id": r[0], "name": _td(_col(r, "name")),
         "display_name": _td(_col(r, "display_name") or _col(r, "name")),
         "installed": _install_state(_col(r, "installed", None)) != "missing",
         "install_state": _install_state(_col(r, "installed", None)),
         "reason": _col(r, "backend_reason"),
         "reason_code": _install_reason_code(_col(r, "backend_reason")),
         "cli_path": _col(r, "cli_path"), "version": _col(r, "version"),
         "healthy": bool(_col(r, "healthy", 0)),
         "pip_package": _col(r, "pip_package"), "updated_at": _col(r, "updated_at"),
         "scope": _col(r, "scope"), "owner_id": _col(r, "owner_id"),
         "credential_id": _col(r, "credential_id", 0) or 0,
         "status": _col(r, "status"), "last_seen_at": _col(r, "last_seen_at"),
         "local_skills": _json_col(r, "local_skills", []),
         "skill_scan_result": _json_col(r, "skill_scan_result", []),
         "agent_tags": _json_col(r, "agent_tags", []),
         "host_name": _col(r, "host_name"),
         "max_concurrent": _col(r, "max_concurrent", 0) or 20,
         "scene_tags": _json_col(r, "scene_tags", ["default"]),
         "alias": _col(r, "alias"),
         "worker_version": _col(r, "worker_version"),
         "org_id": _col(r, "org_id", 0) or 0,
         "spawn_fail_degraded_at": _col(r, "spawn_fail_degraded_at"),
         "detached_from_scenes_at": _col(r, "detached_from_scenes_at"),
         "probe_spawn_fail_count": int(_col(r, "probe_spawn_fail_count", 0) or 0),
         "engine_uid": _col(r, "engine_uid"),
         "credential_uid": _col(r, "credential_uid"),
         
         "model_alignment": _col(r, "model_alignment"),
         "model_alignment_reason": _col(r, "model_alignment_reason"),
         "model_checked_at": _col(r, "model_checked_at"),
         
         "broadcast_enabled": int(_col(r, "broadcast_enabled", 1))}
        for r in rows
    ]

def get_backend_id_by_name(name: str, scope: str = "global", owner_id: str = "") -> int | None:
    return get_runtime_id_by_name(name, scope, owner_id)

def get_local_direct_runtime_id(name: str) -> int | None:
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
    if disable_recognize_local_engine():
        return None
    if not name:
        return None
    
    
    from src.domains.runtime.engine.instances import normalize_engine_name
    name = normalize_engine_name(name.strip()).lower()
    with db_lock:
        c = _mg_db.cursor()
        from src.kernel.domain_read import runtime_lib as _ru_lib_b84e88_f
        _ru_lib_b84e88 = _ru_lib_b84e88_f(foreign_only=True)
        if _ru_lib_b84e88 is not None:
            row = _ru_lib_b84e88.read_one("agent_runtimes_b84e88", (name,))
        else:
            
            row = _rt.read_one_any("runtime_id_local_direct", (name,))
        return row[0] if row else None

def get_runtime_id_by_name(name: str, scope: str = "global", owner_id: str = "") -> int | None:
    if not name:
        return None
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
    _skip_local = disable_recognize_local_engine()
    
    
    from src.domains.runtime.engine.instances import normalize_engine_name
    name = normalize_engine_name(name.strip()).lower()
    with db_lock:
        c = _mg_db.cursor()
        from src.kernel.domain_read import runtime_lib as _ru_lib_145cfe_f
        _ru_lib_145cfe = _ru_lib_145cfe_f(foreign_only=True)
        if _ru_lib_145cfe is not None:
            
            if _skip_local:
                row = _ru_lib_145cfe.read_one(
                    "agent_runtimes_145cfe_excl_local", (name, scope, owner_id))
            else:
                row = _ru_lib_145cfe.read_one(
                    "agent_runtimes_145cfe", (name, scope, owner_id))
        else:
            
            if _skip_local:
                row = _rt.read_one_any(
                    "runtime_id_by_name_scope_owner_excl_local", (name, scope, owner_id))
            else:
                row = _rt.read_one_any(
                    "runtime_id_by_name_scope_owner", (name, scope, owner_id))
        return row[0] if row else None

def ensure_default_backend(name: str = "opencode", scope: str = "global"):
    return ensure_default_runtime(name, scope)

def is_known_engine_name(name: str) -> bool:
    name = (name or "").strip().lower()
    if not name:
        return False
    
    
    
    try:
        from src.domains.runtime.engine.descriptor import get_registry
        _KNOWN = {c for c, d in get_registry().all().items() if d.get("device_known")}
    except Exception:
        
        
        _KNOWN = {"opencode", "codearts", "codearts-acp", "hermes", "codex", "cursor", "atomcode"}
    if name in _KNOWN:
        return True
    try:
        from src.domains.runtime.public import discover_backends
        if any((b.get("name") or "").strip().lower() == name for b in discover_backends()):
            return True
    except Exception:
        pass
    try:
        from src.domains.runtime.public import backend_registered
        if backend_registered(name):
            return True
    except Exception:
        pass
    return False

def _local_engine_info(name: str) -> tuple[bool, str]:
    try:
        from src.domains.runtime.public import discover_backends
        for b in discover_backends():
            if (b.get("name") or "").strip().lower() == (name or "").strip().lower():
                return bool(b.get("installed")), (b.get("cli_path") or "")
    except Exception:
        pass
    return False, ""

def ensure_default_runtime(name: str = "opencode", scope: str = "global"):
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
    if disable_recognize_local_engine():
        return None
    name = (name or "opencode").strip().lower() or "opencode"
    with db_lock:
        c = _mg_db.cursor()
        from src.kernel.domain_read import runtime_lib as _ru_lib_808985_f
        _ru_lib_808985 = _ru_lib_808985_f(foreign_only=True)
        if _ru_lib_808985 is not None:
            row = _ru_lib_808985.read_one("agent_runtimes_808985", (name, scope))
        else:
            
            row = _rt.read_one_any("runtime_id_by_name_scope_shared", (name, scope))
        if row:
            return row[0]
        if not is_known_engine_name(name):
            log.warning(f"ensure_default_runtime: 拒绝为未知引擎 '{name}' 创建占位行")
            return None
        installed, cli_path = _local_engine_info(name)
        healthy, version = 0, ""
        if installed and cli_path:
            try:
                from src.domains.runtime.public import probe_local_engines
                probed = probe_local_engines([{"name": name, "cli_path": cli_path, "installed": True}])
                if probed:
                    healthy = 1 if probed[0].get("healthy") else 0
                    version = probed[0].get("version", "") or ""
            except Exception:
                pass
        
        from src.kernel.domain_read import runtime_lib as _rt_lib_edr
        from src.kernel import cross_write as _xw_edr
        _rt_edr = _rt_lib_edr(foreign_only=True)
        if _rt_edr is not None:
            _rt_edr_ok = _rt_edr
            _edr_out: dict = {}

            def _apply_edr() -> None:
                _edr_out.update(_rt_edr_ok.ensure_default_runtime(
                    name, name.capitalize(), 1 if installed else 0, cli_path, version,
                    healthy, name, scope))

            if _xw_edr.submit_if_lib(
                    _rt_edr_ok, "runtime", "agent_runtime_ensure_default",
                    f"agent-runtime-default:{name}:{scope}",
                    {"name": name, "display_name": name.capitalize(),
                     "installed": 1 if installed else 0, "cli_path": cli_path,
                     "version": version, "healthy": healthy, "pip_package": name,
                     "scope": scope}, _apply_edr, log):
                return int(_edr_out.get("id") or 0) or None
        
        _edr_res = _rt.ensure_default_runtime(name, name.capitalize(), 1 if installed else 0,
                                              cli_path, version, healthy, name, scope)
        return int(_edr_res.get("id") or 0) or None

def get_backend_agents_age() -> float | None:
    return get_agent_runtimes_age()

def get_agent_runtimes_age() -> float | None:
    with db_lock:
        c = _mg_db.cursor()
        from src.kernel.domain_read import runtime_lib as _ru_lib_e6e235_f
        _ru_lib_e6e235 = _ru_lib_e6e235_f(foreign_only=True)
        if _ru_lib_e6e235 is not None:
            row = _ru_lib_e6e235.read_one("agent_runtimes_e6e235", ())
        else:
            
            row = _rt.read_one_any("runtime_age")
        if not row or not row[0]:
            return None
    import datetime
    updated = datetime.datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
    return (datetime.datetime.now() - updated).total_seconds()

def list_scene_categories() -> list[dict]:
    
    from src.kernel.domain_read import owner_lib as _owner_lib  
    _rt_cats = _owner_lib("runtime", foreign_only=True)
    if _rt_cats is not None:
        try:
            return [{k: v for k, v in c.items() if k != "is_active"}
                    for c in _rt_cats.list_scene_categories(True)]
        except Exception as _exc:  
            log.warning(f"runtime lib list_scene_categories failed, fallback: {_exc}")
    
    return [{"id": r[0], "name": r[1], "slug": r[2] or "", "icon": r[3] or "", "order_num": r[4]}
            for r in _rt.read_all_any("scene_categories_active")]

def get_scene_category(category_id: int) -> dict | None:
    
    from src.kernel import domain_read
    _rt_cat = domain_read.owner_lib("runtime", foreign_only=True)
    if _rt_cat is not None:
        try:
            return _rt_cat.get_scene_category(int(category_id))
        except Exception as _exc:  
            log.warning(f"runtime lib get_scene_category failed, fallback: {_exc}")
    
    row = _rt.read_one_any("scene_category_row", (category_id,))
    if not row:
        return None
    return {"id": row[0], "name": row[1], "slug": row[2] or "", "icon": row[3] or ""}

def list_skill_categories() -> list[dict]:
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "SELECT id, name, slug, icon, order_num FROM skill_category "
            "WHERE is_active=1 ORDER BY order_num"
        )
        return [{"id": r[0], "name": r[1], "slug": r[2] or "", "icon": r[3] or "", "order_num": r[4]}
                for r in c.fetchall()]

def get_skill_category(category_id: int) -> dict | None:
    with db_lock:
        c = _mg_db.cursor()
        c.execute("SELECT id, name, slug, icon FROM skill_category WHERE id=?", (category_id,))
        row = c.fetchone()
    if not row:
        return None
    return {"id": row[0], "name": row[1], "slug": row[2] or "", "icon": row[3] or ""}

def list_category_dict(scope: str = "") -> list[dict]:
    scope = (scope or "").strip().lower()
    with db_lock:
        c = _mg_db.cursor()
        sql = ("SELECT id, parent_id, level, name, slug, icon, order_num, applies_to "
               "FROM grape_t_category_dict WHERE is_active=1")
        params: list = []
        if scope in ("scene", "skill"):
            sql += " AND applies_to IN ('both', ?)"
            params.append(scope)
        sql += " ORDER BY level, parent_id, order_num, id"
        c.execute(sql, params)
        rows = c.fetchall()
    return [{"id": r[0], "parent_id": r[1] or 0, "level": r[2] or 1,
             "name": r[3], "slug": r[4] or "", "icon": r[5] or "",
             "order_num": r[6] or 0, "applies_to": r[7] or "both"} for r in rows]


def list_category_tree(scope: str = "") -> list[dict]:
    rows = list_category_dict(scope)
    l1 = [dict(r, children=[]) for r in rows if int(r.get("level") or 1) == 1]
    by_id = {r["id"]: r for r in l1}
    for r in rows:
        if int(r.get("level") or 1) == 2:
            parent = by_id.get(int(r.get("parent_id") or 0))
            if parent is not None:
                parent["children"].append(dict(r))
    return l1


def category_path_from_map(cat_map: dict, l1_id: int = 0, l2_id: int = 0) -> dict:
    l1 = cat_map.get(int(l1_id or 0))
    l2 = cat_map.get(int(l2_id or 0))
    if l2 and not l1:
        l1 = cat_map.get(int(l2.get("parent_id") or 0))
    return {
        "l1": ({k: l1[k] for k in ("id", "name", "slug")} if l1 else None),
        "l2": ({k: l2[k] for k in ("id", "name", "slug")} if l2 else None),
    }


def get_category_dict_entry(category_id: int) -> dict | None:
    if not category_id or int(category_id) <= 0:
        return None
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "SELECT id, parent_id, level, name, slug, icon, order_num, applies_to "
            "FROM grape_t_category_dict WHERE id=? AND is_active=1", (int(category_id),))
        row = c.fetchone()
    if not row:
        return None
    return {"id": row[0], "parent_id": row[1] or 0, "level": row[2] or 1,
            "name": row[3], "slug": row[4] or "", "icon": row[5] or "",
            "order_num": row[6] or 0, "applies_to": row[7] or "both"}


def category_path(l1_id: int = 0, l2_id: int = 0) -> dict:
    l1 = get_category_dict_entry(l1_id)
    l2 = get_category_dict_entry(l2_id)
    if l2 and not l1:
        l1 = get_category_dict_entry(l2.get("parent_id") or 0)
    return {
        "l1": ({k: l1[k] for k in ("id", "name", "slug")} if l1 else None),
        "l2": ({k: l2[k] for k in ("id", "name", "slug")} if l2 else None),
    }






from src.kernel.category import CATEGORY_DICT_SEED as _CATEGORY_DICT_SEED  
from src.kernel.category import category_dict_seed_id  


def seed_category_dict() -> None:
    with db_lock:
        c = _mg_db.cursor()
        id_by_slug: dict[str, int] = {}
        for idx, (parent_slug, level, name, slug, icon, order_num) in enumerate(_CATEGORY_DICT_SEED):
            parent_id = int(id_by_slug.get(parent_slug, 0)) if parent_slug else 0
            row_id = category_dict_seed_id(_CATEGORY_DICT_SEED, idx)
            id_by_slug[slug] = row_id
            try:
                c.execute(
                    "INSERT OR IGNORE INTO grape_t_category_dict "
                    "(id, parent_id, level, name, slug, icon, order_num, applies_to, is_active) "
                    "VALUES (?,?,?,?,?,?,?,'both',1)",
                    (row_id, parent_id, level, name, slug, icon, order_num))
            except Exception:  
                c.execute(
                    "INSERT IGNORE INTO grape_t_category_dict "
                    "(id, parent_id, level, name, slug, icon, order_num, applies_to, is_active) "
                    "VALUES (?,?,?,?,?,?,?,'both',1)",
                    (row_id, parent_id, level, name, slug, icon, order_num))
        _mg_db.commit()





def backfill_scene_market_legacy_tags() -> int:
    with db_lock:
        c = _mg_db.cursor()
        c.execute("SELECT id, tags FROM scene_market WHERE tags IS NOT NULL AND tags != ''")
        rows = c.fetchall()
        migrated = 0
        for row in rows:
            raw = row[1]
            if isinstance(raw, str) and raw.strip().startswith("["):
                try:
                    data = json.loads(raw)
                except (ValueError, TypeError):
                    data = None
                if isinstance(data, list) and all(
                        isinstance(x, dict) and str(x.get("name") or "").strip()
                        for x in data):
                    continue
            parsed = parse_tags(raw)
            if not parsed:
                continue
            c.execute("UPDATE scene_market SET tags=? WHERE id=?",
                      (encode_tags(parsed), int(row[0])))
            migrated += 1
        _mg_db.commit()
        return migrated


def list_scene_market(q: str = "", category_id: int = 0, sort: str = "latest",
                      featured_only: int = 0, limit: int = 0,
                      page: int = 1, page_size: int = 20,
                      scope: str = "", repo_key: str = "",
                      user_id: int = 0, cat_l1_id: int = 0,
                      cat_l2_id: int = 0) -> tuple[list[dict], int]:
    where = ["is_active=1"]
    params: list = []
    if q:
        where.append("(name LIKE ? OR market_description LIKE ? OR display_name LIKE ?)")
        params.extend([f"%{q}%", f"%{q}%", f"%{q}%"])
    if category_id and category_id > 0:
        where.append("category_id=?")
        params.append(category_id)
    if cat_l1_id and cat_l1_id > 0:
        where.append("cat_l1_id=?")
        params.append(cat_l1_id)
    if cat_l2_id and cat_l2_id > 0:
        where.append("cat_l2_id=?")
        params.append(cat_l2_id)
    if featured_only:
        where.append("is_featured=1")
    if scope:
        where.append("scope=?")
        params.append(scope)
        if scope == "repo" and repo_key:
            where.append("repo_key=?")
            params.append(repo_key)
    else:
        
        
        where.append("scope!='org'")
    where_sql = " AND ".join(where)
    order_by = "updated_at DESC" if sort != "hot" else "like_count DESC"

    
    featured_ordered_ids = []
    if limit and limit > 0 and featured_only:
        from src.kernel.featured_order import get_featured_order
        featured_ordered_ids = get_featured_order("scene")

    with db_lock:
        c = _mg_db.cursor()
        
        c.execute(f"SELECT COUNT(*) FROM scene_market WHERE {where_sql}", params)
        total = c.fetchone()[0]

        
        if limit and limit > 0:
            if featured_only and featured_ordered_ids:
                
                limit_sql = ""
            else:
                
                limit_sql = f" LIMIT {int(limit)}"
        else:
            offset = (page - 1) * page_size
            limit_sql = f" LIMIT {int(page_size)} OFFSET {int(offset)}"
        c.execute(
            f"SELECT id, name, display_name, version, description, market_description, "
            f"icon, obs_icon_key, category_id, is_featured, like_count, source, recommended_template, "
            f"nodes_json, onboarding, created_at, scope, cat_l1_id, cat_l2_id, tags "
            f"FROM scene_market WHERE {where_sql} ORDER BY {order_by}{limit_sql}",
            params,
        )
        rows = c.fetchall()

    
    if featured_ordered_ids and limit and limit > 0:
        row_map = {r[0]: r for r in rows}
        reordered = []
        for item_id in featured_ordered_ids:
            r = row_map.get(item_id)
            if r:
                reordered.append(r)
        
        for r in rows:
            if r[0] not in featured_ordered_ids:
                reordered.append(r)
        rows = reordered[:limit]
    result = []
    for r in rows:
        result.append({
            "id": r[0], "name": r[1], "display_name": r[2] or r[1],
            "version": r[3] or "1.0.0", "description": r[4] or "",
            "market_description": r[5] or "", "icon": r[6] or "",
            "obs_icon_key": r[7] or "",
            "category_id": r[8], "is_featured": r[9], "like_count": r[10],
            "source": r[11] or "official", "recommended_template": r[12] or "",
            "nodes_json": r[13] or "[]", "onboarding": r[14] or "repo-onboarding",
            "created_at": str(r[15] or ""),
            "scope": r[16] or "official",
            "cat_l1_id": r[17] or 0, "cat_l2_id": r[18] or 0,
            "tags": parse_tags(r[19] if len(r) > 19 else "", limit=MAX_TAGS),
        })
    return result, total

def get_scene_market_by_id(market_id: int) -> dict | None:
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "SELECT id, name, display_name, version, description, market_description, "
            "icon, obs_icon_key, category_id, is_featured, like_count, source, source_user_id, "
            "recommended_template, nodes_json, onboarding, is_active, created_at, updated_at, "
            "scope, repo_key, preset_custom_fields, cat_l1_id, cat_l2_id, tags, "
            "intro_override, dislike_count "
            "FROM scene_market WHERE id=?",
            (market_id,),
        )
        row = c.fetchone()
    if not row:
        return None
    return {
        "id": row[0], "name": row[1], "display_name": row[2] or row[1],
        "version": row[3] or "1.0.0", "description": row[4] or "",
        "market_description": row[5] or "", "icon": row[6] or "",
        "obs_icon_key": row[7] or "",
        "category_id": row[8], "is_featured": row[9], "like_count": row[10],
        "source": row[11] or "official", "source_user_id": row[12],
        "recommended_template": row[13] or "", "nodes_json": row[14] or "[]",
        "onboarding": row[15] or "repo-onboarding", "is_active": row[16],
        "created_at": str(row[17] or ""), "updated_at": str(row[18] or ""),
        "scope": row[19] or "official", "repo_key": row[20] or "",
        "preset_custom_fields": row[21] or "[]",
        "cat_l1_id": row[22] or 0, "cat_l2_id": row[23] or 0,
        "tags": parse_tags(row[24] if len(row) > 24 else "", limit=MAX_TAGS),
        "intro_override": row[25] or "", "dislike_count": row[26] or 0,
    }

def create_scene_market(name: str, display_name: str = "", description: str = "",
                        scope: str = "repo", repo_key: str = "", source_user_id: int = 0,
                        nodes_json: str = "[]", icon: str = "", obs_icon_key: str = "",
                        category_id: int = 1, recommended_template: str = "",
                        onboarding: str = "repo-onboarding", created_by: str = "",
                        market_description: str = "", cat_l1_id: int = 0,
                        cat_l2_id: int = 0, tags: str = "") -> int:
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "INSERT INTO scene_market "
            "(name, display_name, version, description, market_description, icon, obs_icon_key, "
            "category_id, cat_l1_id, cat_l2_id, tags, is_featured, like_count, source, source_user_id, "
            "recommended_template, nodes_json, onboarding, author, content_hash, is_active, scope, repo_key, "
            "created_by, updated_by, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,0,0,'user',?,?,?,?, '','', 1, ?,?, ?,?, datetime('now'),datetime('now'))",
            (name, display_name or name, "1.0.0", description, market_description or description,
             icon, obs_icon_key, category_id, int(cat_l1_id or 0), int(cat_l2_id or 0),
             tags or "", source_user_id,
             recommended_template, nodes_json, onboarding,
             scope, repo_key, created_by, created_by),
        )
        _mg_db.commit()
        return c.lastrowid

def update_scene_market(market_id: int, name: str = "", display_name: str = "",
                        description: str = "", nodes_json: str = "",
                        icon: str = "", obs_icon_key: str = "",
                        category_id: int = 0, recommended_template: str = "",
                        updated_by: str = "", cat_l1_id: int = 0,
                        cat_l2_id: int = 0, tags: str | None = None,
                        clear_category: bool = False) -> bool:
    with db_lock:
        c = _mg_db.cursor()
        
        c.execute(
            "SELECT name, display_name, description, market_description, nodes_json, "
            "icon, obs_icon_key, category_id, recommended_template, version, "
            "cat_l1_id, cat_l2_id, tags "
            "FROM scene_market WHERE id=? AND source!='official'",
            [market_id],
        )
        row = c.fetchone()
        if not row:
            return False

        (old_name, old_display, old_desc, old_mkt_desc, old_nodes, old_icon,
         old_obs_key, old_cat, old_tpl, old_version, old_l1, old_l2,
         old_tags) = row

        
        changed = False
        sets = []
        params: list = []
        if name and name != old_name:
            sets.append("name=?"); params.append(name); changed = True
        if display_name and display_name != old_display:
            sets.append("display_name=?"); params.append(display_name); changed = True
        if description != old_desc:
            sets.append("description=?"); sets.append("market_description=?")
            params.append(description); params.append(description); changed = True
        if nodes_json and nodes_json != old_nodes:
            sets.append("nodes_json=?"); params.append(nodes_json); changed = True
        if icon and icon != old_icon:
            sets.append("icon=?"); params.append(icon); changed = True
        if obs_icon_key and obs_icon_key != old_obs_key:
            sets.append("obs_icon_key=?"); params.append(obs_icon_key); changed = True
        if category_id and category_id != old_cat:
            sets.append("category_id=?"); params.append(category_id); changed = True
        if clear_category:
            
            if int(old_l1 or 0) != 0:
                sets.append("cat_l1_id=?"); params.append(0); changed = True
            if int(old_l2 or 0) != 0:
                sets.append("cat_l2_id=?"); params.append(0); changed = True
        elif cat_l1_id:
            new_l1 = int(cat_l1_id)
            if new_l1 != int(old_l1 or 0):
                sets.append("cat_l1_id=?"); params.append(new_l1); changed = True
            
            new_l2 = int(cat_l2_id or 0)
            if new_l2 != int(old_l2 or 0):
                sets.append("cat_l2_id=?"); params.append(new_l2); changed = True
        elif cat_l2_id and int(cat_l2_id) != int(old_l2 or 0):
            sets.append("cat_l2_id=?"); params.append(int(cat_l2_id)); changed = True
        if tags is not None and (tags or "") != (old_tags or ""):
            sets.append("tags=?"); params.append(tags or ""); changed = True
        if recommended_template and recommended_template != old_tpl:
            sets.append("recommended_template=?"); params.append(recommended_template); changed = True

        if not changed:
            return True  

        
        parts = (old_version or "1.0.0").split(".")
        if len(parts) == 3:
            try:
                parts[2] = str(int(parts[2]) + 1)
                new_version = ".".join(parts)
            except ValueError:
                new_version = "1.0.0"
        else:
            new_version = "1.0.0"

        sets.append("version=?")
        params.append(new_version)
        if updated_by:
            sets.append("updated_by=?"); params.append(updated_by)
        sets.append("updated_at=datetime('now')")
        params.append(market_id)

        try:
            c.execute(
                f"UPDATE scene_market SET {', '.join(sets)} WHERE id=? AND source!='official'",
                params,
            )
            _mg_db.commit()
            return c.rowcount > 0
        except Exception as e:
            if "UNIQUE" in str(e).upper() or "DUPLICATE" in str(e).upper():
                raise ValueError(f"场景标识已存在")
            raise

def delete_scene_market(market_id: int) -> bool:
    with db_lock:
        c = _mg_db.cursor()
        c.execute("DELETE FROM scene_skill_ref WHERE scene_id=?", (market_id,))
        c.execute("DELETE FROM scene_likes WHERE scene_id=?", (market_id,))
        c.execute(
            "DELETE FROM scene_market WHERE id=? AND source!='official'",
            (market_id,),
        )
        _mg_db.commit()
        return c.rowcount > 0

def check_scene_name_exists(name: str, scope: str, repo_key: str = "",
                            source_user_id: int = 0, exclude_id: int = 0) -> bool:
    with db_lock:
        c = _mg_db.cursor()
        
        sql1 = "SELECT 1 FROM scene_market WHERE name=? AND scope='official' AND is_active=1"
        params1: list = [name]
        if exclude_id:
            sql1 += " AND id!=?"
            params1.append(exclude_id)
        sql1 += " LIMIT 1"
        c.execute(sql1, params1)
        if c.fetchone():
            return True
        
        if scope == "official":
            return False  
        if not repo_key:
            return False
        sql2 = ("SELECT 1 FROM scene_market WHERE name=? AND repo_key=? AND is_active=1")
        params2: list = [name, repo_key]
        if exclude_id:
            sql2 += " AND id!=?"
            params2.append(exclude_id)
        sql2 += " LIMIT 1"
        c.execute(sql2, params2)
        return c.fetchone() is not None

def insert_uploaded_file(file_key: str, original_name: str = "", file_size: int = 0,
                         mime_type: str = "", file_type: str = "scene_icon",
                         created_by: str = "") -> int:
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "INSERT INTO uploaded_files "
            "(file_key, original_name, file_size, mime_type, file_type, scope, "
            "ref_table, ref_id, is_active, created_by, created_at, updated_at) "
            "VALUES (?,?,?,?,?, 'temp', '', 0, 1, ?, datetime('now'),datetime('now'))",
            (file_key, original_name, file_size, mime_type, file_type, created_by),
        )
        _mg_db.commit()
        return c.lastrowid

def commit_uploaded_file(file_id: int, ref_table: str, ref_id: int) -> bool:
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "UPDATE uploaded_files SET scope='committed', ref_table=?, ref_id=?, "
            "updated_at=datetime('now') WHERE id=? AND scope='temp'",
            (ref_table, ref_id, file_id),
        )
        _mg_db.commit()
        return c.rowcount > 0

def get_uploaded_file(file_id: int) -> dict | None:
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "SELECT id, file_key, original_name, file_size, mime_type, file_type, "
            "scope, ref_table, ref_id, is_active, created_by, created_at "
            "FROM uploaded_files WHERE id=?",
            (file_id,),
        )
        row = c.fetchone()
    if not row:
        return None
    return {
        "id": row[0], "file_key": row[1], "original_name": row[2] or "",
        "file_size": row[3], "mime_type": row[4] or "", "file_type": row[5] or "",
        "scope": row[6] or "temp", "ref_table": row[7] or "", "ref_id": row[8],
        "is_active": row[9], "created_by": row[10] or "",
        "created_at": str(row[11] or ""),
    }

def get_uploaded_files_by_ref(ref_table: str, ref_id: int) -> list[dict]:
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "SELECT id, file_key, original_name, file_size, mime_type, file_type, "
            "scope, ref_table, ref_id, is_active, created_by, created_at "
            "FROM uploaded_files WHERE ref_table=? AND ref_id=? AND is_active=1",
            (ref_table, ref_id),
        )
        rows = c.fetchall()
    return [
        {
            "id": r[0], "file_key": r[1], "original_name": r[2] or "",
            "file_size": r[3], "mime_type": r[4] or "", "file_type": r[5] or "",
            "scope": r[6] or "temp", "ref_table": r[7] or "", "ref_id": r[8],
            "is_active": r[9], "created_by": r[10] or "",
            "created_at": str(r[11] or ""),
        }
        for r in rows
    ]

def delete_uploaded_file(file_id: int) -> str:
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "SELECT file_key FROM uploaded_files WHERE id=? AND is_active=1",
            (file_id,),
        )
        row = c.fetchone()
        if not row:
            return ""
        c.execute(
            "UPDATE uploaded_files SET is_active=0, updated_at=datetime('now') WHERE id=?",
            (file_id,),
        )
        _mg_db.commit()
        return row[0] or ""

def list_temp_uploaded_files_before(hours: int = 24) -> list[dict]:
    from src.kernel.mysql_compat import get_db_backend
    is_mysql = get_db_backend() == "mysql"
    time_expr = f"DATE_SUB(NOW(), INTERVAL {int(hours)} HOUR)" if is_mysql else f"datetime('now', '-{int(hours)} hours')"
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "SELECT id, file_key, file_type FROM uploaded_files "
            "WHERE scope='temp' AND is_active=1 "
            f"AND created_at < {time_expr}",
        )
        rows = c.fetchall()
    return [{"id": r[0], "file_key": r[1], "file_type": r[2] or ""} for r in rows]

def hard_delete_uploaded_file(file_id: int) -> str:
    with db_lock:
        c = _mg_db.cursor()
        c.execute("SELECT file_key FROM uploaded_files WHERE id=?", (file_id,))
        row = c.fetchone()
        if not row:
            return ""
        c.execute("DELETE FROM uploaded_files WHERE id=?", (file_id,))
        _mg_db.commit()
        return row[0] or ""

def is_scene_liked(user_id: int, scene_id: int) -> bool:
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "SELECT 1 FROM scene_likes WHERE user_id=? AND scene_id=? AND value=1",
            (user_id, scene_id))
        return c.fetchone() is not None

def toggle_scene_like(user_id: int, scene_id: int) -> tuple[bool, int]:
    uid = str(user_id or "")
    if not uid:
        return (False, get_scene_reaction(scene_id, 0)["up"])
    
    result = set_scene_reaction(scene_id, uid, 1)
    return (result["mine"] == 1, result["up"])

def batch_scene_liked(user_id: int, scene_ids: list[int]) -> dict[int, bool]:
    if not scene_ids or not user_id:
        return {}
    placeholders = ",".join(["?"] * len(scene_ids))
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            f"SELECT scene_id FROM scene_likes WHERE user_id=? AND scene_id IN ({placeholders}) AND value=1",
            [user_id] + scene_ids,
        )
        liked_ids = {r[0] for r in c.fetchall()}
    return {sid: (sid in liked_ids) for sid in scene_ids}

def is_skill_liked(user_id: int, skill_id: int) -> bool:
    with db_lock:
        c = _mg_db.cursor()
        c.execute("SELECT 1 FROM skill_likes WHERE user_id=? AND skill_id=?", (user_id, skill_id))
        return c.fetchone() is not None

def toggle_skill_like(user_id: int, skill_id: int) -> tuple[bool, int]:
    with db_lock:
        c = _mg_db.cursor()

        def _bump_like(delta: int) -> None:
            from src.kernel.domain_read import runtime_lib as _rt_lib_lk
            from src.kernel import cross_write as _xw_lk
            _rt_lk = _rt_lib_lk(foreign_only=True)
            if _rt_lk is not None:
                _rt_lk_ok = _rt_lk
                if _xw_lk.submit_if_lib(
                        _rt_lk_ok, "runtime", "skill_like_bump",
                        f"skill-like:{skill_id}:{delta:+d}",
                        {"skill_id": int(skill_id), "delta": int(delta)},
                        lambda: _rt_lk_ok.adjust_skill_like_count(int(skill_id), int(delta)), log):
                    return
            
            _rt.exec_any("skill_like_inc" if delta > 0 else "skill_like_dec", (skill_id,))

        c.execute("SELECT 1 FROM skill_likes WHERE user_id=? AND skill_id=?", (user_id, skill_id))
        if c.fetchone():
            c.execute("DELETE FROM skill_likes WHERE user_id=? AND skill_id=?", (user_id, skill_id))
            _bump_like(-1)
            _mg_db.commit()
            row = _rt.read_one_any("skill_like_count", (skill_id,))
            return (False, row[0] if row else 0)
        else:
            c.execute("INSERT INTO skill_likes (user_id, skill_id) VALUES (?, ?)", (user_id, skill_id))
            _bump_like(+1)
            _mg_db.commit()
            row = _rt.read_one_any("skill_like_count", (skill_id,))
            return (True, row[0] if row else 0)

def batch_skill_liked(user_id: int, skill_ids: list[int]) -> dict[int, bool]:
    if not skill_ids or not user_id:
        return {}
    placeholders = ",".join(["?"] * len(skill_ids))
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            f"SELECT skill_id FROM skill_likes WHERE user_id=? AND skill_id IN ({placeholders})",
            [user_id] + skill_ids,
        )
        liked_ids = {r[0] for r in c.fetchall()}
    return {sid: (sid in liked_ids) for sid in skill_ids}

def get_skill_usage_stats(skill_ids: list[int] | None = None) -> dict[int, dict]:
    with db_lock:
        c = _mg_db.cursor()
        if skill_ids:
            placeholders = ",".join(["?"] * len(skill_ids))
            
            c.execute(
                f"SELECT sr.skill_id, "
                f"COUNT(DISTINCT sr.scene_id) AS scene_count, "
                f"COUNT(DISTINCT d.id) AS repo_count "
                f"FROM scene_skill_ref sr "
                f"LEFT JOIN devops_pipeline_scene d ON sr.scene_id = d.market_scene_id "
                f"WHERE sr.skill_id IN ({placeholders}) "
                f"GROUP BY sr.skill_id",
                skill_ids,
            )
            return {r[0]: {"scene_count": r[1], "repo_count": r[2]} for r in c.fetchall()}
        
        c.execute(
            "SELECT sr.skill_id, "
            "COUNT(DISTINCT sr.scene_id) AS scene_count, "
            "COUNT(DISTINCT d.id) AS repo_count "
            "FROM scene_skill_ref sr "
            "LEFT JOIN devops_pipeline_scene d ON sr.scene_id = d.market_scene_id "
            "GROUP BY sr.skill_id"
        )
        return {r[0]: {"scene_count": r[1], "repo_count": r[2]} for r in c.fetchall()}

def get_skill_scenes(skill_id: int) -> list[dict]:
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "SELECT sm.id, sm.name, sm.display_name FROM scene_skill_ref sr "
            "JOIN scene_market sm ON sr.scene_id = sm.id "
            "WHERE sr.skill_id=? AND sm.is_active=1",
            (skill_id,),
        )
        return [{"id": r[0], "name": r[1], "display_name": r[2] or r[1]} for r in c.fetchall()]

def batch_skill_scenes(skill_ids: list[int]) -> dict[int, list[dict]]:
    if not skill_ids:
        return {}
    placeholders = ",".join(["?"] * len(skill_ids))
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            f"SELECT sr.skill_id, sm.id, sm.name, sm.display_name FROM scene_skill_ref sr "
            f"JOIN scene_market sm ON sr.scene_id = sm.id "
            f"WHERE sr.skill_id IN ({placeholders}) AND sm.is_active=1",
            skill_ids,
        )
        rows = c.fetchall()
    result: dict[int, list[dict]] = {sid: [] for sid in skill_ids}
    for r in rows:
        sid = r[0]
        if sid not in result:
            result[sid] = []
        result[sid].append({"id": r[1], "name": r[2], "display_name": r[3] or r[2]})
    return result

def get_scene_repo_count(market_scene_id: int) -> int:
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "SELECT COUNT(DISTINCT repo_key) FROM devops_pipeline_scene "
            "WHERE market_scene_id=? AND is_active=1",
            (market_scene_id,),
        )
        row = c.fetchone()
    return row[0] if row else 0

def batch_scene_repo_count(market_scene_ids: list[int]) -> dict[int, int]:
    if not market_scene_ids:
        return {}
    with db_lock:
        c = _mg_db.cursor()
        placeholders = ",".join(["?"] * len(market_scene_ids))
        c.execute(
            f"SELECT market_scene_id, COUNT(DISTINCT repo_key) "
            f"FROM devops_pipeline_scene "
            f"WHERE market_scene_id IN ({placeholders}) AND is_active=1 "
            f"GROUP BY market_scene_id",
            market_scene_ids,
        )
        rows = {r[0]: r[1] for r in c.fetchall()}
    return {mid: rows.get(mid, 0) for mid in market_scene_ids}

def get_scene_repos(market_scene_id: int) -> list[dict]:
    from src.kernel.repo_key import from_repo_key
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "SELECT DISTINCT repo_key FROM devops_pipeline_scene "
            "WHERE market_scene_id=? AND is_active=1",
            (market_scene_id,),
        )
        rows = c.fetchall()
    return [{"repo_key": r[0], "full_name": from_repo_key(r[0])} for r in rows if r[0]]



def get_scene_reaction(scene_id: int, user_id) -> dict:
    uid = str(user_id or "")
    with db_lock:
        c = _mg_db.cursor()
        mine = 0
        if uid:
            c.execute(
                "SELECT value FROM scene_likes WHERE user_id=? AND scene_id=?",
                (uid, scene_id),
            )
            row = c.fetchone()
            mine = int(row[0] or 0) if row else 0
        c.execute(
            "SELECT like_count, dislike_count FROM scene_market WHERE id=?",
            (scene_id,),
        )
        counts = c.fetchone()
    up = int(counts[0] or 0) if counts else 0
    down = int(counts[1] or 0) if counts else 0
    return {"mine": mine, "up": up, "down": down}


def set_scene_reaction(scene_id: int, user_id, value: int) -> dict:
    uid = str(user_id or "")
    if not uid:
        raise ValueError("user_id required")
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "SELECT value FROM scene_likes WHERE user_id=? AND scene_id=?",
            (uid, scene_id),
        )
        row = c.fetchone()
        old = int(row[0] or 0) if row else 0
        new = 0 if value == old else value
        d_up = (1 if new == 1 else 0) - (1 if old == 1 else 0)
        d_down = (1 if new == -1 else 0) - (1 if old == -1 else 0)
        if new == 0:
            c.execute(
                "DELETE FROM scene_likes WHERE user_id=? AND scene_id=?",
                (uid, scene_id),
            )
        elif old == 0:
            c.execute(
                "INSERT INTO scene_likes (user_id, scene_id, value) VALUES (?,?,?)",
                (uid, scene_id, new),
            )
        else:
            c.execute(
                "UPDATE scene_likes SET value=? WHERE user_id=? AND scene_id=?",
                (new, uid, scene_id),
            )
        if d_up or d_down:
            c.execute(
                "UPDATE scene_market SET like_count=like_count+?, "
                "dislike_count=dislike_count+? WHERE id=?",
                (d_up, d_down, scene_id),
            )
        _mg_db.commit()
        c.execute(
            "SELECT like_count, dislike_count FROM scene_market WHERE id=?",
            (scene_id,),
        )
        counts = c.fetchone()
    return {
        "mine": new,
        "up": int(counts[0] or 0) if counts else 0,
        "down": int(counts[1] or 0) if counts else 0,
    }




def get_scene_practice_count(scene_id: int, user_id=0) -> int:
    uid = str(user_id or "")
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "SELECT COUNT(*) FROM grape_t_scene_practice "
            "WHERE scene_id=? AND (status='approved' "
            "OR (author_id=? AND status='pending'))",
            (scene_id, uid),
        )
        row = c.fetchone()
    return row[0] if row else 0


def list_scene_practices(scene_id: int, user_id=0, page: int = 1,
                         page_size: int = 10) -> tuple[list[dict], int]:
    uid = str(user_id or "")
    page = max(1, int(page or 1))
    page_size = max(1, min(50, int(page_size or 10)))
    where = ("scene_id=? AND (status='approved' "
             "OR (author_id=? AND status='pending'))")
    params = (scene_id, uid)
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            f"SELECT COUNT(*) FROM grape_t_scene_practice WHERE {where}", params)
        total = c.fetchone()[0]
        c.execute(
            "SELECT id, title, description, how_text, result_text, author_name, "
            "useful_count, status, created_at FROM grape_t_scene_practice "
            f"WHERE {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            params + (page_size, (page - 1) * page_size),
        )
        rows = c.fetchall()
    practices = [{
        "id": r[0], "title": r[1] or "", "description": r[2] or "",
        "how": r[3] or "", "result": r[4] or "", "author": r[5] or "",
        "useful": r[6] or 0, "status": r[7] or "pending",
        "created_at": str(r[8] or ""),
    } for r in rows]
    return practices, total


def create_scene_practice(scene_id: int, author_id, author_name: str, title: str,
                          description: str = "", how: str = "", result: str = "",
                          repo_key: str = "") -> dict:
    from src.kernel.id_gen import uuid7_str

    pid = uuid7_str()
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "INSERT INTO grape_t_scene_practice "
            "(id, scene_id, repo_key, author_id, author_name, title, description, "
            "how_text, result_text, status, useful_count, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?, 'pending', 0, ?, ?)",
            (pid, scene_id, repo_key or "", str(author_id or ""), author_name or "",
             title, description or "", how or "", result or "", now, now),
        )
        _mg_db.commit()
    return {
        "id": pid, "title": title, "description": description or "",
        "how": how or "", "result": result or "", "author": author_name or "",
        "useful": 0, "status": "pending", "created_at": now,
    }


def create_scene_wish(user_id, user_name: str, scene_name: str, problem: str,
                      expected_flow: str = "", contact: str = "") -> dict:
    from src.kernel.id_gen import uuid7_str

    wid = uuid7_str()
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "INSERT INTO grape_t_scene_wish "
            "(id, user_id, user_name, scene_name, problem, expected_flow, contact, "
            "status, created_at) VALUES (?,?,?,?,?,?,?, 'submitted', ?)",
            (wid, str(user_id or ""), user_name or "", scene_name, problem,
             expected_flow or "", contact or "", now),
        )
        _mg_db.commit()
    return {"id": wid, "created_at": now}



def get_scene_comment_count(scene_id: int) -> int:
    with db_lock:
        c = _mg_db.cursor()
        c.execute("SELECT COUNT(*) FROM grape_t_scene_comment WHERE scene_id=?",
                  (scene_id,))
        row = c.fetchone()
    return row[0] if row else 0


def list_scene_comments(scene_id: int, page: int = 1,
                        page_size: int = 20) -> tuple[list[dict], int]:
    page = max(1, int(page or 1))
    page_size = max(1, min(50, int(page_size or 20)))
    with db_lock:
        c = _mg_db.cursor()
        c.execute("SELECT COUNT(*) FROM grape_t_scene_comment WHERE scene_id=?",
                  (scene_id,))
        total = c.fetchone()[0]
        c.execute(
            "SELECT id, user_id, user_name, content, created_at "
            "FROM grape_t_scene_comment WHERE scene_id=? "
            "ORDER BY seq DESC, created_at DESC, id DESC LIMIT ? OFFSET ?",
            (scene_id, page_size, (page - 1) * page_size),
        )
        rows = c.fetchall()
    comments = [{
        "id": r[0], "user_id": r[1] or "", "user_name": r[2] or "用户",
        "content": r[3] or "", "created_at": str(r[4] or ""),
    } for r in rows]
    return comments, total


def create_scene_comment(scene_id: int, user_id, user_name: str,
                         content: str) -> dict:
    from src.kernel.id_gen import uuid7_str

    now = time.strftime("%Y-%m-%d %H:%M:%S")
    cid = ""
    last_err = None
    with db_lock:
        c = _mg_db.cursor()
        for attempt in range(3):
            cid = uuid7_str()
            try:
                c.execute(
                    "INSERT INTO grape_t_scene_comment "
                    "(id, scene_id, user_id, user_name, content, seq, created_at) "
                    "SELECT ?,?,?,?,?, COALESCE(MAX(seq),0)+1, ? "
                    "FROM grape_t_scene_comment WHERE scene_id=?",
                    (cid, scene_id, str(user_id or ""), user_name or "",
                     content, now, scene_id),
                )
                _mg_db.commit()
                last_err = None
                break
            except Exception as exc:  
                _mg_db.rollback()
                last_err = exc
                if attempt < 2:
                    time.sleep(0.01 * (2 ** attempt))
        if last_err is not None:
            raise last_err
    return {
        "id": cid, "user_id": str(user_id or ""), "user_name": user_name or "",
        "content": content, "created_at": now,
    }

def get_featured_skills(limit: int = 5) -> list[dict]:
    from src.kernel.featured_order import get_featured_order

    ordered_ids = get_featured_order("skill")
    
    from src.kernel.domain_read import owner_lib as _owner_lib  
    _rt_fs = _owner_lib("runtime", foreign_only=True)
    if _rt_fs is not None:
        try:
            return _rt_fs.list_featured_skills(list(ordered_ids or []), limit)
        except Exception as _exc:  
            log.warning(f"runtime lib list_featured_skills failed, fallback: {_exc}")

    
    return _rt.list_featured_skills_any(list(ordered_ids or []), limit)

def get_browser_callback_url() -> str:
    _v = _split_url_configured_value("browser_callback_url")
    if _v:
        return _v
    return get_server_base_url()

def get_worker_connect_url() -> str:
    _v = _split_url_configured_value("worker_connect_url")
    if _v:
        return _v
    return get_server_base_url()

def get_business_api_url_explicit() -> str:
    return _split_url_configured_value("task_business_api_url")

def get_business_api_url() -> str:
    _v = get_business_api_url_explicit()
    if _v:
        return _v
    return get_server_base_url()

def _split_url_configured_value(key: str) -> str:
    try:
        from src.kernel.config import read_server_config
        _v = str(read_server_config().get(key) or "").strip().rstrip("/")
        if _v:
            return _v
    except Exception:
        pass
    try:
        return str(get_meta_value(key) or "").strip().rstrip("/")
    except Exception:
        return ""

_URL_SPLIT_USAGE = {
    "browser_callback_url": "浏览器回调",
    "worker_connect_url": "worker 回连",
    "task_business_api_url": "任务业务 API",
}


def get_url_split_warning() -> str:
    warnings = []
    for _key, _usage in _URL_SPLIT_USAGE.items():
        _v = _split_url_configured_value(_key)
        if not _v:
            continue
        _host = _v.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower()
        if _host in _LOOPBACK_HOSTS:
            warnings.append(
                f"{_key} 当前指向本机回环地址 {_v}，{_usage}对外不可达；"
                f"请在 configs/server-config.json 配置对外可访问地址后重启。"
            )
    return " ".join(warnings)

import json, hashlib, re, time, os, threading, warnings


def resolve_official_checker_skill(agent_type: str) -> dict | None:
    if not agent_type:
        return None
    try:
        from src.kernel.domain_read import runtime_lib as _ru_lib_43d037_f
        _ru_lib_43d037 = _ru_lib_43d037_f(foreign_only=True)
        if _ru_lib_43d037 is not None:
            rows = _ru_lib_43d037.read_all("skill_43d037", (agent_type,))
        else:
            
            rows = _rt.read_all_any("skills_official_by_agent", (agent_type,))
        if not rows:
            return None
        pick = next((r for r in rows
                     if re.search(r"valid|check|review|lint|inspect", r[1] or "", re.IGNORECASE)),
                    rows[0])
        return {
            "id": pick[0], "skill_name": pick[1], "display_name": pick[2] or pick[1],
            "description": pick[3] or "", "agent_type": pick[4] or "",
            "skill_path": pick[5] or pick[1], "file_path": pick[6] or "",
            "scope": pick[7] or "official", "owner_id": pick[8] or "",
            "content_hash": pick[9] or "",
        }
    except Exception as e:
        log.warning(f"resolve_official_checker_skill failed for {agent_type}: {e}")
        return None

def _upsert_repo_credential(c, repo_key: str, cred_type: str, value: "str | None") -> None:
    _now = time.strftime("%Y-%m-%d %H:%M:%S")
    
    
    
    if not str(value or "").strip():
        _insight_public.delete_repo_credential_value(repo_key, cred_type)
        return
    _enc = _encrypt_repo_secret(value or "")
    _insight_public.upsert_repo_credential_value(repo_key, cred_type, _enc, _now)

def repo_cred_write_keys(tok_col: str, wh_col: str) -> "tuple[str, str]":
    return (tok_col or "bot", wh_col or "webhook")

def managed_repo_exists(repo_key: str) -> bool:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    if not repo_key:
        return False
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute("SELECT 1 FROM managed_repos WHERE repo_key=? LIMIT 1", (repo_key,))
            return bool(c.fetchone())
    except Exception as e:
        log.warning(f"Managed repo exists check failed: {e}")
        return False


def managed_repo_exists_any_ci(repo_keys) -> bool:
    from src.kernel.repo_key import repo_key_casefold
    folded = tuple(sorted({f for f in (repo_key_casefold(k) for k in (repo_keys or []) if k)
                           if f}))
    if not folded:
        return False
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            f"SELECT 1 FROM managed_repos WHERE LOWER(repo_key) IN ({','.join('?' * len(folded))}) LIMIT 1",
            folded)
        return bool(c.fetchone())


def _webhook_url_for_provider(base_url: str, provider: str) -> str:
    if not base_url:
        return base_url
    try:
        from src.domains.runtime.public import get_platform_card
        _card = get_platform_card(provider)
        _path = getattr(_card, "webhook_path", "") if _card is not None else ""
    except Exception:
        _path = ""
    if not _path:
        return base_url
    import urllib.parse as _up
    _u = _up.urlsplit(base_url)
    return _up.urlunsplit((_u.scheme, _u.netloc, _path, "", ""))

def clear_repo_bot_token(repo_key: str) -> bool:
    import re as _re_crbt
    from src.kernel.repo_key import to_repo_key, parse_repo_key
    
    
    from src.kernel.session_manager import db as _sm_db, db_lock as _sm_dl
    repo_key = to_repo_key(repo_key)
    provider = parse_repo_key(repo_key)[0]
    try:
        from src.domains.mgmt.vcs import create_provider
        _col = create_provider(provider).token_storage_field()
    except Exception:
        _col = ""
    _has_col = bool(_re_crbt.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", _col or ""))
    _now = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with _sm_dl:
            
            
            c = _sm_db.cursor()
            try:
                if _has_col:
                    c.execute(
                        f"UPDATE managed_repos SET {_col}='', bot_token_status='' "
                        f"WHERE repo_key=?", (repo_key,))
                    found = c.rowcount > 0
                else:
                    
                    
                    _insight_public.clear_repo_credential_value(repo_key, _now)
                    c.execute(
                        "UPDATE managed_repos SET bot_token_status='' WHERE repo_key=?",
                        (repo_key,))
                    found = c.rowcount > 0
                _sm_db.commit()
            finally:
                try:
                    c.close()
                except Exception:
                    pass
        return found
    except Exception as e:
        log.warning(f"clear_repo_bot_token failed: {e}")
        return False

def get_business_api_port() -> str:
    _v = _split_url_configured_value("task_business_api_port")
    if _v:
        return _v
    return str(os.environ.get("GRAPE_BUSINESS_PORT") or "").strip()

def get_task_service_api_url_explicit(service: str) -> str:
    key = _TASK_SERVICE_API_KEYS.get((service or "").strip().lower(), "")
    return _split_url_configured_value(key) if key else ""

def get_task_gateway_base_url() -> str:
    return _split_url_configured_value("task_gateway_base_url")

def _load_credential_json(raw: str, *, errors: "dict | None" = None) -> dict:
    from src.domains.mgmt.auth.credential_crypto import decrypt
    if not raw:
        return {}
    try:
        plain = decrypt(raw)
    except Exception as e:
        if errors is not None:
            errors["credential_error"] = "decrypt_failed"
            errors["credential_error_detail"] = str(e)[:120] or type(e).__name__
        return {}
    try:
        return json.loads(plain)
    except Exception as e:
        if errors is not None:
            errors["credential_error"] = "parse_failed"
            errors["credential_error_detail"] = str(e)[:120]
        return {}

def _rebuild_webhook_url_for_provider(webhook_url: str, provider: str) -> str:
    if not webhook_url:
        return webhook_url
    try:
        from src.domains.runtime.public import get_platform_card
        card = get_platform_card(provider)
    except Exception:
        card = None
    if card is None:
        
        
        return webhook_url
    base = webhook_url
    if "/webhook/" in base:
        base = base.split("/webhook/")[0]
    return base.rstrip("/") + card.webhook_path

def get_global_bot_token_for(provider: str) -> str:
    _plat = _platform_bot_token(provider)
    if _plat:
        return _plat
    legacy = _legacy_platform_bot_seed(provider, "token")
    if legacy:
        _backfill_platform_bot(provider, token=legacy)
    return legacy




GLOBAL_BOT_TOKEN_SOURCES = ("platform_row", "meta", "file",
                            "platform_row_undecryptable", "none")


def global_bot_token_source(provider: str) -> str:
    try:
        if _platform_bot_token(provider):
            return "platform_row"
        _legacy, _source = _legacy_platform_bot_seed(
            provider, "token", use_cache=False, with_source=True)
        if _source:
            return _source
        if global_bot_token_decrypt_failed(provider):
            return "platform_row_undecryptable"
    except Exception as e:
        log.debug(f"global_bot_token_source({provider}) failed: {e}")
        return "none"
    return "none"

def get_global_gitee_bot_username() -> str:
    return _platform_bot_username("gitee") or _card_bot_username("gitee")


def get_global_bot_usernames_for(provider: str) -> list[str]:
    username = _platform_bot_username(provider)
    if username:
        return [username]
    username = _card_bot_username(provider)
    if username:
        _backfill_platform_bot(provider, username=username)
        return [username]
    return []

def _path_b_prefix_clause(provider: str) -> str:
    try:
        from src.domains.runtime.public import default_vcs_provider
        _default = default_vcs_provider()
    except Exception:
        _default = ""
    if provider == _default:
        return f"(repo_key LIKE '{provider}:%' OR repo_key NOT LIKE '%:%')"
    return f"repo_key LIKE '{provider}:%'"

def get_user_platform_token(user_id: str, provider: str) -> str:
    if not user_id or str(user_id or "") in ("", "0") or not provider:
        return ""
    try:
        creds = get_credentials(user_id)
        for c in creds:
            if c.get("provider") == provider:
                return c.get("config", {}).get("token", "") or ""
    except Exception as e:
        log.warning(f"get_user_platform_token failed for user={user_id} provider={provider}: {e}")
    return ""

def get_webhook_secret_by_repo_key_any(full_name: str, provider: str = "") -> str:
    _rk = ""
    if provider:
        from src.kernel.repo_key import to_repo_key as _trk_ws
        _rk = _trk_ws(full_name, provider=provider)
    
    try:
        from src.kernel.persistence.repositories import managed_repo_repository as _mrr
        from src.kernel.persistence.uow import uow as _uow
        with _uow() as session:
            if _rk:
                
                
                _d_ws = _decode_webhook_secret(_mrr.get_webhook_secret(session, _rk) or "", repo_key=_rk)
                if _d_ws:
                    return _d_ws
                return ""
            for d in _mrr.find_by_full_name_any_provider(session, full_name):
                _d_ws = _decode_webhook_secret(d.webhook_secret or "", repo_key=getattr(d, "repo_key", "") or "")
                if _d_ws:
                    return _d_ws
    except Exception as e:
        log.warning(f"get_webhook_secret_by_repo_key_any ORM failed: {e}")
    return ""

def any_repo_credential_for_repos(repo_keys: "list[str]") -> bool:
    keys = [k for k in (repo_keys or []) if k]
    if not keys:
        return False
    try:
        
        return _insight_public.any_repo_credential(keys)
    except Exception as e:
        log.warning(f"any_repo_credential_for_repos failed: {e}")
        return False

def get_repo_credential_meta(repo_key: str, cred_type: str) -> "dict | None":
    try:
        
        row = _insight_public.repo_credential_meta(repo_key, cred_type)
        if not row:
            return None
    except Exception as e:
        log.warning(f"get_repo_credential_meta failed: {e}")
        return None
    
    
    
    raw = row[0] or ""
    reason = ""
    try:
        plain, undecryptable = _decrypt_repo_secret(raw), False
    except Exception as e:
        from src.domains.mgmt.auth.credential_crypto import UnknownKeyError

        reason = "unknown_key" if isinstance(e, UnknownKeyError) else "decrypt_failed"
        log.warning(f"repo credential unusable: repo_key={repo_key} cred_type={cred_type} "
                    f"reason={reason} err={type(e).__name__}")
        plain, undecryptable = "", True
    return {"value": plain, "id": row[1] or "", "undecryptable": undecryptable,
            "reason": reason}

def _decrypt_repo_secret(raw: str) -> str:
    if not raw:
        return raw
    from src.domains.mgmt.auth.credential_crypto import decrypt
    return decrypt(raw)

def _encrypt_repo_secret(plaintext: str) -> str:
    if not plaintext:
        return plaintext
    from src.domains.mgmt.auth.credential_crypto import encrypt
    return encrypt(plaintext)


def _encode_webhook_secret(plain: str) -> str:
    return _encrypt_repo_secret(plain or "")


def _decode_webhook_secret(raw: str, repo_key: str = "") -> str:
    if not raw:
        return ""
    from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
    return decrypt_field_or_empty(raw, field="webhook_secret", repo_key=repo_key)


def _clear_repo_path_b_identity(rk: str):
    from src.kernel.session_manager import db as _db, db_lock as _db_lock
    with _db_lock:
        _cur = _db.cursor()
        _cur.execute("UPDATE managed_repos SET host_user_id='' WHERE repo_key=?", (rk,))
        _db.commit()
    try:
        from src.domains.mgmt.public import set_repo_bot_token_status_any
        set_repo_bot_token_status_any(rk, "")
    except Exception as e:
        log.warning(f"_clear_repo_path_b_identity: clear status failed: {e}")


def set_repo_bot_credential_encrypted(repo_key: str, token: str) -> dict:
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo_key) or ""
    if not rk:
        raise ValueError("invalid repo_key")
    from datetime import datetime as _dt
    _updated_at = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
    from src.domains.insight import public as _insight_public
    _prev_raw = ""
    try:
        _prev_raw = _insight_public.repo_credential_value(rk, "bot") or ""
    except Exception:
        _prev_raw = ""
    _r = _insight_public.upsert_repo_credential_value(
        rk, "bot", _encrypt_repo_secret(token or ""), _updated_at)
    
    
    
    try:
        _clear_repo_path_b_identity(rk)
    except Exception:
        try:
            _insight_public.upsert_repo_credential_value(
                rk, "bot", _prev_raw, _updated_at)
        except Exception as _rb_err:
            log.warning(f"set_repo_bot_credential_encrypted: rollback rc failed "
                        f"repo={rk}: {_rb_err}")
        raise
    return _r

def get_repo_credential_value(repo_key: str, cred_type: str) -> str:
    try:
        
        from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
        return decrypt_field_or_empty(
            _insight_public.repo_credential_value(repo_key, cred_type),
            field=cred_type or "repo_credential", repo_key=repo_key)
    except Exception as e:
        log.warning(f"get_repo_credential_value failed: {e}")
        return ""


"""用户系统数据库：users/credentials/vms/skills 表管理

D32 迁移完成后 user_accounts 表为死表，不再被业务代码读取。
Issue #1588 B 批：老表包装函数（create_user/get_user/get_user_by_username/list_users/
delete_user/update_password/verify_user/get_token_version/increment_token_version/
save_user_account/delete_user_account 等 16 个包装、其私有别名与字段常量）
已整体删除——新代码一律使用 src/domains/mgmt/auth/grape_account_db.py：
  账号 CRUD → create_grape_account/get_grape_account_by_id/get_grape_account_by_username
  密码/校验 → update_password/verify_grape_account
  token_version → grape_account_db.get_token_version/increment_token_version
  外部绑定 → create_external_identity/get_external_identity
"""

_SPLIT_KEY_USAGE = {
    "browser_callback_url": "浏览器回调",
    "worker_connect_url": "worker 回连",
    "task_business_api_url": "任务业务 API",
}




_TASK_SERVICE_API_KEYS = {
    "vcs": "task_vcs_api_url",
    "issue": "task_issue_api_url",
    "a2a": "task_a2a_api_url",
}





def get_host_detail(repo_key: str) -> dict:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    empty = {"status": "", "step": "", "error": "", "updated_at": ""}
    try:
        with db_lock:
            c = _mg_db.cursor()
            c.execute(
                "SELECT host_status, host_step, host_error, host_updated_at "
                "FROM managed_repos WHERE repo_key=?", (repo_key,))
            row = c.fetchone()
            if not row:
                return empty
            return {
                "status": str(row[0] or ""),
                "step": str(row[1] or ""),
                "error": str(row[2] or ""),
                "updated_at": str(row[3] or ""),
            }
    except Exception as e:
        log.warning(f"Get host detail failed: {e}")
        return empty
