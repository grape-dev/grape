// Global Workers 页面动作层：Provider/Worker/模板写动作、扫描/探测轮询、确认层。
// 状态在 composable 内声明一次；子组件只通过 props 回调触发，页面不复制状态。
import { computed, nextTick, reactive, ref } from 'vue'
import { isAdminForbiddenError, noteAdminAuthError } from './useAdminApi.js'
import { filterProviderFields, providerGroupsFor } from './adminPlatformFields.js'

export function useGlobalWorkersActions({
  api,
  tr,
  humanizeErrorText,
  error,
  load,
  refreshProviders,
  providerWorkerCount,
  pview,
  wview,
  tab,
  selected,
  sandboxProvider,
  sandboxWorker,
  sandboxBack,
  providers,
  workers,
  enterWorkersContext,
  data,
  display,
  authError,
}) {
  const {
    templates, engineDrafts, templatePage, templateSearch, appliedTemplateQ,
    templatesLoading, templateQuerying, filteredTemplates, loadTemplates,
    sandboxRows, sandboxTotal, sandboxCounts, sandboxLoading, sandboxQuerying,
    sandboxError, sandboxAppliedQ, probeJobs,
  } = data
  const {
    providerActionReady, providerActionTip, validationState, executorState,
    executorCount, probeExecutorReady, probeBlockedTip, templateUnavailable,
    findProvider, providerIdOf, isSelectedProviderCurrent, rowProviderId,
    engineName, probeLabel,
  } = { ...display, engineName: data.engineName }

  const busy = ref(false)
  const rowAction = reactive({ id: '', action: '' })
  const workerAction = reactive({ id: 0, action: '' })
  const copied = ref(false)
  const copiedField = ref('')
  const createdWorker = ref(null)
  const installResult = computed(() => createdWorker.value)
  const notice = reactive({ type: '', text: '' })
  let noticeTimer = null

  const editForm = reactive({ provider_id: '', name: '', platform: '', endpoint: '', api_key: '', max_sandboxes: 10, proxy_node_ip: '', proxy_port: 80, sandbox_domain: 'cube.app', extra_config: {} })
  const pform = reactive({ name: '', platform: 'cubesandbox', endpoint: '', api_key: '', max_sandboxes: 10, proxy_node_ip: '', proxy_port: 80, sandbox_domain: 'cube.app' })
  const platforms = ref([])
  const showApiKey = ref(false)
  const PLATFORM_ENDPOINTS = { devbox: 'https://devbox.developer.myhuaweicloud.com', cubesandbox: '' }

  function platformGroups(platform) {
    return providerGroupsFor(platforms.value, platform)
  }

  function platformFields(platform) {
    return filterProviderFields(platformGroups(platform).flatMap(g => g.fields || []))
  }

  // Legacy provider fields are edited by dedicated inputs; never delete them while
  // resetting schema fields.
  const PROVIDER_BASE_KEYS = new Set([
    'provider_id', 'name', 'platform', 'endpoint', 'api_key', 'max_sandboxes',
    'proxy_node_ip', 'proxy_port', 'sandbox_domain', 'extra_config',
  ])

  function clearPlatformFields(form) {
    const names = new Set()
    for (const platform of platforms.value) {
      for (const field of platformFields(platform.platform || '')) {
        if (!PROVIDER_BASE_KEYS.has(field.name)) names.add(field.name)
      }
    }
    if (form && form.platform) {
      for (const field of platformFields(form.platform)) {
        if (!PROVIDER_BASE_KEYS.has(field.name)) names.add(field.name)
      }
    }
    for (const name of names) delete form[name]
  }

  function fillPlatformFields(form, platform, values = {}) {
    for (const field of platformFields(platform)) {
      const hasValue = Object.prototype.hasOwnProperty.call(values, field.name)
        && values[field.name] !== undefined
      if (hasValue) {
        form[field.name] = values[field.name]
      } else {
        form[field.name] = field.default !== undefined ? field.default : (field.type === 'bool' ? false : '')
      }
    }
  }

  function platformExtra(form, platform) {
    const extra = { ...(form.extra_config || {}) }
    for (const field of platformFields(platform)) {
      if (Object.prototype.hasOwnProperty.call(form, field.name)) extra[field.name] = form[field.name]
    }
    return extra
  }

  async function loadPlatforms() {
    try {
      const data = await api('/api/settings/sandbox-platforms')
      platforms.value = Array.isArray(data && data.platforms) ? data.platforms : []
    } catch (e) {
      platforms.value = []
      error.value = e.message
      setNotice('error', e.message)
    }
  }

  const canCreateProvider = computed(() => {
    if (!(pform.name && pform.endpoint && pform.api_key)) return false
    return platformFields(pform.platform)
      .filter(field => field.required)
      .every(field => pform[field.name] !== undefined && pform[field.name] !== '')
  })
  const wform = reactive({ name: '', provider_id: '', platform: '' })
  const createProviderOptions = computed(() =>
    providers.value.filter((p) => !wform.platform || String(p.platform || '') === wform.platform))
  const wEdit = reactive({ credential_id: 0, name: '', provider_id: '', platform: '' })
  const workerEditTarget = computed(() => workers.value.find(
    w => Number(w.credential_id) === Number(wEdit.credential_id)) || null)

  const rowMenu = reactive({ open: false, kind: '', item: null, x: 0, y: 0, ready: false })
  const rowMenuEl = ref(null)
  let rowMenuTrigger = null
  const riskPop = reactive({ open: false, key: '', title: '', body: '', tone: 'is-danger', x: 0, y: 0 })
  const confirmDlg = reactive({ open: false, title: '', message: '', detail: '', resolve: null })
  const jobId = ref('')
  const job = ref(null)
  let scanTimer = null
  let scanPollStarted = 0
  let scanPollEpoch = 0
  let scanPollFailures = 0
  let scanSoftQueued = false
  let scanQueueStep = 0
  let probeTimer = null
  let probePollStarted = 0
  let probePollEpoch = 0
  let probePollFailures = 0
  const EXECUTOR_REFRESH_MS = Number(globalThis.__GRAPE_EXECUTOR_REFRESH_MS) > 0
    ? Number(globalThis.__GRAPE_EXECUTOR_REFRESH_MS) : 15000
  const UNCLAIMED_HINT_MS = Number(globalThis.__GRAPE_PROBE_UNCLAIMED_MS) > 0
    ? Number(globalThis.__GRAPE_PROBE_UNCLAIMED_MS) : 75000
  const SCAN_SOFT_QUEUE_BACKOFF_MS = (() => {
    const raw = globalThis.__GRAPE_SCAN_BACKOFF_MS
    const parsed = (Array.isArray(raw) ? raw : String(raw || '').split(',')).map(Number)
    const valid = parsed.filter((ms) => Number.isFinite(ms) && ms > 0)
    return valid.length ? valid : [3000, 6000, 15000, 30000]
  })()

  const scanActive = computed(() => ['queued', 'running'].includes(String((job.value && job.value.status) || '')))
  const scanPartial = computed(() => {
    if (!job.value || job.value.status !== 'succeeded') return false
    return Number(job.value.done || 0) < Number(job.value.total || 0)
  })

function toggleRowMenu(kind, item, ev) {
  if (rowMenu.open && rowMenu.kind === kind && rowMenu.item === item) { closeRowMenu(); return }
  rowMenuTrigger = ev.currentTarget
  Object.assign(rowMenu, { kind, item, open: true, ready: false })
  closeRiskPop()
  nextTick(positionRowMenu)
}

function positionRowMenu() {
  const el = rowMenuEl.value
  const trigger = rowMenuTrigger && rowMenuTrigger.isConnected ? rowMenuTrigger : null
  if (!rowMenu.open || !el || !trigger) return
  const r = trigger.getBoundingClientRect()
  const vw = Number(globalThis.innerWidth) || 1024
  const vh = Number(globalThis.innerHeight) || 768
  const gap = 6
  const edge = 8
  const w = el.offsetWidth || 190
  const h = el.offsetHeight || 200
  let x = Math.max(edge, r.left)
  if (x + w > vw - edge) x = Math.max(edge, r.right - w)  // 右侧不够 → 右对齐触发按钮
  x = Math.min(x, Math.max(edge, vw - w - edge))
  let y = r.bottom + gap
  if (y + h > vh - edge) y = Math.max(edge, r.top - h - gap)  // 下方不够 → 向上翻转
  Object.assign(rowMenu, { x, y, ready: true })
}

function onViewportResize() {
  closeRiskPop()
  if (rowMenu.open) nextTick(positionRowMenu)
}

function closeRowMenu() { rowMenu.open = false; rowMenu.item = null; rowMenu.ready = false; rowMenuTrigger = null }

function onProviderRowMenu(p, ev) { toggleRowMenu('provider', p, ev) }

function onWorkerRowMenu(w, ev) { toggleRowMenu('worker', w, ev) }

function onRowDocClick(e) {
  if (!rowMenu.open) return
  if (e.target.closest('.gw-pop') || e.target.closest('.gw-more-btn')) return
  closeRowMenu()
}

function closeRiskPop() { riskPop.open = false; riskPop.key = '' }

function toggleRiskPop(key, ev, title, body, tone = 'is-danger') {
  if (riskPop.open && riskPop.key === key) { closeRiskPop(); return }
  const r = ev.currentTarget.getBoundingClientRect()
  const vw = Number(globalThis.innerWidth) || 1024
  const vh = Number(globalThis.innerHeight) || 768
  const w = Math.min(320, vw - 24)
  const h = 132
  const x = Math.min(Math.max(8, r.left), Math.max(8, vw - w - 12))
  const y = (r.bottom + 8 + h <= vh) ? r.bottom + 8 : Math.max(8, r.top - h - 8)
  Object.assign(riskPop, { open: true, key, title, body, tone, x, y })
}

function onRiskDocClick(e) {
  if (!riskPop.open) return
  if (e.target.closest('.gw-risk-pop') || e.target.closest('.gw-risk-btn')) return
  closeRiskPop()
}

function onRiskEsc(e) {
  if (e.key !== 'Escape') return
  // 安装命令弹层是本页自绘的 role=dialog overlay：Esc 与确认框共用同一个键盘出口。
  if (installResult.value) { closeCommand(); return }
  if (confirmDlg.open) { answerConfirm(false); return }
  closeRiskPop()
  closeRowMenu()
}

function askConfirm(message, detail = '') {
  if (confirmDlg.resolve) {
    const prev = confirmDlg.resolve
    confirmDlg.resolve = null
    prev(false)
  }
  closeRiskPop()
  closeRowMenu()
  Object.assign(confirmDlg, {
    open: true,
    title: tr('confirm_title'),
    message: String(message || ''),
    detail: String(detail || ''),
    resolve: null,
  })
  return new Promise((resolve) => { confirmDlg.resolve = resolve })
}

function answerConfirm(ok) {
  const resolve = confirmDlg.resolve
  confirmDlg.resolve = null
  confirmDlg.open = false
  if (resolve) resolve(!!ok)
}

function rowLocked(t) { return rowAction.id === t.id }

function isBusy(t, action) { return rowLocked(t) && rowAction.action === action }

function workerLocked(w) { return workerAction.id === w.credential_id }

function workerBusy(w, action) { return workerLocked(w) && workerAction.action === action }

function closeCommand() {
  const hadWorker = !!createdWorker.value
  createdWorker.value = null; copied.value = false
  if (hadWorker) wview.value = 'list'
}

function setNotice(type, text) {
  if (noticeTimer) clearTimeout(noticeTimer)
  if (!type || !text) { notice.type = ''; notice.text = ''; return }
  notice.type = type
  notice.text = type === 'error' ? humanizeErrorText(text) : text
  noticeTimer = setTimeout(() => { notice.text = '' }, type === 'error' ? 6000 : 4000)
}

function onPlatformChange() {
  const defaults = Object.values(PLATFORM_ENDPOINTS).filter(Boolean)
  if (!pform.endpoint || defaults.includes(pform.endpoint)) pform.endpoint = PLATFORM_ENDPOINTS[pform.platform] || ''
  clearPlatformFields(pform)
  fillPlatformFields(pform, pform.platform)
}

async function copy(text, field = '') {
  if (!text) return
  let ok = false
  try {
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(text)
      ok = true
    }
  } catch (e) {
    ok = false
  }
  if (!ok) {
    try {
      const ta = document.createElement('textarea')
      ta.value = text
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      ok = document.execCommand('copy')
      ta.remove()
    } catch (e) {
      ok = false
    }
  }
  if (ok) {
    copied.value = true
    if (field) copiedField.value = field
    setTimeout(() => {
      copied.value = false
      if (field && copiedField.value === field) copiedField.value = ''
    }, 1600)
  } else {
    error.value = tr('copy_failed')
  }
}

