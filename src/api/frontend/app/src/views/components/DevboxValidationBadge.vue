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
defineProps({
  visible: { type: Boolean, default: false },
  state: { type: String, default: 'unknown' },
  label: { type: String, default: '' },
  status: { type: String, default: '' },
  effectiveState: { type: String, default: '' },
  title: { type: String, default: '' },
})
</script>