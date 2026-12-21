"""Issue #7632 复审整改的回归用例（本轮 QA/架构守护发现项）。

覆盖：
- A13：失败对账三态进入 `webhook_metrics` 枚举（不再折成 ``other``）；GitLab hooks
  出站带 ``external_call_span`` client span。
- CS7-10：冷却「判定 + 占位」原子化——同仓第二个并发失败出口直接 ``cooled``，
  且「不冷却」的结论会归还占位，不会把后续令牌重试挡在窗外。
- CS1-14：三态解析共用 `src.kernel.hook_lookup.pick_hook_id`（四家 finder 同口径）。
"""

from unittest.mock import patch

import pytest

from src.kernel.hook_lookup import HookLookupUncertain, pick_hook_id


# ---------------------------------------------------------------- CS1-14 共享契约
class TestSharedHookLookupContract:

    def test_non_list_payload_raises(self):
        with pytest.raises(HookLookupUncertain):
            pick_hook_id({"hooks": []}, lambda h: True, label="probe")

    def test_empty_list_is_confirmed_absent(self):
        assert pick_hook_id([], lambda h: True, label="probe") is None

    def test_matched_without_id_raises(self):
        with pytest.raises(HookLookupUncertain):
            pick_hook_id([{"url": "https://wh"}], lambda h: h.get("url") == "https://wh",
                         label="probe", owner="o", repo="r")

    def test_match_returns_id_and_no_match_returns_none(self):
        payload = [{"url": "https://other"}, {"url": "https://wh", "id": 7}]
        assert pick_hook_id(payload, lambda h: h.get("url") == "https://wh", label="probe") == 7
        assert pick_hook_id(payload, lambda h: h.get("url") == "https://none", label="probe") is None


# ------------------------------------------------------- A13 指标枚举 + GitLab span
class TestObservabilityGate:

    def test_reconcile_outcomes_not_folded_into_other(self):
        from src.kernel import webhook_metrics as wm

        for outcome in ("reconcile_reused", "reconcile_missing", "reconcile_unknown"):
            assert outcome in wm.ALIGNMENT_OUTCOMES

        class _Counter:
            def __init__(self):
                self.calls = []

            def labels(self, **kw):
                self.calls.append(kw)
                return self

            def inc(self):
                self.calls.append("inc")

        counter = _Counter()
        with patch.object(wm, "_INSTALLS", [{"alignment": counter}]), \
                patch.object(wm, "_LOCK", __import__("threading").Lock()):
            wm.record_alignment("gitcode", "reconcile_reused")
        assert any(c == {"provider": "gitcode", "outcome": "reconcile_reused"}
                   for c in counter.calls), counter.calls

    def test_gitlab_request_emits_external_span(self):
        from src.kernel import vcs_gitlab_hooks as gl

        seen = []

        class _Resp:
            headers = {}

            def read(self):
                return b"[]"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class _Ctx:
            def __init__(self): self.attrs = {}

            def __enter__(self): return self

            def __exit__(self, *a): return False

            def set_attribute(self, k, v): self.attrs[k] = v

            def record_exception(self, *a, **k): pass

        def _span(kind, target, attrs=None):
            seen.append((kind, target))
            return _Ctx()

        import src.kernel.otel as otel
        with patch.object(otel, "external_call_span", _span), \
                patch("src.kernel.upstream_http.open_with_policy", lambda req, timeout=None: _Resp()):
            gl._request("GET", "https://gitlab.example.com/api/v4/projects/o%2Fr/hooks", "tok")
        assert seen and seen[0][0] == "vcs"
        assert "api/v4/projects" in seen[0][1]


