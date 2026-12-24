<template>
  <div ref="hostEl" class="tiny-loading-tip" :style="{ height }"></div>
</template>

<script setup>
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { TinyLoading } from '@opentiny/vue'

const props = defineProps({
  text: {
    type: String,
    default: () => {
      try {
        const v = window.I18N && window.I18N.t('common.loading')
        if (v && v !== 'common.loading') return v
      } catch (e) { /* ignore */ }
      return '加载中'
    },
  },
  size: { type: String, default: 'medium' },
  height: { type: String, default: '88px' },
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