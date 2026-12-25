"""Issue #7401 / PR !1929 验收：/api/issues/mine 并发 8 次 < 0.7 × 串行。

mine 的组织个人标记判定原先走 ``is_org_personal``（进程级 ``db_lock``）：长事务
持锁时请求线程在该点上排队，8 个并发请求退化成串行。请求读路径改走
``is_org_personal_read`` 的免锁只读通道后，同一读点应能重叠。

用例把组织判定读点替换为固定耗时：串行基线为 N × 耗时；并发若仍持进程级锁，耗时会
重新逼近串行，比值 ≥ 0.7 即红色。

身份/凭据关联读（``_get_gitcode_user_by_user_id``）在用例中保持真实调用——它是
另一处曾取进程级 ``db_lock`` 的串行点，下面用「锁被他人持有」的确定性用例单独
守住该调用不触锁。
"""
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
    """分离出组织判定读点：其余查询返回空集，耗时只由读点决定。"""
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
        except BaseException as e:  # noqa: BLE001 - 线程内失败回主线程断言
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
    """身份/凭据关联读不得触碰进程级 db_lock：锁被他人持有时仍能快速返回。"""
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
