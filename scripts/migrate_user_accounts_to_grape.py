#!/usr/bin/env python3
import argparse
import json
import logging
import os
import sys
import time

_project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from src.kernel.session_manager import db, db_lock

log = logging.getLogger("devops-bot")



def _skip_foreign_table(table: str) -> bool:
    try:
        from src.kernel.table_ownership import db_name_domain, owner_of
    except Exception:
        return False
    dom = db_name_domain()
    if not dom:
        return False
    own = owner_of(table)
    if own and own != dom:
        log.info(f"  [SKIP] {table}: owner={own} 非本域（{dom}），由 owner 进程迁移")
        return True
    return False


def _ensure_grape_account(username, password_hash, nickname,
                          token_version, created_at, last_active_at,
                          dry_run) -> int | None:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM grape_accounts WHERE username = ?", (username,))
        existing = c.fetchone()
        if existing:
            return existing[0]

        if dry_run:
            print(f"    [DRY-RUN] 将创建 grape_accounts: {username}")
            return None

        c.execute(
            "INSERT INTO grape_accounts "
            "(username, email, password_hash, nickname, status, token_version, "
            " last_active_at, created_at, updated_at) "
            "VALUES (?, NULL, ?, ?, 1, ?, ?, ?, datetime('now'))",
            (username, password_hash, nickname or "",
             token_version or 0, last_active_at, created_at)
        )
        db.commit()
        return c.lastrowid


def _ensure_external_identity(grape_user_id, provider, external_id,
                              external_login, access_token, dry_run) -> bool:
    if not external_id:
        return True

    from src.domains.mgmt.auth.credential_crypto import encrypt
    encrypted_token = encrypt(access_token or "") if access_token else ""

    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT 1 FROM external_identities WHERE provider = ? AND external_id = ?",
                (provider, external_id)
            )
            if c.fetchone():
                return True

            if dry_run:
                print(f"    [DRY-RUN] 将创建 external_identities: {provider} {external_id[:8]}...")
                return True

            c.execute(
                "INSERT INTO external_identities "
                "(grape_user_id, provider, external_id, external_login, "
                " access_token, refresh_token, status, token_expires_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, '', 1, '', datetime('now'), datetime('now'))",
                (grape_user_id, provider, external_id, external_login or "",
                 encrypted_token)
            )
            db.commit()
        return True
    except Exception as e:
        log.warning(f"_ensure_external_identity failed: provider={provider}, external_id={external_id[:8]}, error={e}")
        return False


def _ensure_user_credentials(grape_user_id, provider, config_json, dry_run, source_username="") -> bool:
    if not config_json:
        return True

    try:
        with db_lock:
            c = db.cursor()
            if source_username:
                c.execute("SELECT username FROM grape_accounts WHERE id=?", (grape_user_id,))
                row = c.fetchone()
                if row and row[0] != source_username:
                    log.warning(
                        f"  [WARNING] _ensure_user_credentials: user_id={grape_user_id} "
                        f"belongs to '{row[0]}' not '{source_username}' (ID collision), "
                        f"skipping {provider} credentials to avoid overwriting wrong user's data"
                    )
                    return False

            c.execute(
                "SELECT 1 FROM user_credentials WHERE user_id = ? AND provider = ?",
                (grape_user_id, provider)
            )
            if c.fetchone():
                return True

            if dry_run:
                print(f"    [DRY-RUN] 将创建 user_credentials: {provider}")
                return True

            c.execute(
                "INSERT INTO user_credentials (user_id, provider, config_json, updated_at) "
                "VALUES (?, ?, ?, datetime('now'))",
                (grape_user_id, provider, config_json)
            )
            db.commit()
        return True
    except Exception as e:
        log.warning(f"_ensure_user_credentials failed: provider={provider}, user_id={grape_user_id}, error={e}")
        return False



