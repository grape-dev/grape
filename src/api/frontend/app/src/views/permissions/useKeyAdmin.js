import { ref, computed } from 'vue'
import { fetchEffective, subjectRef } from '../../lib/authzProjection.js'
import {
  capabilityKey,
  capabilityState,
  capabilitiesUnverified,
  currentUserId,
  filterGrantableCapabilities,
  keyRowScopes,
} from './helpers.js'
import {
  CATALOG_LEVELS, capabilityDomainOf, catalogLabel, catalogLevelAllowed, catalogLevelLabel, catalogSelectedCount, catalogState, catalogSummaries, applyCatalogLevel, catalogsForDomain, PERMISSION_CATALOGS,
} from './permissionCatalog.js'

// 数值五源（架构守护 B2，Issue #7909，docs/issue-7909/pending-values.md）：/authz/effective
// 页内并发上限；单位=同时在途请求数，边界=超出的请求在 limitedEffective() 内 FIFO 排队不丢弃。
// 当前值 6 取自 Chromium 每源 HTTP/1.1 连接默认上限 kNormal=6（net/socket/client_socket_pool_manager.cc，
// https://chromium.googlesource.com/chromium/src/+/refs/heads/main/net/socket/client_socket_pool_manager.cc）。
// 未做目标浏览器加载实测：<undecided: 需要 /authz/effective 扇出规模与耗时实测以收敛并发上限>。
const MAX_EFFECTIVE_CONCURRENCY = 6

// 数值五源（架构守护 B2，Issue #8031，docs/issue-8031/pending-values.md）：编辑区临时高亮反馈时长；
// <undecided: 需要产品/UX 高亮反馈时长要求或前端实测>。
const KEY_EDITOR_HIGHLIGHT_MS = 1800

