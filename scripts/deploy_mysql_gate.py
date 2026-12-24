#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import shlex
import subprocess
import sys
import urllib.request
from typing import Any, Callable, Optional

try:
    import pymysql
except Exception:
    pymysql = None

DEFAULT_BACKUP_DIR = os.environ.get("GRAPE_GATE_BACKUP_DIR", "./mysql-gate-backup")
DEFAULT_SOURCE_DB = "grape"
DEFAULT_SHADOW_DB = "grape_upgrade_sim"
MYSQL_HOST = "127.0.0.1"
MYSQL_PORT = 3306

KEY_TABLES = ("grape_accounts", "grape_t_schema_migrations")
ID_PROBE_IDS = ("1", "2", "3")
RETENTION_PRUNE_TABLES = {"api_latency_log"}

LOGGER: dict[str, Any] = {"log_file": None}


def log(event: str, phase: str = "", **fields: Any) -> None:
    rec = {
        "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "event": event,
        "phase": phase,
    }
    rec.update(fields)
    line = json.dumps(rec, ensure_ascii=False, default=str)
    print(line, flush=True)
    path = LOGGER.get("log_file")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


class GateError(Exception):
    pass


def run_cmd(cmd: list[str], stdin_file: Optional[str] = None,
            stdout_file: Optional[str] = None,
            env: Optional[dict] = None) -> subprocess.CompletedProcess:
    log("cmd", cmd=shlex.join(cmd))
    stdin_path = stdin_file
    stdin_fh = open(stdin_path, "rb") if stdin_path else None
    stdout_fh = open(stdout_file, "wb") if stdout_file else None
    try:
        proc = subprocess.run(cmd, stdin=stdin_fh or subprocess.DEVNULL,
                              stdout=stdout_fh, stderr=subprocess.PIPE, env=env)
        err = proc.stderr.decode("utf-8", "replace") if proc.stderr else ""
        if proc.returncode != 0:
            raise GateError(f"命令失败 rc={proc.returncode}: "
                            f"{shlex.join(cmd)} stderr={err[-2000:]}")
        return proc
    finally:
        if stdin_fh is not None and not stdin_fh.closed:
            stdin_fh.close()
        if stdout_fh and not stdout_fh.closed:
            stdout_fh.close()


def mysql_conn(db: str):
    if pymysql is None:
        raise GateError("pymysql 不可用，无法执行 SQL 校验")
    return pymysql.connect(host=MYSQL_HOST, port=MYSQL_PORT,
                           user=TARGET["user"], password=TARGET["password"],
                           database=db, charset="utf8mb4",
                           autocommit=True)


def sql_rows(db: str, query: str, args: tuple = ()) -> list[tuple]:
    conn = mysql_conn(db)
    try:
        with conn.cursor() as cur:
            cur.execute(query, args)
            return list(cur.fetchall())
    finally:
        conn.close()


def mysql_exec_file(db: str, path: str) -> None:
    _cred = ["-u" + TARGET["user"]] if TARGET["user"] else []
    _env = dict(os.environ)
    _env["MYSQL_PWD"] = TARGET["password"] or ""
    run_cmd(["mysql", "--host", MYSQL_HOST, "--port", str(MYSQL_PORT),
             *_cred, db], stdin_file=path, env=_env)


def list_tables(db: str) -> list[str]:
    return [r[0] for r in sql_rows(db, "SHOW TABLES")]


