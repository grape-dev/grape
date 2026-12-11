"""批次验收（2026-11-10 晚批，5 条保留特性 × 主人点名的疑虑，真实函数驱动）。

覆盖：
A #1858 分服务基址：a2a 回退口径 / 三面优先级 / 部署两态（回连基址是否等于控制面端口）
B #1770 派发门禁：qa 失败回流是否被 120s 幂等窗吃掉、失败重试、节点空时闸门静默失效
C #1739 qa 结论文本判官：否定语境、部分通过、可判定/不可判定
D #1845 技能物化：点文件保留、非法路径 fail-closed

跑法：cd /root/grape-oss && .venv/bin/python -m pytest -q tests/test_batch_1110_tonight_acceptance.py
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

REPO = "gitcode:accept/repo"
ISSUE = "#2955"


def _utc_str(seconds_ago: int = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _clean():
    from src.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM event_skipped WHERE repo_key=?", (REPO,))
        db.commit()


def _seed_event(agent: str, status: str, seconds_ago: int = 0, scene_id: str = "default",
                ctx: str = "", idem: str = "") -> int:
    from src.session_manager import db, db_lock
    payload = json.dumps({"context": ctx, "idempotency_key": idem}, ensure_ascii=False)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, event_type, issue_id, agent_type, status, "
            "scene_id, payload, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (REPO, "a2a_event", ISSUE, agent, status, scene_id, payload, _utc_str(seconds_ago)))
        seq = c.lastrowid
        db.commit()
    return seq


# ─────────────────────────── A: #1858 ───────────────────────────

class TestServiceBase1858:
    """疑虑①：未配 task_a2a_api_url 时 a2a 回退的是 runtime 基址（8083），不是控制面 8082。"""

    def test_a2a_fallback_is_runtime_not_control_plane(self):
        from src.prompt_builder import _resolve_service_base
        business = "https://grape.example.com:8081"
        runtime = "https://grape.example.com:8083"
        url, source = _resolve_service_base("a2a", business, "server_base_url", runtime)
        assert url == runtime
        assert source == "runtime_server_url_fallback"
        assert not url.endswith(":8082")          # 缺口实证：回退值不是控制面端口

    def test_a2a_fallback_ok_when_runtime_is_control_plane(self):
        """疑虑②反向核：若部署的回连基址本身就是控制面，回退其实可用。"""
        from src.prompt_builder import _resolve_service_base
        business, runtime = "https://h:8081", "https://h:8082"
        url, source = _resolve_service_base("a2a", business, "server_base_url", runtime)
        assert url == "https://h:8082" and source == "runtime_server_url_fallback"
        explicit, src2 = _resolve_service_base(
            "a2a", business, "server_base_url", runtime, explicit="https://h:8082")
        assert url == explicit and src2 == "explicit_a2a_api_url"

    def test_vcs_issue_never_become_runtime_port(self):
        from src.prompt_builder import _resolve_service_base
        business, runtime = "https://h:8081", "https://h:8083"
        for svc in ("vcs", "issue"):
            url, source = _resolve_service_base(svc, business, "server_base_url", runtime)
            assert url == business
            assert source.startswith("business_api_fallback")

    def test_explicit_beats_gateway(self):
        from src.prompt_builder import _resolve_service_base
        url, source = _resolve_service_base(
            "vcs", "https://b:8081", "server_base_url", "https://r:8083",
            explicit="https://explicit:9001", gateway="https://gw")
        assert (url, source) == ("https://explicit:9001", "explicit_vcs_api_url")
        url, source = _resolve_service_base(
            "issue", "https://b:8081", "server_base_url", "https://r:8083", gateway="https://gw")
        assert url == "https://gw/issue" and source == "gateway_prefix_issue"


# ─────────────────────────── B: #1770 ───────────────────────────

class TestDispatchGuard1770:
    """疑虑①：qa 失败回流（同 issue/scene/agent 再派 coding）是否被 120s 幂等窗吃掉。"""

    def setup_method(self):
        _clean()

    def teardown_method(self):
        _clean()

    def test_reflow_within_window_is_dropped(self):
        from src.api.a2a_dispatch_guard import find_window_duplicate
        seq = _seed_event("coding", "completed", seconds_ago=30)
        hit = find_window_duplicate(REPO, ISSUE.lstrip("#"), "coding", "default")
        assert hit.get("seq") == seq, "回流派发在 120s 窗内被判重复"

    def test_reflow_after_failed_event_is_allowed(self):
        from src.api.a2a_dispatch_guard import find_window_duplicate
        _seed_event("coding", "failed", seconds_ago=10)
        assert find_window_duplicate(REPO, ISSUE.lstrip("#"), "coding", "default") == {}

    def test_reflow_after_window_passes(self):
        from src.api.a2a_dispatch_guard import find_window_duplicate
        _seed_event("coding", "completed", seconds_ago=200)
        assert find_window_duplicate(REPO, ISSUE.lstrip("#"), "coding", "default") == {}

    def test_window_zero_disables(self):
        from src.api.a2a_dispatch_guard import find_window_duplicate
        _seed_event("coding", "completed", seconds_ago=1)
        assert find_window_duplicate(REPO, ISSUE.lstrip("#"), "coding", "default",
                                     window_seconds=0) == {}

    def test_running_downstream_silent_when_nodes_missing(self):
        """疑虑②：场景解析失败（nodes 空）→ 第一道闸静默失效。"""
        from src.api.a2a_dispatch_guard import find_running_downstream
        _seed_event("qa", "running", seconds_ago=5)
        assert find_running_downstream(REPO, ISSUE.lstrip("#"), "coding", "default", []) == {}
        nodes = [{"id": "coding", "next": "qa"}, {"id": "qa", "next": ""}]
        hit = find_running_downstream(REPO, ISSUE.lstrip("#"), "coding", "default", nodes)
        assert hit and hit.get("status") == "running"

    def test_active_duplicate_only_cross_context(self):
        from src.api.a2a_context import a2a_context_key
        from src.api.a2a_dispatch_guard import find_active_duplicate
        _seed_event("coding", "running", seconds_ago=5, ctx="ctx-A")
        same = a2a_context_key("", "ctx-A")
        other = a2a_context_key("", "ctx-B")
        # 同上下文：交由 #1667 duplicate_a2a，此处不拦
        assert find_active_duplicate(REPO, ISSUE.lstrip("#"), "coding", "default",
                                     context_key=same) == {}
        # 跨上下文：拦截
        assert find_active_duplicate(REPO, ISSUE.lstrip("#"), "coding", "default",
                                     context_key=other).get("status") == "running"


# ─────────────────────────── C: #1739 ───────────────────────────

class TestQATextJudge1739:
    """疑虑①：靠文本正则判结论，边界不可穷举。"""

    CASES = [
        ("completed", "QA 通过，无阻塞项，无 Critical 问题", "pass"),
        ("completed", "存在阻塞项：登录接口 502", "fail"),
        ("completed", "QA 通过，但建议补充单测（Low）", "pass"),
        ("completed", "Tests passed. No required fixes.", "pass"),
        ("completed", "Review not passed: required changes pending", "fail"),
        ("completed", "非阻塞建议若干，可合入", "unknown"),   # 实测：明示可合入但判官不识 → unknown → 放行（不误伤）
        ("completed", "", "unknown"),
        ("failed", "", "fail"),
        ("running", "", "unknown"),
    ]

    def test_cases(self):
        from src.api.qa_gate import classify_qa_conclusion
        for status, text, expected in self.CASES:
            actual = classify_qa_conclusion(status, text)
            assert actual == expected, f"{text!r} → {actual}（期望 {expected}）"

    def test_partial_pass_record_actual(self):
        """通过率非全通过：只记录实际判定（报告用，不预设结论）。"""
        from src.api.qa_gate import classify_qa_conclusion
        actual = classify_qa_conclusion("completed", "通过率 80%，2 条用例失败")
        print(f"\n[记录] 部分通过文本 → classify={actual}")
        assert actual in ("fail", "unknown", "pass")


# ─────────────────────────── D: #1845 ───────────────────────────

class TestSkillMaterialize1845:
    def test_normalize_keeps_dotfiles(self):
        from src.runtime.skill_materialize import _normalize_rel_path as n
        assert n("./.gitignore") == ".gitignore"
        assert n(".gitignore") == ".gitignore"
        assert n(".grader/rules.md") == ".grader/rules.md"

    @pytest.mark.parametrize("bad", ["../evil", "/abs/p", "C:\\x", "", ".", "a/../b"])
    def test_illegal_rejected(self, bad):
        from src.runtime.skill_materialize import _normalize_rel_path as n
        with pytest.raises(ValueError):
            n(bad)

    def test_files_materialize_writes_dotfile(self, tmp_path):
        from src.runtime.skill_materialize import materialize_skill_files_atomic
        ok, reason = materialize_skill_files_atomic(
            str(tmp_path), "demo", {"SKILL.md": "# demo", "./.gitignore": "dist/\n"})
        assert ok, reason
        dst = "%s/demo" % tmp_path
        assert __import__("os").path.isfile(dst + "/.gitignore")
        assert not __import__("os").path.exists(dst + "/gitignore")

    def test_empty_key_fails_whole_package(self, tmp_path):
        """记录：files 字典空键 → 整包失败（旧行为是跳过）。"""
        from src.runtime.skill_materialize import materialize_skill_files_atomic
        ok, reason = materialize_skill_files_atomic(
            str(tmp_path), "demo2", {"SKILL.md": "# demo", "": "ghost"})
        assert ok is False and "illegal relative path" in reason

    def test_illegal_path_leaves_no_escape(self, tmp_path):
        from src.runtime.skill_materialize import materialize_skill_files_atomic
        ok, _ = materialize_skill_files_atomic(
            str(tmp_path), "demo3", {"SKILL.md": "# d", "../evil": "x"})
        assert ok is False
        assert not __import__("os").path.exists("%s/evil" % tmp_path)