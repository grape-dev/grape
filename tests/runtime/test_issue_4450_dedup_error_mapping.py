"""Issue #4450 — 建单前置查重失败的语义分流 / 降级 / 指标 / 后台补查重测试。

覆盖（验收 A1–A4）：
1. 查重上游 403 → 403 + TOKEN_PERMISSION_INSUFFICIENT + trace_id（不再 502），
   上游原文只落服务端日志、不进响应体（A1）；
2. 查重上游 429 → 429 + Retry-After + retryable；
3. 查重超时（无码）/上游 5xx → 一次退避重试 → 仍失败 → 降级建单
   （dedup_skipped=true）+ 后台补查重调度（A2）；重试成功则不降级；
4. bot 401 → 401 TOKEN_REJECTED_UPSTREAM，消息不回吐上游原文；
5. 回归：同标题 open Issue 已存在 → 409「任务已存在（Issue #N）」（A4）；
6. 后台补查重核心：确认重复 → 自动关单 + 回链原单；未命中/探测失败无副作用；
7. 指标 grape_issue_create_dedup_failed_total{code}：install 幂等 + 标签归一（A3）；
8. onboarding create_standard_task 同口径：403 不再误报「Bot Token 可能失效」、
   超时降级建单（Issue 原文 L3217 投诉的「一次误报、一次沉默」两头都修）；
9. 适配器 exclude_number 补查重钩子：跳过标题缓存、过滤 exclude 号活翻页。
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH",
                      os.path.join(os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

import pytest

from fastapi import HTTPException

from src.domains.runtime import issues_center as ics
from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

OWNER = "org4450"
REPO = "dedupmap"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"

# internal + 非 grape_ token → _preauth_token 直连（跳过凭据解析器），
# 401 走 bot 分支（#3427 复审 Spec-1 口径）
USER = {"id": 1, "username": "u4450", "auth_type": "internal", "token": "tok4450"}


def _body(title, description="d", scene_id=""):
    return ics.TaskCreateBody(repo_key=f"{OWNER}/{REPO}", title=title,
                              description=description, scene_id=scene_id)


def _clean_repo():
    with db_lock:
        c = db.cursor()
        for _t in ("issue", "issue_state", "events", "agent_tasks"):
            try:
                c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _clean_repo()
    yield
    _clean_repo()


def _patch_create_path(monkeypatch, post):
    """建单主链路打桩（同 test_issue_3349_dedup_offload 手法）。"""
    monkeypatch.setattr(ics, "_attach_list", lambda *a, **k: [])
    monkeypatch.setattr(ics, "ensure_issue_task", lambda *a, **k: 1)
    monkeypatch.setattr(ics, "_create_issue_unified", post)
    monkeypatch.setattr("src.domains.mgmt.public.get_repo_scene", lambda *a, **k: "")
    monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                        lambda *a, **k: {"seq": 0})
    # 知识预热是纯缓存优化（#2132 B1），测试无需真实 OBS 预热
    monkeypatch.setattr("src.domains.runtime.engine.service.warm_knowledge_cache",
                        lambda *a, **k: None)


_UP_403_RAW = ('幂等查重失败（token 可能失效）: API request failed (403): HTTP 403 '
               '{"error_code":403,"error_message":"403 Forbidden - Unauthorized access",'
               '"trace_id":"d62f6549bad6b469"}')


# ===== A1：403 → 403 TOKEN_PERMISSION_INSUFFICIENT（不再 502，不回吐原文）=====

async def test_dedup_403_maps_to_403_permission_not_502(monkeypatch, caplog):
    def _raise_403(*a, **k):
        raise RuntimeError(_UP_403_RAW)

    _patch_create_path(monkeypatch, lambda *a, **k: {"number": 601})
    monkeypatch.setattr(ics, "_find_open_issue_by_title", _raise_403)

    with pytest.raises(HTTPException) as ei:
        await ics.create_task_via_issue(_body("t403"), USER)

    exc = ei.value
    assert exc.status_code == 403, "上游 403 必须透传 403 语义，不得折叠 502"
    detail = exc.detail
    assert detail["code"] == 403
    assert detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"
    assert "权限不足或非成员" in detail["message"]
    assert detail["trace_id"].startswith("tr_")
    assert detail["idempotency_key"] == f"{OWNER}/{REPO}/t403"
    # 防泄露（#383/#395/#4169）：上游原文/error_message/上游 trace_id 不进响应体
    _dumped = json.dumps(detail, ensure_ascii=False)
    assert "Unauthorized access" not in _dumped
    assert "error_message" not in _dumped
    assert "d62f6549" not in _dumped
    # 上游原文只落服务端日志（携带状态归因）
    assert "Unauthorized access" in caplog.text
    assert "upstream_status=403" in caplog.text


# ===== 429 → 429 + Retry-After =====

async def test_dedup_429_maps_to_429_with_retry_after(monkeypatch):
    def _raise_429(*a, **k):
        raise RuntimeError("幂等查重失败（token 可能失效）: API request failed (429): HTTP 429")

    _patch_create_path(monkeypatch, lambda *a, **k: {"number": 602})
    monkeypatch.setattr(ics, "_find_open_issue_by_title", _raise_429)

    with pytest.raises(HTTPException) as ei:
        await ics.create_task_via_issue(_body("t429"), USER)

    exc = ei.value
    assert exc.status_code == 429, "上游限流须返回 429，不得折叠 502"
    assert exc.detail["retryable"] is True
    assert (exc.headers or {}).get("Retry-After") == str(ics.DEDUP_RATE_LIMIT_RETRY_AFTER)
    assert exc.detail["trace_id"].startswith("tr_")


# ===== A2：无码（超时）→ 退避重试 → 仍失败 → 降级建单 dedup_skipped =====

async def test_dedup_timeout_retries_then_degrades_to_create(monkeypatch):
    monkeypatch.setenv("DEDUP_RETRY_BACKOFF_SEC", "0.01")
    calls = {"n": 0}

    def _always_timeout(*a, **k):
        calls["n"] += 1
        raise RuntimeError("幂等查重失败（token 可能失效）: The read operation timed out")

    scheduled = {}
    monkeypatch.setattr(ics, "_schedule_post_create_dedup_recheck",
                        lambda *a, **k: scheduled.setdefault("call", (a, k)))
    _patch_create_path(monkeypatch, lambda *a, **k: {"number": 603})
    monkeypatch.setattr(ics, "_find_open_issue_by_title", _always_timeout)

    result = await ics.create_task_via_issue(_body("t-timeout"), USER)

    assert result["created"] is True
    assert result["dedup_skipped"] is True, "降级建单必须在响应携带 dedup_skipped=true"
    assert result["dedup_skip_reason"] == "upstream_unavailable"
    assert "查重降级" in result["message"]
    assert calls["n"] == 2, "初探失败 → 退避重试一次 → 再失败才降级"
    # 降级建单后必须调度后台补查重（传本次新建单号）
    _args, _kwargs = scheduled["call"]
    assert _args[5] == 603
    assert _kwargs.get("trace_id", "").startswith("tr_")


async def test_dedup_retry_success_no_degrade(monkeypatch):
    """初探超时 → 退避重试成功（无同名）→ 正常建单，不降级、不标 dedup_skipped。"""
    monkeypatch.setenv("DEDUP_RETRY_BACKOFF_SEC", "0.01")
    calls = {"n": 0}

    def _flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("幂等查重失败（token 可能失效）: The read operation timed out")
        return None

    _patch_create_path(monkeypatch, lambda *a, **k: {"number": 604})
    monkeypatch.setattr(ics, "_find_open_issue_by_title", _flaky)

    result = await ics.create_task_via_issue(_body("t-flaky"), USER)

    assert result["created"] is True
    assert "dedup_skipped" not in result
    assert calls["n"] == 2


async def test_dedup_5xx_degrades_when_retry_disabled(monkeypatch):
    """上游 5xx → 降级建单；DEDUP_RETRY_BACKOFF_SEC=0 关闭重试 → 探针只打一次。"""
    monkeypatch.setenv("DEDUP_RETRY_BACKOFF_SEC", "0")
    calls = {"n": 0}

    def _raise_502(*a, **k):
        calls["n"] += 1
        raise RuntimeError("幂等查重失败（token 可能失效）: API request failed (502): HTTP 502")

    monkeypatch.setattr(ics, "_schedule_post_create_dedup_recheck", lambda *a, **k: None)
    _patch_create_path(monkeypatch, lambda *a, **k: {"number": 605})
    monkeypatch.setattr(ics, "_find_open_issue_by_title", _raise_502)

    result = await ics.create_task_via_issue(_body("t-5xx"), USER)

    assert result["dedup_skipped"] is True
    assert result["dedup_skip_reason"] == "upstream_5xx"
    assert calls["n"] == 1, "backoff=0 时关闭退避重试，探针只打一次即降级"


async def test_dedup_retry_hits_hard_error_not_degrade(monkeypatch):
    """初探超时（可降级）→ 退避重试命中 403（确定性凭据错误）→ 按语义码 403
    拦截，不得降级放行（凭据问题不会自愈，继续建单只会再吃一次 403）。"""
    monkeypatch.setenv("DEDUP_RETRY_BACKOFF_SEC", "0.01")
    calls = {"n": 0}

    def _flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("幂等查重失败（token 可能失效）: The read operation timed out")
        raise RuntimeError(_UP_403_RAW)

    monkeypatch.setattr(ics, "_schedule_post_create_dedup_recheck", lambda *a, **k: None)
    _patch_create_path(monkeypatch, lambda *a, **k: {"number": 611})
    monkeypatch.setattr(ics, "_find_open_issue_by_title", _flaky)

    with pytest.raises(HTTPException) as ei:
        await ics.create_task_via_issue(_body("t-flaky-403"), USER)

    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"
    assert "Unauthorized access" not in json.dumps(ei.value.detail, ensure_ascii=False)
    assert calls["n"] == 2


# ===== bot 401 → 401 TOKEN_REJECTED_UPSTREAM（#3427 契约 + #4450 防泄露）=====

async def test_dedup_bot_401_keeps_401_without_upstream_text(monkeypatch):
    def _raise_401(*a, **k):
        raise RuntimeError('幂等查重失败（token 可能失效）: API request failed (401): '
                           'HTTP 401 {"message":"bad token secret"}')

    _patch_create_path(monkeypatch, lambda *a, **k: {"number": 606})
    monkeypatch.setattr(ics, "_find_open_issue_by_title", _raise_401)

    with pytest.raises(HTTPException) as ei:
        await ics.create_task_via_issue(_body("t-bot401"), USER)

    exc = ei.value
    assert exc.status_code == 401, "bot 401 保持 401 分层码（#3427 复审 Spec-1）"
    assert exc.detail["error_code"] == "TOKEN_REJECTED_UPSTREAM"
    assert "Bot Token" in exc.detail["message"]
    # Issue #4450：上游原文（含凭据片段）不回吐响应体；带 trace_id
    assert "bad token secret" not in json.dumps(exc.detail, ensure_ascii=False)
    assert exc.detail["trace_id"].startswith("tr_")


# ===== A4 回归：同标题已存在 → 409 =====

async def test_dedup_hit_still_returns_409(monkeypatch):
    monkeypatch.setattr(ics, "_find_open_issue_by_title", lambda *a, **k: 88)
    _patch_create_path(monkeypatch, lambda *a, **k: {"number": 607})

    with pytest.raises(HTTPException) as ei:
        await ics.create_task_via_issue(_body("t-dup"), USER)

    assert ei.value.status_code == 409
    assert ei.value.detail["issue_number"] == 88
    assert "任务已存在（Issue #88）" in ei.value.detail["message"]


# ===== 其它 4xx：404 语义化、未知码 502 短提示（均不回吐原文）=====

async def test_dedup_404_maps_to_404_repo_not_found(monkeypatch):
    def _raise_404(*a, **k):
        raise RuntimeError("幂等查重失败（token 可能失效）: API request failed (404): HTTP 404 not found")

    _patch_create_path(monkeypatch, lambda *a, **k: {"number": 608})
    monkeypatch.setattr(ics, "_find_open_issue_by_title", _raise_404)

    with pytest.raises(HTTPException) as ei:
        await ics.create_task_via_issue(_body("t-404"), USER)

    assert ei.value.status_code == 404
    assert "仓库不存在或无权访问" in ei.value.detail["message"]
    assert "not found" not in json.dumps(ei.value.detail, ensure_ascii=False).lower()


async def test_dedup_other_4xx_keeps_502_without_raw_text(monkeypatch):
    def _raise_422(*a, **k):
        raise RuntimeError("幂等查重失败（token 可能失效）: API request failed (422): HTTP 422 upstream detail")

    _patch_create_path(monkeypatch, lambda *a, **k: {"number": 609})
    monkeypatch.setattr(ics, "_find_open_issue_by_title", _raise_422)

    with pytest.raises(HTTPException) as ei:
        await ics.create_task_via_issue(_body("t-422"), USER)

    assert ei.value.status_code == 502
    assert "upstream detail" not in json.dumps(ei.value.detail, ensure_ascii=False)
    assert ei.value.detail["trace_id"].startswith("tr_")


# ===== 后台补查重核心（关单 + 回链 / 无副作用路径）=====

def _patch_vcs_close_comment(monkeypatch):
    closed, commented = [], []

    from src.domains.runtime.vcs.api_client import VcsApiClient as _VCS
    monkeypatch.setattr(_VCS, "close_issue",
                        lambda self, n: closed.append(n) or {"number": n})
    monkeypatch.setattr(_VCS, "post_issue_comment",
                        lambda self, n, body: commented.append((n, body)) or {"id": 1})
    return closed, commented


def test_recheck_confirms_duplicate_closes_and_links_back(monkeypatch):
    seen = {}

    def _probe(api_token, owner, repo, title, provider="gitcode", **kw):
        seen.update(kw)
        return 77  # 补查重命中：新建之前就存在的原单

    monkeypatch.setattr(ics, "_find_open_issue_by_title_vcs", _probe)
    closed, commented = _patch_vcs_close_comment(monkeypatch)

    out = ics._post_create_dedup_recheck_once(
        "tok", "gitcode", OWNER, REPO, "重复标题", 201, trace_id="tr_abc")

    assert out["status"] == "duplicate_closed"
    assert out["original_number"] == 77
    assert closed == [201], "必须自动关闭新建的重复单"
    # 补查重必须带 exclude_number（台账/缓存已被新建单污染，须过滤自身）
    assert seen.get("exclude_number") == 201
    n, body = commented[0]
    assert n == 201
    assert "#77" in body, "回链评论必须指向原单"


def test_recheck_no_duplicate_is_noop(monkeypatch):
    monkeypatch.setattr(ics, "_find_open_issue_by_title_vcs", lambda *a, **k: None)
    closed, commented = _patch_vcs_close_comment(monkeypatch)

    out = ics._post_create_dedup_recheck_once(
        "tok", "gitcode", OWNER, REPO, "独占标题", 202)

    assert out["status"] == "no_duplicate"
    assert closed == [] and commented == []


def test_recheck_probe_failure_returns_recheck_failed(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("幂等查重失败（token 可能失效）: The read operation timed out")

    monkeypatch.setattr(ics, "_find_open_issue_by_title_vcs", _boom)
    closed, commented = _patch_vcs_close_comment(monkeypatch)

    out = ics._post_create_dedup_recheck_once(
        "tok", "gitcode", OWNER, REPO, "标题", 203)

    assert out["status"] == "recheck_failed"
    assert closed == [] and commented == []


async def test_recheck_async_wrapper_offloads_to_thread(monkeypatch):
    """async 包装：delay=0 → 卸载到工作线程执行同步核心（#3349 卸载纪律）。"""
    import threading
    seen = {}

    def _core(*a, **k):
        seen["thread"] = threading.current_thread()
        return {"status": "no_duplicate"}

    monkeypatch.setattr(ics, "_post_create_dedup_recheck_once", _core)
    out = await ics._post_create_dedup_recheck(
        "tok", "gitcode", OWNER, REPO, "标题", 204, delay=0)
    assert out["status"] == "no_duplicate"
    assert seen["thread"] is not threading.main_thread(), "补查重核心必须离开事件循环线程"


