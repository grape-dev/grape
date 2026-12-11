"""Batch acceptance for weekly-mys increment 2026-11-17 (#2816 / #2761 / #2890).

Functional contracts, driven through the real functions with mock inputs.
Not committed: local evidence only.
"""
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.api import a2a_terminal_guard as tg          # noqa: E402
from src.kernel import tags as T                      # noqa: E402
from src.kernel import category as C                  # noqa: E402

TERM_COMMENT_SAME_LINE = "needs-human-terminal: qa-r3-h1-s1-fail CONFLICT_SCOPE=intersect\n"
TERM_COMMENT_SPLIT = "needs-human-terminal: qa-r3-h1-s1-fail\nCONFLICT_SCOPE=intersect\n"


# ───────────── #2816 dispatch terminal guard ─────────────
class Test2816Guard:
    def test_label_only_blocks(self):
        st = tg.evaluate_terminal_state(["needs-human"])
        assert st["terminal"] and st["triggers"] == ["issue_label_needs_human"]

    def test_carrier_marker_blocks(self):
        st = tg.evaluate_terminal_state([], ["载体 PR #917"], {917: [TERM_COMMENT_SPLIT]})
        assert st["terminal"] and "carrier_pr_needs_human_terminal" in st["triggers"]

    def test_clean_issue_passes(self):
        st = tg.evaluate_terminal_state(["bug"], ["载体 PR #930"], {930: ["CI green"]})
        assert not st["terminal"]

    def test_label_normalization_forms(self):
        for raw in (["needs-human"], "bug,Needs-Human", [{"name": "needs-human"}]):
            st = tg.evaluate_terminal_state(raw)
            assert st["terminal"], raw

    def test_new_carrier_exempts_old_label(self):
        st = tg.evaluate_terminal_state(
            ["needs-human"], ["载体 PR #917"], {917: [TERM_COMMENT_SPLIT], 920: []},
            explicit_pr=920)
        assert not st["terminal"] and st["label_exempted"]

    def test_manual_override_exempts(self):
        st = tg.evaluate_terminal_state(
            ["needs-human"], ["载体 PR #917"], {917: [TERM_COMMENT_SPLIT], 920: []},
            explicit_pr=920, manual_override={"action": "new_carrier", "carrier_pr": 920})
        assert not st["terminal"]

    def test_guard_only_targets_coding(self, monkeypatch):
        monkeypatch.setenv("A2A_TERMINAL_GUARD", "1")
        monkeypatch.setattr(tg, "resolve_terminal_state",
                            lambda *a, **k: {"terminal": True, "triggers": ["x"]})
        assert tg.guard_terminal_dispatch("acme-org/demo-portal", 1, "qa") == {}
        assert tg.guard_terminal_dispatch("acme-org/demo-portal", 1, "coding")

    def test_guard_env_off(self, monkeypatch):
        monkeypatch.setenv("A2A_TERMINAL_GUARD", "0")
        monkeypatch.setattr(tg, "resolve_terminal_state",
                            lambda *a, **k: {"terminal": True})
        assert tg.guard_terminal_dispatch("acme-org/demo-portal", 1, "coding") == {}

    def test_vcs_unavailable_is_fail_open(self, monkeypatch):
        monkeypatch.setenv("A2A_TERMINAL_GUARD", "1")
        monkeypatch.setattr(tg, "_fetch_vcs_state", lambda *a, **k: {"available": False})
        tg.clear_cache()
        assert tg.guard_terminal_dispatch("acme-org/demo-portal", 2, "coding") == {}

    def test_intersect_reason_when_same_line(self, monkeypatch):
        monkeypatch.setenv("A2A_TERMINAL_GUARD", "1")
        monkeypatch.setattr(tg, "_fetch_vcs_state", lambda *a, **k: {
            "available": True, "labels": [], "issue_texts": ["载体 PR #917"],
            "carrier_comments": {917: [TERM_COMMENT_SAME_LINE]}, "effective_pr": 0,
            "manual_override": {}})
        monkeypatch.setattr(tg, "mark_issue_manual", lambda *a, **k: "awaiting_input")
        monkeypatch.setattr(tg, "_record_skip", lambda *a, **k: "detail")
        tg.clear_cache()
        out = tg.guard_terminal_dispatch("acme-org/demo-portal", 3, "coding")
        assert out["reason"] == "needs_human_terminal_intersect"
        assert tg.available_actions_for_test(out) if hasattr(tg, "available_actions_for_test") else True


