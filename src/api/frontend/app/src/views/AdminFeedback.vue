<template>
  <section class="afb">
    <!-- 分组概览：渠道 / 系统 / 插件版本（点桶即筛选，空串归入「未知」） -->
    <div class="afb-groups">
      <div v-for="g in GROUPS" :key="g.key" class="afb-group">
        <div class="afb-group-h">{{ t(g.title) }}</div>
        <div v-if="!buckets(g).length" class="afb-hint">{{ t('feedback.empty') }}</div>
        <div v-for="b in buckets(g)" :key="b.name" class="afb-bar">
          <button
            class="afb-bar-name"
            :class="{ act: filters[g.filterKey] === b.name }"
            @click="pick(g.filterKey, b.name)"
          >
            {{ b.label }}
          </button>
          <div class="afb-bar-track"><span :style="{ width: b.pct + '%' }"></span></div>
          <span class="afb-bar-num">{{ b.count }}</span>
        </div>
      </div>
    </div>

    <!-- 筛选栏 -->
    <div class="afb-filters">
      <label class="afb-f">
        <span>{{ t('feedback.filter_channel') }}</span>
        <select v-model="filters.channel" class="afb-input" @change="reload()">
          <option value="">{{ t('feedback.filter_all') }}</option>
          <option v-for="c in CHANNELS" :key="c" :value="c">{{ labelOf(c) }}</option>
          <option value="unknown">{{ t('feedback.bucket_unknown') }}</option>
        </select>
      </label>
      <label class="afb-f">
        <span>{{ t('feedback.filter_os') }}</span>
        <select v-model="filters.os" class="afb-input" @change="reload()">
          <option value="">{{ t('feedback.filter_all') }}</option>
          <option v-for="o in OS" :key="o" :value="o">{{ o }}</option>
          <option value="unknown">{{ t('feedback.bucket_unknown') }}</option>
        </select>
      </label>
      <label class="afb-f">
        <span>{{ t('feedback.filter_plugin_version') }}</span>
        <input
          v-model="filters.plugin_version"
          class="afb-input"
          :placeholder="t('feedback.filter_plugin_version_ph')"
          @keydown.enter="reload()"
        />
      </label>
      <label class="afb-f">
        <span>{{ t('feedback.filter_status') }}</span>
        <select v-model="filters.status" class="afb-input" @change="reload()">
          <option value="">{{ t('feedback.filter_all') }}</option>
          <option v-for="s in STATUSES" :key="s" :value="s">{{ statusLabel(s) }}</option>
        </select>
      </label>
      <label class="afb-f">
        <span>{{ t('feedback.filter_source') }}</span>
        <select v-model="filters.source" class="afb-input" @change="reload()">
          <option value="">{{ t('feedback.filter_all') }}</option>
          <option value="user">{{ t('feedback.source_user') }}</option>
          <option value="agent">{{ t('feedback.source_agent') }}</option>
        </select>
      </label>
      <button class="afb-btn" @click="reload()">{{ t('feedback.search') }}</button>
      <button class="afb-btn afb-btn-o" @click="reset()">{{ t('feedback.filter_reset') }}</button>
    </div>

    <p class="afb-sub">{{ t('feedback.total', { total: total }) }}</p>
    <p v-if="loading" class="afb-hint">{{ t('feedback.loading') }}</p>
    <p v-if="error" class="afb-err">{{ error }}</p>

    <div v-if="!loading && !items.length" class="afb-hint">{{ t('feedback.no_results') }}</div>
    <table v-if="items.length" class="afb-tbl">
      <thead>
        <tr>
          <th>ID</th>
          <th>{{ t('feedback.col_title') }}</th>
          <th>{{ t('feedback.col_status') }}</th>
          <th>{{ t('feedback.col_channel') }}</th>
          <th>{{ t('feedback.col_os') }}</th>
          <th>{{ t('feedback.col_plugin_version') }}</th>
          <th>{{ t('feedback.col_source') }}</th>
          <th>{{ t('feedback.col_created') }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="it in items" :key="it.id">
          <td>{{ it.id }}</td>
          <td class="afb-title">
            <div>{{ it.title || '—' }}</div>
            <div class="afb-desc">{{ it.description || '' }}</div>
          </td>
          <td>{{ statusLabel(it.status) }}</td>
          <td>{{ it.client_channel || t('feedback.bucket_unknown') }}</td>
          <td>{{ it.client_os || t('feedback.bucket_unknown') }}</td>
          <td class="afb-mono">{{ it.plugin_version || t('feedback.bucket_unknown') }}</td>
          <td>{{ it.source === 'agent' ? t('feedback.source_agent') : t('feedback.source_user') }}</td>
          <td class="afb-mono">{{ (it.created_at || '').slice(0, 16).replace('T', ' ') }}</td>
        </tr>
      </tbody>
    </table>

    <div v-if="totalPages > 1" class="afb-pager">
      <button class="afb-btn afb-btn-o" :disabled="page <= 0" @click="turn(page - 1)">
        {{ t('feedback.prev') }}
      </button>
      <span>{{ page + 1 }} / {{ totalPages }}</span>
      <button
        class="afb-btn afb-btn-o"
        :disabled="page >= totalPages - 1"
        @click="turn(page + 1)"
      >
        {{ t('feedback.next') }}
      </button>
    </div>
  </section>
</template>

<script setup>
import { onMounted, reactive, ref } from 'vue'

// 反馈管理（Issue #4588）：管理端按 渠道 / 系统 / 插件版本（+状态/来源）筛选与分组。
// 端点不在 /api/admin 前缀下（/api/feedback/list|stats 本身 require_admin），
// 因此走 api() 的绝对路径分支。
const props = defineProps({ api: { type: Function, required: true } })

const CHANNELS = ['dsh', 'aishell']
const OS = ['windows', 'macos', 'linux']
const STATUSES = ['open', 'in_progress', 'resolved', 'closed']
const GROUPS = [
  { key: 'byChannel', title: 'feedback.group_channel', filterKey: 'channel' },
  { key: 'byOs', title: 'feedback.group_os', filterKey: 'os' },
  { key: 'byPluginVersion', title: 'feedback.group_plugin_version', filterKey: 'plugin_version' },
]
const UNKNOWN = 'unknown'
// 后端 byPluginVersion 按 Top-N 截断（自由文本版本号基数无界），其余归并到这个聚合桶；
// 它不是可筛选的真实版本号，点它不产生筛选。
const OTHER = 'other'

const langVer = ref(0)
try {
  window.addEventListener('grape:langchange', () => {
    langVer.value += 1
  })
} catch (e) {
  /* 忽略 */
}

function t(key, params) {
  void langVer.value
  try {
    const v = window.I18N && window.I18N.t('admin.' + key, params || {})
    if (v && v !== 'admin.' + key) return v
  } catch (e) {
    /* 忽略 */
  }
  return key
}

const items = ref([])
const stats = ref({})
const total = ref(0)
const page = ref(0)
const size = 20
const totalPages = ref(1)
const loading = ref(false)
const error = ref('')
const filters = reactive({ channel: '', os: '', plugin_version: '', status: '', source: '' })

function labelOf(name) {
  if (!name || name === UNKNOWN) return t('feedback.bucket_unknown')
  if (name === OTHER) return t('feedback.bucket_other')
  return name
}

function buckets(g) {
  const raw = stats.value[g.key] || {}
  const list = Object.keys(raw).map((name) => ({ name, count: raw[name] }))
  const max = list.reduce((m, b) => Math.max(m, b.count), 0) || 1
  return list
    .sort((a, b) => b.count - a.count || String(a.name).localeCompare(String(b.name)))
    .map((b) => ({ ...b, label: labelOf(b.name), pct: Math.round((b.count / max) * 100) }))
}

function statusLabel(st) {
  const map = {
    open: t('feedback.status_open'),
    in_progress: t('feedback.status_in_progress'),
    resolved: t('feedback.status_resolved'),
    closed: t('feedback.status_closed'),
  }
  return map[st] || st
}

function pick(key, name) {
  // 点分组桶 = 切换该过滤（再点一次取消）；聚合桶 other 不是真实取值 → 不下钻
  if (name === OTHER) return
  filters[key] = filters[key] === name ? '' : name
  reload()
}

function query() {
  // 页号必须取真实值：写死 page=0 会让「下一页」只翻指示器、列表永远第一页（#4588 复审）
  const qs = [`page=${page.value}`, `size=${size}`]
  for (const k of ['channel', 'os', 'plugin_version', 'status', 'source']) {
    const v = (filters[k] || '').trim()
    if (v) qs.push(`${k}=${encodeURIComponent(v)}`)
  }
  return qs.join('&')
}

async function loadStats() {
  try {
    stats.value = await props.api('/api/feedback/stats')
  } catch (e) {
    stats.value = {}
  }
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const r = await props.api('/api/feedback/list?' + query())
    items.value = r.items || []
    total.value = r.total || 0
    totalPages.value = Math.max(1, Math.ceil(total.value / size))
    if (r.stats) stats.value = r.stats
    else await loadStats()
  } catch (e) {
    error.value = `${t('feedback.load_failed')}：${e.message || e}`
    items.value = []
    total.value = 0
  } finally {
    loading.value = false
  }
}

