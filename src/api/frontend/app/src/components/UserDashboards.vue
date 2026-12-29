<template>
  <div class="udb-wrap">
    <!-- ═══ 头部：标题 + 视图切换 + 新建入口 ═══ -->
    <div class="udb-head">
      <div class="udb-headL">
        <h2>{{ t('title') }}</h2>
        <button class="bt bt-p bt-s" @click="openEditor(null)" v-if="!readonly">{{ t('new_dashboard') }}</button>
        <button class="bt bt-o bt-s" @click="openGenerate" v-if="!readonly">{{ t('ai_generate') }}</button>
      </div>
      <div class="udb-headR">
        <select v-model="currentId" class="udb-dashsel" @change="renderCurrent">
          <option v-for="d in dashboards" :key="d.id" :value="d.id">
            {{ d.name }}{{ d.is_default ? t('default_badge') : '' }}
          </option>
        </select>
        <button class="bt bt-o bt-s" @click="renderCurrent">{{ t('refresh') }}</button>
        <button v-if="canEdit" class="bt bt-o bt-s" @click="openEditor(current)">{{ t('edit') }}</button>
        <button v-if="canEdit" class="bt bt-d bt-s" @click="removeCurrent">{{ t('delete') }}</button>
      </div>
    </div>

    <div v-if="error" class="udb-error">{{ error }}</div>
    <div v-if="loading" class="udb-loading">{{ t('loading') }}</div>

    <!-- ═══ 网格渲染区 ═══ -->
    <div v-if="layout && layout.components" class="udb-grid">
      <div
        v-for="c in layout.components"
        :key="c.id"
        class="udb-cell"
        :style="cellStyle(c)"
      >
        <div class="udb-cell-h">{{ compTitle(c) }}</div>
        <div v-if="c._error" class="udb-cell-err">{{ c._error }}</div>
        <div v-else-if="c._loading" class="udb-loading">{{ t('loading') }}</div>
        <div v-else class="udb-cell-body">
          <div v-if="c.type === 'kpi'" class="udb-kpi">
            <span class="udb-kpi-v">{{ kpiValue(c) }}</span>
            <span class="udb-kpi-u">{{ kpiUnit(c) }}</span>
          </div>
          <div v-else-if="c.type === 'table'" class="udb-tablewrap">
            <table class="udb-table">
              <thead><tr><th>{{ t('tbl_time') }}</th><th>{{ t('tbl_level') }}</th><th>{{ t('tbl_source') }}</th><th>{{ t('tbl_msg') }}</th></tr></thead>
              <tbody>
                <tr v-for="row in (c._rows || [])" :key="row._k">
                  <td>{{ (row.ts || '').replace('T', ' ').slice(5, 16) }}</td>
                  <td>{{ row.level }}</td>
                  <td>{{ row.source }}</td>
                  <td class="udb-tablemsg">{{ row.msg }}</td>
                </tr>
                <tr v-if="!(c._rows || []).length"><td colspan="4" class="udb-tableempty">{{ t('tbl_empty') }}</td></tr>
              </tbody>
            </table>
          </div>
          <div v-else :ref="el => chartRefs[c.id] = el" class="udb-chart"></div>
        </div>
      </div>
    </div>
    <div v-else-if="!loading && !error" class="udb-empty">{{ t('empty_hint') }}</div>

    <!-- ═══ 编辑器弹窗（居中，不贴顶） ═══ -->
    <div v-if="editorOpen" class="udb-modal-mask" @click.self="editorOpen = false">
      <div class="udb-modal">
        <div class="udb-modal-h">
          <span>{{ editingId ? t('edit') : t('new_dashboard') }}</span>
          <button class="bt bt-o bt-s" @click="editorOpen = false">{{ t('cancel') }}</button>
        </div>
        <div class="udb-modal-b">
          <label class="udb-frow">
            <span>{{ t('f_name') }}</span>
            <input v-model="editorName" maxlength="128" />
          </label>
          <label class="udb-frow">
            <span>{{ t('f_scope') }}</span>
            <select v-model="editorRepo">
              <option value="">{{ t('scope_personal') }}</option>
              <option v-for="r in repoOptions" :key="r" :value="r">{{ r }}</option>
            </select>
          </label>

          <div class="udb-comps">
            <div v-for="(c, i) in editorComponents" :key="c._key" class="udb-comp">
              <div class="udb-comp-h">
                <span>#{{ i + 1 }}</span>
                <button class="bt bt-o bt-s" @click="removeComponent(i)">{{ t('comp_remove') }}</button>
              </div>
              <div class="udb-comp-grid">
                <label><span>{{ t('f_metric') }}</span>
                  <select v-model="c.binding.metric" @change="onMetricChange(c)">
                    <option v-for="m in catalog" :key="m.metric" :value="m.metric">
                      {{ t('metric_option', { metric: m.metric, desc: metricDesc(m) }) }}
                    </option>
                  </select>
                </label>
                <label><span>{{ t('f_type') }}</span>
                  <select v-model="c.type">
                    <option v-for="tp in componentTypes" :key="tp" :value="tp">{{ t('comp_type_' + tp) }}</option>
                  </select>
                </label>
                <label><span>{{ t('f_range') }}</span>
                  <select v-model="c.binding.range">
                    <option v-for="r in ['1h','6h','24h','7d']" :key="r" :value="r">{{ t('range_' + r) }}</option>
                  </select>
                </label>
                <label v-if="c.type === 'table'"><span>{{ t('f_source') }}</span>
                  <select v-model="c.binding.source">
                    <option value="logs">{{ t('source_logs') }}</option>
                    <option value="events">{{ t('source_events') }}</option>
                  </select>
                </label>
                <label v-if="metricDims(c).includes('repo')"><span>{{ t('f_repo') }}</span>
                  <select v-model="c.binding.dims.repo">
                    <option value="">{{ t('repo_all') }}</option>
                    <option v-for="r in repoOptions" :key="r" :value="r">{{ r }}</option>
                  </select>
                </label>
              </div>
            </div>
          </div>
          <button class="bt bt-o bt-s" @click="addComponent">{{ t('comp_add') }}</button>

          <div v-if="editorError" class="udb-error">{{ editorError }}</div>
        </div>
        <div class="udb-modal-f">
          <button class="bt bt-o bt-s" @click="editorOpen = false">{{ t('cancel') }}</button>
          <button class="bt bt-p bt-s" @click="saveDashboard">{{ t('save') }}</button>
        </div>
      </div>
    </div>


    <!-- ═══ AI 生成弹窗（档2） ═══ -->
    <div v-if="genOpen" class="udb-modal-mask" @click.self="genOpen = false">
      <div class="udb-modal udb-genmodal">
        <div class="udb-modal-h">
          <span>{{ t('ai_generate') }}</span>
          <button class="bt bt-o bt-s" @click="genOpen = false">{{ t('cancel') }}</button>
        </div>
        <div class="udb-modal-b">
          <label class="udb-frow">
            <span>{{ t('gen_scope') }}</span>
            <select v-model="genRepo">
              <option value="">{{ t('scope_personal') }}</option>
              <option v-for="r in repoOptions" :key="r" :value="r">{{ r }}</option>
            </select>
          </label>
          <label class="udb-genreq">
            <span>{{ t('gen_request') }}</span>
            <textarea v-model="genRequest" rows="3" :placeholder="t('gen_placeholder')"></textarea>
          </label>
          <div v-if="generating" class="udb-loading">{{ t('gen_running') }}</div>
          <div v-if="genError" class="udb-error">{{ genError }}</div>
        </div>
        <div class="udb-modal-f">
          <button class="bt bt-o bt-s" @click="genOpen = false">{{ t('cancel') }}</button>
          <button class="bt bt-p bt-s" :disabled="generating || !genRequest.trim()" @click="runGenerate">{{ t('gen_run') }}</button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onBeforeUnmount, nextTick } from 'vue'

