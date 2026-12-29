<template>
  <div class="keys-redesign">
    <svg class="keys-symbols" aria-hidden="true">
      <symbol id="akis-key" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="7.5" cy="15.5" r="4.5"/><path d="m11 12 9-9m-3 0 3 3m-6 3 2 2"/></symbol>
      <symbol id="akis-clock" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></symbol>
      <symbol id="akis-edit" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L8 18l-4 1 1-4z"/></symbol>
      <symbol id="akis-warn" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M10.3 3.8 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.8a2 2 0 0 0-3.4 0z"/><path d="M12 9v4M12 17h.01"/></symbol>
      <symbol id="akis-shield" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/></symbol>
      <symbol id="akis-search" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-4-4"/></symbol>
      <symbol id="akis-plus" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></symbol>
      <symbol id="akis-x" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M6 6l12 12M18 6 6 18"/></symbol>
      <symbol id="akis-check" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m5 12 4.5 4.5L19 6.5"/></symbol>
      <symbol id="akis-repo" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M3.5 6.5a2 2 0 0 1 2-2h4l2 2h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2z"/></symbol>
      <symbol id="akis-org" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M4 21V5a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v16M16 9h3a2 2 0 0 1 2 2v10M2 21h20M8 7h4M8 11h4M8 15h4M12 21v-3H8v3"/></symbol>
    </svg>

    <div class="keys-head">
      <div>
        <h2>API Keys</h2>
        <p class="keys-sub">{{ summaryText() }}</p>
      </div>
      <div class="key-header-actions">
        <button class="btn btn-primary" type="button" @click="openCreate">
          <svg aria-hidden="true"><use href="#akis-plus"></use></svg>
          {{ t('generate_key_btn') }}
        </button>
      </div>
    </div>

    <div class="keys-toolbar">
      <div class="search-box">
        <svg aria-hidden="true"><use href="#akis-search"></use></svg>
        <input v-model.trim="query" class="input" type="search" :placeholder="t('ux_key_search_placeholder')" autocomplete="off">
      </div>
      <span class="toolbar-spacer"></span>
      <label for="akStatusFilter" class="toolbar-caption">{{ t('ux_status') }}</label>
      <select id="akStatusFilter" v-model="statusFilter" class="select compact">
        <option value="all">{{ t('ux_filter_all') }}</option>
        <option value="active">{{ t('ux_key_active') }}</option>
        <option value="expiring">{{ t('ux_key_expiring') }}</option>
        <option value="expired">{{ t('expired') }}</option>
        <option value="ungranted">{{ t('ux_key_ungranted') }}</option>
      </select>
    </div>

    <div v-if="loading" class="empty-state">
      <b>{{ t('loading') }}</b>
    </div>
    <div v-else-if="error" class="empty-state">
      <svg aria-hidden="true"><use href="#akis-warn"></use></svg>
      <b>{{ error }}</b>
    </div>
    <div v-else-if="!visibleKeys.length" class="empty-state">
      <svg aria-hidden="true"><use href="#akis-search"></use></svg>
      <b>{{ t('ux_key_no_match') }}</b>
      <span>{{ t('ux_key_no_match_hint') }}</span>
    </div>
    <div v-else class="keys-list">
      <article v-for="key in visibleKeys" :key="key.id" class="api-key-card" tabindex="0" :aria-label="key.name">
        <div class="api-key-top">
          <div class="key-ident">
            <span class="type-icon"><svg aria-hidden="true"><use href="#akis-key"></use></svg></span>
            <div>
              <div class="key-card-name-row">
                <h3 class="key-card-name">{{ key.name }}</h3>
                <span class="status" :class="keyStatus(key)"><span class="status-dot"></span>{{ statusLabel(keyStatus(key)) }}</span>
              </div>
              <div class="key-card-prefix">{{ key.prefix }}</div>
            </div>
          </div>
          <div class="key-card-actions">
            <button class="btn btn-ghost btn-ghost-danger btn-xs" type="button" @click="revokeKey(key)">{{ t('revoke') }}</button>
          </div>
        </div>

        <div v-if="directoryTags(key).length" class="key-catalog">
          <span v-for="tag in directoryTags(key)" :key="tag.id" class="catalog-tag" :class="tag.state" :title="tag.title">
            {{ tag.label }}：<span class="lvl">{{ tag.level }}</span>
          </span>
        </div>
        <div v-else class="catalog-empty">
          <svg aria-hidden="true"><use href="#akis-warn"></use></svg>
          {{ t('permission_key_ungranted') }}
        </div>

        <div class="key-meta">
          <span class="key-meta-item" :title="fullTime(key.created_at)">
            <svg aria-hidden="true"><use href="#akis-clock"></use></svg>
            <span class="meta-label">{{ t('ux_created') }}</span><span>{{ dateOnly(key.created_at) }}</span>
          </span>
          <span class="key-meta-item" :title="key.valid_until ? fullTime(key.valid_until) : t('validity_forever')">
            <svg aria-hidden="true"><use href="#akis-clock"></use></svg>
            <span class="meta-label">{{ t('ux_valid_until') }}</span>
            <span class="meta-strong">{{ expiryText(key) }}</span>
            <span v-if="expiryRelative(key)" class="meta-rel" :class="expiryForecast(key)">{{ expiryRelative(key) }}</span>
          </span>
          <span class="key-meta-item" :title="key.last_used_at ? fullTime(key.last_used_at) : t('ux_key_never_used')">
            <svg aria-hidden="true"><use href="#akis-clock"></use></svg>
            <span class="meta-label">{{ t('ux_recently_used') }}</span><span>{{ relativeTime(key.last_used_at) }}</span>
          </span>
          <span class="key-meta-item">
            <svg aria-hidden="true"><use href="#akis-shield"></use></svg>
            <span class="meta-label">{{ t('ux_scope') }}</span>
            <span class="scope-text">{{ key.permission_status === 'ungranted' ? t('ux_key_ungranted') : t('ux_key_granted_scopes', { n: key.grant_count || 0 }) }}</span>
          </span>
        </div>
      </article>
    </div>

    <Teleport to="body">
      <div v-if="builder.open" class="overlay keys-redesign" @click.self="closeBuilder">
        <div class="overlay-mask"></div>
        <aside class="drawer" role="dialog" aria-modal="true" aria-labelledby="akBuilderTitle">
          <div class="drawer-head">
            <div>
              <h2 id="akBuilderTitle" class="drawer-title">{{ t('generate_key_btn') }}</h2>
            </div>
            <button class="icon-btn" type="button" :aria-label="t('close')" @click="closeBuilder">
              <svg aria-hidden="true"><use href="#akis-x"></use></svg>
            </button>
          </div>
          <div class="drawer-body">
            <div v-if="builder.error" class="catalog-empty" role="alert">
              <svg aria-hidden="true"><use href="#akis-warn"></use></svg>{{ builder.error }}
            </div>
            <div class="field">
              <label class="field-label" for="akBuilderName">{{ t('ux_name') }}</label>
              <input id="akBuilderName" v-model.trim="builder.name" class="text-input" type="text" maxlength="64" :placeholder="t('ux_name_placeholder')" autocomplete="off">
            </div>
            <div class="field">
              <div class="field-label"><span>{{ t('validity_label') }}</span><small>{{ t('ux_expiry_auto') }}</small></div>
              <div class="validity-row">
                <div class="segmented" role="group" :aria-label="t('validity_label')">
                  <button v-for="value in ['30','90','180','365']" :key="value" class="seg-btn" :class="{ 'is-active': builder.validity === value }"
                    type="button" :aria-pressed="builder.validity === value" @click="builder.validity = value">{{ t('validity_' + value) }}</button>
                </div>
                <span class="validity-date">{{ t('ux_until') }} {{ dateOnly(builderExpiresAt) }}</span>
              </div>
            </div>

            <div class="drawer-section-title-row">
              <h3 class="drawer-section-title">{{ t('ux_scope') }}<span class="optional-tag">{{ t('ux_optional') }}</span></h3>
            </div>
            <p class="drawer-section-hint">{{ t('ux_scope_default_hint') }}</p>
            <div v-if="builder.loading" class="drawer-section-hint">{{ t('loading') }}</div>
            <div class="scope-box">
              <div class="scope-grid">
                <div class="field">
                  <label class="field-label" for="akBuilderOrg">{{ t('ux_org_personal') }}</label>
                  <select id="akBuilderOrg" v-model="builder.orgId" class="select" @change="onOrgChange">
                    <option value="">{{ t('ux_org_default') }}</option>
                    <option v-for="org in builder.orgs" :key="org.id" :value="org.id">{{ org.name }}</option>
                  </select>
                </div>
                <div class="field">
                  <label class="field-label" for="akBuilderRepo">{{ t('ux_repository') }}</label>
                  <select id="akBuilderRepo" v-model="builder.repoRef" class="select" @change="onRepoChange">
                    <option value="">{{ builder.orgId ? t('ux_repo_default_scoped') : t('ux_repo_default') }}</option>
                    <option v-for="repo in repoOptions" :key="repo.ref" :value="repo.ref">{{ repo.label }}</option>
                  </select>
                </div>
              </div>
              <div class="scope-preview">
                <svg aria-hidden="true"><use href="#akis-shield"></use></svg>
                <div>
                  <b>{{ scopePreview() }}</b>
                  <span class="scope-note">{{ scopeNote() }}</span>
                </div>
              </div>
            </div>

            <div class="catalog-head">
              <h3>{{ t('permission_directory') }}</h3>
              <button class="text-btn" type="button" @click="resetCatalogs">{{ t('ux_restore_recommended') }}</button>
            </div>
            <p class="catalog-hint">{{ t('ux_catalog_hint') }}</p>
            <div class="catalog-list">
              <div v-for="catalog in applicableCatalogs" :key="catalog.id" class="catalog-row" :class="{ 'is-inactive': catalogLevel === 'none' }">
                <div class="catalog-info">
                  <div class="catalog-name-line"><span class="catalog-name">{{ catalog.label }}</span></div>
                  <div v-if="catalog.desc" class="catalog-desc">{{ catalog.desc }}</div>
                </div>
                <div class="catalog-controls">
                  <div class="segmented tiny" role="group">
                    <button v-for="level in ['rw','ro','none']" :key="level" class="seg-btn"
                      :class="{ 'is-active': catalogState(builder.caps, catalog) === level }" type="button"
                      :disabled="!levelAllowed(catalog, level)" :aria-pressed="catalogState(builder.caps, catalog) === level"
                      @click="setCatalogLevel(catalog, level)">{{ levelLabel(level) }}</button>
                  </div>
                  <button class="catalog-detail-btn" type="button" :aria-expanded="!!builder.expanded[catalog.id]" @click="toggleDetail(catalog.id)">
                    {{ builder.expanded[catalog.id] ? t('ux_collapse') : t('ux_details') }}
                  </button>
                </div>
                <div v-if="builder.expanded[catalog.id]" class="catalog-detail">
                  <label v-for="cap in catalog.read.concat(catalog.write)" :key="cap" class="cap-option">
                    <input type="checkbox" :value="cap" :checked="builder.caps.includes(cap)" @change="toggleCap(cap)">
                    <span class="cap-check"><svg aria-hidden="true"><use href="#akis-check"></use></svg></span>
                    <span>{{ capLabel(cap) }} <code>{{ cap }}</code></span>
                  </label>
                </div>
              </div>
            </div>
          </div>
          <div class="drawer-foot">
            <div class="foot-summary" :class="{ warn: builderIssue }">{{ footerSummary }}</div>
            <div class="foot-actions">
              <button class="btn btn-secondary" type="button" :disabled="builder.busy" @click="closeBuilder">{{ t('cancel') }}</button>
              <button class="btn btn-primary" id="akBuilderSubmit" type="button" :disabled="builder.busy || !canSubmit" @click="submitBuilder">
                {{ builder.busy ? t('loading') : t('generate_key_btn') }}
              </button>
            </div>
          </div>
        </aside>
      </div>
    </Teleport>

    <Teleport to="body">
      <div v-if="secret.open" class="modal-overlay keys-redesign">
        <div class="overlay-mask"></div>
        <div class="modal secret-modal" role="dialog" aria-modal="true" aria-labelledby="akSecretTitle">
          <div class="modal-body">
            <h3 id="akSecretTitle">{{ t('api_key_created_modal') }}</h3>
            <p>{{ t('ux_secret_tip') }}</p>
            <div class="secret-copy-row">
              <code class="secret-code">{{ secret.plaintext }}</code>
              <button class="secret-copy-btn" type="button" @click="copySecret">{{ t('copy') }}</button>
            </div>
            <div class="secret-warning">
              <svg aria-hidden="true"><use href="#akis-warn"></use></svg>
              <span>{{ t('ux_secret_once') }}</span>
            </div>
            <div class="secret-summary">
              <b>{{ secret.name }}</b><span class="dotsep">·</span>
              <span>{{ secret.granted }}</span>
            </div>
          </div>
          <div class="modal-actions">
            <button class="btn btn-primary" type="button" @click="secret.open = false">{{ t('ux_saved') }}</button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, onBeforeUnmount, nextTick } from 'vue'
