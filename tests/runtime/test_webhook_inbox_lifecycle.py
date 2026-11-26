"""收件箱消费期语义（对齐 PR #1854）：托管复验 / 租约续期 / 完成行清理。

三条不变量（都出自 PR #1854 的实现，我们在通用 inbox 上做）：
1. 投递入队后、消费前仓库若被解除托管 → 不再执行（托管=授权，撤销要生效）；
2. 流水线时长可能远超租约（300s）→ 消费期间必须续租，否则第二个 worker 会重复认领；
3. 已完成（consumed）行 24h 后清理、dead 行 7 天后清理；pending/failed 永不清。
"""
import asyncio
import json
import time

import pytest

from src.domains.runtime import webhook_inbox as wi


def _item(**kw):
    base = {"id": 7, "repo_key": "gitlab:account-a/demo", "headers": json.dumps({"x-gitlab-event": "Push Hook"}),
            "payload": "{}", "attempts": 0}
    base.update(kw)
    return base


def test_unhosted_delivery_is_skipped_without_running(monkeypatch):
    calls = {"pipeline": 0, "finish": []}
    monkeypatch.setattr(wi, "is_still_hosted", lambda repo_key: False)
    monkeypatch.setattr(wi, "finish_claim",
                        lambda iid, owner, ok, error="": calls["finish"].append((iid, ok, error)) or {"status": "consumed"})

    def _pipeline(*a, **kw):
        calls["pipeline"] += 1

    wi._consume_one(_item(), "owner-1", pipeline=_pipeline)
    assert calls["pipeline"] == 0
    assert calls["finish"] == [(7, True, "unhosted: skipped")]


def test_hosted_delivery_runs_and_is_consumed(monkeypatch):
    seen = {}
    monkeypatch.setattr(wi, "is_still_hosted", lambda repo_key: True)
    monkeypatch.setattr(wi, "finish_claim",
                        lambda iid, owner, ok, error="": seen.update(ok=ok, error=error) or {"status": "consumed"})

    def _pipeline(body, headers, account="", repo_key_override=""):
        seen.update(account=account, repo=repo_key_override, headers=headers)

    wi._consume_one(_item(), "owner-1", pipeline=_pipeline)
    assert seen["ok"] is True and seen["error"] == ""
    assert seen["account"] == "account-a/demo" and seen["repo"] == "gitlab:account-a/demo"
    assert seen["headers"] == {"x-gitlab-event": "Push Hook"}


def test_pipeline_failure_marks_retry(monkeypatch):
    seen = {}
    monkeypatch.setattr(wi, "is_still_hosted", lambda repo_key: True)
    monkeypatch.setattr(wi, "finish_claim",
                        lambda iid, owner, ok, error="": seen.update(ok=ok, error=error) or {"status": "failed"})

    def _boom(*a, **kw):
        raise RuntimeError("pipeline exploded")

    wi._consume_one(_item(), "owner-1", pipeline=_boom)
    assert seen["ok"] is False and "pipeline exploded" in seen["error"]


def test_hosting_recheck_fails_open_when_contract_unavailable(monkeypatch):
    """GSB 不可用时不能把整批投递卡死：按托管处理（fail-open）。"""
    import src.kernel.gsb.provider as gsb

    def _boom(_name):
        raise RuntimeError("gsb down")

    monkeypatch.setattr(gsb, "get_service", _boom)
    assert wi.is_still_hosted("gitlab:account-a/demo") is True


def test_hosting_recheck_reports_unmanaged(monkeypatch):
    import src.kernel.gsb.provider as gsb

    class _Svc:
        def get_repo_webhook_config(self, repo_key):
            return {}

    monkeypatch.setattr(gsb, "get_service", lambda _name: _Svc())
    assert wi.is_still_hosted("gitlab:account-a/demo") is False


def test_lease_is_renewed_during_long_pipeline(monkeypatch):
    renewals = []
    monkeypatch.setattr(wi, "renew_claim", lambda iid, owner: renewals.append(iid) or True)
    monkeypatch.setattr(wi, "is_still_hosted", lambda repo_key: True)
    monkeypatch.setattr(wi, "finish_claim",
                        lambda iid, owner, ok, error="": {"status": "consumed"})

    def _slow_pipeline(*a, **kw):
        time.sleep(0.35)

    result = asyncio.run(wi._run_with_lease(_item(), "owner-1", pipeline=_slow_pipeline,
                                            renew_interval=0.05))
    assert result["status"] == "consumed"
    assert len(renewals) >= 2, f"租约未在长任务期间续期: {renewals}"