const G = globalThis
function t(key, vars) {
  const v = G.I18N.t('observability.udb.' + key, vars)
  return v && v !== 'observability.udb.' + key ? v : key
}

const props = defineProps({ readonly: { type: Boolean, default: false } })

// ---- state ----
const dashboards = ref([])
const currentId = ref(0)
const current = computed(() => dashboards.value.find(x => x.id === currentId.value) || null)
const loading = ref(false)
const error = ref('')
const layout = ref(null)
const canEdit = ref(false)
const chartRefs = {}
let chartInstances = {}

// ---- generate state (tier 2) ----
const genOpen = ref(false)
const genRepo = ref('')
const genRequest = ref('')
const genError = ref('')
const generating = ref(false)

function openGenerate() {
  genError.value = ''
  genRequest.value = ''
  genRepo.value = ''
  genOpen.value = true
}

async function runGenerate() {
  genError.value = ''
  generating.value = true
  try {
    const start = await G.API.post('/obs/dashboards/generate',
      { request: genRequest.value.trim(), repo_key: genRepo.value })
    const jobId = start && (start.job_id || start.task_id)
    if (!jobId) { genError.value = t('gen_failed'); return }
    const jobPath = '/obs/dashboards/generate/jobs/' + encodeURIComponent(jobId)
    let out = null
    for (let tick = 0; tick < 120; tick++) {
      const st = await G.API.get(jobPath)
      if (st && st.status === 'done') { out = st.result || st; break }
      if (st && st.status === 'error') throw new Error(st.error || st.message || t('gen_failed'))
      await new Promise(res => setTimeout(res, 1000))
    }
    if (!out || !out.layout) { genError.value = t('gen_failed'); return }
    // 预览/编辑：生成结果仅进编辑器，用户确认后再点保存落库
    editorError.value = ''
    editorName.value = out.name || genRequest.value.trim() || t('default_name')
    editorRepo.value = out.repo_key || genRepo.value
    editingId.value = 0
    const comps = (out.layout && out.layout.components) || []
    editorComponents.value = comps.map(c => ({
      _key: 'k' + (++compSeq),
      id: c.id, type: c.type,
      binding: JSON.parse(JSON.stringify(c.binding || {})),
      layout: c.layout ? { ...c.layout } : null
    }))
    if (!editorComponents.value.length) addComponent()
    genOpen.value = false
    editorOpen.value = true
  } catch (e) {
    const msg = e && e.body && e.body.message ? e.body.message : (e && e.message || String(e))
    genError.value = t('gen_failed') + ': ' + msg
  } finally {
    generating.value = false
  }
}