def _migrate_one_user(row, dry_run) -> tuple[int, int] | None:
    (old_id, username, password_hash, nickname, token_version,
     gitcode_id, gitcode_api_token, github_id, github_login, github_api_token,
     hw_ak, hw_sk, codearts_ak, codearts_sk,
     feishu_app_id, feishu_app_secret,
     created_at, last_active_at) = row

    new_id = _ensure_grape_account(
        username, password_hash, nickname or "",
        token_version, created_at, last_active_at, dry_run
    )
    if new_id is None:
        return None

    failures = []

    if gitcode_id:
        if not _ensure_external_identity(
            new_id, "gitcode", gitcode_id,
            external_login="", access_token=gitcode_api_token or "",
            dry_run=dry_run
        ):
            failures.append("gitcode_external_identity")
    if github_id:
        if not _ensure_external_identity(
            new_id, "github", github_id,
            external_login=github_login or "",
            access_token=github_api_token or "",
            dry_run=dry_run
        ):
            failures.append("github_external_identity")

    if hw_ak or hw_sk:
        if not _ensure_user_credentials(
            new_id, "huawei_cloud",
            json.dumps({"ak": hw_ak or "", "sk": hw_sk or ""}, ensure_ascii=False),
            dry_run, source_username=username
        ):
            failures.append("huawei_cloud_credentials")
    if codearts_ak or codearts_sk:
        if not _ensure_user_credentials(
            new_id, "codearts",
            json.dumps({"ak": codearts_ak or "", "sk": codearts_sk or ""}, ensure_ascii=False),
            dry_run, source_username=username
        ):
            failures.append("codearts_credentials")
    if feishu_app_id or feishu_app_secret:
        if not _ensure_user_credentials(
            new_id, "feishu",
            json.dumps({"app_id": feishu_app_id or "", "app_secret": feishu_app_secret or ""},
                       ensure_ascii=False),
            dry_run, source_username=username
        ):
            failures.append("feishu_credentials")

    if failures:
        log.warning(f"_migrate_one_user: {username} (old_id={old_id}) failures: {failures}")
        return None

    return (old_id, new_id)



def _migrate_user_accounts(dry_run: bool) -> dict[int, int]:
    id_map: dict[int, int] = {}

    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, username, password_hash, nickname, token_version, "
            "gitcode_id, gitcode_api_token, github_id, github_login, github_api_token, "
            "huawei_cloud_ak, huawei_cloud_sk, "
            "CODEARTS_CLI_AK, CODEARTS_CLI_SK, "
            "feishu_app_id, feishu_app_secret, "
            "created_at, last_active_at "
            "FROM user_accounts WHERE username != 'default' AND migrated = 0"
        )
        old_rows = c.fetchall()

    print(f"\n[阶段 1] migrated=0 的行: {len(old_rows)} 行（排除 default）")

    for row in old_rows:
        old_id = row[0]
        username = row[1]

        result = _migrate_one_user(row, dry_run)
        if result is None:
            print(f"  [DRY-RUN] {username} (old_id={old_id})")
            continue

        _, new_id = result
        id_map[old_id] = new_id
        print(f"  {username}: old_id={old_id} → grape_accounts id={new_id}")

        if not dry_run:
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE user_accounts SET migrated=1 WHERE id=?", (old_id,))
                db.commit()

    print(f"[阶段 1] 完成: {len(id_map)} 个用户")
    return id_map



def _get_pk_columns(table: str) -> list[str]:
    try:
        with db_lock:
            c = db.cursor()
            c.execute(f"PRAGMA table_info({table})")
            cols = c.fetchall()
        pk_cols = [r[1] for r in cols if r[5] > 0]
        if not pk_cols:
            return [r[1] for r in cols] if cols else []
        return sorted(pk_cols, key=lambda col: next(r[5] for r in cols if r[1] == col))
    except Exception as e:
        log.warning(f"_get_pk_columns({table}) PRAGMA failed: {e}, trying SHOW KEYS fallback")
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                f"SHOW KEYS FROM {table} WHERE Key_name='PRIMARY'"
            )
            rows = c.fetchall()
        if rows:
            pk_cols = [r[4] for r in rows if r[4]]
            pk_cols = sorted(pk_cols, key=lambda col: next(r[3] for r in rows if r[4] == col))
            return pk_cols
    except Exception as e2:
        log.warning(f"_get_pk_columns({table}) SHOW KEYS fallback also failed: {e2}")
    return []



