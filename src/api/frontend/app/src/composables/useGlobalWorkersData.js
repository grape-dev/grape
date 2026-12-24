// Global Workers 页面数据层：模板 / 沙箱 / 执行器刷新（拉取、轮询、缓存）。
// 列表（Provider/Worker）仍由 useGlobalWorkersState 独占；本 composable 只接管
// 原先内联在页面里的第二层数据，状态在这里声明一次，页面与子组件只解构使用。
import { computed, reactive, ref } from 'vue'
import { isAdminAuthError } from './useAdminApi.js'

export function useGlobalWorkersData({
  api,
  tr,
  error,
  pageSize,
  selected,
  sandboxProvider,
  pview,
  refreshProviders,
  display,
  authError,
}) {
  const {
    sandboxStateText, providerIdOf, isSelectedProviderCurrent, isSandboxProviderCurrent,
  } = display

  const templates = ref([])
  const templatesError = ref('')
  const templatePage = ref(1)
  const templateSearch = ref('')
  const appliedTemplateQ = ref('')
  const templatesLoading = ref(false)
  const templateQuerying = ref(false)
  const probeJobs = reactive({})
  const ENGINE_OPTIONS = ['hermes', 'opencode', 'codearts']
  const engineDrafts = reactive({})

  const sandboxStateFilter = ref('')
  const sandboxSearch = ref('')
  const sandboxAppliedQ = ref('')
  const sandboxRows = ref([])
  const sandboxTotal = ref(0)
  const sandboxCounts = ref({})
  const sandboxPage = ref(1)
  const sandboxPageSize = 10
  const sandboxLoading = ref(false)
  const sandboxQuerying = ref(false)
  const sandboxError = ref('')

  let templatesSeq = 0
  let sandboxesSeq = 0
  let executorTimer = null
  const EXECUTOR_REFRESH_MS = Number(globalThis.__GRAPE_EXECUTOR_REFRESH_MS) > 0
    ? Number(globalThis.__GRAPE_EXECUTOR_REFRESH_MS) : 15000

  // 页面在创建 actions 之后回填「探测轮询续期」钩子，避免两个 composable 互相 import。
  let ensureProbePollingHook = () => {}
  function setProbePollingEnsurer(fn) { ensureProbePollingHook = fn }
  function ensureProbePolling() { return ensureProbePollingHook() }

  const filteredTemplates = computed(() => {
    const q = String(appliedTemplateQ.value || '').trim().toLowerCase()
    if (!q) return templates.value
    return templates.value.filter(t => {
      const engines = (t.engines || []).map(engineName).join(' ')
      return [t.name, t.template_id, engines].some(v => String(v || '').toLowerCase().includes(q))
    })
  })
  const templatePages = computed(() => Math.max(1, Math.ceil(filteredTemplates.value.length / pageSize.value)))
  const legacyTemplateCount = computed(() => filteredTemplates.value.filter(t => t.probe_legacy_synthetic).length)
  const pagedTemplates = computed(() => filteredTemplates.value.slice((templatePage.value - 1) * pageSize.value, templatePage.value * pageSize.value))

  const sandboxPages = computed(() => Math.max(1, Math.ceil(sandboxTotal.value / sandboxPageSize)))
  const sandboxGrandTotal = computed(() => {
    const sum = Object.values(sandboxCounts.value || {}).reduce((a, b) => a + Number(b || 0), 0)
    return sum || sandboxTotal.value
  })
  const SANDBOX_STATE_ORDER = ['running', 'creating', 'setup_failed', 'kill_failed', 'lost', 'killed', 'stale', 'orphaned']
  const sandboxStats = computed(() => {
    const counts = sandboxCounts.value || {}
    const out = [{ key: '', label: tr('sandbox_all'), n: sandboxGrandTotal.value }]
    const seen = new Set([''])
    const add = (key) => {
      const k = String(key || '').trim()
      const n = Number(counts[k] || 0)
      if (!k || seen.has(k) || !(n > 0)) return
      seen.add(k)
      out.push({ key: k, label: sandboxStateText(k), n })
    }
    SANDBOX_STATE_ORDER.forEach(add)
    Object.keys(counts).forEach(add)
    return out
  })

async function loadTemplates() {
  const pid = providerIdOf(selected.value)
  if (!pid) return
  const seq = ++templatesSeq
  templatesLoading.value = true
  templatesError.value = ''
  try {
    const d = await api(`/global-workers/${pid}/templates`)
    // 过期响应（期间切了 Provider / 又发了新请求）：整段丢弃，连 engineDrafts/probeJobs 也不写。
    if (seq !== templatesSeq || !isSelectedProviderCurrent(pid)) return
    // 行上绑定 provider_id：publish/delete 等写动作从当前行取值并校验，切 Provider 后旧行会被拒。
    templates.value = (d.templates || []).map((t) => ({ ...t, provider_id: pid }))
    let hasActive = false
    for (const t of templates.value) {
      engineDrafts[t.id] = [...new Set((t.engines || []).map(engineName).filter(Boolean))]
      if (t.probe_job_id && (t.probe_job_status === 'queued' || t.probe_job_status === 'running')) {
        probeJobs[t.id] = { job_id: t.probe_job_id, status: t.probe_job_status }
        hasActive = true
      }
    }
    templatePage.value = 1
    if (hasActive) ensureProbePolling()
  } catch (e) {
    if (seq !== templatesSeq || !isSelectedProviderCurrent(pid)) return
    templatesError.value = e.message
    error.value = e.message
    if (isAdminAuthError(e)) {
      if (authError) authError.value = e.message
      templates.value = []
    }
  } finally {
    if (seq === templatesSeq) templatesLoading.value = false
  }
}

function retryTemplates() { return loadTemplates() }

async function applyTemplateSearch() {
  if (templateQuerying.value) return
  templateQuerying.value = true
  // Keep the same visible feedback as server-backed list searches. Filtering
  // is local, but a click must never look like it did nothing.
  await new Promise((resolve) => setTimeout(resolve, 180))
  appliedTemplateQ.value = templateSearch.value.trim()
  templatePage.value = 1
  templateQuerying.value = false
}

function clearTemplateSearch() { templateSearch.value = ''; appliedTemplateQ.value = ''; templatePage.value = 1 }

function engineName(e) { return typeof e === 'string' ? e : ((e && e.engine) || '') }

function engineChoices(t) {
  return [...new Set([...ENGINE_OPTIONS, ...(t.engines || []).map(engineName), ...(engineDrafts[t.id] || [])])].filter(Boolean)
}

async function loadSandboxes() {
  const provider = sandboxProvider.value
  const pid = providerIdOf(provider)
  if (!pid) return
  const seq = ++sandboxesSeq
  sandboxLoading.value = true
  sandboxError.value = ''
  try {
    const d = await api(`/sandbox-providers/${pid}/sandboxes?page=${sandboxPage.value}&page_size=${sandboxPageSize}${sandboxStateFilter.value ? `&state=${encodeURIComponent(sandboxStateFilter.value)}` : ''}${sandboxAppliedQ.value ? `&q=${encodeURIComponent(sandboxAppliedQ.value)}` : ''}`)
    if (seq !== sandboxesSeq || !isSandboxProviderCurrent(pid)) return
    sandboxRows.value = d.sandboxes || []
    sandboxTotal.value = Number(d.total || 0)
    sandboxCounts.value = d.counts || {}
  } catch (e) {
    if (seq !== sandboxesSeq || !isSandboxProviderCurrent(pid)) return
    sandboxError.value = e.message
    if (isAdminAuthError(e)) {
      // 仅 401 会话过期清空列表；403 权限不足/瞬时错误保留已加载数据。
      sandboxRows.value = []
      sandboxTotal.value = 0
      sandboxCounts.value = {}
      if (authError) authError.value = e.message
    }
  } finally {
    // 过期请求不许关掉后来者的 loading。
    if (seq === sandboxesSeq) sandboxLoading.value = false
  }
}

function ensureExecutorRefresh() {
  if (executorTimer) return
  executorTimer = setInterval(() => {
    if (pview.value !== 'templates') { clearExecutorRefresh(); return }
    refreshProviders()
  }, EXECUTOR_REFRESH_MS)
}

function clearExecutorRefresh() {
  if (executorTimer) { clearInterval(executorTimer); executorTimer = null }
}

  return {
    templates, templatesError, templatePage, templateSearch, appliedTemplateQ,
    templatesLoading, templateQuerying, ENGINE_OPTIONS, engineDrafts,
    filteredTemplates, templatePages, legacyTemplateCount, pagedTemplates,
    sandboxStateFilter, sandboxSearch, sandboxAppliedQ, sandboxRows, sandboxTotal,
    sandboxCounts, sandboxPage, sandboxPageSize, sandboxLoading, sandboxQuerying,
    sandboxError, sandboxPages, sandboxGrandTotal, sandboxStats,
    loadTemplates, retryTemplates, applyTemplateSearch, clearTemplateSearch,
    engineName, engineChoices, loadSandboxes,
    ensureExecutorRefresh, clearExecutorRefresh, setProbePollingEnsurer, probeJobs,
  }
}
