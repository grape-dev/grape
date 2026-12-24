
INSTALL_SCOPES = ("org", "repo", "user")
MARKET_SCOPE_BY_INSTALL = {"org": "official", "repo": "repo", "user": "user"}
INSTALL_SCOPE_BY_MARKET = {"official": "org", "repo": "repo", "user": "user"}


def visibility_sql(repo_key: str = "", user_id: str = "") -> tuple[str, list]:
    clauses = ["scope='org'", "scope IS NULL", "TRIM(scope)=''"]
    params: list = []
    if repo_key:
        clauses.append("(scope='repo' AND owner_id=?)")
        params.append(str(repo_key))
    if user_id:
        clauses.append("(scope='user' AND owner_id=?)")
        params.append(str(user_id))
    return "(" + " OR ".join(clauses) + ")", params


def normalize_scope_owner(scope: str, owner_id) -> tuple[str, str]:
    scope = str(scope or "org").strip() or "org"
    owner = str(owner_id or "").strip()
    if scope == "org":
        owner = ""
    return scope, owner