import {
  PERMISSION_CATALOGS,
  capabilityDomainOf,
  applyCatalogLevel,
  catalogLabel,
  catalogLevelAllowed,
  catalogSummaries,
  catalogState,
  catalogSelectedCount,
  catalogsForDomain,
} from './permissions/permissionCatalog.js'
import { useKeyAdmin } from './permissions/useKeyAdmin.js'
import { createPermissionLabels } from './permissions/helpers.js'

const G = globalThis
const _ = (key, params) => G.I18N.t('app.account.' + key, params)
const en = () => (G.I18N && G.I18N.getLang && G.I18N.getLang()) === 'en'

function t(key, params) {
  const full = 'app.account.' + key
  const v = G.I18N.t(full, params)
  if (v && v !== full) return v
  const permissionKey = 'permissions.' + key
  const p = G.I18N.t(permissionKey, params)
  return p && p !== permissionKey ? p : key
}
function catalogLabelText(catalog) { return catalogLabel(catalog, en()) }
function levelLabel(level) {
  if (en()) return level === 'rw' ? 'Read & write' : level === 'ro' ? 'Read-only' : 'No access'
  return level === 'rw' ? '读写' : level === 'ro' ? '只读' : '禁止'
}
function levelAllowed(catalog, level) { return catalogLevelAllowed(catalog, level) }
function capLabel(code) {
  const key = 'cap_label_' + String(code || '').replace(/\./g, '_')
  const value = t(key)
  return value && value !== key ? value : code
}

