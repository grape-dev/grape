<template>
  <div ref="hostEl" class="tiny-loading-tip" :style="{ height }"></div>
</template>

<script setup>
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { TinyLoading } from '@opentiny/vue'

const props = defineProps({
  text: { type: String, default: '加载中' },
  size: { type: String, default: 'large' },
  height: { type: String, default: '120px' },
})

const hostEl = ref(null)
let loading = null

onMounted(() => {
  loading = TinyLoading.service({
    text: props.text,
    target: hostEl.value,
    size: props.size,
  })
})

watch(
  () => props.text,
  (text) => {
    if (loading) loading.state.text = text
  }
)

onBeforeUnmount(() => {
  if (!loading) return
  loading.$el?.parentNode?.removeChild(loading.$el)
  loading.$destroy?.()
  loading = null
})
</script>