// ---- editor state ----
const editorOpen = ref(false)
const editingId = ref(0)
const editorName = ref('')
const editorRepo = ref('')
const editorComponents = ref([])
const editorError = ref('')
const catalog = ref([])
const repoOptions = ref([])
const componentTypes = ['line', 'area', 'bar', 'kpi', 'table']
let compSeq = 0

const GRID_COLS = 12

function cellStyle(c) {
  const rh = 28 // px per row unit
  return {
    gridColumn: (c.layout.x + 1) + ' / span ' + c.layout.w,
    gridRow: (c.layout.y + 1) + ' / span ' + c.layout.h,
    minHeight: (c.layout.h * rh) + 'px'
  }
}

function metricDims(c) {
  const m = catalog.value.find(x => x.metric === (c.binding && c.binding.metric))
  return (m && m.dims) || []
}
// D1：指标说明按当前 locale 选择——英文界面用
// catalog 的 description_en，中文界面用 description_zh，缺字段时回落 metric 名。
function metricDesc(m) {
  if (!m || !m.viz) return (m && m.metric) || ''
  const en = G.I18N && typeof G.I18N.getLang === 'function' && G.I18N.getLang() === 'en'
  const desc = en ? (m.viz.description_en || m.viz.description_zh) : (m.viz.description_zh || m.viz.description_en)
  return desc || m.metric
}
function compTitle(c) {
  const m = catalog.value.find(x => x.metric === (c.binding && c.binding.metric))
  const desc = m ? metricDesc(m) : (c.binding ? c.binding.metric : '')
  return desc + ' · ' + (c.binding ? c.binding.range : '')
}
function kpiValue(c) {
  const v = c._value
  if (v == null) return '-'
  if (typeof v === 'number') {
    if (Math.abs(v) >= 1000000) return (v / 1000000).toFixed(1) + 'M'
    if (Math.abs(v) >= 1000) return (v / 1000).toFixed(1) + 'K'
    if (Math.abs(v) < 10) return String(Math.round(v * 100) / 100)
    return String(Math.round(v))
  }
  return String(v)
}
function kpiUnit(c) {
  const m = catalog.value.find(x => x.metric === (c.binding && c.binding.metric))
  if (!m) return ''
  return { ratio: '%', seconds: 's', tokens: '', count: '' }[m.unit] || ''
}

