<template>
  <div class="ac">
    <div class="cd">
      <div class="cd-h">
        <h2>{{ t('title') }}</h2>
        <button class="bt bt-o ac__back" @click="goBack">{{ t('back') }}</button>
      </div>
      <div class="stabs">
        <a :class="{ ac: tab === 'org' }" @click="setTab('org')">{{ t('org') }}</a>
        <a :class="{ ac: tab === 'personal' }" @click="setTab('personal')">{{ t('personal') }}</a>
      </div>
      <div v-if="tab === 'org' && !isPersonal && canRead && canRole" class="stabs perm-subtabs" role="tablist">
        <a role="tab" :aria-selected="orgSub === 'roles'" :tabindex="orgSub === 'roles' ? 0 : -1" :class="{ ac: orgSub === 'roles' }" @click="setOrgSub('roles')">{{ t('roles_permissions') }}</a>
        <a role="tab" :aria-selected="orgSub === 'members'" :tabindex="orgSub === 'members' ? 0 : -1" :class="{ ac: orgSub === 'members' }" @click="setOrgSub('members')">{{ t('member_management') }}</a>
      </div>

      <div v-if="error" class="perm-err">{{ error }}</div>
      <p v-else-if="tab === 'org' && !isPersonal && accessChecked && !canRead" class="tx t2 perm-org-hint">{{ t('org_no_access_hint') }}</p>

      <template v-if="tab === 'org'">
        <div class="cd" v-if="isPersonal">
          <div class="cd-h"><h2>{{ t('personal_space_title') }}</h2></div>
          <p class="tx t2">{{ t('personal_space_owner_hint') }}</p>
          <div v-if="personalOwner && personalOwner.needs_restore" class="perm-restore">
            <p class="tx t2">{{ t('personal_owner_missing_hint') }}</p>
            <button class="bt bt-p" :disabled="restoringOwner" @click="restorePersonalOwner">{{ t('restore_personal_owner') }}</button>
          </div>
          <div v-if="repos.length" class="perm-caps">
            <span v-for="repo in repos" :key="repo" class="perm-chip">{{ repo }}</span>
          </div>
          <p v-else class="tx t2">{{ t('personal_space_no_repos') }}</p>
        </div>
        <div class="cd" v-if="canRead && canRole && !isPersonal && orgSub === 'roles'">
          <div class="cd-h"><h2>{{ t('roles_permissions') }}</h2></div>
          <p class="tx t2">{{ t('roles_readonly_hint') }}</p>

          <div class="cd">
            <div class="cd-h"><h2>{{ t('custom_role_title') }}</h2></div>
            <div class="srow">
              <label>{{ t('role_code') }}</label>
              <input v-model.trim="roleCode" class="ipt" :placeholder="t('role_code_placeholder')" />
            </div>
            <div class="srow">
              <label>{{ t('permission_domain') }}</label>
              <select v-model="roleDomain" class="ipt" disabled>
                <option value="repo">{{ t('domain_repo') }}</option>
              </select>
            </div>
            <div class="perm-caps">
              <template v-for="g in grouped(roleCaps)" :key="g.name">
                <div class="perm-cat">{{ g.name }}</div>
                <label v-for="c in g.items" :key="c.code" class="perm-cap">
                  <input type="checkbox" :value="c.code" v-model="picked" />
                  <span>{{ capName(c) }}<small>{{ c.code }} · {{ c.mutating ? t('write') : t('read') }}</small></span>
                </label>
              </template>
            </div>
            <div class="perm-actions">
              <button class="bt bt-p" :disabled="!roleCode || !picked.length" @click="saveRole">{{ t('save_role') }}</button>
              <button class="bt bt-o" :disabled="!roleCode" @click="previewRole">{{ t('preview_impact') }}</button>
              <button class="bt bt-o" @click="selectAllRoleCaps">{{ t('select_all') }}</button>
              <button class="bt bt-o" @click="picked = []">{{ t('clear_selection') }}</button>
              <span class="tx t2">{{ t('selected_count', { n: picked.length }) }}</span>
            </div>
            <p v-if="previewRoleResult" class="tx t2">
              {{ t('role_preview', { subjects: previewRoleResult.affected_subjects, added: previewRoleResult.added.length, removed: previewRoleResult.removed.length }) }}
            </p>
          </div>

          <div class="cd">
            <div class="cd-h"><h2>{{ t('role_list') }}</h2></div>
            <table class="tbl">
              <thead><tr><th>{{ t('col_role') }}</th><th>{{ t('col_type') }}</th><th>{{ t('col_actions') }}</th></tr></thead>
              <tbody>
                <tr v-for="r in roles" :key="r.code">
                  <td>{{ roleLabel(r) }} <code>{{ r.code }}</code></td>
                  <td>{{ r.is_system ? t('role_system') : t('role_custom') }} · {{ roleDomainLabel(r.role_domain) }}</td>
                  <td>
                    <button class="bt bt-s bt-o" @click="showRole(r.code)">{{ t('detail') }}</button>
                    <button v-if="!r.is_system && r.role_domain === 'repo'" class="bt bt-s bt-o" @click="editRole(r)">{{ t('edit') }}</button>
                    <button v-if="r.role_domain === 'repo'" class="bt bt-s bt-o" @click="copyRole(r.code)">{{ t('copy') }}</button>
                    <button v-if="!r.is_system" class="bt bt-s bt-o" @click="removeRole(r.code)">{{ t('delete') }}</button>
                  </td>
                </tr>
              </tbody>
            </table>
            <div v-if="roleDetail" class="perm-detail">
              <b>{{ roleLabel(roleDetail) }}</b>
              <span v-for="c in roleDetail.items" :key="c.code" class="perm-chip">{{ capName(c) }}</span>
            </div>
          </div>
        </div>

        <div class="cd" v-if="isPersonal || (canRead && (!canRole || orgSub === 'members'))">
          <div class="cd-h"><h2>{{ t('member_management') }}</h2></div>
          <p class="tx t2">{{ orgDesc }}</p>
          <p v-if="isPersonal" class="tx t2">{{ t('personal_space_readonly_hint') }}</p>
          <div class="cd">
            <div class="cd-h"><h2>{{ t('member_list') }}</h2></div>
            <table class="tbl">
              <thead><tr><th>{{ t('col_member') }}</th><th>{{ t('col_org_role') }}</th><th>{{ t('col_repo_role') }}</th><th>{{ t('col_actions') }}</th></tr></thead>
              <tbody>
                <tr v-for="m in members" :key="m.user_id">
                  <td>{{ m.username || m.user_id }}</td>
                  <td>
                    <span class="perm-chip">{{ roleName(m.role) }}</span>
                    <span v-if="memberOrgConflicts(m).length" class="perm-chip perm-warn">{{ t('role_conflict') }}</span>
                    <span v-for="b in memberOrgExtras(m)" :key="b.scope_ref + b.bundle_code" class="perm-chip">
                      {{ b.bundle_code }}
                      <a v-if="canMember && !isPersonal" @click="revoke(m.user_id, b.bundle_code, b.scope_ref)">{{ t('remove') }}</a>
                    </span>
                  </td>
                  <td>
                    <span v-for="b in memberRepoGrants(m)" :key="b.scope_ref + b.bundle_code" class="perm-chip">
                      {{ b.bundle_code }}<small class="perm-scope"> · {{ scopeRepo(b.scope_ref) }}</small>
                      <a v-if="canMember && !isPersonal" @click="revoke(m.user_id, b.bundle_code, b.scope_ref)">{{ t('remove') }}</a>
                    </span>
                    <span v-if="!memberRepoGrants(m).length" class="tx t2">{{ t('none') }}</span>
                  </td>
                  <td>
                    <button v-if="canMember && !isPersonal" class="bt bt-s bt-o" @click="removeMemberGrants(m.user_id)">{{ t('clear_additional_roles') }}</button>
                    <button v-if="canChangeRole && !isPersonal && m.role !== 'owner'" class="bt bt-s bt-o" @click="changeMemberRole(m)">
                      {{ m.role === 'admin' ? t('set_as_member') : t('set_as_admin') }}
                    </button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>

          <div class="cd" v-if="canMember && !isPersonal">
            <div class="cd-h"><h2>{{ t('grant_role') }}</h2></div>
            <p class="tx t2">{{ t('grant_repo_role_hint') }}</p>
            <div class="srow">
              <label>{{ t('member') }}</label>
              <select v-model="grantMember" class="ipt">
                <option value="">{{ t('select_member') }}</option>
                <option v-for="m in members" :key="m.user_id" :value="m.user_id">{{ m.username || m.user_id }}</option>
              </select>
            </div>
            <div class="srow">
              <label>{{ t('scope') }}</label>
              <select v-model="grantRepo" class="ipt">
                <option value="">{{ t('select_repo') }}</option>
                <option value="__all__">{{ t('all_repos') }}</option>
                <option v-for="repo in repos" :key="repo" :value="repo">{{ repo }}</option>
              </select>
            </div>
            <div class="srow">
              <label>{{ t('role') }}</label>
              <select v-model="grantRoleCode" class="ipt">
                <option value="">{{ t('select_role') }}</option>
                <option v-for="r in grantRoles" :key="r.code" :value="r.code">{{ roleLabel(r) }}</option>
              </select>
            </div>
            <div class="perm-actions">
              <button class="bt bt-o" :disabled="!grantMember || !grantRoleCode || (grantKind === 'repo' && (!grantRepo || grantRepo === '__all__')) || (grantRepo === '__all__' && !repos.length)" @click="previewGrant">{{ t('preview_impact') }}</button>
              <button class="bt bt-p" :disabled="!grantMember || !grantRoleCode || (grantKind === 'repo' && !grantRepo) || (grantRepo === '__all__' && !repos.length)" @click="grantSelected">{{ t('grant') }}</button>
            </div>
            <p v-if="previewResult" class="tx t2">
              {{ t('grant_preview', { added: previewResult.added.length, removed: previewResult.removed.length }) }}
            </p>
          </div>

          <div class="cd">
            <div class="cd-h"><h2>{{ t('effective_verify') }}</h2></div>
            <p class="tx t2">{{ t('effective_hint') }}</p>
            <div class="srow">
              <label>{{ t('member') }}</label>
              <select v-model="orgVerifyMember" class="ipt">
                <option value="">{{ t('select_member') }}</option>
                <option v-for="m in members" :key="m.user_id" :value="m.user_id">{{ m.username || m.user_id }}</option>
              </select>
            </div>
            <div class="srow">
              <label>{{ t('scope') }}</label>
              <select v-model="orgVerifyKind" class="ipt" @change="onOrgVerifyKindChange">
                <option value="org">{{ t('this_org') }}</option>
                <option value="repo">{{ t('specified_repo') }}</option>
              </select>
              <input v-if="orgVerifyKind === 'repo'" v-model.trim="orgVerifyRepo" class="ipt" list="orgRepoList" :placeholder="t('repo_name')" />
            </div>
            <div class="srow">
              <label>{{ t('permission_point') }}</label>
              <select v-model="orgVerifyCap" class="ipt">
                <option v-for="c in orgVerifyCaps" :key="c.code" :value="c.code">{{ capName(c) }}（{{ c.code }}）</option>
              </select>
            </div>
            <div class="perm-actions">
              <button class="bt bt-p" :disabled="!orgVerifyMember || !orgVerifyCap" @click="verifyOrg">{{ t('verify') }}</button>
            </div>
            <div v-if="orgVerifyResult" class="perm-result">{{ orgVerifyResult }}</div>
            <datalist id="orgRepoList"><option v-for="r in repos" :key="r" :value="r" /></datalist>
          </div>
        </div>
      </template>

      <template v-else>
        <div class="cd">
          <div class="cd-h"><h2>{{ t('key') }}</h2></div>
          <p class="tx t2">{{ t('apikey_intro') }}</p>
          <div class="cd">
            <div class="cd-h"><h2>{{ t('apikey_list') }}</h2></div>
            <div class="tw">
              <table class="tbl">
                <thead><tr><th>{{ t('col_name') }}</th><th>{{ t('col_grant_scope') }}</th><th>{{ t('col_created') }}</th><th>{{ t('col_actions') }}</th></tr></thead>
                <tbody>
                  <template v-for="k in tokens" :key="k.id">
                    <tr>
                      <td>{{ k.name || t('unnamed') }}</td>
                      <td>
                        <button v-for="s in keyScopes[k.id] || []" :key="s" type="button"
                          class="perm-chip perm-chip-btn" :class="{ 'is-active': keyDetailId === k.id && keyDetailScope === s }"
                          :aria-expanded="keyDetailId === k.id && keyDetailScope === s"
                          :title="t('scope_permissions_tip')"
                          @click="showKeyScope(k.id, s)">{{ scopeLabel(s) }}</button>
                        <span v-if="!(keyScopes[k.id] || []).length" class="tx t2">{{ t('ungranted') }}</span>
                      </td>
                      <td class="tx t2">{{ k.created_at || '—' }}</td>
                      <td>
                        <button class="bt bt-s bt-o"
                          :aria-expanded="keyDetailId === k.id"
                          :aria-controls="'key-detail-' + k.id"
                          @click="toggleKey(k.id)">{{ t('view') }}</button>
                        <button class="bt bt-s bt-o"
                          :aria-expanded="keyEditorOpen && String(keyId) === String(k.id)"
                          aria-controls="key-editor-panel"
                          @click="editKey(k.id)">{{ t('edit') }}</button>
                      </td>
                    </tr>
                    <tr v-if="keyDetailId === k.id" class="perm-expand-row">
                      <td :colspan="4">
                        <div :id="'key-detail-' + k.id" class="perm-inline-panel" role="region" :aria-label="t('key_detail')">
                          <template v-if="!(keyScopes[k.id] || []).length">
                            <span class="tx t2">{{ t('ungranted') }}</span>
                            <button type="button" class="bt bt-s bt-p" @click="editKey(k.id)">{{ t('go_grant') }}</button>
                          </template>
                          <span v-else-if="keyDetailLoading" class="tx t2">{{ t('loading') }}</span>
                          <template v-else>
                            <div v-for="g in keyDetailShown" :key="g.scope_ref + g.bundle_code" class="perm-kv">
                              <span class="tx t2">{{ scopeLabel(g.scope_ref) }}</span>
                              <span v-for="c in g.caps" :key="c.code" class="perm-chip">{{ capName(c) }}</span>
                              <span v-if="!(g.caps || []).length" class="tx t2">{{ t('none') }}</span>
                            </div>
                          </template>
                        </div>
                      </td>
                    </tr>
                  </template>
                </tbody>
              </table>
            </div>
          </div>

          <div v-if="keyEditorOpen"
            id="key-editor-panel"
            ref="keyEditorEl"
            class="cd key-editor"
            :class="{ 'is-highlight': keyEditorHighlight }"
            role="region"
            :aria-label="editingKeyName ? t('editing_key', { name: editingKeyName }) : t('grant_apikey')"
            tabindex="-1">
            <div class="cd-h">
              <h2>{{ t('grant_apikey') }}</h2>
              <span v-if="editingKeyName" class="perm-editing-key" role="status">{{ t('editing_key', { name: editingKeyName }) }}</span>
            </div>
            <div class="srow">
              <label>{{ t('key') }}</label>
              <select v-model="keyId" class="ipt" @change="loadKeySelection">
                <option v-for="k in tokens" :key="k.id" :value="String(k.id)">{{ k.name || t('unnamed') }}</option>
              </select>
            </div>

            <div v-for="row in keyRows" :key="row.uid" class="key-scope">
              <div class="srow">
                <label>{{ t('organization') }}</label>
                <select v-model="row.org_id" class="ipt" @change="changeKeyRowOrg(row)">
                  <option v-for="o in orgs" :key="o.id" :value="o.id">{{ o.name || o.slug || o.id }}</option>
                </select>
              </div>
              <div class="srow">
                <label>{{ t('scope_short') }}</label>
                <select v-model="row.kind" class="ipt" @change="changeKeyRowKind(row)">
                  <option value="org">{{ t('org_level') }}</option>
                  <option value="repo">{{ t('repo_level') }}</option>
                </select>
                <select v-if="row.kind === 'repo'" v-model="row.repo" class="ipt" @change="changeKeyRowRepo(row)">
                  <option value="">{{ t('select_repo') }}</option>
                  <option value="__all__">{{ t('all_repos') }}</option>
                  <option v-for="repo in keyOrgRepos[row.org_id] || []" :key="repo" :value="repo">{{ repo }}</option>
                </select>
              </div>
              <p class="tx t2">{{ keyRowLabel(row) }}</p>
              <div class="perm-caps">
                <template v-for="g in grouped(keyCapsFor(row))" :key="g.name">
                  <div class="perm-cat">{{ g.name }}</div>
                  <label v-for="c in g.items" :key="c.code" class="perm-cap" :class="{ 'is-disabled': isKeyCapDisabled(row, c.code) }">
                    <input type="checkbox" :value="c.code" v-model="row.capabilities" :disabled="isKeyCapDisabled(row, c.code)" :title="keyCapHint(row, c.code)" />
                    <span>{{ capName(c) }}<small>{{ c.code }} · {{ c.mutating ? t('write') : t('read') }}</small>
                      <small v-if="isKeyCapDisabled(row, c.code)" class="perm-deny">{{ keyCapHint(row, c.code) }}</small>
                    </span>
                  </label>
                </template>
              </div>
              <div class="perm-actions">
                <button class="bt bt-p" @click="saveKeyRow(row)">{{ t('save_scope') }}</button>
                <button class="bt bt-o" @click="selectAllKeyRow(row)">{{ t('select_all') }}</button>
                <button class="bt bt-o" @click="row.capabilities = []">{{ t('clear_selection') }}</button>
                <button class="bt bt-o" @click="removeKeyRow(row)">{{ t('remove_scope') }}</button>
              </div>
            </div>

            <div class="perm-actions">
              <button class="bt bt-o" @click="addKeyRow">{{ t('add_scope') }}</button>
            </div>
          </div>

          <div class="cd">
            <div class="cd-h"><h2>{{ t('apikey_effective') }}</h2></div>
            <div class="srow">
              <label>{{ t('key') }}</label>
              <select v-model="verifyKey" class="ipt"><option v-for="k in tokens" :key="k.id" :value="String(k.id)">{{ k.name || t('unnamed') }}</option></select>
            </div>
            <div class="srow">
              <label>{{ t('scope') }}</label>
              <select v-model="verifyKind" class="ipt" @change="onVerifyKindChange">
                <option value="org">{{ t('this_org') }}</option>
                <option value="repo">{{ t('specified_repo') }}</option>
              </select>
              <input v-if="verifyKind === 'repo'" v-model.trim="verifyRepo" class="ipt" list="keyVerifyRepoList" :placeholder="t('repo_name')" />
            </div>
            <div class="srow">
              <label>{{ t('permission_point') }}</label>
              <select v-model="verifyCap" class="ipt">
                <option v-for="c in keyVerifyCaps" :key="c.code" :value="c.code">{{ capName(c) }}（{{ c.code }}）</option>
              </select>
            </div>
            <div class="perm-actions">
              <button class="bt bt-p" @click="verify">{{ t('verify') }}</button>
            </div>
            <div v-if="verifyResult" class="perm-result">{{ verifyResult }}</div>
            <datalist id="keyVerifyRepoList"><option v-for="r in repos" :key="r" :value="r" /></datalist>
          </div>
          <datalist id="permRepoList"><option v-for="r in repos" :key="r" :value="r" /></datalist>
        </div>
      </template>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch, nextTick } from 'vue'
