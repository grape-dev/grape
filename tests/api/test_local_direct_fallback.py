import os

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import engine_select, local_claimer


_LOCAL_IDS = []


def _seed_runtimes(rows):
    global _LOCAL_IDS
    _LOCAL_IDS = [r[0] for r in rows]
    names = [r[4] if len(r) > 4 else "lf-%d" % r[0] for r in rows]
    with db_lock:
        c = db.cursor()
        _ph = ",".join("?" * len(names))
        c.execute(f"DELETE FROM agent_runtimes WHERE name IN ({_ph})", tuple(names))
        for r in rows:
            eid, cred, status, healthy = r[0], r[1], r[2], r[3]
            name = r[4] if len(r) > 4 else "lf-%d" % eid
            scope = r[5] if len(r) > 5 else "global"
            host = r[6] if len(r) > 6 else ""
            c.execute(
                "INSERT INTO agent_runtimes (id, name, status, credential_id, healthy, busy_slots, max_concurrent, agent_tags, scope, host_name) "
                "VALUES (?,?,?,?,?,0,4,'[\"all\"]',?,?)",
                (eid, name, status, cred, healthy, scope, host))
        db.commit()


def _cleanup_runtimes():
    global _LOCAL_IDS
    if _LOCAL_IDS:
        with db_lock:
            c = db.cursor()
            for eid in _LOCAL_IDS:
                c.execute("DELETE FROM agent_runtimes WHERE id=?", (eid,))
            db.commit()
        _LOCAL_IDS = []


@pytest.fixture()
def recognition(monkeypatch):
    monkeypatch.setattr(engine_select, "disable_recognize_local_engine", lambda cfg=None: False)


def _ids_of(ids, wanted):
    return [i for i in ids if i in wanted]


def test_local_direct_lists_all_global_local_engines(recognition):
    try:
        _seed_runtimes([(2001, 0, "online", 1, "opencode", "global"),
                        (2002, 0, "online", 1, "codearts", "global")])
        assert _ids_of(local_claimer._local_direct_engine_ids(), {2001, 2002}) == [2001, 2002]
    finally:
        _cleanup_runtimes()


def test_local_direct_excludes_credential_owned(recognition):
    try:
        _seed_runtimes([(2003, 0, "online", 1, "opencode", "global"),
                        (2004, 99, "online", 1, "opencode", "repo")])
        ids = local_claimer._local_direct_engine_ids()
        assert _ids_of(ids, {2003, 2004}) == [2003]
    finally:
        _cleanup_runtimes()


def test_local_direct_empty_when_no_online(recognition):
    try:
        _seed_runtimes([(2005, 0, "offline", 0, "opencode", "global"),
                        (2006, 0, "offline", 0, "codearts", "global")])
        assert _ids_of(local_claimer._local_direct_engine_ids(), {2005, 2006}) == []
    finally:
        _cleanup_runtimes()


def test_local_direct_empty_for_repo_scope(recognition):
    try:
        _seed_runtimes([(2011, 99, "online", 1, "opencode", "repo"),
                        (2012, 0, "online", 1, "hermes", "repo")])
        assert _ids_of(local_claimer._local_direct_engine_ids(), {2011, 2012}) == []
    finally:
        _cleanup_runtimes()


def test_local_direct_empty_for_non_global_scope(recognition):
    try:
        _seed_runtimes([(2013, 0, "online", 1, "opencode", "local")])
        assert _ids_of(local_claimer._local_direct_engine_ids(), {2013}) == []
    finally:
        _cleanup_runtimes()


def test_local_direct_orders_opencode_before_codearts(recognition):
    try:
        _seed_runtimes([(2015, 0, "online", 1, "codearts", "global"),
                        (2016, 0, "online", 1, "opencode", "global"),
                        (2017, 0, "online", 1, "hermes", "global")])
        assert _ids_of(local_claimer._local_direct_engine_ids(), {2015, 2016, 2017}) == [2016, 2015, 2017]
    finally:
        _cleanup_runtimes()


def test_local_direct_orders_by_id_within_same_engine(recognition):
    try:
        _seed_runtimes([(2019, 0, "online", 1, "opencode", "global", "host-a"),
                        (2020, 0, "online", 1, "opencode", "global", "host-b")])
        assert _ids_of(local_claimer._local_direct_engine_ids(), {2019, 2020}) == [2019, 2020]
    finally:
        _cleanup_runtimes()


def test_local_direct_empty_when_recognition_disabled(monkeypatch):
    monkeypatch.setattr(engine_select, "disable_recognize_local_engine", lambda cfg=None: True)
    try:
        _seed_runtimes([(2021, 0, "online", 1, "opencode", "global")])
        assert local_claimer._local_direct_engine_ids() == []
    finally:
        _cleanup_runtimes()