const keys = ref([])
const bindings = ref([])
const loading = ref(true)
const error = ref('')
const query = ref('')
const statusFilter = ref('all')
const DAY = 86400000
const editOrgs = ref([])
const editCaps = ref([])
const editOrgId = ref(String(G.window.localStorage.getItem('current_org_id') || ''))
function editCall(method, url, body) {
  if (method === 'GET') return G.API.get(url)
  if (method === 'PUT') return G.API.put(url, body)
  if (method === 'POST') return G.API.post(url, body)
  if (method === 'PATCH') return G.API.patch(url, body)
  if (method === 'DEL') return G.API.del(url)
}
function editOrgNameOf(id) {
  const org = editOrgs.value.find(function (o) { return String(o.id) === String(id) })
  return (org && (org.name || org.slug)) || String(id || '')
}
function editScopeLabel(scope) {
  const value = String(scope || '')
  if (value.indexOf('/repo:') >= 0) {
    const left = value.split('/repo:')[0]
    const repo = value.split('/repo:')[1]
    const id = left.startsWith('org:') ? left.slice(4) : ''
    return t('scope_repo_label', { repo: repo, org: editOrgNameOf(id) })
  }
  if (value.startsWith('org:')) return t('scope_org_label', { org: editOrgNameOf(value.slice(4)) })
  if (value === 'platform') return t('scope_platform')
  return value || t('unknown_scope')
}
const {
  keyId: editKeyId, keyEditorOpen, keyRows, activeKeyRowUid, visibleKeyRows, keyOrgRepos,
  keyRowLabel, keyCapsFor, addKeyRow, selectAllKeyRow, saveKeyRow, removeKeyRow,
  loadKeySelection, editKey: openEditKeyState, isKeyCapDisabled, keyCapHint,
  changeKeyRowOrg, changeKeyRowKind, changeKeyRowRepo, keyCatalogRows, applyKeyCatalogLevel,
} = useKeyAdmin({
  API: G.API, orgId: editOrgId, tokens: keys, caps: editCaps, call: editCall, t: t, G: G,
  orgNameOf: editOrgNameOf, scopeLabel: editScopeLabel, setTab: function () {},
})
const { capName } = createPermissionLabels(en, t)
const editExpanded = reactive({})
const editingKey = computed(function () {
  return keys.value.find(function (k) { return String(k.id) === String(editKeyId.value) }) || null
})
function editCatalogCaps(row, catalog) {
  const codes = new Set(catalog.read.concat(catalog.write))
  return keyCapsFor(row).filter(function (cap) { return codes.has(cap.code) })
}
function toggleEditDetail(row, catalogId) {
  const k = row.uid + ':' + catalogId
  editExpanded[k] = !editExpanded[k]
}
function resetEditRowCatalog(row) {
  const defaults = { member: 'rw', orgAdmin: 'rw', audit: 'ro', codeReview: 'rw', automation: 'rw', repoConfig: 'rw', knowledgeScene: 'rw', danger: 'none' }
  keyCatalogRows(row).forEach(function (item) {
    const level = defaults[item.catalog.id] || 'none'
    const allowed = item.catalog.read.concat(item.catalog.write).filter(function (code) { return !isKeyCapDisabled(row, code) })
    row.capabilities = applyCatalogLevel(row.capabilities, item.catalog, level, allowed)
  })
}
async function ensureEditMeta() {
  if (editCaps.value.length && editOrgs.value.length) return
  const res = await Promise.all([
    G.API.get('/orgs').catch(function () { return { orgs: [] } }),
    G.API.get('/authz/capabilities').catch(function () { return { items: [] } }),
  ])
  const raw = (res[0] && (res[0].orgs || res[0].items)) || res[0] || []
  editOrgs.value = Array.isArray(raw) ? raw : []
  editCaps.value = (res[1] && res[1].items) || []
  if (!editOrgId.value && editOrgs.value.length) editOrgId.value = String(editOrgs.value[0].id)
}

