// Shared admin HTTP plumbing.
//
// 抽取自 AdminGlobalWorkersTabs.vue：token 读取、401 刷新重试、错误文案归一。
// 调用路径与参数保持原样（`/api/admin` + path），只把重复实现收敛到一处。

export const ADMIN_TOKEN_KEY = 'grape_admin_token'

export function adminToken() {
  return globalThis.localStorage.getItem(ADMIN_TOKEN_KEY) || ''
}

// 单一 refresh 入口：主动续期（AdminView 定时器）与 401 兜底（本文件的 api()）
// 都只调这里，避免同一条 refresh 逻辑存在两条链、失败文案各说各话。
// 成功返回新 token 并落 localStorage；失败返回 ''（调用方决定是否跳登录）。
export async function refreshAdminToken() {
  try {
    const rr = await fetch('/api/admin/refresh', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
      credentials: 'same-origin',
    })
    const rd = await rr.json().catch(() => ({}))
    if (rr.ok && rd.token) {
      globalThis.localStorage.setItem(ADMIN_TOKEN_KEY, rd.token)
      return rd.token
    }
  } catch (e) {
    // 网络/解析失败都当「刷新失败」，由调用方走 401 兜底或忽略。
  }
  return ''
}

// 401（会话过期）：需清空陈旧数据并提示重登；403（权限不足）不是会话过期，
// 重登解决不了，保留旧数据、按普通错误展示文案。
export function isAdminAuthError(err) {
  return !!err && err.status === 401
}

export function isAdminForbiddenError(err) {
  return !!err && err.status === 403
}

// 401 写入 authError：两个 composable 共用同一判定与文案赋值。
export function noteAdminAuthError(err, authError, tr) {
  if (!isAdminAuthError(err)) return false
  if (authError) authError.value = (err && err.message) || tr('err_session_expired')
  return true
}

export function reloginAdmin() {
  try { globalThis.localStorage.removeItem(ADMIN_TOKEN_KEY) } catch (e) { /* ignore */ }
  try { globalThis.location.reload() } catch (e) { /* ignore */ }
}

// 统一错误映射：后端 detail 是结构化对象，前端只展示稳定可读文案。
//
// 401 / 403 必须分开：管理台会话过期（401）此前被 `includes('401')` 归到
// err_api_key，界面上误报成「平台 API Key 无效」——管理员会去换 Provider 凭据，
// 而真正要做的是重新登录；403 是权限不足，也不该说成凭据失效。
export function humanizeAdminError(raw, tr) {
  const s = String(raw || '').trim()
  const low = s.toLowerCase()
  if (!s) return tr('request_failed')
  // Provider/平台凭据本身的问题优先（"Invalid API key" 可能来自 401 响应体）。
  if (low.includes('invalid api key') || low.includes('invalid token')) return tr('err_api_key')
  if (
    low.includes('403') ||
    low.includes('forbidden') ||
    low.includes('permission denied') ||
    low.includes('permission_denied')
  ) {
    return tr('err_forbidden')
  }
  if (
    low.includes('401') ||
    low.includes('unauthorized') ||
    low.includes('session expired') ||
    low.includes('token expired')
  ) {
    return tr('err_session_expired')
  }
  if (low.includes('scan failed') || low.includes('scan_failed')) return tr('err_scan')
  if (low.includes('too many connections') || low.includes('1040')) return tr('err_db_busy')
  if (low.includes('timeout') || low.includes('timed out')) return tr('err_timeout')
  // 不允许把 502: {'code': ...} 这样的原始 JSON 直接丢给用户
  if (/^\d{3}\s*:/.test(s) || /^\{.*\}$/.test(s) || /^[45]\d{2}\b/.test(s)) return tr('err_generic')
  return s
}

// 就地红字错误（DevBox 等表单）：{ text, url }，url 来自 detail.console_url。
export function apiErrorPayload(err, fallback) {
  return {
    text: (err && err.message) || fallback,
    url: (err && err.detail && err.detail.console_url) || '',
  }
}