function ensureRowProviderCurrent(t) {
  const pid = rowProviderId(t)
  if (!isSelectedProviderCurrent(pid)) {
    setNotice('error', tr('provider_switched'))
    return ''
  }
  return pid
}

function openEditWorker(w) {
  enterWorkersContext()
  wEdit.credential_id = w.credential_id
  wEdit.name = w.name || ''
  wEdit.provider_id = w.provider_id || ''
  wEdit.platform = w.platform || ''
  error.value = ''
  wview.value = 'edit'
}

async function saveWorkerEdit() {
  if (!wEdit.name) { setNotice('error', tr('name_required')); return }
  busy.value = true; error.value = ''
  try {
    await api(`/global-workers/${wEdit.credential_id}`, { method: 'PUT', body: { name: wEdit.name } })
    setNotice('success', tr('worker_updated'))
    wview.value = 'list'
    await load()
  } catch (e) { error.value = e.message; setNotice('error', tr('worker_update_failed', { err: e.message })) }
  finally { busy.value = false }
}

function openCreateWorker() { enterWorkersContext(); createdWorker.value = null; wform.name = ''; wform.provider_id = ''; wform.platform = ''; error.value = ''; wview.value = 'create' }

function onWorkerPlatformChange() {
  const p = providers.value.find(x => x.provider_id === wform.provider_id)
  if (p && wform.platform && p.platform !== wform.platform) wform.provider_id = ''
}

