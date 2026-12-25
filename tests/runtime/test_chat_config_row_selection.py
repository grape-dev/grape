import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock, get_chat_config

R_OK = 9401
R_GONE = 9499
UID = 94001
UID2 = 94002


def _reset_engine_cache():
    try:
        from src.domains.runtime.engine import engine_select
        engine_select._resolve_local_cache.clear()
    except Exception:
        pass


def _snapshot_runtime_ids():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM agent_runtimes")
        return {r[0] for r in c.fetchall()}


def _restore_runtimes(snapshot):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM agent_runtimes")
        for (rid,) in c.fetchall():
            if rid not in snapshot:
                c.execute("DELETE FROM agent_runtimes WHERE id=?", (rid,))
        db.commit()


def _seed_engine():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (R_OK,))
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes "
            "(id, credential_id, name, installed, healthy, status, scope, owner_id, last_seen_at) "
            "VALUES (?,?,?,1,1,?,?,?,datetime('now'))",
            (R_OK, 0, "hermes", "online", "global", ""))
        db.commit()


def _row(uid, row_id, runtime_id, last_active, skill="chat"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO chat_agent_session "
            "(id, user_id, repo_key, runtime_id, skill, skill_id, created_at, last_active_at) "
            "VALUES (?,?,?,?,?,?,datetime('now'),?)",
            (row_id, uid, "", runtime_id, skill, 0, last_active))
        db.commit()


def _clean(uid=UID):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM chat_agent_session WHERE user_id=?", (uid,))
        db.commit()


def _clean_engine():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (R_OK,))
        db.commit()



def test_canonical_row_wins_over_lexicographically_smaller_legacy():
    _snap = _snapshot_runtime_ids(); _seed_engine(); _clean()
    _row(UID, "sess-cfg-1", 0, "2026-08-30 01:11:38")
    _row(UID, f"sess-cfg-{UID}", R_OK, "2026-10-17 21:29:23")
    try:
        cfg = get_chat_config(UID)
        assert cfg["runtime_id"] == R_OK, f"应读到写路径那一行，实际 {cfg}"
        assert cfg["backend"] == "hermes", f"引擎名应为 hermes，实际 {cfg}"
    finally:
        _clean(); _clean_engine(); _restore_runtimes(_snap); _reset_engine_cache()


def test_canonical_row_wins_even_if_legacy_row_is_more_recent():
    _snap = _snapshot_runtime_ids(); _seed_engine(); _clean()
    _row(UID, "sess-cfg-77701", 0, "2026-10-18 09:00:00")
    _row(UID, f"sess-cfg-{UID}", R_OK, "2026-10-01 09:00:00")
    try:
        cfg = get_chat_config(UID)
        assert cfg["runtime_id"] == R_OK, f"写路径行应优先于更晚活跃的遗留行，实际 {cfg}"
    finally:
        _clean(); _clean_engine(); _restore_runtimes(_snap); _reset_engine_cache()



def test_legacy_row_used_when_canonical_missing_most_recent_first():
    _snap = _snapshot_runtime_ids(); _seed_engine(); _clean()
    _row(UID, "sess-cfg-90001", 0, "2026-09-01 10:00:00")
    _row(UID, "sess-cfg-90002", R_OK, "2026-10-14 11:40:29")
    try:
        cfg = get_chat_config(UID)
        assert cfg["runtime_id"] == R_OK, f"应读到最近活跃的遗留行，实际 {cfg}"
    finally:
        _clean(); _clean_engine(); _restore_runtimes(_snap); _reset_engine_cache()


def test_unusable_canonical_row_does_not_downgrade_usable_legacy():
    _snap = _snapshot_runtime_ids(); _seed_engine(); _clean()
    _row(UID2, f"sess-cfg-{UID2}", R_GONE, "2026-10-17 21:29:23")
    _row(UID2, "sess-cfg-80001", R_OK, "2026-10-14 11:40:29")
    try:
        cfg = get_chat_config(UID2)
        assert cfg["runtime_id"] == R_OK, f"应退回可用的遗留行而不是降级，实际 {cfg}"
    finally:
        _clean(UID2); _clean_engine(); _restore_runtimes(_snap); _reset_engine_cache()



def test_all_candidates_unusable_keeps_existing_fallback():
    _snap = _snapshot_runtime_ids(); _clean(UID2)
    _row(UID2, f"sess-cfg-{UID2}", R_GONE, "2026-10-17 21:29:23")
    _row(UID2, "sess-cfg-80002", R_GONE, "2026-10-14 11:40:29")
    try:
        cfg = get_chat_config(UID2)
        assert cfg["runtime_id"] != R_GONE, f"不应再把幽灵引擎当配置返回，实际 {cfg}"
    finally:
        _clean(UID2); _restore_runtimes(_snap); _reset_engine_cache()


