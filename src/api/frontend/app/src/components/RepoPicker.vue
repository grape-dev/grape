<!-- 项目/仓库多选器（Issue #6713）：替代凭据绑定仓库的自由文本输入。
     数据来自后端 repo-options（当前用户已加入的全部托管仓库，按所属组织跨项目分组）。
     仓库可跨项目/跨组织绑定；项目下拉只作视图筛选，切换项目不丢弃已选仓库。 -->
<template>
  <div class="repo-picker">
    <div class="rp-toolbar">
      <select v-if="projects.length > 1" v-model="projectFilter" class="rp-input rp-project">
        <option value="">{{ tp('repo_picker_all_projects') }}</option>
        <option v-for="p in projects" :key="p.project_id" :value="p.project_id">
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
        <span class="rp-name">{{ r.full_name }}</span>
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
        v-for="r in selected"
        :key="r"
        class="rp-chip"
        :class="{ primary: r === primaryValue }"
      >
        {{ r }}
        <b class="rp-chip-x" @click="remove(r)">×</b>
      </span>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref, useId, watch } from 'vue'

const props = defineProps({
  modelValue: { type: Array, default: () => [] },
  primary: { type: String, default: '' },
  orgId: { type: String, default: '' },
  cid: { type: [String, Number], default: '' },
})
const emit = defineEmits(['update:modelValue', 'update:primary', 'update:available'])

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
function bare(k) {
  const s = String(k || '')
  return s.indexOf(':') >= 0 ? s.slice(s.indexOf(':') + 1) : s
}

const loading = ref(false)
const projects = ref([])
const projectFilter = ref('')
const search = ref('')

const selected = computed(() => {
  const out = []
  ;(props.modelValue || []).forEach((k) => {
    const b = bare(k).trim()
    if (b && out.indexOf(b) < 0) out.push(b)
  })
  return out
})
const primaryValue = computed(() => {
  const p = bare(props.primary).trim()
  return p && selected.value.indexOf(p) >= 0 ? p : selected.value[0] || ''
})

const allRepos = computed(() => {
  const out = []
  ;(projects.value || []).forEach((p) => {
    ;(p.repos || []).forEach((r) => out.push(r))
  })
  return out
})
const visibleRepos = computed(() => {
  const pid = projectFilter.value
  const q = search.value.trim().toLowerCase()
  return allRepos.value.filter((r) => {
    if (pid && r._project_id !== pid) return false
    if (!q) return true
    return (
      String(r.full_name || '').toLowerCase().indexOf(q) >= 0 ||
      String(r._project_name || '').toLowerCase().indexOf(q) >= 0
    )
  })
})

function isSelected(r) {
  return selected.value.indexOf(r.full_name) >= 0
}
function isPrimary(r) {
  return primaryValue.value === r.full_name
}
function emitSelection(names, primary) {
  const list = []
  names.forEach((n) => {
    if (n && list.indexOf(n) < 0) list.push(n)
  })
  const p = primary && list.indexOf(primary) >= 0 ? primary : list[0] || ''
  emit('update:modelValue', list)
  emit('update:primary', p)
}
function toggle(r) {
  const next = selected.value.slice()
  const i = next.indexOf(r.full_name)
  if (i >= 0) next.splice(i, 1)
  else next.push(r.full_name)
  emitSelection(next, primaryValue.value)
}
function remove(name) {
  emitSelection(
    selected.value.filter((n) => n !== name),
    primaryValue.value
  )
}
function makePrimary(r) {
  const next = selected.value.slice()
  if (next.indexOf(r.full_name) < 0) next.push(r.full_name)
  emitSelection(next, r.full_name)
}
function selectAll() {
  const next = selected.value.slice()
  visibleRepos.value.forEach((r) => {
    if (next.indexOf(r.full_name) < 0) next.push(r.full_name)
  })
  emitSelection(next, primaryValue.value)
}
function clearAll() {
  emitSelection([], '')
}

function load() {
  loading.value = true
  // 不按当前组织收窄：仓库可跨项目/跨组织绑定，项目下拉只在前端做视图筛选。
  const qs =
    '?org_id=&project_id=&cid=' +
    encodeURIComponent(props.cid || '')
  G.API.get('/settings/runtime-credentials/repo-options' + qs)
    .then((d) => {
      projects.value = (d && d.projects) || []
      projects.value.forEach((p) => {
        ;(p.repos || []).forEach((r) => {
          r._project_id = p.project_id
          r._project_name = p.project_name
        })
      })
      emit('update:available', allRepos.value.length > 0)
    })
    .catch(() => {
      projects.value = []
      emit('update:available', false)
    })
    .finally(() => {
      loading.value = false
    })
}

watch(() => [props.orgId, props.cid], load)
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