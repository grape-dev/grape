from __future__ import annotations


def encrypt_plugin_credential_vault(dry_run: bool = False) -> dict:
    from src.domains.mgmt.auth.vault import migrate_plaintext_secrets
    from src.domains.mgmt.plugin_config.engine import migrate_plaintext_overlay_secrets
    return {
        "dry_run": bool(dry_run),
        "vault": migrate_plaintext_secrets(dry_run=dry_run),
        "overlay": migrate_plaintext_overlay_secrets(dry_run=dry_run),
    }


MIGRATION = {
    "version": "202612260003",
    "name": "encrypt-plugin-credential-vault-secrets",
    "kind": "backfill",
    "fn": encrypt_plugin_credential_vault,
    "domains": ("mgmt",),
}