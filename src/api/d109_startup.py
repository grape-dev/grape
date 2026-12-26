from __future__ import annotations

import os

GIT_PROXY_BASE_ENV = "GRAPE_GIT_PROXY_BASE"
GIT_PROXY_FAIL_FAST_ENV = "GRAPE_GIT_PROXY_FAIL_FAST"
GIT_PROXY_NOT_CONFIGURED = "GIT_PROXY_NOT_CONFIGURED"


def git_proxy_configured() -> bool:
    return bool(str(os.environ.get(GIT_PROXY_BASE_ENV) or "").strip())


def startup_git_proxy_config_check(log) -> bool:
    if git_proxy_configured():
        log.info("startup config check: %s configured", GIT_PROXY_BASE_ENV)
        return True
    log.error(
        "startup config missing: %s not set; git-credential one_shot/tko takeover "
        "will return 503 %s",
        GIT_PROXY_BASE_ENV, GIT_PROXY_NOT_CONFIGURED,
        extra={
            "event": "startup_config_missing",
            "env_var": GIT_PROXY_BASE_ENV,
            "error_code": GIT_PROXY_NOT_CONFIGURED,
        },
    )
    fail_fast = str(os.environ.get(GIT_PROXY_FAIL_FAST_ENV) or "").strip().lower()
    if fail_fast in ("1", "true", "yes", "on"):
        raise SystemExit(
            f"{GIT_PROXY_BASE_ENV} is required ({GIT_PROXY_FAIL_FAST_ENV} enabled)")
    return False


def reconcile_missing_columns(conn, log, only_tables: "set[str] | None" = None) -> "list[str]":
    from sqlalchemy.schema import CreateColumn

    from src.kernel.persistence.models_platform_object import (
        ChannelRepoLinkModel,
        OAuthChannelModel,
        RepoPlatformModel,
        UserRepoPlatformLinkModel,
    )

    models = [OAuthChannelModel, RepoPlatformModel, ChannelRepoLinkModel,
              UserRepoPlatformLinkModel]
    is_mysql = getattr(getattr(conn, "dialect", None), "name", "") in ("mysql", "mariadb")
    added: list[str] = []
    for model in models:
        tbl = model.__tablename__
        if only_tables and tbl not in only_tables:
            continue
        try:
            if is_mysql:
                have = {r[0] for r in conn.exec_driver_sql(
                    "SELECT column_name FROM information_schema.columns"
                    f" WHERE table_schema = DATABASE() AND table_name = '{tbl}'")}
            else:
                have = {r[1] for r in conn.exec_driver_sql(f"PRAGMA table_info({tbl})")}
        except Exception as e:
            log.warning("P2-2 schema probe failed %s: %s", tbl, e)
            continue
        if not have:
            continue
        for col in model.__table__.columns:
            if col.name in have:
                continue
            try:
                col_ddl = str(CreateColumn(col).compile(dialect=conn.dialect))
                conn.exec_driver_sql(f"ALTER TABLE {tbl} ADD COLUMN {col_ddl}")
                added.append(f"{tbl}.{col.name}")
                log.info("P2-2 补齐半建表缺列: %s.%s", tbl, col.name)
            except Exception as e:
                log.warning("P2-2 add column failed %s.%s: %s", tbl, col.name, e)
    return added


def _ensure_platform_tables(log) -> None:
    try:
        from src.kernel.persistence.engine import get_engine

        eng = get_engine()
        if eng.dialect.name == "sqlite":
            return

        from src.api.platform_object_ddl import iter_statements
        from src.kernel.mysql_compat import translate_sql

        ok = 0
        skipped = 0
        with eng.begin() as conn:
            for stmt in iter_statements():
                try:
                    conn.exec_driver_sql(translate_sql(stmt))
                    ok += 1
                except Exception as e:
                    msg = str(e).lower()
                    if "already exists" in msg or "duplicate" in msg:
                        skipped += 1
                        continue
                    log.warning("D109 DDL statement failed (non-fatal): %s | %s",
                                stmt.split("\n")[0][:90], e)
        log.info("D109 platform-object tables ensured (dialect=%s, applied=%d, skipped=%d)",
                 eng.dialect.name, ok, skipped)
        try:
            tbls = {"grape_t_oauth_channels", "grape_t_repo_platforms", "grape_t_channel_repo_link",
                    "grape_t_user_repo_platform_link"}
            with eng.begin() as _c2:
                fixed = reconcile_missing_columns(_c2, log, only_tables=tbls)
            if fixed:
                log.warning("D109 半建表已补齐缺列: %s", ", ".join(fixed))
        except Exception as _rc:
            log.warning("D109 半建表补列失败 (non-fatal): %s", _rc)
    except Exception as e:
        log.warning("D109 platform-object table ensure failed (non-fatal): %s", e)


def d109_platform_object_startup(log) -> None:
    startup_git_proxy_config_check(log)
    from sqlalchemy.orm import Session
    from src.kernel.persistence.engine import get_engine
    from src.domains.platform import importer, migration

    _ensure_platform_tables(log)

    with Session(get_engine()) as s:
        report = importer.run_startup_import(s, owner=f"startup-{__import__('os').getpid()}")
    log.info("D109 platform-object import: %s", report.summary())

    st = importer._read_state()
    if not st.get("credentials_migrated"):
        with Session(get_engine()) as s:
            out = migration.run_all(s)
            s.commit()
        log.info("D109 credential migration: %s | reconcile ok=%s",
                 out.get("stats"), out.get("reconcile", {}).get("ok"))
        st["credentials_migrated"] = True
        importer._write_state(st)

    try:
        from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache
        from src.domains.mgmt.auth.providers import invalidate_provider_cache

        invalidate_platform_card_cache()
        invalidate_provider_cache()
        log.info("D109: caches invalidated after import/migration")
    except Exception as _inv_err:
        log.warning(f"D109 cache invalidate failed (non-fatal): {_inv_err}")