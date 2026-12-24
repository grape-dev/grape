<template>
    <Teleport to="body">
      <div v-if="riskPop.open" id="gw-risk-pop" :class="['gw-risk-pop', riskPop.tone]" role="tooltip"
           :style="{ left: riskPop.x + 'px', top: riskPop.y + 'px' }">
        <b>{{ riskPop.title }}</b>
        <p>{{ riskPop.body }}</p>
      </div>
    </Teleport>
</template>

<script setup>
defineProps([
  'riskPop',
])
// 文案仍走 admin.global_workers 命名空间：组件内自取短键 tr()，
// 语言切换由 useI18n 统一驱动，不复制页面语言状态。
import { useI18n } from '../../../composables/useI18n.js'
const { t } = useI18n('admin.global_workers')
const tr = (key, params) => t(key, params)
</script>

<style scoped>
.gw-risk-pop{position:fixed;z-index:3000;width:max-content;max-width:min(320px,calc(100vw - 24px));background:var(--gw-surface);border:1px solid var(--gw-bad-line);border-radius:10px;box-shadow:0 12px 30px rgba(15,23,42,.18);padding:10px 12px;font-size:12px;line-height:1.55;color:var(--gw-ink-2)}
.gw-risk-pop b{display:block;margin:0 0 3px;font-size:12.5px;font-weight:600;color:var(--gw-bad-fg-2)}
.gw-risk-pop p{margin:0;overflow-wrap:anywhere}
</style>
