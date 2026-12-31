<!--
  可搜索下拉：触发器默认只显示当前值，点击后才弹出面板，搜索框在面板里（Issue #5137）。
  之前把搜索框常驻在下拉旁边，占掉整行、看着像独立输入框，用户会觉得「漏在外面」；
  这里改成「点开才出现搜索」，与历史交互一致。

  Props.options: [{ value, name, label }]，name 用于匹配、label 用于展示（可带 🔒 等装饰）。
  过滤逻辑复用 lib/branchFilter.js 的 filterBranchesByKeyword，保证与其它入口同口径。
-->
<template>
  <span class="agss" :class="{ 'is-open': open }">
    <button
      ref="btn"
      type="button"
      class="agss-trigger"
      :class="{ 'is-error': !!errorText }"
      :disabled="disabled"
      :title="selectedLabel || placeholder"
      :aria-expanded="open ? 'true' : 'false'"
      :aria-controls="pid"
      @click.stop="toggle"
      @keydown.down.prevent="openMenu()"
      @keydown.esc="close"
    >
      <span class="agss-value" :class="{ 'is-placeholder': !selectedLabel }">{{
        selectedLabel || placeholder
      }}</span>
      <span class="agss-caret" aria-hidden="true">▾</span>
    </button>
    <Teleport to="body">
      <div v-if="open" :id="pid" ref="menu" class="agss-menu" role="listbox" :style="menuStyle" @click.stop>
        <div class="agss-searchwrap">
          <input
            ref="inp"
            v-model="keyword"
            type="search"
            class="agss-search"
            :placeholder="searchPlaceholder || placeholder"
            :aria-label="searchPlaceholder || placeholder"
            @keydown.down.prevent="moveActive(1)"
            @keydown.up.prevent="moveActive(-1)"
            @keydown.enter.prevent="onEnter"
            @keydown.esc.prevent="close"
          />
          <button v-if="keyword" type="button" class="agss-search-clear" aria-label="clear" @click="keyword = ''">
            ✕
          </button>
        </div>
        <div v-if="loading" class="agss-hint">{{ loadingText }}</div>
        <div v-else-if="errorText" class="agss-hint agss-hint--err">
          {{ errorText }}
          <button v-if="retryText" type="button" class="agss-retry" @click="$emit('retry')">{{ retryText }}</button>
        </div>
        <template v-else>
          <template v-for="it in displayItems" :key="it.key">
            <div v-if="it.type === 'group'" class="agss-group">{{ it.label }}</div>
            <button
              v-else
              :id="pid + '-opt-' + it.idx"
              type="button"
              class="agss-option"
              :class="{ 'is-active': it.idx === activeIndex, 'is-selected': it.option.value === modelValue }"
              role="option"
              :aria-selected="it.option.value === modelValue"
              :title="it.option.label || it.option.name"
              @mouseenter="activeIndex = it.idx"
              @click.stop="choose(it.option.value)"
            >
              <span v-if="it.option.icon" class="agss-opt-icon" v-html="it.option.icon"></span>
              <span class="agss-opt-text">{{ it.option.label || it.option.name }}</span>
            </button>
          </template>
          <div v-if="!filtered.length" class="agss-hint">{{ emptyText }}</div>
        </template>
      </div>
    </Teleport>
  </span>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { filterBranchesByKeyword } from '../lib/branchFilter.js'

const props = defineProps({
  modelValue: { type: String, default: '' },
  options: { type: Array, default: () => [] },
  placeholder: { type: String, default: '' },
  searchPlaceholder: { type: String, default: '' },
  loading: { type: Boolean, default: false },
  loadingText: { type: String, default: '' },
  emptyText: { type: String, default: '' },
  errorText: { type: String, default: '' },
  retryText: { type: String, default: '' },
  disabled: { type: Boolean, default: false },
})

const emit = defineEmits(['update:modelValue', 'retry', 'open'])

const open = ref(false)
const keyword = ref('')
const activeIndex = ref(0)
const btn = ref(null)
const menu = ref(null)
const inp = ref(null)
const menuStyle = ref({ top: '0px', left: '0px' })
const pid = `agss-${Math.random().toString(36).slice(2, 9)}`
const MENU_H_GUESS = 320

const selectedLabel = computed(() => {
  const hit = props.options.find((o) => o.value === props.modelValue)
  return hit ? hit.label || hit.name : ''
})
const filtered = computed(() => {
  return filterBranchesByKeyword(props.options, keyword.value)
})
// 平台分组（与工作台左上角仓库下拉同口径）：选项带 group 时按组展示，
// 搜索到只剩一条时该所在的组标题仍然保留，用户能看出这条仓库来自哪个平台。
const displayItems = computed(() => {
  const out = []
  let last = ''
  filtered.value.forEach((o, idx) => {
    const g = o.group || ''
    if (g && g !== last) {
      out.push({ type: 'group', label: g, key: 'g' + idx + ':' + g })
      last = g
    }
    out.push({ type: 'opt', option: o, idx, key: 'o' + idx + ':' + o.value })
  })
  return out
})