function keyStatus(key) {
  if (key.status === 'expired') return 'expired'
  if (key.permission_status === 'ungranted') return 'ungranted'
  if (key.status === 'permanent') return 'active'
  const left = new Date(key.valid_until).getTime() - Date.now()
  if (Number.isFinite(left) && left > 0 && left <= 7 * DAY) return 'expiring'
  return 'active'
}
function statusLabel(code) {
  if (en()) return code === 'expired' ? 'Expired' : code === 'ungranted' ? 'Ungranted' : code === 'expiring' ? 'Expiring soon' : 'Active'
  return code === 'expired' ? '已过期' : code === 'ungranted' ? '未授权' : code === 'expiring' ? '即将过期' : '有效'
}
function dateParts(v) {
  const d = new Date(v)
  if (!v || Number.isNaN(d.getTime())) return { y: '', m: '', d: '' }
  const p = String(d.getFullYear()) + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0')
  return { y: d.getFullYear(), m: String(d.getMonth() + 1).padStart(2, '0'), d: String(d.getDate()).padStart(2, '0'), p }
}
function dateOnly(v) {
  const p = dateParts(v)
  return p.p || '—'
}
function fullTime(v) {
  if (!v) return '—'
  try { return (G.fmtLocalTime && G.fmtLocalTime(v)) || String(v) } catch (e) { return String(v) }
}
function relativeTime(v) {
  if (!v) return t('ux_key_never_used')
  const diff = Date.now() - new Date(v).getTime()
  if (!Number.isFinite(diff) || diff <= 0) return t('ux_key_just_now')
  const mins = Math.floor(diff / 60000)
  if (mins < 1) return t('ux_key_just_now')
  if (mins < 60) return t('ux_key_minutes_ago', { n: mins })
  const hours = Math.floor(mins / 60)
  if (hours < 24) return t('ux_key_hours_ago', { n: hours })
  const days = Math.floor(hours / 24)
  if (days < 30) return t('ux_key_days_ago', { n: days })
  return dateOnly(v)
}
function expiryText(key) {
  if (key.status === 'permanent' || !key.valid_until) return t('validity_forever')
  return dateOnly(key.valid_until)
}
function expiryRelative(key) {
  if (!key.valid_until || key.status === 'permanent' || key.status === 'expired' || key.permission_status === 'ungranted') return ''
  const diff = new Date(key.valid_until).getTime() - Date.now()
  if (!Number.isFinite(diff) || diff <= 0) return ''
  const days = Math.floor(diff / DAY)
  if (days >= 1) return t('ux_key_days_left', { n: days })
  return t('ux_key_hours_ago', { n: Math.max(1, Math.floor(diff / 3600000)) })
}
function expiryForecast(key) {
  if (!key.valid_until) return ''
  const left = new Date(key.valid_until).getTime() - Date.now()
  if (left <= 0) return 'danger'
  return left <= 7 * DAY ? 'warn' : ''
}

