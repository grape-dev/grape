import hashlib
import os


USER_ID = 87
USER_NAME = "songspace"
OTHER_NAME = "bob"
REPO_FULL = "songspace/blog-team"
REPO_KEY = "gitcode:songspace/blog-team"


def configure_env(module_file, db_filename):
    root = os.path.normpath(os.path.join(os.path.dirname(module_file), "..", ".."))
    os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(root, "data", db_filename))
    os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
    for key in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER",
                "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
        os.environ.pop(key, None)


def seed_db(prefix, org_personal, org_company, org_repo_owner):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE ?", (f"{prefix}-%",))
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (f"{prefix}-%",))
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=0")
        c.execute("DELETE FROM organization WHERE id IN (?,?,?)",
                  (org_personal, org_company, org_repo_owner))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM grape_accounts WHERE id IN (?,?)", (USER_ID, 88))
        c.execute(
            "INSERT INTO organization (id, name, slug, owner_id, is_personal) VALUES (?,?,?,?,1)",
            (org_personal, f"{prefix}-songspace", f"{prefix}-songspace", USER_ID))
        c.execute(
            "INSERT INTO organization (id, name, slug, owner_id, is_personal) VALUES (?,?,?,?,0)",
            (org_company, f"{prefix}-company", f"{prefix}-company", USER_ID))
        c.execute("INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, org_id) "
                  "VALUES (?,?,?,?,?)", (REPO_KEY, USER_NAME, "blog-team", REPO_FULL, org_repo_owner))
        c.execute("INSERT OR IGNORE INTO grape_accounts (id, username) VALUES (?,?)", (USER_ID, USER_NAME))
        c.execute("INSERT OR IGNORE INTO grape_accounts (id, username) VALUES (?,?)", (88, OTHER_NAME))
        db.commit()


def cleanup_db(prefix, org_personal, org_company, org_repo_owner):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE ?", (f"{prefix}-%",))
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (f"{prefix}-%",))
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=0")
        c.execute("DELETE FROM organization WHERE id IN (?,?,?)",
                  (org_personal, org_company, org_repo_owner))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM grape_accounts WHERE id IN (?,?)", (USER_ID, 88))
        db.commit()


def user_for(org_company):
    return {"id": USER_ID, "username": USER_NAME, "auth_type": "jwt", "org_id": org_company}


def create_cred(name, scope, owner_name, engine, device_name=None, repo_key="", org_id=0):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, owner_id, repo_key, org_id, status) "
            "VALUES (?,?,?,?,?,?,?,?, 'active')",
            (hashlib.sha256(name.encode()).hexdigest(), name, device_name or name,
             scope, owner_name, "", repo_key, org_id))
        cid = c.lastrowid
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
            "scope, owner_id, org_id, status) VALUES (?,?,?,1,1,'user','',?,'online')",
            (cid, engine, engine, org_id))
        db.commit()
        return cid


def create_local(engine, owner_name, org_id):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
            "scope, owner_id, org_id, status) VALUES (0,?,?,1,1,'user',?,?,'online')",
            (engine, engine, owner_name, org_id))
        db.commit()
