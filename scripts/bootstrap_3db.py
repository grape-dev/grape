#!/usr/bin/env python3
import argparse
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
LEDGER = "grape_t_schema_migrations"
REQUIRED_LEDGER_COLUMNS = {"version", "name", "kind", "applied_at"}


def load_env_file(path: str) -> dict:
    env = {}
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip("'\"")
    return env


def _skip_db_init() -> bool:
    return (os.environ.get("GRAPE_SKIP_DB_INIT") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _process_role() -> str:
    return (os.environ.get("GRAPE_PROCESS_ROLE")
            or os.environ.get("GRAPE_SERVICE_NAME") or "").strip().lower()


def _startup_blocked() -> bool:
    return _skip_db_init() or _process_role() == "worker"


def _parse_dsn(dsn: str) -> dict:
    sys.path.insert(0, str(REPO))
    from src.kernel.db_registry import parse_dsn
    return parse_dsn(dsn)


def _mask_secrets(text: str, conn_kwargs: dict) -> str:
    import re
    out = text
    _pw = str(conn_kwargs.get("password") or "")
    if _pw:
        out = out.replace(_pw, "***")
    return re.sub(r"((?:mysql|mysql\+pymysql)://[^:/\s]+:)[^@/\s]+(@)", r"\1***\2", out)


def _db_state(conn_kwargs: dict) -> dict:
    import pymysql
    state = {"database": conn_kwargs["database"], "tables": 0, "ledger": None,
             "ledger_rows": 0, "incompatible": False}
    conn = pymysql.connect(**conn_kwargs)
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=%s",
                    (conn_kwargs["database"],))
        state["tables"] = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=%s "
                    "AND table_name=%s", (conn_kwargs["database"], LEDGER))
        if cur.fetchone()[0]:
            cur.execute("SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema=%s AND table_name=%s",
                        (conn_kwargs["database"], LEDGER))
            cols = {r[0].lower() for r in cur.fetchall()}
            state["ledger"] = sorted(cols)
            state["incompatible"] = not REQUIRED_LEDGER_COLUMNS.issubset(cols)
            if not state["incompatible"]:
                cur.execute(f"SELECT COUNT(*) FROM `{conn_kwargs['database']}`.`{LEDGER}`")
                state["ledger_rows"] = cur.fetchone()[0]
    finally:
        conn.close()
    return state


