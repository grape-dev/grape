"""bot 建单推荐限流命中：延后重投而不是丢弃（#13700 的丢单形态）。

被测契约：
1. 收件箱消费侧收到 ``BotOpenRateLimited`` 时把投递放回 pending（defer_claim），
   不走失败通道（finish_claim(ok=False) 几次即 dead，等于把洪水期的单丢掉）；
2. 延后不消耗 attempts——attempts 只数真实尝试，几次延后之后遇到真实失败仍应重试，
   不能被判 dead（本次复审 CS1-03 的交叉路径）；
3. 延后预算按墙钟算（RATE_LIMIT_DEFER_WINDOW_SECONDS），用尽后落可区分的终态
   ``dropped`` 而不是 consumed（复审 CS2-04），并留一条 event_skipped 台账；
4. 同一仓洪峰里被一起延后的投递有 0~10% 的确定性抖动，不整批同刻唤醒（CS4-08）。
"""
import json

from src.domains.runtime import webhook_inbox as wi
from src.domains.runtime.pipeline.event_pipeline import (
    BotOpenRateLimited, _BOT_OPEN_RECOMMEND_LIMIT, _BOT_OPEN_RECOMMEND_WINDOWS,
    _BOT_OPEN_RECOMMEND_WINDOW_SECONDS, _bot_open_recommend_retry_after,
    _bot_open_recommend_rate_limited,
)


def _item(**kw):
    base = {"id": "dlv-1", "repo_key": "gitcode:acme/demo",
            "event_header": "Issue Hook", "headers": json.dumps({}),
            "payload": "{}", "attempts": 0, "created_at": wi._now()}
    base.update(kw)
    return base


def _limited_exc(delay=12.5):
    return BotOpenRateLimited("gitcode:acme/demo", delay)


def test_limited_delivery_is_deferred_not_failed(monkeypatch):
    seen = {}
    monkeypatch.setattr(wi, "is_still_hosted", lambda repo_key: True)
    monkeypatch.setattr(wi, "finish_claim",
                        lambda iid, owner, ok, error="": seen.update(finish=(ok, error)))
    monkeypatch.setattr(wi, "drop_claim",
                        lambda *a, **kw: seen.update(drop=True))
    monkeypatch.setattr(wi, "defer_claim",
                        lambda iid, owner, delay, reason="": seen.update(
                            defer=(iid, owner, delay, reason)) or {"status": "deferred"})

    def _limited(*a, **kw):
        raise _limited_exc()

    out = wi._consume_one(_item(), "owner-1", pipeline=_limited)
    assert out["status"] == "deferred"
    assert "finish" not in seen, "限流不该走失败通道（会退避到 dead）"
    assert "drop" not in seen, "预算未用尽不该落丢弃终态"
    iid, owner, delay, reason = seen["defer"]
    assert (iid, owner, delay) == ("dlv-1", "owner-1", 12.5)
    assert "bot open recommend rate limited" in reason


def test_defer_budget_exhausted_falls_back_to_dropped_terminal_state(monkeypatch):
    seen = {}
    monkeypatch.setattr(wi, "is_still_hosted", lambda repo_key: True)
    monkeypatch.setattr(wi, "finish_claim",
                        lambda iid, owner, ok, error="": seen.update(finish=(ok, error)))
    monkeypatch.setattr(wi, "defer_claim", lambda *a, **kw: seen.update(defer=True))
    monkeypatch.setattr(wi, "drop_claim",
                        lambda iid, owner, reason="": seen.update(
                            drop=(iid, reason)) or {"status": wi.DROP_STATUS})
    monkeypatch.setattr(wi, "_rate_limit_drop_note", lambda *a, **kw: "dropped: limited")

    def _limited(*a, **kw):
        raise _limited_exc(5.0)

    old = {"id": "dlv-1", "created_at": "2026-01-01T00:00:00+00:00"}
    out = wi._consume_one(_item(**old), "owner-1", pipeline=_limited)
    assert out["status"] == wi.DROP_STATUS
    assert "defer" not in seen, "预算用尽后不再延后"
    assert "finish" not in seen, "丢弃不能记成 consumed 成功"
    assert seen["drop"][0] == "dlv-1" and seen["drop"][1].startswith("dropped:")