function reload() {
  page.value = 0
  load()
}

function turn(p) {
  page.value = p
  load()
}

function reset() {
  filters.channel = ''
  filters.os = ''
  filters.plugin_version = ''
  filters.status = ''
  filters.source = ''
  reload()
}

onMounted(() => {
  load()
})
</script>

<style scoped>
.afb {
  max-width: 1100px;
}
.afb-groups {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 12px;
  margin-bottom: 16px;
}
.afb-group {
  background: var(--c);
  border-radius: 12px;
  box-shadow: var(--sh);
  padding: 12px 14px;
}
.afb-group-h {
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  color: var(--t3);
  margin-bottom: 8px;
}
.afb-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 6px 0;
}
.afb-bar-name {
  flex: 0 0 110px;
  text-align: left;
  border: 0;
  background: none;
  padding: 0;
  font-size: 13px;
  color: var(--a-text);
  cursor: pointer;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.afb-bar-name.act {
  font-weight: 600;
  text-decoration: underline;
}
.afb-bar-track {
  flex: 1;
  height: 6px;
  border-radius: 3px;
  background: var(--chip-bg);
  overflow: hidden;
}
.afb-bar-track span {
  display: block;
  height: 100%;
  background: var(--a);
}
.afb-bar-num {
  flex: 0 0 36px;
  text-align: right;
  font-size: 12.5px;
  color: var(--t2);
}
.afb-filters {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 10px;
  margin-bottom: 8px;
}
.afb-f {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--t2);
}
.afb-input {
  min-width: 140px;
  padding: 7px 9px;
  border: 1px solid var(--b-strong);
  border-radius: 8px;
  font-size: 13px;
  color: var(--t);
  background: var(--c);
}
.afb-input:focus {
  outline: none;
  border-color: var(--a-text);
  box-shadow: 0 0 0 3px var(--hover-accent);
}
.afb-btn {
  padding: 8px 16px;
  border: 0;
  border-radius: 980px;
  background: var(--a);
  color: var(--on-accent);
  cursor: pointer;
  font-size: 13px;
  font-weight: 500;
}
.afb-btn-o {
  background: var(--c);
  color: var(--a-text);
  border: 1px solid var(--b-strong);
}
.afb-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.afb-sub {
  font-size: 13px;
  color: var(--t2);
  margin: 4px 0 8px;
}
.afb-tbl {
  width: 100%;
  border-collapse: collapse;
  background: var(--c);
  border-radius: 12px;
  overflow: hidden;
  box-shadow: var(--sh);
}
.afb-tbl th,
.afb-tbl td {
  padding: 10px 12px;
  font-size: 13px;
  text-align: left;
  border-bottom: 1px solid var(--hairline);
  vertical-align: top;
}
.afb-tbl th {
  font-size: 12px;
  font-weight: 600;
  color: var(--t3);
  text-transform: uppercase;
  letter-spacing: 0.03em;
}
.afb-title > div:first-child {
  font-weight: 500;
  color: var(--t);
}
.afb-desc {
  font-size: 12px;
  color: var(--t3);
  margin-top: 2px;
  max-width: 380px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.afb-mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
}
.afb-hint {
  font-size: 13px;
  color: var(--t2);
  padding: 8px 4px;
}
.afb-err {
  font-size: 13px;
  color: var(--r);
  padding: 8px 4px;
}
.afb-pager {
  display: flex;
  align-items: center;
  gap: 12px;
  justify-content: flex-end;
  padding: 12px 0;
  font-size: 13px;
  color: var(--t2);
}
</style>