def _update_related_tables(id_map: dict[int, int], dry_run: bool) -> None:
    tables = [
        ("user_repos", "user_id"),
        ("chat_conversations", "user_id"),
        ("organization", "owner_id"),
        ("org_member", "user_id"),
        ("issue", "user_id"),
        ("issue", "scene_user_id"),
        ("issue_state", "scene_user_id"),
        ("agent_tasks", "user_id"),
        ("scene_market", "source_user_id"),
        ("scene_likes", "user_id"),
        ("skill_likes", "user_id"),
        ("session_api_tokens", "user_id"),
        ("api_tokens", "user_id"),
        ("user_feedback", "user_id"),
        ("org_invitation", "invitee_user_id"),
        ("audit_logs", "user_id"),
        ("exchange_codes", "user_id"),
        ("autopilot_tasks", "created_by"),
        ("community_posts", "user_id"),
        ("community_comments", "user_id"),
        ("community_post_likes", "user_id"),
        ("external_identities", "grape_user_id"),
        ("unified_user_mapping", "user_id"),
        ("feishu_onboard_task", "user_id"),
        ("binding_tickets", "initiating_user_id"),
        ("binding_tickets", "original_user_id"),
        ("user_credentials", "user_id"),
    ]

    print(f"\n[阶段 2] 更新关联表（{len(id_map)} 个映射）")

    for table, column in tables:
        if _skip_foreign_table(table):
            continue
        updated = 0
        skipped = 0
        collisions = 0

        for old_id, new_id in id_map.items():
            with db_lock:
                c = db.cursor()
                c.execute(f"SELECT COUNT(*) FROM {table} WHERE {column} = ?", (old_id,))
                total = c.fetchone()[0]
                c.execute(
                    f"SELECT COUNT(*) FROM {table} "
                    f"WHERE {column} = ? "
                    f"AND {column} NOT IN (SELECT id FROM grape_accounts)",
                    (old_id,)
                )
                migratable = c.fetchone()[0]

                if migratable == 0:
                    if total > 0:
                        log.warning(
                            f"  [WARNING] {table}.{column}: {total} 行 old_id={old_id} "
                            f"撞上新用户 ID，无法自动迁移，需人工核对"
                        )
                        collisions += total
                    skipped += 1
                    continue

                if dry_run:
                    print(f"  [DRY-RUN] {table}.{column}: {migratable} 行 {old_id} → {new_id}")
                    skipped += 1
                    continue

                try:
                    pk_cols = _get_pk_columns(table)
                    if pk_cols:
                        placeholders = ",".join(["?"] * len(pk_cols))
                        c.execute(
                            f"SELECT {','.join(pk_cols)} FROM {table} "
                            f"WHERE {column} = ? "
                            f"AND {column} NOT IN (SELECT id FROM grape_accounts)",
                            (old_id,)
                        )
                        rows_to_migrate = c.fetchall()
                        row_collisions = 0
                        for row_pk in rows_to_migrate:
                            try:
                                set_clause = f"{column} = ?"
                                where_clause = " AND ".join(
                                    f"{pk_cols[i]} = ?" for i in range(len(pk_cols))
                                )
                                c.execute(
                                    f"UPDATE {table} SET {set_clause} "
                                    f"WHERE {where_clause}",
                                    (new_id, *row_pk)
                                )
                                db.commit()
                                updated += 1
                            except Exception as row_err:
                                db.rollback()
                                row_collisions += 1
                                log.warning(
                                    f"  [WARNING] {table}.{column}: row {row_pk} "
                                    f"{old_id} → {new_id} collided (UNIQUE/PK), skipped: {row_err}"
                                )
                        if row_collisions:
                            collisions += row_collisions
                    else:
                        c.execute(
                            f"UPDATE {table} SET {column} = ? "
                            f"WHERE {column} = ? "
                            f"AND {column} NOT IN (SELECT id FROM grape_accounts)",
                            (new_id, old_id)
                        )
                        db.commit()
                        updated += migratable
                except Exception as batch_err:
                    db.rollback()
                    log.warning(
                        f"  [WARNING] {table}.{column}: batch UPDATE {old_id} → {new_id} "
                        f"failed, skipped: {batch_err}"
                    )
                    skipped += 1

        print(f"  {table}.{column}: 更新 {updated} 行, 跳过 {skipped} 行" +
              (f", 撞ID {collisions} 行" if collisions else ""))

    print(f"[阶段 2] 完成")