function resetProviderForm() {
  const first = platforms.value[0]
  const platform = first ? first.platform : 'cubesandbox'
  clearPlatformFields(pform)
  Object.assign(pform, { name: '', platform, endpoint: '', api_key: '', max_sandboxes: 10, proxy_node_ip: '', proxy_port: 80, sandbox_domain: 'cube.app' })
  fillPlatformFields(pform, platform)
  showApiKey.value = false
}

function inferCubeProxy(mode) {
  const form = mode === 'edit' ? editForm : pform
  if (form.platform !== 'cubesandbox' || form.proxy_node_ip) return
  try {
    const host = new URL(form.endpoint).hostname
    if (/^\d{1,3}(\.\d{1,3}){3}$/.test(host)) form.proxy_node_ip = host
  } catch (_) {}
}

async function openCreateProvider() {
  await loadPlatforms()
  resetProviderForm()
  error.value = ''
  pview.value = 'create'
}

async function openEditProvider(p) {
  await loadPlatforms()
  clearPlatformFields(editForm)
  Object.assign(editForm, {
    provider_id: p.provider_id,
    name: p.name || p.platform,
    platform: p.platform,
    endpoint: p.endpoint || '',
    api_key: '',
    max_sandboxes: Number(p.max_sandboxes) || 10,
    proxy_node_ip: (p.extra_config && p.extra_config.proxy_node_ip) || '',
    proxy_port: Number((p.extra_config && p.extra_config.proxy_port) || 80),
    sandbox_domain: (p.extra_config && p.extra_config.sandbox_domain) || 'cube.app',
    extra_config: { ...(p.extra_config || {}) },
  })
  fillPlatformFields(editForm, p.platform, p.extra_config || {})
  pview.value = 'edit'
}

async function saveProviderEdit() {
  busy.value = true; error.value = ''
  try {
    const extra = platformExtra(editForm, editForm.platform)
    if (editForm.platform === 'cubesandbox') {
      if (editForm.proxy_node_ip) extra.proxy_node_ip = editForm.proxy_node_ip
      else delete extra.proxy_node_ip
      extra.proxy_port = Number(editForm.proxy_port || 80)
      extra.sandbox_domain = editForm.sandbox_domain || 'cube.app'
    }
    const body = {
      name: editForm.name,
      endpoint: editForm.endpoint,
      max_sandboxes: editForm.max_sandboxes,
      extra_config: extra,
    }
    if (editForm.api_key) body.api_key = editForm.api_key
    await api(`/sandbox-providers/${editForm.provider_id}`, { method: 'PUT', body })
    setNotice('success', tr('provider_saved'))
    pview.value = 'list'
    await load()
  } catch (e) { error.value = e.message; setNotice('error', tr('save_failed', { err: e.message })) } finally { busy.value = false }
}

