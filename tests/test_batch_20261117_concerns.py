"""Batch concerns probe for 2026-11-17 increment.

Each test asserts the DESIRED behavior of a recorded concern. A red test = the
concern is confirmed (应验); green = not reproduced (未应验 / 设计取舍).

These are frozen as "evidence before fix" — they are NOT part of regression.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.api import a2a_terminal_guard as tg   # noqa: E402
from src.kernel import tags as T               # noqa: E402
from src.kernel import category as C           # noqa: E402

SPLIT = "needs-human-terminal: qa-r3-h1-s1-fail\nCONFLICT_SCOPE=intersect\n"
SAME = "needs-human-terminal: qa-r3-h1-s1-fail CONFLICT_SCOPE=intersect\n"


# ────── #2816 ① 标签豁免假阴性：正文旧载体 + 评论新载体 ──────
def test_2816_label_exempt_when_both_carriers_in_text():
    """期望：显式新载体 #920 生效 → 旧 needs-human 标签豁免（放行）。"""
    st = tg.evaluate_terminal_state(
        ["needs-human"],
        ["载体 PR #917 已合入净改动", "改派后载体 PR #920"],
        {917: [SPLIT], 920: []}, explicit_pr=920)
    assert not st["terminal"], f"旧标签仍短路: triggers={st['triggers']}"


# ────── #2816 ② intersect 标记行与 scope 分行 ──────
def test_2816_intersect_detected_across_lines():
    """期望：标记行与 CONFLICT_SCOPE 分行时仍识别为 intersect。"""
    st = tg.evaluate_terminal_state([], ["载体 PR #917"], {917: [SPLIT]})
    assert st["intersect"] is True, f"conflict_scope={st['conflict_scope']!r}"


# ────── #2816 ③ 补偿器把「守卫跳过」记成 compensated ──────
@pytest.mark.asyncio
async def test_2816_compensate_does_not_mark_skipped_as_compensated(monkeypatch):
    """期望：守卫跳过（未派发）不应记为 compensated。"""
    from src.api import patrol_compensate as pc
    from src.domains.runtime.routes import webhook as wh

    async def fake_endpoint(*a, **k):
        return {"status": "ok", "skipped": "needs_human_terminal", "seq": 0,
                "reason": "needs_human_terminal:target=coding", "queued": False}

    marks = {}
    monkeypatch.setattr(wh, "a2a_endpoint", fake_endpoint)
    monkeypatch.setattr(pc, "_set_finding", lambda fid, status, meta: marks.update(status=status))
    monkeypatch.setattr(pc, "_post_dispatch_race_check", lambda ctx: "")
    ctx = pc.CompensateContext(finding_id="f1", repo_key="acme-org/demo-portal",
                               issue_id="#12", task_id="t-1001", target_agent="coding",
                               caller_user={"id": 1})
    handled = await pc.DispatchHandler().handle(ctx)
    assert marks.get("status") != "compensated", f"未派发却记为 {marks.get('status')} (handle={handled})"


# ────── #2816 ④ fail-open：VCS 不可读时放行（确认不误停） ──────
def test_2816_fail_open_never_blocks(monkeypatch):
    """期望：数据不可读时放行（保持 fail-open，空转可接受、误停不可）。"""
    monkeypatch.setenv("A2A_TERMINAL_GUARD", "1")
    monkeypatch.setattr(tg, "_fetch_vcs_state", lambda *a, **k: {"available": False})
    tg.clear_cache()
    assert tg.guard_terminal_dispatch("acme-org/demo-portal", 9, "coding") == {}


# ────── #2761 ① 场景同步抹掉手工标签（原判读有误，已撤回） ──────
def test_2761_scene_sync_preserves_manual_tags():
    """撤回：merge 发生在 owner 层 upsert（mgmt public），不在 scene_sync。

    原探针只复刻了 sync 层 `encode_tags(auto 列表)` 的表达式，漏看
    `upsert_scene_content_any` 里的 merge_tags → 误判「手工标签被抹掉」。
    真实行为由 issue 自带用例 test_scene_sync_upsert_preserves_manual_tags 覆盖。
    """
    from src.domains.mgmt import public as mgmt_public
    import inspect
    src = inspect.getsource(mgmt_public.upsert_scene_content_any)
    assert "merge_tags" in src and "encode_tags(merge_tags" in src.replace(" ", "")


