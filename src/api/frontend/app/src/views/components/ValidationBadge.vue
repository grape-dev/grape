<template>
  <span v-if="visible" :class="['gw-val-chip', 'is-' + state]" :title="title">{{ label }}</span>
</template>

<script setup>
// 凭据校验徽标（DevBox 延迟校验）：pending / validating / invalid 三档。
// 样式由调用方（ProviderTable / WorkerTable）的 scoped 样式提供——组件根节点
// 会继承父组件的 scopeId，所以这里不需要重复一份主题令牌样式。
defineProps({
  visible: { type: Boolean, default: false },
  state: { type: String, default: '' },
  label: { type: String, default: '' },
  title: { type: String, default: '' },
})
</script>