async function deleteProvider(p) {
  const n = providerWorkerCount(p)
  if (n > 0) {
    await askConfirm(tr('delete_needs_workers_detail', { n }), tr('delete_needs_workers'))
    return
  }
  if (!(await askConfirm(tr('confirm_delete_provider', { name: p.name || p.platform || p.provider_id })))) return
  busy.value = true; error.value = ''
  try {
    await api(`/sandbox-providers/${p.provider_id}`, { method: 'DELETE', body: { confirm: true } })
    if (selected.value && selected.value.provider_id === p.provider_id) selected.value = null
    setNotice('success', tr('provider_deleted'))
    pview.value = 'list'
    await load()
  } catch (e) {
    const msg = String(e.message || '')
    if (msg.includes('PROVIDER_HAS_WORKERS')) {
      setNotice('error', tr('delete_needs_workers'))
    } else if (msg.includes('ACTIVE_SANDBOXES')) {
      setNotice('error', tr('delete_active_sandboxes'))
    } else {
      error.value = msg
      setNotice('error', tr('delete_failed', { err: msg }))
    }
  } finally { busy.value = false }
}

async function createProvider() {
  if (!canCreateProvider.value) { setNotice('error', tr('need_fields')); return }
  busy.value = true; error.value = ''
  try {
    const extra = platformExtra(pform, pform.platform)
    if (pform.platform === 'cubesandbox') {
      if (pform.proxy_node_ip) extra.proxy_node_ip = pform.proxy_node_ip
      extra.proxy_port = Number(pform.proxy_port || 80)
      extra.sandbox_domain = pform.sandbox_domain || 'cube.app'
    }
    await api('/sandbox-providers', { method: 'POST', body: {
      name: pform.name, platform: pform.platform, endpoint: pform.endpoint,
      api_key: pform.api_key, max_sandboxes: pform.max_sandboxes, extra_config: extra,
    } })
    setNotice('success', tr('provider_created'))
    resetProviderForm()
    pview.value = 'list'
    await load()
  } catch (e) { error.value = e.message; setNotice('error', tr('create_failed', { err: e.message })) } finally { busy.value = false }
}

async function attachWorker() {
  busy.value = true; error.value = ''; createdWorker.value = null
  const p = providers.value.find(x => x.provider_id === wform.provider_id)
  if (!p) { error.value = tr('need_provider'); setNotice('error', tr('need_provider')); busy.value = false; return }
  try {
    createdWorker.value = await api('/global-workers', { method: 'POST', body: { name: wform.name, platform: p.platform, provider_mode: 'attach', provider_id: p.provider_id, max_sandboxes: p.max_sandboxes } })
    wform.name = ''
    setNotice('success', tr('worker_created'))
    await load()
  } catch (e) { error.value = e.message; setNotice('error', e.message) } finally { busy.value = false }
}

async function reissue(w) {
  if (!(await askConfirm(tr('confirm_reissue', { name: w.name })))) return
  workerAction.id = w.credential_id; workerAction.action = 'reissue'; busy.value = true; error.value = ''
  try {
    createdWorker.value = await api(`/global-workers/${w.credential_id}/reissue-command`, { method: 'POST', body: {} })
    setNotice('success', tr('reissue_ok'))
  } catch (e) { error.value = e.message; setNotice('error', e.message) }
  finally { workerAction.id = 0; workerAction.action = ''; busy.value = false }
}

async function disableWorker(w) {
  if (!(await askConfirm(tr('confirm_disable', { name: w.name })))) return
  workerAction.id = w.credential_id; workerAction.action = 'disable'; busy.value = true; error.value = ''
  try {
    await api(`/global-workers/${w.credential_id}/disable`, { method: 'POST', body: {} })
    setNotice('success', tr('disabled_name', { name: w.name }))
    await load()
  } catch (e) { error.value = e.message; setNotice('error', tr('disable_failed', { err: e.message })) }
  finally { workerAction.id = 0; workerAction.action = ''; busy.value = false }
}

async function resetDevice(w) {
  if (!(await askConfirm(tr('confirm_reset', { name: w.name })))) return
  workerAction.id = w.credential_id; workerAction.action = 'reset'; busy.value = true; error.value = ''
  try {
    await api(`/global-workers/${w.credential_id}/reset-device-binding`, { method: 'POST', body: {} })
    setNotice('success', tr('reset_name', { name: w.name }))
    await load()
  } catch (e) { error.value = e.message; setNotice('error', tr('reset_failed', { err: e.message })) }
  finally { workerAction.id = 0; workerAction.action = ''; busy.value = false }
}

async function revokeWorker(w) {
  const active = Number(w.active_sandboxes || 0)
  const extra = active ? tr('active_warning', { n: active }) : ''
  if (!(await askConfirm(tr('confirm_revoke', { name: w.name }), extra))) return
  workerAction.id = w.credential_id; workerAction.action = 'revoke'; busy.value = true; error.value = ''
  try {
    await api(`/global-workers/${w.credential_id}/revoke`, { method: 'POST', body: { confirm: active > 0 } })
    setNotice('success', tr('revoked_name', { name: w.name }))
    await load()
  } catch (e) { error.value = e.message; setNotice('error', tr('revoke_failed', { err: e.message })) }
  finally { workerAction.id = 0; workerAction.action = ''; busy.value = false }
}