// ---- data ----
async function loadCatalog() {
  try {
    const d = await G.API.get('/obs/q/metrics/catalog')
    catalog.value = (d && d.metrics) || []
  } catch (e) {
    catalog.value = []
  }
}
async function loadRepos() {
  try {
    const cur = G.app && G.app.currentRepo ? G.app.currentRepo() : null
    const fn = cur && cur.fullName ? cur.fullName : ''
    repoOptions.value = fn ? [fn] : []
  } catch (e) {
    repoOptions.value = []
  }
}
async function loadDashboards() {
  loading.value = true
  error.value = ''
  try {
    const d = await G.API.get('/obs/dashboards')
    dashboards.value = (d && d.dashboards) || []
    if (!currentId.value && dashboards.value.length) {
      currentId.value = dashboards.value[0].id
    }
    await renderCurrent()
  } catch (e) {
    error.value = t('load_failed') + (e && e.message ? ': ' + e.message : '')
  } finally {
    loading.value = false
  }
}

async function renderCurrent() {
  destroyCharts()
  const d = dashboards.value.find(x => x.id === currentId.value)
  if (!d) { layout.value = null; return }
  layout.value = d.layout
  canEdit.value = !!d.layout && !d.is_default
  // 拉单个看板拿 can_edit（列表不带）
  try {
    const one = await G.API.get('/obs/dashboards/' + d.id)
    canEdit.value = !!one.can_edit
  } catch (e) { /* 404 等异常时保持只读 */ }
  await nextTick()
  await Promise.all((layout.value.components || []).map(loadComponent))
  await nextTick()
  drawCharts()
}

function destroyCharts() {
  const echarts = G.echarts
  for (const k in chartInstances) {
    try { chartInstances[k].dispose() } catch (e) { /* noop */ }
  }
  chartInstances = {}
  if (echarts && echarts.clear) { /* instances disposed individually */ }
}

async function loadComponent(c) {
  c._loading = true
  c._error = ''
  c._points = null
  c._value = null
  c._rows = null
  const b = c.binding
  try {
    if (c.type === 'table') {
      c._rows = await fetchTable(b)
    } else {
      const d = await fetchSeries(b)
      c._points = d
      if (c.type === 'kpi') c._value = reduceLatest(d, b)
    }
  } catch (e) {
    c._error = e && e.message ? String(e.message) : String(e)
  } finally {
    c._loading = false
  }
}

async function fetchTable(b) {
  // table 组件（二期 §4.3）：source=logs → /obs/logs；source=events → /obs/events
  const hours = { '1h': 1, '6h': 6, '24h': 24, '7d': 168 }[b.range] || 24
  const since = new Date(Date.now() - hours * 3600 * 1000).toISOString()
  const params = new URLSearchParams()
  params.set('since', since)
  params.set('limit', '50')
  const dims = b.dims || {}
  if (dims.repo) params.set('repo', dims.repo)
  if (dims.level) params.set('level', dims.level)
  if (b.source === 'logs') {
    const d = await G.API.get('/obs/logs?' + params.toString())
    const rows = (d && (d.logs || d.items || d.rows)) || []
    return rows.map((r, i) => ({ _k: i, ts: r.ts, level: r.level, source: r.source, msg: r.msg }))
  }
  const d = await G.API.get('/obs/events?' + params.toString())
  const items = (d && (d.events || d.items || d.rows)) || []
  return items.map((r, i) => ({ _k: i, ts: r.first_seen || r.ts, level: r.state || r.level || '', source: r.source || 'events', msg: r.title || r.summary || r.message || '' }))
}

function fetchSeries(b) {
  // binding → 既有 /obs/metrics/series 参数（catalog 声明层与阶段A骨架的桥接）
  const hours = { '1h': 1, '6h': 6, '24h': 24, '7d': 168 }[b.range] || 24
  const res = hours <= 24 ? 'minute' : 'hour'
  const params = new URLSearchParams()
  params.set('metric', b.metric)
  params.set('hours', String(hours))
  params.set('resolution', res)
  const fn = b.dims && b.dims.repo
  return G.API.get('/obs/metrics/series?' + params.toString() + (fn ? '&repo=' + encodeURIComponent(fn) : ''))
}

function reduceLatest(d, b) {
  // series: {metric: [{t?, bucket_start, value}...]} — 旧端点形状
  let arr = null
  if (d && d.series && typeof d.series === 'object') {
    const key = Object.keys(d.series)[0]
    arr = key ? d.series[key] : null
  }
  if (!arr || !arr.length) return null
  const last = arr[arr.length - 1]
  const v = last && (last.value != null ? last.value : last.v)
  return typeof v === 'number' ? v : null
}

