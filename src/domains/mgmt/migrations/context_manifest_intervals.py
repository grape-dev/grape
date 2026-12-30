from __future__ import annotations

import json

OLD_ARTIFACT = "t_context_artifact"
OLD_CLAIM = "t_context_claim"
OLD_CITATION = "t_context_citation"
OLD_EDGE = "t_context_edge"

NEW_ARTIFACT = "t_context_manifest_artifact"
NEW_CLAIM = "t_context_manifest_claim"
NEW_CITATION = "t_context_manifest_citation"
NEW_EDGE = "t_context_manifest_edge"

MIGRATION = {
    "version": "202612300003",
    "name": "context-manifest-intervals",
    "kind": "backfill",
    "domains": ("mgmt",),
}


def _rows(c, sql, params=()):
    c.execute(sql, params)
    return c.fetchall() or []


def _scope_has_intervals(c, scope: str) -> bool:
    for table in (NEW_ARTIFACT, NEW_CLAIM, NEW_CITATION, NEW_EDGE):
        if c.execute(f"SELECT 1 FROM {table} WHERE scope=? LIMIT 1", (scope,)).fetchone():
            return True
    return False


def _close_interval(c, table: str, scope: str, key_cols: tuple[str, ...],
                    key: tuple, valid_to: int) -> None:
    where = " AND ".join(f"{col}=?" for col in key_cols)
    c.execute(
        f"UPDATE {table} SET valid_to_version=? "
        f"WHERE scope=? AND valid_to_version IS NULL AND {where}",
        (valid_to, scope, *key),
    )


def _open_interval(c, table: str, scope: str, key_cols: tuple[str, ...],
                   value_cols: tuple[str, ...], key: tuple, values: tuple,
                   version: int) -> None:
    cols = ("scope",) + key_cols + value_cols + ("valid_from_version", "valid_to_version")
    marks = ", ".join("?" for _ in cols)
    c.execute(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({marks})",
        (scope, *key, *values, version, None),
    )


def _apply_version(c, table: str, scope: str, version: int,
                   key_cols: tuple[str, ...], value_cols: tuple[str, ...],
                   incoming: dict[tuple, tuple], open_rows: dict[tuple, tuple]) -> int:
    changed = 0
    for key, values in incoming.items():
        old = open_rows.get(key)
        if old == values:
            continue
        if old is not None:
            _close_interval(c, table, scope, key_cols, key, version - 1)
        _open_interval(c, table, scope, key_cols, value_cols, key, values, version)
        open_rows[key] = values
        changed += 1
    for key in list(open_rows):
        if key in incoming:
            continue
        _close_interval(c, table, scope, key_cols, key, version - 1)
        open_rows.pop(key, None)
    return changed


def _reconstructed_hash(scope: str, version: int, ceiling: str,
                        artifacts: dict[tuple, tuple], claims: dict[tuple, tuple],
                        citations: dict[tuple, tuple], edges: dict[tuple, tuple]) -> str:
    from src.domains.context.aci import (
        Artifact,
        Citation,
        Claim,
        ClaimState,
        Edge,
        Lifecycle,
        Manifest,
        View,
        Visibility,
        manifest_hash,
    )

    return manifest_hash(Manifest(
        version=version,
        scope=scope,
        ceiling=Visibility(ceiling),
        artifacts=tuple(
            Artifact(
                unit_key=unit_key,
                view=View(view),
                visibility=Visibility(values[0]),
                status=Lifecycle(values[1]),
                content_hash=values[2],
            )
            for (unit_key, view), values in artifacts.items()
        ),
        claims=tuple(
            Claim(
                id=claim_id,
                state=ClaimState(values[1]),
                evidence=tuple(json.loads(values[2] or "[]")),
                unit_key=values[0],
            )
            for (claim_id,), values in claims.items()
        ),
        citations=tuple(
            Citation(
                id=citation_id,
                source_ref=values[0],
                source_hash=values[1],
                verified=bool(int(values[2] or 0)),
            )
            for (citation_id,), values in citations.items()
        ),
        edges=tuple(
            Edge(src=src, rel=rel, dst=dst)
            for src, rel, dst in edges
        ),
    ))


