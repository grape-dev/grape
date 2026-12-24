from __future__ import annotations

import os

DOMAINS = ("mgmt", "runtime", "insight")
DSN_ENV = {d: f"GRAPE_DSN_{d.upper()}" for d in DOMAINS}
DB_ENV = {d: f"GRAPE_{d.upper()}_DB_NAME" for d in DOMAINS}


def _db_from_dsn(dsn: str) -> str:
    raw = (dsn or "").strip()
    if not raw or "://" not in raw:
        return ""
    tail = raw.split("://", 1)[1]
    if "/" not in tail:
        return ""
    path = tail.split("/", 1)[1]
    return path.split("?", 1)[0].split("/", 1)[0].strip()


def domain_dbs() -> dict[str, str]:
    out: dict[str, str] = {}
    for dom, key in DB_ENV.items():
        name = (os.environ.get(key) or "").strip()
        if not name:
            name = _db_from_dsn(os.environ.get(DSN_ENV[dom]) or "")
        if name:
            out[dom] = name
    return out


def own_db() -> str:
    return (os.environ.get("DEVOPS_DB_NAME") or "").strip()


def own_domain() -> str:
    explicit = (os.environ.get("GRAPE_PROCESS_DOMAIN") or "").strip().lower()
    if explicit in DOMAINS:
        return explicit
    db = own_db()
    for dom, name in domain_dbs().items():
        if name == db:
            return dom
    return ""


def multi_db_mode() -> bool:
    return len(set(domain_dbs().values())) >= 2


def missing_dsns() -> list[str]:
    if not multi_db_mode():
        return []
    dbs = domain_dbs()
    own = own_domain()
    missing: list[str] = []
    for dom in DOMAINS:
        if dom not in dbs or dom == own:
            continue
        if not (os.environ.get(DSN_ENV[dom]) or "").strip():
            missing.append(dom)
    return missing


def wiring_problems() -> list[str]:
    if not multi_db_mode():
        return []
    own = own_db()
    if not own:
        return ["DEVOPS_DB_NAME 未设置：无法判定本进程的域库"]
    if not own_domain():
        return [f"DEVOPS_DB_NAME={own} 不在声明的域库集合 {sorted(domain_dbs().values())} 内"]
    problems = []
    for dom in missing_dsns():
        problems.append(
            f"缺 {DSN_ENV[dom]}：跨域读 {dom} 会回落到进程库 {own}"
            f"（应为 {domain_dbs()[dom]}），同名 VIEW 列漂移即 1054/1146"
        )
    return problems


def assert_cross_domain_wiring() -> None:
    if (os.environ.get("GRAPE_CROSS_DOMAIN_STRICT") or "1").strip() == "0":
        return
    problems = wiring_problems()
    if not problems:
        return
    from src.kernel.config import log

    log.error("[db-guard] 跨域接线不完整，拒绝启动：")
    for p in problems:
        log.error(f"[db-guard]   - {p}")
    raise SystemExit(6)
