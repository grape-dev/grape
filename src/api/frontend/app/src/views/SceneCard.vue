<template>
  <article class="scn-card wb-scene-card" @click="$emit('open')">
    <div class="scn-card-body">
      <div v-if="catPath" :class="['scn-cat', catBg]">{{ catPath }}</div>
      <h3 class="scn-card-title">{{ s.display_name || s.name }}</h3>
      <p class="scn-card-desc" :title="descFull || defaultDesc">
        {{ descText }}
      </p>
      <div class="flow-ring">
        <div class="ring-gauge">
          <svg viewBox="0 0 132 132" aria-hidden="true">
            <defs>
              <linearGradient
                v-for="seg in ringArcs"
                :id="'ring-' + ringUid + '-' + seg.key"
                :key="'g-' + seg.key"
                gradientUnits="userSpaceOnUse"
                :x1="seg.x1"
                :y1="seg.y1"
                :x2="seg.x2"
                :y2="seg.y2"
              >
                <stop offset="0" :stop-color="seg.on ? 'var(--scope-user-1)' : 'var(--b)'" />
                <stop offset="1" :stop-color="seg.on ? 'var(--pu)' : 'var(--b-strong)'" />
              </linearGradient>
            </defs>
            <path
              v-for="seg in ringArcs"
              :key="'p-' + seg.key"
              :d="seg.d"
              :fill="'url(#ring-' + ringUid + '-' + seg.key + ')'"
            />
          </svg>
          <div class="ring-center">
            <b>{{ tf(ringCenterKey) }}</b>
            <span>{{ tf('ring_sub') }}</span>
          </div>
        </div>
        <div
          v-for="stage in ringStages"
          :key="stage.key"
          :class="['ring-stage', stage.pos, { off: !stage.skills.length }]"
        >
          <div class="rs-name">{{ tf('ring_stage_' + stage.key) }}</div>
          <div class="rs-skills">
            <span v-for="(name, i) in stage.skills" :key="i" class="ln" :title="name">{{ name }}</span>
          </div>
        </div>
      </div>
      <div class="scn-card-foot">
        <span class="scn-meta">
          <b>{{ s.repo_count || 0 }}</b>{{ tf('repos_in_use') }}
        </span>
        <div class="scn-card-btns">
          <button type="button" class="wb-scene-apply" @click.stop="$emit('apply')">{{ tf('apply_scene') }} →</button>
        </div>
      </div>
    </div>
  </article>
</template>

<script>
// 同页可能同时渲染多张卡片（精选与全部里是同一个场景），渐变色 id 必须逐实例唯一
let ringSeq = 0
</script>

<script setup>
import { computed } from 'vue'
import { plainTextSummary } from '../lib/plainTextSummary.js'

const props = defineProps({ s: { type: Object, required: true } })
defineEmits(['open', 'apply', 'experience'])

const ringUid = ++ringSeq
const STAGE_POS = ['t', 'r', 'l']

