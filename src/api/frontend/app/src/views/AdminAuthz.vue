<template>
  <div class="az">
    <div class="az-head">
      <div class="az-head-main">
        <p>{{ t('authz.subtitle') }}</p>
      </div>
      <div class="az-head-actions">
        <span :class="['az-mode', 'is-' + (data.mode || 'unknown')]">{{ modeLabel }}</span>
        <button class="az-refresh" :disabled="loading" @click="load">
          {{ loading ? t('authz.loading') : t('authz.refresh') }}
        </button>
      </div>
    </div>

    <div class="az-tabs">
      <button v-for="x in tabs" :key="x.id" :class="{ act: tab === x.id }" @click="select(x.id)">
        {{ t(x.labelKey) }}
      </button>
    </div>

    <div v-if="loading" class="az-hint">{{ t('authz.loading') }}</div>
    <div v-else-if="error" class="az-hint az-err">
      {{ error }}
      <button class="az-link" @click="load">{{ t('authz.retry') }}</button>
    </div>

    <template v-else-if="tab === 'overview'">
      <div v-if="data.mode && data.mode !== 'enforce'" class="az-notice">
        <b>{{ t('authz.mode_shadow_title') }}</b>
        <span>{{ t('authz.mode_shadow_desc') }}</span>
      </div>
      <div class="az-cards">
        <div class="az-card">
          <span>{{ t('authz.card_mode') }}</span>
          <b>{{ modeLabel }}</b>
          <small>{{ t('authz.card_mode_hint') }}</small>
        </div>
        <div class="az-card">
          <span>{{ t('authz.card_global') }}</span>
          <b>{{ data.global_pep || '-' }}</b>
          <small>{{ t('authz.card_global_hint') }}</small>
        </div>
        <div class="az-card">
          <span>{{ t('authz.card_caps') }}</span>
          <b>{{ data.capabilities || 0 }}</b>
          <small>{{ t('authz.card_caps_hint') }}</small>
        </div>
        <div class="az-card">
          <span>{{ t('authz.card_bundles') }}</span>
          <b>{{ data.bundles || 0 }}</b>
          <small>{{ t('authz.card_bundles_hint') }}</small>
        </div>
        <div class="az-card">
          <span>{{ t('authz.card_bindings') }}</span>
          <b>{{ data.active_bindings || 0 }}</b>
          <small>{{ t('authz.card_bindings_hint') }}</small>
        </div>
        <div class="az-card">
          <span>{{ t('authz.card_subjects') }}</span>
          <b>{{ data.active_subjects || 0 }}</b>
          <small>{{ t('authz.card_subjects_hint') }}</small>
        </div>
      </div>
      <div class="az-line">
        <span>{{ t('authz.enforce_modules') }}</span>
        <code>{{ (data.enforce_modules || []).join(', ') || t('authz.none') }}</code>
      </div>
    </template>

    <template v-else-if="tab === 'metrics'">
      <div class="az-cards">
        <div class="az-card"><span>{{ t('authz.metric_decisions') }}</span><b>{{ data.decisions_total || 0 }}</b></div>
        <div class="az-card"><span>{{ t('authz.metric_unmapped') }}</span><b>{{ data.unmapped_routes || 0 }}</b></div>
        <div class="az-card"><span>{{ t('authz.metric_enforced') }}</span><b>{{ (data.enforce_modules || []).length }}</b></div>
      </div>
      <div class="az-panel">
        <h3>{{ t('authz.deny_title') }}</h3>
        <table class="az-tbl">
          <thead><tr><th>{{ t('authz.col_reason') }}</th><th>{{ t('authz.col_count') }}</th></tr></thead>
          <tbody>
            <tr v-for="r in data.deny_by_reason || []" :key="r.reason">
              <td>{{ r.reason }}</td><td>{{ r.n }}</td>
            </tr>
            <tr v-if="!(data.deny_by_reason || []).length">
              <td colspan="2" class="az-empty">{{ t('authz.empty') }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>

    <template v-else-if="tab === 'capabilities'">
      <div class="az-toolbar">
        <input v-model.trim="capQuery" class="az-input" :placeholder="t('authz.search_caps')" />
        <span class="az-count">{{ filteredCaps.length }} / {{ items.length }}</span>
      </div>
      <div class="az-panel az-scroll">
        <table class="az-tbl">
          <thead><tr><th>{{ t('authz.col_cap_code') }}</th><th>{{ t('authz.col_domain') }}</th><th>{{ t('authz.col_module') }}</th><th>{{ t('authz.col_read') }}</th><th>{{ t('authz.col_write') }}</th></tr></thead>
          <tbody>
            <tr v-for="c in filteredCaps" :key="c.code">
              <td><code>{{ c.code }}</code></td><td>{{ c.domain }}</td><td>{{ c.resource }}</td>
              <td>{{ c.read_only ? '✓' : '' }}</td><td>{{ c.write ? '✓' : '' }}</td>
            </tr>
            <tr v-if="!filteredCaps.length"><td colspan="5" class="az-empty">{{ t('authz.empty') }}</td></tr>
          </tbody>
        </table>
      </div>
    </template>

    <template v-else-if="tab === 'roles'">
      <div class="az-panel">
        <table class="az-tbl">
          <thead><tr><th>{{ t('authz.col_role_code') }}</th><th>{{ t('authz.col_role_name') }}</th><th>{{ t('authz.col_system') }}</th><th>{{ t('authz.col_refs') }}</th></tr></thead>
          <tbody>
            <tr v-for="r in items" :key="r.code">
              <td><code>{{ r.code }}</code></td><td>{{ r.name_zh || r.code }}</td>
              <td>{{ r.is_system ? t('authz.yes') : t('authz.no') }}</td><td>{{ r.refs || 0 }}</td>
            </tr>
            <tr v-if="!items.length"><td colspan="4" class="az-empty">{{ t('authz.empty') }}</td></tr>
          </tbody>
        </table>
      </div>
    </template>

    <template v-else-if="tab === 'bindings'">
      <div class="az-panel">
        <div class="az-toolbar az-bind-toolbar">
          <input v-model="bindingQuery" class="az-input az-bind-search" type="search" :placeholder="t('authz.search_bindings')" :aria-label="t('authz.search_bindings')" />
        </div>
        <table class="az-tbl">
          <thead><tr><th>{{ t('authz.col_subject') }}</th><th>{{ t('authz.col_bundle') }}</th><th>{{ t('authz.col_status') }}</th><th>{{ t('authz.col_until') }}</th></tr></thead>
          <tbody>
            <tr v-for="b in pagedBindings" :key="b.id">
              <td>
                <div>{{ subjectText(b) }}</div>
                <small class="az-sub">{{ b.subject_kind || 'subject' }} · {{ b.subject_ref }}</small>
              </td>
              <td>
                <code class="az-bundle-code">{{ b.bundle_code }}</code>
                <div v-if="(b.capabilities || []).length" class="az-caps">
                  <span v-for="c in b.capabilities" :key="c.code" class="az-cap" :title="c.code">{{ c.name_zh || c.code }}</span>
                </div>
                <small v-else class="az-sub">{{ t('authz.no_capabilities') }}</small>
                <div v-if="(b.capabilities || []).length" class="az-cap-count">{{ t('authz.cap_count', { n: b.capabilities.length }) }}</div>
              </td>
              <td><span :class="['az-status', b.status]">{{ b.status }}</span></td>
              <td>{{ b.valid_until || '-' }}</td>
            </tr>
            <tr v-if="!pagedBindings.length"><td colspan="4" class="az-empty">{{ bindingQuery ? t('authz.no_match') : t('authz.empty') }}</td></tr>
          </tbody>
        </table>
        <div class="az-pager">
          <span class="az-count az-pager-total" aria-live="polite">{{ t('authz.total_count', { n: filteredBindings.length }) }}</span>
          <span class="az-pager-spacer"></span>
          <label class="az-page-size">
            <span class="az-count">{{ t('authz.page_size') }}</span>
            <select v-model.number="bindingPageSize" class="az-input az-bind-size" :aria-label="t('authz.page_size')">
              <option v-for="n in bindingPageSizes" :key="n" :value="n">{{ t('authz.page_size_option', { n: n }) }}</option>
            </select>
          </label>
          <button class="az-refresh" :disabled="bindingPage <= 1" @click="bindingPage = bindingPage - 1">{{ t('authz.prev_page') }}</button>
          <span class="az-count">{{ t('authz.page_info', { page: bindingPage, pages: bindingPageCount }) }}</span>
          <button class="az-refresh" :disabled="bindingPage >= bindingPageCount" @click="bindingPage = bindingPage + 1">{{ t('authz.next_page') }}</button>
        </div>
      </div>
    </template>

    <template v-else-if="tab === 'config'">
      <div class="az-panel">
        <table class="az-tbl">
          <tbody>
            <tr><th>{{ t('authz.card_mode') }}</th><td>{{ data.mode }}</td></tr>
            <tr><th>{{ t('authz.enforce_modules') }}</th><td>{{ (data.enforce_modules || []).join(', ') || '-' }}</td></tr>
            <tr><th>{{ t('authz.card_global') }}</th><td>{{ data.global_pep || '-' }}</td></tr>
            <tr><th>{{ t('authz.config_source') }}</th><td>{{ data.source || '-' }}</td></tr>
            <tr><th>{{ t('authz.config_restart') }}</th><td>{{ data.restart_required ? t('authz.yes') : t('authz.no') }}</td></tr>
          </tbody>
        </table>
      </div>
      <div class="az-panel">
        <h3>{{ t('authz.shadow_allow_title') }}</h3>
        <table class="az-tbl">
          <thead><tr><th>{{ t('authz.col_module') }}</th><th>{{ t('authz.col_reason') }}</th><th>{{ t('authz.col_review') }}</th></tr></thead>
          <tbody>
            <tr v-for="m in data.shadow_allowlist || []" :key="m.module">
              <td><code>{{ m.module }}</code></td><td>{{ m.reason }}</td><td>{{ m.review_on || '-' }}</td>
            </tr>
            <tr v-if="!(data.shadow_allowlist || []).length"><td colspan="3" class="az-empty">{{ t('authz.empty') }}</td></tr>
          </tbody>
        </table>
      </div>
    </template>

    <template v-else-if="tab === 'diagnostics'">
      <div class="az-cards">
        <div class="az-card"><span>{{ t('authz.diag_duplicates') }}</span><b>{{ (data.duplicate_active_bindings || []).length }}</b></div>
        <div class="az-card"><span>{{ t('authz.diag_unknown') }}</span><b>{{ (data.unknown_bundle_capabilities || []).length }}</b></div>
      </div>
      <div class="az-panel">
        <table class="az-tbl">
          <thead><tr><th>{{ t('authz.col_subject_id') }}</th><th>{{ t('authz.col_scope') }}</th><th>{{ t('authz.col_bundle_id') }}</th><th>{{ t('authz.col_count') }}</th></tr></thead>
          <tbody>
            <tr v-for="d in data.duplicate_active_bindings || []" :key="d.subject_id + d.scope_ref + d.bundle_id">
              <td><code>{{ d.subject_id }}</code></td><td><code>{{ d.scope_ref }}</code></td><td><code>{{ d.bundle_id }}</code></td><td>{{ d.n }}</td>
            </tr>
            <tr v-if="!(data.duplicate_active_bindings || []).length"><td colspan="4" class="az-empty">{{ t('authz.empty') }}</td></tr>
          </tbody>
        </table>
      </div>
    </template>

    <template v-else-if="tab === 'check'">
      <div class="az-panel">
        <div class="az-form">
          <label><span>{{ t('authz.col_subject') }}</span><input v-model="q.subject" class="az-input" placeholder="grape:&lt;id&gt;" /></label>
          <label><span>{{ t('authz.col_cap_code') }}</span><input v-model="q.capability" class="az-input" placeholder="repo.code.read" /></label>
          <label><span>{{ t('authz.col_scope') }}</span><input v-model="q.scope" class="az-input" placeholder="org:&lt;id&gt;/repo:&lt;name&gt;" /></label>
          <button class="az-primary" @click="runCheck">{{ t('authz.run_check') }}</button>
        </div>
        <pre v-if="checkResult" class="az-json">{{ JSON.stringify(checkResult, null, 2) }}</pre>
        <p v-else class="az-empty">{{ t('authz.check_hint') }}</p>
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref, watch } from 'vue'

