"""Issue #5302 子项：状态变更型投递的创建语义补判 + 状态变更族回声守卫。

背景：部分 VCS 方言把「新建 issue」表达成状态迁移（action=status_changed），归一化只
落到默认的 issue_updated，绕过 issue_opened 的创建分支（建卡 + 场景推荐），新单因此
拿不到场景绑定；同时 bot 关单/改状态的回投事件只被评论族的自循环守卫覆盖，会再派一轮。

覆盖：
1. 首次出现 + open + 窗口内 → 提级为 issue_opened，并打提级标记；
2. 该 issue 已有卡片行 → 保持 issue_updated（老单状态变更不误判）；
3. 超出时间窗 → 保持；
4. 未来时间戳（时钟漂移）→ 保持；
5. 非 status_changed 动作 → 保持；
6. state 非 open → 保持；
7. created_at 缺失或不可解析 → 保持（fail-open 到原分支）；
8. 提级计数进 grape_issue_entry_promoted_total{reason}；
9. 自循环守卫覆盖 issue_updated / issue_closed，且不把 issue_opened 纳入拦截。
"""
from datetime import datetime, timedelta, timezone

from src.domains.runtime.pipeline import event_pipeline as ep

RK = "gitcode:example-org/demo"


def _iso(delta_seconds: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_seconds)).isoformat().replace("+00:00", "Z")


def _evt(action="status_changed", state="open", number=42, created=None):
    return {
        "type": "issue_updated",
        "payload": {
            "action": action,
            "issue": {
                "number": number,
                "state": state,
                "created_at": _iso() if created is None else created,
            },
            "sender": {"login": "someone"},
        },
    }


def _patch_card_exists(monkeypatch, exists: bool) -> None:
    import src.domains.runtime.public as pub

    monkeypatch.setattr(pub, "read_one_any", lambda name, params: exists, raising=False)


def test_new_issue_is_promoted_to_opened(monkeypatch):
    _patch_card_exists(monkeypatch, False)
    evt = _evt()
    event_type, out = ep._promote_status_changed_new_issue(evt, RK, "issue_updated")
    assert event_type == "issue_opened"
    assert out["type"] == "issue_opened"
    assert out.get("_promoted_from_status_changed") is True


def test_existing_card_keeps_updated(monkeypatch):
    _patch_card_exists(monkeypatch, True)
    evt = _evt()
    event_type, out = ep._promote_status_changed_new_issue(evt, RK, "issue_updated")
    assert event_type == "issue_updated"
    assert "type" in out and out["type"] == "issue_updated"


def test_out_of_window_keeps_updated(monkeypatch):
    _patch_card_exists(monkeypatch, False)
    evt = _evt(created=_iso(-ep._STATUS_CHANGED_NEW_ISSUE_WINDOW_SEC - 60))
    event_type, _ = ep._promote_status_changed_new_issue(evt, RK, "issue_updated")
    assert event_type == "issue_updated"


def test_future_timestamp_keeps_updated(monkeypatch):
    _patch_card_exists(monkeypatch, False)
    evt = _evt(created=_iso(3600))
    event_type, _ = ep._promote_status_changed_new_issue(evt, RK, "issue_updated")
    assert event_type == "issue_updated"


def test_non_status_changed_action_keeps_updated(monkeypatch):
    _patch_card_exists(monkeypatch, False)
    evt = _evt(action="edited")
    event_type, _ = ep._promote_status_changed_new_issue(evt, RK, "issue_updated")
    assert event_type == "issue_updated"


def test_closed_state_keeps_updated(monkeypatch):
    _patch_card_exists(monkeypatch, False)
    evt = _evt(state="closed")
    event_type, _ = ep._promote_status_changed_new_issue(evt, RK, "issue_updated")
    assert event_type == "issue_updated"


def test_missing_or_bad_created_at_keeps_updated(monkeypatch):
    _patch_card_exists(monkeypatch, False)
    for created in ("", "not-a-timestamp"):
        evt = _evt()
        evt["payload"]["issue"]["created_at"] = created
        event_type, _ = ep._promote_status_changed_new_issue(evt, RK, "issue_updated")
        assert event_type == "issue_updated"


def test_promote_is_counted(monkeypatch):
    from prometheus_client import CollectorRegistry

    from src.kernel import issue_entry_metrics

    registry = CollectorRegistry()
    issue_entry_metrics.install(registry)
    _patch_card_exists(monkeypatch, False)
    before = registry.get_sample_value(
        "grape_issue_entry_promoted_total",
        {"reason": "status_changed_new_issue"},
    ) or 0.0
    ep._promote_status_changed_new_issue(_evt(), RK, "issue_updated")
    after = registry.get_sample_value(
        "grape_issue_entry_promoted_total",
        {"reason": "status_changed_new_issue"},
    )
    assert after == before + 1


def test_self_loop_guard_covers_status_change_family():
    import inspect

    src = inspect.getsource(ep.run_pipeline)
    gates = [line for line in src.splitlines() if "event_type in (" in line and "issue_closed" in line]
    assert gates, "self-loop guard must cover issue_closed in run_pipeline"
    gate = gates[0]
    for expected in ("issue_comment", "note_hook_pr", "issue_updated", "issue_closed"):
        assert expected in gate, f"{expected} must be covered by the self-loop guard"
    assert "issue_opened" not in gate, "bot-created issues must still reach scene recommendation"