def test_recheck_sync_wrapper_runs_core(monkeypatch):
    monkeypatch.setattr(ics, "_post_create_dedup_recheck_once",
                        lambda *a, **k: {"status": "no_duplicate"})
    out = ics._post_create_dedup_recheck_sync(
        "tok", "gitcode", OWNER, REPO, "标题", 205, delay=0)
    assert out["status"] == "no_duplicate"


# ===== 适配器 exclude_number 补查重钩子 =====

def test_adapter_exclude_number_skips_cache_and_filters_self(monkeypatch):
    """exclude 模式：跳过标题缓存读（缓存已被新建单写入遮蔽）→ 活翻页过滤自身。"""
    from src.domains.runtime.vcs.api_client import create_client
    pages = [[{"number": 901, "title": "同题", "state": "open"},
              {"number": 902, "title": "同题", "state": "open"}]]
    calls = []

    def _fake_request(self, method, path, data=None, form=False, timeout=30):
        calls.append(path)
        return pages[min(len(calls) - 1, len(pages) - 1)]

    monkeypatch.setattr("src.domains.runtime.vcs.api_client.VcsApiClient._request", _fake_request)
    # 缓存声称 complete 且 标题→901（新建单）——正常模式命中缓存，exclude 模式必须无视
    monkeypatch.setattr("src.domains.runtime.vcs.api_client._open_title_get",
                        lambda *a, **k: {"titles": {"同题": 901}, "complete": True, "ts": 0})

    _client = create_client(f"gitcode:{OWNER}/{REPO}", "tok")
    assert _client.find_open_issue_by_title("同题") == 901, "正常模式仍走缓存"
    assert calls == [], "正常模式缓存命中不打上游"

    assert _client.find_open_issue_by_title("同题", exclude_number=901) == 902, (
        "exclude 模式必须跳过缓存、过滤 exclude 号、翻页命中另一单")
    assert calls, "exclude 模式必须活翻页"


