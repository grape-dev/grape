<template>
  <div class="perm-v2 org-v2">
    <svg style="position:absolute;width:0;height:0;overflow:hidden" aria-hidden="true"><symbol id="op-search" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-4-4"/></symbol><symbol id="op-check" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m5 12 4.5 4.5L19 6.5"/></symbol><symbol id="op-x" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M6 6l12 12M18 6 6 18"/></symbol><symbol id="op-plus" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></symbol><symbol id="op-repo" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M3.5 6.5a2 2 0 0 1 2-2h4l2 2h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2z"/></symbol></svg>
    <AGBreadcrumb :items="spacePermissionCrumbs" />

    <div class="settings-shell perm-shell">
      <div v-if="!accessChecked" class="empty-state"><b>{{ t('loading') }}</b></div>
      <div v-else-if="error" class="empty-state">{{ error }}</div>
      <div v-else-if="!canRead" class="empty-state">{{ t('org_no_access_hint') }}</div>
      <template v-else>
        <div v-if="isPersonal" class="empty-state personal-org-empty">
          <b>{{ t('personal_space_org_title') }}</b>
          <span>{{ t('personal_space_org_hint') }}</span>
          <div v-if="personalOwner && personalOwner.needs_restore" class="perm-restore">
            <p>{{ t('personal_owner_missing_hint') }}</p>
            <button class="btn btn-primary btn-xs" type="button" :disabled="restoringOwner" @click="restorePersonalOwner">{{ t('restore_personal_owner') }}</button>
          </div>
        </div>

        <template v-if="!isPersonal">
          <div class="perm-panel-head">
            <div>
              <h2>{{ t('member_management') }}</h2>
              <p>{{ memberSummaryText }}</p>
            </div>
          </div>
          <div class="perm-subtabs" role="tablist">
            <button class="perm-subtab" :class="{ 'is-active': orgSub === 'members' }" type="button" @click="setOrgSub('members')">{{ t('member_management') }}</button>
            <button v-if="canRole && !isPersonal" class="perm-subtab" :class="{ 'is-active': orgSub === 'roles' }" type="button" @click="setOrgSub('roles')">{{ t('roles_permissions') }}</button>
          </div>

          <div v-if="orgSub === 'members'" class="perm-member-box">
            <div class="card-toolbar">
              <div class="search-box">
                <svg aria-hidden="true"><use href="#op-search"></use></svg>
                <input v-model.trim="memberSearch" class="input" type="search" :placeholder="t('ux_member_search')" autocomplete="off">
              </div>
              <span class="toolbar-spacer"></span>
              <label for="opRoleFilter" class="toolbar-caption">{{ t('ux_org_role') }}</label>
              <select id="opRoleFilter" v-model="memberRoleFilter" class="select compact">
                <option value="all">{{ t('ux_filter_all') }}</option>
                <option value="owner">{{ roleTagLabel('owner') }}</option>
                <option value="admin">{{ roleTagLabel('admin') }}</option>
                <option value="member">{{ roleTagLabel('member') }}</option>
              </select>
            </div>
            <div class="table-scroll">
              <table class="table members-table">
                <thead><tr><th>{{ t('col_member') }}</th><th>{{ t('col_org_role') }}</th><th>{{ t('col_repo_role') }}</th><th>{{ t('col_actions') }}</th></tr></thead>
                <tbody>
                  <tr v-for="m in filteredMembers" :key="m.user_id" class="member-row" tabindex="0" @click="openMember(m)" @keydown.enter.prevent="openMember(m)">
                    <td>
                      <div class="member-cell">
                        <span class="member-avatar" :style="{ background: memberColor(m) }">{{ memberInitial(m) }}</span>
                        <div><div class="member-name-line"><b class="member-name">{{ m.username || m.user_id }}</b></div><span class="member-handle">@{{ m.username || m.user_id }}</span></div>
                      </div>
                    </td>
                    <td><span class="role-tag" :class="m.role">{{ roleTagLabel(m.role) }}</span></td>
                    <td>{{ memberRepoSummary(m) }}</td>
                    <td><button class="text-btn row-action" type="button" @click.stop="openMember(m)">{{ t('manage') }}</button></td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div v-if="!filteredMembers.length" class="empty-state"><b>{{ t('member_no_match') }}</b><span>{{ t('member_no_match_hint') }}</span></div>
            <div class="table-foot"><span>{{ memberFootText }}</span><span>{{ t('ux_member_manage_hint') }}</span></div>
          </div>

          <div v-if="orgSub === 'roles' && canRole && !isPersonal" class="key-editor-role">
            <div class="api-key-card">
              <div class="perm-panel-head role-list-head">
                <div><h2>{{ t('role_list') }}</h2></div>
                <button class="btn btn-primary btn-xs" type="button" @click="openRoleCreate"><svg aria-hidden="true"><use href="#op-plus"></use></svg>{{ t('add_role') }}</button>
              </div>
              <table class="table"><tbody>
                <tr v-for="r in roles" :key="r.code">
                  <td><b>{{ roleLabel(r) }}</b><div class="catalog-desc">{{ r.is_system ? t('role_system') : t('role_custom') }} · {{ roleDomainLabel(r.role_domain) }}</div></td>
                  <td><button class="text-btn" type="button" @click="openRoleDetail(r)">{{ t('detail') }}</button><button v-if="!r.is_system && r.role_domain !== 'org'" class="text-btn" type="button" @click="openRoleEdit(r)">{{ t('edit') }}</button><button v-if="r.role_domain !== 'org'" class="text-btn" type="button" @click="openRoleCopy(r)">{{ t('copy') }}</button><button v-if="!r.is_system" class="text-btn danger" type="button" @click="removeRole(r.code)">{{ t('delete') }}</button></td>
                </tr>
              </tbody></table>
            </div>
          </div>
        </template>
      </template>
    </div>

    <Teleport to="body">
      <div v-if="roleDetailOpen" class="overlay perm-v2" @click.self="closeRoleDetail">
        <div class="overlay-mask" @click="closeRoleDetail"></div>
        <aside class="drawer role-detail-drawer" role="dialog" aria-modal="true" aria-labelledby="opRoleDetailTitle">
          <div class="drawer-head">
            <div>
              <h2 id="opRoleDetailTitle" class="drawer-title">{{ roleDetailRole ? roleLabel(roleDetailRole) : roleDetailCode }}</h2>
              <div class="drawer-subtitle">{{ roleDetailRole ? (roleDetailRole.is_system ? t('role_system') : t('role_custom')) + ' · ' + roleDomainLabel(roleDetailRole.role_domain) : '' }}</div>
            </div>
            <button class="icon-btn" type="button" :aria-label="t('close')" @click="closeRoleDetail"><svg aria-hidden="true"><use href="#op-x"></use></svg></button>
          </div>
          <div class="drawer-body">
            <div class="field">
              <label class="field-label">{{ t('role_code') }}</label>
              <input class="input text-input" :value="roleDetailCode" readonly>
            </div>
            <div class="catalog-head"><h3>{{ t('permission_directory') }}</h3></div>
            <div v-if="!roleDetail" class="empty-state"><b>{{ t('loading') }}</b></div>
            <div v-else class="catalog-list">
              <div v-for="row in roleDetailRows" :key="row.catalog.id" class="catalog-row" :class="{ 'is-inactive': row.state === 'none' }">
                <div class="catalog-info">
                  <div class="catalog-name-line"><span class="catalog-name">{{ row.label }}</span><span v-if="row.state === 'custom'" class="catalog-custom">{{ t('catalog_custom', { n: row.selected }) }}</span></div>
                  <div v-if="row.desc" class="catalog-desc">{{ row.desc }}</div>
                </div>
                <div class="catalog-controls">
                  <div class="segmented tiny" role="group" :aria-label="row.label">
                    <span v-for="opt in row.options" :key="opt.level" class="seg-btn" :class="{ 'is-active': row.state === opt.level, 'is-static-disabled': !opt.allowed }" :aria-pressed="row.state === opt.level">{{ opt.label }}</span>
                  </div>
                  <button class="catalog-detail-btn" type="button" :aria-expanded="!!roleDetailExpanded[row.catalog.id]" @click="roleDetailExpanded[row.catalog.id] = !roleDetailExpanded[row.catalog.id]">{{ roleDetailExpanded[row.catalog.id] ? t('ux_collapse') : t('ux_details') }}</button>
                </div>
                <div v-if="roleDetailExpanded[row.catalog.id]" class="catalog-detail role-detail-caps">
                  <span v-for="cap in row.caps" :key="cap.code" class="role-detail-cap">{{ capName(cap) }} <code>{{ cap.code }}</code></span>
                </div>
              </div>
            </div>
          </div>
        </aside>
      </div>
    </Teleport>

        <Teleport to="body">
      <div v-if="roleEditorOpen" class="overlay perm-v2" @click.self="closeRoleEditor">
        <div class="overlay-mask" @click="closeRoleEditor"></div>
        <aside class="drawer" role="dialog" aria-modal="true" aria-labelledby="opRoleDrawerTitle">
          <div class="drawer-head">
            <div><h2 id="opRoleDrawerTitle" class="drawer-title">{{ roleEditorEditing ? t('edit_role') : t('add_role') }}</h2></div>
            <button class="icon-btn" type="button" :aria-label="t('close')" @click="closeRoleEditor"><svg aria-hidden="true"><use href="#op-x"></use></svg></button>
          </div>
          <div class="drawer-body">
            <div class="field"><label class="field-label">{{ t('role_code') }}</label><input v-model.trim="roleCode" class="input text-input" :placeholder="t('role_code_placeholder')"></div>
            <div class="catalog-head">
              <h3>{{ t('permission_directory') }}</h3>
              <button class="text-btn" type="button" @click="picked = []">{{ t('clear_selection') }}</button>
            </div>
            <div class="catalog-list">
              <div v-for="item in moduleCatalogRows" :key="item.catalog.id" class="catalog-row" :class="{ 'is-inactive': item.state === 'none' }">
                <div class="catalog-info">
                  <div class="catalog-name-line"><span class="catalog-name">{{ item.label }}</span><span v-if="item.state === 'custom'" class="catalog-custom">{{ t('catalog_custom', { n: item.selected }) }}</span></div>
                  <div v-if="item.desc" class="catalog-desc">{{ item.desc }}</div>
                </div>
                <div class="catalog-controls">
                  <div class="segmented tiny" role="group" :aria-label="item.label">
                    <button v-for="opt in item.options" :key="opt.level" class="seg-btn" :class="{ 'is-active': item.state === opt.level }" type="button" :disabled="!opt.allowed" :aria-pressed="item.state === opt.level" @click="setRoleCatalogLevel(item.catalog, opt.level)">{{ opt.label }}</button>
                  </div>
                  <button class="catalog-detail-btn" type="button" :aria-expanded="!!roleExpanded[item.catalog.id]" @click="roleExpanded[item.catalog.id] = !roleExpanded[item.catalog.id]">{{ roleExpanded[item.catalog.id] ? t('ux_collapse') : t('ux_details') }}</button>
                </div>
                <div v-if="roleExpanded[item.catalog.id]" class="catalog-detail">
                  <label v-for="cap in roleCatalogCaps(item.catalog)" :key="cap.code" class="cap-option">
                    <input type="checkbox" :value="cap.code" v-model="picked">
                    <span class="cap-check"><svg aria-hidden="true"><use href="#op-check"></use></svg></span>
                    <span>{{ capName(cap) }} <code>{{ cap.code }}</code></span>
                  </label>
                </div>
              </div>
            </div>
            <div class="perm-actions">
              <button class="btn btn-primary btn-xs" type="button" :disabled="!roleCode || !picked.length" @click="saveRoleAndClose">{{ t('save_role') }}</button>
              <button class="btn btn-secondary btn-xs" type="button" @click="selectAllRoleCaps">{{ t('select_all') }}</button>
              <span class="drawer-section-hint">{{ t('selected_count', { n: picked.length }) }}</span>
            </div>
          </div>
        </aside>
      </div>
    </Teleport>
    <Teleport to="body">
      <div v-if="activeMember" class="overlay perm-v2" @click.self="closeMemberDrawer">
        <div class="overlay-mask" @click="closeMemberDrawer"></div>
        <aside class="drawer" role="dialog" aria-modal="true" aria-labelledby="opMemberDrawerTitle">
          <div class="drawer-head">
            <div><h2 id="opMemberDrawerTitle" class="drawer-title">{{ t('member_permissions_title') }}</h2></div>
            <button class="icon-btn" type="button" :aria-label="t('close')" @click="closeMemberDrawer">
              <svg aria-hidden="true"><use href="#op-x"></use></svg>
            </button>
          </div>
          <div class="drawer-body">
            <div class="detail-hero">
              <span class="member-avatar" :style="{ background: memberColor(activeMember) }">{{ memberInitial(activeMember) }}</span>
              <div><h3 class="detail-name">{{ activeMember.username || activeMember.user_id }}</h3><div class="detail-sub">@{{ activeMember.username || activeMember.user_id }}</div></div>
              <span class="role-tag detail-status" :class="activeMember.role">{{ roleTagLabel(activeMember.role) }}</span>
            </div>
            <div class="drawer-section">
              <h3 class="drawer-section-label">{{ t('ux_org_role') }}</h3>
              <div class="org-role-row">
                <span class="role-tag" :class="activeMember.role">{{ roleTagLabel(activeMember.role) }}</span>
                <div class="org-role-actions">
                  <span v-if="activeMember.role === 'owner'" class="role-readonly">{{ t('owner_cannot_change') }}</span>
                  <button v-else-if="canChangeRole && canMember" class="btn btn-secondary btn-xs" type="button" @click="changeMemberRole(activeMember)">{{ activeMember.role === 'admin' ? t('set_as_member') : t('set_as_admin') }}</button>
                </div>
              </div>
            </div>
            <div class="drawer-section">
              <div class="detail-section-head">
                <h3 class="detail-section-title">{{ t('repo_roles') }}</h3>
                <span class="role-readonly">{{ t('role_grant_count', { n: activeMemberRepoRoles.length }) }}</span>
              </div>
              <div v-if="activeMemberRepoRoles.length" class="repo-role-list">
                <div v-for="row in activeMemberRepoRoles" :key="row.binding.scope_ref + row.binding.bundle_code" class="repo-role-item">
                  <span class="repo-role-mark"><svg aria-hidden="true"><use href="#op-repo"></use></svg></span>
                  <div class="repo-role-main">
                    <span class="repo-role-repo">{{ row.repo }}</span>
                    <span class="repo-role-meta"><span>{{ row.label }}</span><span>·</span><span :class="row.manual ? 'source-manual' : 'source-vcs'">{{ row.source }}</span></span>
                  </div>
                  <button v-if="canMember" class="repo-role-remove" type="button" @click="removeMemberRepoRole(row)">{{ t('remove') }}</button>
                </div>
              </div>
              <div v-else class="empty-inline">{{ t('no_repo_roles') }}</div>
              <div v-if="canMember">
                <div v-if="memberAddOpen" class="add-role-form">
                  <select v-model="grantRepo" class="select">
                    <option value="__all__">{{ t('all_repos') }}</option>
                    <option v-for="repo in repos" :key="repo" :value="repo">{{ repo }}</option>
                  </select>
                  <select v-model="grantRoleCode" class="select">
                    <option value="">{{ t('select_role') }}</option>
                    <option v-for="r in grantRoles" :key="r.code" :value="r.code">{{ roleLabel(r) }}</option>
                  </select>
                  <div class="form-actions">
                    <button class="btn btn-secondary btn-xs" type="button" @click="memberAddOpen = false">{{ t('cancel') }}</button>
                    <button class="btn btn-primary btn-xs" type="button" :disabled="!grantRoleCode" @click="submitMemberGrant">{{ t('grant') }}</button>
                  </div>
                </div>
                <button v-else class="btn btn-secondary btn-xs add-role-toggle" type="button" @click="openMemberAdd"><svg aria-hidden="true"><use href="#op-plus"></use></svg>{{ t('add_repo_role') }}</button>
              </div>
            </div>
            <div v-if="activeMemberManualCount && canMember" class="drawer-section">
              <button class="link-danger-quiet" type="button" @click="clearMemberManualGrants">{{ t('clear_additional_roles') }}</button>
            </div>
          </div>
        </aside>
      </div>
    </Teleport>
  </div>