/** 个人 API Key 授权编辑：加载绑定/范围、切换详情、保存/撤销授权。 */
export function useKeyAdmin({ API, orgId, tokens, caps, call, t, G, orgNameOf, scopeLabel, setTab }) {
  const keyId = ref('')
  const keyEditorOpen = ref(false)
  const keyRows = ref([])
  const keyOrgRepos = ref({})
  const activeKeyRowUid = ref('')
  const activeKeyRow = computed(() => keyRows.value.find((r) => r.uid === activeKeyRowUid.value) || keyRows.value[0] || null)
  const visibleKeyRows = computed(() => activeKeyRow.value ? [activeKeyRow.value] : [])
  function keyRowSig(row) { return row ? [row.org_id, row.kind, row.kind === 'repo' ? row.repo : ''].join('|') : '' }
  const keyDetailId = ref('')
  const keyDetail = ref([])
  const keyDetailScope = ref('')
  const keyDetailLoading = ref(false)
  const keyScopes = ref({})
  const keyDecisions = ref({})
  let keyBindings = []
  let keyRowSeq = 0
  let keyDecisionSeq = 0
  const keyPending = new Map()
  let effectiveActive = 0
  const effectiveWaiting = []
  function limitedEffective(run) {
    return new Promise((resolve, reject) => {
      const attempt = () => {
        if (effectiveActive >= MAX_EFFECTIVE_CONCURRENCY) {
          effectiveWaiting.push(attempt)
          return
        }
        effectiveActive += 1
        Promise.resolve().then(run).then(resolve, reject).finally(() => {
          effectiveActive -= 1
          const next = effectiveWaiting.shift()
          if (next) next()
        })
      }
      attempt()
    })
  }
  const keyEditorHighlight = ref(false)
  const keyEditSeq = ref(0)
  let keyDetailReq = 0
  let keyEditorTimer = null

  function bindingCaps(b) {
    return Array.isArray(b && b.capabilities) ? b.capabilities : []
  }
  function clearEditorHighlight() {
    if (keyEditorTimer) {
      clearTimeout(keyEditorTimer)
      keyEditorTimer = null
    }
    keyEditorHighlight.value = false
  }
  function triggerEditorFeedback() {
    clearEditorHighlight()
    keyEditorHighlight.value = true
    keyEditSeq.value += 1
    keyEditorTimer = setTimeout(() => {
      keyEditorHighlight.value = false
      keyEditorTimer = null
    }, KEY_EDITOR_HIGHLIGHT_MS)
  }
  async function fetchKeyBindings() {
    const r = await call('GET', '/authz/key-bindings')
    keyBindings = r.items || []
    return keyBindings
  }
  async function loadKeyDetail(id, scope, seq) {
    const all = scope ? keyBindings : await fetchKeyBindings()
    if (seq !== keyDetailReq) return
    const active = all.filter((b) => b.subject_ref === `key:${id}` && b.status === 'active')
    const targets = scope ? active.filter((b) => String(b.scope_ref || '') === String(scope)) : active
    keyDetail.value = targets.map((b) => ({ ...b, caps: bindingCaps(b) }))
  }
  async function toggleKey(id) {
    keyEditorOpen.value = false
    clearEditorHighlight()
    keyDetailReq += 1
    const seq = keyDetailReq
    if (keyDetailId.value === id && !keyDetailScope.value) {
      keyDetailId.value = ''
      keyDetail.value = []
      keyDetailLoading.value = false
      return
    }
    keyDetailId.value = id
    keyDetailScope.value = ''
    keyDetail.value = []
    keyDetailLoading.value = true
    try {
      await loadKeyDetail(id, '', seq)
    } catch (e) {
      /* call() already surfaced the error */
    } finally {
      if (seq === keyDetailReq) keyDetailLoading.value = false
    }
  }
  async function showKeyScope(id, scope) {
    if (!scope) return
    keyDetailReq += 1
    const seq = keyDetailReq
    if (keyDetailId.value === id && keyDetailScope.value === scope) {
      keyDetailId.value = ''
      keyDetailScope.value = ''
      keyDetail.value = []
      keyDetailLoading.value = false
      return
    }
    keyDetailId.value = id
    keyDetailScope.value = scope
    keyDetail.value = []
    keyDetailLoading.value = true
    try {
      if (!keyBindings.length) await fetchKeyBindings()
      if (seq !== keyDetailReq) return
      // Reuse freshly loaded bindings when possible; only refetch on a miss/cold cache.
      if (!keyBindings.some((b) => b.subject_ref === `key:${id}` && b.status === 'active')) {
        await fetchKeyBindings()
        if (seq !== keyDetailReq) return
      }
      await loadKeyDetail(id, scope, seq)
    } catch (e) {
      /* call() already surfaced the error */
    } finally {
      if (seq === keyDetailReq) keyDetailLoading.value = false
    }
  }
  async function loadKeyScopes(list) {
    const out = {}
    const items = await fetchKeyBindings()
    for (const k of list || []) {
      const ref = 'key:' + k.id
      const scopes = [...new Set(items
        .filter((b) => b.subject_ref === ref && b.status === 'active')
        .map((b) => String(b.scope_ref || '')))]
      out[k.id] = scopes.filter(Boolean)
    }
    keyScopes.value = out
  }
  function keyNewRow(org, kind) {
    keyRowSeq += 1
    return { uid: 'kr' + keyRowSeq, org_id: org || orgId.value, kind: kind || 'org', repo: '', capabilities: [], bundle_code: '' }
  }
  function keyRowScope(row) {
    return row.kind === 'repo'
      ? `org:${row.org_id}/repo:${row.repo || ''}`
      : `org:${row.org_id}`
  }
  function keyRowLabel(row) {
    if (row.kind === 'repo' && row.repo === '__all__') {
      return t('repo_all_label', { org: orgNameOf(row.org_id) })
    }
    return scopeLabel(keyRowScope(row))
  }
  function keyRowIsRepoScoped(row) {
    return !!row && row.kind === 'repo'
  }
  function keyCatalogsFor(row) {
    return keyRowIsRepoScoped(row) ? catalogsForDomain('repo') : PERMISSION_CATALOGS
  }
  function keyCapsFor(row) {
    return caps.value.filter((c) => !keyRowIsRepoScoped(row) || c.domain === 'repo')
  }
  function keyCatalogRows(row) {
    const english = G.I18N && G.I18N.getLang && G.I18N.getLang() === 'en'
    return keyCatalogsFor(row).map((catalog) => ({
      catalog,
      label: catalogLabel(catalog, english),
      state: catalogState(row.capabilities, catalog),
      selected: catalogSelectedCount(row.capabilities, catalog),
      options: CATALOG_LEVELS.map((level) => ({
        level,
        label: catalogLevelLabel(level, english),
        allowed: catalogLevelAllowed(catalog, level),
      })),
    }))
  }
  async function applyKeyCatalogLevel(row, catalogId, level) {
    const catalog = keyCatalogsFor(row).find((item) => item.id === catalogId)
    if (!catalog || !catalogLevelAllowed(catalog, level)) return
    await ensureRowDecisions(row)
    const allowedCodes = keyCapsFor(row)
      .map((item) => item.code)
      .filter((code) => keyCapState(row, code) === 'allowed')
    row.capabilities = applyCatalogLevel(row.capabilities, catalog, level, allowedCodes)
  }
  function rowScopes(row) {
    const repos = row && row.kind === 'repo' && row.repo === '__all__'
      ? (keyOrgRepos.value[row.org_id] || [])
      : []
    return keyRowScopes(row, repos)
  }
  function patchDecisions(patch) {
    keyDecisions.value = { ...keyDecisions.value, ...patch }
  }
  function resetKeyDecisions() {
    keyDecisionSeq += 1
    keyPending.clear()
    keyDecisions.value = {}
  }
  function ensureDecisionsFor(scopes, codes) {
    const uid = currentUserId()
    if (!uid) {
      const patch = {}
      for (const scope of scopes || []) {
        for (const code of codes || []) {
          patch[capabilityKey(scope, code)] = { allow: false, error: true, loading: false }
        }
      }
      patchDecisions(patch)
      return Promise.resolve()
    }
    const subject = subjectRef(uid)
    const seq = keyDecisionSeq
    const tasks = []
    for (const scope of scopes || []) {
      for (const code of codes || []) {
        const key = capabilityKey(scope, code)
        const existing = keyDecisions.value[key]
        if (existing && !existing.loading && !existing.error) continue
        if (keyPending.has(key)) { tasks.push(keyPending.get(key)); continue }
        patchDecisions({ [key]: { allow: false, error: false, loading: true } })
        const task = limitedEffective(() => (
          seq !== keyDecisionSeq ? Promise.resolve(null) : fetchEffective((url) => API.get(url), { subject, capability: code, scope })
        ))
          .then((decision) => {
            if (seq !== keyDecisionSeq || !decision) return
            patchDecisions({
              [key]: {
                allow: decision.allow === true && !decision.error,
                error: !!decision.error,
                loading: false,
              },
            })
          })
          .finally(() => {
            if (keyPending.get(key) === task) keyPending.delete(key)
          })
        keyPending.set(key, task)
        tasks.push(task)
      }
    }
    return Promise.all(tasks)
  }
  async function ensureRowDecisions(row) {
    const scopes = rowScopes(row)
    const codes = keyCapsFor(row).map((c) => c.code)
    if (!scopes.length || !codes.length) return
    await ensureDecisionsFor(scopes, codes)
  }
  function keyCapState(row, code) {
    return capabilityState(keyDecisions.value, rowScopes(row), code)
  }
  function isKeyCapDisabled(row, code) {
    return keyCapState(row, code) !== 'allowed'
  }
  function keyCapHint(row, code) {
    const state = keyCapState(row, code)
    if (state === 'allowed') return ''
    if (state === 'loading') return t('capability_checking')
    if (state === 'error') return t('capability_check_failed')
    if (state === 'no_scope') return t('select_repo_first')
    return t('capability_not_owned')
  }
  async function loadKeyOrgRepos(org) {
    if (!org || keyOrgRepos.value[org]) return
    const d = await call('GET', '/authz/repos?org_id=' + encodeURIComponent(org))
    keyOrgRepos.value = { ...keyOrgRepos.value, [org]: (d.items || []).map((x) => x.repo_name || x.name || x.full_name || '').filter(Boolean) }
  }
  async function changeKeyRowOrg(row) {
    await loadKeyOrgRepos(row.org_id)
    await ensureRowDecisions(row)
  }
  async function changeKeyRowKind(row) {
    row.repo = ''
    row.capabilities = []
    await ensureRowDecisions(row)
  }
  async function changeKeyRowRepo(row) {
    await ensureRowDecisions(row)
  }
  function addKeyRow() {
    const row = keyNewRow(orgId.value, 'org')
    keyRows.value = [...keyRows.value, row]
    activeKeyRowUid.value = row.uid
    return loadKeyOrgRepos(row.org_id).then(() => ensureRowDecisions(row))
  }
  async function selectAllKeyRow(row) {
    const scopes = rowScopes(row)
    const codes = keyCapsFor(row).map((c) => c.code)
    await ensureDecisionsFor(scopes, codes)
    row.capabilities = filterGrantableCapabilities(keyDecisions.value, scopes, codes)
  }
  async function saveKeyRow(row) {
    if (!keyId.value || !row.org_id) return
    if (row.kind === 'repo' && !row.repo) return G.app.showToast(t('select_repo_first'))
    let repos = [row.repo]
    if (row.kind === 'repo' && row.repo === '__all__') {
      repos = keyOrgRepos.value[row.org_id] || []
      if (!repos.length) return G.app.showToast(t('no_repo_grantable'))
    }
    const scopes = row.kind === 'repo'
      ? repos.map((repo) => `org:${row.org_id}/repo:${repo}`)
      : [`org:${row.org_id}`]
    const codes = keyCapsFor(row).map((c) => c.code)
    const selected = (row.capabilities || []).filter((code) => row.kind === 'org' || capabilityDomainOf(code) === 'repo')
    await ensureDecisionsFor(scopes, codes)
    if (capabilitiesUnverified(keyDecisions.value, scopes, selected)) {
      return G.app.showToast(t('capability_check_failed'))
    }
    const capabilities = filterGrantableCapabilities(keyDecisions.value, scopes, selected)
      .filter((code) => row.kind === 'org' || capabilityDomainOf(code) === 'repo')
    try {
      for (const scope of scopes) {
        await call('PUT', '/authz/api-keys/' + encodeURIComponent(keyId.value) + '/grants', {
          org_id: row.org_id, scope, capabilities,
        })
      }
    } catch (e) {
      const stale = { ...keyDecisions.value }
      for (const scope of scopes) {
        for (const code of codes) delete stale[capabilityKey(scope, code)]
      }
      keyDecisions.value = stale
      await ensureDecisionsFor(scopes, codes)
      throw e
    }
    G.app.showToast(t('grant_saved', { label: keyRowLabel(row) }))
    await loadKeySelection()
    await loadKeyScopes(tokens.value)
  }
  async function removeKeyRow(row) {
    if (row.bundle_code) {
      await call('PUT', '/authz/api-keys/' + encodeURIComponent(keyId.value) + '/grants', {
        org_id: row.org_id, scope: keyRowScope(row), capabilities: [],
      })
    }
    keyRows.value = keyRows.value.filter((x) => x.uid !== row.uid)
    if (activeKeyRowUid.value === row.uid) activeKeyRowUid.value = keyRows.value[0] ? keyRows.value[0].uid : ''
    await loadKeyScopes(tokens.value)
  }
  function keyCatalogSummary(id) {
    const ref = `key:${id}`
    const caps = new Set()
    keyBindings.forEach((b) => {
      if (b.subject_ref !== ref || b.status !== 'active') return
      bindingCaps(b).forEach((x) => caps.add(x.code))
    })
    if (!caps.size) return []
    const english = G.I18N && G.I18N.getLang && G.I18N.getLang() === 'en'
    return catalogSummaries([...caps]).map((item) => ({
      id: item.catalog.id,
      label: catalogLabel(item.catalog, english),
      state: item.state,
      level: catalogLevelLabel(item.state, english),
      title: english
        ? item.selected + ' of ' + (item.catalog.read.length + item.catalog.write.length) + ' permissions'
        : item.selected + ' / ' + (item.catalog.read.length + item.catalog.write.length),
    }))
  }
  async function loadKeySelection() {
    if (!keyId.value) return
    const previousScope = keyRowSig(activeKeyRow.value)
    const all = await fetchKeyBindings()
    const active = all.filter((b) => b.subject_ref === `key:${keyId.value}` && b.status === 'active')
    const rows = active.map((b) => {
      const scope = String(b.scope_ref || '')
      const repo = scope.indexOf('/repo:') >= 0 ? scope.split('/repo:')[1] : ''
      const left = scope.indexOf('/repo:') >= 0 ? scope.split('/repo:')[0] : scope
      const org = left.startsWith('org:') ? left.slice(4) : orgId.value
      const capabilities = bindingCaps(b).map((x) => x.code)
      return { ...keyNewRow(org, repo ? 'repo' : 'org'), repo, capabilities, bundle_code: b.bundle_code }
    })
    keyRows.value = rows.length ? rows : [keyNewRow(orgId.value, 'org')]
    const kept = previousScope ? keyRows.value.find((r) => keyRowSig(r) === previousScope) : null
    activeKeyRowUid.value = kept ? kept.uid : (keyRows.value[0] ? keyRows.value[0].uid : '')
    await Promise.all(keyRows.value.map((row) => loadKeyOrgRepos(row.org_id)))
    await Promise.all(keyRows.value.map((row) => ensureRowDecisions(row)))
  }
  async function editKey(id) {
    keyEditorOpen.value = true
    keyId.value = String(id)
    keyDetailReq += 1
    keyDetailId.value = ''
    keyDetailScope.value = ''
    keyDetail.value = []
    resetKeyDecisions()
    keyDetailLoading.value = false
    setTab('personal')
    triggerEditorFeedback()
    try {
      await loadKeySelection()
    } catch (e) {
      /* call() already surfaced the error */
    }
  }
  return {
    keyId, keyEditorOpen, keyRows, activeKeyRowUid, activeKeyRow, visibleKeyRows, keyOrgRepos, keyDetailId, keyDetail, keyDetailScope, keyDetailLoading,
    keyScopes, keyEditorHighlight, keyEditSeq,
    fetchKeyBindings, toggleKey, showKeyScope, loadKeyScopes, keyNewRow, keyRowScope, keyRowLabel,
    keyCapsFor, loadKeyOrgRepos, addKeyRow, selectAllKeyRow, saveKeyRow, removeKeyRow,
    loadKeySelection, editKey, isKeyCapDisabled, keyCapHint,
    changeKeyRowOrg, changeKeyRowKind, changeKeyRowRepo,
    keyCatalogRows, applyKeyCatalogLevel, keyCatalogSummary,
  }
}
