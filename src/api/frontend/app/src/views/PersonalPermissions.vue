<template>
  <div class="perm-v2">
    <svg class="pp-symbols" aria-hidden="true">
      <symbol id="pp-key" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="7.5" cy="15.5" r="4.5"/><path d="m11 12 9-9m-3 0 3 3m-6 3 2 2"/></symbol>
      <symbol id="pp-clock" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></symbol>
      <symbol id="pp-edit" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L8 18l-4 1 1-4z"/></symbol>
      <symbol id="pp-x" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M6 6l12 12M18 6 6 18"/></symbol>
      <symbol id="pp-shield" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/></symbol>
      <symbol id="pp-check" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m5 12 4.5 4.5L19 6.5"/></symbol>
      <symbol id="pp-warn" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M10.3 3.8 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.8a2 2 0 0 0-3.4 0z"/><path d="M12 9v4M12 17h.01"/></symbol>
    </svg>

    <div class="settings-page-head perm-page-head">
      <div>
        <h1>{{ t('title') }}</h1>
        <p class="page-sub">{{ t('ux_page_sub') }}</p>
      </div>
      <button class="btn btn-secondary" type="button" @click="goAccount">← {{ t('ux_back_account') }}</button>
    </div>

    <div class="settings-shell perm-shell">
      <div class="perm-top">
        <div class="segmented" role="tablist">
          <button class="seg-btn is-active" type="button" role="tab" aria-selected="true">{{ t('personal') }}</button>
          <button class="seg-btn" type="button" role="tab" aria-selected="false" :disabled="isPersonalSpace" @click="goOrg">{{ t('org') }}</button>
        </div>
      </div>
      <p v-if="isPersonalSpace" class="drawer-section-hint personal-org-hint">{{ t('personal_space_org_note') }}</p>

      <section aria-label="personal API keys">
        <div class="perm-panel-head">
          <div>
            <h2>API Key</h2>
            <p>{{ summaryText() }}</p>
          </div>
        </div>
        <div v-if="loading" class="empty-state">
          <b>{{ t('loading') }}</b>
        </div>
        <div v-else-if="error" class="empty-state">
          <svg aria-hidden="true"><use href="#pp-warn"></use></svg>
          <b>{{ error }}</b>
        </div>
        <div v-else-if="!tokens.length" class="empty-state">
          <b>{{ t('ungranted') }}</b>
        </div>
        <div v-else class="perm-key-list">
          <article v-for="key in tokens" :key="key.id" class="api-key-card" tabindex="0" :aria-label="key.name">
            <div class="api-key-top">
              <div class="key-ident">
                <span class="type-icon"><svg aria-hidden="true"><use href="#pp-key"></use></svg></span>
                <div>
                  <div class="key-card-name-row">
                    <h3 class="key-card-name">{{ key.name || t('unnamed') }}</h3>
                    <span v-if="apiKeyStatus(key)" class="status" :class="apiKeyStatus(key).code"><span class="status-dot"></span>{{ apiKeyStatus(key).label }}</span>
                  </div>
                  <div class="key-card-prefix">{{ key.prefix || ('grape_••••' + String(key.id).slice(-4)) }}</div>
                </div>
              </div>
              <div class="key-card-actions">
                <button class="btn btn-secondary btn-xs" type="button" @click="editKey(key.id)">
                  <svg aria-hidden="true"><use href="#pp-edit"></use></svg>
                  {{ key.permission_status === 'ungranted' ? t('permission_configure') : t('ux_key_edit_access') }}
                </button>
              </div>
            </div>

            <div v-if="catalogSummary(key.id).length" class="key-catalog">
              <span v-for="tag in catalogSummary(key.id)" :key="tag.id" class="catalog-tag" :class="tag.state" :title="tag.title">
                {{ tag.label }}：<span class="lvl">{{ tag.level }}</span>
              </span>
            </div>
            <div v-else class="catalog-empty">
              <svg aria-hidden="true"><use href="#pp-warn"></use></svg>
              {{ t('permission_key_ungranted') }}
              <button class="inline-link" type="button" @click="editKey(key.id)">{{ t('permission_configure') }}</button>
            </div>

            <div class="key-meta">
              <span class="key-meta-item" :title="fullTime(key.created_at)">
                <svg aria-hidden="true"><use href="#pp-clock"></use></svg>
                <span class="meta-label">{{ t('ux_created') }}</span><span>{{ dateOnly(key.created_at) }}</span>
              </span>
              <span class="key-meta-item" :title="key.valid_until ? fullTime(key.valid_until) : t('validity_forever')">
                <svg aria-hidden="true"><use href="#pp-clock"></use></svg>
                <span class="meta-label">{{ t('ux_valid_until') }}</span>
                <span class="meta-strong">{{ expiryText(key) }}</span>
                <span v-if="expiryRelative(key)" class="meta-rel" :class="expiryForecast(key)">{{ expiryRelative(key) }}</span>
              </span>
              <span class="key-meta-item" :title="key.last_used_at ? fullTime(key.last_used_at) : t('ux_key_never_used')">
                <svg aria-hidden="true"><use href="#pp-clock"></use></svg>
                <span class="meta-label">{{ t('ux_recently_used') }}</span><span>{{ relativeTime(key.last_used_at) }}</span>
              </span>
              <span class="key-meta-item">
                <svg aria-hidden="true"><use href="#pp-shield"></use></svg>
                <span class="meta-label">{{ t('ux_scope') }}</span>
                <span class="scope-text">{{ key.permission_status === 'ungranted' ? t('ux_key_ungranted') : t('ux_key_granted_scopes', { n: key.grant_count || 0 }) }}</span>
              </span>
            </div>
          </article>
        </div>
      </section>
    </div>

    <Teleport to="body">
      <div v-if="keyEditorOpen" class="overlay perm-v2" @click.self="closeEditor">
        <div class="overlay-mask"></div>
        <aside class="drawer" role="dialog" aria-modal="true" aria-labelledby="ppDrawerTitle">
          <div class="drawer-head">
            <div>
              <h2 id="ppDrawerTitle" class="drawer-title">{{ t('ux_edit_title') }}</h2>
            </div>
            <button class="icon-btn" type="button" :aria-label="t('close')" @click="closeEditor">
              <svg aria-hidden="true"><use href="#pp-x"></use></svg>
            </button>
          </div>
          <div class="drawer-body">
            <div v-if="editingKey" class="edit-target">
              <span class="type-icon"><svg aria-hidden="true"><use href="#pp-key"></use></svg></span>
              <div class="key-name-texts">
                <div class="key-name">{{ editingKey.name }}</div>
                <div class="key-prefix">{{ editingKey.prefix }}</div>
              </div>
              <span v-if="apiKeyStatus(editingKey)" class="status" :class="apiKeyStatus(editingKey).code"><span class="status-dot"></span>{{ apiKeyStatus(editingKey).label }}</span>
            </div>
            <div class="field">
              <label class="field-label" for="ppKeySelect">{{ t('key') }}</label>
              <select id="ppKeySelect" v-model="keyId" class="select" @change="loadKeySelection">
                <option v-for="key in tokens" :key="key.id" :value="String(key.id)">{{ key.name || t('unnamed') }}</option>
              </select>
            </div>

            <div class="drawer-section-title-row">
              <h3 class="drawer-section-title">{{ t('ux_scope') }}<span class="optional-tag">{{ t('ux_optional') }}</span></h3>
            </div>
            <p class="drawer-section-hint">{{ t('ux_edit_scope_hint') }}</p>

            <div v-if="keyRows.length > 1" class="field">
              <label class="field-label" for="ppEditScopePicker">{{ t('ux_scope') }}</label>
              <select id="ppEditScopePicker" v-model="activeKeyRowUid" class="select">
                <option v-for="row in keyRows" :key="row.uid" :value="row.uid">{{ keyRowLabel(row) }}</option>
              </select>
            </div>
            <div v-for="row in visibleKeyRows" :key="row.uid" class="scope-box">
              <div class="scope-grid">
                <div class="field">
                  <label class="field-label">{{ t('organization') }}</label>
                  <select v-model="row.org_id" class="select" @change="changeKeyRowOrg(row)">
                    <option v-for="org in orgs" :key="org.id" :value="org.id">{{ org.name || org.slug || org.id }}</option>
                  </select>
                </div>
                <div class="field">
                  <label class="field-label">{{ t('scope_short') }}</label>
                  <select v-model="row.kind" class="select" @change="changeKeyRowKind(row)">
                    <option value="org">{{ t('org_level') }}</option>
                    <option value="repo">{{ t('repo_level') }}</option>
                  </select>
                  <select v-if="row.kind === 'repo'" v-model="row.repo" class="select" style="margin-top:6px" @change="changeKeyRowRepo(row)">
                    <option value="">{{ t('select_repo') }}</option>
                    <option value="__all__">{{ t('all_repos') }}</option>
                    <option v-for="repo in keyOrgRepos[row.org_id] || []" :key="repo" :value="repo">{{ repo }}</option>
                  </select>
                </div>
              </div>
              <div class="scope-preview">
                <svg aria-hidden="true"><use href="#pp-shield"></use></svg>
                <div><b>{{ keyRowLabel(row) }}</b></div>
              </div>

              <div class="catalog-head">
                <h3>{{ t('permission_directory') }}</h3>
                <button class="text-btn" type="button" @click="resetRowCatalog(row)">{{ t('ux_restore_recommended') }}</button>
              </div>
              <div class="catalog-list">
                <div v-for="item in keyCatalogRows(row)" :key="item.catalog.id" class="catalog-row" :class="{ 'is-inactive': item.state === 'none' }">
                  <div class="catalog-info">
                    <div class="catalog-name-line">
                      <span class="catalog-name">{{ item.label }}</span>
                      <span v-if="item.state === 'custom'" class="catalog-custom">{{ t('catalog_custom', { n: item.selected }) }}</span>
                    </div>
                  </div>
                  <div class="catalog-controls">
                    <div class="segmented tiny" role="group" :aria-label="item.label">
                      <button v-for="opt in item.options" :key="opt.level" class="seg-btn" :class="{ 'is-active': item.state === opt.level }"
                        type="button" :disabled="!opt.allowed" :aria-pressed="item.state === opt.level"
                        @click="applyKeyCatalogLevel(row, item.catalog.id, opt.level)">{{ opt.label }}</button>
                    </div>
                    <button class="catalog-detail-btn" type="button" :aria-expanded="!!expanded[row.uid + ':' + item.catalog.id]"
                      @click="toggleDetail(row, item.catalog.id)">{{ expanded[row.uid + ':' + item.catalog.id] ? t('ux_collapse') : t('ux_details') }}</button>
                  </div>
                  <div v-if="expanded[row.uid + ':' + item.catalog.id]" class="catalog-detail">
                    <label v-for="cap in catalogCaps(row, item.catalog)" :key="cap.code" class="cap-option" :class="{ 'is-disabled': isKeyCapDisabled(row, cap.code) }">
                      <input type="checkbox" :value="cap.code" v-model="row.capabilities" :disabled="isKeyCapDisabled(row, cap.code)" :title="keyCapHint(row, cap.code)">
                      <span class="cap-check"><svg aria-hidden="true"><use href="#pp-check"></use></svg></span>
                      <span>{{ capName(cap) }} <code>{{ cap.code }}</code></span>
                    </label>
                  </div>
                </div>
              </div>
              <div class="perm-actions">
                <button class="btn btn-primary btn-xs" type="button" @click="saveKeyRow(row)">{{ t('save_scope') }}</button>
                <button class="btn btn-secondary btn-xs" type="button" @click="selectAllKeyRow(row)">{{ t('select_all') }}</button>
                <button class="btn btn-secondary btn-xs" type="button" @click="row.capabilities = []">{{ t('clear_selection') }}</button>
                <button class="btn btn-secondary btn-xs" type="button" @click="removeKeyRow(row)">{{ t('remove_scope') }}</button>
              </div>
            </div>

            <button class="btn btn-secondary" type="button" @click="addKeyRow">{{ t('add_scope') }}</button>
          </div>
          <div class="drawer-foot">
            <div class="foot-summary">{{ t('ux_save_scope_hint') }}</div>
            <div class="foot-actions">
              <button class="btn btn-secondary" type="button" @click="closeEditor">{{ t('cancel') }}</button>
            </div>
          </div>
        </aside>
      </div>
    </Teleport>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, reactive } from 'vue'