def bootstrap_one(env: dict, dsn_key: str, dry_run: bool) -> int:
    dsn = env.get(dsn_key, "").strip()
    if not dsn:
        print(f"[bootstrap] SKIP {dsn_key}: 未配置（env 文件里缺这条 DSN）", file=sys.stderr)
        return 1
    conn_kwargs = _parse_dsn(dsn)
    state = _db_state(conn_kwargs)
    print(f"[bootstrap] {dsn_key} -> {conn_kwargs['database']} "
          f"tables={state['tables']} ledger={state['ledger']} rows={state['ledger_rows']}")
    if state["incompatible"]:
        print(f"[bootstrap] FAIL {conn_kwargs['database']}: `{LEDGER}` 是被旧 schema-split 工具"
              f"改过的形状（{state['ledger']}），与应用的 (version,name,...) 不兼容；"
              "请换一个新的空库，或先把该表改名后重跑（改名会让所有迁移重跑，需人工确认）。",
              file=sys.stderr)
        return 2
    if dry_run:
        print(f"[bootstrap] (dry-run) 将用单库模式 + GRAPE_DDL_OWNER_GUARD=0 建 "
              f"{conn_kwargs['database']}")
        return 0

    child = {
        "DEVOPS_DB_BACKEND": "mysql",
        "DEVOPS_DB_HOST": str(conn_kwargs["host"]),
        "DEVOPS_DB_PORT": str(conn_kwargs["port"]),
        "DEVOPS_DB_USER": conn_kwargs["user"],
        "DEVOPS_DB_PASSWORD": conn_kwargs["password"],
        "DEVOPS_DB_NAME": conn_kwargs["database"],
        "GRAPE_DDL_OWNER_GUARD": "0",
        "PYTHONPATH": str(REPO),
    }
    for k in ("GRAPE_DSN_MGMT", "GRAPE_DSN_RUNTIME", "GRAPE_DSN_INSIGHT",
              "GRAPE_MIGRATION_OWNER", "GRAPE_DOMAIN_LIB"):
        child.pop(k, None)
    run_env = {k: v for k, v in os.environ.items()
               if k not in ("GRAPE_DSN_MGMT", "GRAPE_DSN_RUNTIME", "GRAPE_DSN_INSIGHT",
                            "GRAPE_MIGRATION_OWNER", "GRAPE_DOMAIN_LIB")}
    run_env.update(child)
    py = str(REPO / ".venv" / "bin" / "python")
    if not Path(py).exists():
        py = sys.executable
    code = ("import sys; sys.path.insert(0, %r); "
            "from src.api.db_setup import init_database; init_database(); "
            "print('BOOTSTRAP_OK')" % str(REPO))
    print(f"[bootstrap] init_database() on {conn_kwargs['database']} …", flush=True)
    r = subprocess.run([py, "-c", code], cwd=str(REPO), env=run_env,
                       capture_output=True, text=True)
    Path("/tmp").mkdir(exist_ok=True)
    log = Path(f"/tmp/grape-bootstrap-{conn_kwargs['database']}.log")
    log.write_text(_mask_secrets(r.stdout + r.stderr, conn_kwargs), encoding="utf-8")
    try:
        os.chmod(log, 0o600)
    except OSError:
        pass
    if r.returncode != 0 or "BOOTSTRAP_OK" not in r.stdout:
        tail = "\n".join((r.stdout + r.stderr).splitlines()[-12:])
        print(f"[bootstrap] FAIL {conn_kwargs['database']} (rc={r.returncode})，日志 {log}:\n{tail}",
              file=sys.stderr)
        return 3
    after = _db_state(conn_kwargs)
    print(f"[bootstrap] OK {conn_kwargs['database']} tables={after['tables']} "
          f"ledger_rows={after['ledger_rows']}（日志 {log}）")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="三库模式冷启动 bootstrap")
    ap.add_argument("--env-file", default=os.path.expanduser("~/.grape-3db.env"),
                    help="含 GRAPE_DSN_MGMT/RUNTIME/INSIGHT 的 env 文件（建议 600）")
    ap.add_argument("--check", action="store_true", help="只检查三个库状态，不建表")
    ap.add_argument("--dry-run", action="store_true", help="打印将做的事，不落库")
    ap.add_argument("--mirror-accounts", action="store_true",
                    help="把 mgmt 库 grape_accounts 镜像进 target 库（幂等，可 --revert 撤销）")
    ap.add_argument("--revert-accounts", action="store_true",
                    help="按账本撤销账号镜像（恢复原值/删除插入行；可配合 --dry-run）")
    args = ap.parse_args(argv)

    env = load_env_file(args.env_file)
    if args.mirror_accounts or args.revert_accounts:
        return _run_account_mirror(env, revert=args.revert_accounts, dry_run=args.dry_run)
    if _startup_blocked():
        print("[bootstrap] SKIP: GRAPE_SKIP_DB_INIT or worker role guard")
        return 0
    rc = 0
    for key in ("GRAPE_DSN_MGMT", "GRAPE_DSN_RUNTIME", "GRAPE_DSN_INSIGHT"):
        r = bootstrap_one(env, key, args.check or args.dry_run) if args.check or args.dry_run \
            else bootstrap_one(env, key, False)
        rc = max(rc, r)
    if rc == 0:
        print("[bootstrap] 三个库就绪：按 GRAPE_DOMAIN_LIB=1 + 每进程 GRAPE_MIGRATION_OWNER "
              "起四进程即可（mgmt=mgmt / event=runtime / insight=insight / worker 留空）")
    return rc



def _target_public(domain: str):
    if domain == "runtime":
        from src.domains.runtime import public as _public
        return _public
    from src.domains.insight import public as _public
    return _public


def _mirror_health(env: dict) -> int:
    from src.kernel.config import log
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile

    with feature_span("account_mirror.health", {"entry": "bootstrap"}), \
            feature_profile({"feature": "account_mirror", "operation": "status",
                             "entry": "bootstrap"}):
        rc = _mirror_health_impl(env)
        log.info(f"account_mirror health entry=bootstrap rc={rc}")
        if rc != 0:
            log.warning(f"account_mirror health degraded entry=bootstrap rc={rc}")
        return rc