def test_lease_lost_stops_renewing(monkeypatch):
    state = {"n": 0}

    def _renew(iid, owner):
        state["n"] += 1
        return False

    monkeypatch.setattr(wi, "renew_claim", _renew)
    monkeypatch.setattr(wi, "is_still_hosted", lambda repo_key: True)
    monkeypatch.setattr(wi, "finish_claim",
                        lambda iid, owner, ok, error="": {"status": "lost"})

    asyncio.run(wi._run_with_lease(_item(), "owner-1",
                                   pipeline=lambda *a, **kw: time.sleep(0.2),
                                   renew_interval=0.05))
    assert state["n"] == 1, "租约丢失后应停止续租（避免覆盖别人的执行）"


class _FakeCursor:
    def __init__(self, log):
        self.log = log
        self.rowcount = 0

    def execute(self, sql, params=None):
        self.log.append((" ".join(str(sql).split()), params))
        self.rowcount = 3 if "status='consumed'" in sql else 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _old(days: float = 0, hours: float = 0) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(days=days, hours=hours)).isoformat()


def _inbox_conn(tmp_path):
    """临时 sqlite 库：清扫口径必须在真实 SQL 上验证（批量 select→delete 分页）。"""
    import sqlite3
    from src.domains.runtime.schema_ddl import (
        _WEBHOOK_INBOX_DDL, _WEBHOOK_INBOX_ARCHIVE_DDL,
    )
    conn = sqlite3.connect(tmp_path / "inbox.db")
    conn.execute(_WEBHOOK_INBOX_DDL)
    conn.execute(_WEBHOOK_INBOX_ARCHIVE_DDL)
    return conn


def _insert_inbox_rows(conn):
    rows = [
        # (id, status, finished_at, created_at, updated_at)
        ("c-old", "consumed", _old(hours=48), _old(hours=48), _old(hours=48)),
        ("c-new", "consumed", _old(hours=1), _old(hours=1), _old(hours=1)),
        ("d-old", "dead", "", _old(days=10), _old(days=10)),
        ("p-fresh", "pending", "", _old(hours=1), _old(hours=1)),
        ("p-stale", "pending", "", _old(days=40), _old(days=40)),
        ("o-old", wi.FAILURE_PLACEHOLDER_STATUS, "", _old(days=10), _old(days=10)),
        ("o-fresh", wi.FAILURE_PLACEHOLDER_STATUS, "", _old(hours=1), _old(hours=1)),
    ]
    for _id, status, finished, created, updated in rows:
        conn.execute(
            "INSERT INTO grape_t_webhook_inbox "
            "(id, repo_key, provider, delivery_id, event_header, payload, headers, status, "
            " attempts, max_attempts, next_attempt_at, last_error, created_at, updated_at, "
            " finished_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_id, "gitcode:acme/purge", "gitcode", f"did-{_id}", "push", "{}", "{}",
             status, 0, 5, "", "", created, updated, finished))
    conn.commit()


def _remaining(conn) -> set:
    return {r[0] for r in conn.execute("SELECT id FROM grape_t_webhook_inbox").fetchall()}


def test_purge_only_touches_consumed_dead_and_orphans(monkeypatch, tmp_path):
    """清扫口径（A7/#4458）：consumed/dead/超期 pending/超期 5xx 占位行才清，其余保活。

    分段实现（每批 SELECT→DELETE、段间释放锁）后，原「假 DB」无法验证分页，
    这里改用真实 sqlite：既能断言计数，也能断言「谁被留下」。
    """
    import threading

    conn = _inbox_conn(tmp_path)
    _insert_inbox_rows(conn)
    monkeypatch.setattr(wi, "db", conn)
    monkeypatch.setattr(wi, "db_lock", threading.Lock())

    out = wi.purge_finished()
    assert out["consumed"] == 1, "只清超过 24h 的 consumed 行"
    assert out["dead"] == 1, "dead 行超过 7 天才清"
    assert out["stale_pending"] == 1, "超期 30 天的 pending 搬进归档表"
    assert out["orphan_5xx"] == 1, "5xx 占位行同样要有界（按 dead 同口径）"

    left = _remaining(conn)
    assert left == {"c-new", "p-fresh", "o-fresh"}, left
    # 归档表承接（A7：先搬再删，保留现场）
    archived = {r[0] for r in conn.execute(
        "SELECT delivery_id FROM grape_t_webhook_inbox_archive").fetchall()}
    assert {"did-d-old", "did-p-stale", "did-o-old"} <= archived, archived


def test_finish_claim_success_keeps_note():
    """成功路径也要把 note 落 last_error（如 unhosted: skipped），否则无从追溯。"""
    import inspect

    src = inspect.getsource(wi.finish_claim)
    assert 'status=\'consumed\'' in src
    assert "last_error=?" in src, "consumed 分支必须写 note，而不是恒清空"