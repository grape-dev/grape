import json

import pytest

from src.kernel.session_manager import db, db_lock


@pytest.fixture(autouse=True)
def _env():
    with db_lock:
        db.cursor().execute("DELETE FROM managed_repos WHERE repo_owner LIKE 's85o%'")
        db.cursor().execute("DELETE FROM grape_t_repo_credentials WHERE repo_key LIKE 'gitcode:s85o%'")
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM managed_repos WHERE repo_owner LIKE 's85o%'")
        db.cursor().execute("DELETE FROM grape_t_repo_credentials WHERE repo_key LIKE 'gitcode:s85o%'")
        db.commit()



def test_s85_bot_token_reader_hits_rc_for_new_repo():
    from src.domains.mgmt.user import db as udb
    rk = "gitcode:s85o1/r1"
    assert udb.add_managed_repo(rk, "s85o1", "r1", webhook_id=1,
                                bot_gitcode_token="btok-rc") is True
    assert udb.get_bot_token_by_repo("s85o1", "r1") == "btok-rc"


def test_s85_bot_token_reader_legacy_column_fallback():
    from src.domains.mgmt.user import db as udb
    rk = "gitcode:s85o2/r2"
    with db_lock:
        db.cursor().execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, "
            "full_name, bot_gitcode_token) VALUES (?,?,?,?,?)",
            (rk, "s85o2", "r2", "s85o2/r2", "btok-col"))
        db.commit()
    assert udb.get_bot_token_by_repo("s85o2", "r2") == "btok-col"


def test_s85_bot_token_reader_path_b_guard_kept():
    from src.domains.mgmt.user import db as udb
    rk = "gitcode:s85o3/r3"
    assert udb.add_managed_repo(rk, "s85o3", "r3", webhook_id=1,
                                bot_gitcode_token="btok-b",
                                host_user_id=7) is True
    assert udb.get_bot_token_by_repo("s85o3", "r3") == ""



_INLINE = '.split(":", 1)[0] if ":" in'


def test_s85_repo_wide_no_inline_provider_derivation():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent.parent / "src"
    offenders = []
    for py in root.rglob("*.py"):
        if py.name == "repo_key.py":
            continue
        text = py.read_text(encoding="utf-8")
        if _INLINE in text:
            for i, line in enumerate(text.splitlines(), 1):
                if _INLINE in line:
                    offenders.append(f"{py.relative_to(root.parent)}:{i}")
    assert not offenders, (
        "内联 provider 派生残留（统一走 src.kernel.repo_key.parse_repo_key，"
        f"D60③/S85 全仓清零）：{offenders}")



def test_s85_source_derivation_gitee_not_folded():
    from src.kernel.repo_key import parse_repo_key
    assert parse_repo_key("gitee:o/r")[0] == "gitee"
    assert parse_repo_key("gitcode:o/r")[0] == "gitcode"
    assert parse_repo_key("o/r")[0] == "gitcode"