import {
  createPermissionLabels,
  scopeRepo as _scopeRepo,
  memberAdditionalGrants as _memberAdditionalGrants,
  createPermissionHelpers,
  useAccessGate,
} from './permissions/helpers.js'
import { useKeyAdmin } from './permissions/useKeyAdmin.js'
import { useRoleAdmin } from './permissions/useRoleAdmin.js'

const props = defineProps({ initialTab: { type: String, default: 'org' } })
const G = globalThis
const API = G.API
function t(key, params) { return G.I18N.t('permissions.' + key, params) || key }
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
</script>

<style scoped>
.ac { min-height: 100%; }
.stabs a.ac { flex: 0 0 auto; }
.ac__back { margin-left: auto; font-size: 12px; padding: 4px 12px; }
.perm-err { margin: 0 0 12px; padding: 10px 14px; border-radius: 10px; background: var(--c-danger-soft); color: var(--c-danger); font-size: 12px; }
.perm-restore { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin: 10px 0; padding: 10px 12px; border: 1px solid var(--c-danger); border-radius: 10px; background: var(--c-danger-soft); }
.perm-caps { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 2px 16px; max-height: 320px; overflow: auto; padding: 10px 12px; border: 1px solid var(--b); border-radius: 10px; background: var(--bg); }
.perm-cap { display: flex; gap: 8px; align-items: flex-start; font-size: 13px; padding: 5px 2px; color: var(--t); }
.perm-cap small { display: block; color: var(--t2); font-size: 11px; }
.perm-cap.is-disabled { color: var(--t2); }
.perm-cap.is-disabled input { cursor: not-allowed; }
.perm-cap .perm-deny { color: var(--c-danger); }
.perm-cat { grid-column: 1 / -1; padding: 8px 0 2px; border-bottom: 1px solid var(--b); color: var(--t2); font-size: 12px; font-weight: 600; }
.perm-actions { display: flex; gap: 10px; align-items: center; margin-top: 12px; }
.perm-detail { margin-top: 12px; padding: 10px 12px; border-radius: 10px; background: var(--bg); display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.perm-chip { display: inline-flex; align-items: center; gap: 6px; padding: 2px 9px; border-radius: 999px; background: color-mix(in srgb, var(--c-accent) 8%, transparent); color: var(--c-accent); font-size: 12px; }
.perm-chip a { cursor: pointer; color: var(--r); }
.perm-chip-btn { cursor: pointer; font: inherit; font-size: 12px; line-height: 1.5; border: 1px solid transparent; transition: background .15s, border-color .15s, box-shadow .15s; }
.perm-chip-btn:hover { background: color-mix(in srgb, var(--c-accent) 16%, transparent); border-color: color-mix(in srgb, var(--c-accent) 40%, transparent); }
.perm-chip-btn:focus-visible { outline: 2px solid var(--c-accent); outline-offset: 2px; }
.perm-chip-btn.is-active { background: color-mix(in srgb, var(--c-accent) 22%, transparent); border-color: var(--c-accent); font-weight: 600; }
.perm-subtabs { margin: 8px 0 4px 14px; padding-left: 10px; border-left: 3px solid var(--a); border-bottom: none; background: color-mix(in srgb, var(--a) 5%, transparent); border-radius: 0 10px 10px 0; }
.perm-subtabs a { font-size: 11px; padding: 7px 14px; }
.perm-org-hint { margin: 0 0 12px; }
.perm-scope { color: var(--t2); font-weight: 400; }
.perm-warn { background: var(--c-danger-soft); color: var(--c-danger); }
.perm-inline { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.perm-inline input { width: 14px; height: 14px; margin: 0; }
.key-scope { margin: 10px 0; padding: 10px 12px; border: 1px solid var(--b); border-radius: 10px; background: var(--bg); }
.perm-expand-row td { padding: 0 10px 10px; background: var(--bg); }
.perm-expand-row:hover td { background: var(--bg); }
.perm-inline-panel { display: flex; flex-wrap: wrap; gap: 8px 12px; align-items: center; padding: 10px 12px; border: 1px solid var(--b); border-radius: 10px; background: var(--c); }
.key-editor { scroll-margin-top: 16px; transition: border-color .2s, box-shadow .2s; }
.key-editor:focus { outline: none; }
.key-editor:focus-visible { outline: 2px solid var(--c-accent); outline-offset: 2px; }
.key-editor.is-highlight { border-color: var(--c-accent); box-shadow: 0 0 0 3px color-mix(in srgb, var(--c-accent) 22%, transparent); }
.perm-editing-key { font-size: 12px; font-weight: 600; color: var(--c-accent); }
.perm-kv { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; width: 100%; padding: 4px 0; }
.perm-result { margin-top: 10px; padding: 10px 12px; border: 1px solid var(--b); border-radius: 10px; background: var(--bg); font-size: 13px; }
.ipt { min-height: 32px; padding: 6px 10px; border: 1px solid var(--b); border-radius: 8px; background: var(--c); color: var(--t); font-size: 13px; }
.tbl { width: 100%; border-collapse: collapse; font-size: 13px; }
.tbl th, .tbl td { text-align: left; padding: 9px 10px; border-bottom: 1px solid var(--b); }
.tbl th { color: var(--t2); font-weight: 500; }
@media (prefers-reduced-motion: reduce) { .key-editor { transition: none; } }
</style>