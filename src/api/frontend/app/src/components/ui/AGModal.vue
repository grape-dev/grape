<template>
  <Teleport to="body">
    <Transition name="a-modal">
      <div
        v-if="open"
        :class="['a-modal__mask', { 'a-modal__mask--lg': size === 'lg' }]"
        @click.self="closeOnMask && $emit('close')"
      >
        <div :class="['a-modal', { 'a-modal--lg': size === 'lg' }]" role="dialog" aria-modal="true">
          <div
            v-if="title || closable"
            :class="['a-modal__title', { 'a-modal__title--closable': closable }]"
          >
            <span v-if="closable" class="a-modal__title-text">{{ title }}</span>
            <template v-else>{{ title }}</template>
            <button
              v-if="closable"
              type="button"
              class="a-modal__close"
              :aria-label="closeText"
              :title="closeText"
              @click="$emit('close')"
            >
              <svg width="14" height="14" viewBox="0 0 14 14" fill="none" aria-hidden="true">
                <path
                  d="M3.2 3.2L10.8 10.8M10.8 3.2L3.2 10.8"
                  stroke="currentColor"
                  stroke-width="1.5"
                  stroke-linecap="round"
                />
              </svg>
            </button>
          </div>
          <div class="a-modal__body">
            <slot />
          </div>
          <div v-if="$slots.footer" class="a-modal__footer">
            <slot name="footer" />
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

const props = defineProps({
  open: { type: Boolean, default: false },
  title: { type: String, default: '' },
  closeOnMask: { type: Boolean, default: true },
  closable: { type: Boolean, default: false },
  closeLabel: { type: String, default: '' },
  size: { type: String, default: 'md' },
})
defineEmits(['close'])

const langVer = ref(0)
function onLangChange() {
  langVer.value += 1
}
onMounted(() => {
  window.addEventListener('grape:langchange', onLangChange)
})
onBeforeUnmount(() => {
  window.removeEventListener('grape:langchange', onLangChange)
})

const closeText = computed(() => {
  void langVer.value
  if (props.closeLabel) return props.closeLabel
  try {
    const v = window.I18N && window.I18N.t('common.close')
    if (v && v !== 'common.close') return v
  } catch (e) { /* ignore */ }
  return '关闭'
})
</script>

<style scoped>
.a-modal__mask {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.28);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 1000;
  padding: 16px;
}
.a-modal {
  min-width: 320px;
  max-width: min(92vw, 520px);
  max-height: calc(100vh - 48px);
  display: flex;
  flex-direction: column;
  background: var(--glass-bg-strong);
  -webkit-backdrop-filter: blur(var(--glass-blur));
  backdrop-filter: blur(var(--glass-blur));
  border-radius: var(--r-card);
  box-shadow: var(--shadow-2);
  color: var(--c-text);
  padding: var(--s-5);
}
.a-modal__title {
  font-size: var(--f-head-2);
  font-weight: 600;
  margin-bottom: var(--s-3);
  flex-shrink: 0;
  /* #3694：标题可能带入超长名称，需在标题行内换行而非撑破弹窗。
     放在组件自身样式里——Teleport 到 body 的根节点不继承调用方 scopeId，
     调用方的 :deep(.a-modal__title) 选择器命中不了。 */
  overflow-wrap: anywhere;
  word-break: break-word;
}
.a-modal__title--closable {
  display: flex;
  align-items: center;
  gap: 12px;
}
.a-modal__title-text {
  min-width: 0;
}
.a-modal__close {
  flex-shrink: 0;
  width: 28px;
  height: 28px;
  margin-left: auto;
  padding: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: 1px solid var(--b, #e3e6ee);
  border-radius: 8px;
  background: transparent;
  color: var(--t3, #7c8698);
  cursor: pointer;
  transition: color 0.15s ease, border-color 0.15s ease, background-color 0.15s ease;
}
.a-modal__close:hover {
  color: var(--t, #101724);
  border-color: var(--a, #3168e0);
}
.a-modal__close:focus-visible {
  outline: 2px solid var(--a, #3168e0);
  outline-offset: 2px;
}
.a-modal__body {
  font-size: var(--f-body);
  overflow-y: auto;
  min-height: 0;
}
.a-modal__footer {
  margin-top: var(--s-4);
  display: flex;
  justify-content: flex-end;
  gap: var(--s-2);
  flex-shrink: 0;
}
.a-modal-enter-active,
.a-modal-leave-active {
  transition: opacity 0.18s ease;
}
.a-modal-enter-from,
.a-modal-leave-to {
  opacity: 0;
}

/* ── lg：整页式表单弹窗（创建组织） ──
   Teleport 到 body 后本组件根节点不带调用方 scopeId，调用方的 :deep() 命中不了外壳，
   因此尺寸变体的外壳样式只能落在这里。 */
.a-modal__mask--lg {
  background: rgba(0, 0, 0, 0.38);
}
.a-modal--lg {
  width: 880px;
  min-width: 0;
  max-width: calc(100vw - 48px);
  padding: 0;
  border-radius: 18px;
  background: #fff;
  -webkit-backdrop-filter: none;
  backdrop-filter: none;
  box-shadow: 0 24px 64px -12px rgba(0, 0, 0, 0.28);
}
.a-modal--lg .a-modal__title {
  padding: 26px 38px 20px;
  margin-bottom: 0;
  border-bottom: 1px solid #ececee;
  color: #1d1d1f;
  font-size: 20px;
  font-weight: 700;
}
.a-modal--lg .a-modal__body {
  padding: 26px 38px 6px;
}
.a-modal--lg .a-modal__footer {
  margin-top: 0;
  padding: 18px 38px 22px;
  border-top: 1px solid #ececee;
  gap: 12px;
}
</style>
