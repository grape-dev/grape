<!--
  懒加载下拉选择器：触发器默认可见，点击后才请求选项。

  与 AGSelect 的区别：选项来源可能是远端 VCS API（组织仓库分支），
  不能在页面加载时预取所有仓库的分支列表。这里把「打开」事件抛给父组件，
  父组件在 `@open` 里按需加载；菜单用 Teleport + fixed 定位，避免被
  overflow 容器裁切。
-->
<template>
  <span class="ag-lazy-select">
    <button
      ref="btn"
      type="button"
      class="ag-lazy-select__trigger"
      :class="{ 'is-error': !!error }"
      :disabled="disabled"
      :aria-expanded="open ? 'true' : 'false'"
      :aria-controls="pid"
      :aria-activedescendant="open && activeIndex >= 0 ? pid + '-opt-' + activeIndex : undefined"
      :title="error || ''"
      @click.stop="toggle"
      @keydown.down.prevent="moveActive(1)"
      @keydown.up.prevent="moveActive(-1)"
      @keydown.enter.prevent="onEnter"
      @keydown.esc="close"
    >
      <span class="ag-lazy-select__value" :class="{ 'is-placeholder': !modelValue }">{{
        modelValue || placeholder
      }}</span>
      <span class="ag-lazy-select__caret" aria-hidden="true">▾</span>
    </button>
    <Teleport to="body">
      <div
        v-if="open"
        :id="pid"
        ref="menu"
        class="ag-lazy-select__menu"
        role="listbox"
        :style="menuStyle"
        @click.stop
      >
        <div v-if="loading" class="ag-lazy-select__hint">{{ loadingText }}</div>
        <template v-else>
          <button
            v-for="(opt, idx) in options"
            :id="pid + '-opt-' + idx"
            :key="opt"
            type="button"
            class="ag-lazy-select__option"
            :class="{ 'is-active': idx === activeIndex }"
            role="option"
            :aria-selected="opt === modelValue"
            @mouseenter="activeIndex = idx"
            @click.stop="choose(opt)"
          >
            {{ opt }}
          </button>
          <div v-if="!options.length" class="ag-lazy-select__hint">
            {{ error || emptyText }}
          </div>
        </template>
      </div>
    </Teleport>
    <span v-if="error && !open" class="ag-lazy-select__error">{{ error }}</span>
  </span>
</template>

<script setup>
import { onBeforeUnmount, onMounted, ref } from 'vue'

const props = defineProps({
  modelValue: { type: String, default: '' },
  options: { type: Array, default: () => [] },
  placeholder: { type: String, default: '' },
  loading: { type: Boolean, default: false },
  loadingText: { type: String, default: '' },
  emptyText: { type: String, default: '' },
  error: { type: String, default: '' },
  disabled: { type: Boolean, default: false },
})

const emit = defineEmits(['update:modelValue', 'open'])

const open = ref(false)
const activeIndex = ref(-1)
const btn = ref(null)
const menu = ref(null)
const menuStyle = ref({ top: '0px', left: '0px' })
const pid = `aglazy-${Math.random().toString(36).slice(2, 9)}`
// 与 .ag-lazy-select__menu 的 max-width / max-height（CSS 240px）保持一致，
// 仅用于首帧定位；选项加载完成后菜单高度由内容决定。
const MENU_W = 220
const MENU_H_GUESS = 240

function place() {
  const el = btn.value
  if (!el) return
  const r = el.getBoundingClientRect()
  const vw = window.innerWidth || 1024
  const vh = window.innerHeight || 768
  const width = Math.max(r.width, 160)
  const left = Math.max(8, Math.min(r.left, vw - width - 8))
  let top = r.bottom + 4
  if (top + MENU_H_GUESS > vh - 8) top = Math.max(8, r.top - MENU_H_GUESS - 4)
  menuStyle.value = {
    top: `${Math.round(top)}px`,
    left: `${Math.round(left)}px`,
    minWidth: `${Math.round(width)}px`,
    maxWidth: `${MENU_W}px`,
  }
}

function onDoc() {
  close()
}
function onViewport() {
  if (open.value) place()
}
function onPeerOpen(event) {
  if (event && event.detail !== pid && open.value) close()
}
function openMenu() {
  if (props.disabled) return
  window.dispatchEvent(new window.CustomEvent('ag-lazy-select:open', { detail: pid }))
  open.value = true
  const selected = props.options.indexOf(props.modelValue)
  activeIndex.value = selected >= 0 ? selected : 0
  place()
  emit('open')
  document.addEventListener('click', onDoc)
  window.addEventListener('scroll', onViewport, true)
  window.addEventListener('resize', onViewport)
}
function toggle() {
  if (props.disabled) return
  if (open.value) {
    close()
    return
  }
  openMenu()
}
function moveActive(delta) {
  if (!open.value) {
    openMenu()
    return
  }
  const total = props.options.length
  if (!total) return
  activeIndex.value = (activeIndex.value + delta + total) % total
}
function onEnter() {
  if (!open.value) {
    openMenu()
    return
  }
  const opt = props.options[activeIndex.value]
  if (opt) choose(opt)
}
function close() {
  open.value = false
  document.removeEventListener('click', onDoc)
  window.removeEventListener('scroll', onViewport, true)
  window.removeEventListener('resize', onViewport)
}
function choose(value) {
  close()
  emit('update:modelValue', value)
}
onMounted(() => window.addEventListener('ag-lazy-select:open', onPeerOpen))
onBeforeUnmount(() => {
  close()
  window.removeEventListener('ag-lazy-select:open', onPeerOpen)
})
</script>

<style scoped>
.ag-lazy-select {
  position: relative;
  display: inline-flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
  min-width: 0;
}
.ag-lazy-select__trigger {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 190px;
  padding: 2px 6px;
  border: 1px solid var(--glass-border);
  border-radius: 6px;
  background: var(--c-bg);
  color: var(--c-text);
  font-family: var(--f-family);
  font-size: 11px;
  cursor: pointer;
}
.ag-lazy-select__trigger:focus {
  outline: none;
  border-color: var(--c-accent);
}
.ag-lazy-select__trigger:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
.ag-lazy-select__trigger.is-error {
  border-color: var(--r);
}
.ag-lazy-select__value {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ag-lazy-select__value.is-placeholder {
  color: var(--c-text-3);
}
.ag-lazy-select__caret {
  font-size: 9px;
  color: var(--c-text-3);
  flex-shrink: 0;
}
.ag-lazy-select__menu {
  position: fixed;
  z-index: 3000;
  max-height: 240px;
  overflow-y: auto;
  padding: 4px;
  border: 1px solid var(--glass-border);
  border-radius: 8px;
  background: var(--c-bg-elevated);
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.14);
}
.ag-lazy-select__option {
  display: block;
  width: 100%;
  padding: 4px 8px;
  border: 0;
  border-radius: 5px;
  background: transparent;
  color: var(--c-text);
  font-family: var(--f-family);
  font-size: 12px;
  text-align: left;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  cursor: pointer;
}
.ag-lazy-select__option:hover,
.ag-lazy-select__option.is-active {
  background: var(--c-bg);
  color: var(--c-accent);
}
.ag-lazy-select__hint {
  padding: 4px 8px;
  font-size: 11px;
  color: var(--c-text-3);
}
.ag-lazy-select__error {
  max-width: 190px;
  font-size: 11px;
  color: var(--r);
}
</style>