def _scan_orphan_ids() -> list[dict]:
    orphan_tables = [
        ("user_repos", "user_id"),
        ("chat_conversations", "user_id"),
        ("organization", "owner_id"),
        ("org_member", "user_id"),
        ("issue", "user_id"),
        ("issue", "scene_user_id"),
        ("issue_state", "scene_user_id"),
        ("agent_tasks", "user_id"),
        ("scene_market", "source_user_id"),
        ("scene_likes", "user_id"),
        ("skill_likes", "user_id"),
        ("session_api_tokens", "user_id"),
        ("api_tokens", "user_id"),
        ("user_feedback", "user_id"),
        ("org_invitation", "invitee_user_id"),
        ("audit_logs", "user_id"),
        ("exchange_codes", "user_id"),
        ("autopilot_tasks", "created_by"),
        ("community_posts", "user_id"),
        ("community_comments", "user_id"),
        ("community_post_likes", "user_id"),
        ("external_identities", "grape_user_id"),
        ("unified_user_mapping", "user_id"),
        ("feishu_onboard_task", "user_id"),
        ("binding_tickets", "initiating_user_id"),
        ("binding_tickets", "original_user_id"),
        ("user_credentials", "user_id"),
        ("skill", "owner_id"),
        ("devops_pipeline_scene", "user_id"),
        ("autopilot_subscriptions", "user_id"),
        ("chat_agent_session", "user_id"),
        ("uploaded_files", "created_by"),
        ("event_thread", "created_by"),
    ]
    orphans = []
    for table, column in orphan_tables:
        if _skip_foreign_table(table):
            continue
        try:
            with db_lock:
                c = db.cursor()
                c.execute(
                    f"SELECT {column}, COUNT(*) FROM {table} "
                    f"WHERE {column} != 0 "
                    f"AND {column} NOT IN (SELECT id FROM grape_accounts) "
                    f"GROUP BY {column}"
                )
                for row in c.fetchall():
                    orphans.append({"table": table, "column": column,
                                    "orphan_id": row[0], "count": row[1]})
        except Exception as e:
            log.warning(f"  [SCAN] {table}.{column}: scan failed: {e}")
    return orphans


def _scan_id_collisions() -> list[dict]:
    collisions = []
    try:
        with db_lock:
            c = db.cursor()
            c.execute("""
                SELECT uc.user_id, uc.provider, ga.username
                FROM user_credentials uc
                JOIN grape_accounts ga ON uc.user_id = ga.id
                WHERE uc.provider IN ('gitcode_oauth', 'github_oauth')
                AND NOT EXISTS (
                    SELECT 1 FROM external_identities ei
                    WHERE ei.grape_user_id = uc.user_id
                    AND ei.provider = REPLACE(uc.provider, '_oauth', '')
                    AND ei.status = 1
                )
            """)
            for row in c.fetchall():
                collisions.append({
                    "user_id": row[0], "provider": row[1],
                    "username": row[2],
                    "issue": "user_credentials has OAuth cred but no matching external_identity"
                })
    except Exception as e:
        log.warning(f"  [SCAN] id collision scan failed: {e}")
    return collisions




_COLLISION_WITNESS = {
    "issue": {"scene_user_id": "user_id"},
    "devops_pipeline_scene": {"user_id": "created_by"},
    "scene_market": {"source_user_id": "created_by"},
}

_COLLISION_COLUMNS = [
    ("user_repos", "user_id"),
    ("chat_conversations", "user_id"),
    ("chat_agent_session", "user_id"),
    ("organization", "owner_id"),
    ("org_member", "user_id"),
    ("issue", "user_id"),
    ("issue", "scene_user_id"),
    ("issue_state", "scene_user_id"),
    ("agent_tasks", "user_id"),
    ("autopilot_tasks", "created_by"),
    ("autopilot_subscriptions", "user_id"),
    ("scene_market", "source_user_id"),
    ("scene_likes", "user_id"),
    ("skill_likes", "user_id"),
    ("skill", "owner_id"),
    ("devops_pipeline_scene", "user_id"),
    ("session_api_tokens", "user_id"),
    ("api_tokens", "user_id"),
    ("user_feedback", "user_id"),
    ("user_credentials", "user_id"),
    ("external_identities", "grape_user_id"),
    ("unified_user_mapping", "user_id"),
    ("feishu_onboard_task", "user_id"),
    ("community_posts", "user_id"),
    ("community_comments", "user_id"),
    ("community_post_likes", "user_id"),
    ("uploaded_files", "created_by"),
    ("event_thread", "created_by"),
    ("org_invitation", "invitee_user_id"),
    ("audit_logs", "user_id"),
    ("exchange_codes", "user_id"),
]