async function enableWorker(w) {
  workerAction.id = w.credential_id; workerAction.action = 'enable'; busy.value = true; error.value = ''
  try {
    await api(`/global-workers/${w.credential_id}/enable`, { method: 'POST', body: {} })
    setNotice('success', tr('enabled_name', { name: w.name }))
    await load()
  } catch (e) { error.value = e.message; setNotice('error', tr('enable_failed', { err: e.message })) }
  finally { workerAction.id = 0; workerAction.action = ''; busy.value = false }
}

function clearScanTimer() {
  scanPollEpoch += 1
  if (scanTimer) { clearTimeout(scanTimer); scanTimer = null }
  scanPollStarted = 0
  scanPollFailures = 0
  scanSoftQueued = false
  scanQueueStep = 0
}

function clearProbePolling() {
  probePollEpoch += 1
  if (probeTimer) { clearTimeout(probeTimer); probeTimer = null }
  probePollStarted = 0
  probePollFailures = 0
  for (const k of Object.keys(probeJobs)) delete probeJobs[k]
}

function probeJobActive(t) {
  const st = probeJobs[t.id] && probeJobs[t.id].status
  return st === 'queued' || st === 'running'
}

function probeJobTemplateKey(j) {
  return String((j && (j.template_db_id || j.template_id)) || '').trim()
}

function isProbeJob(j) {
  const jobType = String((j && (j.job_type || j.jobType)) || '').trim().toLowerCase()
  if (jobType) return jobType === 'probe'
  // 旧后端 payload 不带 job_type：只能用「probe 必带模板、维护任务必为空」兜底。
  return !!probeJobTemplateKey(j)
}

function probeJobKey(j) {
  const tid = probeJobTemplateKey(j)
  if (tid) return tid
  const jid = String((j && j.job_id) || (j && j.id) || '').trim()
  if (!jid) return ''
  for (const key of Object.keys(probeJobs)) {
    if (String((probeJobs[key] || {}).job_id || '') === jid) return key
  }
  return ''
}

function probeJobLabel(t) {
  const j = probeJobs[t.id] || {}
  const st = j.status
  if (st === 'queued') {
    return (j.attempt || 0) > 0
      ? tr('probe_retrying')
      : (j.claimed_by ? tr('probe_queued') : tr('probe_queued_unclaimed'))
  }
  if (st === 'running') {
    if (j.lease_until && new Date(j.lease_until) < new Date()) return tr('probe_lease_expired')
    return tr('probe_running')
  }
  return probeLabel(t)
}

function probeJobError(t) {
  return (probeJobs[t.id] && probeJobs[t.id].error) || t.probe_error || ''
}

function probeJobTitle(t) {
  const j = probeJobs[t.id] || {}
  const parts = []
  if (j.claimed_by) parts.push(tr('probe_worker') + ': ' + j.claimed_by)
  if (j.attempt) parts.push(tr('probe_attempt') + ': ' + j.attempt)
  if (j.lease_until) parts.push(tr('probe_lease') + ': ' + j.lease_until)
  if (j.worker_version) parts.push(tr('probe_version') + ': ' + j.worker_version)
  if (t.probe_legacy_synthetic) parts.push(tr('probe_legacy_tip'))
  return parts.join('\n')
}

function scanStatusLabel(status) {
  if (status === 'succeeded') return tr('scan_status_ok')
  if (status === 'failed') return tr('scan_status_failed')
  if (status === 'running') return tr('scan_status_running')
  return tr('scan_status_queued')
}

function scanStatusText(job) {
  if (!job) return ''
  const done = Number(job.done || 0)
  const total = Number(job.total || 0)
  if (job.status === 'succeeded') {
    if (!total) return tr('scan_no_templates')
    if (done < total) return tr('scan_done_partial', { done, total, failed: total - done })
    return tr('scan_done_short', { done, total })
  }
  if (job.status === 'running') return tr('scan_running_short', { done, total })
  return tr('scan_waiting')
}

async function scan() {
  if (busy.value || scanActive.value) return
  if (!selected.value || !selected.value.provider_id) return
  busy.value = true; error.value = ''
  try {
    const d = await api(`/global-workers/${selected.value.provider_id}/scan-jobs`, { method: 'POST', body: {} })
    jobId.value = d.job_id; job.value = d
    scanPollStarted = Date.now()
    const epoch = ++scanPollEpoch
    const reason = String(d.reason || '')
    scanSoftQueued = reason === 'NO_SCAN_EXECUTOR' || reason === 'NO_MATCHING_CAPABILITY'
    scanQueueStep = 0
    if (scanSoftQueued) {
      // 兼容改造：无在线 Worker/能力暂不匹配时服务端已软入队；明确告知等待 Worker，
      // 不再把按钮置灰或误报为失败。
      setNotice('success', tr('scan_queued_for_worker'))
    }
    await pollJob(epoch)
  } catch (e) {
    if (noteAdminAuthError(e, authError, tr)) { error.value = e.message; return }
    if (isAdminForbiddenError(e)) {
      error.value = e.message
      setNotice('error', tr('err_forbidden'))
      return
    }
    const d = (e && e.detail) || {}
    const code = String(d.error_code || d.code || '')
    if (e && e.status === 409 && (d.error_group === 'WORKER_OFFLINE' ||
        code === 'NO_SCAN_EXECUTOR' || code === 'NO_MATCHING_CAPABILITY')) {
      // 旧服务端兼容：Worker-only 409 仍按不可执行提示。
      setNotice('error', code === 'NO_MATCHING_CAPABILITY' ? tr('probe_no_capability') : tr('probe_no_executor'))
      error.value = e.message
      return
    }
    error.value = e.message
    setNotice('error', tr('scan_failed_prefix', { err: e.message }))
  }
  finally { busy.value = false }
}