def test_cross_space_row_belonging_to_other_user_is_not_picked():
    _snap = _snapshot_runtime_ids(); _seed_engine(); _clean(UID); _clean(UID2)
    _row(UID, f"sess-cfg-{UID2}", R_OK, "2026-10-17 09:00:00", skill="skill_someone_else")
    _row(UID2, "sess-cfg-77001", R_OK, "2026-10-14 09:00:00")
    try:
        cfg = get_chat_config(UID2)
        assert cfg["skill"] != "skill_someone_else", \
            f"不得读到别人的配置行（拿到了别人的技能），实际 {cfg}"
    finally:
        _clean(UID); _clean(UID2); _clean_engine(); _restore_runtimes(_snap); _reset_engine_cache()


def test_no_rows_still_materializes_default():
    _snap = _snapshot_runtime_ids(); _clean(UID2)
    try:
        cfg = get_chat_config(UID2)
        assert "runtime_id" in cfg and "backend" in cfg, f"返回结构应保持，实际 {cfg}"
    finally:
        _clean(UID2); _restore_runtimes(_snap); _reset_engine_cache()
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM chat_agent_session WHERE id=?", (f"sess-cfg-{UID2}",))
            db.commit()



R_SBX = 9477
SBX_NAME = "hermes:t6c2e5520-7c32-469d-956a-137f40a12bf0:e2e-claim-88b:13829b68-d653-483b-9c85-d0537febbe1f"
SBX_UID_STR = "baf4cd77-8870-5881-ab97-f0df0ace34ee"


def _seed_sandbox_engine():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (R_SBX,))
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes "
            "(id, credential_id, name, installed, healthy, status, scope, owner_id, last_seen_at, engine_uid) "
            "VALUES (?,?,?,1,1,?,?,?,datetime('now'),?)",
            (R_SBX, 16, SBX_NAME, "online", "user", "", SBX_UID_STR))
        db.commit()


def _clean_sandbox_engine():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (R_SBX,))
        db.commit()


def _row_uid(uid, row_id, runtime_id, engine_uid, last_active):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO chat_agent_session "
            "(id, user_id, repo_key, runtime_id, skill, skill_id, created_at, last_active_at, engine_uid) "
            "VALUES (?,?,?,?,?,?,datetime('now'),?,?)",
            (row_id, uid, "", runtime_id, "chat", 0, last_active, engine_uid))
        db.commit()


def test_sandbox_four_part_name_via_uid_is_usable():
    _snap = _snapshot_runtime_ids(); _seed_sandbox_engine(); _clean(UID)
    _row_uid(UID, f"sess-cfg-{UID}", R_SBX, SBX_UID_STR, "2026-11-24 23:00:00")
    try:
        from src.kernel.session_manager import _chat_config_row_engine
        name, usable, _reason, _rid = _chat_config_row_engine(R_SBX, SBX_UID_STR)
        assert usable is True, f"沙箱四段名引擎不得判幽灵：name={name}"
        assert name == SBX_NAME, f"回显应为四段名原样，实际 {name!r}"
        cfg = get_chat_config(UID)
        assert cfg.get("runtime_id") == R_SBX, f"配置读不回沙箱引擎（降级了），实际 {cfg}"
    finally:
        _clean(UID); _clean_sandbox_engine(); _restore_runtimes(_snap); _reset_engine_cache()


def test_sandbox_four_part_name_via_runtime_id_is_usable():
    _snap = _snapshot_runtime_ids(); _seed_sandbox_engine(); _clean(UID)
    _row_uid(UID, f"sess-cfg-{UID}", R_SBX, "", "2026-11-24 23:00:00")
    try:
        from src.kernel.session_manager import _chat_config_row_engine
        name, usable, _reason, _rid = _chat_config_row_engine(R_SBX, "")
        assert usable is True and name == SBX_NAME
    finally:
        _clean(UID); _clean_sandbox_engine(); _restore_runtimes(_snap); _reset_engine_cache()


def test_garbage_colon_name_still_rejected():
    from src.kernel.session_manager import _known_runtime_row_name
    assert _known_runtime_row_name("default:x") is False
    assert _known_runtime_row_name("hermes:tpl") is False
    assert _known_runtime_row_name("hermes:tpl:prov") is False
    assert _known_runtime_row_name("hermes:tpl:prov:notnum") is False
    assert _known_runtime_row_name("ghost:tpl:prov:1") is False
    assert _known_runtime_row_name("hermes:t6c2e5520-7c32-469d-956a-137f40a12bf0:e2e-claim-88b:13829b68-d653-483b-9c85-d0537febbe1f") is True
    assert _known_runtime_row_name("hermes:hermes-git-a--5g:e2e-claim-88b:3") is True
    assert _known_runtime_row_name("") is False
    assert _known_runtime_row_name("hermes") is True