# ===== A3：指标 =====

def test_issue_create_dedup_failed_metric_install_and_labels():
    from prometheus_client import CollectorRegistry
    from src.kernel import issue_create_metrics as m

    reg = CollectorRegistry()
    assert m.install(reg) is True
    assert m.install(reg) is False, "同一 registry 二次 install 必须幂等返回 False"

    assert m.observe_dedup_failed(403) == "403"
    assert m.observe_dedup_failed(401) == "401"
    assert m.observe_dedup_failed(429) == "429"
    assert m.observe_dedup_failed(500) == "5xx"
    assert m.observe_dedup_failed(502) == "5xx"
    assert m.observe_dedup_failed(0) == "nocode"
    assert m.observe_dedup_failed(None) == "nocode"
    assert m.observe_dedup_failed("garbage") == "nocode"
    assert m.observe_dedup_failed(404) == "4xx"

    name = m.DEDUP_FAILED_METRIC
    assert name == "grape_issue_create_dedup_failed_total"
    assert reg.get_sample_value(name, {"code": "403"}) == 1.0
    assert reg.get_sample_value(name, {"code": "5xx"}) == 2.0
    assert reg.get_sample_value(name, {"code": "nocode"}) == 3.0
    assert reg.get_sample_value(name, {"code": "4xx"}) == 1.0
    # 枚举外不得产生新标签值（控基数）
    assert reg.get_sample_value(name, {"code": "500"}) is None


