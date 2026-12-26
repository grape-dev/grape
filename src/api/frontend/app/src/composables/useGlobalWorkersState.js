// Global Workers 列表状态：列表数据、加载/错误、分页与筛选。
//
// 只承载「服务端列表 + 本地筛选/分页」这部分状态；页面上的动作函数（scan /
// probe / publish / worker 生命周期）仍留在 AdminGlobalWorkersTabs.vue，避免把
// 门禁（providerActionReady / providerActionTip）的调用点搬离静态守卫的检查范围。
import { computed, ref, watch } from 'vue'
import { isAdminForbiddenError, noteAdminAuthError } from './useAdminApi.js'

export function useGlobalWorkersState({
  api,
  endpoints,
  tr,
  selected,
  sandboxProvider,
  onSearchMiss,
}) {
  const providers = ref([])
  const workers = ref([])
  const loading = ref(false)
  const error = ref('')
  // Independent list-load error: the page renders an inline error state with a
  // retry action instead of masquerading a 500 as "no data" (UX audit P1-7).
  // Action errors keep using `error` (toast), so a failed save never blanks the
  // list UI.
  const loadError = ref('')
  // 401/403：刷新/轮询不能再静默保留旧数据；显式提示重新登录。
  const authError = ref('')


  const pageSize = ref(10)
  const providerPage = ref(1)
  const workerPage = ref(1)

  const searchInput = ref('')
  const appliedQ = ref('')
  const providerPlatformFilter = ref('')
  const providerStatusFilter = ref('')
  const providerQuerying = ref(false)

  const workerSearch = ref('')
  const appliedWorkerQ = ref('')
  const workerPlatform = ref('')
  const workerStatusFilter = ref('')
  const workerQuerying = ref(false)

  const boundWorkers = computed(() => {
    const pid = selected.value && selected.value.provider_id
    if (!pid) return []
    return workers.value.filter((w) => String(w.provider_id) === String(pid))
  })

  const workerProviderOptions = computed(() =>
    providers.value.filter((p) => !workerPlatform.value || String(p.platform || '') === workerPlatform.value),
  )

  const filteredProviders = computed(() => {
    const q = appliedQ.value.toLowerCase()
    return providers.value.filter((p) => {
      if (providerPlatformFilter.value && String(p.platform || '') !== providerPlatformFilter.value) {
        return false
      }
      // 待修复（凭据悬空）独立成桶：既不算启用，也不算普通的「已禁用」。
      const refState = String(p.credential_ref_state || '')
      if (providerStatusFilter.value === 'missing') return refState === 'missing'
      if (providerStatusFilter.value === 'enabled' && (!p.enabled || refState === 'missing')) {
        return false
      }
      if (providerStatusFilter.value === 'disabled' && (p.enabled || refState === 'missing')) {
        return false
      }
      if (!q) return true
      return (
        String(p.name || '').toLowerCase().includes(q) ||
        String(p.provider_id || '').toLowerCase().includes(q) ||
        String(p.platform || '').toLowerCase().includes(q) ||
        String(p.endpoint || '').toLowerCase().includes(q)
      )
    })
  })

  const providerFilters = computed(() => {
    const out = []
    if (providerPlatformFilter.value) {
      out.push({
        key: 'platform',
        label: providerPlatformFilter.value === 'cubesandbox' ? 'CubeSandbox' : 'DevBox',
      })
    }
    if (providerStatusFilter.value === 'enabled') out.push({ key: 'status', label: tr('enabled') })
    else if (providerStatusFilter.value === 'disabled') {
      out.push({ key: 'status', label: tr('disabled') })
    } else if (providerStatusFilter.value === 'missing') {
      out.push({ key: 'status', label: tr('credential_missing') })
    }
    return out
  })

  const workerFilters = computed(() => {
    const out = []
    if (workerPlatform.value) {
      out.push({
        key: 'platform',
        label: workerPlatform.value === 'cubesandbox' ? 'CubeSandbox' : 'DevBox',
      })
    }
    if (workerStatusFilter.value) {
      out.push({
        key: 'status',
        label: workerStatusFilter.value === 'active' ? tr('cred_active') : tr('cred_disabled'),
      })
    }
    return out
  })

  const filteredWorkers = computed(() => {
    const q = appliedWorkerQ.value.toLowerCase()
    return workers.value.filter((w) => {
      if (workerPlatform.value && String(w.platform || '') !== workerPlatform.value) return false
      if (workerStatusFilter.value && String(w.status || '') !== workerStatusFilter.value) {
        return false
      }
      if (!q) return true
      return (
        String(w.name || '').toLowerCase().includes(q) ||
        String(w.provider_id || '').toLowerCase().includes(q) ||
        String(w.platform || '').toLowerCase().includes(q) ||
        String(w.device_name || '').toLowerCase().includes(q) ||
        String(w.status || '').toLowerCase().includes(q)
      )
    })
  })

  const providerPages = computed(() =>
    Math.max(1, Math.ceil(filteredProviders.value.length / pageSize.value)),
  )
  const workerPages = computed(() =>
    Math.max(1, Math.ceil(filteredWorkers.value.length / pageSize.value)),
  )

  const pagedProviders = computed(() =>
    filteredProviders.value.slice(
      (providerPage.value - 1) * pageSize.value,
      providerPage.value * pageSize.value,
    ),
  )
  const pagedWorkers = computed(() =>
    filteredWorkers.value.slice(
      (workerPage.value - 1) * pageSize.value,
      workerPage.value * pageSize.value,
    ),
  )

  function clampListPages() {
    providerPage.value = Math.min(providerPage.value, providerPages.value)
    workerPage.value = Math.min(workerPage.value, workerPages.value)
  }

  function resetListPages() {
    providerPage.value = 1
    workerPage.value = 1
  }

  function clearProviderFilters() {
    providerPlatformFilter.value = ''
    providerStatusFilter.value = ''
    searchInput.value = ''
    appliedQ.value = ''
  }

  function clearWorkerFilters() {
    workerPlatform.value = ''
    workerStatusFilter.value = ''
    workerSearch.value = ''
    appliedWorkerQ.value = ''
  }

  async function applySearch() {
    if (providerQuerying.value) return
    providerQuerying.value = true
    await new Promise((r) => setTimeout(r, 180))
    appliedQ.value = searchInput.value.trim()
    providerPage.value = 1
    const q = appliedQ.value.toLowerCase()
    if (selected.value && q) {
      const p = selected.value
      const hit = [p.name, p.provider_id, p.platform, p.endpoint].some((v) =>
        String(v || '').toLowerCase().includes(q),
      )
      if (!hit && onSearchMiss) onSearchMiss()
    }
    providerQuerying.value = false
  }

  async function applyWorkerSearch() {
    if (workerQuerying.value) return
    workerQuerying.value = true
    await new Promise((r) => setTimeout(r, 180))
    appliedWorkerQ.value = workerSearch.value.trim()
    workerPage.value = 1
    workerQuerying.value = false
  }

  async function load() {
    loading.value = true
    error.value = ''
    loadError.value = ''
    try {
      const data = await endpoints.list()
      authError.value = ''
      providers.value = data.providers || []
      workers.value = data.workers || []
      if (selected.value) {
        selected.value =
          providers.value.find((p) => p.provider_id === selected.value.provider_id) || null
      }
      clampListPages()
    } catch (e) {
      error.value = e.message
      loadError.value = e.message
      if (noteAdminAuthError(e, authError, tr)) {
        // 仅 401 会话过期清空列表；403 权限不足/瞬时错误保留已加载数据。
        providers.value = []
        workers.value = []
      }
    } finally {
      loading.value = false
    }
  }

  // 周期刷新只更新 provider/executor 字段：不动搜索、分页、表单、路由与 selected 身份。
  let refreshInFlight = false
  async function refresh() {
    if (refreshInFlight || authError.value) return
    refreshInFlight = true
    try {
      const data = await api('/global-workers')
      authError.value = ''
      const rows = data.providers || []
      providers.value = rows
      workers.value = data.workers || []
      if (selected.value) {
        const pid = selected.value.provider_id
        selected.value = rows.find((p) => p.provider_id === pid) || selected.value
      }
      if (sandboxProvider.value) {
        const sid = sandboxProvider.value.provider_id
        sandboxProvider.value = rows.find((p) => p.provider_id === sid) || sandboxProvider.value
      }
    } catch (e) {
      if (noteAdminAuthError(e, authError, tr)) {
        // 会话失效（401）：清掉陈旧列表并停止继续轮询，页面显示重新登录提示。
        providers.value = []
        workers.value = []
        selected.value = null
        sandboxProvider.value = null
        loadError.value = authError.value
      } else if (isAdminForbiddenError(e)) {
        // 权限不足（403）：不是会话过期，不清空已加载数据、不引导重登，只展示错误文案。
        error.value = (e && e.message) || ''
      }
      // 其它瞬时网络错误保留旧值（下一次 tick 再试），不打断页面。
    } finally {
      refreshInFlight = false
    }
  }

  function providerWorkerCount(p) {
    const direct = Number(p.worker_count || (Array.isArray(p.workers) ? p.workers.length : 0))
    if (direct > 0) return direct
    return (workers.value || []).filter((w) => w.provider_id === p.provider_id).length
  }

  watch([providerPlatformFilter, providerStatusFilter], () => {
    providerPage.value = 1
  })
  watch([workerPlatform, workerStatusFilter], () => {
    workerPage.value = 1
  })

  return {
    providers,
    workers,
    loading,
    error,
    loadError,
    authError,
    pageSize,
    providerPage,
    workerPage,
    providerPages,
    workerPages,
    pagedProviders,
    pagedWorkers,
    filteredProviders,
    filteredWorkers,
    providerFilters,
    workerFilters,
    searchInput,
    appliedQ,
    providerPlatformFilter,
    providerStatusFilter,
    providerQuerying,
    workerSearch,
    appliedWorkerQ,
    workerPlatform,
    workerStatusFilter,
    workerQuerying,
    workerProviderOptions,
    boundWorkers,
    load,
    refresh,
    clampListPages,
    resetListPages,
    clearProviderFilters,
    clearWorkerFilters,
    applySearch,
    applyWorkerSearch,
    providerWorkerCount,
  }
}