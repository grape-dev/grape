from __future__ import annotations

from src.kernel.config import log



def bind(user_id: str, open_id: str, feishu_name: str = "", *, app_id: str) -> bool:
    if not user_id:
        return False
    from src.kernel.session_manager import bind_feishu_identity
    return bind_feishu_identity(user_id, open_id, feishu_name=feishu_name, app_id=app_id)


def write_back(user_id: str, open_id: str, feishu_name: str, *, app_id: str) -> None:
    if not (user_id and str(user_id or "") not in ("", "0")):
        return
    # P3-5c：unified_user_mapping 是 mgmt 基表；runtime/IM 进程写入走 mgmt lib + 幂等意图
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_wb
    _mg_wb = _mgmt_lib_wb(foreign_only=True)
    if _mg_wb is not None:
        try:
            import hashlib as _hl_wb
            from src.kernel import cross_write as _xw_wb

            def _apply_wb() -> None:
                _mg_wb.upsert_user_mapping_feishu(str(user_id), open_id, feishu_name, app_id)

            _oid_wb = _hl_wb.sha1((open_id or "").encode("utf-8")).hexdigest()[:12]
            _res_wb = _xw_wb.submit(
                "mgmt", "user_mapping_feishu_upsert",
                _xw_wb.unique_key(f"um-feishu:{user_id}:{app_id}:{_oid_wb}"),
                {"user_id": str(user_id), "open_id": open_id,
                 "feishu_name": feishu_name, "app_id": app_id}, _apply_wb)
            if _res_wb.get("status") == "failed":
                log.warning(f"channel_directory.write_back queued for retry: {_res_wb.get('error')}")
            return
        except Exception as _e_wb:
            log.warning(f"channel_directory.write_back lib path failed, fallback to mgmt public: {_e_wb}")
    from src.domains.mgmt import public as _mgmt_public_wb
    _mgmt_public_wb.write_back_feishu_identity(str(user_id), open_id, feishu_name, app_id)


def resolve_open_id_by_login(gitcode_user: str, app_id: str = "") -> "str | None":
    from src.kernel.session_manager import get_feishu_open_id
    return get_feishu_open_id(gitcode_user, app_id=app_id)


def resolve_open_id_by_user(user_id: str) -> str:
    if not user_id:
        return ""
    from src.domains.mgmt import public as _mgmt_public_oid
    return _mgmt_public_oid.feishu_open_id_by_user(user_id)


def resolve_open_id_for_login(gitcode_user: str, repo_key: str = "") -> str:
    if not gitcode_user:
        return ""
    # S54 身份优先
    try:
        from src.kernel.repo_key import parse_repo_key
        from src.domains.mgmt.public import resolve_user_id_by_platform_login
        _prov, _, _ = parse_repo_key(repo_key or "")
        _uid = resolve_user_id_by_platform_login(_prov, gitcode_user)
        if _uid:
            _oid = resolve_open_id_by_user(_uid)
            if _oid:
                return _oid
    except Exception as _e:
        log.warning(f"channel_directory.resolve_open_id_for_login: identity-first failed "
                    f"(user={gitcode_user!r}, repo={repo_key!r}): {_e}")
    # FR-CQ-1: um 名字域兜底（列名由 owner 域白名单挑，本模块不拼 SQL）
    from src.kernel.repo_key import um_column_for_repo
    _col = um_column_for_repo(repo_key)
    if not _col:
        return ""
    from src.domains.mgmt import public as _mgmt_public_col
    return _mgmt_public_col.feishu_open_id_by_platform_column(_col, gitcode_user)


def reverse_lookup_by_open_id(open_id: str) -> dict:
    out = {"user_id": None, "gitcode_user": None, "feishu_name": "", "gitcode_nickname": ""}
    if not open_id:
        return out
    from src.domains.mgmt import public as _mgmt_public_rev
    row = _mgmt_public_rev.user_mapping_row_by_open_id(open_id)
    if row:
        out["user_id"] = row[0]
        out["gitcode_user"] = row[1]
        out["feishu_name"] = row[2] or ""
        out["gitcode_nickname"] = row[3] or ""
    return out


def clear_for_app(old_app_id: str) -> None:
    if not old_app_id:
        return
    # P3-5c：跨域写走 mgmt lib；app 作用域必须保留（WHERE app_id=?）
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_ca
    _mg_ca = _mgmt_lib_ca(foreign_only=True)
    if _mg_ca is not None:
        try:
            from src.kernel import cross_write as _xw_ca
            _res_ca = _xw_ca.submit(
                "mgmt", "user_mapping_feishu_clear",
                _xw_ca.unique_key(f"um-clear-app:{old_app_id}"),
                {"app_id": old_app_id},
                lambda: _mg_ca.clear_user_mapping_feishu(app_id=old_app_id))
            if _res_ca.get("status") == "failed":
                log.warning(f"channel_directory.clear_for_app queued for retry: {_res_ca.get('error')}")
            return
        except Exception as _e_ca:
            log.warning(f"channel_directory.clear_for_app lib path failed, fallback: {_e_ca}")
    from src.domains.mgmt import public as _mgmt_public_ca
    _mgmt_public_ca.clear_feishu_by_app(old_app_id)


def clear_for_user(user_id: str) -> None:
    if not user_id:
        return
    # P3-5c：跨域写走 mgmt lib；user 作用域必须保留（WHERE user_id=?）
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_cu
    _mg_cu = _mgmt_lib_cu(foreign_only=True)
    if _mg_cu is not None:
        try:
            from src.kernel import cross_write as _xw_cu
            _res_cu = _xw_cu.submit(
                "mgmt", "user_mapping_feishu_clear",
                _xw_cu.unique_key(f"um-clear-user:{user_id}"),
                {"user_id": str(user_id)},
                lambda: _mg_cu.clear_user_mapping_feishu(user_id=str(user_id)))
            if _res_cu.get("status") == "failed":
                log.warning(f"channel_directory.clear_for_user queued for retry: {_res_cu.get('error')}")
            return
        except Exception as _e_cu:
            log.warning(f"channel_directory.clear_for_user lib path failed, fallback: {_e_cu}")
    from src.domains.mgmt import public as _mgmt_public_cu
    _mgmt_public_cu.clear_feishu_by_user(str(user_id))



def set_gitcode_nickname(user_id: str, nickname: str) -> None:
    if not user_id:
        return
    # P3-5c：跨域写走 mgmt lib
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_nk
    _mg_nk = _mgmt_lib_nk(foreign_only=True)
    if _mg_nk is not None:
        try:
            import hashlib as _hl_nk
            from src.kernel import cross_write as _xw_nk

            def _apply_nk() -> None:
                _mg_nk.set_user_mapping_nickname(str(user_id), nickname or "")

            _sig_nk = _hl_nk.sha1((nickname or "").encode("utf-8")).hexdigest()[:12]
            _res_nk = _xw_nk.submit(
                "mgmt", "user_mapping_nickname_set",
                _xw_nk.unique_key(f"um-nick:{user_id}:{_sig_nk}"),
                {"user_id": str(user_id), "nickname": nickname or ""}, _apply_nk)
            if _res_nk.get("status") == "failed":
                log.warning(f"channel_directory.set_gitcode_nickname queued for retry: "
                            f"{_res_nk.get('error')}")
            return
        except Exception as _e_nk:
            log.warning(f"channel_directory.set_gitcode_nickname lib path failed, fallback: {_e_nk}")
    from src.domains.mgmt import public as _mgmt_public_nk
    _mgmt_public_nk.set_gitcode_nickname_any(str(user_id), nickname or "")
