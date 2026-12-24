from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)


class PersonalOrgBackfillMigration:

    NAME = "personal-orgs-from-accounts"

    def __call__(self, conn: Any = None) -> dict:
        from src.api import db_setup as ds

        target = ds.db if conn is None else conn
        c = target.cursor()
        if not ds._table_present(c, "grape_accounts"):
            raise ds._NonOwnerObject(
                "grape_accounts 不在本库（非 mgmt owner 域），跳过个人组织回填")

        from src.kernel.id_gen import uuid7_str

        stats = {"orgs_created": 0, "managed_repos": 0}

        c.execute("SELECT id, username FROM grape_accounts WHERE status=1")
        for uid, uname in list(c.fetchall() or []):
            uid_s = str(uid)
            c.execute("SELECT id FROM organization WHERE owner_id=? AND is_personal=1", (uid_s,))
            if c.fetchone():
                continue
            slug = f"personal-{uid_s}"
            c.execute("SELECT id FROM organization WHERE slug=?", (slug,))
            if c.fetchone():
                slug = f"personal-{uid_s}-{str(uname or '')[:8]}"
            org_id = uuid7_str()
            name = f"{uname or uid_s}的个人空间"
            c.execute(
                "INSERT INTO organization (id, name, slug, description, owner_id, is_personal) "
                "VALUES (?, ?, ?, '', ?, 1)",
                (org_id, name, slug, uid_s),
            )
            c.execute(
                "INSERT OR IGNORE INTO org_member (org_id, user_id, role) VALUES (?, ?, 'owner')",
                (org_id, uid_s),
            )
            stats["orgs_created"] += 1

        if ds._table_present(c, "managed_repos"):
            c.execute("SELECT repo_key FROM managed_repos WHERE org_id='' OR org_id IS NULL")
            for (repo_key,) in list(c.fetchall() or []):
                c.execute(
                    "SELECT user_id FROM user_repos WHERE repo_key=? AND is_admin=1 LIMIT 1",
                    (repo_key,),
                )
                row = c.fetchone()
                if not row:
                    continue
                c.execute(
                    "SELECT id FROM organization WHERE owner_id=? AND is_personal=1",
                    (str(row[0]),),
                )
                org = c.fetchone()
                if not org:
                    continue
                cur = c.execute(
                    "UPDATE managed_repos SET org_id=? WHERE repo_key=?"
                    " AND (org_id='' OR org_id IS NULL)",
                    (org[0], repo_key),
                )
                stats["managed_repos"] += int(getattr(cur, "rowcount", 0) or 0)

        target.commit()
        log.info(f"personal org backfill: {stats}")
        return stats


def migrate_personal_orgs_from_accounts(conn: Any = None) -> dict:
    return PersonalOrgBackfillMigration()(conn)
