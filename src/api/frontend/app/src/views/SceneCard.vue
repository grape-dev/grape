<template>
  <article class="scn-card wb-scene-card" @click="$emit('open')">
    <div class="scn-card-body">
      <div v-if="catPath" :class="['scn-cat', catBg]">{{ catPath }}</div>
      <div class="scn-card-head">
        <h3 class="scn-card-title">
          <button type="button" class="wb-table-title" @click.stop="$emit('open')">{{ s.display_name || s.name }}</button>
        </h3>
      </div>
      <p class="scn-card-desc" :title="descFull || defaultDesc">
        {{ descText }}
      </p>
      <div v-if="tags.length" class="scn-chips">
        <span v-for="(t, i) in tags" :key="'t' + i" class="scn-chip">{{ t.name }}</span>
      </div>
      <div class="scn-card-foot">
        <span class="scn-meta">
          <b>{{ s.repo_count || 0 }}</b> {{ tf('repos_in_use') }}
        </span>
        <span class="scn-like" @click.stop="$emit('like')">
          {{ s.liked_by_me ? '❤️' : '🤍' }} <span>{{ s.like_count || 0 }}</span>
        </span>
        <div class="scn-card-btns">
          <button type="button" class="wb-scene-apply" @click.stop="$emit('apply')">{{ tf('apply_scene') }} →</button>
          <button
            v-if="s.recommended_template"
            class="bt bt-o bt-s"
            @click.stop="$emit('experience')"
          >
            {{ tf('experience') }}
          </button>
        </div>
      </div>
    </div>
  </article>
</template>

<script setup>
import { computed } from 'vue'
import { plainTextSummary } from '../lib/plainTextSummary.js'

const props = defineProps({ s: { type: Object, required: true } })
defineEmits(['open', 'apply', 'experience', 'like'])

const G = globalThis
const CAT_BG = {
  1: 'bg-default',
  2: 'bg-harmony',
  3: 'bg-iac',
  4: 'bg-skill',
  5: 'bg-agent',
  6: 'bg-blog',
}
const DEFAULTS = {
  repos_in_use: '仓库在用',
  apply_scene: '应用',
  experience: '体验',
  no_description: '暂无描述',
  all_offline: '全部离线',
  health_degraded: '健康数据降级',
}
const catBg = computed(() => CAT_BG[props.s.category_id] || 'bg-default')
const health = computed(() => props.s.health || null)
const isAllOffline = computed(() => !!(health.value && health.value.all_offline))
const isDegraded = computed(() => !!(health.value && health.value.degraded))
const healthTitle = computed(() => {
  const h = health.value || {}
  if (h.all_offline) {
    const nodes = (h.offline_nodes || []).join(', ')
    return nodes ? DEFAULTS.all_offline + ': ' + nodes : DEFAULTS.all_offline
  }
  return DEFAULTS.health_degraded
})
const tags = computed(() => (props.s.tags || []).slice(0, 3))
const catPath = computed(() => {
  const c = props.s.category || {}
  const l1 = c.l1 && c.l1.name
  const l2 = c.l2 && c.l2.name
  if (l1 && l2) return l1 + ' / ' + l2
  return l1 || l2 || props.s.category_name || ''
})
const rawDesc = computed(() => props.s.market_description || props.s.description || '')
const descFull = computed(() => plainTextSummary(rawDesc.value, 0))
const defaultDesc = computed(() => tf('no_description'))
const descText = computed(() => plainTextSummary(rawDesc.value) || defaultDesc.value)

// I18N 陷阱：t(key) 找不到返回 key 本身，须与完整 key 比对再兜底
function tf(key) {
  const full = 'skills.' + key
  const v = G.I18N.t(full)
  return v && v !== full ? v : DEFAULTS[key] || key
}
</script>

<style scoped>
.scn-offline {
  margin-left: 4px;
  padding: 1px 6px;
  border-radius: 8px;
  font-size: 10px;
  line-height: 1.5;
  white-space: nowrap;
  color: var(--c-danger);
  background: color-mix(in srgb, var(--c-danger) 12%, transparent);
  border: 1px solid color-mix(in srgb, var(--c-danger) 35%, transparent);
}
.scn-offline--warn {
  color: var(--c-warning);
  background: color-mix(in srgb, var(--c-warning) 12%, transparent);
  border-color: color-mix(in srgb, var(--c-warning) 35%, transparent);
}
.scn-like {
  cursor: pointer;
  font-size: 11px;
  color: var(--t2);
  display: flex;
  align-items: center;
  gap: 3px;
}
.scn-like span {
  font-size: 11px;
}
.scn-cat {
  font-size: 10px;
  color: var(--t3);
  margin-top: 2px;
}
.scn-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 4px;
}
.scn-chip {
  font-size: 10px;
  line-height: 1;
  padding: 2px 6px;
  border-radius: 8px;
  background: color-mix(in srgb, var(--a) 12%, transparent);
  color: var(--a);
}
/* scn-card / scn-card-bar / scn-card-body / scn-card-head / scn-card-title /
   scn-card-desc / scn-chain / scn-tag / scn-card-foot / scn-meta / scn-card-btns /
   scn-ic / bg-* / bt 均沿用老壳 app.css —— 该文件继续被 scene detail 等引用，不删 */
</style>
