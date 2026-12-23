"""Issue #5302 子项：状态变更型投递的创建语义补判 + 状态变更族回声守卫。

背景：部分 VCS 方言把「新建 issue」表达成状态迁移（action=status_changed），归一化只
落到默认的 issue_updated，绕过 issue_opened 的创建分支（建卡 + 场景推荐），新单因此
拿不到场景绑定；同时 bot 关单/改状态的回投事件只被评论族的自循环守卫覆盖，会再派一轮。

覆盖：
1. 首次出现 + open + 窗口内 → 提级为 issue_opened，并改写 evt["type"]；
2. 该 issue 已有卡片行 → 不提级（老单状态变更不误判）；
3. 超出时间窗 → 不提级；
4. 未来时间戳（时钟漂移）→ 不提级；
5. 非 status_changed 动作 → 不提级；
6. state 非 open → 不提级；
7. created_at 缺失或不可解析 → 不提级（fail-open 到原分支）；
8. 真实方言归一化后的扁平 status_changed 载荷仍能命中提级；
9. 结果计数：promoted / probe_failed 两个 outcome 都可观察；
10. 自循环守卫判定：覆盖评论族与状态变更族，issue_opened 放行；
11. 三处守卫入口（路径 A / 路径 B / handler fallback）共用同一事件集合。
"""
from datetime import datetime, timedelta, timezone

from src.domains.runtime.pipeline import event_pipeline as ep
from src.domains.runtime.vcs.dialects import GitHubDialect
from src.kernel.self_loop_guard import SELF_LOOP_EVENT_TYPES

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


def _patch_card_probe_error(monkeypatch) -> None:
    import src.domains.runtime.public as pub

    def _boom(name, params):
        raise RuntimeError("probe unavailable")

    monkeypatch.setattr(pub, "read_one_any", _boom, raising=False)


def _counter_value(registry, outcome: str):
    return registry.get_sample_value("grape_issue_entry_check_total", {"outcome": outcome}) or 0.0


def test_new_issue_is_promoted_to_opened(monkeypatch):
    _patch_card_exists(monkeypatch, False)
    evt = _evt()
    assert ep._promote_status_changed_new_issue(evt, RK) is True
    assert evt["type"] == "issue_opened"
    assert evt.get("_promoted_from_status_changed") is True


def test_existing_card_is_not_promoted(monkeypatch):
    _patch_card_exists(monkeypatch, True)
    evt = _evt()
    assert ep._promote_status_changed_new_issue(evt, RK) is False
    assert evt["type"] == "issue_updated"
    assert "_promoted_from_status_changed" not in evt


def test_out_of_window_is_not_promoted(monkeypatch):
    _patch_card_exists(monkeypatch, False)
    evt = _evt(created=_iso(-ep._STATUS_CHANGED_NEW_ISSUE_WINDOW_SEC - 60))
    assert ep._promote_status_changed_new_issue(evt, RK) is False
    assert evt["type"] == "issue_updated"


def test_future_timestamp_is_not_promoted(monkeypatch):
    _patch_card_exists(monkeypatch, False)
    evt = _evt(created=_iso(3600))
    assert ep._promote_status_changed_new_issue(evt, RK) is False


def test_non_status_changed_action_is_not_promoted(monkeypatch):
    _patch_card_exists(monkeypatch, False)
    assert ep._promote_status_changed_new_issue(_evt(action="edited"), RK) is False


def test_closed_state_is_not_promoted(monkeypatch):
    _patch_card_exists(monkeypatch, False)
    assert ep._promote_status_changed_new_issue(_evt(state="closed"), RK) is False


def test_missing_or_bad_created_at_is_not_promoted(monkeypatch):
    _patch_card_exists(monkeypatch, False)
    for created in ("", "not-a-timestamp"):
        evt = _evt()
        evt["payload"]["issue"]["created_at"] = created
        assert ep._promote_status_changed_new_issue(evt, RK) is False


def test_normalized_flat_payload_still_hits_promotion(monkeypatch):
    """真实方言归一化 → 补判：防止归一化字段改名让补判静默失效。"""
    _patch_card_exists(monkeypatch, False)
    payload = {
        "action": "status_changed",
        "issue": {"number": 42, "state": "open", "created_at": _iso()},
        "repository": {"full_name": "example-org/demo"},
        "sender": {"login": "someone"},
    }
    evt = GitHubDialect().normalize(payload, "issues", "github")
    assert evt["type"] == "issue_updated", "flat status_changed must normalize to issue_updated"
    assert evt.get("payload") is payload, "normalize must carry the payload through"
    assert ep._promote_status_changed_new_issue(evt, RK) is True
    assert evt["type"] == "issue_opened"


def test_promotion_outcome_is_counted(monkeypatch):
    from prometheus_client import CollectorRegistry

    from src.kernel import issue_entry_metrics

    registry = CollectorRegistry()
    issue_entry_metrics.install(registry)
    _patch_card_exists(monkeypatch, False)
    before = _counter_value(registry, issue_entry_metrics.OUTCOME_PROMOTED)
    ep._promote_status_changed_new_issue(_evt(), RK)
    assert _counter_value(registry, issue_entry_metrics.OUTCOME_PROMOTED) == before + 1


def test_probe_failure_outcome_is_counted(monkeypatch):
    from prometheus_client import CollectorRegistry

    from src.kernel import issue_entry_metrics

    registry = CollectorRegistry()
    issue_entry_metrics.install(registry)
    _patch_card_probe_error(monkeypatch)
    before = _counter_value(registry, issue_entry_metrics.OUTCOME_PROBE_FAILED)
    evt = _evt()
    assert ep._promote_status_changed_new_issue(evt, RK) is False
    assert evt["type"] == "issue_updated"
    assert _counter_value(registry, issue_entry_metrics.OUTCOME_PROBE_FAILED) == before + 1


def test_self_loop_guard_decision_covers_status_change_family():
    for event_type in ("issue_comment", "note_hook_pr", "issue_updated", "issue_closed"):
        assert ep._should_skip_self_loop(event_type, True) is True
    for event_type in ("issue_opened", "push", "pull_request_merged"):
        assert ep._should_skip_self_loop(event_type, True) is False
    assert ep._should_skip_self_loop("issue_updated", False) is False


def test_all_self_loop_entries_share_one_event_set():
    assert SELF_LOOP_EVENT_TYPES == frozenset(
        {"issue_comment", "note_hook_pr", "issue_updated", "issue_closed"}
    )
    assert "issue_opened" not in SELF_LOOP_EVENT_TYPES


def test_self_loop_skip_record_is_written(monkeypatch):
    """跳过副作用的行为覆盖：日志之外必须落 event_skipped(reason=self_loop)。"""
    calls = []
    import src.domains.runtime.event_store as store

    monkeypatch.setattr(
        store, "append_skipped_event",
        lambda *a, **k: calls.append((a, k)), raising=False,
    )
    ep._record_self_loop_skip(RK, "issue_closed", "grapedev-bot", "#42")
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[:4] == (RK, "issue_closed", "self_loop", "grapedev-bot")
    assert kwargs.get("issue_id") == "#42"
