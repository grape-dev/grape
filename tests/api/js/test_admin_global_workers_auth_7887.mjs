/**
 * 行为回归：管理台 401/403 认证失效、scan 软入队、共享 noteAdminAuthError。
 * 运行：node tests/api/js/test_admin_global_workers_auth_7887.mjs
 */
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'

const here = new URL(import.meta.url)
const appPkg = '../../../src/api/frontend/app/package.json'
const require = createRequire(new URL(appPkg, here))
const { ref } = require('vue')

const APP = '../../../src/api/frontend/app/src'
const apiMod = await import(new URL(`${APP}/composables/useAdminApi.js`, here))
const stateMod = await import(new URL(`${APP}/composables/useGlobalWorkersState.js`, here))
const actionsMod = await import(new URL(`${APP}/composables/useGlobalWorkersActions.js`, here))

const tr = (k) => k

// 1) 共享 helper：401 会话过期才引导重登；403 是权限不足（普通错误，不清数据）
assert.equal(apiMod.isAdminAuthError({ status: 401 }), true)
assert.equal(apiMod.isAdminAuthError({ status: 403 }), false)
assert.equal(apiMod.isAdminForbiddenError({ status: 403 }), true)
assert.equal(apiMod.isAdminAuthError({ status: 500 }), false)
assert.equal(apiMod.isAdminAuthError(null), false)
const authRef = ref('')
assert.equal(apiMod.noteAdminAuthError({ status: 401, message: 'expired' }, authRef, tr), true)
assert.equal(authRef.value, 'expired')
const authRef2 = ref('')
assert.equal(apiMod.noteAdminAuthError({ status: 403, message: '' }, authRef2, tr), false)
assert.equal(authRef2.value, '')
const authRef3 = ref('keep')
assert.equal(apiMod.noteAdminAuthError({ status: 500, message: 'oops' }, authRef3, tr), false)
assert.equal(authRef3.value, 'keep')

const storage = new Map([['grape_admin_token', 'tok']])
globalThis.localStorage = {
  getItem: (k) => storage.get(k) ?? null,
  setItem: (k, v) => storage.set(k, String(v)),
  removeItem: (k) => storage.delete(k),
}
let reloads = 0
globalThis.location = { reload: () => { reloads += 1 } }
apiMod.reloginAdmin()
assert.equal(storage.has('grape_admin_token'), false)
assert.equal(reloads, 1)

// 2) state.refresh 遇到 401/403：清陈旧数据、写 authError，并停止后续轮询
function makeState(initialList, apiImpl) {
  const selected = ref({ provider_id: 'p1' })
  const sandboxProvider = ref({ provider_id: 'p1' })
  const calls = { api: 0 }
  const state = stateMod.useGlobalWorkersState({
    api: (path, opts) => { calls.api += 1; return apiImpl(path, opts) },
    endpoints: { list: async () => initialList },
    tr,
    selected,
    sandboxProvider,
    onSearchMiss: () => {},
  })
  return { state, selected, sandboxProvider, calls }
}

const listData = {
  providers: [{ provider_id: 'p1', name: 'P1' }],
  workers: [{ credential_id: 1, provider_id: 'p1' }],
}
{
  const { state, selected, sandboxProvider, calls } = makeState(
    listData,
    async () => { throw Object.assign(new Error('expired'), { status: 401 }) },
  )
  await state.load()
  assert.equal(state.providers.value.length, 1)
  await state.refresh()
  assert.equal(state.authError.value, 'expired')
  assert.equal(state.loadError.value, 'expired')
  assert.deepEqual(state.providers.value, [])
  assert.deepEqual(state.workers.value, [])
  assert.equal(selected.value, null)
  assert.equal(sandboxProvider.value, null)
  const n = calls.api
  await state.refresh()
  assert.equal(calls.api, n, 'authError 后轮询应直接返回，不再发请求')
}
{
  const { state } = makeState(
    listData,
    async () => { throw Object.assign(new Error('forbidden'), { status: 403 }) },
  )
  await state.load()
  assert.equal(state.providers.value.length, 1)
  await state.refresh()
  assert.equal(state.authError.value, '')
  assert.equal(state.error.value, 'forbidden')
  assert.equal(state.providers.value.length, 1, '403 权限不足不清空已加载数据')
}
{
  const { state } = makeState(
    listData,
    async () => { throw Object.assign(new Error('500 oops'), { status: 500 }) },
  )
  await state.load()
  await state.refresh()
  assert.equal(state.authError.value, '')
  assert.equal(state.providers.value.length, 1, '非认证错误保留旧数据')
}