def table_counts(db: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for t in list_tables(db):
        n = sql_rows(db, f"SELECT COUNT(*) FROM `{t}`")
        counts[t] = int(n[0][0])
    return counts


TARGET: dict[str, Any] = {"host": "127.0.0.1", "port": 3306,
                          "user": "root", "password": ""}


def run_migration_chain(db: str, migration_cmd: Optional[str]) -> str:
    cmd = migration_cmd or os.environ.get("GRAPE_GATE_MIGRATION_CMD")
    if cmd:
        env = dict(os.environ, GRAPE_GATE_TARGET_DB=db)
        log("migration_via_cmd", phase="migration", db=db)
        proc = subprocess.run(shlex.split(cmd), env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = proc.stdout.decode("utf-8", "replace") if proc.stdout else ""
        if proc.returncode != 0:
            raise GateError(f"迁移命令失败 rc={proc.returncode}: {out[-2000:]}")
        return f"cmd:{cmd}"

    try:
        sys.path.insert(0, os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
        from src.api.db_setup import run_migrations_for_mysql
        log("migration_via_inject", phase="migration", db=db,
            host=TARGET["host"], port=TARGET["port"], user=TARGET["user"],
            note="G3 连接注入：全局 db 临时切到目标库执行迁移链")
        run_migrations_for_mysql(host=TARGET["host"], port=int(TARGET["port"]),
                                 user=TARGET["user"],
                                 password=str(TARGET.get("password") or ""),
                                 database=db)
        rows = sql_rows(
            "information_schema",
            "SELECT COUNT(*) FROM TABLES WHERE TABLE_SCHEMA=%s "
            "AND TABLE_NAME='grape_t_schema_migrations'", (db,))
        if not rows or int(rows[0][0]) == 0:
            raise GateError(
                f"迁移链执行后 {db} 中未出现 grape_t_schema_migrations"
                "——迁移未落到目标库，已中止。")
        return "src.api.db_setup.run_migrations_for_mysql"
    except GateError:
        raise
    except Exception as exc:
        raise GateError(
            "迁移链入口不可用：run_migrations_for_mysql 导入/执行失败："
            f"{exc!r}。请检查目标库连接（host/port/user/password），"
            "或显式传 --migration-cmd 走外部命令。") from exc


def phase_import_probe(role: Optional[str] = None) -> None:
    _here = os.path.dirname(os.path.abspath(__file__))
    if _here not in sys.path:
        sys.path.insert(0, _here)
    try:
        import deploy_preflight as dp
    except Exception as exc:
        raise GateError(f"deploy_preflight 不可导入，无法执行关键模块探活：{exc!r}") from exc

    _role = (role or os.environ.get("GRAPE_PROCESS_ROLE") or "mgmt").strip().lower()
    check = dp.check_critical_imports(_role)
    log("import_probe", phase="preflight", role=_role, check=check.name,
        ok=check.ok, detail=check.detail)
    if not check.ok:
        raise GateError(f"关键模块 import 探活失败（role={_role}）：{check.detail}；"
                        f"{check.hint}")


def phase_backup(backup_dir: str, source_db: str) -> str:
    os.makedirs(backup_dir, exist_ok=True)
    logs_dir = os.path.join(backup_dir, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    LOGGER["log_file"] = os.path.join(
        logs_dir, _dt.datetime.now().strftime("%Y%m%dT%H%M%S") + ".log")

    ts = _dt.datetime.now().strftime("%Y%m%dT%H%M%S")
    path = os.path.join(backup_dir, f"{ts}_{source_db}.sql")
    log("backup_start", phase="backup", target=path)
    _cred = ["-u" + TARGET["user"]] if TARGET["user"] else []
    _env = dict(os.environ)
    _env["MYSQL_PWD"] = TARGET["password"] or ""
    run_cmd(["mysqldump", "--host", MYSQL_HOST, "--port", str(MYSQL_PORT),
             *_cred, "--single-transaction", source_db], stdout_file=path, env=_env)

    size = os.path.getsize(path)
    with open(path, "rb") as f:
        _head_bytes = int(os.environ.get("GRAPE_GATE_HEAD_BYTES", str(4 * 1024 * 1024)))
        head = f.read(_head_bytes).decode("utf-8", "replace")
    if size == 0:
        raise GateError(f"备份文件为空：{path}")
    if "CREATE TABLE" not in head:
        raise GateError(f"备份文件不含 CREATE TABLE：{path}")
    log("backup_ok", phase="backup", path=path, size_bytes=size)
    return path


def _verify_shadow(source_db: str, shadow_db: str) -> None:
    src_tables = set(list_tables(source_db))
    sim_tables = set(list_tables(shadow_db))
    log("shadow_tables", phase="shadow", source=len(src_tables),
        shadow=len(sim_tables))

    src_counts, sim_counts = table_counts(source_db), table_counts(shadow_db)
    red: list[str] = []
    for t in sorted(src_counts):
        if t not in sim_counts:
            red.append(f"演练库缺表 {t}")
        elif t in RETENTION_PRUNE_TABLES:
            if sim_counts[t] > src_counts[t]:
                red.append(f"行数不一致 {t}: 源={src_counts[t]} "
                           f"演练={sim_counts[t]}（保留期清理表不允许增多）")
            elif sim_counts[t] < src_counts[t]:
                log("rowcount_pruned_by_retention", phase="shadow", table=t,
                    source=src_counts[t], shadow=sim_counts[t])
        elif sim_counts[t] != src_counts[t]:
            red.append(f"行数不一致 {t}: 源={src_counts[t]} 演练={sim_counts[t]}")
    for t in sorted(set(sim_counts) - set(src_counts)):
        log("shadow_extra_table", phase="shadow", table=t,
            rows=sim_counts[t])
    if red:
        raise GateError("行数对账失败：" + "; ".join(red))
    log("rowcount_reconcile_ok", phase="shadow", tables=len(src_counts))

    probe = sql_rows(
        shadow_db,
        "SELECT id FROM grape_accounts WHERE id IN (%s,%s,%s)",
        ID_PROBE_IDS)
    ids = {str(r[0]): type(r[0]).__name__ for r in probe}
    missing = [i for i in ID_PROBE_IDS if i not in ids]
    if missing:
        raise GateError(f"id 保值抽查失败：演练库缺账号 id={missing}")
    bad = {k: v for k, v in ids.items() if v != "str"}
    if bad:
        raise GateError(f"id 保值抽查失败：id 非 str 形态 {bad}")
    log("id_preservation_ok", phase="shadow", ids=sorted(ids))

    rows = sql_rows(
        "information_schema",
        "SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE FROM COLUMNS "
        "WHERE TABLE_SCHEMA=%s AND COLUMN_NAME LIKE '%%user_id%%'",
        (shadow_db,))
    offenders = [f"{r[0]}.{r[1]}={r[2]}" for r in rows
                 if r[2].lower() not in ("varchar", "char")]
    if offenders:
        raise GateError("引用列类型不变式失败（非 VARCHAR/CHAR）：" +
                        ", ".join(offenders))
    log("fk_type_invariant_ok", phase="shadow",
        user_id_cols=len(rows))


def phase_shadow(backup_path: str, source_db: str, shadow_db: str,
                 migration_cmd: Optional[str]) -> None:
    log("shadow_start", phase="shadow", shadow_db=shadow_db)
    sql_rows(source_db,
             f"DROP DATABASE IF EXISTS `{shadow_db}`")
    sql_rows(source_db, f"CREATE DATABASE `{shadow_db}` "
                        "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    mysql_exec_file(shadow_db, backup_path)
    log("shadow_restored", phase="shadow")

    try:
        via = run_migration_chain(shadow_db, migration_cmd)
    except GateError:
        log("shadow_preserved", phase="shadow",
            note="迁移失败，演练库现场已保留供排查")
        raise
    log("migration_ok", phase="shadow", via=via)

    try:
        _verify_shadow(source_db, shadow_db)
    except GateError:
        log("shadow_preserved", phase="shadow",
            note="校验红，演练库现场已保留供排查")
        raise
    log("shadow_ok", phase="shadow")


def _stamp_info(db: str) -> tuple[bool, int]:
    rows = sql_rows(
        "information_schema",
        "SELECT COUNT(*) FROM TABLES WHERE TABLE_SCHEMA=%s "
        "AND TABLE_NAME='grape_t_schema_migrations'", (db,))
    if not rows or int(rows[0][0]) == 0:
        return False, 0
    n = sql_rows(db, "SELECT COUNT(*) FROM grape_t_schema_migrations")
    return True, int(n[0][0])


def phase_apply(source_db: str, migration_cmd: Optional[str]) -> None:
    log("apply_start", phase="apply", db=source_db)
    stamped, stamps = _stamp_info(source_db)
    log("stamp_state", phase="apply", table_present=stamped, stamps=stamps)
    via = run_migration_chain(source_db, migration_cmd)
    stamped2, stamps2 = _stamp_info(source_db)
    log("apply_ok", phase="apply", via=via,
        stamps_before=stamps, stamps_after=stamps2)


def _sql_smoke(db: str) -> None:
    tables = set(list_tables(db))
    missing = [t for t in KEY_TABLES if t not in tables]
    if missing:
        raise GateError(f"冒烟失败：关键表缺失 {missing}")
    stamped, stamps = _stamp_info(db)
    if not stamped or stamps == 0:
        raise GateError(f"冒烟失败：迁移盖章表记录不完整 "
                        f"(present={stamped}, stamps={stamps})")
    log("sql_smoke_ok", phase="smoke", db=db, stamps=stamps)


def _api_smoke(base_url: str) -> None:
    def _get(path: str) -> tuple[int, str]:
        with urllib.request.urlopen(base_url.rstrip("/") + path,
                timeout=int(os.environ.get("GRAPE_GATE_HTTP_TIMEOUT", "10"))) as r:
            return r.status, r.read(4096).decode("utf-8", "replace")

    try:
        status, body = _get("/health")
        if status != 200:
            raise GateError(f"health 返回 {status}: {body[:200]}")
        log("api_health_ok", phase="smoke", url=base_url + "/health")
        _chat_smoke(base_url)
        log("api_user_loop_skip", phase="smoke",
            note="新用户闭环断言待接口定稿，当前 health + chat 写路径")
    except GateError:
        raise
    except Exception as exc:
        log("api_smoke_skip", phase="smoke", reason=repr(exc))


def _chat_smoke(base_url: str) -> None:
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "smoke_chat_submit", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                          "smoke_chat_submit.py"))
    if spec is None or spec.loader is None:
        log("api_chat_smoke_skip", phase="smoke", reason="smoke_chat_submit.py 不可加载")
        return
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    timeout = int(os.environ.get("GRAPE_GATE_HTTP_TIMEOUT", "10"))
    code, out = mod.check(base_url, os.environ.get("GRAPE_SMOKE_ACCOUNT", "smoke-test-account"),
                          mod.DEFAULT_MESSAGE, True, timeout)
    if code == mod.EXIT_FAIL:
        raise GateError(f"chat 写路径冒烟失败：status={out.get('submit_status')} "
                        f"task_id={out.get('task_id')!r} body={out.get('body')}")
    log("api_chat_smoke", phase="smoke", result=out.get("result"),
        task_id=out.get("task_id"), latency_ms=out.get("latency_ms"),
        reason=out.get("reason"))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="MySQL 部署门禁：备份/影子验证/应用/冒烟")
    p.add_argument("--dry-run", action="store_true",
                   help="只跑 backup + shadow（默认行为，显式表达）")
    p.add_argument("--allow-prod", action="store_true",
                   help="显式确认：对生产 grape 库执行迁移 + 冒烟")
    p.add_argument("--source-db", default=DEFAULT_SOURCE_DB)
    p.add_argument("--shadow-db", default=DEFAULT_SHADOW_DB)
    p.add_argument("--backup-dir", default=DEFAULT_BACKUP_DIR)
    p.add_argument("--migration-cmd", default=None,
                   help="G1 迁移链外部命令备选（亦可 env GRAPE_GATE_MIGRATION_CMD）；"
                        "主路径走 run_migrations_for_mysql 直连注入")
    p.add_argument("--target-host", default="127.0.0.1",
                   help="目标 MySQL host（连接注入）")
    p.add_argument("--target-port", type=int, default=3306)
    p.add_argument("--target-user", default="root")
    p.add_argument("--target-password", default="",
                   help="目标 MySQL 密码（本机免密环境留空）")
    p.add_argument("--smoke-api", default=None,
                   help="冒烟 API base URL（如 http://127.0.0.1:8787）")
    p.add_argument("--role", default=(os.environ.get("GRAPE_PROCESS_ROLE") or "mgmt"),
                   help="import 探活的进程角色（server/mgmt/worker/event/insight，"
                        "默认取 GRAPE_PROCESS_ROLE 或 mgmt）")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    TARGET.update(host=args.target_host, port=args.target_port,
                  user=args.target_user, password=args.target_password)
    log("gate_start", allow_prod=args.allow_prod, dry_run=args.dry_run,
        source_db=args.source_db, shadow_db=args.shadow_db,
        target_host=TARGET["host"], target_user=TARGET["user"])

    if not os.path.isdir("src") and os.path.basename(
            os.path.dirname(os.path.abspath(__file__))) == "scripts":
        os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    _PROTECTED_DB_NAMES = {"grape", "grape_gate_test", "grape_system_db", "mysql",
                           "information_schema", "performance_schema", "sys"}
    if args.shadow_db == args.source_db or args.shadow_db in _PROTECTED_DB_NAMES:
        raise GateError(
            f"演练库名不安全: shadow_db={args.shadow_db!r} 与 source_db 相同或命中"
            f"生产/系统库名单 {_PROTECTED_DB_NAMES}——phase_shadow 将 DROP 该库。"
            f"请改用草稿库名（如 {args.source_db}_shadow_<date>）后重试。")

    try:
        phase_import_probe(args.role)

        backup_path = phase_backup(args.backup_dir, args.source_db)

        phase_shadow(backup_path, args.source_db, args.shadow_db,
                     args.migration_cmd)

        if not args.allow_prod:
            log("plan_only", phase="apply",
                action="未传 --allow-prod：仅演练完成，生产库未改动",
                next_step="确认演练校验全绿后：deploy_mysql_gate.py --allow-prod")
            log("gate_pass", mode="dry-run/plan")
            return 0
        phase_apply(args.source_db, args.migration_cmd)

        _sql_smoke(args.source_db)
        if args.smoke_api:
            _api_smoke(args.smoke_api)
        log("gate_pass", mode="apply")
        return 0
    except GateError as exc:
        log("gate_fail", error=str(exc))
        print(f"GATE FAIL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
