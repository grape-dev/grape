"""Static guards for the “click Probe → nothing happens / waiting worker → timeout” fix.

并入 executor_ui_g1_g4：G1 inline 阻断原因 / G2 刷新循环 / G3 legacy 徽标 / G4 unclaimed 提示。"""
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
VUE = REPO / "src" / "api" / "frontend" / "app" / "src" / "views" / "AdminGlobalWorkersTabs.vue"
LOCALES = REPO / "src" / "api" / "frontend" / "shell" / "locales"

# Global Workers 页面已拆分为页面 + 展示子组件 + display.js + composables；探测/轮询
# 逻辑分布在页面、useGlobalWorkersActions.js 与 display.js，守卫按「整页源集合」断言。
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
    """Global Workers 文案的载体：shell/locales/{zh,en}/admin.json 的
    admin.global_workers.*（PR #4478 复审要求的「迁进语言包」，后续单已迁完）。
    守卫直接读真实语言包，不再解析已删除的 lib/adminGlobalWorkersText.js。"""
    return json.loads((LOCALES / lang / "admin.json").read_text(encoding="utf-8"))["global_workers"]


def _gw_text(lang: str) -> str:
    """该语言 global_workers 的全部文案（给「某串不得出现」这类断言用）。"""
    return "\n".join(_gw(lang).values())


def _locale_text() -> str:
    """zh+en 的 admin.global_workers 词条原文（JSON 形态）。

    只取本页命名空间：整包原文会把其它模块既有的符号（如 admin.page 里的 ⚠）
    带进 emoji 守卫的扫描面，造成与本页无关的假红。
    """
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


# ----------------------------------------------------------------------------
# 合并自 tests/api/test_admin_probe_executor_ui_g1_g4.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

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
    # 列表刷新实现已收敛到 useGlobalWorkersState.refresh()，页面只保留别名接线
    # （refresh: refreshProviders）和调用点，不要求恢复旧函数名。
    assert "refresh: refreshProviders" in src
    assert "pview.value = 'templates'; ensureExecutorRefresh(); refreshProviders(); loadTemplates()" in src
    # 语言切换重渲染已交给 useI18n（composable 内部监听 grape:langchange），
    # 页面不再自建 syncLang；卸载钩子只需要停止定时器。
    assert "function syncLang(" not in src
    assert "addEventListener('grape:langchange'" not in src
    assert "removeEventListener('grape:langchange'" not in src

    # 启动：单实例定时器；已有定时器直接返回（不允许多个刷新循环叠加）。
    start = src.split("function ensureExecutorRefresh()", 1)[1].split("function clearExecutorRefresh()", 1)[0]
    assert "if (executorTimer) return" in start
    assert "executorTimer = setInterval(" in start
    assert "EXECUTOR_REFRESH_MS" in start
    assert "refreshProviders()" in start
    # 离开 Templates 视图即自停，不允许在别的视图后台空转。
    assert "pview.value !== 'templates'" in start
    assert "clearExecutorRefresh(); return" in start

    # 停止：清定时器并复位句柄；卸载钩子必须调用停止函数（不能只解绑语言事件）。
    stop = src.split("function clearExecutorRefresh()", 1)[1].split("\n}\n", 1)[0]
    assert "clearInterval(executorTimer)" in stop
    assert "executorTimer = null" in stop
    unmount = src.split("onUnmounted(() => { clearScanTimer();", 1)[1].split("})", 1)[0]
    assert "clearProbePolling()" in unmount
    assert "clearExecutorRefresh()" in unmount

    # 周期刷新只重绑 provider_id / provider 行，不重置搜索分页；并发重入不叠加。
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
    # 不改模板 ok 语义：前端不写 probe_status
    assert not any(line.strip().startswith("t.probe_status =") for line in src.splitlines())
