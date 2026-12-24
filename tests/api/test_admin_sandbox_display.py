"""Static guards for sandbox list semantics (terminal / residual / task / status).

Rules:
- header is "最后更新"; terminal freshness is "已结束", never `unknown`;
- running with no task/template gets a compact "疑似残留" warning with popover;
- task column humanizes probe ledgers: `探测任务 #8位` / legacy variant, raw id in title;
- template column has no "Probe（历史）" label; missing template is `—`;
- terminal rows show status labels (已关闭/已丢失/关闭失败) and NO separate 已对账 pill;
  platform confirmation stays in the status tooltip; every state-machine value has a
  Chinese label (never the raw English value);
- live/creation failures (running / kill_failed / failed / setup_failed) expose a small
  exclamation button whose popover shows the full last_error; an empty error renders
  nothing and no full-width red strip is used anymore;
- sandboxStats is derived from the real state machine (no fake `failed` bucket);
- probe polling consumes only `job_type=probe` payloads and never keys `probeJobs` by "".
"""
import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
VUE = REPO / "src/api/frontend/app/src/views/AdminGlobalWorkersTabs.vue"
LOCALES = REPO / "src" / "api" / "frontend" / "shell" / "locales"

# 沙箱列表语义分布在 SandboxPanel.vue（模板）、TemplatePanel.vue（探测列/弹层）、
# RiskPopover.vue（紧凑弹层）、display.js（状态/任务/终态推导）、useGlobalWorkersData.js
# （状态机计数）与 useGlobalWorkersActions.js（轮询/动作）：守卫按整页源集合断言。
APP = VUE.parent.parent
VIEW_COMPONENTS = VUE.parent / "components"
GW_SPLIT = VIEW_COMPONENTS / "AdminGlobalWorkers"
SPLIT_SOURCES = (
    GW_SPLIT / "SandboxPanel.vue",
    GW_SPLIT / "TemplatePanel.vue",
    GW_SPLIT / "RiskPopover.vue",
    GW_SPLIT / "ProviderOverview.vue",
    GW_SPLIT / "display.js",
    GW_SPLIT / "global-workers.css",
    APP / "composables" / "useGlobalWorkersData.js",
    APP / "composables" / "useGlobalWorkersActions.js",
    APP / "composables" / "useGlobalWorkersState.js",
)


def _gw(lang: str) -> dict:
    """Global Workers 文案的载体：shell/locales/{zh,en}/admin.json 的
    admin.global_workers.*（PR #4478 复审要求的「迁进语言包」，后续单已迁完）。
    守卫直接读真实语言包，不再读已删除的 lib/adminGlobalWorkersText.js。"""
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

EMOJI = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]")


def _src() -> str:
    parts = [VUE.read_text(encoding="utf-8")]
    for path in SPLIT_SOURCES:
        parts.append(path.read_text(encoding="utf-8"))
    parts.append(_locale_text())
    return "\n".join(parts)


def test_last_update_header_and_terminal_freshness():
    src = _src()
    assert _gw("zh")["sandbox_last_refresh"] == "最后更新"
    assert _gw("en")["sandbox_last_refresh"] == "Last update"
    assert ':title="tr(\'sandbox_last_update_hint\')"' in src
    assert "running 为最近续租时间；killed/lost 为终态最后更新时间" in src
    assert 'v-if="isTerminalSandbox(s)" class="gw-pill gw-fresh-terminal"' in src
    assert "gw-fresh-terminal" in src
    assert "sandbox_terminal" in _gw("zh") and "sandbox_terminal_hint" in _gw("zh")
    terminal_el = src.split('class="gw-pill gw-fresh-terminal"', 1)[1].split("</span>", 1)[0]
    assert "gw-fresh-" not in terminal_el, "终态行仍渲染 freshness"


def test_residual_running_is_not_plain_healthy():
    src = _src()
    assert "function isSandboxResidual(s)" in src
    body = src.split("function isSandboxResidual(s)", 1)[1].split("\n}", 1)[0]
    assert "sandboxState(s) === 'running'" in body
    assert "s.task_id" in body and "s.template_id" in body and "s.template_name" in body
    assert "gw-run.is-residual" in src
    assert "gw-sandbox-residual" in src
    assert "toggleRiskPop('sandbox-residual-' + s.sandbox_id" in src
    assert 'aria-controls="gw-risk-pop"' in src