import { createPermissionLabels } from './permissions/helpers.js'
import { useKeyAdmin } from './permissions/useKeyAdmin.js'
import { applyCatalogLevel, catalogLevelAllowed, catalogSummaries, catalogLabel, catalogLevelLabel, catalogState } from './permissions/permissionCatalog.js'

const G = globalThis
const API = G.API
const props = defineProps({ initialTab: { type: String, default: 'personal' } })
function t(key, params) {
  const full = 'permissions.' + key
  const v = G.I18N.t(full, params)
  if (v && v !== full) return v
  const accountKey = 'app.account.' + key
  const a = G.I18N.t(accountKey, params)
  return a && a !== accountKey ? a : key
}
function isEn() { return G.I18N.getLang && G.I18N.getLang() === 'en' }
const { capName } = createPermissionLabels(isEn, t)
const loading = ref(true)
const error = ref('')
const tokens = ref([])
const caps = ref([])
const orgs = ref([])
const orgId = ref(G.window.localStorage.getItem('current_org_id') || '')
const isPersonalSpace = computed(function () {
  const org = orgs.value.find(function (o) { return String(o.id) === String(orgId.value) })
  return !!(org && (org.is_personal || org.kind === 'personal'))
})
const expanded = reactive({})

function ac(key, params) { return G.I18N.t('app.account.' + key, params) }
function tAny(key, params) {
  const full = 'app.account.' + key
  const v = G.I18N.t(full, params)
  return v && v !== full ? v : t(key, params)
}