def _live_id_of(username: str) -> int:
    if not username:
        return 0
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM grape_accounts WHERE username=?", (username,))
        r = c.fetchone()
    return r[0] if r else 0


def _scan_collisions() -> list[dict]:
    groups = []
    for table, column in _COLLISION_COLUMNS:
        if _skip_foreign_table(table):
            continue
        w_col = _COLLISION_WITNESS.get(table, {}).get(column, "")
        if w_col:
            try:
                with db_lock:
                    c = db.cursor()
                    c.execute(f"SELECT {w_col} FROM {table} LIMIT 0")
            except Exception:
                w_col = ""
        try:
            with db_lock:
                c = db.cursor()
                c.execute(
                    f"SELECT x.{column}, COUNT(*), ua.username, ga.username "
                    f"FROM {table} x "
                    f"JOIN user_accounts ua ON ua.id = x.{column} "
                    f"JOIN grape_accounts ga ON ga.id = x.{column} "
                    f"WHERE ua.username <> ga.username AND x.{column} <> 0 "
                    f"GROUP BY x.{column}, ua.username, ga.username"
                )
                rows = c.fetchall()
        except Exception as e:
            log.warning(f"  [SCAN] {table}.{column}: collision scan failed: {e}")
            continue
        for value, count, legacy_user, live_user in rows:
            target_id = _live_id_of(legacy_user)
            w_legacy = w_live = 0
            if w_col:
                try:
                    with db_lock:
                        c = db.cursor()
                        c.execute(
                            f"SELECT DISTINCT {w_col} FROM {table} WHERE {column} = ?",
                            (value,),
                        )
                        witnesses = [str(r[0]) for r in c.fetchall()
                                     if r[0] not in (None, "")]
                    for w in witnesses:
                        if w == legacy_user or (target_id and w == str(target_id)):
                            w_legacy += 1
                        elif w == live_user or w == str(value):
                            w_live += 1
                except Exception as e:
                    log.warning(f"  [SCAN] {table}.{column}: witness read failed: {e}")
            groups.append({
                "table": table, "column": column, "value": value, "count": count,
                "legacy_user": legacy_user, "legacy_id": target_id, "live_user": live_user,
                "witness_col": w_col, "witness_legacy": w_legacy, "witness_live": w_live,
            })
    return groups


def _remap_collisions(dry_run: bool = False) -> tuple[int, int]:
    groups = _scan_collisions()
    if not groups:
        print("\n[撞号重映射] 0 组撞号行")
        return 0, 0

    rewritten = pending = 0
    for g in groups:
        w_col = g["witness_col"]
        confirmed = bool(w_col) and g["witness_legacy"] > 0 and g["witness_live"] == 0
        if not confirmed or not g["legacy_id"]:
            pending += g["count"]
            log.warning(
                f"  [COLLISION-MANUAL] {g['table']}.{g['column']}={g['value']}: "
                f"{g['count']} 行，应属 {g['legacy_user']}"
                f"(新体系 id={g['legacy_id'] or '无'})，现落在 {g['live_user']} 名下；"
                f"无证人列或证据冲突，需人工核对"
            )
            continue

        if dry_run:
            print(f"  [DRY-RUN] {g['table']}.{g['column']}: {g['count']} 行 "
                  f"{g['value']} → {g['legacy_id']}（{g['legacy_user']}）")
            rewritten += g["count"]
            continue

        pk_cols = _get_pk_columns(g["table"]) or []
        if not pk_cols:
            pending += g["count"]
            log.warning(f"  [COLLISION-MANUAL] {g['table']}.{g['column']}: 无主键，跳过")
            continue
        with db_lock:
            c = db.cursor()
            c.execute(
                f"SELECT {','.join(pk_cols)} FROM {g['table']} "
                f"WHERE {g['column']} = ? AND ({w_col} = ? OR {w_col} = ?)",
                (g["value"], g["legacy_user"], str(g["legacy_id"])),
            )
            pks = c.fetchall()
        for pk in pks:
            where = " AND ".join(f"{col} = ?" for col in pk_cols)
            try:
                with db_lock:
                    c = db.cursor()
                    c.execute(
                        f"UPDATE {g['table']} SET {g['column']} = ? WHERE {where}",
                        (g["legacy_id"], *pk),
                    )
                    db.commit()
                rewritten += 1
            except Exception as e:
                db.rollback()
                pending += 1
                log.warning(
                    f"  [COLLISION-MANUAL] {g['table']}.{g['column']} pk={pk} "
                    f"{g['value']} → {g['legacy_id']} 唯一键冲突跳过: {e}"
                )
    print(f"\n[撞号重映射] 改写 {rewritten} 行，待人工 {pending} 行")
    return rewritten, pending