const props = defineProps({ api: { type: Function, required: true }, t: { type: Function, required: true } })
const t = props.t
const tabs = [
  { id: 'overview', labelKey: 'authz.tab_overview' },
  { id: 'metrics', labelKey: 'authz.tab_metrics' },
  { id: 'capabilities', labelKey: 'authz.tab_capabilities' },
  { id: 'roles', labelKey: 'authz.tab_roles' },
  { id: 'bindings', labelKey: 'authz.tab_bindings' },
  { id: 'config', labelKey: 'authz.tab_config' },
  { id: 'diagnostics', labelKey: 'authz.tab_diagnostics' },
  { id: 'check', labelKey: 'authz.tab_check' },
]
const tab = ref('overview')
const loading = ref(false)
const error = ref('')
const data = ref({})
const items = ref([])
const capQuery = ref('')
const q = reactive({ subject: '', capability: '', scope: '' })
const checkResult = ref(null)
const filteredCaps = computed(() => {
  const s = capQuery.value.toLowerCase()
  if (!s) return items.value
  return items.value.filter((c) => String(c.code || '').toLowerCase().includes(s)
    || String(c.resource || '').toLowerCase().includes(s))
})
const bindingQuery = ref('')
const bindingPage = ref(1)
const bindingPageSize = ref(20)
const bindingPageSizes = [10, 20, 50]
function bindingHaystack(b) {
  const caps = (b.capabilities || []).flatMap((c) => [c.code || '', c.name_zh || '', c.category || ''])
  return [
    subjectText(b), b.subject_ref || '', b.subject_name || '', b.subject_label || '', b.subject_kind || '', b.subject_username || '',
    b.bundle_code || '', b.status || '', b.scope_ref || '', b.scope_org || '', b.scope_repo || '',
    ...caps,
  ].join(' ').toLowerCase()
}
const filteredBindings = computed(() => {
  const terms = String(bindingQuery.value || '').trim().toLowerCase().split(/\s+/).filter(Boolean)
  if (!terms.length) return items.value
  return items.value.filter((b) => {
    const hay = bindingHaystack(b)
    return terms.every((term) => hay.includes(term))
  })
})
const bindingPageCount = computed(() => Math.max(1, Math.ceil(filteredBindings.value.length / bindingPageSize.value)))
const pagedBindings = computed(() => {
  const start = (bindingPage.value - 1) * bindingPageSize.value
  return filteredBindings.value.slice(start, start + bindingPageSize.value)
})
watch(bindingQuery, () => { bindingPage.value = 1 })
watch(bindingPageSize, () => { bindingPage.value = 1 })
watch(bindingPageCount, (n) => { if (bindingPage.value > n) bindingPage.value = n })
const modeLabel = computed(() => {
  const m = String(data.value.mode || '').toLowerCase()
  if (m === 'enforce') return props.t('authz.mode_enforce')
  if (m === 'shadow') return props.t('authz.mode_shadow')
  if (m === 'off') return props.t('authz.mode_off')
  return m || '-'
})