async def test_dedup_failure_metric_incremented_from_create_path(monkeypatch):
    """建单路径的探针失败真实落到指标（按探针失败次数计数：初探 + 重试 = 2）。"""
    from prometheus_client import CollectorRegistry
    from src.kernel import issue_create_metrics as m

    reg = CollectorRegistry()
    m.install(reg)
    monkeypatch.setenv("DEDUP_RETRY_BACKOFF_SEC", "0.01")

    def _always_timeout(*a, **k):
        raise RuntimeError("幂等查重失败（token 可能失效）: The read operation timed out")

    monkeypatch.setattr(ics, "_schedule_post_create_dedup_recheck", lambda *a, **k: None)
    _patch_create_path(monkeypatch, lambda *a, **k: {"number": 610})
    monkeypatch.setattr(ics, "_find_open_issue_by_title", _always_timeout)

    r = await ics.create_task_via_issue(_body("t-metric"), USER)
    assert r["dedup_skipped"] is True
    assert reg.get_sample_value(m.DEDUP_FAILED_METRIC, {"code": "nocode"}) == 2.0


# ===== 分类基元 =====

def test_dedup_upstream_status_extraction():
    assert ics._dedup_upstream_status(
        RuntimeError("幂等查重失败（token 可能失效）: API request failed (403): HTTP 403")) == 403
    assert ics._dedup_upstream_status(RuntimeError("x HTTP 429 y")) == 429
    assert ics._dedup_upstream_status(RuntimeError("The read operation timed out")) == 0
    assert ics._dedup_upstream_status(RuntimeError("")) == 0


