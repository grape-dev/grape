<template>
  <div v-if="repo" class="rp-wrap">
    <div class="rp-bar">
      <span class="rp-title">{{ t('title') }}</span>
      <span v-if="data && data.snapshot_at" class="ts t3">{{ t('snapshot_at') }}{{ fmt(data.snapshot_at) }}</span>
      <span v-if="data && data.stale" class="rp-stale">{{ t('stale') }}</span>
      <span v-if="data && data.error_stage" class="rp-failed">{{ failedStageLabel(data.error_stage) }}</span>
      <span v-if="data && data.error_message" class="rp-failed-msg">{{ data.error_message }}</span>
      <span v-if="data && data.refreshing" class="ts t3">{{ t('refreshing') }}</span>
      <button class="bt bt-o bt-s rp-refresh" @click="load(true)">{{ t('refresh') }}</button>
    </div>
    <div v-if="loading && !data" class="ts t3 rp-msg">{{ t('loading') }}</div>
    <div v-else-if="error" class="rp-error">{{ error }}</div>
    <div v-else-if="data && allUnavailable" class="ts t3 rp-msg">{{ t('unavailable') }}</div>
    <template v-else-if="data">
      <div v-if="data.vcs_truncated || data.events_truncated" class="ts t3 rp-msg">
        <span v-if="data.vcs_truncated">{{ t('vcs_truncated') }}</span>
        <span v-if="data.events_truncated">{{ t('events_truncated') }}</span>
      </div>
      <div v-if="!hasAnyContent" class="ts t3 rp-msg">{{ t('empty') }}</div>
      <template v-else>
        <div class="rp-tablebox">
          <div class="rp-thead">
            <span class="rp-tname" :title="t('tip.table_delivery')">{{ t('table.delivery') }}</span>
            <span class="ts t3">{{ t('count', { n: deliveryTotalCount }) }}</span>
          </div>
          <div v-if="deliveryTable.unavailable" class="ts t3 rp-msg">{{ t('table_unavailable') }}</div>
          <template v-else>
            <div class="rp-scroll">
              <table class="rp-table">
                <thead>
                  <tr>
                    <th :title="t('tip.name')">{{ t('col.name') }}</th>
                    <th :title="t('tip.today_assigned')">{{ t('col.today_assigned') }}</th>
                    <th :title="t('tip.open_issues')">{{ t('col.open_issues') }}</th>
                    <th v-if="hasGe2" :title="t('tip.open_ge2d', { d: thresholds.open_ge2d_days })">{{ t('col.open_ge2d', { d: thresholds.open_ge2d_days }) }}</th>
                    <th v-if="hasGe7" :title="t('tip.open_ge7d', { d: thresholds.open_ge7d_days })">{{ t('col.open_ge7d', { d: thresholds.open_ge7d_days }) }}</th>
                    <th :title="t('tip.in_flight_pr')">{{ t('col.in_flight_pr') }}</th>
                    <th :title="t('tip.today_closed')">{{ t('col.today_closed') }}</th>
                    <th :title="t('tip.monthly_total')">{{ t('col.monthly_total') }}</th>
                    <th :title="t('tip.close_garbage')">{{ t('col.close_garbage') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="r in deliveryMain" :key="r.scene_id">
                    <td>{{ r.name }}</td>
                    <td>{{ r.today_assigned }}</td>
                    <td>{{ r.open_issues }}</td>
                    <td v-if="hasGe2" :class="r.open_ge2d > 0 ? 'rp-orange' : ''">{{ num(r.open_ge2d) }}</td>
                    <td v-if="hasGe7" :class="r.open_ge7d > 0 ? 'rp-red' : ''">{{ num(r.open_ge7d) }}</td>
                    <td>{{ r.in_flight_pr }}</td>
                    <td>{{ r.today_closed }}</td>
                    <td>{{ r.all_time_total }}</td>
                    <td>
                      <span>{{ pct(r.all_time_close_rate) }}</span>
                      <span :class="garbageClass(r.all_time_garbage_rate)"> / {{ pct(r.all_time_garbage_rate) }}</span>
                    </td>
                  </tr>
                  <tr v-if="!deliveryMain.length" class="rp-emptyrow">
                    <td :colspan="deliveryColspan">{{ t('empty_rows') }}</td>
                  </tr>
                  <tr v-if="deliveryTotal" class="rp-totalrow">
                    <td>{{ t('total') }}</td>
                    <td>{{ deliveryTotal.today_assigned }}</td>
                    <td>{{ deliveryTotal.open_issues }}</td>
                    <td v-if="hasGe2">{{ num(deliveryTotal.open_ge2d) }}</td>
                    <td v-if="hasGe7">{{ num(deliveryTotal.open_ge7d) }}</td>
                    <td>{{ deliveryTotal.in_flight_pr }}</td>
                    <td>{{ deliveryTotal.today_closed }}</td>
                    <td>{{ deliveryTotal.all_time_total }}</td>
                    <td>
                      <span>{{ pct(deliveryTotal.all_time_close_rate) }}</span>
                      <span :class="garbageClass(deliveryTotal.all_time_garbage_rate)"> / {{ pct(deliveryTotal.all_time_garbage_rate) }}</span>
                    </td>
                  </tr>
                  <template v-if="deliveryEmpty.length && deliveryEmptyOpen">
                    <tr v-for="r in deliveryEmpty" :key="'e-' + r.scene_id">
                      <td>{{ r.name }}</td>
                      <td>{{ r.today_assigned }}</td>
                      <td>{{ r.open_issues }}</td>
                      <td v-if="hasGe2">{{ num(r.open_ge2d) }}</td>
                      <td v-if="hasGe7">{{ num(r.open_ge7d) }}</td>
                      <td>{{ r.in_flight_pr }}</td>
                      <td>{{ r.today_closed }}</td>
                      <td>{{ r.all_time_total }}</td>
                      <td>
                        <span>{{ pct(r.all_time_close_rate) }}</span>
                        <span :class="garbageClass(r.all_time_garbage_rate)"> / {{ pct(r.all_time_garbage_rate) }}</span>
                      </td>
                    </tr>
                  </template>
                </tbody>
              </table>
            </div>
            <div v-if="deliveryEmpty.length" class="rp-fold" @click="deliveryEmptyOpen = !deliveryEmptyOpen">
              {{ deliveryEmptyOpen ? t('fold_empty_hide', { n: deliveryEmpty.length }) : t('fold_empty_show', { n: deliveryEmpty.length }) }}
            </div>
          </template>
        </div>

        <div class="rp-tablebox">
          <div class="rp-thead rp-clickable" @click="nonDeliveryOpen = !nonDeliveryOpen">
            <span class="rp-tname" :title="t('tip.table_non_delivery')">{{ t('table.non_delivery') }}</span>
            <span class="ts t3">{{ t('count', { n: nonDeliveryCount }) }}</span>
            <span class="ts t3 rp-toggle">{{ nonDeliveryOpen ? t('collapse') : t('expand') }}</span>
          </div>
          <template v-if="nonDeliveryOpen">
            <div v-if="nonDeliveryTable.unavailable" class="ts t3 rp-msg">{{ t('table_unavailable') }}</div>
            <template v-else>
              <div class="rp-scroll">
                <table class="rp-table">
                  <thead>
                    <tr>
                      <th :title="t('tip.name')">{{ t('col.name') }}</th>
                      <th :title="t('tip.today_assigned')">{{ t('col.today_assigned') }}</th>
                      <th :title="t('tip.open_issues')">{{ t('col.open_issues') }}</th>
                      <th v-if="hasGe2" :title="t('tip.open_ge2d', { d: thresholds.open_ge2d_days })">{{ t('col.open_ge2d', { d: thresholds.open_ge2d_days }) }}</th>
                      <th v-if="hasGe7" :title="t('tip.open_ge7d', { d: thresholds.open_ge7d_days })">{{ t('col.open_ge7d', { d: thresholds.open_ge7d_days }) }}</th>
                      <th :title="t('tip.today_closed')">{{ t('col.today_closed') }}</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="r in nonDeliveryMain" :key="r.scene_id">
                      <td>{{ r.name }}</td>
                      <td>{{ r.today_assigned }}</td>
                      <td>{{ r.open_issues }}</td>
                      <td v-if="hasGe2" :class="r.open_ge2d > 0 ? 'rp-orange' : ''">{{ num(r.open_ge2d) }}</td>
                      <td v-if="hasGe7" :class="r.open_ge7d > 0 ? 'rp-red' : ''">{{ num(r.open_ge7d) }}</td>
                      <td>{{ r.today_closed }}</td>
                    </tr>
                    <tr v-if="!nonDeliveryMain.length" class="rp-emptyrow">
                      <td :colspan="nonDeliveryColspan">{{ t('empty_rows') }}</td>
                    </tr>
                    <tr v-if="nonDeliveryTotal" class="rp-totalrow">
                      <td>{{ t('total') }}</td>
                      <td>{{ nonDeliveryTotal.today_assigned }}</td>
                      <td>{{ nonDeliveryTotal.open_issues }}</td>
                      <td v-if="hasGe2">{{ num(nonDeliveryTotal.open_ge2d) }}</td>
                      <td v-if="hasGe7">{{ num(nonDeliveryTotal.open_ge7d) }}</td>
                      <td>{{ nonDeliveryTotal.today_closed }}</td>
                    </tr>
                    <template v-if="nonDeliveryEmpty.length && nonDeliveryEmptyOpen">
                      <tr v-for="r in nonDeliveryEmpty" :key="'ne-' + r.scene_id">
                        <td>{{ r.name }}</td>
                        <td>{{ r.today_assigned }}</td>
                        <td>{{ r.open_issues }}</td>
                        <td v-if="hasGe2">{{ num(r.open_ge2d) }}</td>
                        <td v-if="hasGe7">{{ num(r.open_ge7d) }}</td>
                        <td>{{ r.today_closed }}</td>
                      </tr>
                    </template>
                  </tbody>
                </table>
              </div>
              <div v-if="nonDeliveryEmpty.length" class="rp-fold" @click.stop="nonDeliveryEmptyOpen = !nonDeliveryEmptyOpen">
                {{ nonDeliveryEmptyOpen ? t('fold_empty_hide', { n: nonDeliveryEmpty.length }) : t('fold_empty_show', { n: nonDeliveryEmpty.length }) }}
              </div>
            </template>
          </template>
        </div>

        <div class="rp-tablebox">
          <div class="rp-thead rp-clickable" @click="reviewOpen = !reviewOpen">
            <span class="rp-tname" :title="t('tip.table_review')">{{ t('table.review') }}</span>
            <span class="ts t3">{{ t('count', { n: reviewRows.length }) }}</span>
            <span class="ts t3 rp-toggle">{{ reviewOpen ? t('collapse') : t('expand') }}</span>
          </div>
          <template v-if="reviewOpen">
            <div v-if="reviewTable.unavailable" class="ts t3 rp-msg">{{ t('table_unavailable') }}</div>
            <template v-else>
              <div class="rp-scroll">
                <table class="rp-table">
                  <thead>
                    <tr>
                      <th :title="t('tip.name')">{{ t('col.name') }}</th>
                      <th :title="t('tip.today_pr')">{{ t('col.today_pr') }}</th>
                      <th :title="t('tip.today_reviews')">{{ t('col.today_reviews') }}</th>
                      <th :title="t('tip.success_failed')">{{ t('col.success_failed') }}</th>
                      <th :title="t('tip.success_rate')">{{ t('col.success_rate') }}</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="r in reviewRows" :key="r.scene_id">
                      <td>{{ r.name }}</td>
                      <td>{{ r.today_pr }}</td>
                      <td>{{ r.today_reviews }}</td>
                      <td>{{ r.completed }} · {{ r.failed }}</td>
                      <td :class="successClass(r.success_rate)">{{ pct(r.success_rate) }}</td>
                    </tr>
                    <tr v-if="!reviewRows.length" class="rp-emptyrow">
                      <td colspan="5">{{ t('empty_rows') }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </template>
          </template>
        </div>
      </template>
    </template>
    <div v-else class="ts t3 rp-msg">{{ t('empty') }}</div>
  </div>
</template>

<script setup>
import { ref, computed, watch, onMounted, onBeforeUnmount } from 'vue'
import { repoPipelineConfig } from '../lib/features'

const G = globalThis
const props = defineProps({ repo: { type: String, default: '' } })
const RP_CFG = repoPipelineConfig()

function t(key, vars) {
  const v = G.I18N.t('observability.rp.' + key, vars)
  return v && v !== 'observability.rp.' + key ? v : key
}

const loading = ref(false)
const error = ref('')
const data = ref(null)
const nonDeliveryOpen = ref(false)
const reviewOpen = ref(false)
const deliveryEmptyOpen = ref(false)
const nonDeliveryEmptyOpen = ref(false)

let loadSeq = 0
let pollTimer = null
let pollCount = 0

function clearPoll() {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

function schedulePoll(seq) {
  if (RP_CFG.pollMaxCount === null || RP_CFG.pollIntervalMs === null) return
  if (pollCount >= RP_CFG.pollMaxCount) return
  pollCount += 1
  pollTimer = setTimeout(() => {
    if (seq !== loadSeq) return
    fetchData(false, true)
  }, RP_CFG.pollIntervalMs)
}

function fetchData(force, keepPoll) {
  const r = String(props.repo || '').trim()
  if (!r) {
    clearPoll()
    loadSeq += 1
    data.value = null
    error.value = ''
    loading.value = false
    return Promise.resolve()
  }
  if (!keepPoll) {
    clearPoll()
    pollCount = 0
  }
  const seq = ++loadSeq
  loading.value = true
  error.value = ''
  let url = '/obs/repo-pipeline?repo=' + encodeURIComponent(r)
  if (force) url += '&force=1'
  return G.API.get(url)
    .then((d) => {
      if (seq !== loadSeq) return
      data.value = d || null
      if (d && d.refreshing) schedulePoll(seq)
    })
    .catch(() => {
      if (seq === loadSeq) error.value = t('error')
    })
    .finally(() => {
      if (seq === loadSeq) loading.value = false
    })
}

function load(force) {
  return fetchData(!!force, false)
}

const tables = computed(() => (data.value && data.value.tables) || {})
const thresholds = computed(() => (data.value && data.value.thresholds) || {})
const hasGe2 = computed(() => thresholds.value.open_ge2d_days !== null && thresholds.value.open_ge2d_days !== undefined)
const hasGe7 = computed(() => thresholds.value.open_ge7d_days !== null && thresholds.value.open_ge7d_days !== undefined)
const deliveryColspan = computed(() => 7 + (hasGe2.value ? 1 : 0) + (hasGe7.value ? 1 : 0))
const nonDeliveryColspan = computed(() => 4 + (hasGe2.value ? 1 : 0) + (hasGe7.value ? 1 : 0))

function failedStageLabel(stage) {
  const v = G.I18N.t('observability.rp.failed_stage.' + stage)
  return v && v !== 'observability.rp.failed_stage.' + stage ? v : t('failed_stage.default')
}

function num(v) {
  return v === null || v === undefined ? '—' : v
}

const deliveryTable = computed(() => tables.value.delivery || { rows: [], total: null })
const nonDeliveryTable = computed(() => tables.value.non_delivery || { rows: [], total: null })
const reviewTable = computed(() => tables.value.review || { rows: [], total: null })

const deliveryRows = computed(() => deliveryTable.value.rows || [])
const deliveryMain = computed(() => deliveryRows.value.filter((r) => !r.pool_empty))
const deliveryEmpty = computed(() => deliveryRows.value.filter((r) => r.pool_empty))
const deliveryTotal = computed(() => deliveryTable.value.total || null)
const deliveryTotalCount = computed(() => deliveryRows.value.length)

const nonDeliveryRows = computed(() => nonDeliveryTable.value.rows || [])
const nonDeliveryMain = computed(() => nonDeliveryRows.value.filter((r) => !r.pool_empty))
const nonDeliveryEmpty = computed(() => nonDeliveryRows.value.filter((r) => r.pool_empty))
const nonDeliveryTotal = computed(() => nonDeliveryTable.value.total || null)
const nonDeliveryCount = computed(() => nonDeliveryRows.value.length)

const reviewRows = computed(() => reviewTable.value.rows || [])

const hasAnyRows = computed(
  () => deliveryRows.value.length > 0 || nonDeliveryRows.value.length > 0 || reviewRows.value.length > 0
)

const allUnavailable = computed(
  () => !!deliveryTable.value.unavailable && !!nonDeliveryTable.value.unavailable && !!reviewTable.value.unavailable
)

const hasAnyContent = computed(
  () => hasAnyRows.value || allUnavailable.value || !!deliveryTable.value.unavailable
    || !!nonDeliveryTable.value.unavailable || !!reviewTable.value.unavailable
)

function fmt(s) {
  if (!s) return '—'
  try {
    return new Date(s).toLocaleString()
  } catch (e) {
    return s
  }
}

function pct(v) {
  if (v === null || v === undefined || !isFinite(v)) return '—'
  return (Number(v) * 100).toFixed(1) + '%'
}

function garbageClass(v) {
  if (v === null || v === undefined || !isFinite(v)) return 'rp-gray'
  if (RP_CFG.garbageRateAlert === null || RP_CFG.garbageRateWarn === null) return 'rp-gray'
  if (v >= RP_CFG.garbageRateAlert) return 'rp-red'
  if (v >= RP_CFG.garbageRateWarn) return 'rp-orange'
  return 'rp-gray'
}

function successClass(v) {
  if (v === null || v === undefined || !isFinite(v)) return 'rp-gray'
  if (RP_CFG.successRateGood === null || RP_CFG.successRateWarn === null) return 'rp-gray'
  if (v >= RP_CFG.successRateGood) return 'rp-green'
  if (v >= RP_CFG.successRateWarn) return 'rp-orange'
  return 'rp-red'
}

watch(() => props.repo, () => {
  data.value = null
  nonDeliveryOpen.value = false
  reviewOpen.value = false
  deliveryEmptyOpen.value = false
  nonDeliveryEmptyOpen.value = false
  load()
})

onMounted(load)
onBeforeUnmount(() => {
  clearPoll()
  loadSeq += 1
})
</script>

<style scoped>
.rp-tname[title], .rp-table th[title] { cursor: help; }
.rp-wrap {
  margin-top: 14px;
}
.rp-bar {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
  flex-wrap: wrap;
}
.rp-title {
  font-size: 14px;
  font-weight: 600;
}
.rp-refresh {
  margin-left: auto;
}
.rp-stale {
  color: var(--y);
  font-size: 11px;
}
.rp-failed {
  color: var(--r);
  font-size: 11px;
}
.rp-failed-msg {
  color: var(--r);
  font-size: 11px;
}
.rp-msg {
  padding: 14px 4px;
}
.rp-error {
  color: var(--r);
  padding: 10px 4px;
  font-size: 12px;
}
.rp-tablebox {
  border: 1px solid var(--b);
  border-radius: 10px;
  padding: 10px 12px;
  margin-bottom: 10px;
  background: var(--c);
}
.rp-thead {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 6px;
}
.rp-clickable {
  cursor: pointer;
}
.rp-tname {
  font-size: 13px;
  font-weight: 600;
}
.rp-toggle {
  margin-left: auto;
}
.rp-scroll {
  overflow-x: auto;
}
.rp-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}
.rp-table th,
.rp-table td {
  padding: 5px 8px;
  border-bottom: 1px solid var(--b);
  text-align: right;
  white-space: nowrap;
}
.rp-table th:first-child,
.rp-table td:first-child {
  text-align: left;
}
.rp-table th {
  color: var(--t3);
  font-weight: 500;
}
.rp-totalrow td {
  font-weight: 600;
  border-top: 1px solid var(--b);
}
.rp-emptyrow td {
  text-align: center;
  color: var(--t3);
}
.rp-fold {
  margin-top: 6px;
  font-size: 11px;
  color: var(--t3);
  cursor: pointer;
}
.rp-red {
  color: var(--r);
}
.rp-orange {
  color: var(--y);
}
.rp-green {
  color: var(--g);
}
.rp-gray {
  color: var(--t3);
}
</style>