</template>


<script setup>
import { ref, reactive, computed, onMounted, watch, nextTick } from 'vue'
import { PERMISSION_CATALOGS, capabilityDomainOf, catalogLabel, catalogState, catalogSelectedCount, catalogLevelAllowed, catalogLevelLabel, catalogsForDomain, applyCatalogLevel } from './permissions/permissionCatalog.js'
import {
  createPermissionLabels,
  scopeRepo as _scopeRepo,
  memberAdditionalGrants as _memberAdditionalGrants,
  createPermissionHelpers,
  useAccessGate,
} from './permissions/helpers.js'
import AGBreadcrumb from '@/components/ui/AGBreadcrumb.vue'
import { useKeyAdmin } from './permissions/useKeyAdmin.js'
import { useRoleAdmin } from './permissions/useRoleAdmin.js'

const props = defineProps({ initialTab: { type: String, default: 'org' } })
const G = globalThis
const API = G.API
function t(key, params) {
  const full = 'permissions.' + key
  const v = G.I18N.t(full, params)
  if (v && v !== full) return v
  const accountKey = 'app.account.' + key
  const a = G.I18N.t(accountKey, params)
  return a && a !== accountKey ? a : key
}
function isEn() { return G.I18N.getLang && G.I18N.getLang() === 'en' }
const { categoryLabel, capName, roleLabel, reasonText, roleDomainLabel } = createPermissionLabels(isEn, t)