function drawCharts() {
  const echarts = G.echarts
  if (!echarts) return
  for (const c of (layout.value && layout.value.components) || []) {
    if (c.type === 'kpi' || c._error || c._loading) continue
    const el = chartRefs[c.id]
    if (!el) continue
    try {
      if (chartInstances[c.id]) chartInstances[c.id].dispose()
      const inst = echarts.init(el)
      chartInstances[c.id] = inst
      const arr = seriesArray(c._points)
      const ratio = isRatio(c)
      inst.setOption({
        grid: { left: 48, right: 16, top: 24, bottom: 28 },
        tooltip: { trigger: 'axis' },
        xAxis: { type: 'category', data: arr.map(p => p[0]), axisLabel: { fontSize: 10 } },
        yAxis: { type: 'value', axisLabel: { fontSize: 10 } },
        series: [{
          type: c.type === 'bar' ? 'bar' : 'line',
          areaStyle: c.type === 'area' ? {} : undefined,
          data: arr.map(p => ratio ? p[1] * 100 : p[1]),
          showSymbol: false,
          lineStyle: { width: 1.5 }
        }]
      }, true)
    } catch (e) { /* 单组件渲染失败不拖垮整页 */ }
  }
}

function seriesArray(d) {
  let arr = null
  if (d && d.series && typeof d.series === 'object') {
    const key = Object.keys(d.series)[0]
    arr = key ? d.series[key] : null
  }
  if (!arr) return []
  return arr.map(p => {
    const ts = p.bucket_start || p.t || ''
    const v = p.value != null ? p.value : p.v
    return [String(ts).replace('T', ' ').slice(5, 16), typeof v === 'number' ? v : 0]
  })
}
function isRatio(c) {
  const m = catalog.value.find(x => x.metric === (c.binding && c.binding.metric))
  return !!(m && m.unit === 'ratio')
}

// ---- editor ----
function openEditor(d) {
  editorError.value = ''
  editorName.value = d ? d.name : t('default_name')
  const cur = d ? dashboards.value.find(x => x.id === d.id) : null
  editorRepo.value = cur ? cur.repo_key || '' : ''
  editingId.value = d ? d.id : 0
  const src = cur && cur.layout ? cur.layout.components : []
  editorComponents.value = src.map(c => ({
    _key: 'k' + (++compSeq),
    id: c.id, type: c.type,
    binding: JSON.parse(JSON.stringify(c.binding || {})),
    layout: c.layout ? { ...c.layout } : null
  }))
  if (!editorComponents.value.length) addComponent()
  editorOpen.value = true
}

function addComponent() {
  const n = editorComponents.value.length
  editorComponents.value.push({
    _key: 'k' + (++compSeq),
    id: 'c' + (n + 1) + '_' + Date.now().toString(36),
    type: 'line',
    binding: { metric: catalog.value.length ? catalog.value[0].metric : 'task_success_rate', range: '24h', dims: {} },
    layout: { x: (n % 2) * 6, y: Math.floor(n / 2) * 8, w: 6, h: 8 }
  })
}
function removeComponent(i) { editorComponents.value.splice(i, 1) }
function onMetricChange(c) {
  if (!c.binding) c.binding = {}
  if (!c.binding.dims) c.binding.dims = {}
  const dims = metricDims(c)
  for (const k in c.binding.dims) {
    if (!dims.includes(k)) delete c.binding.dims[k]
  }
}

function componentPayload(c, i) {
  const b = c.binding || {}
  const binding = { range: b.range || '24h' }
  if (c.type === 'table') {
    binding.source = b.source || 'logs'
  } else {
    binding.metric = b.metric
  }
  if (b.dims && Object.keys(b.dims).length) binding.dims = b.dims
  if (c.type !== 'table') {
    if (b.split_by != null && b.split_by !== '') binding.split_by = b.split_by
    if (b.reduce != null && b.reduce !== '') binding.reduce = b.reduce
  }
  return {
    id: c.id || 'c' + (i + 1),
    type: c.type,
    binding,
    layout: c.layout || { x: (i % 2) * 6, y: Math.floor(i / 2) * 8, w: 6, h: 8 }
  }
}

async function saveDashboard() {
  editorError.value = ''
  const comps = editorComponents.value.map(componentPayload)
  const body = {
    name: editorName.value.trim(),
    repo_key: editorRepo.value,
    layout: { schema_version: 1, title: editorName.value.trim(), grid: { cols: GRID_COLS }, components: comps }
  }
  try {
    if (editingId.value) {
      await G.API.put('/obs/dashboards/' + editingId.value, body)
    } else {
      const created = await G.API.post('/obs/dashboards', body)
      if (created && created.id) currentId.value = created.id
    }
    editorOpen.value = false
    await loadDashboards()
  } catch (e) {
    const msg = e && e.body && e.body.message ? e.body.message : (e && e.message || String(e))
    editorError.value = t('save_failed') + ': ' + msg
  }
}

