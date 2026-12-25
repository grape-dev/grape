import json

import re

import pytest

from src.kernel.session_manager import db, db_lock


@pytest.fixture(autouse=True)
def _env():
    with db_lock:
        db.cursor().execute("DELETE FROM unified_user_mapping WHERE user_id IN (9101,9102)")
        db.cursor().execute("DELETE FROM external_identities WHERE grape_user_id IN (9101,9102)")
        db.cursor().execute("DELETE FROM grape_accounts WHERE id IN (9101,9102)")
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM unified_user_mapping WHERE user_id IN (9101,9102)")
        db.cursor().execute("DELETE FROM external_identities WHERE grape_user_id IN (9101,9102)")
        db.cursor().execute("DELETE FROM grape_accounts WHERE id IN (9101,9102)")
        db.commit()


def _um_row(user_id):
    with db_lock:
        return db.cursor().execute(
            "SELECT gitcode_user, github_login, feishu_open_id, gitcode_nickname "
            "FROM unified_user_mapping WHERE user_id=?", (user_id,)).fetchone()


def test_s92_bind_no_runtime_platform_col_write():
    from src.domains.mgmt.auth.grape_account_db import create_external_identity
    with db_lock:
        db.execute("INSERT OR IGNORE INTO unified_user_mapping (user_id) VALUES (9101)")
        db.commit()
    assert create_external_identity(
        grape_user_id=9101, provider="gitcode", external_id="s92-1",
        external_login="s92login", access_token="at", refresh_token="rt",
        expires_in=3600) is True
    row = _um_row(9101)
    assert row is not None
    assert row[0] in ("", None), f"um.gitcode_user 被运行时写入: {row!r}（应停写）"


def test_s92_unbind_clear_kept():
    from src.domains.mgmt.auth.grape_account_db import _sync_um_platform_col
    with db_lock:
        db.execute("INSERT OR IGNORE INTO unified_user_mapping (user_id, gitcode_user) "
                   "VALUES (9102, 'legacy')")
        db.commit()
    _sync_um_platform_col(9102, "gitcode", "whatever")
    row = _um_row(9102)
    assert row[0] == "legacy"


def test_s92_no_runtime_platform_col_writes_in_src():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent.parent / "src"
    offenders = []
    for py in root.rglob("*.py"):
        text = py.read_text(encoding="utf-8")
        for pat in ("SET gitcode_user=", "SET github_login=?",
                    "gitcode_user=CASE WHEN"):
            if pat in text:
                for i, line in enumerate(text.splitlines(), 1):
                    if pat in line:
                        if re.search(r"SET (gitcode_user|github_login)=''", line):
                            continue
                        offenders.append(f"{py.name}:{i}")
    allowed = {"session_manager.py"}
    bad = [o for o in offenders if o.split(":")[0] not in allowed]
    assert not bad, f"um 平台列运行时写残留: {bad}"
    assert any("session_manager.py" in o for o in offenders), \
        "session_manager 启动回填桥丢失——读者兜底将断粮"