async function load() {
  loading.value = true
  error.value = ''
  try {
    if (tab.value === 'overview') data.value = await props.api('/authz/overview')
    else if (tab.value === 'metrics') data.value = await props.api('/authz/metrics')
    else if (tab.value === 'capabilities') items.value = (await props.api('/authz/capabilities')).items || []
    else if (tab.value === 'roles') items.value = (await props.api('/authz/roles')).items || []
    else if (tab.value === 'bindings') items.value = (await props.api('/authz/bindings?status=active')).items || []
    else if (tab.value === 'config') data.value = await props.api('/authz/config')
    else if (tab.value === 'diagnostics') data.value = await props.api('/authz/diagnostics')
  } catch (e) {
    const d = e && e.detail
    error.value = (d && (d.message || d.error_code)) || (e && (e.error_code || e.message)) || String(e)
  } finally {
    loading.value = false
  }
}
function select(id) {
  tab.value = id
  checkResult.value = null
  load()
}
async function runCheck() {
  const p = '/authz/check?subject=' + encodeURIComponent(q.subject)
    + '&capability=' + encodeURIComponent(q.capability)
    + '&scope=' + encodeURIComponent(q.scope)
  checkResult.value = await props.api(p)
}
function subjectText(b) {
  const kind = b.subject_kind || 'other'
  if (kind === 'admin') return t('authz.subject_admin') + ' · ' + (b.subject_name || b.subject_ref || '')
  if (kind === 'other' && !b.subject_name) return t('authz.subject_unknown')
  if (kind === 'agent') return b.subject_name || b.subject_ref || 'Agent'
  return b.subject_name || b.subject_label || b.subject_ref || ''
}
onMounted(load)
</script>