function summaryText() {
  const counts = { active: 0, expiring: 0, expired: 0, epxiring: 0, ungranted: 0 }
  keys.value.forEach(function (k) { counts[keyStatus(k)] = (counts[keyStatus(k)] || 0) + 1 })
  if (en()) {
    let text = keys.value.length + ' API keys'
    if (counts.active) text += ' · ' + counts.active + ' active'
    if (counts.expiring) text += ' · ' + counts.expiring + ' expiring soon'
    if (counts.expired) text += ' · ' + counts.expired + ' expired'
    if (counts.ungranted) text += ' · ' + counts.ungranted + ' ungranted'
    return text
  }
  let text = keys.value.length + ' 个 API Key'
  if (counts.active) text += ' · ' + counts.active + ' 个有效'
  if (counts.expiring) text += ' · ' + counts.expiring + ' 个即将过期'
  if (counts.expired) text += ' · ' + counts.expired + ' 个已过期'
  if (counts.ungranted) text += ' · ' + counts.ungranted + ' 个未授权'
  return text
}
function directoryTags(key) {
  const set = new Set()
  const ref = 'key:' + key.id
  bindings.value.forEach(function (b) {
    if (!b || b.subject_ref !== ref || b.status !== 'active' || !Array.isArray(b.capabilities)) return
    b.capabilities.forEach(function (c) { if (c && c.code) set.add(c.code) })
  })
  if (!set.size) return []
  return catalogSummaries(Array.from(set)).map(function (item) {
    const total = item.catalog.read.length + item.catalog.write.length
    return { id: item.catalog.id, state: item.state, label: catalogLabel(item.catalog, en()), level: levelLabel(item.state),
      title: en() ? item.selected + ' of ' + total + ' permissions' : item.selected + ' / ' + total + ' 个权限点' }
  })
}
function visibleFilter(key) {
  if (statusFilter.value !== 'all' && keyStatus(key) !== statusFilter.value) return false
  const q = query.value.toLowerCase()
  if (!q) return true
  const hay = [key.name || '', key.prefix || '']
    .concat(directoryTags(key).map(function (tag) { return tag.label + ' ' + tag.level }))
    .join(' ').toLowerCase()
  return hay.includes(q)
}
const visibleKeys = computed(function () { return keys.value.filter(visibleFilter) })

async function load() {
  loading.value = true
  error.value = ''
  try {
    const [kr, br] = await Promise.all([
      G.API.get('/settings/api-keys'),
      G.API.get('/authz/key-bindings').catch(function () { return { items: [] } }),
    ])
    let list = (kr && kr.keys) || kr || []
    if (!Array.isArray(list)) list = []
    keys.value = list
    bindings.value = (br && br.items) || []
  } catch (e) {
    error.value = (e && e.message) || t('load_failed')
  } finally {
    loading.value = false
  }
}