async function pollJob(epoch = scanPollEpoch) {
  if (epoch !== scanPollEpoch || !jobId.value) return
  if (scanTimer) { clearTimeout(scanTimer); scanTimer = null }
  if (scanPollStarted && Date.now() - scanPollStarted > 600000) {
    setNotice('error', tr('scan_timeout'))
    scanPollStarted = 0
    scanSoftQueued = false
    job.value = null
    jobId.value = ''
    return
  }
  try {
    job.value = await api(`/global-workers/${selected.value.provider_id}/scan-jobs/${jobId.value}`)
    scanPollFailures = 0
    const st = String(job.value.status || '')
    if (st === 'succeeded') {
      setNotice('success', tr('scan_done', { done: job.value.done, total: job.value.total }))
      await loadTemplates()
    } else if (st === 'failed') {
      setNotice('error', tr('scan_failed', { err: humanizeErrorText(job.value.error || 'unknown') }))
    } else {
      // 软入队等 Worker 期间按 3s→6s→15s→30s 退避，避免 10 分钟白跑约 400 次请求；
      // 任务进入 running（或正常扫描）立即恢复 1.5s 快轮询。
      let delay = 1500
      if (scanSoftQueued && st === 'queued') {
        delay = SCAN_SOFT_QUEUE_BACKOFF_MS[Math.min(scanQueueStep, SCAN_SOFT_QUEUE_BACKOFF_MS.length - 1)]
        scanQueueStep += 1
      } else {
        scanQueueStep = 0
      }
      scanTimer = setTimeout(() => pollJob(epoch), delay)
    }
  } catch (e) {
    if (noteAdminAuthError(e, authError, tr)) {
      if (scanTimer) { clearTimeout(scanTimer); scanTimer = null }
      scanPollStarted = 0
      scanSoftQueued = false
      error.value = e.message
      return
    }
    if (isAdminForbiddenError(e)) {
      // 403 权限不足：重试不会变好，立即停止轮询并提示权限问题（不清列表、不引导重登）。
      if (scanTimer) { clearTimeout(scanTimer); scanTimer = null }
      scanPollStarted = 0
      scanSoftQueued = false
      job.value = null
      jobId.value = ''
      error.value = e.message
      setNotice('error', tr('err_forbidden'))
      return
    }
    error.value = e.message
    scanPollFailures += 1
    if (scanPollFailures <= 5 && jobId.value) {
      scanTimer = setTimeout(() => pollJob(epoch), Math.min(3000 * scanPollFailures, 15000))
    } else {
      setNotice('error', tr('scan_status_lost'))
      scanPollStarted = 0
      job.value = null
      jobId.value = ''
    }
  }
}

async function probe(t) {
  if (probeJobActive(t)) return
  if (templateUnavailable(t)) { setNotice('error', tr('template_unavailable')); return }
  // 没有可执行 Worker / 能力不匹配：按派生字段先拦，给明确文案，绝不显示「探测中」。
  if (selected.value && !probeExecutorReady(selected.value)) {
    setNotice('error', probeBlockedTip(selected.value) || tr('probe_no_executor'))
    return
  }
  error.value = ''
  // 同 publish/delete：从当前行重新取 provider_id，切了 Provider 就不发这条 probe。
  const pid = ensureRowProviderCurrent(t)
  if (!pid) return
  try {
    const r = await api(`/global-workers/${pid}/templates/${t.id}/probe-jobs`, { method: 'POST', body: {} })
    // 缓存命中：服务端只回历史结果（cached=true / 无 job_id），**没有** Worker 执行，
    // 也不会写 job 行。立即按终态处理：给结果文案 + 刷新模板；绝不设置探测态/开轮询
    // （否则 UI 在等一个不存在的 job，600s 后超时、按钮才恢复 —— 就是“点了没反应”）。
    if (r && (r.cached || !r.job_id)) {
      delete probeJobs[t.id]
      const cachedEngines = Array.isArray(r.engines) ? r.engines : []
      if (r.status === 'failed') {
        setNotice('error', tr('probe_failed', { err: humanizeErrorText(r.error || 'unknown') }))
      } else if (cachedEngines.length) {
        engineDrafts[t.id] = [...new Set(cachedEngines.map(engineName).filter(Boolean))]
        setNotice('success', tr('probe_cached', { engines: cachedEngines.join(', ') }))
      } else {
        setNotice('error', tr('probe_empty'))
      }
      await loadTemplates()
      return
    }
    // 任何终态响应同样立即处理（不依赖“等到下次轮询发现 prev=queued/running”）。
    if (r && (r.status === 'succeeded' || r.status === 'failed')) {
      delete probeJobs[t.id]
      const doneEngines = Array.isArray(r.engines) ? r.engines : []
      if (r.status === 'succeeded' && doneEngines.length) {
        engineDrafts[t.id] = [...new Set(doneEngines.map(engineName).filter(Boolean))]
        setNotice('success', tr('probe_done', { engines: doneEngines.join(', ') }))
      } else if (r.status === 'succeeded') {
        setNotice('error', tr('probe_empty'))
      } else {
        setNotice('error', tr('probe_failed', { err: humanizeErrorText(r.error || 'unknown') }))
      }
      await loadTemplates()
      return
    }
    probeJobs[t.id] = { job_id: r.job_id, status: r.status || 'queued', error: '',
                        queued_since: Date.now(), unclaimed_notified: false }
    // busy 也放行（服务端排队）；文案区分，不谎报立即开跑。
    setNotice('success', r.executor_state === 'busy' ? tr('probe_queued_busy') : tr('probe_queued'))
    ensureProbePolling()
  } catch (e) {
    if (noteAdminAuthError(e, authError, tr)) { error.value = e.message; return }
    const d = (e && e.detail) || {}
    const code = String(d.error_code || d.code || '')
    if (e && e.status === 409 && (code === 'NO_PROBE_EXECUTOR' || code === 'NO_MATCHING_CAPABILITY')) {
      // 409 = 没得执行（不是探测中）：清掉本条探测态并刷新执行器字段。
      delete probeJobs[t.id]
      setNotice('error', code === 'NO_PROBE_EXECUTOR' ? tr('probe_no_executor') : tr('probe_no_capability'))
      try { await load() } catch (_e) { /* 刷新失败不覆盖 409 文案 */ }
      return
    }
    error.value = e.message
    setNotice('error', tr('probe_failed', { err: humanizeErrorText(e.message) }))
  }
}

