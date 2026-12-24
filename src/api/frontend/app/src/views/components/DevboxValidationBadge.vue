<template>
  <span
    v-if="visible"
    :class="['rtv-dbx-badge', 'is-' + state]"
    :data-validation-status="status"
    :data-effective-state="effectiveState"
    :title="title"
    >{{ label }}</span
  >
</template>

<script setup>
// DevBox 凭据校验徽标（P1-5）：样式由 RuntimesView 的 scoped `.rtv-dbx-badge`
// 提供——组件根节点会继承父组件 scopeId，主题/暗色规则无需重抄一份。
defineProps({
  visible: { type: Boolean, default: false },
  state: { type: String, default: 'unknown' },
  label: { type: String, default: '' },
  status: { type: String, default: '' },
  effectiveState: { type: String, default: '' },
  title: { type: String, default: '' },
})
</script>