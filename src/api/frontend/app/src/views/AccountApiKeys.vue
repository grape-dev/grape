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
                  <button v-for="value in validityPresetDays" :key="value" class="seg-btn" :class="{ 'is-active': builder.validity === value }"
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
              <button class="text-btn" type="button" @click="clearCatalogs">{{ t('clear_selection') }}</button>
            </div>
            <p class="catalog-hint">{{ t('ux_catalog_hint') }}</p>
            <div class="catalog-list">
              <div v-for="catalog in applicableCatalogs" :key="catalog.id" class="catalog-row" :class="{ 'is-inactive': catalogState(builder.caps, catalog) === 'none' }">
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
  catalogDesc,
  catalogLabel,
  catalogLevelAllowed,
  catalogLevelLabel,
  catalogSummaries,
  catalogState,
  catalogSelectedCount,
} from './permissions/permissionCatalog.js'
import { DAY_MS, API_KEY_DEFAULT_TTL_DAYS, API_KEY_TTL_PRESET_DAYS } from './permissions/apiKeyPolicy.js'
import {
  apiKeyStatusCode,
  apiKeyStatusLabel,
  apiKeySummaryText,
  dateOnly as dateOnlyText,
  fullTime as fullTimeText,
  relativeTime as relativeTimeText,
  expiryText as expiryTextOf,
  expiryRelative as expiryRelativeOf,
  expiryForecast as expiryForecastOf,
} from './permissions/keyDisplay.js'
import { createPermissionLabels } from './permissions/helpers.js'

const G = globalThis
function t(key, params) {
  const full = 'app.account.' + key
  const v = G.I18N.t(full, params)
  if (v && v !== full) return v
  const permissionKey = 'permissions.' + key
  const p = G.I18N.t(permissionKey, params)
  return p && p !== permissionKey ? p : key
}
function levelLabel(level) { return catalogLevelLabel(level, t) }
function levelAllowed(catalog, level) { return catalogLevelAllowed(catalog, level) }
function capLabel(code) {
  const key = 'cap_label_' + String(code || '').replace(/\./g, '_')
  const value = t(key)
  return value && value !== key ? value : code
}
const validityPresetDays = API_KEY_TTL_PRESET_DAYS

const keys = ref([])
const bindings = ref([])
const loading = ref(true)
const error = ref('')
const query = ref('')
const statusFilter = ref('all')
const { capName } = createPermissionLabels(function () { return (G.I18N && G.I18N.getLang && G.I18N.getLang()) === 'en' }, t)

function keyStatus(key) { return apiKeyStatusCode(key) }
function statusLabel(code) { return apiKeyStatusLabel(code, t) }
const dateOnly = (v) => dateOnlyText(v)
const fullTime = (v) => fullTimeText(v, G)
const relativeTime = (v) => relativeTimeText(v, t, G)
const expiryText = (key) => expiryTextOf(key, t)
const expiryRelative = (key) => expiryRelativeOf(key, t)
const expiryForecast = (key) => expiryForecastOf(key)
function summaryText() { return apiKeySummaryText(keys.value, t) }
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
    return {
      id: item.catalog.id,
      state: item.state,
      label: catalogLabel(item.catalog, t),
      level: levelLabel(item.state),
      title: t('catalog_selected_total', { selected: item.selected, total: total }),
    }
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
      G.API.get('/authz/key-bindings'),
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

const builder = reactive({ open: false, name: '', validity: String(API_KEY_DEFAULT_TTL_DAYS), orgId: '', repoRef: '', orgs: [], repos: [], loading: false, busy: false, error: '', caps: [], levels: {}, expanded: {} })
const secret = reactive({ open: false, plaintext: '', name: '', granted: '' })
let originalBodyOverflow = ''

function clearCatalogs() { builder.caps = []; builder.expanded = {} }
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
      label: catalogLabel(c, t),
      desc: catalogDesc(c, t),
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
      const rd = await G.API.get('/authz/repos?org_id=' + encodeURIComponent(org.id))
      const items = (rd && (rd.items || rd.repos)) || []
      items.forEach(function (r) {
        const name = r.name || r.repo_name || r.full_name || ''
        if (name) repos.push({ orgId: String(org.id), name: name })
      })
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
  builder.validity = String(API_KEY_DEFAULT_TTL_DAYS)
  builder.orgId = ''
  builder.repoRef = ''
  builder.orgs = []
  builder.repos = []
  builder.error = ''
  builder.busy = false
  builder.caps = []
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
const builderExpiresAt = computed(function () { return new Date(Date.now() + Number(builder.validity) * DAY_MS).toISOString() })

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
  }
  if (builder.open && e.key === 'Enter' && e.target && e.target.id === 'akBuilderName' && canSubmit.value) submitBuilder()
}
onMounted(function () {
  document.addEventListener('keydown', onKeydown)
  load()
})
onBeforeUnmount(function () {
  document.removeEventListener('keydown', onKeydown)
  if (builder.open) document.body.style.overflow = originalBodyOverflow
})
</script>

<style scoped src="./permissions/redesign/base.css"></style>
<style scoped src="./permissions/redesign/v2.css"></style>
<style scoped>
.keys-redesign {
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
.keys-redesign .empty-state { display: flex; flex-direction: column; align-items: center; gap: 4px; padding: 38px 20px; border: 1px solid var(--line2); border-radius: 14px; color: var(--ink3); }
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