const G = globalThis
const CAT_BY_ID = {
  1: 'bg-default',
  2: 'bg-harmony',
  3: 'bg-iac',
  4: 'bg-skill',
  5: 'bg-agent',
  6: 'bg-blog',
}
const CAT_BY_NAME = {
  IT研发: 'bg-default',
  基础设施: 'bg-iac',
  技能开发: 'bg-skill',
  AI应用: 'bg-agent',
  内容创作: 'bg-blog',
  内容与商品: 'bg-blog',
  数据分析: 'bg-agent',
  移动开发: 'bg-harmony',
  安全与合规: 'bg-rose',
  成本治理: 'bg-blog',
  grape平台应用: 'bg-skill',
}
const DEFAULTS = {
  repos_in_use: '个仓库在用',
  apply_scene: '应用',
  experience: '体验',
  no_description: '暂无描述',
  all_offline: '全部离线',
  health_degraded: '健康数据降级',
  ring_center: '研发',
  ring_center_ops: '运营',
  ring_center_other: '其他',
  ring_sub: 'LOOP',
  ring_stage_understand: '需求理解',
  ring_stage_implement: '需求实施',
  ring_stage_validate: '需求验证',
}
const catBg = computed(
  () => CAT_BY_NAME[catPath.value] || CAT_BY_ID[props.s.category_id] || 'bg-default'
)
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
// 技能按研发流程顺序排列，切到三个环节：理解收前两个、实施取中间一个、验证收其余
const skillNames = computed(() => {
  const raw = props.s.skills
  const list = Array.isArray(raw) ? raw : typeof raw === 'string' && raw ? raw.split(',') : []
  return list
    .map((x) => (x && typeof x === 'object' ? x.name || x.skill || '' : x))
    .map((x) => String(x == null ? '' : x).trim())
    .filter(Boolean)
})
const stageGroups = computed(() => {
  const list = skillNames.value
  const n = list.length
  if (!n) return [[], [], []]
  if (n <= 2) return [list.slice(0, 1), list.slice(1, 2), []]
  if (n === 3) return [list.slice(0, 1), list.slice(1, 2), list.slice(2)]
  return [list.slice(0, 2), list.slice(2, 3), list.slice(3)]
})
const STAGE_KEYS = ['understand', 'implement', 'validate']
const ringStages = computed(() =>
  STAGE_KEYS.map((key, i) => ({ key, pos: STAGE_POS[i], skills: stageGroups.value[i] }))
)
// 圆弧由细到粗：中心线半径 47，半宽从 2 递增到 4，两端圆头（起点 r=2、终点 r=4）
const RING_SPAN = 103.3
const RING_STEPS = 36
function taperedArcD(startDeg) {
  const R = 47
  const CX = 66
  const CY = 66
  const pt = (ang, rad) => [
    CX + rad * Math.cos((ang * Math.PI) / 180),
    CY + rad * Math.sin((ang * Math.PI) / 180),
  ]
  const fmt = (p) => p[0].toFixed(2) + ' ' + p[1].toFixed(2)
  const outer = []
  const inner = []
  for (let k = 0; k <= RING_STEPS; k++) {
    const t = k / RING_STEPS
    const ang = startDeg + RING_SPAN * t
    const half = 2 + 2 * t
    outer.push(pt(ang, R + half))
    inner.push(pt(ang, R - half))
  }
  let d = 'M' + fmt(outer[0])
  for (let k = 1; k <= RING_STEPS; k++) d += 'L' + fmt(outer[k])
  d += 'A4 4 0 0 1 ' + fmt(inner[RING_STEPS])
  for (let k = RING_STEPS - 1; k >= 0; k--) d += 'L' + fmt(inner[k])
  d += 'A2 2 0 0 1 ' + fmt(outer[0]) + 'Z'
  return d
}
// 弧段与三段流程同位：有技能的阶段按浅→深渐变点亮，否则画灰弧
const ringArcs = computed(() => [
  { key: STAGE_KEYS[0], on: stageGroups.value[0].length > 0, d: taperedArcD(-141.7), x1: 29.12, y1: 36.87, x2: 102.83, y2: 36.81 },
  { key: STAGE_KEYS[1], on: stageGroups.value[1].length > 0, d: taperedArcD(-21.7), x1: 109.67, y1: 48.62, x2: 72.87, y2: 112.50 },
  { key: STAGE_KEYS[2], on: stageGroups.value[2].length > 0, d: taperedArcD(98.3), x1: 59.22, y1: 112.51, x2: 22.30, y2: 48.70 },
])
// 市场接口给的是分类路径字符串（如「IT研发 / 基础设施」），卡片只展示最末级分类。
const catPath = computed(() => {
  const c = props.s.category
  if (typeof c === 'string') {
    const segs = c.split('/').map((x) => x.trim()).filter(Boolean)
    return segs[segs.length - 1] || props.s.category_name || ''
  }
  const obj = c || {}
  const l1 = obj.l1 && obj.l1.name
  const l2 = obj.l2 && obj.l2.name
  return l2 || l1 || props.s.category_name || ''
})
// 环心类别词随一级领域变化：运营域显示「运营」、其他域显示「其他」，其余（IT研发 / 未分类）按研发口径。
const ringCenterKey = computed(() => {
  const c = props.s.category
  let slug = ''
  let name = ''
  if (typeof c === 'string') {
    name = c.split('/')[0].trim()
    slug = name.toLowerCase()
  } else if (c) {
    const l1 = c.l1 || {}
    slug = String(l1.slug || '').trim().toLowerCase()
    name = String(l1.name || '').trim()
  }
  if (slug === 'operations' || name === '运营域' || name === 'Operations') return 'ring_center_ops'
  if (slug === 'other' || name === '其他' || name === 'Other') return 'ring_center_other'
  return 'ring_center'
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
.scn-cat {
  font-size: 10px;
  color: var(--t3);
  margin-top: 2px;
}
/* scn-card / scn-card-bar / scn-card-body / scn-card-head / scn-card-title /
   scn-card-desc / scn-chain / scn-tag / scn-card-foot / scn-meta / scn-card-btns /
   scn-ic / bg-* / bt 均沿用老壳 app.css —— 该文件继续被 scene detail 等引用，不删 */
</style>