def test_dedup_degradable_matrix():
    assert ics._dedup_is_degradable(0) is True
    assert ics._dedup_is_degradable(500) is True
    assert ics._dedup_is_degradable(503) is True
    assert ics._dedup_is_degradable(401) is False
    assert ics._dedup_is_degradable(403) is False
    assert ics._dedup_is_degradable(429) is False
    assert ics._dedup_skip_reason_for(502) == "upstream_5xx"
    assert ics._dedup_skip_reason_for(0) == "upstream_unavailable"


# ===== onboarding create_standard_task 同口径（Issue 原文 L3217 误报修复）=====

def _patch_standard_task_base(monkeypatch):
    monkeypatch.setattr(ics, "ensure_issue_task", lambda *a, **k: 1)
    monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound", lambda *a, **k: None)
    from src.domains.runtime.vcs.api_client import VcsApiClient as _VCS
    monkeypatch.setattr(_VCS, "create_issue",
                        lambda self, title, body="", assignee="", timeout=None: {"number": 909})


def test_standard_task_403_not_mislabeled_as_bot_token(monkeypatch):
    _patch_standard_task_base(monkeypatch)

    def _raise_403(*a, **k):
        raise RuntimeError("API request failed (403): HTTP 403 Forbidden - Unauthorized access")

    monkeypatch.setattr(ics, "_find_open_issue_by_title", _raise_403)
    r = ics.create_standard_task(f"{OWNER}/{REPO}", "引导任务", "desc", "bot-tok")

    assert r["ok"] is False and r["code"] == 403, "403 必须按权限语义返回，不再折叠 502"
    assert "Bot Token 可能失效" not in r["message"], "403 不得误报 Bot Token 失效（原文投诉点）"
    assert "权限不足或非成员" in r["message"]
    assert "Unauthorized access" not in r["message"], "上游原文不进返回体"