<style scoped>
.az { padding: 4px 0; color: var(--c-text); }
.az-head { display: flex; align-items: center; justify-content: space-between; gap: 16px; margin-bottom: 16px; }
.az-head-main p { margin: 0; font-size: 13px; color: var(--c-text-2); max-width: 760px; line-height: 1.5; }
.az-head-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.az-mode { font-size: 11px; font-weight: 600; padding: 4px 10px; border-radius: 999px; border: 1px solid var(--glass-border); color: var(--c-text-2); }
.az-mode.is-enforce { color: var(--c-danger); border-color: var(--c-danger); background: var(--c-danger-soft); }
.az-mode.is-shadow { color: var(--c-warning); border-color: var(--c-warning); background: var(--c-warning-soft); }
.az-refresh, .az-link { border: 1px solid var(--glass-border); background: var(--c-bg-elevated); color: var(--c-text); border-radius: 8px; padding: 6px 11px; font-size: 12px; cursor: pointer; }
.az-refresh:disabled { opacity: .55; cursor: default; }
.az-link { border: 0; padding: 0; background: transparent; color: var(--c-accent); text-decoration: underline; }
.az-tabs { display: flex; gap: 4px; flex-wrap: wrap; margin-bottom: 14px; padding: 3px; border: 1px solid var(--glass-border); border-radius: 10px; background: var(--c, #fff); }
.az-tabs button { border: 0; background: transparent; color: var(--c-text-2); border-radius: 7px; padding: 7px 12px; cursor: pointer; font-size: 12px; }
.az-tabs button.act { background: var(--t, #1d1d1f); color: var(--c, #fff) !important; -webkit-text-fill-color: var(--c, #fff); font-weight: 600; }
.az-hint { padding: 18px 4px; color: var(--c-text-2); font-size: 13px; }
.az-err { color: var(--c-danger); }
.az-notice { display: flex; align-items: baseline; gap: 8px; margin-bottom: 12px; padding: 10px 12px; border: 1px solid var(--c-warning); border-radius: 9px; background: var(--c-warning-soft); color: var(--c-text-2); font-size: 12px; }
.az-notice b { font-size: 12px; }
.az-cards { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 14px; }
.az-card { border: 1px solid var(--glass-border); border-radius: 12px; padding: 16px; display: flex; flex-direction: column; gap: 4px; background: var(--c-bg-elevated); }
.az-card span { color: var(--c-text-2); font-size: 11px; }
.az-card b { font-size: 20px; font-weight: 650; line-height: 1.2; }
.az-card small { color: var(--c-text-2); font-size: 11px; }
.az-line { display: flex; gap: 8px; align-items: center; margin-top: 12px; font-size: 12px; color: var(--c-text-2); }
.az-line code, .az-tbl code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; background: var(--c-bg-elevated); border: 1px solid var(--glass-border); border-radius: 5px; padding: 1px 5px; color: var(--c-text); }
.az-panel { border: 1px solid var(--glass-border); border-radius: 12px; padding: 16px; margin-top: 14px; background: var(--c-bg-elevated); }
.az-panel h3 { margin: 0 0 8px; font-size: 13px; }
.az-scroll { overflow: auto; max-height: 58vh; }
.az-tbl { width: 100%; border-collapse: separate; border-spacing: 0; font-size: 12px; }
.az-tbl th, .az-tbl td { text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--glass-border); vertical-align: top; }
.az-tbl th { color: var(--t2, #5b667b); font-weight: 600; font-size: 11px; background: var(--c, #fff); position: sticky; top: 0; z-index: 5; box-shadow: 0 1px 0 var(--glass-border); }
.az-empty { color: var(--c-text-2); text-align: center; padding: 16px 8px; }
.az-sub { display: block; margin-top: 2px; color: var(--c-text-2); font-size: 10px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.az-bundle-code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.az-caps { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 6px; }
.az-cap { display: inline-flex; align-items: center; padding: 1px 7px; border-radius: 999px; border: 1px solid var(--glass-border); background: var(--c-bg-elevated); color: var(--c-text-2); font-size: 10px; line-height: 1.7; white-space: nowrap; }
.az-cap-count { margin-top: 5px; color: var(--c-text-2); font-size: 10px; }
.az-toolbar { display: flex; gap: 8px; align-items: center; margin-bottom: 10px; }
.az-bind-toolbar { flex-wrap: wrap; }
.az-bind-search { flex: 1 1 320px; max-width: 520px; }
.az-pager { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--glass-border); }
.az-pager-spacer { flex: 1 1 auto; }
.az-pager .az-bind-size { width: auto; min-width: 108px; padding: 4px 8px; }
.az-page-size { display: inline-flex; align-items: center; gap: 6px; }
.az-input { width: 100%; min-height: 32px; padding: 6px 9px; border: 1px solid var(--glass-border); border-radius: 7px; background: var(--c-bg-elevated); color: var(--c-text); font-size: 12px; box-sizing: border-box; }
.az-count { color: var(--c-text-2); font-size: 11px; white-space: nowrap; }
.az-status { font-size: 11px; color: var(--c-text-2); }
.az-status.active { color: var(--c-success); font-weight: 600; }
.az-form { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)) auto; gap: 8px; align-items: end; }
.az-form label { display: flex; flex-direction: column; gap: 4px; font-size: 11px; color: var(--c-text-2); }
.az-primary { border: 0; border-radius: 8px; padding: 8px 14px; background: var(--c-accent); color: var(--c-bg-elevated); font-size: 12px; font-weight: 600; cursor: pointer; }
.az-json { margin: 12px 0 0; padding: 10px; border: 1px solid var(--glass-border); border-radius: 8px; background: var(--c-bg); font-size: 11px; overflow: auto; }
@media (max-width: 900px) {
  .az-cards { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .az-form { grid-template-columns: 1fr; }
}
</style>