// 3) actions：scan 软入队提示、轮询遇 401 停止并写共享 authError
function makeActions(apiImpl) {
  const authError = ref('')
  const error = ref('')
  const selected = ref({ provider_id: 'p1', platform: 'cubesandbox' })
  const provider = { provider_id: 'p1', platform: 'cubesandbox' }
  const data = {
    templates: ref([]),
    engineDrafts: {},
    templatePage: ref(1),
    templateSearch: ref(''),
    appliedTemplateQ: ref(''),
    templatesLoading: ref(false),
    templateQuerying: ref(false),
    filteredTemplates: ref([]),
    loadTemplates: async () => {},
    sandboxRows: ref([]),
    sandboxTotal: ref(0),
    sandboxCounts: ref({}),
    sandboxLoading: ref(false),
    sandboxQuerying: ref(false),
    sandboxError: ref(''),
    sandboxAppliedQ: ref(''),
    probeJobs: {},
    engineName: (x) => String(x || ''),
  }
  const display = {
    providerActionReady: () => true,
    providerActionTip: () => '',
    validationState: () => ({}),
    executorState: () => '',
    executorCount: () => 0,
    probeExecutorReady: () => true,
    probeBlockedTip: () => '',
    templateUnavailable: () => false,
    findProvider: () => provider,
    providerIdOf: () => 'p1',
    isSelectedProviderCurrent: () => true,
    rowProviderId: () => 'p1',
    engineName: (x) => String(x || ''),
    probeLabel: () => '',
  }
  const actions = actionsMod.useGlobalWorkersActions({
    api: apiImpl,
    tr,
    humanizeErrorText: (s) => String(s || ''),
    error,
    load: async () => {},
    refreshProviders: async () => {},
    providerWorkerCount: () => 0,
    pview: ref('list'),
    wview: ref('list'),
    tab: ref('providers'),
    selected,
    sandboxProvider: ref(provider),
    sandboxBack: ref(null),
    providers: ref([provider]),
    workers: ref([]),
    enterWorkersContext: () => {},
    data,
    display,
    authError,
  })
  return { actions, authError, error }
}

{
  let mode = 'soft-queue'
  const { actions, authError, error } = makeActions(async (path) => {
    if (mode === 'auth') throw Object.assign(new Error('unauthorized'), { status: 401 })
    if (path.endsWith('/scan-jobs')) {
      return { job_id: 'scan-1', status: 'queued', reason: 'NO_SCAN_EXECUTOR', reused: false }
    }
    if (path.includes('/scan-jobs/')) {
      return { job_id: 'scan-1', status: 'running', done: 0, total: 0 }
    }
    return {}
  })
  await actions.scan()
  actions.clearScanTimer()
  assert.equal(actions.jobId.value, 'scan-1')
  assert.equal(actions.notice.text, 'scan_queued_for_worker')
  assert.equal(authError.value, '')

  actions.jobId.value = 'scan-1'
  mode = 'auth'
  await actions.pollJob()
  actions.clearScanTimer()
  assert.equal(authError.value, 'unauthorized')
  assert.equal(error.value, 'unauthorized')
}