const tab = ref(props.initialTab === 'personal' ? 'personal' : 'org')
const ORG_SUBS = ['roles', 'members']
function orgSubFromUrl() {
  try {
    const pm = String(location.pathname || '').match(/\/permissions\/org\/(roles|members)\/?$/)
    if (pm) return pm[1]
    const hm = String(location.hash || '').match(/^#permissions\/org\/(roles|members)(?:\/.*)?$/)
    if (hm) return hm[1]
  } catch (e) { /* ignore */ }
  return ''
}
const orgSub = ref(orgSubFromUrl() || 'members')
const orgs = ref([])
const orgId = ref(localStorage.getItem('current_org_id') || '')
const members = ref([])
const roles = ref([])
const caps = ref([])
const bindings = ref([])
const tokens = ref([])
const repos = ref([])
const repoScopeMap = ref({})
const error = ref('')
const accessChecked = ref(false)
// 首帧一律不可见：effective 返回 allow=true 前，页面不渲染可操作态（fail-closed）。
const { accessStates, canRole, canMember, canRead, loadAccess } = useAccessGate(API, orgId)
const currentOrg = computed(() => orgs.value.find((o) => o.id === orgId.value) || {})
const canChangeRole = computed(() => currentOrg.value.role === 'owner')
const isPersonal = computed(() => !!currentOrg.value.is_personal)
function ct(key, params) { return G.I18N.t(key, params) }
function goWorkspace() { if (G.app && G.app._accountGoBack) G.app._accountGoBack() }
function goSpaceDetail() {
  if (!orgId.value) return
  try { localStorage.setItem('current_org_id', String(orgId.value)) } catch (e) {}
  if (G.app && G.app.nav) G.app.nav('organizations', String(orgId.value))
}
const spacePermissionCrumbs = computed(function () {
  return [
    { label: ct('repos.tab.workspace'), onClick: goWorkspace },
    { label: ct('organizations.workbench.title'), onClick: goSpaceDetail },
    { label: t('title') },
  ]
})
const orgDesc = computed(() => (currentOrg.value.name || currentOrg.value.slug || orgId.value) + (isPersonal.value ? t('personal_space_suffix') : ''))
function orgNameOf(orgId) {
  const org = orgs.value.find((o) => String(o.id) === String(orgId))
  return (org && (org.name || org.slug)) || String(orgId || '')
}
function scopeLabel(scope) {
  const s = String(scope || '')
  if (s.indexOf('/repo:') >= 0) {
    const left = s.split('/repo:')[0]
    const repo = s.split('/repo:')[1]
    const orgId = left.startsWith('org:') ? left.slice(4) : ''
    return t('scope_repo_label', { repo: repo, org: orgNameOf(orgId) })
  }
  if (s.startsWith('org:')) return t('scope_org_label', { org: orgNameOf(s.slice(4)) })
  if (s === 'platform') return t('scope_platform')
  return s || t('unknown_scope')
}
const preselectKey = ref('')
const preselectMember = ref('')
const personalOwner = ref(null)
const restoringOwner = ref(false)
const scopeRepo = _scopeRepo
const { grouped, scopeOf: _fallbackScopeOf, roleName, memberOrgExtras, memberOrgConflicts, memberRepoGrants } =
  createPermissionHelpers({ t, bindings, orgId, categoryLabel, isPersonal })
const scopeOf = (kind, repo) => (
  (kind === 'repo' && repo && repoScopeMap.value[repo]) || _fallbackScopeOf(kind, repo)
)
function _permUrlFor(name, sub) {
  if (location.pathname.indexOf('/app/permissions/') >= 0) {
    const suffix = name === 'org' && sub ? '/' + sub : ''
    const path = location.pathname.replace(/\/permissions\/(org|personal)(?:\/(?:roles|members))?$/, '/permissions/' + name + suffix)
    return path + location.search
  }
  const suffix = name === 'org' ? '/' + (sub || 'members') : ''
  return location.pathname + location.search + '#permissions/' + name + suffix
}
function _writePermUrl() {
  const name = tab.value
  const sub = name === 'org' ? orgSub.value : ''
  const url = _permUrlFor(name, sub)
  let state = null
  if (location.pathname.indexOf('/app/permissions/') < 0) {
    const prev = history.state
    state = { view: 'permissions', param: name, seq: sub || null, repo: prev && prev.repo ? prev.repo : null }
  }
  history.replaceState(state, '', url)
}
function setTab(name) {
  tab.value = name
  if (name === 'org') orgSub.value = orgSubFromUrl() || orgSub.value || 'members'
  _writePermUrl()
}
function setOrgSub(sub) {
  if (!ORG_SUBS.includes(sub)) return
  orgSub.value = sub
  if (tab.value !== 'org') tab.value = 'org'
  _writePermUrl()
}
function goBack() {
  // 与账号页同一返回语义：当前仓库 → 仓库首页；没有当前仓库才回大厅。
  if (G.app && typeof G.app._accountGoBack === 'function') {
    G.app._accountGoBack()
    return
  }
  if (G.app && G.app.nav) G.app.nav('repos')
  else location.href = '/'
}
function _apiErrorText(e) {
  const detail = e && e.detail
  if (detail && typeof detail === 'object') {
    return String(detail.message || detail.error_code || '') || t('request_failed')
  }
  return String((e && (e.error_code || e.message)) || detail || t('request_failed'))
}
async function call(method, url, body) {
  try {
    if (method === 'GET') return await API.get(url)
    if (method === 'POST') return await API.post(url, body)
    if (method === 'PUT') return await API.put(url, body)
    if (method === 'PATCH') return await API.patch(url, body)
    if (method === 'DEL') return await API.del(url)
  } catch (e) {
    const msg = _apiErrorText(e)
    error.value = msg
    if (G.app && typeof G.app.showToast === 'function') G.app.showToast(msg)
    throw e
  }
}
async function initPersonalKeys(prefetched) {
  const [c, tk] = prefetched || await Promise.all([
    call('GET', '/authz/capabilities'),
    call('GET', '/authz/api-tokens'),
  ])
  caps.value = c.items || []
  tokens.value = tk.items || []
  await loadKeyScopes(tokens.value)
  let pickedKey = ''
  if (preselectKey.value && tokens.value.some((k) => String(k.id) === String(preselectKey.value))) {
    pickedKey = String(preselectKey.value)
    keyId.value = pickedKey
    setTab('personal')
  }
  if (!keyId.value && tokens.value.length) keyId.value = String(tokens.value[0].id)
  if (!verifyKey.value && tokens.value.length) verifyKey.value = String(tokens.value[0].id)
  if (!keyVerifyCaps.value.some((x) => x.code === verifyCap.value)) verifyCap.value = keyVerifyCaps.value[0]?.code || ''
  if (pickedKey && canRead.value) await loadKeySelection()
  preselectKey.value = ''
  try {
    localStorage.removeItem('permission_preselect_key')
    localStorage.removeItem('permission_preselect_member')
  } catch (e) { /* ignore */ }
}
async function loadOrg() {
  error.value = ''
  if (!orgId.value) return
  const q = '?org_id=' + encodeURIComponent(orgId.value)
  const [m, c, rp, tk] = await Promise.all([
    call('GET', '/authz/members' + q),
    call('GET', '/authz/capabilities'),
    call('GET', '/authz/repos' + q),
    call('GET', '/authz/api-tokens'),
  ])
  members.value = m.items || []
  const rpItems = rp.items || []
  repos.value = rpItems.map((x) => x.repo_name || x.name || x.full_name || '').filter(Boolean)
  if (!grantRepo.value && repos.value.length) grantRepo.value = '__all__'
  repoScopeMap.value = Object.fromEntries(
    rpItems.filter((x) => (x.name || x.repo_name) && x.scope)
      .map((x) => [x.name || x.repo_name, x.scope]),
  )
  await initPersonalKeys([c, tk])
  if (!orgVerifyCaps.value.some((x) => x.code === orgVerifyCap.value)) orgVerifyCap.value = orgVerifyCaps.value[0]?.code || ''
  if (preselectMember.value && members.value.some((m) => String(m.user_id) === String(preselectMember.value))) {
    grantMember.value = String(preselectMember.value)
    setTab('org')
  }
  preselectMember.value = ''
  if (canRole.value) roles.value = (await call('GET', '/authz/roles' + q)).items || []
  if (canRole.value || canMember.value) {
    bindings.value = (await call('GET', '/authz/bindings?scope_prefix=' + encodeURIComponent('org:' + orgId.value))).items || []
  }
}
const {
  keyId, keyEditorOpen, keyRows, keyOrgRepos, keyDetailId, keyDetail, keyDetailScope, keyDetailLoading,
  keyScopes, keyEditorHighlight, keyEditSeq,
  fetchKeyBindings, toggleKey, showKeyScope, loadKeyScopes, keyNewRow, keyRowScope, keyRowLabel,
  keyCapsFor, addKeyRow, selectAllKeyRow, saveKeyRow, removeKeyRow,
  loadKeySelection, editKey, isKeyCapDisabled, keyCapHint,
  changeKeyRowOrg, changeKeyRowKind, changeKeyRowRepo,
} = useKeyAdmin({ API, orgId, tokens, caps, call, t, G, orgNameOf, scopeLabel, setTab })
const keyEditorEl = ref(null)
const editingKeyName = computed(() => {
  const k = tokens.value.find((x) => String(x.id) === String(keyId.value))
  if (k) return k.name || t('unnamed')
  return keyId.value ? t('unnamed') : ''
})
function prefersReducedMotion() {
  return typeof window !== 'undefined'
    && typeof window.matchMedia === 'function'
    && window.matchMedia('(prefers-reduced-motion: reduce)').matches
}
watch(keyEditSeq, async () => {
  await nextTick()
  const el = keyEditorEl.value
  if (!el) return
  if (typeof el.scrollIntoView === 'function') {
    el.scrollIntoView({ behavior: prefersReducedMotion() ? 'auto' : 'smooth', block: 'start' })
  }
  if (typeof el.focus === 'function') el.focus({ preventScroll: true })
})
const keyDetailShown = computed(() => {
  const rows = keyDetail.value || []
  const scope = keyDetailScope.value
  return scope ? rows.filter((g) => String(g.scope_ref || '') === scope) : rows
})
const {
  roleCode, roleDomain, picked, roleDetail, grantRoleCode, previewResult, previewRoleResult,
  grantMember, grantKind, grantRepo, orgVerifyMember, orgVerifyCap, orgVerifyKind,
  orgVerifyRepo, orgVerifyResult, verifyKey, verifyCap, verifyKind, verifyRepo, verifyResult,
  roleCaps, grantRoles, orgVerifyCaps, keyVerifyCaps, onGrantKindChange, onOrgVerifyKindChange,
  onVerifyKindChange, selectAllRoleCaps, previewRole, saveRole, removeRole, showRole, editRole,
  copyRole, previewGrant, grantSelected, changeMemberRole, removeMemberGrants, verifyOrg, revoke, verify,
} = useRoleAdmin({
  API, G, orgId, caps, roles, bindings, members, repos, loadOrg, scopeOf, isPersonal,
  memberAdditionalGrants: (m, b) => _memberAdditionalGrants(m, b, isPersonal.value),
  reasonText, t, call, error,
})
const roleExpanded = reactive({})
const roleEditorOpen = ref(false)
const roleEditorEditing = ref(false)
const roleDetailOpen = ref(false)
const roleDetailCode = ref('')
const roleDetailRole = computed(function () {
  return roles.value.find(function (r) { return r.code === roleDetailCode.value }) || null
})
const roleDetailExpanded = reactive({})
function clearRoleDetailExpanded() {
  Object.keys(roleDetailExpanded).forEach(function (k) { delete roleDetailExpanded[k] })
}
async function openRoleDetail(r) {
  roleDetailCode.value = r.code
  roleDetail.value = null
  clearRoleDetailExpanded()
  roleDetailOpen.value = true
  await showRole(r.code)
}
function closeRoleDetail() {
  roleDetailOpen.value = false
  roleDetailCode.value = ''
  clearRoleDetailExpanded()
}
const roleDetailRows = computed(function () {
  const items = roleDetail.value ? (roleDetail.value.items || []) : []
  const codes = items.map(function (c) { return c.code })
  const english = isEn()
  const list = roleDetailRole.value && roleDetailRole.value.role_domain === 'repo' ? roleCatalogs.value : PERMISSION_CATALOGS
  return list.map(function (catalog) {
    const accepted = new Set(catalog.read.concat(catalog.write))
    return {
      catalog: catalog,
      label: catalogLabel(catalog, english),
      desc: catalog.desc ? catalog.desc[english ? 1 : 0] : '',
      state: catalogState(codes, catalog),
      selected: catalogSelectedCount(codes, catalog),
      options: ['rw', 'ro', 'none'].map(function (level) {
        return { level: level, label: catalogLevelLabel(level, english), allowed: catalogLevelAllowed(catalog, level) }
      }),
      caps: items.filter(function (c) { return c && accepted.has(c.code) }),
    }
  })
})
function clearRoleDetails() {
  Object.keys(roleExpanded).forEach(function (k) { delete roleExpanded[k] })
}
function openRoleCreate() {
  roleCode.value = ''
  roleDomain.value = 'repo'
  picked.value = roleCaps.value.map(function (c) { return c.code })
  clearRoleDetails()
  roleDetail.value = null
  roleEditorEditing.value = false
  roleEditorOpen.value = true
}
function openRoleEdit(r) {
  clearRoleDetails()
  roleDetail.value = null
  roleEditorEditing.value = true
  editRole(r)
  roleEditorOpen.value = true
}
function openRoleCopy(r) {
  clearRoleDetails()
  roleDetail.value = null
  roleEditorEditing.value = true
  copyRole(r.code)
  roleEditorOpen.value = true
}
function closeRoleEditor() { roleEditorOpen.value = false }
async function saveRoleAndClose() {
  await saveRole()
  roleEditorOpen.value = false
}
const roleCatalogs = computed(function () {
  return catalogsForDomain('repo').map(function (catalog) {
    return Object.assign({}, catalog, {
      read: catalog.read.filter(function (code) { return capabilityDomainOf(code) === 'repo' }),
      write: catalog.write.filter(function (code) { return capabilityDomainOf(code) === 'repo' }),
    })
  })
})
const moduleCatalogRows = computed(function () {
  const english = isEn()
  return roleCatalogs.value.map(function (catalog) {
    return {
      catalog: catalog,
      label: catalogLabel(catalog, english),
      desc: catalog.desc ? catalog.desc[english ? 1 : 0] : '',
      state: catalogState(picked.value, catalog),
      selected: catalogSelectedCount(picked.value, catalog),
      options: ['rw', 'ro', 'none'].map(function (level) {
        return { level: level, label: catalogLevelLabel(level, english), allowed: catalogLevelAllowed(catalog, level) }
      }),
    }
  })
})
function roleCatalogCaps(catalog) {
  const codes = new Set(catalog.read.concat(catalog.write))
  return roleCaps.value.filter(function (cap) { return codes.has(cap.code) })
}
function setRoleCatalogLevel(catalog, level) {
  if (!catalogLevelAllowed(catalog, level)) return
  const allowed = catalog.read.concat(catalog.write).filter(function (code) {
    return roleCaps.value.some(function (cap) { return cap.code === code })
  })
  picked.value = applyCatalogLevel(picked.value, catalog, level, allowed)
}
async function loadPersonalOwnerState() {
  if (!isPersonal.value || !orgId.value) {
    personalOwner.value = null
    return
  }
  try {
    personalOwner.value = await API.get('/orgs/' + encodeURIComponent(orgId.value) + '/personal-owner')
  } catch (e) {
    personalOwner.value = null
  }
}
async function restorePersonalOwner() {
  if (restoringOwner.value) return
  restoringOwner.value = true
  error.value = ''
  try {
    await call('POST', '/orgs/' + encodeURIComponent(orgId.value) + '/personal-owner/restore', {})
    if (G.app && typeof G.app.showToast === 'function') G.app.showToast(t('personal_owner_restored'))
    await refreshAccess()
  } catch (e) { /* error already set */ } finally {
    restoringOwner.value = false
  }
}
async function refreshAccess() {
  error.value = ''
  await loadAccess()
  accessChecked.value = true
  await loadPersonalOwnerState()
  if (!canRead.value) {
    members.value = []
    roles.value = []
    bindings.value = []
    await initPersonalKeys()
    return
  }
  await loadOrg()
}
onMounted(async () => {
  try {
    preselectKey.value = localStorage.getItem('permission_preselect_key') || ''
    preselectMember.value = localStorage.getItem('permission_preselect_member') || ''
    const el = document.getElementById('pageTitle')
    if (el) el.textContent = t('title')
    if (tab.value === 'org') orgSub.value = orgSubFromUrl() || 'members'
    _writePermUrl()
    const r = await call('GET', '/orgs')
    orgs.value = r.orgs || r.items || (Array.isArray(r) ? r : [])
    const next = orgs.value.some((o) => o.id === orgId.value)
      ? orgId.value
      : ((orgs.value[0] || {}).id || '')
    if (next !== orgId.value) orgId.value = next
    else await refreshAccess()
  } catch (e) { /* error already set */ }
})
// 组织切换 = scope 改变：必须重取 effective，不能沿用上一组织的结果。
watch(orgId, () => { refreshAccess().catch(() => {}) })

const memberSearch = ref('')
const memberRoleFilter = ref('all')
const activeMemberId = ref('')
const memberAddOpen = ref(false)
const filteredMembers = computed(function () {
  const q = memberSearch.value.trim().toLowerCase()
  return members.value.filter(function (m) {
    if (memberRoleFilter.value !== 'all' && m.role !== memberRoleFilter.value) return false
    if (!q) return true
    const repos = memberRepoGrants(m).map(function (g) { return scopeRepo(g.scope_ref) || '' }).join(' ')
    return [m.username || m.user_id || '', repos].join(' ').toLowerCase().includes(q)
  })
})
const activeMember = computed(function () {
  return members.value.find(function (m) { return m.user_id === activeMemberId.value }) || null
})
function memberInitial(m) {
  return String(m.username || m.user_id || '?').slice(0, 2).toUpperCase()
}
function memberColor(m) {
  const colors = ['#8560d9', '#3d7fc7', '#4f9a68', '#ce7d3c', '#6f91cb', '#b56596', '#438d8b', '#777b84']
  const s = String(m.username || m.user_id || '')
  let sum = 0
  for (let i = 0; i < s.length; i++) sum += s.charCodeAt(i)
  return colors[sum % colors.length]
}
function roleLabelByCode(code) {
  const r = roles.value.find(function (x) { return x.code === code })
  return r ? roleLabel(r) : code
}
function roleTagLabel(role) {
  return t('org_role_tag_' + role)
}
function memberRepoSummary(m) {
  const gs = memberRepoGrants(m)
  if (!gs.length) return t('none')
  const names = []
  gs.forEach(function (g) { const n = roleLabelByCode(g.bundle_code); if (!names.includes(n)) names.push(n) })
  return t('repo_grant_count_short', { n: gs.length }) + ' · ' + names.join(' / ')
}
const memberSummaryText = computed(function () {
  const admins = members.value.filter(function (m) { return m.role === 'admin' }).length
  const granted = members.value.filter(function (m) { return memberRepoGrants(m).length }).length
  return t('member_summary_line', { members: members.value.length, admins: admins, granted: granted })
})
const memberFootText = computed(function () {
  if (filteredMembers.value.length === members.value.length) return t('member_foot_total', { n: members.value.length })
  return t('member_foot_filtered', { shown: filteredMembers.value.length, total: members.value.length })
})
function activeMemberRoleRows(m) {
  if (!m) return []
  return memberRepoGrants(m).map(function (b) {
    const source = String(b.granted_by || '')
    const manual = source !== 'vcs-role-sync'
    return {
      binding: b,
      repo: scopeRepo(b.scope_ref),
      label: roleLabelByCode(b.bundle_code),
      manual: manual,
      source: source === 'vcs-role-sync' ? t('source_vcs') : t('source_manual'),
    }
  })
}
const activeMemberRepoRoles = computed(function () { return activeMemberRoleRows(activeMember.value) })
const activeMemberManualCount = computed(function () { return activeMemberRepoRoles.value.filter(function (r) { return r.manual }).length })
function openMember(m) {
  if (!m || !m.user_id) return
  activeMemberId.value = m.user_id
  memberAddOpen.value = false
  grantKind.value = 'repo'
  grantRepo.value = '__all__'
  grantRoleCode.value = ''
  grantMember.value = m.user_id
}
function closeMemberDrawer() {
  activeMemberId.value = ''
  memberAddOpen.value = false
}
function openMemberAdd() {
  grantRepo.value = '__all__'
  grantRoleCode.value = ''
  memberAddOpen.value = true
}
async function submitMemberGrant() {
  if (!activeMember.value || !grantRoleCode.value || !grantRepo.value) return
  grantMember.value = activeMember.value.user_id
  await grantSelected()
  memberAddOpen.value = false
  grantRoleCode.value = ''
}
async function removeMemberRepoRole(row) {
  if (!activeMember.value) return
  await revoke(activeMember.value.user_id, row.binding.bundle_code, row.binding.scope_ref)
}
async function clearMemberManualGrants() {
  if (!activeMember.value) return
  const rows = activeMemberRepoRoles.value.filter(function (r) { return r.manual })
  for (const row of rows) await revoke(activeMember.value.user_id, row.binding.bundle_code, row.binding.scope_ref)
  G.app.showToast(t('additional_roles_cleared'))
}
function goBackToOrgMembers() { orgSub.value = 'members'; activeMemberId.value = '' }

</script>


<style scoped src="./permissions/redesign/base.css"></style>
<style scoped src="./permissions/redesign/v2.css"></style>
<style scoped>
.perm-v2 {
  --surf: #fff; --bg: #f5f5f7; --bg-soft: #f7f7f8; --hov: #ececee; --line: #ececee; --line2: #e3e3e7;
  --ink: #1d1d1f; --ink2: #6e6e73; --ink3: #86868b; --blue: #0071e3; --green: #32a852; --green-ink: #1f8a3b; --green-bg: #e6f6ec;
  --orange: #d6870c; --orange-ink: #a65f00; --orange-bg: #fff4e3; --red: #e0392f; --red-ink: #c53030; --red-bg: #fdecec;
  --purple-ink: #8b3fbf; --purple-bg: #f6ecfc; --info-ink: #1d5db3; --info-bg: #e8f1fd;
  --font: -apple-system, "huaweisans", "Helvetica Neue", Helvetica, Arial, "PingFang SC", "Microsoft YaHei", sans-serif;
  --mono: ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace;
  color: var(--ink); font-family: var(--font); font-size: 14px; line-height: 1.55; width: 100%; max-width: none; margin: 0; padding: 24px 28px 40px; box-sizing: border-box;
}
.perm-v2.overlay { max-width: none; width: 100%; z-index: 2000; padding: 0; }
.perm-v2 .members-table tbody tr.member-row { cursor: pointer; }
.perm-v2 .members-table tbody tr.member-row:hover td { background: var(--bg-soft); }
.perm-v2 .members-table tbody tr.member-row:focus-visible { outline: 2px solid var(--blue); outline-offset: -2px; }
.perm-v2 .detail-hero .member-avatar { width: 44px; height: 44px; font-size: 14px; flex: none; }
.perm-v2 .detail-hero .detail-name { margin: 0; font-size: 17px; font-weight: 650; line-height: 1.3; }
.perm-v2 .detail-hero .detail-sub { color: var(--ink3); font-size: 12px; margin-top: 2px; }
.perm-v2 .detail-status { margin-left: auto; }
.perm-v2 .add-role-toggle { margin-top: 10px; height: 30px; padding: 0 11px; font-size: 12px; }
.perm-v2 .add-role-toggle svg { width: 13px; height: 13px; }
.perm-v2 .empty-state { display: flex; flex-direction: column; align-items: center; gap: 4px; padding: 38px 20px; border: 1px solid #e7e7e7; border-radius: 14px; color: var(--ink3); }
.perm-v2 .empty-state b { color: var(--ink2); font-weight: 500; font-size: 12px; }
.perm-v2 .perm-member-box { padding: 0; border: 1px solid #e7e7e7; border-radius: 14px; background: #fff; overflow: hidden; }
.perm-v2 .card-toolbar { display: flex; align-items: center; gap: 10px; padding: 14px 16px; border-bottom: 1px solid var(--line); }
.perm-v2 .card-toolbar .search-box { width: 240px; }
.perm-v2 .member-cell { display: flex; align-items: center; gap: 10px; }
.perm-v2 .member-cell b { display: block; color: var(--ink); font-weight: 600; }
.perm-v2 .member-cell span { color: var(--ink3); font-size: 11px; }
.perm-v2 .role-detail-drawer .seg-btn { cursor: default; }
.perm-v2 .role-detail-drawer .seg-btn.is-static-disabled { opacity: .42; }
.perm-v2 .role-detail-drawer .catalog-detail.role-detail-caps { display: flex; flex-wrap: wrap; gap: 4px 6px; margin-top: 8px; padding-top: 8px; border-top: 1px solid var(--line); flex-basis: 100%; }
.perm-v2 .role-detail-drawer .role-detail-cap { display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border: 1px solid var(--line); border-radius: 999px; color: var(--ink2); font-size: 11px; line-height: 1.6; }
.perm-v2 .role-detail-drawer .role-detail-cap code { color: var(--ink3); font-family: var(--mono); font-size: 10.5px; }
.perm-v2 .role-list-head { align-items: center; justify-content: space-between; }
.perm-v2 .drawer .field { margin-bottom: 12px; }
.perm-v2 .drawer .field .input, .perm-v2 .drawer .field .select { width: 100%; }
.perm-v2 .drawer .catalog-row { flex-wrap: wrap; }
.perm-v2 .drawer .cap-option { display: flex; align-items: flex-start; }
.perm-v2 .drawer .perm-actions { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; margin-top: 12px; }
.perm-v2 .member-avatar { display: inline-flex; align-items: center; justify-content: center; width: 30px; height: 30px; border-radius: 50%; color: #fff; font-size: 10px; font-weight: 600; }
.perm-v2 .member-cell .member-avatar { color: #fff; font-size: 10px; }
.perm-v2 .text-btn { padding: 2px 6px; border-radius: 6px; color: var(--ink2); font-size: 11px; cursor: pointer; }
.perm-v2 .text-btn:hover { background: var(--bg-soft); color: var(--ink); }
.perm-v2 .text-btn.danger { color: var(--red-ink); }
.perm-v2 .table-foot { display: flex; justify-content: space-between; padding: 10px 16px; color: var(--ink3); font-size: 11px; border-top: 1px solid var(--line); }
.perm-v2 .perm-member-box .members-table th { text-align: left; }
.perm-v2 .members-table td:nth-child(4) .row-action { margin-left: -7px; }
.perm-v2 .member-detail-row td { background: var(--bg-soft); padding: 12px 16px; }
.perm-v2 .member-detail .key-catalog { margin-top: 8px; }
.perm-v2 .member-detail .perm-actions { display: flex; gap: 6px; margin-top: 10px; }
.perm-v2 .org-grant-card { margin-top: 12px; }
.perm-v2 .org-grant-card .perm-panel-head { margin-bottom: 14px; }
.perm-v2 .org-grant-card .perm-panel-head h2 { margin: 0; font-size: 16px; }
.perm-v2 .org-grant-card .scope-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
.perm-v2 .org-grant-card .field { margin: 0; }
.perm-v2 .org-grant-card .perm-actions { display: flex; gap: 8px; margin-top: 12px; align-items: center; }
.perm-v2 .key-editor-role .perm-actions { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; margin-top: 12px; }
.perm-v2 .key-editor-role .field { margin-bottom: 12px; }
.perm-v2 .key-editor-role .field .select, .perm-v2 .key-editor-role .field .input { width: 100%; }
.perm-v2 .key-editor-role .catalog-row { flex-wrap: wrap; }
.perm-v2 .key-editor-role .cap-option { display: flex; align-items: center; }
.perm-v2 .empty-state.personal-org-empty { padding: 46px 20px; gap: 8px; text-align: center; border: 0; border-radius: 0; }
.perm-v2 .personal-org-empty b { color: var(--ink); font-size: 15px; font-weight: 650; }
.perm-v2 .personal-org-empty > span { max-width: 480px; color: var(--ink2); font-size: 12px; line-height: 1.7; }
.perm-v2 .perm-restore { display: flex; align-items: center; gap: 10px; margin: 12px 0; padding: 10px 12px; border: 1px solid var(--line); border-radius: 10px; background: var(--bg-soft); }
.perm-v2 .perm-restore p { margin: 0; font-size: 12px; }
.perm-v2 .org-v2 .drawer-section-hint { margin: 0 0 8px; color: var(--ink3); font-size: 11.5px; }
</style>
