def test_add_managed_repo_preserves_host_and_secret_when_extra_column_unknown():
    from src.domains.mgmt.user import db as udb
    rk = "github:gh-extra-probe/repo"
    try:
        udb.add_managed_repo(rk, "gh-extra-probe", "repo",
                             host_user_id="77", webhook_secret="secret-probe",
                             unknown_extra_col="x")
        with udb.db_lock:
            c = udb._mg_db.cursor()
            row = c.execute(
                "SELECT host_user_id, webhook_secret FROM managed_repos WHERE repo_key=?",
                (rk,)).fetchone()
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            udb._mg_db.commit()
        assert row and str(row[0]) == "77"
        assert row[1]
    finally:
        with udb.db_lock:
            c = udb._mg_db.cursor()
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            udb._mg_db.commit()