def test_standard_task_401_keeps_bot_token_message(monkeypatch):
    _patch_standard_task_base(monkeypatch)

    def _raise_401(*a, **k):
        raise RuntimeError("API request failed (401): HTTP 401 {\"message\":\"secret\"}")

    monkeypatch.setattr(ics, "_find_open_issue_by_title", _raise_401)
    r = ics.create_standard_task(f"{OWNER}/{REPO}", "引导任务", "desc", "bot-tok")

    assert r["ok"] is False and r["code"] == 401, "401 才是真正的 Bot Token 失效语义"
    assert "Bot Token" in r["message"]
    assert "secret" not in r["message"], "上游原文不进返回体"


def test_standard_task_timeout_degrades_and_schedules_recheck(monkeypatch):
    _patch_standard_task_base(monkeypatch)
    scheduled = []
    monkeypatch.setattr(ics, "_schedule_post_create_dedup_recheck_thread",
                        lambda *a, **k: scheduled.append((a, k)))

    def _timeout(*a, **k):
        raise RuntimeError("幂等查重失败（token 可能失效）: The read operation timed out")

    monkeypatch.setattr(ics, "_find_open_issue_by_title", _timeout)
    r = ics.create_standard_task(f"{OWNER}/{REPO}", "降级引导任务", "desc", "bot-tok")

    assert r["ok"] is True and r["created"] is True, "上游不可用必须降级建单，不硬阻断 onboarding"
    assert r["dedup_skipped"] is True
    assert r["dedup_skip_reason"] == "upstream_unavailable"
    assert scheduled, "降级建单后必须调度后台补查重"