export function createAdminApi(tr) {
  const humanizeErrorText = (raw) => humanizeAdminError(raw, tr)

  async function api(path, opts = {}) {
    const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) }
    if (adminToken()) headers.Authorization = 'Bearer ' + adminToken()
    const url = path.startsWith('/api/') ? path : '/api/admin' + path
    const res = await fetch(url, {
      ...opts,
      headers,
      body: opts.body && typeof opts.body === 'object' ? JSON.stringify(opts.body) : opts.body,
      credentials: 'same-origin',
    })
    const data = await res.json().catch(() => ({}))
    if (res.status === 401 && !opts._refreshed) {
      // 只续一次：refresh 成功才重放原请求，失败则按「管理台会话过期」收口。
      const token = await refreshAdminToken()
      if (token) return api(path, { ...opts, _refreshed: true })
      // Refresh failed: the stored token is stale. Clear it and tell the shell
      // so it can show the login card instead of reporting a bare 401.
      try {
        globalThis.localStorage.removeItem(ADMIN_TOKEN_KEY)
      } catch (err) {
        globalThis.console?.debug('admin session cleanup: removeItem failed', err)
      }
      try {
        globalThis.dispatchEvent(new CustomEvent('grape:admin-session-expired'))
      } catch (err) {
        globalThis.console?.debug('admin session cleanup: dispatch failed', err)
      }
      const e = new Error(tr('err_session_expired'))
      e.detail = data.detail
      e.status = 401
      throw e
    }
    if (!res.ok) {
      const e = new Error(
        humanizeErrorText(
          (data.detail && data.detail.message) ||
            (data.detail && data.detail.error_code) ||
            res.status + ' ' + res.statusText,
        ),
      )
      e.detail = data.detail
      e.status = res.status
      throw e
    }
    return data
  }

  return { api, humanizeErrorText }
}

// Global Workers 的只读/写入口集中在这里，路径与参数与抽取前逐字一致。
export function globalWorkersEndpoints(api) {
  return {
    list: () => api('/global-workers'),
    templates: (providerId) => api(`/global-workers/${providerId}/templates`),
    createProvider: (body) => api('/sandbox-providers', { method: 'POST', body }),
    updateProvider: (providerId, body) =>
      api(`/sandbox-providers/${providerId}`, { method: 'PUT', body }),
    deleteProvider: (providerId) =>
      api(`/sandbox-providers/${providerId}`, { method: 'DELETE', body: { confirm: true } }),
    createWorker: (body) => api('/global-workers', { method: 'POST', body }),
    updateWorker: (credentialId, body) =>
      api(`/global-workers/${credentialId}`, { method: 'PUT', body }),
    workerAction: (credentialId, action, body = {}) =>
      api(`/global-workers/${credentialId}/${action}`, { method: 'POST', body }),
    scanJobs: (providerId) =>
      api(`/global-workers/${providerId}/scan-jobs`, { method: 'POST', body: {} }),
    scanJob: (providerId, jobId) => api(`/global-workers/${providerId}/scan-jobs/${jobId}`),
    probeJobs: (providerId) => api(`/global-workers/${providerId}/probe-jobs?active=0`),
    probeTemplate: (providerId, templateId) =>
      api(`/global-workers/${providerId}/templates/${templateId}/probe-jobs`, {
        method: 'POST',
        body: {},
      }),
    publishTemplate: (providerId, templateId, body) =>
      api(`/global-workers/${providerId}/templates/${templateId}/publish`, {
        method: 'POST',
        body,
      }),
    disableTemplate: (providerId, templateId) =>
      api(`/global-workers/${providerId}/templates/${templateId}/disable`, {
        method: 'POST',
        body: {},
      }),
    deleteTemplate: (providerId, templateId) =>
      api(`/global-workers/${providerId}/templates/${templateId}`, { method: 'DELETE' }),
    cleanupMissing: (providerId) =>
      api(`/global-workers/${providerId}/templates/cleanup-missing`, {
        method: 'POST',
        body: {},
      }),
    sandboxes: (providerId, query) =>
      api(`/sandbox-providers/${providerId}/sandboxes?${query}`),
    observeSandboxes: (providerId) =>
      api(`/global-workers/${providerId}/sandboxes/observe`, { method: 'POST', body: {} }),
  }
}