#!/usr/bin/env python3
"""清单 ↔ information_schema 的表存在性比对（只读，Issue #7250）。

启动自检 `db_registry.warn_domain_table_residency` 每域只抽几张表、只告警；本脚本把
「`configs/table_ownership.json` 里登记归属的每张表，在其归属域的 DSN 库里到底存不存在」
一次性比对出结论，让「清单与现网一致」从看日志变成可执行断言。

三类结论（同一张表只会落进一类）：
  实存          —— 归属库里有这张表；
  豁免          —— 库里没有，但清单声明了外部写入方 / 不在当前 schema / 每域自建；
  未归类缺失    —— 清单登记了归属、也没有任何豁免声明，库里却没有：要么迁移漏了，
                   要么写入方在本仓之外却没有登记豁免。

只读：只查 information_schema，不建表、不改数据。

用法：
    python3 scripts/check_table_ownership_residency.py              # 三个域都查（缺 DSN 的域跳过）
    python3 scripts/check_table_ownership_residency.py --json       # 机器可读
    python3 scripts/check_table_ownership_residency.py --domain mgmt
退出码：0 比对通过 / 1 存在未归类缺失 / 2 无法校验（连不上库）/
        3 未执行（一个域的 DSN 都没有，没比对过任何表）
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse

REPO = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = REPO / "configs" / "table_ownership.json"
EXIT_NOT_RUN = 3

try:
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from src.kernel.table_ownership import _VALID_DOMAINS as DOMAINS
except Exception:
    DOMAINS = ("mgmt", "runtime", "insight")

_EXEMPT_SOURCES = (
    ("_residency_sample_exclude", "外部写入方表（_residency_sample_exclude）"),
    ("_not_in_current_schema", "不在当前 schema（_not_in_current_schema）"),
    ("_per_domain_tables", "每域自建表（_per_domain_tables）"),
)


def load_manifest(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def exempt_reasons(manifest: dict) -> dict[str, str]:
    """{表名: 豁免原因}——未在清单声明豁免的表不出现。"""
    reasons: dict[str, str] = {}
    for key, label in _EXEMPT_SOURCES:
        section = manifest.get(key) or {}
        names = section.get("tables") or []
        if isinstance(names, dict):
            names = list(names)
        for name in names:
            n = str(name).strip().lower()
            if n:
                reasons.setdefault(n, label)
    return reasons


def classify(owners: dict[str, str], domain: str, present: set[str],
             exempt: dict[str, str]) -> dict:
    """把一个域在清单里登记的表分成实存 / 豁免 / 未归类缺失。"""
    owned = sorted(t for t, o in owners.items() if str(o).strip().lower() == domain)
    out = {"present": [], "exempt": [], "missing": []}
    for t in owned:
        if t in present:
            out["present"].append(t)
        elif t in exempt:
            out["exempt"].append((t, exempt[t]))
        else:
            out["missing"].append(t)
    return out


def check(manifest: dict, domains, dsn_lookup, fetch_present) -> dict:
    """逐域比对。dsn_lookup(domain) → DSN；fetch_present(dsn, database) → 库里已有的表名集合。

    两个依赖都从参数注入：连库（pymysql）与判定分开，脚本逻辑可在无库环境下验证。
    """
    report = {"applicable": False, "domains": {}, "unclassified_missing": [], "errors": []}
    owners = manifest.get("tables") or {}
    exempt = exempt_reasons(manifest)
    for dom in domains:
        dsn = dsn_lookup(dom)
        if not dsn:
            report["domains"][dom] = {"skipped": f"未配置 GRAPE_DSN_{dom.upper()}"}
            continue
        report["applicable"] = True
        db_name = db_name_of(dsn)
        try:
            present = set(fetch_present(dsn, db_name))
        except Exception as e:
            report["domains"][dom] = {"database": db_name, "error": str(e)}
            report["errors"].append(f"{dom}: {e}")
            continue
        result = classify(owners, dom, present, exempt)
        report["domains"][dom] = {"database": db_name, **result}
        report["unclassified_missing"].extend((dom, t) for t in result["missing"])
    return report


def exit_code(report: dict) -> int:
    if report["errors"]:
        return 2
    if not report["applicable"]:
        # 一个域都没连上（DSN 全缺）：什么都没比对过。原来这里直接落到 `return 0`，
        # 于是「没检查」和「检查通过」对外是同一个结果——调用方（CI 的 `|| exit 1`、
        # 本地 `make`）永远看不出这道门禁今天根本没跑。
        # 3 = 未执行，与 0（比对通过）、1（有未归类缺失）、2（连库出错）区分开。
        return EXIT_NOT_RUN
    return 1 if report["unclassified_missing"] else 0


def db_name_of(dsn: str) -> str:
    return (urlparse(dsn).path or "/").lstrip("/").split("?")[0]


def dsn_lookup(domain: str) -> str:
    import os

    return os.environ.get(f"GRAPE_DSN_{domain.upper()}", "").strip()


def fetch_present(dsn: str, database: str) -> set[str]:
    """查该库 information_schema 里已有的表/视图名（只读）。"""
    import pymysql

    u = urlparse(dsn)
    conn = pymysql.connect(
        host=u.hostname or "127.0.0.1",
        port=int(u.port or 3306),
        user=unquote(u.username or ""),
        password=unquote(u.password or ""),
        database=database or None,
        charset="utf8mb4",
        connect_timeout=5,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema=%s",
                (database,))
            return {str(r[0]).strip().lower() for r in cur.fetchall()}
    finally:
        conn.close()


def render(report: dict) -> str:
    lines = []
    for dom, res in report["domains"].items():
        if "skipped" in res:
            lines.append(f"[{dom}] 跳过：{res['skipped']}")
            continue
        if "error" in res:
            lines.append(f"[{dom}] 无法校验（{res['database']}）：{res['error']}")
            continue
        lines.append(f"[{dom}] 库 {res['database']}：实存 {len(res['present'])} / "
                     f"豁免 {len(res['exempt'])} / 未归类缺失 {len(res['missing'])}")
        for name, why in res["exempt"]:
            lines.append(f"  豁免 {name} —— {why}")
        for name in res["missing"]:
            lines.append(f"  未归类缺失 {name} —— 补迁移，或登记豁免")
    if not report["applicable"]:
        lines.append("未检测到任何域 DSN（单库/测试环境），本检查不适用。")
        lines.append("注意：本次没有比对任何一张表，退出码 3（未执行），不是通过。")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="清单 ↔ information_schema 归属比对（只读）")
    ap.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    ap.add_argument("--domain", action="append", choices=DOMAINS,
                    help="只查指定域（可重复）；缺省三个域都查")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    manifest = load_manifest(args.manifest)
    report = check(manifest, args.domain or DOMAINS, dsn_lookup, fetch_present)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render(report))
    return exit_code(report)


if __name__ == "__main__":
    sys.exit(main())