<template>
  <button
    :class="['a-btn', `a-btn--${variant}`, `a-btn--${size}`, { 'a-btn--block': block }]"
    :type="type"
    :disabled="disabled"
  >
    <slot />
  </button>
</template>

<script setup>
defineProps({
  variant: { type: String, default: 'primary' }, // primary | plain (ghost, iOS style) | danger
  size: { type: String, default: 'md' }, // sm | md | lg
  type: { type: String, default: 'button' },
  block: { type: Boolean, default: false },
  disabled: { type: Boolean, default: false },
})
</script>

<style scoped>
.a-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: var(--s-1);
  font-family: var(--f-family);
  border-radius: 10px;
  border: 1px solid transparent;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
  transition:
    background 0.18s ease,
    color 0.18s ease,
    border-color 0.18s ease;
}
.a-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
/* 主按钮：墨色实底，深色主题随 --c-text 反转为浅底深字 */
.a-btn--primary {
  background: var(--c-text);
  color: var(--c-bg-elevated);
}
.a-btn--primary:not(:disabled):hover {
  background: color-mix(in srgb, var(--c-text) 82%, var(--c-bg-elevated));
}
/* 次按钮：白底 + 细描边 + 墨字 */
.a-btn--plain {
  background: var(--c-bg-elevated);
  color: var(--c-text);
  border-color: var(--c-border);
}
.a-btn--plain:not(:disabled):hover {
  background: color-mix(in srgb, var(--c-text) 6%, var(--c-bg-elevated));
  border-color: color-mix(in srgb, var(--c-text) 16%, var(--c-border));
}
/* 危险按钮：红描边红字，hover 实心红 */
.a-btn--danger {
  background: var(--c-bg-elevated);
  color: var(--c-danger);
  border-color: color-mix(in srgb, var(--c-danger) 55%, transparent);
}
.a-btn--danger:not(:disabled):hover {
  background: var(--c-danger);
  border-color: var(--c-danger);
  color: #fff;
}
.a-btn--md {
  height: 40px;
  padding: 0 20px;
  font-size: var(--f-body);
}
.a-btn--sm {
  height: 30px;
  padding: 0 14px;
  font-size: var(--f-caption);
}
.a-btn--lg {
  height: 44px;
  padding: 0 24px;
  font-size: var(--f-head-3);
}
.a-btn--block {
  display: flex;
  width: 100%;
}
</style>