def parse_remap_spec(spec: str) -> list[tuple[str, str, int, int]]:
    pairs = []
    for item in spec.split(","):
        item = item.strip()
        if not item:
            continue
        loc, _, mapping = item.partition("=")
        old, _, new = mapping.partition(":")
        table, _, column = loc.partition(".")
        if not (table and column and old and new):
            raise SystemExit(f"--remap-spec 格式错误: {item!r}（应形如 table.column=旧值:新值）")
        pairs.append((table.strip(), column.strip(), int(old), int(new)))
    return pairs


def _remap_spec(pairs: list[tuple[str, str, int, int]], dry_run: bool = False) -> tuple[int, int]:
    rewritten = pending = 0
    for table, column, old, new in pairs:
        pk_cols = _get_pk_columns(table) or []
        if not pk_cols:
            print(f"  [SPEC] {table}.{column}: 无主键，跳过")
            continue
        with db_lock:
            c = db.cursor()
            c.execute(f"SELECT {','.join(pk_cols)} FROM {table} WHERE {column} = ?", (old,))
            pks = c.fetchall()
        if dry_run:
            print(f"  [DRY-RUN] {table}.{column}: {len(pks)} 行 {old} → {new}")
            rewritten += len(pks)
            continue
        for pk in pks:
            where = " AND ".join(f"{col} = ?" for col in pk_cols)
            try:
                with db_lock:
                    c = db.cursor()
                    c.execute(f"UPDATE {table} SET {column} = ? WHERE {where}", (new, *pk))
                    db.commit()
                rewritten += 1
            except Exception as e:
                db.rollback()
                pending += 1
                log.warning(f"  [SPEC] {table}.{column} pk={pk} {old} → {new} 唯一键冲突跳过: {e}")
    print(f"\n[定向重映射] 改写 {rewritten} 行，冲突 {pending} 行")
    return rewritten, pending



def _legacy_table_exists() -> bool:
    with db_lock:
        c = db.cursor()
        c.execute("PRAGMA table_info(user_accounts)")
        return bool(c.fetchall())


def _need_migration() -> bool:
    from src.kernel.ddl_safety import table_exists, table_columns
    with db_lock:
        c = db.cursor()
        if not table_exists(c, "user_accounts"):
            return False
        if "migrated" not in table_columns(c, "user_accounts"):
            return True
        c.execute("SELECT 1 FROM user_accounts WHERE username != 'default' "
                  "AND (migrated = 0 OR migrated IS NULL) LIMIT 1")
        return c.fetchone() is not None


def _ensure_migrated_column():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("ALTER TABLE user_accounts ADD COLUMN migrated INTEGER DEFAULT 0")
            db.commit()
            print("[DDL] user_accounts.migrated 列已添加")
        except Exception as e:
            if "duplicate column" not in str(e).lower():
                raise