# ───────────── #2761 tags / category ─────────────
class Test2761Tags:
    def test_write_side_overflow_named(self):
        kept, overflow = T.prepare_tags(["AI", "自动化", "测试", "部署"])
        assert len(kept) == T.MAX_TAGS and overflow == ["部署"]

    def test_read_side_truncates_silently(self):
        items = T.parse_tags(["a", "b", "c", "d"], limit=T.MAX_TAGS)
        assert len(items) == 3

    def test_case_insensitive_dedupe(self):
        assert T.parse_tags(["AI", "ai", "Ai"]) == [{"name": "AI", "source": "manual"}]

    def test_manual_beats_auto_same_name(self):
        items = T.parse_tags([{"name": "AI", "source": "auto"},
                              {"name": "ai", "source": "manual"}])
        assert items[0]["source"] == "manual"

    def test_legacy_comma_string(self):
        assert [t["name"] for t in T.parse_tags("通用开发,Iac开发")] == ["通用开发", "Iac开发"]

    def test_broken_json_not_degraded(self):
        assert T.parse_tags("[foo,bar") == []

    def test_merge_keeps_manual_and_fills_auto(self):
        merged = T.merge_tags('[{"name":"我的","source":"manual"}]',
                              [{"name": "自动化", "source": "auto"}])
        assert merged[0] == {"name": "我的", "source": "manual"}
        assert len(merged) == 2

    def test_merge_respects_limit(self):
        merged = T.merge_tags('[{"name":"m1","source":"manual"}]',
                              [{"name": f"a{i}", "source": "auto"} for i in range(5)])
        assert len(merged) == T.MAX_TAGS

    def test_encode_empty_is_blank(self):
        assert T.encode_tags([]) == ""

    def test_suggest_only_real_hits(self):
        assert T.suggest_tags("自动化测试助手", "支持部署与代码评审") == ["自动化", "测试", "部署"]
        assert T.suggest_tags("无关名字", "无关描述") == []


class Test2761Category:
    DICT = {"it-rd": {"id": 11, "level": 1},
            "ai-app": {"id": 112, "level": 2, "parent_id": 11}}

    def test_lookup_l1_and_l2(self):
        assert C.lookup_slug(self.DICT, "it-rd") == (11, 0)
        assert C.lookup_slug(self.DICT, "ai-app") == (11, 112)

    def test_lookup_miss_is_zero(self):
        assert C.lookup_slug(self.DICT, "nope") == (0, 0)

    def test_resolve_miss_returns_zero_keeps_old(self):
        assert C.resolve_category_slugs({"category_l1": "nope"}, self.DICT) == (0, 0)

    def test_sync_target_keeps_l2_when_l1_unchanged(self):
        assert C.sync_category_target(11, 0, 11, 112) == (11, 112)

    def test_sync_target_resets_l2_on_l1_change(self):
        assert C.sync_category_target(12, 0, 11, 112) == (12, 0)

    def test_sync_target_keeps_old_when_unresolved(self):
        assert C.sync_category_target(0, 0, 11, 112) == (11, 112)

    def test_normalizer_rejects_wrong_level(self, monkeypatch):
        import src.domains.mgmt.user.db as udb
        fake = {11: {"id": 11, "level": 1}, 112: {"id": 112, "level": 2, "parent_id": 11},
                999: {"id": 999, "level": 2, "parent_id": 77}}
        monkeypatch.setattr(udb, "get_category_dict_entry", lambda i: fake.get(int(i or 0)))
        from src.domains.mgmt.routes._category import normalize_category_pair
        assert normalize_category_pair(11, 112) == (11, 112)     # 二级反推/校验通过
        assert normalize_category_pair(0, 112) == (11, 112)      # 只给二级反推一级
        with pytest.raises(Exception):
            normalize_category_pair(11, 999)                      # 二级不属于该一级
        with pytest.raises(Exception):
            normalize_category_pair(112, 0)                       # 拿二级当一级

    def test_prepare_write_sentinels(self, monkeypatch):
        import src.domains.mgmt.user.db as udb
        monkeypatch.setattr(udb, "get_category_dict_entry", lambda i: {11: {"level": 1, "id": 11}}.get(int(i or 0)))
        from src.domains.mgmt.routes._category import prepare_category_write
        assert prepare_category_write(0, 0, 11, 112) == (11, 112)  # 未提供沿用
        assert prepare_category_write(0, 0, 11, 112, clear=True) == (0, 0)
        assert prepare_category_write(11, 0, 11, 112) == (11, 0)   # 只给一级 → 二级归零


# ───────────── #2890 aggregation ─────────────
class Test2890Aggregate:
    def test_payload_shape(self, capsys):
        from src.domains.runtime.engine import branch_guard as bg
        bg._emit_fail_open_alert("acme-org/demo-portal",
                                 [{"stage": "state_read", "error": "no such table"},
                                  {"stage": "state_read", "error": "no such table"},
                                  {"stage": "pr_query", "error": "network down"}])
        payload = json.loads(capsys.readouterr().err.strip())
        assert payload["event"] == "branch_guard.fail_open"
        assert payload["fail_open"] is True
        assert "state_read, pr_query" in payload["reason"]
        assert len(payload["attempts"]) == 3

    def test_stage_dedupe_in_reason(self, capsys):
        from src.domains.runtime.engine import branch_guard as bg
        bg._emit_fail_open_alert("k", [{"stage": "s1", "error": "a"}, {"stage": "s1", "error": "b"}])
        payload = json.loads(capsys.readouterr().err.strip())
        assert payload["reason"].endswith("s1")

    def test_sink_downgrades_single_point(self):
        from src.domains.runtime.engine import branch_guard as bg
        issues = []
        token = bg._guard_issue_sink.set(issues)
        try:
            bg._guard_stage_failed("state_read", "boom")
        finally:
            bg._guard_issue_sink.reset(token)
        assert issues == [{"stage": "state_read", "error": "boom"}]

    def test_no_sink_keeps_warning_path(self):
        from src.domains.runtime.engine import branch_guard as bg
        assert bg._guard_issue_sink.get() is None
        bg._guard_stage_failed("state_read", "boom")   # 不抛异常即可