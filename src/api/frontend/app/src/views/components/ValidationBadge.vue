<template>
  <span v-if="visible" :class="['gw-val-chip', 'is-' + state]" :title="title">{{ label }}</span>
</template>

<script setup>
defineProps({
  visible: { type: Boolean, default: false },
  state: { type: String, default: '' },
  label: { type: String, default: '' },
  title: { type: String, default: '' },
})
</script>