def backfill_scope(c, scope: str, present: dict[str, bool]) -> dict:
    headers = _rows(
        c,
        "SELECT version, ceiling, manifest_hash FROM t_context_version "
        "WHERE scope=? ORDER BY version",
        (scope,),
    )
    if not headers:
        return {"scope": scope, "versions": 0, "artifacts": 0, "claims": 0, "citations": 0, "edges": 0}
    open_artifacts: dict[tuple, tuple] = {}
    open_claims: dict[tuple, tuple] = {}
    open_citations: dict[tuple, tuple] = {}
    open_edges: dict[tuple, tuple] = {}
    counts = {"artifacts": 0, "claims": 0, "citations": 0, "edges": 0}
    for header in headers:
        version = int(header[0])
        ceiling = str(header[1])
        expected_hash = str(header[2] or "")
        artifacts = {
            (str(r[0]), str(r[1])): (str(r[2]), str(r[3]), str(r[4]))
            for r in _rows(
                c,
                "SELECT unit_key, view, visibility, status, content_hash "
                "FROM t_context_artifact WHERE scope=? AND version=?",
                (scope, version),
            )
        } if present[OLD_ARTIFACT] else {}
        counts["artifacts"] += _apply_version(
            c, NEW_ARTIFACT, scope, version, ("unit_key", "view"),
            ("visibility", "status", "content_hash"), artifacts, open_artifacts)
        claims: dict[tuple, tuple] = {}
        if present[OLD_CLAIM]:
            for r in _rows(
                c,
                "SELECT claim_id, state, evidence_json, unit_key "
                "FROM t_context_claim WHERE scope=? AND version=?",
                (scope, version),
            ):
                claims[(str(r[0]),)] = (str(r[3] or ""), str(r[1]), str(r[2] or "[]"))
        counts["claims"] += _apply_version(
            c, NEW_CLAIM, scope, version, ("claim_id",),
            ("unit_key", "state", "evidence_json"), claims, open_claims)
        citations = {
            (str(r[0]),): (str(r[1]), str(r[2]), int(r[3] or 0))
            for r in _rows(
                c,
                "SELECT citation_id, source_ref, source_hash, verified "
                "FROM t_context_citation WHERE scope=? AND version=?",
                (scope, version),
            )
        } if present[OLD_CITATION] else {}
        counts["citations"] += _apply_version(
            c, NEW_CITATION, scope, version, ("citation_id",),
            ("source_ref", "source_hash", "verified"), citations, open_citations)
        edges = {
            (str(r[0]), str(r[1]), str(r[2])): ()
            for r in _rows(
                c,
                "SELECT src, rel, dst FROM t_context_edge WHERE scope=? AND version=?",
                (scope, version),
            )
        } if present[OLD_EDGE] else {}
        counts["edges"] += _apply_version(
            c, NEW_EDGE, scope, version, ("src", "rel", "dst"), (), edges, open_edges)
        if expected_hash:
            computed = _reconstructed_hash(
                scope, version, ceiling, open_artifacts, open_claims,
                open_citations, open_edges)
            if computed != expected_hash:
                raise RuntimeError(
                    f"202612300003 backfill hash mismatch scope={scope} version={version}")
    return {"scope": scope, "versions": len(headers), **counts}


def ensure_context_manifest_intervals() -> None:
    from src.domains.mgmt.schema_ddl import _CONTEXT_DDL, _CONTEXT_INDEXES
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_exists
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        try:
            for ddl in _CONTEXT_DDL:
                c.execute(ddl)
            for ddl in _CONTEXT_INDEXES:
                c.execute(ddl)
            present = {
                table: table_exists(c, table)
                for table in (OLD_ARTIFACT, OLD_CLAIM, OLD_CITATION, OLD_EDGE)
            }
            if not any(present.values()):
                db.commit()
                log.info("202612300003: no legacy context tables; manifest interval tables ensured")
                return
            scopes = [str(r[0]) for r in _rows(
                c, "SELECT DISTINCT scope FROM t_context_version ORDER BY scope")]
            touched = 0
            for scope in scopes:
                if _scope_has_intervals(c, scope):
                    continue
                stats = backfill_scope(c, scope, present)
                touched += 1
                log.info(f"202612300003: backfilled scope={scope} "
                         f"{json.dumps(stats, ensure_ascii=False)}")
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            c.close()
    log.info(f"202612300003: context manifest interval tables ensured; backfilled scopes={touched}")


def verify_context_manifest_intervals() -> None:
    from src.domains.context.aci.rules import manifest_hash
    from src.domains.mgmt.context_store import DbContextStore
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        try:
            missing = [table for table in (NEW_ARTIFACT, NEW_CLAIM, NEW_CITATION, NEW_EDGE)
                       if not table_columns(c, table)]
            if missing:
                raise RuntimeError(
                    f"202612300003 post_check 未收敛：缺表 {missing}（不盖章，下次启动重试）")
            scopes = [str(r[0]) for r in _rows(
                c,
                "SELECT s.scope FROM t_context_scope s "
                "WHERE s.current_version IS NOT NULL ORDER BY s.scope",
            )]
        finally:
            c.close()
    store = DbContextStore(db=db, lock=lock)
    mismatched = []
    for scope in scopes:
        meta = store.get_scope_meta(scope)
        if meta is None or meta[1] is None:
            continue
        version = int(meta[1])
        manifest = store.get_manifest(scope, version)
        if manifest is None:
            mismatched.append(f"{scope}@{version} missing")
            continue
        stored = store.version_hash(scope, version)
        if stored and manifest_hash(manifest) != stored:
            mismatched.append(f"{scope}@{version} hash mismatch")
    if mismatched:
        raise RuntimeError(
            f"202612300003 post_check 未收敛：版本重建校验失败 {mismatched[:5]}")
    log.info(f"202612300003 post_check 通过：manifest interval 表在位，"
             f"{len(scopes)} 个 scope 版本重建 hash 一致")