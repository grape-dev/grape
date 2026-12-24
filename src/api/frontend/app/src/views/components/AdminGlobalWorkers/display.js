// Global Workers 页面纯展示/只读推导函数（无状态，不发起请求）。
// 从 AdminGlobalWorkersTabs.vue 原样抽出，行为不变：只把 tr/selected/providers/workers
// 作为工厂参数注入，函数体与调用点契约保持完全一致（短键 tr() 仍由 page 命名空间解析）。
export function createGlobalWorkersDisplay({ tr, selected, sandboxProvider, providers, workers }) {
  const CAPABILITY_JOB_TYPES = ['check_template', 'kill_sandbox', 'validate_cred']
  const WORKER_CAPABILITY_DOC_PATH = 'docs/design/global-workers.md'
  const capabilityTypes = CAPABILITY_JOB_TYPES
  const CAPABILITY_TEXT_KEY = {
    check_template: 'cap_name_check_template',
    kill_sandbox: 'cap_name_kill_sandbox',
    validate_cred: 'cap_name_validate_cred',
  }

function shortId(value, size = 12) {
  const v = String(value || '')
  if (!v) return '—'
  return v.length > size ? v.slice(0, size) + '…' : v
}

function providerLabel(providerId) {
  const p = providers.value.find(x => String(x.provider_id) === String(providerId))
  return p ? (p.name || p.platform || '—') : '—'
}

function extraOf(p) {
  const ex = p && p.extra_config
  return ex && typeof ex === 'object' ? ex : {}
}

function proxyLabel(p) {
  const ex = extraOf(p)
  const ip = (p && p.proxy_node_ip) || ex.proxy_node_ip
  if (!ip) return '—'
  const port = (p && p.proxy_port) || ex.proxy_port || 80
  return ip + ':' + port
}

function sandboxDomainLabel(p) {
  const ex = extraOf(p)
  return (p && p.sandbox_domain) || ex.sandbox_domain || '—'
}

function findProvider(key) {
  const k = String(key || '')
  return providers.value.find(p => String(p.provider_id) === k)
    || providers.value.find(p => String(p.name || '').toLowerCase() === k.toLowerCase())
    || null
}

function findWorker(key) {
  const k = String(key || '')
  return workers.value.find(w => String(w.credential_id) === k)
    || workers.value.find(w => String(w.name || '').toLowerCase() === k.toLowerCase())
    || null
}

function providerIdOf(p) { return p && p.provider_id ? String(p.provider_id) : '' }

function isSandboxProviderCurrent(pid) { return !!pid && providerIdOf(sandboxProvider.value) === String(pid) }

function isSelectedProviderCurrent(pid) { return !!pid && providerIdOf(selected.value) === String(pid) }

function rowProviderId(t) { return providerIdOf(t) || providerIdOf(selected.value) }

function sandboxStateClass(state) {
  const s = String(state || '').toLowerCase()
  if (s === 'running' || s === 'creating') return 'gw-run on'
  if (s === 'killed') return 'gw-run off'
  if (s === 'kill_failed' || s === 'setup_failed' || s === 'failed') return 'gw-run bad'
  return 'gw-run off'
}

function sandboxState(s) { return String((s && s.state) || '').toLowerCase() }

function isTerminalSandbox(s) {
  return !!(s && (s.terminal || ['killed', 'lost'].includes(sandboxState(s))))
}

function isSandboxResidual(s) {
  return sandboxState(s) === 'running'
    && !String((s && s.task_id) || '').trim()
    && !String((s && s.template_id) || '').trim()
    && !String((s && s.template_name) || '').trim()
}

function sandboxTaskDisplay(s) {
  const raw = String((s && s.task_id) || '').trim()
  // Probe 台账不再伪造 task_id；身份来自服务端 origin_kind/origin_job_id。
  const originJob = String((s && s.origin_job_id) || '').trim()
  if (String((s && s.origin_kind) || '') === 'probe' && originJob) {
    return { label: tr('sandbox_task_probe', { id: originJob.slice(0, 8) }), tag: '' }
  }
  if (!raw) return { label: '—', tag: '' }
  if (raw.startsWith('probe:')) {
    return { label: tr('sandbox_task_probe_legacy', { id: raw.slice(6, 14) }), tag: '' }
  }
  if (raw.startsWith('probe-')) {
    return { label: tr('sandbox_task_probe_legacy', { id: raw.slice(6, 14) }), tag: '' }
  }
  return { label: raw, tag: tr('sandbox_task_label') }
}

function sandboxStateText(state) {
  const st = String(state || '').trim().toLowerCase()
  if (!st) return '—'
  const key = `sandbox_state_${st}`
  const text = tr(key)
  // 任何未登记状态也不回显英文原值：给中文兜底，原始键只作为筛选参数。
  return text === key ? tr('sandbox_state_unknown') : text
}

function sandboxStateLabel(s) {
  return sandboxStateText(sandboxState(s))
}

function sandboxStatusTitle(s) {
  if (!isTerminalSandbox(s)) return ''
  const raw = String((s && s.last_error) || '').trim()
  return raw ? tr('sandbox_terminal_tooltip', { err: raw }) : tr('sandbox_terminal_hint')
}

function showSandboxError(s) {
  // running/kill_failed/failed 为运行期失败；setup_failed 是建箱失败，用户更需要原因。
  return ['running', 'kill_failed', 'failed', 'setup_failed'].includes(sandboxState(s))
}

function reviewLabel(t) {
  const s = String(t.review_status || 'draft')
  if (s === 'published') return tr('review_published')
  if (s === 'disabled') return tr('review_disabled')
  if (s === 'draft') return tr('review_draft')
  if (s === 'needs_reprobe') return tr('review_needs_reprobe')
  if (s === 'offline_pending') return tr('review_offline_pending')
  if (s === 'offline') return tr('review_offline')
  if (s === 'deprecated') return tr('review_deprecated')
  return s
}

function credStatusLabel(w) {
  return String(w.status) === 'active' ? tr('cred_active') : tr('cred_disabled')
}

function probeLabel(t) {
  // [G3] 历史合成记录不得显示成“正常探测成功”。
  if (t.probe_legacy_synthetic) return tr('probe_legacy_status')
  const s = String(t.probe_status || 'pending')
  if (s === 'ok') return 'ok'
  if (s === 'failed') return tr('probe_failed_status')
  if (s === 'running') return tr('probe_running')
  return tr('probe_pending')
}

function executorState(p) {
  const st = String((p && p.executor_state) || 'unknown')
  return st || 'unknown'
}

function executorCount(p) { return Number((p && p.executor_count) || 0) }

function executorLabel(p) {
  const st = executorState(p)
  if (st === 'available') return tr('executor_available')
  if (st === 'busy') return tr('executor_busy')
  if (st === 'capability_mismatch') return tr('executor_mismatch')
  if (st === 'none') return tr('executor_none')
  return tr('executor_unknown')
}

function executorMetricLabel(p) {
  const st = executorState(p)
  if (st === 'available') return tr('executor_metric_available')
  if (st === 'busy') return tr('executor_metric_busy')
  if (st === 'capability_mismatch') return tr('executor_metric_mismatch')
  if (st === 'none') return tr('executor_metric_none')
  return tr('executor_metric_unknown')
}

function connectionLabel(p) {
  const st = String((p && p.connection_status) || 'unknown')
  if (st === 'connected') return tr('conn_connected')
  if (st === 'failed') return tr('conn_failed')
  if (st === 'stale') return tr('conn_stale')
  return tr('conn_unknown')
}

function executorTitle(p) {
  const parts = [executorLabel(p), tr('executor_workers', { n: executorCount(p) })]
  if (p && p.executor_worker_name) parts.push(tr('probe_worker') + ': ' + p.executor_worker_name)
  if (p && p.executor_last_seen) parts.push(tr('executor_last_seen') + ': ' + p.executor_last_seen)
  parts.push(tr('connection_status') + ': ' + connectionLabel(p))
  if (p && p.connection_checked_at) parts.push(tr('connection_checked_at') + ': ' + p.connection_checked_at)
  return parts.join('\n')
}

function llmState(p) {
  return String((p && p.llm_state) || 'unknown')
}

function llmLabel(p) {
  const st = llmState(p)
  if (st === 'configured') return tr('llm_configured')
  if (st === 'missing_system') return tr('llm_missing_system')
  if (st === 'missing_user') return tr('llm_missing_user')
  if (st === 'not_required') return tr('llm_not_required')
  return tr('llm_unknown')
}

function llmChipVisible(p) {
  const st = llmState(p)
  return st === 'missing_system' || st === 'missing_user' || st === 'unknown'
}

function llmTitle(p) {
  if (!p) return ''
  const parts = [llmLabel(p)]
  if (p.reason && p.reason_text) parts.push(p.reason + ': ' + p.reason_text)
  if (llmState(p) === 'missing_system') parts.push(tr('llm_missing_system_tip'))
  if (llmState(p) === 'missing_user') parts.push(tr('llm_missing_user_tip'))
  return parts.join('\n')
}

function validationState(p) {
  return String((p && p.validation_status) || '')
}

function validationChipVisible(p) {
  const st = validationState(p)
  return st === 'pending' || st === 'validating' || st === 'invalid'
}

function validationLabel(p) {
  const st = validationState(p)
  if (st === 'pending') return tr('validation_pending')
  if (st === 'validating') return tr('validation_validating')
  if (st === 'invalid') return tr('validation_invalid')
  return ''
}

function validationTitle(p) {
  const st = validationState(p)
  if (st === 'invalid') {
    const parts = [tr('validation_label') + ': ' + tr('validation_invalid'),
                   tr('validation_invalid_tip')]
    if (p && p.validation_error) parts.push(tr('validation_error') + ': ' + p.validation_error)
    return parts.join('\n')
  }
  if (st === 'pending' || st === 'validating') {
    return [tr('validation_label') + ': ' + validationLabel(p),
            tr('validation_pending_tip')].join('\n')
  }
  if (st === 'valid') return tr('validation_ok_tip')
  return ''
}

function effectiveState(p) {
  return String((p && p.effective_state) || 'unknown')
}

function effectiveLabel(p) {
  const st = effectiveState(p)
  if (st === 'available') return tr('effective_available')
  if (st === 'blocked_no_llm') return tr('effective_blocked_no_llm')
  if (st === 'blocked_no_worker') return tr('effective_blocked_no_worker')
  if (st === 'capability_mismatch') return tr('effective_capability_mismatch')
  if (st === 'blocked_pending_validation') return tr('effective_blocked_pending_validation')
  if (st === 'blocked_invalid_credential') return tr('effective_blocked_invalid_credential')
  return tr('effective_unknown')
}

function effectiveTitle(p) {
  if (!p) return ''
  const parts = [tr('effective_label') + ': ' + effectiveLabel(p)]
  if (p.worker_state) parts.push(tr('col_status') + ': ' + tr('worker_' + p.worker_state))
  if (p.reason) parts.push(String(p.reason) + (p.reason_text ? ': ' + p.reason_text : ''))
  if (effectiveState(p) === 'blocked_no_llm') parts.push(tr('effective_blocked_no_llm_tip'))
  if (effectiveState(p) === 'blocked_pending_validation') parts.push(tr('effective_blocked_pending_validation_tip'))
  if (effectiveState(p) === 'blocked_invalid_credential') parts.push(tr('effective_blocked_invalid_credential_tip'))
  return parts.join('\n')
}

function capabilityName(jobType) {
  const key = CAPABILITY_TEXT_KEY[jobType]
  return key ? tr(key) : String(jobType || '')
}

function workerVersionRaw(w) {
  return String((w && w.worker_version) || '').trim()
}

function workerVersionBuild(w) {
  const raw = workerVersionRaw(w)
  if (!raw) return ''
  // 新格式 h-<12hex>、老格式 git-<12hex>、以及任何 7 位以上十六进制前缀。
  const m = raw.match(/^(?:h|git)-([0-9a-f]{7,})/i)
  if (m) return m[1].slice(0, 7)
  const plain = raw.replace(/^v/i, '')
  return plain.length > 10 ? plain.slice(0, 7) : plain
}

function workerVersionLabel(w) {
  const build = workerVersionBuild(w)
  return build ? tr('worker_version_build', { id: build }) : tr('worker_version_unreported')
}

function expectedWorkerVersion(w) {
  return String((w && w.upgrade_hint && w.upgrade_hint.expected_version) || '').trim()
}

function workerVersionStale(w) {
  return !!(w && w.worker_version_stale)
}

function workerMissingTypes(w) {
  return Array.isArray(w && w.missing_job_types) ? w.missing_job_types : []
}

function workerVersionStaleTip(w) {
  return tr('worker_version_stale_tip', { expected: expectedWorkerVersion(w) || '—' })
}

function workerSupports(w, jobType) {
  return (Array.isArray(w && w.supported_job_types) ? w.supported_job_types : []).includes(jobType)
}

function workerCapabilityStatus(w, jobType) {
  if (workerSupports(w, jobType)) return 'on'
  return workerMissingTypes(w).includes(jobType) ? 'off' : 'unknown'
}

function workerCapabilityLabel(w, jobType) {
  const st = workerCapabilityStatus(w, jobType)
  if (st === 'on') return tr('worker_cap_supported')
  if (st === 'off') return tr('worker_cap_missing')
  return tr('worker_cap_unknown')
}

function workerCapabilityItems(w) {
  return capabilityTypes.map((jobType) => {
    const state = workerCapabilityStatus(w, jobType)
    return { jobType, name: capabilityName(jobType), state, label: workerCapabilityLabel(w, jobType) }
  })
}

function workerCapabilitySummary(w) {
  const items = workerCapabilityItems(w)
  const on = items.filter((i) => i.state === 'on').length
  const missing = items.filter((i) => i.state === 'off')
  const unknown = items.filter((i) => i.state === 'unknown')
  const abnormal = items.filter((i) => i.state !== 'on')
  let tone = 'ok'
  let text = tr('cap_summary_ok', { n: on, total: items.length })
  if (missing.length && unknown.length) {
    tone = 'bad'
    text = tr('cap_summary_mixed', { n: missing.length, m: unknown.length })
  } else if (missing.length) {
    tone = 'bad'
    text = tr('cap_summary_missing', { n: missing.length })
  } else if (unknown.length) {
    tone = 'warn'
    text = tr('cap_summary_pending', { n: unknown.length })
  }
  return { tone, text, items, abnormal, on, total: items.length, tip: capabilitySummaryTip(w, items, abnormal) }
}

function capabilitySummaryTip(w, items, abnormal) {
  if (!abnormal || !abnormal.length) {
    return [tr('cap_tip_ok'), capabilitySourceText(w)].join('\n')
  }
  const lines = abnormal.map((item) => tr('cap_item', { name: item.name, state: item.label }))
  if (abnormal.some((item) => item.state === 'unknown')) lines.push(tr('cap_tip_unknown'))
  lines.push(capabilitySourceText(w))
  return lines.join('\n')
}

function capabilityItemTitle(w, item) {
  const tip = item.state === 'on' ? tr('cap_tip_supported')
    : (item.state === 'off' ? tr('cap_tip_missing') : tr('cap_tip_unknown'))
  return [tr('cap_item', { name: item.name, state: item.label }), tip,
    capabilitySourceText(w)].filter(Boolean).join('\n')
}

function capabilityTitle(w, jobType) {
  const item = { jobType, name: capabilityName(jobType), state: workerCapabilityStatus(w, jobType),
    label: workerCapabilityLabel(w, jobType) }
  return capabilityItemTitle(w, item)
}

function capabilitySourceText(w) {
  const src = String((w && w.capability_source) || 'unknown')
  const ev = (w && w.capability_evidence) || {}
  const label = src === 'claims' ? tr('cap_source_claims')
    : (src === 'baseline' ? tr('cap_source_baseline')
      : (src === 'declaration' ? tr('cap_source_declaration')
        : (src === 'legacy' ? tr('cap_source_legacy')
          : (src === 'contract' ? tr('cap_source_contract') : tr('cap_source_unknown')))))
  // 证据里的类型同样翻译成业务语言，避免把 job_type 泄回 tooltip。
  const observed = Array.isArray(ev.job_types_at_version)
    ? ev.job_types_at_version.filter((t) => CAPABILITY_TEXT_KEY[t]).map(capabilityName) : []
  return observed.length ? label + ' · ' + observed.join('、') : label
}

function workerEnabled(w) {
  return String((w && w.status) || '') === 'active'
}

function workerCredMissing(w) {
  return !!(w && (w.orphan === true || String(w.credential_ref_state || '') === 'missing'
    || String(w.status || '') === 'missing'))
}

function workerOnline(w) {
  return String((w && w.worker_state) || '') === 'online'
}

function workerValidationCode(w) {
  const text = String((w && (w.validation_error || w.validation_error_code)) || '')
  const m = text.match(/\b(4\d{2}|5\d{2})\b/)
  return m ? m[1] : ''
}

function workerDataBroken(w) {
  return workerCredMissing(w)
}

function workerStatusView(w) {
  const view = (key, tone, label, reason = '') => ({
    key, tone, label, reason, text: reason ? label + ' · ' + reason : label,
  })
  // 悬空/缺失凭据（status=missing / orphan）本身就是「待修复」——不冒充「已禁用」；
  // 显式禁用的 Worker 才走「已禁用 + 待修复副徽标」。
  if (workerCredMissing(w) && String((w && w.status) || '') !== 'disabled') {
    return view('broken', 'bad', tr('status_primary_broken'), tr('status_reason_cred_missing'))
  }
  if (!workerEnabled(w)) {
    return view('disabled', 'neutral', tr('status_primary_disabled'))
  }
  if (workerCredMissing(w)) {
    return view('broken', 'bad', tr('status_primary_broken'), tr('status_reason_cred_missing'))
  }
  const val = validationState(w)
  if (val === 'invalid') {
    const code = workerValidationCode(w)
    return view('invalid', 'bad', tr('status_primary_blocked'),
      code ? tr('status_reason_validation_invalid', { code })
        : tr('status_reason_validation_invalid_plain'))
  }
  if (val === 'pending' || val === 'validating') {
    return view('pending', 'warn', tr('status_primary_pending'))
  }
  const ws = String((w && w.worker_state) || '')
  if (!workerOnline(w)) {
    const reason = (ws === 'offline') ? tr('status_reason_no_worker') : tr('status_reason_worker_unknown')
    return view('offline', 'neutral', tr('status_primary_blocked'), reason)
  }
  return view('available', 'on', tr('status_primary_available'))
}

function workerStatusTone(w) {
  return workerStatusView(w).tone
}

function workerStatusLabel(w) {
  return workerStatusView(w).text
}

function workerStatusBadge(w) {
  if (!workerEnabled(w) && workerCredMissing(w)) {
    return { label: tr('status_badge_repair') + ' · ' + tr('status_reason_cred_missing'), tone: 'bad' }
  }
  return null
}

function workerCredentialDimLabel(w) {
  if (workerCredMissing(w)) return tr('status_cred_missing')
  const val = validationState(w)
  if (val === 'valid') return tr('status_cred_valid')
  if (val === 'invalid') return tr('status_cred_invalid')
  if (val === 'pending' || val === 'validating') return tr('status_cred_pending')
  return tr('status_cred_unreported')
}

function workerDimLabel(w) {
  const ws = String((w && w.worker_state) || '')
  if (ws === 'online') return tr('status_worker_online', { n: Number((w && w.online_engines) || 0) })
  if (ws === 'offline') return tr('status_worker_offline')
  return tr('status_worker_unknown')
}

function workerStatusTip(w) {
  const view = workerStatusView(w)
  const parts = [view.text]
  parts.push(tr('status_dim_enabled') + ': ' + (workerEnabled(w) ? tr('status_dim_yes') : tr('status_dim_no')))
  parts.push(tr('status_dim_credential') + ': ' + workerCredentialDimLabel(w))
  parts.push(tr('status_dim_worker') + ': ' + workerDimLabel(w))
  parts.push(tr('status_dim_data') + ': ' + (workerDataBroken(w) ? tr('status_data_broken') : tr('status_data_ok')))
  const val = validationState(w)
  if (val === 'invalid') {
    const code = workerValidationCode(w)
    parts.push(code ? tr('status_reason_validation_invalid', { code })
      : tr('status_reason_validation_invalid_plain'))
    if (w && w.validation_error) parts.push(tr('validation_error') + ': ' + w.validation_error)
  } else if (val === 'pending' || val === 'validating') {
    parts.push(tr('validation_pending_tip'))
  }
  const eff = effectiveState(w)
  if (eff === 'blocked_no_llm') parts.push(tr('effective_blocked_no_llm_tip'))
  // 列表不再铺版本/能力：完整构建标识与能力明细只在这里（tooltip）和详情里给。
  const raw = workerVersionRaw(w)
  parts.push(tr('worker_version') + ': ' + workerVersionLabel(w))
  if (raw) parts.push(tr('worker_version_build_tip', { full: raw }))
  const cap = workerCapabilitySummary(w)
  parts.push(cap.text)
  for (const item of cap.abnormal) parts.push(tr('cap_item', { name: item.name, state: item.label }))
  return parts.join('\n')
}

function workerVersionTitle(w) {
  const raw = workerVersionRaw(w)
  const parts = []
  if (raw) parts.push(tr('worker_version_build_tip', { full: raw }))
  parts.push(workerVersionLabel(w))
  const expected = expectedWorkerVersion(w)
  if (expected) parts.push(tr('worker_version_expected') + ': ' + expected)
  if (workerVersionStale(w)) parts.push(workerVersionStaleTip(w))
  const missing = workerMissingTypes(w)
  if (missing.length) {
    parts.push(tr('worker_version_low_tip', {
      n: missing.length,
      types: missing.map(capabilityName).join('、'),
      doc: WORKER_CAPABILITY_DOC_PATH,
    }))
  }
  parts.push(capabilitySourceText(w))
  return parts.join('\n')
}

function probeExecutorReady(p) {
  const prov = p || selected.value
  if (!prov) return false
  const st = executorState(prov)
  // unknown = 服务端读不到运行域（不是「没有」）：前端不误锁，服务端仍会兜底 409。
  if (st === 'unknown') return true
  return executorCount(prov) > 0 && st !== 'capability_mismatch'
}

function probeBlockedTip(p) {
  const st = executorState(p || selected.value)
  if (st === 'capability_mismatch') return tr('probe_no_capability_tip')
  if (st === 'none') return tr('probe_no_executor_tip')
  return ''
}

function executorBlockedReason(p) {
  const st = executorState(p || selected.value)
  if (st === 'none') return tr('executor_blocked_none')
  if (st === 'capability_mismatch') return tr('executor_blocked_mismatch')
  if (st === 'unknown') return tr('executor_blocked_unknown')
  // LLM 未配置不锁动作，但必须内联可见（黄色：任务将排队等待，不是 Worker 不可用）。
  if (effectiveState(p || selected.value) === 'blocked_no_llm') return tr('effective_blocked_no_llm_tip')
  return ''
}

function executorAlertTone(p) {
  const st = executorState(p || selected.value)
  if (st === 'unknown') return 'is-warning'
  if (effectiveState(p || selected.value) === 'blocked_no_llm') return 'is-warning'
  return 'is-danger'
}

function executorAlertTitle(p) {
  if (executorState(p || selected.value) === 'unknown') return tr('executor_alert_unknown_title')
  if (effectiveState(p || selected.value) === 'blocked_no_llm') return tr('llm_missing_system')
  return tr('executor_alert_title')
}

function executorAlertBody(p) {
  const st = executorState(p || selected.value)
  if (st === 'capability_mismatch') return tr('executor_alert_mismatch')
  if (st === 'unknown') return tr('executor_alert_unknown')
  if (effectiveState(p || selected.value) === 'blocked_no_llm') return tr('llm_missing_system_tip')
  return tr('executor_alert_none')
}

function providerOfWorker(w) {
  if (!w) return null
  return findProvider(w.provider_id)
}

function providerActionReady(p) {
  // 依赖「Provider 网络 / 在线执行器」的动作统一门禁；provider 找不到时不误锁（服务端兜底）。
  if (!p) return true
  // 凭据未校验/校验失败：平台只读动作（scan/probe/kill/查看沙箱）一律不可发。
  const vst = validationState(p)
  if (vst === 'pending' || vst === 'validating' || vst === 'invalid') return false
  return probeExecutorReady(p)
}

function providerActionTip(p) {
  if (!p || providerActionReady(p)) return ''
  const vst = validationState(p)
  if (vst === 'invalid') return tr('validation_invalid_tip')
  if (vst === 'pending' || vst === 'validating') return tr('validation_pending_tip')
  return probeBlockedTip(p) || tr('probe_no_executor_tip')
}

function templateUnavailable(t) {
  const rv = String(t.review_status || '')
  if (['disabled', 'offline', 'offline_pending', 'deprecated'].includes(rv)) return true
  return ['failed', 'missing'].includes(String(t.source_status || ''))
}

  return {
    CAPABILITY_JOB_TYPES,
    WORKER_CAPABILITY_DOC_PATH,
    capabilityItemTitle,
    capabilityName,
    capabilitySourceText,
    capabilitySummaryTip,
    capabilityTitle,
    capabilityTypes,
    connectionLabel,
    credStatusLabel,
    effectiveLabel,
    effectiveState,
    effectiveTitle,
    executorAlertBody,
    executorAlertTitle,
    executorAlertTone,
    executorBlockedReason,
    executorCount,
    executorLabel,
    executorMetricLabel,
    executorState,
    executorTitle,
    expectedWorkerVersion,
    extraOf,
    findProvider,
    findWorker,
    isSandboxProviderCurrent,
    isSandboxResidual,
    isSelectedProviderCurrent,
    isTerminalSandbox,
    llmChipVisible,
    llmLabel,
    llmState,
    llmTitle,
    probeBlockedTip,
    probeExecutorReady,
    probeLabel,
    providerActionReady,
    providerActionTip,
    providerIdOf,
    providerLabel,
    providerOfWorker,
    proxyLabel,
    reviewLabel,
    rowProviderId,
    sandboxDomainLabel,
    sandboxState,
    sandboxStateClass,
    sandboxStateLabel,
    sandboxStateText,
    sandboxStatusTitle,
    sandboxTaskDisplay,
    shortId,
    showSandboxError,
    templateUnavailable,
    validationChipVisible,
    validationLabel,
    validationState,
    validationTitle,
    workerCapabilityItems,
    workerCapabilityLabel,
    workerCapabilityStatus,
    workerCapabilitySummary,
    workerCredMissing,
    workerCredentialDimLabel,
    workerDataBroken,
    workerDimLabel,
    workerEnabled,
    workerMissingTypes,
    workerOnline,
    workerStatusBadge,
    workerStatusLabel,
    workerStatusTip,
    workerStatusTone,
    workerStatusView,
    workerSupports,
    workerValidationCode,
    workerVersionBuild,
    workerVersionLabel,
    workerVersionRaw,
    workerVersionStale,
    workerVersionStaleTip,
    workerVersionTitle,
  }
}