async function editKey(key) {
  if (!key || !key.id) return
  try { await ensureEditMeta() } catch (e) {}
  originalBodyOverflow = document.body.style.overflow
  document.body.style.overflow = 'hidden'
  openEditKeyState(key.id)
}
function closeKeyEditor() {
  keyEditorOpen.value = false
  document.body.style.overflow = originalBodyOverflow
}
async function saveEditRow(row) {
  await saveKeyRow(row)
  await load()
}
async function removeEditRow(row) {
  await removeKeyRow(row)
  await load()
}
function revokeKey(key) {
  G.app.showConfirm(
    t('revoke_key_confirm', { name: key.name }),
    function () {
      G.API.del('/settings/api-keys/' + key.id).then(function () {
        G.app.showToast(t('revoked'))
        load()
      }).catch(function (e) { G.app.showToast((e && e.message) || t('operation_failed')) })
    },
    { danger: true }
  )
}

const builder = reactive({ open: false, name: '', validity: '90', orgId: '', repoRef: '', orgs: [], repos: [], loading: false, busy: false, error: '', caps: [], levels: {}, expanded: {} })
const secret = reactive({ open: false, plaintext: '', name: '', granted: '' })
let originalBodyOverflow = ''

function recommendedCaps() {
  const out = []
  PERMISSION_CATALOGS.forEach(function (c) {
    if (c.defaultLevel === 'rw') out.push(...c.read, ...c.write)
    else if (c.defaultLevel === 'ro') out.push(...c.read)
  })
  return out
}
function resetCatalogs() { builder.caps = recommendedCaps(); builder.expanded = {} }
function currentRepo() {
  if (!builder.repoRef) return null
  const p = builder.repoRef.split('|')
  return builder.repos.find(function (r) { return r.orgId === p[0] && r.name === p[1] }) || null
}
const repoOptions = computed(function () {
  const names = {}
  builder.orgs.forEach(function (o) { names[o.id] = o.name })
  return builder.repos.filter(function (r) { return !builder.orgId || r.orgId === builder.orgId })
    .map(function (r) { return { ref: r.orgId + '|' + r.name, label: builder.orgId ? r.name : (names[r.orgId] || r.orgId) + ' / ' + r.name } })
})
const applicableCatalogs = computed(function () {
  return PERMISSION_CATALOGS.filter(function (c) { return !builder.repoRef || c.domain === 'repo' }).map(function (c) {
    return {
      ...c,
      label: catalogLabel(c, en()),
      desc: c.desc ? c.desc[en() ? 1 : 0] : '',
    }
  })
})
function setCatalogLevel(catalog, level) {
  if (!catalogLevelAllowed(catalog, level)) return
  builder.caps = applyCatalogLevel(builder.caps, catalog, level, catalog.read.concat(catalog.write))
}
function toggleCap(code) {
  const i = builder.caps.indexOf(code)
  if (i >= 0) builder.caps.splice(i, 1)
  else builder.caps.push(code)
}
function toggleDetail(id) { builder.expanded[id] = !builder.expanded[id] }
function scopePreview() {
  const repo = currentRepo()
  if (repo) {
    const org = builder.orgs.find(function (o) { return o.id === repo.orgId })
    return t('ux_scope_repo_value', { repo: repo.name, org: org ? org.name : repo.orgId })
  }
  if (builder.orgId) {
    const org = builder.orgs.find(function (o) { return o.id === builder.orgId })
    return t('ux_scope_org_value', { org: org ? org.name : builder.orgId, repos: builder.repos.filter(function (r) { return r.orgId === builder.orgId }).length })
  }
  return t('ux_scope_default_value', { orgs: builder.orgs.length, repos: builder.repos.length })
}
function scopeNote() {
  const repo = currentRepo()
  if (repo) return t('ux_scope_repo_note')
  if (builder.orgId) return t('ux_scope_org_note')
  return t('ux_scope_default_note')
}

async function loadBuilderScopes() {
  builder.loading = true
  builder.error = ''
  try {
    const od = await G.API.get('/orgs')
    const orgs = Array.isArray(od) ? od : (od && (od.orgs || od.items)) || []
    const repos = []
    await Promise.all(orgs.map(async function (org) {
      try {
        const rd = await G.API.get('/authz/repos?org_id=' + encodeURIComponent(org.id))
        const items = (rd && (rd.items || rd.repos)) || []
        items.forEach(function (r) {
          const name = r.name || r.repo_name || r.full_name || ''
          if (name) repos.push({ orgId: String(org.id), name: name })
        })
      } catch (e) {}
    }))
    builder.orgs = orgs.map(function (o) { return { id: String(o.id), name: o.name || o.slug || String(o.id) } })
    builder.repos = repos
  } catch (e) {
    builder.error = (e && e.message) || t('operation_failed')
  } finally { builder.loading = false }
}