def test_defer_flag_only_passed_to_pipelines_that_accept_it(monkeypatch):
    got = {}

    def _full(body, headers, account="", repo_key_override="", replay=False,
              self_loop_clear_bypass=None, defer_rate_limited=False):
        got.update(defer=defer_rate_limited, repo=repo_key_override)

    def _narrow(body, headers, account="", repo_key_override=""):
        got.update(defer="absent", repo=repo_key_override)

    wi._launch_pipeline(_full, b"{}", {}, "acme/demo", "gitcode:acme/demo")
    assert got["defer"] is True
    wi._launch_pipeline(_narrow, b"{}", {}, "acme/demo", "gitcode:acme/demo")
    assert got["defer"] == "absent", "注入的窄签名 pipeline 不能被新参数打断"


def test_domain_facade_forwards_defer_flag():
    """域门面必须透传该参数，否则收件箱探测失败会静默退回「限流即丢弃」。"""
    import inspect

    from src.domains.runtime import public as runtime_public

    params = inspect.signature(runtime_public.run_pipeline).parameters
    assert "defer_rate_limited" in params


def test_retry_after_waits_for_oldest_slot_to_expire():
    repo = "gitcode:acme/window"
    _BOT_OPEN_RECOMMEND_WINDOWS.pop(repo, None)
    try:
        for _ in range(_BOT_OPEN_RECOMMEND_LIMIT):
            assert _bot_open_recommend_rate_limited(repo) is False
        assert _bot_open_recommend_rate_limited(repo) is True
        wait = _bot_open_recommend_retry_after(repo)
        assert 0.0 < wait <= _BOT_OPEN_RECOMMEND_WINDOW_SECONDS + 1.0
    finally:
        _BOT_OPEN_RECOMMEND_WINDOWS.pop(repo, None)


def test_jitter_is_bounded_and_deterministic():
    """抖动 0~10%、同投递可复算：同刻唤醒被错开，但不必引入随机源。"""
    same = wi._defer_jitter(60.0, "dlv-abc")
    assert same == wi._defer_jitter(60.0, "dlv-abc")
    assert 0.0 <= same <= 6.0
    spread = {round(wi._defer_jitter(60.0, f"dlv-{i}"), 3) for i in range(50)}
    assert len(spread) > 40, "50 条投递应散到不同唤醒点，而不是同一刻"
    assert wi._defer_jitter(0.0, "dlv-abc") == 0.0


def _sqlite_inbox(tmp_path, item_id="dlv-9", status="processing", attempts=0,
                  created_at=None, owner="owner-9"):
    import sqlite3

    from src.domains.runtime.schema_ddl import _WEBHOOK_INBOX_DDL

    conn = sqlite3.connect(tmp_path / "inbox.db")
    conn.execute(_WEBHOOK_INBOX_DDL)
    conn.execute(
        "INSERT INTO grape_t_webhook_inbox "
        "(id, repo_key, provider, delivery_id, event_header, payload, headers, status, "
        " attempts, max_attempts, next_attempt_at, last_error, created_at, updated_at, "
        " claim_owner) "
        "VALUES (?,'gitcode:acme/demo','gitcode','did-9','Issue Hook','{}','{}',"
        "?,?,5,'','',?,'',?)",
        (item_id, status, attempts, created_at or wi._now(), owner))
    conn.commit()
    return conn


