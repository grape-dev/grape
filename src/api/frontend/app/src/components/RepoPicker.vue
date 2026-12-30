<!-- 项目/仓库多选器（Issue #6713）：替代凭据绑定仓库的自由文本输入。
     数据来自后端 repo-options（当前用户已加入的全部托管仓库，按所属组织跨项目分组）。
     仓库可跨项目/跨组织绑定；项目下拉只作视图筛选，切换项目不丢弃已选仓库。
     选中标识一律用 repo_key（含平台前缀）：同名仓在两个平台各有一行时裸名无法区分
     平台，提交裸名会让后端按默认前缀落到另一个平台的同名仓。 -->
<template>
  <div class="repo-picker">
    <div class="rp-toolbar">
      <select v-if="projects.length > 1" v-model="projectFilter" class="rp-input rp-project">
        <option value="">{{ tp('repo_picker_all_projects') }}</option>
        <option v-for="p in projects" :key="optionValue(p)" :value="optionValue(p)">
          {{ projectName(p) }}
        </option>
      </select>
      <input v-model="search" class="rp-input rp-search" :placeholder="tp('repo_picker_search')" />
      <button type="button" class="bt bt-o bt-s" @click="selectAll">
        {{ tp('repo_picker_select_all') }}
      </button>
      <button type="button" class="bt bt-o bt-s" @click="clearAll">
        {{ tp('repo_picker_clear') }}
      </button>
    </div>
    <div v-if="loading" class="rp-empty">{{ tp('repo_picker_loading') }}</div>
    <div v-else-if="loadError" class="rp-empty rp-error">{{ tp('repo_picker_load_failed') }}</div>
    <div v-else-if="!projects.length" class="rp-empty">{{ tp('repo_picker_empty') }}</div>
    <div v-else-if="!visibleRepos.length" class="rp-empty">{{ tp('repo_picker_empty') }}</div>
    <div v-else class="rp-list">
      <label
        v-for="r in visibleRepos"
        :key="r.repo_key"
        class="rp-item"
        :class="{ on: isSelected(r) }"
      >
        <input type="checkbox" :checked="isSelected(r)" @change="toggle(r)" />
        <span class="rp-name" :title="r.repo_key">{{ repoName(r) }}</span>
        <span v-if="r.bound" class="rp-badge">{{ tp('repo_picker_bound') }}</span>
        <span v-if="isSelected(r)" class="rp-primary">
          <input
            type="radio"
            :name="primaryGroup"
            :checked="isPrimary(r)"
            @click.stop="makePrimary(r)"
          />
          {{ tp('repo_picker_default') }}
        </span>
      </label>
    </div>
    <div v-if="selected.length" class="rp-chips">
      <span
        v-for="k in selected"
        :key="k"
        class="rp-chip"
        :class="{ primary: k === primaryValue }"
        :title="k"
      >
        {{ chipLabel(k) }}
        <b class="rp-chip-x" @click="remove(k)">×</b>
      </span>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref, useId, watch } from 'vue'

const props = defineProps({
  modelValue: { type: Array, default: () => [] },
  primary: { type: String, default: '' },
  cid: { type: [String, Number], default: '' },
})
const emit = defineEmits(['update:modelValue', 'update:primary'])

// 默认仓单选组按实例隔离：卡片编辑与新建表单可能同时挂载两个 picker，
// 同名 name 会让浏览器把它们并成一组，选中一处会清掉另一处的选中态。
const primaryGroup = 'rp-primary-' + useId()

const G = globalThis
function tp(key) {
  const full = 'runtimes.label.' + key
  return G.I18N && G.I18N.t ? G.I18N.t(full) : key
}
function projectName(p) {
  const n = (p && p.project_name) || ''
  return n || tp('repo_picker_personal_space')
}

// 个人空间分组的 project_id 是空串，与「全部项目」的 option value 撞车——
// 选「个人空间」等同不过滤。给个人空间独立哨兵：下拉取值与筛选都认它。
const PERSONAL = '__personal__'
function optionValue(p) {
  return p.is_personal || !p.project_id ? PERSONAL : p.project_id
}

const loading = ref(false)
const loadError = ref(false)
const projects = ref([])
const projectFilter = ref('')
const search = ref('')

const allRepos = computed(() => {
  const out = []
  ;(projects.value || []).forEach((p) => {
    ;(p.repos || []).forEach((r) => out.push(r))
  })
  return out
})
// 候选里出现同名仓（不同平台）时裸名无法区分，展示退到带前缀的 repo_key。
const sameNameCount = computed(() => {
  const counts = {}
  allRepos.value.forEach((r) => {
    const n = String(r.full_name || '')
    counts[n] = (counts[n] || 0) + 1
  })
  return counts
})
function repoName(r) {
  const name = String((r && r.full_name) || '')
  return sameNameCount.value[name] > 1 ? r.repo_key : name
}
function chipLabel(k) {
  const hit = allRepos.value.filter((r) => r.repo_key === k)[0]
  return hit ? repoName(hit) : k
}