{
  const { actions, authError, error } = makeActions(async () => {
    throw Object.assign(new Error('forbidden poll'), { status: 403 })
  })
  actions.ensureProbePolling()
  await actions.pollProbeJobs(0)
  assert.equal(authError.value, '', '403 不是会话过期，不写 authError/不引导重登')
  assert.equal(error.value, 'forbidden poll')
  assert.equal(actions.notice.text, 'err_forbidden')
  actions.clearProbePolling()
}

// 4) scan 软入队后轮询超时：必须退出「扫描中」状态，按钮可再次点击
{
  const { actions } = makeActions(async (path) => {
    if (path.endsWith('/scan-jobs')) {
      return { job_id: 'scan-2', status: 'queued', reason: 'NO_SCAN_EXECUTOR', reused: false }
    }
    return { job_id: 'scan-2', status: 'queued' }
  })
  const realNow = Date.now
  let fake = realNow()
  Date.now = () => fake
  try {
    await actions.scan()
    assert.equal(actions.scanActive.value, true)
    fake += 10 * 60 * 1000 + 1
    await actions.pollJob()
    assert.equal(actions.scanActive.value, false)
    assert.equal(actions.jobId.value, '')
    assert.equal(actions.notice.text, 'scan_timeout')
  } finally {
    actions.clearScanTimer()
    Date.now = realNow
  }
}

// 5) 软入队轮询按 3s→6s→15s→30s 退避，进入 running 后恢复 1.5s
{
  const delays = []
  let pollStatus = 'queued'
  const realSetTimeout = globalThis.setTimeout
  const { actions } = makeActions(async (path) => {
    if (path.endsWith('/scan-jobs')) {
      return { job_id: 'scan-3', status: 'queued', reason: 'NO_SCAN_EXECUTOR', reused: false }
    }
    return { job_id: 'scan-3', status: pollStatus }
  })
  globalThis.setTimeout = (fn, ms) => { delays.push(ms); return 1 }
  try {
    await actions.scan()          // 入队即 poll 一次：queued → 3s
    assert.equal(actions.scanActive.value, true)
    await actions.pollJob()       // 仍 queued → 6s
    await actions.pollJob()       // 仍 queued → 15s
    await actions.pollJob()       // 仍 queued → 30s
    pollStatus = 'running'
    await actions.pollJob()       // 进入 running → 1.5s 快轮询
    assert.deepEqual(
      delays.filter(ms => [1500, 3000, 6000, 15000, 30000].includes(ms)),
      [3000, 6000, 15000, 30000, 1500])
  } finally {
    globalThis.setTimeout = realSetTimeout
    actions.clearScanTimer()
  }
}

// 6) 软入队轮询退避序列可由 globalThis.__GRAPE_SCAN_BACKOFF_MS 覆盖
{
  const delays = []
  const realSetTimeout = globalThis.setTimeout
  globalThis.__GRAPE_SCAN_BACKOFF_MS = '5000,9000'
  const { actions } = makeActions(async (path) => {
    if (path.endsWith('/scan-jobs')) {
      return { job_id: 'scan-4', status: 'queued', reason: 'NO_SCAN_EXECUTOR', reused: false }
    }
    return { job_id: 'scan-4', status: 'queued' }
  })
  globalThis.setTimeout = (fn, ms) => { delays.push(ms); return 1 }
  try {
    await actions.scan()
    await actions.pollJob()
    await actions.pollJob()
    assert.deepEqual(
      delays.filter(ms => [5000, 9000].includes(ms)),
      [5000, 9000, 9000])
  } finally {
    delete globalThis.__GRAPE_SCAN_BACKOFF_MS
    globalThis.setTimeout = realSetTimeout
    actions.clearScanTimer()
  }
}

