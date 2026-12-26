import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
VUE = REPO / "src" / "api" / "frontend" / "app" / "src" / "views" / "AdminGlobalWorkersTabs.vue"
LOCALES = REPO / "src" / "api" / "frontend" / "shell" / "locales"

APP = VUE.parent.parent
VIEW_COMPONENTS = VUE.parent / "components"
GW_SPLIT = VIEW_COMPONENTS / "AdminGlobalWorkers"
SPLIT_SOURCES = (
    GW_SPLIT / "OverviewLanding.vue",
    GW_SPLIT / "ProviderList.vue",
    GW_SPLIT / "ProviderForm.vue",
    GW_SPLIT / "ProviderDetail.vue",
    GW_SPLIT / "ProviderOverview.vue",
    GW_SPLIT / "TemplatePanel.vue",
    GW_SPLIT / "WorkerList.vue",
    GW_SPLIT / "WorkerForm.vue",
    GW_SPLIT / "SandboxPanel.vue",
    GW_SPLIT / "CommandModal.vue",
    GW_SPLIT / "RowMenu.vue",
    GW_SPLIT / "RiskPopover.vue",
    GW_SPLIT / "display.js",
    GW_SPLIT / "global-workers.css",
    APP / "composables" / "useGlobalWorkersData.js",
    APP / "composables" / "useGlobalWorkersActions.js",
    APP / "composables" / "useGlobalWorkersState.js",
)


def _gw(lang: str) -> dict:
    return json.loads((LOCALES / lang / "admin.json").read_text(encoding="utf-8"))["global_workers"]


def _gw_text(lang: str) -> str:
    return "\n".join(_gw(lang).values())


def _locale_text() -> str:
    return "\n".join(json.dumps(_gw(lang), ensure_ascii=False) for lang in ("zh", "en"))


def _src() -> str:
    parts = [VUE.read_text(encoding="utf-8")]
    for path in SPLIT_SOURCES:
        parts.append(path.read_text(encoding="utf-8"))
    parts.append(_locale_text())
    return "\n".join(parts)


def test_cached_response_is_terminal_and_skips_polling():
    src = _src()
    anchor = "if (r && (r.cached || !r.job_id)) {"
    assert anchor in src
    seg = src.split(anchor, 1)[1].split("await loadTemplates()", 1)[0]
    assert "delete probeJobs[t.id]" in seg, "缓存命中必须先清掉探测态"
    assert "ensureProbePolling" not in seg, "缓存命中不得开轮询（没有 job 可等）"
    assert "probe_cached" in seg, "缓存命中要给出“复用历史结果”的明确文案"


def test_terminal_response_handled_without_prev_state():
    src = _src()
    assert "if (r && (r.status === 'succeeded' || r.status === 'failed')) {" in src
    assert "tracked.job_id === j.job_id" in src, "被跟踪 job 的终态不得依赖 prev=queued/running"
    assert "(prev === 'queued' || prev === 'running') ||" in src


def test_probe_cached_i18n_present():
    src = _src()
    assert _gw("zh")["probe_cached"].startswith("已复用历史探测结果")
    assert _gw("en")["probe_cached"].startswith("Reused previous probe result")


def test_409_wording_path_kept():
    src = _src()
    assert "code === 'NO_PROBE_EXECUTOR'" in src
    assert "tr('probe_no_executor')" in src
    assert "tr('probe_no_capability')" in src



STATE = REPO / "src" / "api" / "frontend" / "app" / "src" / "composables" / "useGlobalWorkersState.js"


def _state_src() -> str:
    return STATE.read_text(encoding="utf-8")


def test_g1_inline_blocked_reason():
    src = _src()
    assert "executorBlockedReason(selected)" in src
    assert "executor_blocked_none" in src and "executor_blocked_mismatch" in src
    assert "executor_blocked_unknown" in src
    assert "执行器不可用" in src and "No executor" in src


def test_g2_refresh_loop_lifecycle():
    src = _src()
    state = _state_src()
    assert "EXECUTOR_REFRESH_MS" in src and "15000" in src
    assert "ensureExecutorRefresh()" in src and "clearExecutorRefresh()" in src
    assert "refresh: refreshProviders" in src
    assert "pview.value = 'templates'; ensureExecutorRefresh(); refreshProviders(); loadTemplates()" in src
    assert "function syncLang(" not in src
    assert "addEventListener('grape:langchange'" not in src
    assert "removeEventListener('grape:langchange'" not in src

    start = src.split("function ensureExecutorRefresh()", 1)[1].split("function clearExecutorRefresh()", 1)[0]
    assert "if (executorTimer) return" in start
    assert "executorTimer = setInterval(" in start
    assert "EXECUTOR_REFRESH_MS" in start
    assert "refreshProviders()" in start
    assert "pview.value !== 'templates'" in start
    assert "clearExecutorRefresh(); return" in start

    stop = src.split("function clearExecutorRefresh()", 1)[1].split("\n}\n", 1)[0]
    assert "clearInterval(executorTimer)" in stop
    assert "executorTimer = null" in stop
    unmount = src.split("onUnmounted(() => { clearScanTimer();", 1)[1].split("})", 1)[0]
    assert "clearProbePolling()" in unmount
    assert "clearExecutorRefresh()" in unmount

    seg = state.split("async function refresh()", 1)[1].split("function providerWorkerCount", 1)[0]
    assert "selected.value = rows.find((p) => p.provider_id === pid) || selected.value" in seg
    assert "templatePage" not in seg and "templateSearch" not in seg
    assert "refreshInFlight" in seg


def test_g4_unclaimed_hint_once_and_still_polls():
    src = _src()
    assert "UNCLAIMED_HINT_MS" in src
    assert "probe_queued_unclaimed" in src
    assert "probe_unclaimed_wait" in src
    assert "unclaimed_notified" in src
    seg = src.split("if (j.status === 'queued' || j.status === 'running') {", 1)[1].split("active = true", 1)[0]
    assert "!j.claimed_by" in seg.replace("_q.claimed_by", "j.claimed_by") or "_q.claimed_by" in seg
    assert "active = true" in src.split("if (j.status === 'queued' || j.status === 'running') {", 1)[1]
    assert "600000" in src, "600s 超时保留"


def test_g3_legacy_badge_and_publish_warning():
    src = _src()
    assert "probe_legacy_synthetic" in src
    assert "probe_legacy_status" in src and "probe_legacy_tip" in src
    assert "publishTitle(t)" in src and "probe_legacy_publish_warn" in src
    assert not any(line.strip().startswith("t.probe_status =") for line in src.splitlines())