const DAY = 86400000
function apiKeyStatus(key) {
  if (!key || key.permission_status === undefined) return null
  if (key.status === 'expired') return { code: 'expired', label: ac('expired') }
  if (key.permission_status === 'ungranted') return { code: 'ungranted', label: ac('ux_key_ungranted') }
  if (key.status === 'permanent') return { code: 'active', label: ac('ux_key_active') }
  const left = new Date(key.valid_until).getTime() - Date.now()
  if (Number.isFinite(left) && left > 0 && left <= 7 * DAY) return { code: 'expiring', label: ac('ux_key_expiring') }
  return { code: 'active', label: ac('ux_key_active') }
}
function fullTime(v) {
  if (!v) return '—'
  try { return (G.fmtLocalTime && G.fmtLocalTime(v)) || String(v) } catch (e) { return String(v) }
}
function expiryRelative(key) {
  if (!key.valid_until || key.status === 'permanent' || key.status === 'expired' || key.permission_status === 'ungranted') return ''
  const diff = new Date(key.valid_until).getTime() - Date.now()
  if (!Number.isFinite(diff) || diff <= 0) return ''
  const days = Math.floor(diff / DAY)
  if (days >= 1) return ac('ux_key_days_left', { n: days })
  return ac('ux_key_hours_ago', { n: Math.max(1, Math.floor(diff / 3600000)) })
}
function expiryForecast(key) {
  if (!key.valid_until) return ''
  const left = new Date(key.valid_until).getTime() - Date.now()
  if (left <= 0) return 'danger'
  return left <= 7 * DAY ? 'warn' : ''
}
function dateOnly(v) {
  if (!v) return '—'
  const d = new Date(v)
  if (Number.isNaN(d.getTime())) return String(v)
  return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0')
}
function relativeTime(v) {
  if (!v) return ac('ux_key_never_used')
  const diff = Date.now() - new Date(v).getTime()
  if (!Number.isFinite(diff) || diff <= 0) return ac('ux_key_just_now')
  const mins = Math.floor(diff / 60000)
  if (mins < 1) return ac('ux_key_just_now')
  if (mins < 60) return ac('ux_key_minutes_ago', { n: mins })
  const hours = Math.floor(mins / 60)
  if (hours < 24) return ac('ux_key_hours_ago', { n: hours })
  const days = Math.floor(hours / 24)
  if (days < 30) return ac('ux_key_days_ago', { n: days })
  return dateOnly(v)
}
function expiryText(key) {
  if (key && key.status === 'permanent') return ac('validity_forever')
  return key && key.valid_until ? dateOnly(key.valid_until) : '—'
}
function summaryText() {
  const counts = { active: 0, expiring: 0, expired: 0, expired: 0, ungranted: 0 }
  tokens.value.forEach(function (k) { const s = apiKeyStatus(k); if (s) counts[s.code] = (counts[s.code] || 0) + 1 })
  if (isEn()) {
    let text = tokens.value.length + ' API keys'
    if (counts.active) text += ' · ' + counts.active + ' active'
    if (counts.expiring) text += ' · ' + counts.expiring + ' expiring soon'
    if (counts.expired) text += ' · ' + counts.expired + ' expired'
    if (counts.ungranted) text += ' · ' + counts.ungranted + ' ungranted'
    return text
  }
  let text = tokens.value.length + ' 个 API Key'
  if (counts.active) text += ' · ' + counts.active + ' 个有效'
  if (counts.expiring) text += ' · ' + counts.expiring + ' 个即将过期'
  if (counts.expired) text += ' · ' + counts.expired + ' 个已过期'
  if (counts.ungranted) text += ' · ' + counts.ungranted + ' 个未授权'
  return text
}
function scopeLabel(scope) {
  const s = String(scope || '')
  if (s.indexOf('/repo:') >= 0) {
    const left = s.split('/repo:')[0]
    const repo = s.split('/repo:')[1]
    const id = left.startsWith('org:') ? left.slice(4) : ''
    return t('scope_repo_label', { repo: repo, org: orgNameOf(id) })
  }
  if (s.startsWith('org:')) return t('scope_org_label', { org: orgNameOf(s.slice(4)) })
  if (s === 'platform') return t('scope_platform')
  return s || t('unknown_scope')
}
function orgNameOf(id) {
  const org = orgs.value.find(function (o) { return String(o.id) === String(id) })
  return (org && (org.name || org.slug)) || String(id || '')
}
function setTab(name) { if (name === 'org') goOrg() }
async function call(method, url, body) {
  if (method === 'GET') return API.get(url)
  if (method === 'POST') return API.post(url, body)
  if (method === 'PUT') return API.put(url, body)
  if (method === 'PATCH') return API.patch(url, body)
  if (method === 'DEL') return API.del(url)
}
const {
  keyId, keyEditorOpen, keyRows, activeKeyRowUid, visibleKeyRows, keyOrgRepos, keyScopes, loadKeyScopes, editKey: editKeySelection,
  keyRowScope, keyRowLabel, keyCapsFor, addKeyRow, selectAllKeyRow, saveKeyRow, removeKeyRow,
  changeKeyRowOrg, changeKeyRowKind, changeKeyRowRepo, isKeyCapDisabled, keyCapHint,
  loadKeySelection, keyCatalogRows, applyKeyCatalogLevel, keyCatalogSummary,
} = useKeyAdmin({ API, orgId, tokens, caps, call, t, G, orgNameOf, scopeLabel, setTab })