function ensureProbePolling() {
  if (probeTimer) return
  if (!probePollStarted) probePollStarted = Date.now()
  const epoch = probePollEpoch
  probeTimer = setTimeout(() => pollProbeJobs(epoch), 3000)
}

async function pollProbeJobs(epoch) {
  if (epoch !== probePollEpoch) return
  probeTimer = null
  if (!selected.value) return
  if (Date.now() - probePollStarted > 600000) {
    clearProbePolling()
    setNotice('error', tr('probe_timeout'))
    return
  }
  try {
    const d = await api(`/global-workers/${selected.value.provider_id}/probe-jobs?active=0`)
    probePollFailures = 0
    let active = false
    let _needReload = false
    for (const j of (d.jobs || [])) {
      // P2：只消费 probe job；cleanup/observe/scan 的 queued/running 不得污染轮询。
      if (!isProbeJob(j)) continue
      const tid = probeJobKey(j)
      if (!tid) continue
      const tracked = probeJobs[tid]
      const prev = tracked && tracked.status
      if (j.status === 'queued' || j.status === 'running') {
        const _prevQ = probeJobs[tid] || {}
        probeJobs[tid] = { job_id: j.job_id, status: j.status, error: j.error || '',
                           error_code: j.error_code || '',
                           claimed_by: j.claimed_by || '', attempt: j.attempt || 0,
                           lease_until: j.lease_until || '', worker_version: j.worker_version || '',
                           queued_since: _prevQ.queued_since || Date.now(),
                           unclaimed_notified: !!_prevQ.unclaimed_notified }
        // [G4] 真排队且超 75s 仍无 Worker 认领 → 提示一次（继续轮询，600s 超时不变）。
        const _q = probeJobs[tid]
        if (j.status === 'queued' && !_q.claimed_by && !_q.unclaimed_notified &&
            Date.now() - _q.queued_since >= UNCLAIMED_HINT_MS) {
          _q.unclaimed_notified = true
          setNotice('error', tr('probe_unclaimed_wait',
            { sec: Math.floor((Date.now() - _q.queued_since) / 1000) }))
        }
        active = true
      } else if ((prev === 'queued' || prev === 'running') ||
                 (tracked && tracked.job_id && tracked.job_id === j.job_id)) {
        // 终态处理不再以 prev=queued/running 为前提：只要是该条被跟踪的 job 的终态，
        // 立刻落结果、刷新模板（避免响应已在终态时被静默丢弃）。
        probeJobs[tid] = { job_id: j.job_id, status: j.status, error: j.error || '', engines: j.engines || [],
                           error_code: j.error_code || '',
                           claimed_by: j.claimed_by || '', attempt: j.attempt || 0,
                           lease_until: j.lease_until || '', worker_version: j.worker_version || '' }
        if (j.status === 'succeeded') {
          engineDrafts[tid] = [...new Set((j.engines || []).map(engineName).filter(Boolean))]
          setNotice(j.engines && j.engines.length ? 'success' : 'error',
                    j.engines && j.engines.length ? tr('probe_done', { engines: j.engines.join(', ') }) : tr('probe_empty'))
        } else {
          setNotice('error', tr('probe_failed', { err: j.error || 'unknown' }))
        }
        _needReload = true
      }
    }
    if (_needReload) await loadTemplates()
    // 只有仍存在 probe queued/running 才续轮询；loadTemplates 可能已起定时器，
    // 这里统一走 ensureProbePolling，避免同一 epoch 出现两条 3s 定时链。
    if (active) ensureProbePolling()
    else clearProbePolling()
  } catch (e) {
    if (noteAdminAuthError(e, authError, tr)) {
      clearProbePolling()
      error.value = e.message
      return
    }
    if (isAdminForbiddenError(e)) {
      clearProbePolling()
      error.value = e.message
      setNotice('error', tr('err_forbidden'))
      return
    }
    probePollFailures += 1
    if (probePollFailures <= 5) {
      setNotice('error', tr('probe_status_unknown'))
      probeTimer = setTimeout(() => pollProbeJobs(epoch), Math.min(3000 * probePollFailures, 15000))
    } else {
      // 连续失败到上限：停止轮询并清掉跟踪状态，避免按钮因残留 queued/running 永久灰掉。
      clearProbePolling()
      setNotice('error', tr('probe_status_lost'))
    }
  }
}