def test_probe_task_is_humanized_and_template_has_no_probe_label():
    src = _src()
    assert "function sandboxTaskDisplay(s)" in src
    body = src.split("function sandboxTaskDisplay(s)", 1)[1].split("\n}", 1)[0]
    assert "startsWith('probe:')" in body and "startsWith('probe-')" in body
    assert "raw.slice(6, 14)" in body
    # 新 Probe 行 task_id 为空：标签由服务端 origin_kind/origin_job_id 驱动。
    assert "s.origin_kind" in body and "originJob.slice(0, 8)" in body
    assert _gw("zh")["sandbox_task_probe"] == "探测任务 #{id}"
    assert _gw("zh")["sandbox_task_probe_legacy"] == "探测任务（历史） #{id}"
    assert _gw("zh")["sandbox_task_label"] == "任务"
    assert '{{ sandboxTaskDisplay(s).label }}' in src
    assert ':title="s.task_id || s.origin_job_id || \'\'"' in src, "task_id/origin_job_id 必须在 title"
    # 模板列不再显示 Probe（历史），无模板就是 —
    assert "Probe（历史）" not in src
    assert "isProbeWithoutTemplate" not in src
    assert "sandbox_template_probe_history" not in src
    assert '{{ s.template_name || \'—\' }}' in src


def test_terminal_status_labels_and_no_reconciled_pill():
    src = _src()
    assert "function sandboxStateLabel(s)" in src
    body = src.split("function sandboxStateLabel(s)", 1)[1].split("\n}", 1)[0]
    assert "sandboxStateText(" in body
    assert _gw("zh")["sandbox_state_killed"] == "已关闭"
    assert _gw("zh")["sandbox_state_lost"] == "已丢失"
    assert _gw("zh")["sandbox_state_kill_failed"] == "关闭失败"
    assert '{{ sandboxStateLabel(s) }}' in src
    assert ':title="sandboxStatusTitle(s)"' in src
    assert _gw("zh")["sandbox_terminal_tooltip"] == "终态已对账；平台确认信息：{err}"
    assert "function sandboxStatusTitle(s)" in src
    # 不再有独立的“已对账 / 404 确认”可见 pill 或文案
    assert "gw-reconciled" not in src
    assert "sandbox_reconciled" not in _gw("zh")
    assert "sandbox_notfound_confirmed" not in src
    assert "gw-pill.gw-reconciled" not in src


def test_status_labels_cover_state_machine_in_chinese():
    src = _src()
    labels = {
        "running": "运行中",
        "creating": "创建中",
        "setup_failed": "创建失败",
        "kill_failed": "关闭失败",
        "lost": "已丢失",
        "killed": "已关闭",
        "stale": "已替换",
        "orphaned": "已失联",
    }
    for state, label in labels.items():
        assert _gw("zh").get(f"sandbox_state_{state}") == label, f"missing Chinese label for {state}"
    assert _gw("zh")["sandbox_state_unknown"] == "未知"
    assert "已终止" not in src, "killed 只能叫“已关闭”，不得混用已终止"
    body = src.split("function sandboxStateText(state)", 1)[1].split("\n}", 1)[0]
    assert "sandbox_state_${st}" in body
    assert "sandbox_state_unknown" in body, "未知状态必须中文兜底，不得回显英文原值"
    assert "return (s && s.state) || '—'" not in src


def test_sandbox_stats_match_real_state_machine():
    src = _src()
    order = src.split("const SANDBOX_STATE_ORDER =", 1)[1].split("\n", 1)[0]
    for state in ("running", "creating", "setup_failed", "kill_failed",
                  "lost", "killed", "stale", "orphaned"):
        assert f"'{state}'" in order, f"stats missing {state}"
    assert "'failed'" not in order, "statistics must not keep the non-existent failed bucket"
    stats = src.split("const sandboxStats = computed(", 1)[1].split("const loading = ref(false)", 1)[0]
    assert "sandboxStateText(k)" in stats
    assert "sandbox_failed" not in stats
    # 统计按钮计数仍来自 API counts，不硬编码数字。
    assert "sandboxCounts.value" in stats
    assert "sandboxGrandTotal.value" in stats