watch(keyword, () => {
  activeIndex.value = 0
})
watch(displayItems, () => {
  if (open.value) nextTick(place)
})

function place() {
  const el = btn.value
  if (!el) return
  const r = el.getBoundingClientRect()
  const vw = window.innerWidth || 1024
  const vh = window.innerHeight || 768
  const width = Math.min(Math.round(r.width), vw - 16)
  const left = Math.max(8, Math.min(r.left, vw - width - 8))
  const mh = menu.value
    ? Math.min(menu.value.scrollHeight, MENU_H_GUESS)
    : MENU_H_GUESS
  let top = r.bottom + 4
  if (top + mh > vh - 8) top = Math.max(8, r.top - mh - 4)
  menuStyle.value = {
    top: `${Math.round(top)}px`,
    left: `${Math.round(left)}px`,
    width: `${Math.round(width)}px`,
    minWidth: `${Math.round(width)}px`,
    maxWidth: `${Math.round(width)}px`,
  }
}

function onDoc() {
  close()
}
function onViewport() {
  if (open.value) place()
}

function openMenu() {
  if (props.disabled) return
  keyword.value = ''
  const idx = props.options.findIndex((o) => o.value === props.modelValue)
  activeIndex.value = idx >= 0 ? idx : 0
  open.value = true
  place()
  emit('open')
  document.addEventListener('click', onDoc)
  window.addEventListener('scroll', onViewport, true)
  window.addEventListener('resize', onViewport)
  nextTick(() => {
    place()
    if (inp.value) inp.value.focus()
  })
}
function toggle() {
  if (props.disabled) return
  if (open.value) close()
  else openMenu()
}
function moveActive(delta) {
  const total = filtered.value.length
  if (!total) return
  activeIndex.value = (activeIndex.value + delta + total) % total
}
function onEnter() {
  const opt = filtered.value[activeIndex.value]
  if (opt) choose(opt.value)
}
function close() {
  open.value = false
  keyword.value = ''
  document.removeEventListener('click', onDoc)
  window.removeEventListener('scroll', onViewport, true)
  window.removeEventListener('resize', onViewport)
}
function choose(value) {
  close()
  emit('update:modelValue', value)
}
onMounted(() => {})
onBeforeUnmount(() => close())
</script>

<style scoped>
.agss {
  display: inline-flex;
  flex: 1;
  min-width: 0;
  max-width: 280px;
}
.agss-trigger {
  display: inline-flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  width: 100%;
  max-width: 280px;
  padding: 7px 12px;
  border: 1px solid var(--hairline);
  border-radius: 10px;
  background: var(--bg);
  color: var(--t);
  font-size: 13px;
  font-family: inherit;
  cursor: pointer;
  outline: none;
}
.agss-trigger:hover {
  border-color: var(--t3);
}
.agss-trigger.is-error {
  border-color: var(--r);
}
.agss-value {
  overflow-wrap: anywhere;
  word-break: break-word;
  white-space: normal;
  min-width: 0;
}
.agss-value.is-placeholder {
  color: var(--t3);
}
.agss-caret {
  color: var(--t3);
  font-size: 10px;
}
.agss-menu {
  position: fixed;
  z-index: 1100;
  padding: 6px;
  border: 1px solid var(--glass-border, var(--hairline));
  border-radius: 10px;
  background: var(--c-bg, #fff);
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.12);
  max-height: 320px;
  overflow: auto;
}
.agss-searchwrap {
  position: relative;
  display: flex;
  align-items: center;
  margin-bottom: 4px;
}
.agss-search {
  width: 100%;
  padding: 6px 26px 6px 10px;
  border: 1px solid var(--hairline);
  border-radius: 8px;
  font-size: 12px;
  font-family: inherit;
  background: var(--bg);
  color: var(--t);
  outline: none;
}
.agss-search-clear {
  position: absolute;
  right: 4px;
  top: 50%;
  transform: translateY(-50%);
  border: none;
  background: transparent;
  color: var(--t3);
  cursor: pointer;
  font-size: 11px;
}
.agss-search::-webkit-search-cancel-button {
  display: none;
}
.agss-group {
  padding: 6px 10px 2px;
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  color: var(--t3);
}
.agss-option {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 6px 10px;
  border: none;
  border-radius: 6px;
  background: transparent;
  color: var(--t);
  font-size: 12px;
  font-family: inherit;
  text-align: left;
  cursor: pointer;
  overflow-wrap: anywhere;
  word-break: break-word;
  white-space: normal;
}
.agss-option.is-active {
  background: var(--c-accent-soft, rgba(0, 0, 0, 0.06));
}
.agss-option.is-selected {
  font-weight: 600;
}
.agss-hint {
  padding: 8px 10px;
  font-size: 11px;
  color: var(--t3);
}
.agss-hint--err {
  color: var(--r);
}
.agss-retry {
  border: none;
  background: transparent;
  color: var(--c-accent);
  font-size: 11px;
  cursor: pointer;
  padding: 0 2px;
  font-family: inherit;
}
.agss-retry:hover {
  text-decoration: underline;
}
</style>