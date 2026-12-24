from __future__ import annotations

CONTRACTS_DIR = "contracts"

REQUIRED_REGISTRY_FILES: tuple[str, ...] = (
    "deprecated_endpoints.json",
    "deprecated_exemptions.json",
    "openapi_baseline.json",
    "required_operations.json",
)

CONTRACTS_REQUIRED_FILES: tuple[str, ...] = tuple(
    f"{CONTRACTS_DIR}/{name}" for name in REQUIRED_REGISTRY_FILES
)

REQUIRED_RELEASED_GLOB = f"{CONTRACTS_DIR}/released/*.json"