function publishTitle(t) {
  if (t.probe_status !== 'ok') return tr('need_probe')
  if (!(engineDrafts[t.id] || []).length) return tr('need_engines')
  if (t.probe_legacy_synthetic) return tr('probe_legacy_publish_warn')
  return ''
}

async function publish(t) {
  if (t.probe_status !== 'ok') { error.value = tr('need_probe'); return }
  if (!(engineDrafts[t.id] || []).length) { error.value = tr('need_engines'); return }
  // provider_id 从当前行重新取（不是闭包里可能过期的 selected）：行已不属当前 Provider 就拒发。
  const pid = ensureRowProviderCurrent(t)
  if (!pid) return
  rowAction.id = t.id; rowAction.action = 'publish'; busy.value = true; error.value = ''
  const engines = [...new Set((engineDrafts[t.id] || (t.engines || []).map(engineName)).filter(Boolean))]
  try {
    await api(`/global-workers/${pid}/templates/${t.id}/publish`, { method: 'POST', body: { engine_types: engines, force: false } })
    setNotice('success', tr('publish_done', { engines: engines.join(', ') }))
    await loadTemplates()
  } catch (e) {
    error.value = e.message
    setNotice('error', tr('publish_failed', { err: e.message }))
  } finally { rowAction.id = ''; rowAction.action = ''; busy.value = false }
}

async function disableTemplate(t) {
  const pid = ensureRowProviderCurrent(t)
  if (!pid) return
  rowAction.id = t.id; rowAction.action = 'disable'; busy.value = true; error.value = ''
  try {
    await api(`/global-workers/${pid}/templates/${t.id}/disable`, { method: 'POST', body: {} })
    setNotice('success', tr('disable_done'))
    await loadTemplates()
  } catch (e) { error.value = e.message; setNotice('error', tr('disable_failed', { err: e.message })) }
  finally { rowAction.id = ''; rowAction.action = ''; busy.value = false }
}

function deleteTitle(t) {
  const publishedReady = String(t.review_status || '') === 'published' && String(t.source_status || '') === 'ready'
  return publishedReady ? tr('delete_in_use') : tr('action_delete')
}

async function deleteTemplate(t) {
  if (String(t.review_status || '') === 'published' && String(t.source_status || '') === 'ready') {
    setNotice('error', tr('delete_in_use'))
    return
  }
  if (!(await askConfirm(tr('confirm_delete_template', { name: t.name })))) return
  // 确认框期间可能已切换 Provider：发送前重新取行上的 provider_id 并校验。
  const pid = ensureRowProviderCurrent(t)
  if (!pid) return
  rowAction.id = t.id; rowAction.action = 'delete'; busy.value = true; error.value = ''
  try {
    await api(`/global-workers/${pid}/templates/${t.id}`, { method: 'DELETE' })
    setNotice('success', tr('deleted_template', { name: t.name }))
    await loadTemplates()
  } catch (e) { error.value = e.message; setNotice('error', tr('delete_failed', { err: e.message })) }
  finally { rowAction.id = ''; rowAction.action = ''; busy.value = false }
}

async function cleanupMissing() {
  if (!(await askConfirm(tr('cleanup_missing') + '?'))) return
  // 确认框期间可能已切换 Provider：发送前重新校验（本动作没有行，取当前 Provider）。
  const pid = ensureRowProviderCurrent({})
  if (!pid) return
  busy.value = true; error.value = ''
  try {
    const r = await api(`/global-workers/${pid}/templates/cleanup-missing`, { method: 'POST', body: {} })
    const n = Number((r && r.deleted) || 0)
    setNotice(n > 0 ? 'success' : 'error', n > 0 ? tr('cleanup_done', { n }) : tr('cleanup_none'))
    await loadTemplates()
  } catch (e) { error.value = e.message; setNotice('error', tr('delete_failed', { err: e.message })) }
  finally { busy.value = false }
}

  return {
    busy, rowAction, workerAction, copied, copiedField, createdWorker, installResult,
    notice, editForm, pform, platforms, loadPlatforms, showApiKey, canCreateProvider, PLATFORM_ENDPOINTS,
    wform, createProviderOptions, wEdit, workerEditTarget,
    rowMenu, rowMenuEl, riskPop, confirmDlg, jobId, job, probeJobs,
    scanActive, scanPartial, EXECUTOR_REFRESH_MS, UNCLAIMED_HINT_MS,
    toggleRowMenu, positionRowMenu, onViewportResize, closeRowMenu,
    onProviderRowMenu, onWorkerRowMenu, onRowDocClick,
    closeRiskPop, toggleRiskPop, onRiskDocClick, onRiskEsc,
    askConfirm, answerConfirm, rowLocked, isBusy, workerLocked, workerBusy,
    closeCommand, setNotice, onPlatformChange, copy, ensureRowProviderCurrent,
    openEditWorker, saveWorkerEdit, openCreateWorker, onWorkerPlatformChange,
    resetProviderForm, inferCubeProxy, openCreateProvider, openEditProvider,
    saveProviderEdit, deleteProvider, createProvider, attachWorker,
    reissue, disableWorker, resetDevice, revokeWorker, enableWorker,
    clearScanTimer, clearProbePolling, probeJobActive, probeJobTemplateKey,
    isProbeJob, probeJobKey, probeJobLabel, probeJobError, probeJobTitle,
    scanStatusLabel, scanStatusText, scan, pollJob, probe, ensureProbePolling,
    pollProbeJobs, publishTitle, publish, disableTemplate, deleteTitle,
    deleteTemplate, cleanupMissing,
  }
}