def _mirror_health_impl(env: dict) -> int:
    import pymysql
    from src.domains.mgmt.public import read_grape_accounts_mirror_source

    if _startup_blocked():
        print("[mirror] SKIP: GRAPE_SKIP_DB_INIT or worker role guard")
        return 0
    src_dsn = (env.get("GRAPE_DSN_MGMT") or "").strip()
    targets = [(k, (env.get(k) or "").strip())
               for k in ("GRAPE_DSN_RUNTIME", "GRAPE_DSN_INSIGHT")]
    targets = [(k, v) for k, v in targets if v]
    if not src_dsn or not targets:
        print("[mirror] SKIP: missing GRAPE_DSN_MGMT or target DSN", file=sys.stderr)
        return 1
    rc = 0
    src_conn = pymysql.connect(**_parse_dsn(src_dsn))
    try:
        snapshot = read_grape_accounts_mirror_source(src_conn.cursor)
        for key, dsn in targets:
            domain = "runtime" if "RUNTIME" in key else "insight"
            tgt_conn = pymysql.connect(**_parse_dsn(dsn))
            try:
                st = _target_public(domain).grape_accounts_mirror_status(
                    snapshot["ids"], tgt_conn)
            finally:
                tgt_conn.close()
            print(f"[mirror] {key} -> {st}")
            if st.get("status") != "ok":
                rc = 1
    finally:
        src_conn.close()
    return rc


def _run_account_mirror(env: dict, *, revert: bool, dry_run: bool) -> int:
    from src.kernel.config import log
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile

    operation = "revert" if revert else "apply"
    with feature_span(
        "account_mirror.script",
        {"operation": operation, "dry_run": bool(dry_run), "entry": "bootstrap"},
    ), feature_profile(
        {"feature": "account_mirror", "operation": operation, "entry": "bootstrap"}
    ):
        rc = _run_account_mirror_impl(env, revert=revert, dry_run=dry_run)
        log.info(
            f"account_mirror script operation={operation} entry=bootstrap "
            f"dry_run={bool(dry_run)} rc={rc}"
        )
        if rc != 0:
            log.warning(
                f"account_mirror script non_ok operation={operation} "
                f"entry=bootstrap rc={rc}"
            )
        return rc


def _run_account_mirror_impl(env: dict, *, revert: bool, dry_run: bool) -> int:
    import pymysql
    from src.domains.mgmt.public import (
        prepare_grape_accounts_mirror_rows,
        read_grape_accounts_mirror_source,
    )

    if _startup_blocked():
        print("[mirror] SKIP: GRAPE_SKIP_DB_INIT or worker role guard")
        return 0
    src_dsn = (env.get("GRAPE_DSN_MGMT") or "").strip()
    if not src_dsn:
        print("[mirror] SKIP: missing GRAPE_DSN_MGMT", file=sys.stderr)
        return 1
    targets = [(k, env.get(k, "").strip()) for k in ("GRAPE_DSN_RUNTIME", "GRAPE_DSN_INSIGHT")]
    targets = [(k, v) for k, v in targets if v]
    if not targets:
        print("[mirror] SKIP: missing GRAPE_DSN_RUNTIME / GRAPE_DSN_INSIGHT", file=sys.stderr)
        return 1
    src_conn = pymysql.connect(**_parse_dsn(src_dsn))
    rc = 0
    try:
        snapshot = None
        for key, dsn in targets:
            domain = "runtime" if "RUNTIME" in key else "insight"
            tgt_conn = pymysql.connect(**_parse_dsn(dsn))
            try:
                pub = _target_public(domain)
                if revert:
                    out = pub.revert_grape_accounts_mirror(tgt_conn, dry_run=dry_run)
                else:
                    if snapshot is None:
                        snapshot = read_grape_accounts_mirror_source(src_conn.cursor)
                    prepared = prepare_grape_accounts_mirror_rows(
                        snapshot["columns"], snapshot["rows"],
                        domain=domain, protect=not dry_run)
                    out = pub.apply_mirrored_grape_accounts(
                        prepared["rows"], tgt_conn, dry_run=dry_run,
                        read_count=len(snapshot["rows"]),
                        pre_skipped=prepared["skipped"],
                        pre_errors=prepared.get("errors"),
                    )
                    if prepared.get("status") not in ("ok", "dry_run") \
                            and out.get("status") == "ok":
                        out["status"] = prepared["status"]
                print(f"[mirror] {key} -> {out}")
                if out.get("status") not in ("ok", "dry_run"):
                    rc = 2
            finally:
                tgt_conn.close()
    finally:
        src_conn.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())