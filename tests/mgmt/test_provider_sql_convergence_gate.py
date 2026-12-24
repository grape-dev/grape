import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

REPOSITORY = "src/domains/mgmt/provider_credential_ref.py"

CALLERS = (
    "src/domains/mgmt/admin/sandbox_providers.py",
    "src/domains/mgmt/routes/settings.py",
)

FORBIDDEN_SQL = (
    re.compile(r"\bFROM\s+grape_t_sandbox_provider", re.IGNORECASE),
    re.compile(r"\bFROM\s+runtime_credentials\b", re.IGNORECASE),
)


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_callers_have_no_direct_provider_or_credential_sql():
    problems = []
    for rel in CALLERS:
        for lineno, line in enumerate(_read(rel).splitlines(), 1):
            for pattern in FORBIDDEN_SQL:
                if pattern.search(line):
                    problems.append(f"{rel}:{lineno}: {line.strip()}")
    assert not problems, "直拼 SQL 残留（请收敛到 provider_credential_ref）：\n" + "\n".join(problems)


def test_repository_owns_the_provider_sql_and_stays_neutral():
    text = _read(REPOSITORY)
    assert "FROM grape_t_sandbox_provider_config" in text
    assert "FROM grape_t_sandbox_provider_workers" in text
    assert "INSERT INTO grape_t_sandbox_provider_config" in text
    assert "UPDATE grape_t_sandbox_provider_config" in text
    assert "DELETE FROM grape_t_sandbox_provider_config" in text
    assert "mgmt.admin" not in text
    assert "mgmt.routes" not in text
    assert "global_workers" not in text


def test_callers_actually_use_the_repository():
    for rel in CALLERS:
        text = _read(rel)
        calls = re.findall(r"_provider_repo\.([a-z_]+)\(", text)
        assert calls, f"{rel} 未调用 provider repository"
        assert "provider_credential_ref" in text
    admin_calls = set(re.findall(
        r"_provider_repo\.([a-z_]+)\(",
        _read("src/domains/mgmt/admin/sandbox_providers.py")))
    assert {"provider_row", "provider_inventory_rows", "provider_worker_rows_bulk",
            "insert_provider_config", "update_provider_config",
            "delete_provider_config"} <= admin_calls