// 存量绑定的裸名（单仓时代写入）在候选唯一命中时归一为带前缀 key；
// 命中多个平台时保持原值——不替用户猜平台。
function normalize(v) {
  const s = String(v || '').trim()
  if (!s) return ''
  if (s.indexOf(':') >= 0) return s
  const hit = allRepos.value.filter((r) => String(r.full_name || '') === s)
  return hit.length === 1 ? hit[0].repo_key : s
}
const selected = computed(() => {
  const out = []
  ;(props.modelValue || []).forEach((v) => {
    const k = normalize(v)
    if (k && out.indexOf(k) < 0) out.push(k)
  })
  return out
})
const primaryValue = computed(() => {
  const p = normalize(props.primary)
  return p && selected.value.indexOf(p) >= 0 ? p : selected.value[0] || ''
})

const visibleRepos = computed(() => {
  const pid = projectFilter.value
  const q = search.value.trim().toLowerCase()
  return allRepos.value.filter((r) => {
    if (pid === PERSONAL) {
      // 个人空间 = 不属于任何项目的仓库（分组 project_id 为空串）。
      if (r._project_id) return false
    } else if (pid && r._project_id !== pid) {
      return false
    }
    if (!q) return true
    return (
      String(r.full_name || '').toLowerCase().indexOf(q) >= 0 ||
      String(r.repo_key || '').toLowerCase().indexOf(q) >= 0 ||
      String(r._project_name || '').toLowerCase().indexOf(q) >= 0
    )
  })
})

function isSelected(r) {
  return selected.value.indexOf(r.repo_key) >= 0
}
function isPrimary(r) {
  return primaryValue.value === r.repo_key
}
function emitSelection(keys, primary) {
  const list = []
  keys.forEach((k) => {
    if (k && list.indexOf(k) < 0) list.push(k)
  })
  const p = primary && list.indexOf(primary) >= 0 ? primary : list[0] || ''
  emit('update:modelValue', list)
  emit('update:primary', p)
}
function toggle(r) {
  const next = selected.value.slice()
  const i = next.indexOf(r.repo_key)
  if (i >= 0) next.splice(i, 1)
  else next.push(r.repo_key)
  emitSelection(next, primaryValue.value)
}
function remove(key) {
  emitSelection(
    selected.value.filter((k) => k !== key),
    primaryValue.value
  )
}
function makePrimary(r) {
  const next = selected.value.slice()
  if (next.indexOf(r.repo_key) < 0) next.push(r.repo_key)
  emitSelection(next, r.repo_key)
}
function selectAll() {
  const next = selected.value.slice()
  visibleRepos.value.forEach((r) => {
    if (next.indexOf(r.repo_key) < 0) next.push(r.repo_key)
  })
  emitSelection(next, primaryValue.value)
}
function clearAll() {
  emitSelection([], '')
}

// 候选到位后把外部传入的裸名补齐成带前缀 key，父组件持有的即最终提交值。
function canonicalize() {
  const raw = (props.modelValue || []).map((v) => String(v || '').trim()).filter(Boolean)
  const norm = selected.value
  const changed = norm.length !== raw.length || norm.some((k, i) => k !== raw[i])
  if (changed && norm.length) emitSelection(norm, normalize(props.primary) || norm[0])
}

function load() {
  loading.value = true
  loadError.value = false
  // 不按当前组织收窄：仓库可跨项目/跨组织绑定，项目下拉只在前端做视图筛选。
  const qs = '?org_id=&project_id=&cid=' + encodeURIComponent(props.cid || '')
  G.API.get('/settings/runtime-credentials/repo-options' + qs)
    .then((d) => {
      projects.value = (d && d.projects) || []
      projects.value.forEach((p) => {
        ;(p.repos || []).forEach((r) => {
          r._project_id = p.project_id
          r._project_name = p.project_name
        })
      })
      canonicalize()
    })
    .catch((e) => {
      projects.value = []
      loadError.value = true
      console.warn('[RepoPicker] repo-options load failed', e)
    })
    .finally(() => {
      loading.value = false
    })
}

watch(() => props.cid, load)
onMounted(load)
</script>

<style scoped>
.repo-picker {
  border: 1px solid var(--c-border);
  border-radius: 8px;
  padding: 8px;
  background: var(--c-card);
}
.rp-toolbar {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.rp-input {
  padding: 5px 8px;
  border: 1px solid var(--c-border);
  border-radius: 6px;
  font-size: 12px;
  background: var(--c-bg-elevated);
  color: var(--t, #111);
}
.rp-project {
  max-width: 160px;
}
.rp-search {
  flex: 1;
  min-width: 120px;
}
.rp-list {
  max-height: 220px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.rp-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 6px;
  border-radius: 6px;
  font-size: 12px;
  cursor: pointer;
}
.rp-item.on {
  background: color-mix(in srgb, var(--a, #3b82f6) 10%, transparent);
}
.rp-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rp-badge {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--c-success-soft);
  color: var(--c-success);
}
.rp-primary {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11px;
  color: var(--t3, #666);
}
.rp-empty {
  padding: 12px;
  text-align: center;
  font-size: 12px;
  color: var(--t3, #888);
}
.rp-error {
  color: var(--r, #d93025);
}
.rp-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}
.rp-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--bg, #f3f4f6);
  border: 1px solid var(--c-border);
  font-size: 11px;
}
.rp-chip.primary {
  border-color: var(--a, #3b82f6);
  color: var(--a, #3b82f6);
}
.rp-chip-x {
  cursor: pointer;
  color: var(--t3, #888);
}
</style>