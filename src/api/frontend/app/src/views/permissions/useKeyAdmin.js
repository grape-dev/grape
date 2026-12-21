import { ref } from 'vue'

/** 个人 API Key 授权编辑：加载绑定/范围、切换详情、保存/撤销授权。 */
export function useKeyAdmin({ API, orgId, tokens, caps, call, t, G, orgNameOf, scopeLabel, setTab }) {
  const keyId = ref('')
  const keyEditorOpen = ref(false)
  const keyRows = ref([])
  const keyOrgRepos = ref({})
  const keyDetailId = ref('')
  const keyDetail = ref([])
  const keyScopes = ref({})
  let keyBindings = []
  let keyRowSeq = 0

  async function fetchKeyBindings() {
    try {
      const r = await API.get('/authz/key-bindings')
      keyBindings = r.items || []
    } catch (e) {
      keyBindings = []
    }
    return keyBindings
  }
  async function toggleKey(id) {
    keyEditorOpen.value = false
    if (keyDetailId.value === id) { keyDetailId.value = ''; return }
    keyDetailId.value = id
    const all = await fetchKeyBindings()
    const active = all.filter((b) => b.subject_ref === `key:${id}` && b.status === 'active')
    const uniq = [...new Set(active.map((b) => b.bundle_code))]
    const capMap = {}
    if (uniq.length) {
      try {
        const d = await call('GET', '/authz/role-capabilities-batch?codes='
          + encodeURIComponent(uniq.join(',')) + '&org_id=' + encodeURIComponent(orgId.value))
        Object.assign(capMap, d.items || {})
      } catch (e) { /* empty caps fallback */ }
    }
    keyDetail.value = active.map((b) => ({ ...b, caps: capMap[b.bundle_code] || [] }))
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
    try {
      const d = await API.get('/authz/repos?org_id=' + encodeURIComponent(org))
      keyOrgRepos.value = { ...keyOrgRepos.value, [org]: (d.items || []).map((x) => x.repo_name || x.name || x.full_name || '').filter(Boolean) }
    } catch (e) {
      keyOrgRepos.value = { ...keyOrgRepos.value, [org]: [] }
    }
  }
  function addKeyRow() {
    const row = keyNewRow(orgId.value, 'org')
    keyRows.value = [...keyRows.value, row]
    loadKeyOrgRepos(row.org_id)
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
    const pairs = [...new Set(active.map((b) => {
      const scope = String(b.scope_ref || '')
      const left = scope.indexOf('/repo:') >= 0 ? scope.split('/repo:')[0] : scope
      return (left.startsWith('org:') ? left.slice(4) : orgId.value) + '|' + b.bundle_code
    }))]
    const capMap = {}
    const byOrg = {}
    for (const pair of pairs) {
      const [org, code] = pair.split('|')
      if (!byOrg[org]) byOrg[org] = new Set()
      byOrg[org].add(code)
    }
    for (const [org, codes] of Object.entries(byOrg)) {
      try {
        const d = await call('GET', '/authz/role-capabilities-batch?codes='
          + encodeURIComponent([...codes].join(',')) + '&org_id=' + encodeURIComponent(org))
        for (const [code, items] of Object.entries(d.items || {})) capMap[org + '|' + code] = items
      } catch (e) { /* empty capabilities fallback */ }
    }
    const rows = []
    for (const b of active) {
      const scope = String(b.scope_ref || '')
      const repo = scope.indexOf('/repo:') >= 0 ? scope.split('/repo:')[1] : ''
      const left = scope.indexOf('/repo:') >= 0 ? scope.split('/repo:')[0] : scope
      const org = left.startsWith('org:') ? left.slice(4) : orgId.value
      const capabilities = (capMap[org + '|' + b.bundle_code] || []).map((x) => x.code)
      rows.push({ ...keyNewRow(org, repo ? 'repo' : 'org'), repo, capabilities, bundle_code: b.bundle_code })
    }
    keyRows.value = rows.length ? rows : [keyNewRow(orgId.value, 'org')]
    for (const row of keyRows.value) loadKeyOrgRepos(row.org_id)
  }
  function editKey(id) {
    keyEditorOpen.value = true
    keyId.value = String(id)
    setTab('personal')
    loadKeySelection()
  }
  return {
    keyId, keyEditorOpen, keyRows, keyOrgRepos, keyDetailId, keyDetail, keyScopes,
    fetchKeyBindings, toggleKey, loadKeyScopes, keyNewRow, keyRowScope, keyRowLabel,
    keyCapsFor, loadKeyOrgRepos, addKeyRow, selectAllKeyRow, saveKeyRow, removeKeyRow,
    loadKeySelection, editKey,
  }
}
