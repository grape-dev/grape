from __future__ import annotations

import json

from src.kernel.config import log
from src.kernel.id_gen import uuid7_str
from src.domains.mgmt.plugin_config.merge import merge_overlays
from src.domains.mgmt.plugin_config.mask import MASK
from src.domains.mgmt.auth.vault import CredentialVault, is_credential_name, is_handle
from src.kernel.session_manager import db, db_lock

SCOPES = ("org", "personal", "repo", "node", "task")
_SCOPE_SET = set(SCOPES)


class ConfigInheritanceEngine:

    def __init__(self, vault: CredentialVault | None = None):
        self._vault = vault or CredentialVault()

    def set_layer_overlay(self, scope: str, scope_key: str, plugin_id: str,
                          config: dict, updated_by: str = "") -> dict:
        if scope not in _SCOPE_SET:
            raise ValueError(
                f"非法 scope '{scope}'，只允许 {list(SCOPES)}（组织→个人→仓库→节点→任务）")
        if not (scope_key or "").strip():
            raise ValueError(
                "scope_key 不能为空（resolve 跳过空 key 层，空 key 写入即静默孤儿 overlay）")
        if not plugin_id:
            raise ValueError("plugin_id 不能为空")
        if config is None:
            config = {}
        if not isinstance(config, dict):
            raise ValueError("config 必须是对象（差异覆盖 dict）")
        provenance = f"{scope}:{scope_key}"
        stored = self._swap_secrets_to_handles(config, plugin_id, provenance)
        config_json = json.dumps(stored, ensure_ascii=False)
        with db_lock:
            row = self._fetch_row(scope, scope_key, plugin_id)
            if row is None:
                db.execute(
                    "INSERT INTO grape_t_plugin_config_overlays"
                    " (id, scope, scope_key, plugin_id, config_json, updated_by)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (uuid7_str(), scope, scope_key, plugin_id, config_json, updated_by))
            else:
                db.execute(
                    "UPDATE grape_t_plugin_config_overlays SET config_json=?, updated_by=?,"
                    " updated_at=datetime('now')"
                    " WHERE scope=? AND scope_key=? AND plugin_id=?",
                    (config_json, updated_by, scope, scope_key, plugin_id))
            db.commit()
        log.info(f"plugin_config: overlay saved scope={scope} key={scope_key}"
                 f" plugin={plugin_id} keys={len(stored)}")
        return stored

    def get_layer_overlay(self, scope: str, scope_key: str, plugin_id: str) -> dict:
        row = self._fetch_row(scope, scope_key, plugin_id)
        if row is None:
            return {}
        try:
            data = json.loads(row["config_json"])
            return data if isinstance(data, dict) else {}
        except Exception as e:
            log.warning(f"plugin_config: corrupt overlay json scope={scope}"
                        f" key={scope_key} plugin={plugin_id}: {e}")
            return {}

    def resolve(self, plugin_id: str, *, org: str = "", personal: str = "",
                repo: str = "", node: str = "", task: str = "") -> dict:
        scope_keys = {"org": org, "personal": personal, "repo": repo,
                      "node": node, "task": task}
        layers: list[dict] = []
        for scope in SCOPES:
            key = (scope_keys.get(scope) or "").strip()
            if not key:
                continue
            layers.append(self.get_layer_overlay(scope, key, plugin_id))
        return merge_overlays(layers)

    @staticmethod
    def _fetch_row(scope: str, scope_key: str, plugin_id: str) -> dict | None:
        with db_lock:
            cur = db.execute(
                "SELECT config_json FROM grape_t_plugin_config_overlays"
                " WHERE scope=? AND scope_key=? AND plugin_id=?",
                (scope, scope_key, plugin_id))
            row = cur.fetchone()
        if row is None:
            return None
        return {"config_json": row[0]}

    def _swap_secrets_to_handles(self, config: dict, plugin_id: str,
                                 provenance: str, *, dry_run: bool = False,
                                 stats: dict | None = None) -> dict:
        return self._swap_walk(config, plugin_id, provenance,
                               dry_run=dry_run, stats=stats)

    def _swap_walk(self, node, plugin_id: str, provenance: str,
                   *, dry_run: bool = False, stats: dict | None = None):
        if stats is None:
            stats = {}
        if isinstance(node, str) and is_handle(node):
            if not self._vault.verify_handle(
                    node, expected_owner_id=provenance, expected_plugin_id=plugin_id):
                raise PermissionError("凭据句柄归属不匹配或不存在")
            return node
        if isinstance(node, dict):
            out = {}
            for key, value in node.items():
                name = str(key)
                if (isinstance(value, (dict, list)) and value
                        and is_credential_name(name)):
                    stats["pending"] = stats.get("pending", 0) + 1
                    if dry_run:
                        out[key] = value
                    else:
                        out[key] = self._vault.put_secret(
                            plugin_id, name,
                            json.dumps(value, ensure_ascii=False),
                            owner_id=provenance)
                elif (isinstance(value, str) and value and value != MASK
                        and not is_handle(value)
                        and is_credential_name(name)):
                    stats["pending"] = stats.get("pending", 0) + 1
                    if dry_run:
                        out[key] = value
                    else:
                        out[key] = self._vault.put_secret(
                            plugin_id, name, value, owner_id=provenance)
                else:
                    out[key] = self._swap_walk(value, plugin_id, provenance,
                                               dry_run=dry_run, stats=stats)
            return out
        if isinstance(node, list):
            return [self._swap_walk(v, plugin_id, provenance,
                                    dry_run=dry_run, stats=stats) for v in node]
        return node


def migrate_plaintext_overlay_secrets(dry_run: bool = False) -> dict:
    report = {
        "dry_run": bool(dry_run),
        "scanned": 0,
        "pending": 0,
        "encrypted": 0,
        "skipped": 0,
        "errors": 0,
    }
    try:
        with db_lock:
            rows = db.execute(
                "SELECT id, scope, scope_key, plugin_id, config_json"
                " FROM grape_t_plugin_config_overlays").fetchall()
    except Exception as e:
        log.info(f"plugin_config overlay migration skipped: {type(e).__name__}")
        return report
    engine = ConfigInheritanceEngine()
    updates = []
    for row_id, scope, scope_key, plugin_id, config_json in rows or []:
        report["scanned"] += 1
        try:
            data = json.loads(config_json or "{}")
        except Exception as e:
            report["errors"] += 1
            log.warning(
                f"plugin_config overlay migration bad json id={row_id}: {type(e).__name__}")
            continue
        if not isinstance(data, dict):
            report["skipped"] += 1
            continue
        stats: dict = {}
        try:
            migrated = engine._swap_secrets_to_handles(
                data, plugin_id, f"{scope}:{scope_key}",
                dry_run=dry_run, stats=stats)
        except Exception as e:
            report["errors"] += 1
            log.warning(
                f"plugin_config overlay migration row failed id={row_id}: {type(e).__name__}")
            continue
        if not stats.get("pending"):
            report["skipped"] += 1
            continue
        report["pending"] += 1
        if not dry_run:
            updates.append((row_id, json.dumps(migrated, ensure_ascii=False)))
    if dry_run:
        return report
    with db_lock:
        for row_id, payload in updates:
            db.execute(
                "UPDATE grape_t_plugin_config_overlays SET config_json=? WHERE id=?",
                (payload, row_id))
        if updates:
            db.commit()
    report["encrypted"] = len(updates)
    log.info(
        f"plugin_config overlay migration scanned={report['scanned']}"
        f" encrypted={report['encrypted']} skipped={report['skipped']}"
        f" errors={report['errors']}")
    return report