def test_defer_claim_returns_row_to_pending_on_real_sql(monkeypatch, tmp_path):
    """defer_claim 必须真的把行放回 pending（否则延后重投等于丢单）。"""
    import threading

    conn = _sqlite_inbox(tmp_path)
    monkeypatch.setattr(wi, "db", conn)
    monkeypatch.setattr(wi, "db_lock", threading.Lock())

    out = wi.defer_claim("dlv-9", "owner-9", delay=17.0, reason="deferred: limited")
    assert out["status"] == "deferred"
    assert 17.0 <= out["retry_after"] <= 18.7, "延后时长应含 0~10% 抖动"

    row = conn.execute(
        "SELECT status, claim_owner, lease_expires_at, next_attempt_at, last_error, "
        "attempts FROM grape_t_webhook_inbox WHERE id='dlv-9'").fetchone()
    status, claim_owner, lease, next_at, note, attempts = row
    assert status == "pending" and claim_owner == "" and lease == ""
    assert attempts == 0, "延后不得消耗 attempts（判死预算）"
    assert next_at > wi._now(), f"next_attempt_at 未推迟: {next_at}"
    assert note.startswith("deferred: limited")

    # 延后期间不可认领；到点后重新被认领，并由下一次消费收口（延后重投闭环）
    assert wi.claim_next("owner-2") is None
    conn.execute("UPDATE grape_t_webhook_inbox SET next_attempt_at=? WHERE id='dlv-9'",
                 (wi._now(),))
    conn.commit()
    item2 = wi.claim_next("owner-2")
    assert item2 and item2["id"] == "dlv-9"
    assert item2["created_at"], "认领要带出入队时间，延后预算按墙钟算"
    monkeypatch.setattr(wi, "is_still_hosted", lambda repo_key: True)
    monkeypatch.setattr(wi, "defer_claim", lambda *a, **kw: {"status": "unexpected"})
    out2 = wi._consume_one(item2, "owner-2", pipeline=lambda *a, **kw: None)
    assert out2["status"] == "consumed"


def test_deferrals_do_not_eat_failure_budget_on_real_sql(monkeypatch, tmp_path):
    """延后 4 轮后再遇真实失败，必须还能重试（attempts 未被延后占用）。"""
    import threading

    conn = _sqlite_inbox(tmp_path)
    monkeypatch.setattr(wi, "db", conn)
    monkeypatch.setattr(wi, "db_lock", threading.Lock())

    for _ in range(4):
        assert wi.defer_claim("dlv-9", "owner-9", delay=1.0)["status"] == "deferred"
        conn.execute("UPDATE grape_t_webhook_inbox SET status='processing', "
                     "claim_owner='owner-9' WHERE id='dlv-9'")
        conn.commit()

    out = wi.finish_claim("dlv-9", "owner-9", ok=False, error="boom")
    assert out["status"] == "failed", "延后轮数不该把真实失败推到 dead"
    assert out["attempts"] == 1


def test_drop_claim_sets_distinct_terminal_state_on_real_sql(monkeypatch, tmp_path):
    import threading

    conn = _sqlite_inbox(tmp_path)
    monkeypatch.setattr(wi, "db", conn)
    monkeypatch.setattr(wi, "db_lock", threading.Lock())

    out = wi.drop_claim("dlv-9", "owner-9", reason="dropped: limited")
    assert out["status"] == wi.DROP_STATUS
    row = conn.execute(
        "SELECT status, claim_owner, lease_expires_at, finished_at, last_error "
        "FROM grape_t_webhook_inbox WHERE id='dlv-9'").fetchone()
    assert row[0] == wi.DROP_STATUS and row[1] == "" and row[2] == ""
    assert row[3], "终态要写 finished_at，否则清理段打不中"
    assert row[4].startswith("dropped:")
    assert wi.claim_next("owner-2") is None, "丢弃行不能再被认领"


def test_purge_covers_dropped_status(monkeypatch):
    """新终态必须有清理路径，否则无界增长只是换了个行数（A7）。"""
    seen = []
    monkeypatch.setattr(wi, "_purge_segment",
                        lambda table, where, params, archive=False: seen.append(
                            (where, tuple(params), archive)) or 0)
    monkeypatch.setattr(wi, "ensure_webhook_inbox_archive_table", lambda: True)
    try:
        wi.purge_finished()
    except Exception:
        # 归档表保留段走真库，测试环境可能不可用；只要主表段被枚举到即可
        pass
    assert any(wi.DROP_STATUS in str(p) for w, p, _a in seen), f"purge 未覆盖 dropped: {seen}"
    assert any(a for _w, _p, a in seen if wi.DROP_STATUS in str(_p)), "dropped 应归档而非直接删"