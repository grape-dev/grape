import os
import sys
import threading
import time

sys.path.insert(0, os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..")))

from src.domains.runtime.routes import issues as rt

_READERS = 8
_READ_DELAY = 0.05
_PARALLEL_RATIO = 0.7

_MINE_DEFAULTS = dict(status="", repo_key="", sort_order="desc", mode="default",
                      created_by_me="", assignees="", creators="", statuses="",
                      scene_id="", q="")


def _stub_reads(monkeypatch):
    import src.domains.runtime.issues_center as ic

    monkeypatch.setattr(ic, "_query_tasks", lambda *a, **k: [])
    monkeypatch.setattr(rt, "_count_issues", lambda *a, **k: 0)


def _call_mine():
    kwargs = dict(_MINE_DEFAULTS)
    kwargs.update(page=1, per_page=20)
    return rt.my_issues(user={"id": "u7401", "org_id": 7401}, **kwargs)


def test_mine_parallel_beats_serial_without_db_lock(monkeypatch):
    _stub_reads(monkeypatch)
    import src.domains.mgmt.user.org_db as org_db

    calls = []

    def _slow_personal_flag(org_id):
        calls.append(str(org_id))
        time.sleep(_READ_DELAY)
        return False

    monkeypatch.setattr(org_db, "_read_personal_flag", _slow_personal_flag)

    start = time.perf_counter()
    for _ in range(_READERS):
        _call_mine()
    serial = time.perf_counter() - start
    assert len(calls) == _READERS, "mine 未走只读组织判定通道"

    calls.clear()
    errors = []

    def _request():
        try:
            _call_mine()
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=_request) for _ in range(_READERS)]
    start = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    parallel = time.perf_counter() - start

    assert not errors, errors
    assert len(calls) == _READERS
    assert parallel < _PARALLEL_RATIO * serial, (
        f"mine 并发读被串行化：并发 {parallel:.3f}s / 串行 {serial:.3f}s "
        f">= {_PARALLEL_RATIO:.1f}")

def test_identity_read_skips_process_db_lock():
    import src.domains.runtime.issues_center as ic
    from src.kernel.session_manager import db_lock

    held = threading.Event()
    release = threading.Event()

    def _holder():
        with db_lock:
            held.set()
            release.wait(5)

    t = threading.Thread(target=_holder, daemon=True)
    t.start()
    assert held.wait(5), "未能先占住 db_lock"
    try:
        start = time.perf_counter()
        login = ic._get_gitcode_user_by_user_id("u7401", read_only=True)
        elapsed = time.perf_counter() - start
    finally:
        release.set()
        t.join(5)

    assert login == "", "无身份行的用户应回落空串"
    assert elapsed < 1.0, (
        f"身份关联读在他人持有 db_lock 时被阻塞 {elapsed:.3f}s，未走免锁通道")
