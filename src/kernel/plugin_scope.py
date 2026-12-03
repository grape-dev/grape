"""Plugin installation scope/visibility predicate (Issue #5509).

The three-tier install registry (``grape_t_plugin_registry``) is read from both
the mgmt registry and the runtime capability reader.  The SQL predicate that
decides which rows a context may see lives here so the two call sites cannot
drift apart (QA judgement: ``_visibility_sql`` used to be duplicated verbatim).

Visibility rule:
    org rows are visible to everyone; repo rows only inside their repo;
    user rows only to their owner.  Legacy rows without a scope are treated as
    org (the pre-migration semantics were "installed globally").  A missing
    context dimension makes that tier invisible (fail-closed, never leak a
    personal plugin to another user).
"""

INSTALL_SCOPES = ("org", "repo", "user")
MARKET_SCOPE_BY_INSTALL = {"org": "official", "repo": "repo", "user": "user"}
INSTALL_SCOPE_BY_MARKET = {"official": "org", "repo": "repo", "user": "user"}


def visibility_sql(repo_key: str = "", user_id: str = "") -> tuple[str, list]:
    """Return ``(sql_predicate, params)`` for rows visible to the context."""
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
    """Normalize an install row's ``(scope, owner_id)`` pair.

    Empty scope defaults to ``org`` (legacy callers); org rows always have an
    empty owner so the unique key stays ``(name, 'org', '')``.
    """
    scope = str(scope or "org").strip() or "org"
    owner = str(owner_id or "").strip()
    if scope == "org":
        owner = ""
    return scope, owner