def test_sandbox_error_is_compact_popover():
    src = _src()
    assert "function showSandboxError(s)" in src
    body = src.split("function showSandboxError(s)", 1)[1].split("\n}", 1)[0]
    assert "'running'" in body and "'kill_failed'" in body and "'failed'" in body
    assert "'setup_failed'" in body, "setup_failed 也必须能看到原因"
    sandbox_rows = src.split('v-for="s in sandboxRows"', 1)[1].split("</tr>", 1)[0]
    assert 'v-if="showSandboxError(s) && s.last_error"' in sandbox_rows, "错误为空不得渲染按钮"
    # 复用现有感叹号按钮 + 风险弹层：点击看完整 last_error，不是只 hover title。
    assert "gw-risk-btn is-danger gw-risk-btn-sm gw-sandbox-error-btn" in sandbox_rows
    assert "toggleRiskPop('sandbox-error-' + s.sandbox_id" in sandbox_rows
    assert "tr('sandbox_error_title'), s.last_error" in sandbox_rows
    assert 'aria-controls="gw-risk-pop"' in sandbox_rows
    assert ':aria-expanded="riskPop.open && riskPop.key === \'sandbox-error-\' + s.sandbox_id"' in sandbox_rows
    assert "<use href=\"#gw-i-warn\"/>" in sandbox_rows
    assert ":title=\"s.last_error\"" not in sandbox_rows, "完整错误不能只靠 title"
    # 不再铺大块红条
    assert "gw-probe-error" not in sandbox_rows
    assert _gw("zh")["sandbox_error_title"] == "沙箱错误"
    assert _gw("zh")["sandbox_error_tip"] == "查看完整错误原因"
    assert _gw("en")["sandbox_error_title"] == "Sandbox error"
    assert _gw("en")["sandbox_error_tip"] == "Show the full error reason"


def test_probe_polling_only_consumes_probe_jobs():
    src = _src()
    is_probe = src.split("function isProbeJob(j)", 1)[1].split("\n}", 1)[0]
    assert "job_type" in is_probe and "=== 'probe'" in is_probe, "只处理 probe job_type"
    assert "probeJobTemplateKey" in is_probe, "旧后端无 job_type 时用模板键兜底"
    key_fn = src.split("function probeJobKey(j)", 1)[1].split("\n}", 1)[0]
    tpl_fn = src.split("function probeJobTemplateKey(j)", 1)[1].split("\n}", 1)[0]
    assert "template_db_id" in tpl_fn, "必须用 template_db_id 关联"
    assert "job_id" in key_fn, "缺失模板键时按 job_id 找回已跟踪模板"
    poll = src.split("async function pollProbeJobs(", 1)[1].split("async function publish(", 1)[0]
    assert "if (!isProbeJob(j)) continue" in poll
    assert "const tid = probeJobKey(j)" in poll
    assert "if (!tid) continue" in poll, "无模板键的维护 job 不得落到空串 key"
    assert "ensureProbePolling()" in poll and "clearProbePolling()" in poll
    assert "probeJobs['']" not in src and 'probeJobs[""]' not in src
    # 维护 job 的 template_db_id 为空，不得让轮询永不停止。
    assert "probeJobTemplateKey" in src


def test_compact_interaction_kept_and_no_emoji():
    src = _src()
    assert "gw-alert" not in src and "gw-legacy-banner" not in src
    assert "role=\"tooltip\"" in src and "aria-expanded" in src
    assert "riskPop" in src and "toggleRiskPop" in src
    assert not EMOJI.findall(src)
    assert "<svg" in src and "<use href=\"#gw-i-warn\"/>" in src
    css = src.split("<style scoped>", 1)[1]
    assert ".gw-run.is-residual" in css
    assert ".gw-pill.gw-fresh-terminal" in css
    assert ".gw-task-cell" in css and ".gw-task-id" in css
    assert ".gw-sandbox-error-btn" in css


def test_i18n_chinese_and_english_present():
    src = _src()
    for key in ("sandbox_last_update_hint", "sandbox_terminal", "sandbox_residual",
                "sandbox_terminal_tooltip", "sandbox_task_probe",
                "sandbox_task_probe_legacy", "sandbox_task_label",
                "sandbox_state_killed", "sandbox_state_lost", "sandbox_state_kill_failed",
                "sandbox_state_running", "sandbox_state_creating",
                "sandbox_state_setup_failed", "sandbox_state_stale",
                "sandbox_state_orphaned", "sandbox_error_title", "sandbox_error_tip"):
        assert key in _gw("zh") and key in _gw("en"), f"missing zh+en i18n {key}"
    for text in ("已结束", "Ended", "疑似残留", "Suspected orphan",
                 "探测任务 #", "Probe job #", "已关闭", "Closed", "已丢失", "Lost",
                 "创建失败", "Setup failed", "关闭失败", "Close failed"):
        assert text in src, f"missing copy {text}"