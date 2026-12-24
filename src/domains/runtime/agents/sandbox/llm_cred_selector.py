from src.kernel.crypto import decrypt


def _row_tuple(row) -> tuple | None:
    if not row:
        return None
    return (row[0] or "", decrypt(row[1]) if row[1] else "", row[2] or "", row[3] or "")


def _cursor_llm_row(cursor, kind: str, owner, engine_type: str, any_user: bool = False):
    from src.domains.mgmt import public as _mg_llm
    if kind == "repo":
        row = _mg_llm.repo_llm_credential_row(owner, engine_type)
    else:
        row = _mg_llm.user_llm_credential_row(owner, engine_type, any_user=any_user)
    return _row_tuple(row) if row else None


def _system_row(engine_type: str) -> tuple | None:
    from src.domains.mgmt import public as _mg_sys
    if engine_type:
        row = _mg_sys.system_llm_credential_row(engine_type)
        if row:
            return _row_tuple(row)
    row = _mg_sys.system_llm_credential_row("common")
    return _row_tuple(row) if row else None


def system_credential_exists(engine_type: str = "") -> bool:
    from src.domains.mgmt import public as _mg_sys
    et = str(engine_type or "").strip()
    if et and _mg_sys.system_llm_credential_row(et):
        return True
    return bool(_mg_sys.system_llm_credential_row("common"))


def user_credential_exists(user_id, engine_type: str = "common",
                           any_user: bool = False) -> bool:
    from src.domains.mgmt import public as _mg_user
    return bool(_mg_user.user_llm_credential_row(
        user_id or 0, str(engine_type or "common"), any_user=any_user))


def repo_credential_exists(repo_key: str, engine_type: str = "common") -> bool:
    if not repo_key:
        return False
    from src.domains.mgmt import public as _mg_repo
    return bool(_mg_repo.repo_llm_credential_row(
        str(repo_key), str(engine_type or "common")))


def select_llm_cred_ex(cursor, user_id: int, engine_type: str = "",
                       mode: str = "user", repo_key: str = "") -> tuple:
    if mode == "global":
        row = _system_row(engine_type)
        return (row, "system") if row else (None, "")

    if mode == "repo":
        if repo_key:
            if engine_type:
                row = _cursor_llm_row(cursor, "repo", repo_key, engine_type)
                if row:
                    return row, "repo"
            row = _cursor_llm_row(cursor, "repo", repo_key, "common")
            if row:
                return row, "repo"
        return None, ""

    if engine_type:
        row = _cursor_llm_row(cursor, "user", user_id, engine_type)
        if row:
            return row, "user"
    row = _cursor_llm_row(cursor, "user", user_id, "common")
    if row:
        return row, "user"

    row = _system_row(engine_type)
    if row:
        return row, "system"
    if engine_type:
        row = _cursor_llm_row(cursor, "user", 0, engine_type, any_user=True)
        if row:
            return row, "user"
    row = _cursor_llm_row(cursor, "user", 0, "common", any_user=True)
    return (row, "user") if row else (None, "")


def select_llm_cred(cursor, user_id: int, engine_type: str = "",
                    mode: str = "user", repo_key: str = "") -> tuple | None:
    row, _source = select_llm_cred_ex(cursor, user_id, engine_type, mode=mode, repo_key=repo_key)
    return row
