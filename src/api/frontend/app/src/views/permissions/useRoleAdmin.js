import { ref, computed, watch } from 'vue'
import { PERMISSION_CATALOGS, capabilityDomainOf } from './permissionCatalog.js'

/** 角色/成员授权与有效判定验证（组织权限页职责拆分）。 */
function showConfirmAboveOverlay(message, onConfirm) {
  globalThis.app.showConfirm(message, onConfirm)
  const overlay = document.getElementById('grapeConfirmOverlay')
  if (overlay) overlay.style.zIndex = '2200'
}

export function useRoleAdmin({
  API, G, orgId, caps, roles, bindings, members, repos,
  loadOrg, scopeOf, memberAdditionalGrants, reasonText, t, call, error,
}) {
  const roleCode = ref('')
  const roleDomain = ref('repo')
  const picked = ref([])
  const roleDetail = ref(null)
  const grantRoleCode = ref('')
  const previewResult = ref(null)
  const previewRoleResult = ref(null)
  const grantMember = ref('')
  const grantKind = ref('repo')
  const grantRepo = ref('')
  const orgVerifyMember = ref('')
  const orgVerifyCap = ref('')
  const orgVerifyKind = ref('org')
  const orgVerifyRepo = ref('')
  const orgVerifyResult = ref('')
  const verifyKey = ref('')
  const verifyCap = ref('')
  const verifyKind = ref('org')
  const verifyRepo = ref('')
  const verifyResult = ref('')

  const roleCapCodes = new Set(PERMISSION_CATALOGS.flatMap((c) => [...c.read, ...c.write]).filter((code) => capabilityDomainOf(code) === 'repo'))
  const roleCaps = computed(() => caps.value.filter((c) => roleCapCodes.has(c.code)))
  // Grants from this page are repository roles only. Organization roles change through
  // the member list (primary role) and ownership transfer; custom roles are repo-domain.
  const grantRoles = computed(() => roles.value.filter((r) => r.role_domain === 'repo'))
  function onGrantKindChange() {
    grantKind.value = 'repo'
    if (!grantRoles.value.some((r) => r.code === grantRoleCode.value)) grantRoleCode.value = ''
  }
  const orgVerifyCaps = computed(() => caps.value.filter((c) => c.domain === orgVerifyKind.value))
  const keyVerifyCaps = computed(() => caps.value.filter((c) => c.domain === verifyKind.value))
  function pickCap(list, current) {
    return list.some((c) => c.code === current) ? current : (list[0] ? list[0].code : '')
  }
  function onOrgVerifyKindChange() { orgVerifyCap.value = pickCap(orgVerifyCaps.value, orgVerifyCap.value) }
  function onVerifyKindChange() { verifyCap.value = pickCap(keyVerifyCaps.value, verifyCap.value) }

  function selectAllRoleCaps() {
    picked.value = roleCaps.value.map((c) => c.code)
  }
  async function previewRole() {
    if (!roleCode.value) return
    previewRoleResult.value = await call('POST', '/authz/simulate-role', {
      role_code: roleCode.value, org_id: orgId.value, capabilities: picked.value,
    })
  }
  async function saveRole() {
    const url = '/authz/roles/' + encodeURIComponent(roleCode.value)
    const capabilities = picked.value.filter((code) => roleCapCodes.has(code))
    await call('PUT', url, { code: roleCode.value, org_id: orgId.value, selector: null, capabilities: capabilities })
    G.app.showToast(t('role_saved', { code: roleCode.value }))
    picked.value = []
    previewRoleResult.value = null
    await loadOrg()
  }
  function removeRole(code) {
    showConfirmAboveOverlay(t('confirm_delete_role', { code: code }), async function () {
      let failed = ''
      try {
        await call('DEL', '/authz/roles/' + encodeURIComponent(code) + '?org_id=' + encodeURIComponent(orgId.value))
      } catch (e) {
        failed = e && (e.error_code || e.message) || t('delete_failed')
      }
      await loadOrg()
      if (failed) error.value = failed
    })
  }
  async function showRole(code) {
    roleDetail.value = await call('GET', '/authz/roles/' + encodeURIComponent(code) + '/capabilities?org_id=' + encodeURIComponent(orgId.value))
  }
  function editRole(r) {
    roleCode.value = r.code
    roleDomain.value = 'repo'
    previewRoleResult.value = null
    call('GET', '/authz/roles/' + encodeURIComponent(r.code) + '/capabilities?org_id=' + encodeURIComponent(orgId.value))
      .then((d) => { picked.value = (d.items || []).map((x) => x.code).filter((code) => roleCapCodes.has(code)) })
  }
  function copyRole(code) {
    roleCode.value = code + '-copy'
    roleDomain.value = 'repo'
    call('GET', '/authz/roles/' + encodeURIComponent(code) + '/capabilities?org_id=' + encodeURIComponent(orgId.value))
      .then((d) => { picked.value = (d.items || []).map((x) => x.code).filter((code) => roleCapCodes.has(code)) })
  }
  async function previewGrant() {
    if (!grantMember.value || !grantRoleCode.value) return
    const scope = scopeOf(grantKind.value, grantRepo.value)
    if (!scope) return
    previewResult.value = await call('POST', '/authz/simulate', {
      subject: `grape:${grantMember.value}`,
      scope,
      add_bundles: [grantRoleCode.value],
    })
  }
  async function grantSelected() {
    if (!grantMember.value || !grantRoleCode.value) return
    const allRepos = grantKind.value === 'repo' && grantRepo.value === '__all__'
    let scopes = []
    if (allRepos) {
      scopes = [...new Set((repos.value || []).map((r) => String(r || '').trim()).filter(Boolean))]
        .map((repo) => scopeOf('repo', repo)).filter(Boolean)
    } else {
      const scope = scopeOf(grantKind.value, grantRepo.value)
      if (scope) scopes = [scope]
    }
    if (!scopes.length) return
    let ok = 0
    const failed = []
    for (const scope of scopes) {
      try {
        await call('POST', '/authz/bindings', {
          op: 'grant', subject: `grape:${grantMember.value}`, bundle: grantRoleCode.value,
          scope, org_id: orgId.value,
        })
        ok += 1
      } catch (e) {
        failed.push((e && (e.error_code || e.message)) || scope)
      }
    }
    if (ok) {
      G.app.showToast(allRepos
        ? t('grant_success_repo', { code: grantRoleCode.value, n: ok })
        : t('grant_success_scope', { code: grantRoleCode.value, scope: scopes[0] }))
    }
    if (failed.length) G.app.showToast(t('grant_partial', { failed: failed.join(', ') }))
    previewResult.value = null
    await loadOrg()
  }
  async function changeMemberRole(m) {
    const next = m.role === 'admin' ? 'member' : 'admin'
    const label = next === 'admin' ? t('admin_role') : t('member_role')
    showConfirmAboveOverlay(t('confirm_set_role', { name: m.username || m.user_id, label: label }), async function () {
      await call('PATCH', '/orgs/' + encodeURIComponent(orgId.value) + '/members/' + encodeURIComponent(m.user_id), { role: next })
      G.app.showToast(t('role_updated', { label: label }))
      await loadOrg()
    })
  }
  async function removeMemberGrants(uid) {
    const member = members.value.find((x) => String(x.user_id) === String(uid))
    if (!member) return
    const rows = memberAdditionalGrants(member, bindings.value)
      .filter((b) => b.bundle_code !== 'personal-owner')
    for (const b of rows) {
      await call('POST', '/authz/bindings', {
        op: 'revoke', subject: `grape:${uid}`, bundle: b.bundle_code,
        scope: b.scope_ref || `org:${orgId.value}`, org_id: orgId.value,
      })
    }
    await loadOrg()
  }
  async function effectiveCall(url) {
    let last = null
    for (let attempt = 0; attempt < 2; attempt += 1) {
      try {
        return await API.get(url)
      } catch (e) {
        last = e
        const status = Number((e && (e.status || e.code)) || 0)
        const text = String((e && e.message) || '')
        const retryable = status === 502 || status === 503 || /\(502\)|\(503\)/.test(text)
        if (!retryable || attempt === 1) break
        // rationale: 502/503 瞬断重试前等待 300ms，避免连续打满网关。
        await new Promise((resolve) => setTimeout(resolve, 300))
      }
    }
    const detail = last && last.detail
    const msg = detail && typeof detail === 'object'
      ? String(detail.message || detail.error_code || '') || t('request_failed')
      : String((last && (last.error_code || last.message)) || detail || t('request_failed'))
    error.value = msg
    if (G.app && typeof G.app.showToast === 'function') G.app.showToast(msg)
    throw last
  }
  async function verifyOrg() {
    if (!orgVerifyMember.value || !orgVerifyCap.value) return
    const member = orgVerifyMember.value
    const cap = orgVerifyCap.value
    const scope = scopeOf(orgVerifyKind.value, orgVerifyRepo.value)
    if (!scope) return
    const r = await effectiveCall('/authz/effective?subject=' + encodeURIComponent('grape:' + member)
      + '&capability=' + encodeURIComponent(cap) + '&scope=' + encodeURIComponent(scope))
    if (member !== orgVerifyMember.value || cap !== orgVerifyCap.value) return
    orgVerifyResult.value = cap + ': ' + (r.allow ? t('allow') : t('deny')) + ' · ' + reasonText(r)
      + (r.matched ? ' · ' + t('matched', { matched: r.matched }) : '')
  }
  async function revoke(uid, code, scope) {
    await call('POST', '/authz/bindings', {
      op: 'revoke', subject: `grape:${uid}`, bundle: code,
      scope: scope || `org:${orgId.value}`, org_id: orgId.value,
    })
    await loadOrg()
  }
  async function verify() {
    const scope = scopeOf(verifyKind.value, verifyRepo.value)
    const key = verifyKey.value
    const cap = verifyCap.value
    const r = await effectiveCall('/authz/effective?subject=' + encodeURIComponent('key:' + key)
      + '&capability=' + encodeURIComponent(cap) + '&scope=' + encodeURIComponent(scope)
      + '&credential_kind=key')
    if (key !== verifyKey.value || cap !== verifyCap.value) return
    verifyResult.value = cap + ': ' + (r.allow ? t('allow') : t('deny')) + ' · ' + reasonText(r)
  }
  watch([orgVerifyMember, orgVerifyCap, orgVerifyKind, orgVerifyRepo], () => {
    orgVerifyResult.value = ''
  })
  watch([verifyKey, verifyCap, verifyKind, verifyRepo], () => {
    verifyResult.value = ''
  })
  return {
    roleCode, roleDomain, picked, roleDetail, grantRoleCode, previewResult, previewRoleResult,
    grantMember, grantKind, grantRepo, orgVerifyMember, orgVerifyCap, orgVerifyKind,
    orgVerifyRepo, orgVerifyResult, verifyKey, verifyCap, verifyKind, verifyRepo, verifyResult,
    roleCaps, grantRoles, orgVerifyCaps, keyVerifyCaps,
    onGrantKindChange, pickCap, onOrgVerifyKindChange, onVerifyKindChange,
    selectAllRoleCaps, previewRole, saveRole, removeRole, showRole, editRole, copyRole,
    previewGrant, grantSelected, changeMemberRole, removeMemberGrants, effectiveCall,
    verifyOrg, revoke, verify,
  }
}