def test_standard_task_429_maps_to_429(monkeypatch):
    _patch_standard_task_base(monkeypatch)

    def _raise_429(*a, **k):
        raise RuntimeError("API request failed (429): HTTP 429")

    monkeypatch.setattr(ics, "_find_open_issue_by_title", _raise_429)
    r = ics.create_standard_task(f"{OWNER}/{REPO}", "引导任务", "desc", "bot-tok")
    assert r["ok"] is False and r["code"] == 429 and r.get("retryable") is True


# ===== 回归（PR review Required）：OBS 模式附件迁移不得走本地 rename =====

async def test_obs_attachment_migration_copies_deletes_without_rename(monkeypatch, caplog):
    """OBS 存储模式：待办附件 copy 到新单号 + 删旧对象，绝不执行本地 os.rename。

    缩进回归会让 try/rename 落到 for 循环层级，OBS 分支下 _old_path/_new_dir
    未定义即 NameError，被 except 吞成逐附件「attachment file rename failed」告警。
    """
    class _FakeObs:
        def __init__(self):
            self.saved = {}
            self.deleted = []

        def read_bytes(self, key):
            return b"payload" if key.endswith("/pending/pic.png") else None

        def save_bytes(self, key, data):
            self.saved[key] = data
            return key

        def delete_object(self, key):
            self.deleted.append(key)
            return True

    _patch_create_path(monkeypatch, lambda *a, **k: {"number": 612})
    monkeypatch.setattr(ics, "_find_open_issue_by_title", lambda *a, **k: None)
    monkeypatch.setattr(ics, "_schedule_post_create_dedup_recheck", lambda *a, **k: None)
    _atts = [{"filename": "pic.png", "url": "/static/x/pic.png",
              "size": 7, "is_image": True}]
    monkeypatch.setattr(ics, "_attach_list", lambda *a, **k: list(_atts))
    fake = _FakeObs()
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)

    result = await ics.create_task_via_issue(_body("t-obs-att"), USER)

    assert result["created"] is True
    old_key = ics._attach_obs_key(OWNER, REPO, "pending", "pic.png")
    new_key = ics._attach_obs_key(OWNER, REPO, "612", "pic.png")
    assert fake.saved.get(new_key) == b"payload", "OBS 模式必须 copy 到新单号"
    assert old_key in fake.deleted, "OBS 模式迁移后必须删除 pending 旧对象"
    assert "attachment file rename failed" not in caplog.text, (
        "OBS 模式不得执行本地 os.rename（缩进回归会把未定义的 _old_path 抛成 NameError）")


# ===== Nit：401 user_token 分支 detail 补 trace_id（与 403/429/404/502 口径一致）=====

def test_dedup_hard_error_user_401_carries_trace_id():
    exc = ics._dedup_hard_error_for(401, using_user_token=True,
                                    trace_id="tr_abc123", idempotency_key="k")
    assert exc.status_code == 401
    assert exc.detail["action"] == "reauth_required"
    assert exc.detail["trace_id"] == "tr_abc123"