function openCreate() {
  builder.open = true
  builder.name = ''
  builder.validity = '90'
  builder.orgId = ''
  builder.repoRef = ''
  builder.orgs = []
  builder.repos = []
  builder.error = ''
  builder.busy = false
  builder.caps = recommendedCaps()
  builder.expanded = {}
  originalBodyOverflow = document.body.style.overflow
  document.body.style.overflow = 'hidden'
  loadBuilderScopes()
  nextTick(function () {
    const el = document.getElementById('akBuilderName')
    if (el) el.focus({ preventScroll: true })
  })
}
function closeBuilder() {
  if (builder.busy) return
  builder.open = false
  document.body.style.overflow = originalBodyOverflow
}
function onOrgChange() {
  if (!builder.repoRef) return
  const repo = currentRepo()
  if (!repo || repo.orgId !== builder.orgId) builder.repoRef = ''
}
function onRepoChange() {
  if (!builder.repoRef) return
  builder.orgId = builder.repoRef.split('|')[0]
}

const builderIssue = computed(function () {
  if (!builder.name) return true
  if (!applicableCatalogs.value.some(function (c) { return catalogState(builder.caps, c) !== 'none' })) return true
  return false
})
const canSubmit = computed(function () { return !builder.loading && !builderIssue.value })
const footerSummary = computed(function () {
  if (!builder.name) return t('ux_fill_name')
  const active = applicableCatalogs.value.filter(function (c) { return catalogState(builder.caps, c) !== 'none' })
  if (!active.length) return t('ux_enable_one_catalog')
  const allowed = applicableCatalogs.value.flatMap(function (catalog) { return catalog.read.concat(catalog.write) })
  const picked = builder.caps.filter(function (c) { return allowed.includes(c) }).length
  return scopePreview() + ' · ' + active.length + ' ' + t('ux_dirs_unit') + ' / ' + picked + ' ' + t('ux_points_unit')
})
const builderExpiresAt = computed(function () { return new Date(Date.now() + Number(builder.validity) * DAY).toISOString() })

function buildGrants() {
  const applicable = applicableCatalogs.value
  const orgCaps = []
  const repoCaps = []
  applicable.forEach(function (c) {
    c.read.concat(c.write).forEach(function (code) {
      const domain = capabilityDomainOf(code)
      if (domain === 'org') orgCaps.push(code)
      else if (domain === 'repo') repoCaps.push(code)
    })
  })
  const allowedOrg = orgCaps.filter(function (c) { return builder.caps.includes(c) })
  const allowedRepo = repoCaps.filter(function (c) { return builder.caps.includes(c) })
  const grants = []
  const repo = currentRepo()
  let orgs = []
  let repos = []
  if (repo) {
    repos = [repo]
  } else if (builder.orgId) {
    orgs = builder.orgs.filter(function (o) { return o.id === builder.orgId })
    repos = builder.repos.filter(function (r) { return r.orgId === builder.orgId })
  } else {
    orgs = builder.orgs
    repos = builder.repos
  }
  if (allowedOrg.length) orgs.forEach(function (o) { grants.push({ org_id: o.id, scope: 'org:' + o.id, capabilities: [...new Set(allowedOrg)] }) })
  if (allowedRepo.length) repos.forEach(function (r) { grants.push({ org_id: r.orgId, scope: 'org:' + r.orgId + '/repo:' + r.name, capabilities: [...new Set(allowedRepo)] }) })
  return grants
}

function submitBuilder() {
  if (!canSubmit.value || builder.busy) return
  builder.busy = true
  builder.error = ''
  const name = builder.name.trim()
  const payload = { name: name, valid_until: builderExpiresAt.value, grants: buildGrants() }
  G.API.post('/settings/api-keys', payload).then(function (d) {
    builder.busy = false
    builder.open = false
    document.body.style.overflow = originalBodyOverflow
    secret.plaintext = d.plaintext || d.key || ''
    secret.name = d.name || name
    secret.granted = t('permission_key_granted', { count: d.grant_count || 0 })
    secret.open = true
    load()
  }).catch(function (e) {
    builder.busy = false
    builder.error = (e && e.message) || t('operation_failed')
  })
}
function copySecret() {
  const value = secret.plaintext
  if (G.window && G.window.navigator && G.window.navigator.clipboard) {
    G.window.navigator.clipboard.writeText(value).then(function () { G.app.showToast(t('copied')) }).catch(function () { G.app.showToast(t('operation_failed')) })
  }
}
function onKeydown(e) {
  if (e.key === 'Escape') {
    if (secret.open) secret.open = false
    else if (builder.open) closeBuilder()
    else if (keyEditorOpen.value) closeKeyEditor()
  }
  if (builder.open && e.key === 'Enter' && e.target && e.target.id === 'akBuilderName' && canSubmit.value) submitBuilder()
}
onMounted(function () {
  document.addEventListener('keydown', onKeydown)
  load()
})
onBeforeUnmount(function () {
  document.removeEventListener('keydown', onKeydown)
  if (builder.open || keyEditorOpen.value) document.body.style.overflow = originalBodyOverflow
})
</script>

