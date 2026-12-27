from __future__ import annotations

MIGRATION_VERSION = "202612270003"
DOMAIN = "runtime"


def ensure_runtime_account_mirror_tables() -> None:
    from src.domains.contracts.account_mirror_schema import ensure_tables

    ensure_tables(DOMAIN)


def verify_runtime_account_mirror_tables() -> None:
    from src.domains.contracts.account_mirror_schema import verify_tables

    verify_tables(DOMAIN)


MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": "runtime-account-mirror-tables",
    "kind": "safe",
    "fn": ensure_runtime_account_mirror_tables,
    "domains": (DOMAIN,),
    "post_check": verify_runtime_account_mirror_tables,
}