// 7) sandbox 列表：403 权限不足保留已加载数据；401 会话过期才清空
{
  const dataMod = await import(new URL(`${APP}/composables/useGlobalWorkersData.js`, here))
  let failStatus = 0
  const sandboxProvider = ref({ provider_id: 'p1' })
  const authError = ref('')
  const data = dataMod.useGlobalWorkersData({
    api: async () => {
      if (failStatus) {
        throw Object.assign(new Error(failStatus === 403 ? 'forbidden' : 'expired'), { status: failStatus })
      }
      return { sandboxes: [{ id: 's1' }], total: 1, counts: { running: 1 } }
    },
    tr,
    error: ref(''),
    pageSize: 10,
    selected: ref(null),
    sandboxProvider,
    pview: {},
    refreshProviders: async () => {},
    display: {
      sandboxStateText: () => '',
      providerIdOf: (p) => (p && p.provider_id) || '',
      isSelectedProviderCurrent: () => true,
      isSandboxProviderCurrent: (pid) => !!sandboxProvider.value && sandboxProvider.value.provider_id === pid,
    },
    authError,
  })
  await data.loadSandboxes()
  assert.equal(data.sandboxRows.value.length, 1)
  failStatus = 403
  await data.loadSandboxes()
  assert.equal(data.sandboxRows.value.length, 1, '403 保留已加载 sandbox 数据')
  assert.equal(data.sandboxError.value, 'forbidden')
  assert.equal(authError.value, '')
  failStatus = 401
  await data.loadSandboxes()
  assert.equal(data.sandboxRows.value.length, 0, '401 清空 sandbox 数据')
  assert.equal(authError.value, 'expired')
}

// 5) Provider 动态字段：切换/打开下一对象必须重置，不能把上一 Provider 的 extra 值带过去
{
  const platformsResp = {
    platforms: [
      {
        platform: 'agentsphere',
        ui_schema: { groups: [{ title: 'Connection', fields: [
          { name: 'gateway_url', label: 'Gateway URL', default: '', required: true },
          { name: 'timeout', label: 'Timeout (s)', type: 'number', default: 30 },
        ] }] },
      },
      {
        platform: 'cubesandbox',
        ui_schema: { groups: [{ title: 'Runtime', fields: [
          { name: 'runtime_pool', label: 'Runtime pool', default: 'default' },
        ] }] },
      },
    ],
  }
  const { actions } = makeActions(async (path) => {
    if (path === '/api/settings/sandbox-platforms') return platformsResp
    return {}
  })
  await actions.loadPlatforms()
  await actions.openEditProvider({
    provider_id: 'p1', name: 'A', platform: 'agentsphere',
    extra_config: { gateway_url: 'https://a.example.test', timeout: 99 },
  })
  assert.equal(actions.editForm.gateway_url, 'https://a.example.test')
  assert.equal(actions.editForm.timeout, 99)
  await actions.openEditProvider({
    provider_id: 'p2', name: 'B', platform: 'agentsphere', extra_config: {},
  })
  assert.equal(actions.editForm.gateway_url, '', '新 Provider 缺 gateway_url 时应回落默认值')
  assert.equal(actions.editForm.timeout, 30, '新 Provider 缺 timeout 时不能残留上一 Provider 的 99')

  actions.pform.gateway_url = 'https://stale.example.test'
  actions.pform.timeout = 77
  actions.pform.platform = 'cubesandbox'
  actions.onPlatformChange()
  assert.equal('gateway_url' in actions.pform, false, '切换平台后旧平台动态字段应被清除')
  assert.equal('timeout' in actions.pform, false)
  assert.equal(actions.pform.runtime_pool, 'default')

  actions.pform.platform = 'agentsphere'
  actions.pform.gateway_url = 'https://stale.example.test'
  actions.platforms.value = platformsResp.platforms
  actions.resetProviderForm()
  assert.equal(actions.pform.gateway_url, '', '重置创建表单后动态字段应恢复默认')
  assert.equal(actions.pform.timeout, 30)
}

console.log('OK: admin global workers auth behavior')
process.exit(0)