async function removeCurrent() {
  if (!currentId.value) return
  if (!window.confirm(t('confirm_delete'))) return
  try {
    await G.API.del('/obs/dashboards/' + currentId.value)
    currentId.value = 0
    await loadDashboards()
  } catch (e) {
    error.value = t('delete_failed')
  }
}

// ---- lifecycle ----
onMounted(async function () {
  await Promise.all([loadCatalog(), loadRepos()])
  await loadDashboards()
})
onBeforeUnmount(function () {
  destroyCharts()
})

defineExpose({})
</script>

<style scoped>
.udb-wrap { padding: 0 4px; }
.udb-head { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 14px; }
.udb-headL { display: flex; align-items: center; gap: 12px; min-width: 0; }
.udb-headL h2 { margin: 0; font-size: 16px; }
.udb-headR { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.udb-dashsel { min-width: 180px; }
.udb-grid { display: grid; grid-template-columns: repeat(12, 1fr); gap: 12px; }
.udb-cell { background: var(--c-bg-elevated); border: 1px solid var(--glass-border); border-radius: 8px; padding: 10px 12px; overflow: hidden; }
.udb-cell-h { font-size: 12px; color: var(--c-text-2); margin-bottom: 6px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.udb-cell-body { position: relative; height: calc(100% - 24px); min-height: 60px; }
.udb-chart { width: 100%; height: 100%; min-height: 60px; }
.udb-kpi { display: flex; align-items: baseline; gap: 6px; padding: 12px 0; }
.udb-kpi-v { font-size: 28px; font-weight: 700; }
.udb-kpi-u { font-size: 13px; color: var(--c-text-2); }
.udb-cell-err { color: var(--c-danger); font-size: 12px; padding: 12px 0; }
.udb-loading, .udb-empty { color: var(--c-text-2); font-size: 13px; padding: 18px 0; }
.udb-error { color: var(--c-danger); font-size: 13px; margin: 8px 0; }
/* 弹窗：垂直居中不贴顶 */
.udb-modal-mask { position: fixed; inset: 0; background: rgba(0,0,0,.42); display: flex; align-items: center; justify-content: center; z-index: 100; }
.udb-modal { background: var(--c-bg-elevated); border-radius: 10px; width: min(760px, calc(100vw - 48px)); max-height: calc(100vh - 48px); display: flex; flex-direction: column; }
.udb-modal-h { display: flex; justify-content: space-between; align-items: center; padding: 12px 16px; border-bottom: 1px solid var(--glass-border); }
.udb-modal-h span { font-weight: 600; }
.udb-modal-b { padding: 14px 16px; overflow-y: auto; }
.udb-modal-f { display: flex; justify-content: flex-end; gap: 8px; padding: 12px 16px; border-top: 1px solid var(--glass-border); }
.udb-frow { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; }
.udb-frow > span { width: 90px; font-size: 12px; color: var(--c-text-2); flex-shrink: 0; }
.udb-frow input, .udb-frow select { flex: 1; min-width: 0; }
.udb-comps { margin-bottom: 10px; }
.udb-comp { border: 1px solid var(--glass-border); border-radius: 8px; padding: 10px; margin-bottom: 10px; }
.udb-comp-h { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; font-size: 12px; color: var(--c-text-2); }
.udb-comp-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 10px; }
.udb-comp-grid label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; }
.udb-comp-grid label > span { color: var(--c-text-2); }
.udb-genmodal { width: min(560px, calc(100vw - 48px)); }
.udb-genreq { display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; }
.udb-genreq > span { font-size: 12px; color: var(--c-text-2); }
.udb-genreq textarea { width: 100%; resize: vertical; }
.udb-tablewrap { overflow: auto; max-height: 100%; }
.udb-table { width: 100%; font-size: 11px; border-collapse: collapse; table-layout: fixed; }
.udb-table th { text-align: left; color: var(--c-text-2); font-weight: 500; padding: 3px 6px; border-bottom: 1px solid var(--glass-border); white-space: nowrap; }
.udb-table td { padding: 3px 6px; border-bottom: 1px solid var(--glass-border); word-break: break-word; vertical-align: top; }
.udb-tablemsg { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.udb-tableempty { color: var(--c-text-3); text-align: center; }
</style>