<style scoped src="./permissions/redesign/base.css"></style>
<style scoped src="./permissions/redesign/v2.css"></style>
<style scoped>
.keys-redesign {
  --surf: #fff;
  --bg: #f5f5f7;
  --bg-soft: #f7f7f8;
  --hov: #ececee;
  --line: #ececee;
  --line2: #e3e3e7;
  --ink: #1d1d1f;
  --ink2: #6e6e73;
  --ink3: #86868b;
  --blue: #0071e3;
  --green: #32a852;
  --green-ink: #1f8a3b;
  --green-bg: #e6f6ec;
  --orange: #d6870c;
  --orange-ink: #a65f00;
  --orange-bg: #fff4e3;
  --red: #e0392f;
  --red-ink: #c53030;
  --red-bg: #fdecec;
  --purple-ink: #8b3fbf;
  --purple-bg: #f6ecfc;
  --info-ink: #1d5db3;
  --info-bg: #e8f1fd;
  --font: -apple-system, "huaweisans", "Helvetica Neue", Helvetica, Arial, "PingFang SC", "Microsoft YaHei", sans-serif;
  --mono: ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace;
  color: var(--ink);
  font-family: var(--font);
  font-size: 14px;
  line-height: 1.55;
  width: 100%;
  max-width: 780px;
}
.keys-redesign .keys-symbols { position: absolute; width: 0; height: 0; overflow: hidden; }
.keys-redesign.overlay, .keys-redesign.modal-overlay { max-width: none; width: 100%; z-index: 2000; }
.keys-redesign.modal-overlay { z-index: 2100; }
.keys-redesign .keys-list { gap: 10px; }
.keys-redesign .api-key-card .key-catalog,
.keys-redesign .api-key-card .catalog-empty { width: 100%; }
.keys-redesign .api-key-card .status { white-space: nowrap; }
.keys-redesign .api-key-card .key-meta-item .scope-text { overflow-wrap: anywhere; white-space: normal; }
.keys-redesign .drawer .field-label { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.keys-redesign .drawer .field-label small { color: var(--ink3); font-size: 11px; font-weight: 400; }
.keys-redesign .drawer .catalog-controls { display: flex; align-items: center; gap: 5px; flex: none; }
.keys-redesign .drawer .catalog-detail { grid-column: 1 / -1; margin-top: 6px; display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 2px 10px; }
.keys-redesign .drawer .catalog-row { flex-wrap: wrap; }
.keys-redesign .drawer .catalog-name-line { display: flex; align-items: center; gap: 6px; }
.keys-redesign .drawer .cap-option { display: flex; align-items: flex-start; gap: 6px; font-size: 11.5px; padding: 3px 0; }
.keys-redesign .drawer .cap-option input { margin-top: 2px; }
.keys-redesign .drawer .cap-option code { color: var(--ink3); font-family: var(--mono); font-size: 10.5px; }
.keys-redesign .drawer .catalog-detail-btn { font-size: 11px; color: var(--ink2); padding: 3px 4px; }
.keys-redesign .empty-state { display: flex; flex-direction: column; align-items: center; gap: 4px; padding: 38px 20px; border: 1px solid #e7e7e7; border-radius: 14px; color: var(--ink3); }
.keys-redesign .empty-state b { color: var(--ink2); font-weight: 500; font-size: 12px; }
.keys-redesign .empty-state svg { width: 22px; height: 22px; }
@media (max-width: 767px) {
  .keys-redesign .keys-toolbar .search-box { width: 100%; flex: 1 1 100%; }
}

.keys-redesign .drawer .perm-actions { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 10px; }
.keys-redesign .drawer .scope-box .catalog-head { margin-top: 12px; }
.keys-redesign .drawer .catalog-custom { color: var(--orange-ink); font-size: 11px; margin-left: 5px; }
.keys-redesign .drawer .edit-target { display: flex; align-items: center; gap: 11px; margin-bottom: 16px; padding: 11px 12px; border: 1px solid var(--line); border-radius: 12px; background: var(--bg-soft); }
.keys-redesign .drawer .edit-target .key-name-texts { flex: 1; min-width: 0; }
.keys-redesign .drawer .edit-target .key-name { font-weight: 650; }
.keys-redesign .drawer .edit-target .key-prefix { color: var(--ink3); font-family: var(--mono); font-size: 10.5px; }
.keys-redesign .drawer .field { margin-bottom: 12px; }
.keys-redesign .drawer .field .select { width: 100%; }
</style>