function catalogSummary(id) { return keyCatalogSummary(id) }
function catalogCaps(row, catalog) {
  const codes = new Set(catalog.read.concat(catalog.write))
  return keyCapsFor(row).filter(function (cap) { return codes.has(cap.code) })
}
function toggleDetail(row, catalogId) {
  const key = row.uid + ':' + catalogId
  expanded[key] = !expanded[key]
}
function resetRowCatalog(row) {
  const defaultCode = { member: 'rw', orgAdmin: 'rw', audit: 'ro', codeReview: 'rw', automation: 'rw', repoConfig: 'rw', knowledgeScene: 'rw', danger: 'none' }
  const applicable = keyCatalogRows(row)
  applicable.forEach(function (item) {
    const level = defaultCode[item.catalog.id] || 'none'
    const allowed = item.catalog.read.concat(item.catalog.write).filter(function (code) {
      return !isKeyCapDisabled(row, code)
    })
    row.capabilities = applyCatalogLevel(row.capabilities, item.catalog, level, allowed)
  })
}
function closeEditor() { keyEditorOpen.value = false }
function editKey(id) {
  editKeySelection(id)
  const key = tokens.value.find(function (k) { return String(k.id) === String(id) })
  if (key) keyId.value = String(key.id)
}
const editingKey = computed(function () {
  return tokens.value.find(function (k) { return String(k.id) === String(keyId.value) }) || null
})
function goOrg() { if (isPersonalSpace.value) return; if (G.app && G.app.nav) G.app.nav('permissions', 'org') }
function goAccount() { if (G.app && G.app.nav) G.app.nav('account', 'apikeys') }
async function load() {
  loading.value = true
  error.value = ''
  try {
    const [orgRes, capRes, tkRes, settingsRes] = await Promise.all([
      API.get('/orgs').catch(function () { return { orgs: [] } }),
      API.get('/authz/capabilities').catch(function () { return { items: [] } }),
      API.get('/authz/api-tokens').catch(function () { return { items: [] } }),
      API.get('/settings/api-keys').catch(function () { return { keys: [] } }),
    ])
    const orgRaw = (orgRes && (orgRes.orgs || orgRes.items)) || orgRes
    orgs.value = Array.isArray(orgRaw) ? orgRaw : []
    if (!orgId.value && orgs.value.length) orgId.value = String(orgs.value[0].id)
    caps.value = (capRes && capRes.items) || []
    const meta = {}
    ;((settingsRes && settingsRes.keys) || []).forEach(function (k) { meta[String(k.id)] = k })
    const raw = (tkRes && tkRes.items) || []
    if (raw.length) tokens.value = raw.map(function (k) { return Object.assign({}, k, meta[String(k.id)] || {}) })
    else tokens.value = (settingsRes && settingsRes.keys) || []
    await loadKeyScopes(tokens.value)
  } catch (e) {
    error.value = (e && e.message) || t('request_failed')
  } finally { loading.value = false }
}
onMounted(load)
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
  color: var(--ink); font-family: var(--font); font-size: 14px; line-height: 1.55; width: 100%; max-width: 1400px; margin: 0 auto;
}
@media (min-width: 1200px) {
  .perm-v2 .perm-key-list { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; align-items: start; }
}
.perm-v2 .personal-org-hint { margin: -6px 0 16px; }
.perm-v2.overlay { max-width: none; width: 100%; z-index: 2000; }
.perm-v2.modal-overlay { max-width: none; width: 100%; z-index: 2100; }
.perm-v2 .pp-symbols { position: absolute; width: 0; height: 0; overflow: hidden; }
.perm-v2 .empty-state { display: flex; flex-direction: column; align-items: center; gap: 4px; padding: 38px 20px; border: 1px solid #e7e7e7; border-radius: 14px; color: var(--ink3); }
.perm-v2 .empty-state b { color: var(--ink2); font-weight: 500; font-size: 12px; }
.perm-v2 .empty-state svg { width: 22px; height: 22px; }
.perm-v2 .api-key-card .key-catalog, .perm-v2 .api-key-card .catalog-empty { width: 100%; }
.perm-v2 .api-key-card .key-meta-item .scope-text { overflow-wrap: anywhere; }
.perm-v2 .drawer .field-label { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.perm-v2 .drawer .field-label small { color: var(--ink3); font-size: 11px; font-weight: 400; }
.perm-v2 .drawer .catalog-controls { display: flex; align-items: center; gap: 5px; flex: none; }
.perm-v2 .drawer .catalog-detail { grid-column: 1 / -1; margin-top: 6px; display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 2px 10px; }
.perm-v2 .drawer .catalog-row { flex-wrap: wrap; }
.perm-v2 .drawer .cap-option { display: flex; align-items: flex-start; gap: 6px; font-size: 11.5px; padding: 3px 0; }
.perm-v2 .drawer .cap-option input { margin-top: 2px; }
.perm-v2 .drawer .cap-option code { color: var(--ink3); font-family: var(--mono); font-size: 10.5px; }
.perm-v2 .drawer .cap-option.is-disabled { color: var(--ink3); }
.perm-v2 .drawer .catalog-detail-btn { font-size: 11px; color: var(--ink2); padding: 3px 4px; }
.perm-v2 .drawer .perm-actions { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 10px; }
.perm-v2 .drawer .scope-box .catalog-head { margin-top: 12px; }
.perm-v2 .drawer .catalog-custom { color: var(--orange-ink); font-size: 11px; margin-left: 5px; }
.perm-v2 .drawer .edit-target { display: flex; align-items: center; gap: 11px; margin-bottom: 16px; padding: 11px 12px; border: 1px solid var(--line); border-radius: 12px; background: var(--bg-soft); }
.perm-v2 .drawer .edit-target .key-name-texts { flex: 1; min-width: 0; }
.perm-v2 .drawer .edit-target .key-name { font-weight: 650; }
.perm-v2 .drawer .edit-target .key-prefix { color: var(--ink3); font-family: var(--mono); font-size: 10.5px; }
.perm-v2 .drawer .field { margin-bottom: 12px; }
.perm-v2 .drawer .field .select { width: 100%; }
</style>