# ------------------------------------------------------------ CS7-10 冷却槽原子化
class TestReconcileSlotAtomicity:

    def test_second_call_within_cooldown_is_cooled(self):
        from src.domains.mgmt.user import webhook_alignment as wa

        wa._FAILURE_RECONCILE_AT.clear()
        assert wa._acquire_reconcile_slot("gitcode:o/r", 1000.0) is True
        assert wa._acquire_reconcile_slot("gitcode:o/r", 1000.0 + 5) is False
        assert wa._acquire_reconcile_slot(
            "gitcode:o/r", 1000.0 + wa.FAILURE_RECONCILE_COOLDOWN_SEC + 1) is True
        wa._FAILURE_RECONCILE_AT.clear()

    def test_release_frees_slot_for_next_token(self):
        from src.domains.mgmt.user import webhook_alignment as wa

        wa._FAILURE_RECONCILE_AT.clear()
        assert wa._acquire_reconcile_slot("gitcode:o/r", 2000.0) is True
        wa._release_reconcile_slot("gitcode:o/r", 2000.0)
        # 占位已归还：同仓另一把令牌可以立刻再对账
        assert wa._acquire_reconcile_slot("gitcode:o/r", 2000.0) is True
        assert wa._failure_reconcile_last("gitcode:o/r") == pytest.approx(2000.0)
        wa._FAILURE_RECONCILE_AT.clear()

    def test_release_does_not_drop_newer_stamp(self):
        from src.domains.mgmt.user import webhook_alignment as wa

        wa._FAILURE_RECONCILE_AT.clear()
        assert wa._acquire_reconcile_slot("gitcode:o/r", 3000.0) is True
        wa._mark_failure_reconcile("gitcode:o/r", 3005.0)  # 并发路径把冷却推后
        wa._release_reconcile_slot("gitcode:o/r", 3000.0)  # 只该回收自己那一次
        assert wa._failure_reconcile_last("gitcode:o/r") == pytest.approx(3005.0)
        wa._FAILURE_RECONCILE_AT.clear()

# ------------------------------------------------ CS3-08 / CS6-01 二轮复审收口
class TestSecondRoundRequiredFixes:

    def test_cs3_08_all_non_dict_page_is_uncertain_not_absent(self):
        """整页都是非 dict 项 → 无法判定（抛），绝不能落到「确认无」的 None。

        None 在调用方语义里是「上游确认没有 hook」，会走 missing 分支清掉本地
        webhook_id —— 与三态契约「无法判定不得清凭据」直接冲突。
        """
        with pytest.raises(HookLookupUncertain):
            pick_hook_id([1, "x", None], lambda h: True, label="probe",
                         owner="o", repo="r")

    def test_cs3_08_mixed_page_is_also_uncertain(self):
        """混合页里出现脏项同样判「无法判定」——跳过脏项会漏掉真实匹配项，
        并把「解析不了」悄悄变成「确认上游没有」。"""
        with pytest.raises(HookLookupUncertain):
            pick_hook_id([1, {"id": 7, "url": "https://wh"}],
                         lambda h: h.get("url") == "https://wh",
                         label="probe")

    def test_cs6_01_align_one_failure_never_escapes_as_unbound_local(self, monkeypatch):
        """对账所需的 _owner/_repo/_url/_candidates 在赋值前抛错时，仍要走
        pending 分支返回，而不是 UnboundLocalError 逃出去拖垮整批。"""
        from src.domains.mgmt.user import webhook_alignment as wa

        monkeypatch.setattr(
            "src.domains.mgmt.user.db._rebuild_webhook_url_for_provider",
            lambda *a, **k: (_ for _ in ()).throw(AttributeError("no webhook_path")))
        monkeypatch.setattr(wa, "_candidate_tokens", lambda *a, **k: [])
        monkeypatch.setattr("src.domains.mgmt.user.db.set_host_status",
                            lambda *a, **k: None)
        monkeypatch.setattr(wa, "_reconcile_after_failed_build", lambda *a, **k: "")

        row = {"repo_key": "gitcode:o/r", "cfg": {}, "owner": "o", "repo": "r",
               "hook_id": 5, "provider": "gitcode"}
        out = wa._align_one(row, "https://hook.example.com", None)

        assert out["action"] == wa.PENDING_STATUS
        assert out["repo_key"] == "gitcode:o/r"


def test_cs5_16_reconcile_never_registers_unmanaged_repo():
    """CS5-16：失败对账不得给未注册仓 INSERT managed_repos 行——那会让
    managed_repo_exists 由 False 变 True，短路 #671 未注册仓自愈与 bind 的 404 守卫。"""
    from src.domains.mgmt.user import webhook_alignment as wa
    from src.domains.mgmt.user.db import managed_repo_exists

    _rk = "gitcode:probe-owner/probe-unregistered-7632"
    if managed_repo_exists(_rk):
        import pytest as _p
        _p.skip("probe repo already registered in this test db")

    wa._apply_reconcile_missing(_rk, "probe-owner", "probe-unregistered-7632",
                                "gitcode", "probe-missing")
    assert managed_repo_exists(_rk) is False, "对账 missing 把未注册仓写成了已托管"

    wa._apply_reconcile_hit(_rk, "probe-owner", "probe-unregistered-7632",
                            "gitcode", 4242, "probe-hit", "")
    assert managed_repo_exists(_rk) is False, "对账 reused 把未注册仓写成了已托管"
