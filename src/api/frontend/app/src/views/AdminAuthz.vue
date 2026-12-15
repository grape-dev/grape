<template>
  <div class="az">
    <div class="az-tabs">
      <button v-for="x in tabs" :key="x.id" :class="{ act: tab === x.id }" @click="select(x.id)">
        {{ t(x.labelKey) }}
      </button>
    </div>
    <div v-if="loading" class="az-hint">…</div>
    <div v-else-if="error" class="az-hint az-err">{{ error }}</div>

    <template v-else-if="tab === 'overview'">
      <div class="az-cards">
        <div class="az-card"><span>mode</span><b>{{ data.mode }}</b></div>
        <div class="az-card"><span>global PEP</span><b>{{ data.global_pep || '-' }}</b></div>
        <div class="az-card"><span>capabilities</span><b>{{ data.capabilities }}</b></div>
        <div class="az-card"><span>bundles</span><b>{{ data.bundles }}</b></div>
        <div class="az-card"><span>active bindings</span><b>{{ data.active_bindings }}</b></div>
        <div class="az-card"><span>active subjects</span><b>{{ data.active_subjects }}</b></div>
      </div>
      <div class="az-line">enforce modules: {{ (data.enforce_modules || []).join(', ') || '-' }}</div>
    </template>

    <template v-else-if="tab === 'metrics'">
      <div class="az-cards">
        <div class="az-card"><span>decisions</span><b>{{ data.decisions_total }}</b></div>
        <div class="az-card"><span>unmapped routes</span><b>{{ data.unmapped_routes }}</b></div>
        <div class="az-card"><span>enforce modules</span><b>{{ (data.enforce_modules || []).length }}</b></div>
      </div>
      <table class="az-tbl">
        <thead><tr><th>deny reason</th><th>count</th></tr></thead>
        <tbody>
          <tr v-for="r in data.deny_by_reason || []" :key="r.reason">
            <td>{{ r.reason }}</td><td>{{ r.n }}</td>
          </tr>
        </tbody>
      </table>
    </template>

    <template v-else-if="tab === 'capabilities'">
      <table class="az-tbl">
        <thead><tr><th>code</th><th>domain</th><th>module</th><th>read</th><th>write</th></tr></thead>
        <tbody>
          <tr v-for="c in items" :key="c.code">
            <td>{{ c.code }}</td><td>{{ c.domain }}</td><td>{{ c.resource }}</td>
            <td>{{ c.read_only ? '✓' : '' }}</td><td>{{ c.write ? '✓' : '' }}</td>
          </tr>
        </tbody>
      </table>
    </template>

    <template v-else-if="tab === 'roles'">
      <table class="az-tbl">
        <thead><tr><th>code</th><th>name</th><th>system</th><th>refs</th></tr></thead>
        <tbody>
          <tr v-for="r in items" :key="r.code">
            <td>{{ r.code }}</td><td>{{ r.name_zh || r.code }}</td>
            <td>{{ r.is_system ? '✓' : '' }}</td><td>{{ r.refs || 0 }}</td>
          </tr>
        </tbody>
      </table>
    </template>

    <template v-else-if="tab === 'bindings'">
      <table class="az-tbl">
        <thead><tr><th>subject</th><th>bundle</th><th>scope</th><th>status</th><th>until</th></tr></thead>
        <tbody>
          <tr v-for="b in items" :key="b.id">
            <td>{{ b.subject_ref }}</td><td>{{ b.bundle_code }}</td>
            <td>{{ b.scope_ref }}</td><td>{{ b.status }}</td><td>{{ b.valid_until || '-' }}</td>
          </tr>
        </tbody>
      </table>
    </template>

    <template v-else-if="tab === 'config'">
      <table class="az-tbl">
        <tbody>
          <tr><th>mode</th><td>{{ data.mode }}</td></tr>
          <tr><th>enforce modules</th><td>{{ (data.enforce_modules || []).join(', ') || '-' }}</td></tr>
          <tr><th>global PEP</th><td>{{ data.global_pep || '-' }}</td></tr>
          <tr><th>source</th><td>{{ data.source }}</td></tr>
          <tr><th>restart required</th><td>{{ data.restart_required ? 'yes' : 'no' }}</td></tr>
        </tbody>
      </table>
      <table class="az-tbl">
        <thead><tr><th>shadow module</th><th>reason</th><th>review_on</th></tr></thead>
        <tbody>
          <tr v-for="m in data.shadow_allowlist || []" :key="m.module">
            <td>{{ m.module }}</td><td>{{ m.reason }}</td><td>{{ m.review_on }}</td>
          </tr>
        </tbody>
      </table>
    </template>

    <template v-else-if="tab === 'diagnostics'">
      <div class="az-line">duplicate active bindings: {{ (data.duplicate_active_bindings || []).length }}</div>
      <table class="az-tbl">
        <thead><tr><th>subject_id</th><th>scope</th><th>bundle_id</th><th>count</th></tr></thead>
        <tbody>
          <tr v-for="d in data.duplicate_active_bindings || []" :key="d.subject_id + d.scope_ref + d.bundle_id">
            <td>{{ d.subject_id }}</td><td>{{ d.scope_ref }}</td><td>{{ d.bundle_id }}</td><td>{{ d.n }}</td>
          </tr>
        </tbody>
      </table>
      <div class="az-line">unknown bundle capabilities: {{ (data.unknown_bundle_capabilities || []).length }}</div>
    </template>

    <template v-else-if="tab === 'check'">
      <div class="az-form">
        <input v-model="q.subject" placeholder="subject (grape:<id>)" />
        <input v-model="q.capability" placeholder="capability" />
        <input v-model="q.scope" placeholder="scope (org:<id>)" />
        <button @click="runCheck">Check</button>
      </div>
      <pre v-if="checkResult" class="az-json">{{ JSON.stringify(checkResult, null, 2) }}</pre>
    </template>
  </div>
</template>

<script setup>
import { onMounted, reactive, ref } from 'vue'

const props = defineProps({ api: { type: Function, required: true }, t: { type: Function, required: true } })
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
const q = reactive({ subject: '', capability: '', scope: '' })
const checkResult = ref(null)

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
    error.value = (e && e.message) || String(e)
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
onMounted(load)
</script>

<style scoped>
.az { padding: 4px 0; }
.az-tabs { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 12px; }
.az-tabs button { border: 1px solid var(--glass-border); background: transparent; color: var(--c-text-2); border-radius: 8px; padding: 5px 10px; cursor: pointer; }
.az-tabs button.act { background: var(--c-bg-elevated); color: var(--c-text); font-weight: 600; }
.az-cards { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
.az-card { border: 1px solid var(--glass-border); border-radius: 10px; padding: 10px; display: flex; flex-direction: column; gap: 4px; }
.az-card span { color: var(--c-text-2); font-size: 12px; }
.az-card b { font-size: 20px; }
.az-line { margin: 10px 0; color: var(--c-text-2); }
.az-hint { padding: 16px; color: var(--c-text-2); }
.az-err { color: var(--c-danger, #d9534f); }
.az-tbl { width: 100%; border-collapse: collapse; font-size: 12px; }
.az-tbl th, .az-tbl td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--glass-border); }
.az-tbl th { color: var(--c-text-2); font-weight: 600; }
.az-form { display: flex; gap: 8px; flex-wrap: wrap; }
.az-form input { padding: 6px 8px; border: 1px solid var(--glass-border); border-radius: 8px; background: var(--c-bg-elevated); color: var(--c-text); }
.az-json { background: var(--c-bg-elevated); padding: 10px; border-radius: 8px; overflow: auto; }
</style>