def _repair_missing_credentials(dry_run: bool) -> None:
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT ua.id, ua.username, ua.huawei_cloud_ak, ua.huawei_cloud_sk, "
            "ua.CODEARTS_CLI_AK, ua.CODEARTS_CLI_SK, "
            "ua.feishu_app_id, ua.feishu_app_secret, "
            "ua.github_id, ua.github_api_token, ua.github_login "
            "FROM user_accounts ua "
            "WHERE ua.migrated=1 AND ua.username != 'default'"
        )
        rows = c.fetchall()

    repaired = 0
    for row in rows:
        (ua_id, username, hw_ak, hw_sk, ca_ak, ca_sk,
         fs_app, fs_secret, gh_id, gh_token, gh_login) = row

        with db_lock:
            c = db.cursor()
            c.execute("SELECT id FROM grape_accounts WHERE username=?", (username,))
            r = c.fetchone()
        if not r:
            continue
        grape_id = r[0]

        if hw_ak or hw_sk:
            if not _ensure_user_credentials(
                grape_id, "huawei_cloud",
                json.dumps({"ak": hw_ak or "", "sk": hw_sk or ""}, ensure_ascii=False),
                dry_run, source_username=username
            ):
                log.warning(f"_repair_missing_credentials: failed huawei_cloud for {username}")
            else:
                repaired += 1

        if ca_ak or ca_sk:
            if not _ensure_user_credentials(
                grape_id, "codearts",
                json.dumps({"ak": ca_ak or "", "sk": ca_sk or ""}, ensure_ascii=False),
                dry_run, source_username=username
            ):
                log.warning(f"_repair_missing_credentials: failed codearts for {username}")
            else:
                repaired += 1

        if fs_app or fs_secret:
            if not _ensure_user_credentials(
                grape_id, "feishu",
                json.dumps({"app_id": fs_app or "", "app_secret": fs_secret or ""}, ensure_ascii=False),
                dry_run, source_username=username
            ):
                log.warning(f"_repair_missing_credentials: failed feishu for {username}")
            else:
                repaired += 1

        if gh_id and gh_token:
            if not _ensure_external_identity(
                grape_id, "github", gh_id,
                external_login=gh_login or "", access_token=gh_token,
                dry_run=dry_run
            ):
                log.warning(f"_repair_missing_credentials: failed github token for {username}")
            else:
                repaired += 1

    if repaired > 0:
        log.info(f"D32 repair: 补迁移 {repaired} 条缺失凭据")



def run_migration(dry_run: bool = False, force: bool = False,
                  remap_collisions: bool = False) -> dict[int, int]:
    log.info(f"D32 migration: user_accounts → grape_accounts (dry_run={dry_run}, force={force})")

    if not _legacy_table_exists():
        with db_lock:
            db.cursor().execute("SELECT 1 FROM grape_accounts LIMIT 1").fetchone()
        log.info("D32 migration: 源表 user_accounts 不存在（全新库），无历史账号，跳过")
        return {}
    if not force and not _need_migration():
        log.info("D32 migration: 无待迁移数据，跳过")
        return {}

    _ensure_migrated_column()

    if force and not dry_run:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE user_accounts SET migrated=0 WHERE username != 'default'")
            db.commit()
            log.info(f"D32 migration: force 模式，重置 {c.rowcount} 行 migrated=0")

    id_map = _migrate_user_accounts(dry_run)

    if id_map:
        _update_related_tables(id_map, dry_run)

    _repair_missing_credentials(dry_run)

    if not dry_run:
        orphans = _scan_orphan_ids()
        if orphans:
            print(f"\n[阶段 3] 孤儿 ID 扫描: 发现 {len(orphans)} 组孤儿")
            for idx, o in enumerate(orphans):
                if idx >= 20:
                    break
                log.warning(f"  [ORPHAN] {o['table']}.{o['column']}: id={o['orphan_id']} count={o['count']}")
            if len(orphans) > 20:
                log.warning(f"  [ORPHAN] 其余 {len(orphans) - 20} 条同类明细已折叠（本次共 {len(orphans)} 条）")
            print("[阶段 3] 有孤儿 ID，迁移不完整，需人工处理")
        else:
            print(f"\n[阶段 3] 孤儿 ID 扫描: 0 孤儿，迁移完整")

        collisions = _scan_id_collisions()
        if collisions:
            print(f"\n[阶段 3] 撞 ID 错位检测: 发现 {len(collisions)} 组疑似错位")
            for idx, c in enumerate(collisions):
                if idx >= 20:
                    break
                log.warning(f"  [COLLISION] user_id={c['user_id']} username={c['username']} "
                            f"provider={c['provider']}: {c['issue']}")
            if len(collisions) > 20:
                log.warning(f"  [COLLISION] 其余 {len(collisions) - 20} 条同类明细已折叠"
                            f"（本次共 {len(collisions)} 条）")
            print("[阶段 3] 有撞 ID 错位，需人工核对凭据归属")
        else:
            print(f"[阶段 3] 撞 ID 错位检测: 0 错位")

        coll_groups = _scan_collisions()
        if coll_groups:
            coll_rows = sum(g["count"] for g in coll_groups)
            confirmed = sum(g["count"] for g in coll_groups
                            if g["witness_col"] and g["witness_legacy"] > 0
                            and g["witness_live"] == 0)
            print(f"\n[阶段 3] 撞号扫描: {len(coll_groups)} 组 / {coll_rows} 行"
                  f"（其中 {confirmed} 行有证人证据，可用 --remap-collisions 定向修复）")
            for g in sorted(coll_groups, key=lambda x: -x["count"])[:40]:
                msg = (f"  [COLLISION] {g['table']}.{g['column']}={g['value']} "
                       f"count={g['count']} 应属 {g['legacy_user']}"
                       f"(新体系 id={g['legacy_id'] or '无'})  现落在 {g['live_user']} 名下"
                       f"  证人:{g['witness_col'] or '无'}"
                       f"(旧{g['witness_legacy']}/新{g['witness_live']})")
                print(msg)
                log.warning(msg)
            print("[阶段 3] 撞号行不会自动改写；确认后用 --execute --remap-collisions 定向修复")
        else:
            print(f"[阶段 3] 撞号扫描: 0 组撞号行")

        if remap_collisions:
            _remap_collisions(dry_run=False)

    migrated = sum(1 for v in id_map.values() if v != -1)
    log.info(f"D32 migration: 完成，迁移 {migrated} 个用户")
    return id_map


