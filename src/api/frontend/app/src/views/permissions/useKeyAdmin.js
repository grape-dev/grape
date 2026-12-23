import { ref } from 'vue'

/** 个人 API Key 授权编辑：加载绑定/范围、切换详情、保存/撤销授权。 */
export function useKeyAdmin({ API, orgId, tokens, caps, call, t, G, orgNameOf, scopeLabel, setTab }) {
  const keyId = ref('')
  const keyEditorOpen = ref(false)
  const keyRows = ref([])
  const keyOrgRepos = ref({})
  const keyDetailId = ref('')
  const keyDetail = ref([])
  const keyDetailScope = ref('')
  const keyScopes = ref({})
  let keyBindings = []
  let keyRowSeq = 0

  function bindingCaps(b) {
    return Array.isArray(b && b.capabilities) ? b.capabilities : []
  }
  async function fetchKeyBindings() {
    const r = await call('GET', '/authz/key-bindings')
    keyBindings = r.items || []
    return keyBindings
  }
  async function loadKeyDetail(id, scope) {
    const all = scope ? keyBindings : await fetchKeyBindings()
    const active = all.filter((b) => b.subject_ref === `key:${id}` && b.status === 'active')
    const targets = scope ? active.filter((b) => String(b.scope_ref || '') === String(scope)) : active
    keyDetail.value = targets.map((b) => ({ ...b, caps: bindingCaps(b) }))
  }
  async function toggleKey(id) {
    keyEditorOpen.value = false
    if (keyDetailId.value === id && !keyDetailScope.value) {
      keyDetailId.value = ''
      keyDetail.value = []
      return
    }
    keyDetailId.value = id
    keyDetailScope.value = ''
    try {
      await loadKeyDetail(id, '')
    } catch (e) {
      /* call() already surfaced the error */
    }
  }
  async function showKeyScope(id, scope) {
    if (!scope) return
    if (keyDetailId.value === id && keyDetailScope.value === scope) {
      keyDetailId.value = ''
      keyDetailScope.value = ''
      keyDetail.value = []
      return
    }
    keyDetailId.value = id
    keyDetailScope.value = scope
    try {
      if (!keyBindings.length) await fetchKeyBindings()
      // Reuse freshly loaded bindings when possible; only refetch on a miss/cold cache.
      if (!keyBindings.some((b) => b.subject_ref === `key:${id}` && b.status === 'active')) {
        await fetchKeyBindings()
      }
      await loadKeyDetail(id, scope)
    } catch (e) {
      /* call() already surfaced the error */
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
  function keyCapsFor(row) {
    return caps.value.filter((c) => c.domain === row.kind)
  }
  async function loadKeyOrgRepos(org) {
    if (!org || keyOrgRepos.value[org]) return
    const d = await call('GET', '/authz/repos?org_id=' + encodeURIComponent(org))
    keyOrgRepos.value = { ...keyOrgRepos.value, [org]: (d.items || []).map((x) => x.repo_name || x.name || x.full_name || '').filter(Boolean) }
  }
  function addKeyRow() {
    const row = keyNewRow(orgId.value, 'org')
    keyRows.value = [...keyRows.value, row]
    return loadKeyOrgRepos(row.org_id)
  }
  function selectAllKeyRow(row) {
    row.capabilities = keyCapsFor(row).map((c) => c.code)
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
    for (const scope of scopes) {
      await call('PUT', '/authz/api-keys/' + encodeURIComponent(keyId.value) + '/grants', {
        org_id: row.org_id, scope, capabilities: row.capabilities || [],
      })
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
    await loadKeyScopes(tokens.value)
  }
  async function loadKeySelection() {
    if (!keyId.value) return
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
    await Promise.all(keyRows.value.map((row) => loadKeyOrgRepos(row.org_id)))
  }
  async function editKey(id) {
    keyEditorOpen.value = true
    keyId.value = String(id)
    keyDetailId.value = ''
    keyDetailScope.value = ''
    keyDetail.value = []
    setTab('personal')
    try {
      await loadKeySelection()
    } catch (e) {
      /* call() already surfaced the error */
    }
  }
  return {
    keyId, keyEditorOpen, keyRows, keyOrgRepos, keyDetailId, keyDetail, keyDetailScope, keyScopes,
    fetchKeyBindings, toggleKey, showKeyScope, loadKeyScopes, keyNewRow, keyRowScope, keyRowLabel,
    keyCapsFor, loadKeyOrgRepos, addKeyRow, selectAllKeyRow, saveKeyRow, removeKeyRow,
    loadKeySelection, editKey,
  }
}