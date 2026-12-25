
INSERT_IGNORE_GRAPE_T_REPO_CREDENTIALS = (
    "INSERT OR IGNORE INTO grape_t_repo_credentials (id, repo_key, cred_type, value) "
    "VALUES (?, ?, ?, ?)"
)


def api_latency_prune(time_expr: str) -> str:
    return f"DELETE FROM api_latency_log WHERE created_at < {time_expr}"