def main():
    parser = argparse.ArgumentParser(
        description="迁移 user_accounts → grape_accounts + external_identities + user_credentials"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="预览，不修改数据")
    mode.add_argument("--execute", action="store_true", help="实际执行")
    parser.add_argument("--force", action="store_true", help="重置 migrated=0 后重新执行")
    parser.add_argument("--remap-collisions", action="store_true", dest="remap_collisions",
                        help="额外执行撞号行定向重映射（只改写被证人列证实的行；"
                             "建议先 --dry-run 预览）")
    parser.add_argument("--remap-spec", default="", dest="remap_spec",
                        help="人工确认过的定向修复，形如 \"table.column=旧值:新值,"
                             "table2.col2=旧:新\"（不做证据判定，先自行备份）")
    args = parser.parse_args()

    print("=" * 60)
    print(f"迁移脚本: user_accounts → grape_accounts")
    print(f"模式: {'DRY-RUN' if args.dry_run else 'EXECUTE'}"
          + (" [FORCE]" if args.force else "")
          + (" [REMAP-COLLISIONS]" if args.remap_collisions else ""))
    print(f"时间: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 60)

    if args.remap_collisions and args.dry_run:
        _remap_collisions(dry_run=True)
        print("\n这是 DRY-RUN 预览。加 --execute 参数实际执行。")
        return

    if args.remap_spec:
        pairs = parse_remap_spec(args.remap_spec)
        print(f"定向重映射规则: {len(pairs)} 条")
        _remap_spec(pairs, dry_run=args.dry_run)
        if args.dry_run:
            print("\n这是 DRY-RUN 预览。加 --execute 参数实际执行。")
        return

    id_map = run_migration(dry_run=args.dry_run, force=args.force,
                           remap_collisions=args.remap_collisions)

    if id_map:
        print("\n" + "=" * 60)
        print("ID 映射 (old → new):")
        for old_id, new_id in sorted(id_map.items()):
            print(f"  {old_id} → {new_id}")
        print("=" * 60)

    if args.dry_run:
        print("\n这是 DRY-RUN 预览。加 --execute 参数实际执行。")
    else:
        print("\n迁移完成。")


if __name__ == "__main__":
    main()