# ────── #2761 ② 场景侧二级被清空（原判读有误，已撤回） ──────
def test_2761_scene_sync_keeps_l2_when_l1_unchanged():
    """撤回：sync_category_target 由 owner 层 upsert 调用（读旧行后计算）。

    原探针假设「resolve 结果被直接写入」，漏看 upsert 内的 sync_category_target。
    """
    from src.domains.mgmt import public as mgmt_public
    import inspect
    assert "sync_category_target" in inspect.getsource(mgmt_public.upsert_scene_content_any)


# ────── #2761 ③ path 形态只取第一段 ──────
def test_2761_category_path_form_keeps_l2():
    """期望：category='it-rd/ai-app' 解析出 (11, 112)。"""
    dmap = {"it-rd": {"id": 11, "level": 1},
            "ai-app": {"id": 112, "level": 2, "parent_id": 11}}
    assert C.resolve_category_slugs({"category": "it-rd/ai-app"}, dmap) == (11, 112)


# ────── #2761 ④ 双轨分类并存（记录取舍，不是缺陷） ──────
def test_2761_dual_track_fields_coexist():
    """期望：确认新旧分类字段同时被写（旧 category_id 未收编）。"""
    import inspect
    from src.domains.runtime.storage import scene_sync
    src = inspect.getsource(scene_sync.sync_scenes) if hasattr(scene_sync, "sync_scenes") else \
        inspect.getsource(scene_sync)
    assert "category_id" in src and "cat_l1_id" in src


# ────── #2761 ⑤ 存量资产未迁（范围确认） ──────
def test_2761_legacy_assets_out_of_scope_documented():
    """期望：spec 明确 M4（grape-skills 存量迁移）不在本批范围。"""
    spec = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "docs/issue-2761/spec.md"), encoding="utf-8").read()
    assert "M4" in spec


# ────── #2890 ① 混合场景（阻断 + 守卫异常）异常明细被丢弃 ──────
def test_2890_mixed_block_and_guard_error_keeps_detail(monkeypatch, capsys, caplog):
    """期望：rc=1 时守卫异常明细仍有留痕（日志或 stderr）。"""
    from src.domains.runtime.engine import branch_guard as bg

    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "reconcile_pending", lambda *a, **k: "")
    # 一行被真实阻断（PR 已合并），另一行的 PR 查询抛异常（守卫自身异常）
    def _fake_pr(repo_key, head_branch, *a, **k):
        if head_branch == "feat/y":
            # 守卫内部真实写法：异常收敛为收集项后返回空状态（fail-open 继续）
            bg._guard_stage_failed("pr_query", "no such table: branch_guard_state")
            return {}
        return {"state": "merged", "number": 42, "base": "weekly-mys"}

    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape", _fake_pr)
    # 顺序关键：先出异常的分支，再被阻断的分支（hook 遇首个真实阻断即 return 1）
    monkeypatch.setattr(bg.sys, "stdin", __import__("io").StringIO(
        "refs/heads/feat/y bbb222 refs/heads/feat/y ccc333\n"
        "refs/heads/feat/x abc123 refs/heads/feat/x def456\n"))
    import logging
    caplog.set_level(logging.WARNING)
    rc = bg.hook_main(["acme-org/demo-portal"])
    err = capsys.readouterr().err
    assert rc == 1
    # 修复口径：stderr 不加 fail-open 行（避免与阻断提示重复），但明细必须落日志
    assert "fail_open" not in err
    assert any("branch guard errors aggregated" in r.getMessage() for r in caplog.records), \
        [r.getMessage() for r in caplog.records]


# ────── #2890 ② 消费端不可核（记录） ──────
def test_2890_no_in_repo_consumer_of_fail_open():
    """期望：本仓无「读 fail_open 决定是否重试」的消费端（属外部 agent）。"""
    import subprocess
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = subprocess.run(
        ["grep", "-rn", "branch_guard.fail_open", "src/", "--include=*.py"],
        capture_output=True, text=True, cwd=root)
    readers = [l for l in out.stdout.splitlines() if "branch_guard.py" not in l]
    assert readers == [], readers


# ────── #2890 ③ 缺表环境守卫仍不生效（确认行为） ──────
def test_2890_missing_table_guard_is_inert(monkeypatch):
    """期望：确认缺表时守卫不拦不查（fail-open），本批只改告警形态。"""
    from src.domains.runtime.engine import branch_guard as bg

    class Missing:
        def cursor(self): return self
        def execute(self, sql, *a):
            if "branch_guard_state" in str(sql):
                raise Exception("no such table: branch_guard_state")
            return self
        def fetchone(self): return None

    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", Missing())
    assert bg.load_lease_state("acme-org/demo-portal", "feat/x") == {}