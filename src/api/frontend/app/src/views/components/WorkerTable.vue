<template>
  <div class="gw-table-scroll gw-worker-scroll">
    <table v-if="rows.length" class="tbl gw-tbl gw-worker-table">
      <colgroup>
        <col class="gw-col-worker" />
        <col class="gw-col-provider" />
        <col class="gw-col-status" />
        <col class="gw-col-device" />
        <col class="gw-col-usage" />
        <col class="gw-col-actions" />
      </colgroup>
      <thead>
        <tr>
          <th scope="col">{{ tr('col_worker') }}</th>
          <th scope="col">{{ tr('col_provider_platform') }}</th>
          <th scope="col">{{ tr('col_status') }}</th>
          <th scope="col">{{ tr('col_device') }}</th>
          <th scope="col" class="gw-th-end">{{ tr('col_engines_sandboxes') }}</th>
          <th scope="col" class="gw-th-end">{{ tr('col_actions') }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="w in rows" :key="w.credential_id" class="gw-worker-row">
          <!-- 1) 名称 + ID（版本/能力哈希只在 tooltip 里） -->
          <td class="gw-cell-main" :data-label="tr('col_worker')">
            <b class="gw-worker-name" :title="helpers.workerVersionTitle(w)">{{ w.name }}</b>
            <span class="gw-worker-id" :title="String(w.credential_id)">{{
              tr('worker_id_tag', { id: w.credential_id })
            }}</span>
          </td>
          <!-- 2) Provider / 平台：一行次要信息，平台是 pill -->
          <td class="gw-cell-secondary" :data-label="tr('col_provider_platform')">
            <span class="gw-provider-line" :title="providerTitle(w)">
              {{ helpers.providerLabel(w.provider_id) || '—' }}
            </span>
            <span class="gw-platform-line">
              <span class="gw-pill is-blue" :title="w.platform || ''">{{ w.platform || '—' }}</span>
            </span>
          </td>
          <!-- 3) 状态：点 + 主状态（可用 / 不可用 · 原因）；明细只在 tooltip -->
          <td class="gw-cell-status" :data-label="tr('col_status')">
            <span class="gw-status-line" :title="helpers.workerStatusTip(w)">
              <i
                :class="['gw-dot', 'is-' + helpers.workerStatusView(w).tone]"
                aria-hidden="true"
              ></i>
              <span class="gw-status-text">{{ helpers.workerStatusView(w).text }}</span>
            </span>
          </td>
          <!-- 4) 设备：可选，省略号 -->
          <td class="gw-cell-secondary" :data-label="tr('col_device')">
            <span v-if="w.device_name" class="gw-ellipsis" :title="w.device_name">{{
              w.device_name
            }}</span>
            <span v-else class="gw-ellipsis gw-muted" title="">—</span>
          </td>
          <!-- 5) 引擎 / 沙箱 -->
          <td class="gw-cell-usage" :data-label="tr('col_engines_sandboxes')">
            <span class="gw-usage-item"
              ><b>{{ w.online_engines || 0 }}</b
              ><em>{{ tr('unit_engines') }}</em></span
            ><span class="gw-usage-sep" aria-hidden="true">/</span
            ><span class="gw-usage-item"
              ><b>{{ w.active_sandboxes || 0 }}</b
              ><em>{{ tr('unit_sandboxes') }}</em></span
            >
          </td>
          <!-- 6) 操作：有新版本（只读提示，升级由 Worker 心跳自动完成）/ 编辑 / 更多 -->
          <td class="gw-cell-actions" :data-label="tr('col_actions')">
            <div class="gw-actions">
              <span
                v-if="helpers.workerVersionStale(w)"
                class="gw-ver-stale"
                :title="helpers.workerVersionStaleTip(w)"
                >{{ tr('worker_version_stale') }}</span
              >
              <button
                class="btn btn-o btn-sm gw-action-edit gw-icon-btn"
                :title="tr('action_edit')"
                :aria-label="tr('action_edit')"
                :disabled="busy || helpers.workerLocked(w)"
                @click="$emit('edit', w)"
              >
                <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                  <use href="#gw-i-edit" />
                </svg>
              </button>
              <button
                v-if="mode === 'list'"
                class="btn btn-o btn-sm gw-more-btn gw-icon-btn"
                :aria-label="tr('more_actions')"
                :title="tr('more_actions')"
                @click.stop="$emit('toggle-menu', w, $event)"
              >
                <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                  <use href="#gw-i-more" />
                </svg>
              </button>
              <button
                v-else
                class="btn btn-o btn-sm gw-icon-btn"
                :disabled="!providerReady"
                :title="providerTip"
                :aria-label="tr('view_sandboxes')"
                @click="$emit('sandboxes', w)"
              >
                <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                  <use href="#gw-i-box" />
                </svg>
              </button>
            </div>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<script setup>
const props = defineProps({
  tr: { type: Function, required: true },
  helpers: { type: Object, required: true },
  rows: { type: Array, default: () => [] },
  mode: { type: String, default: 'list' },
  busy: { type: Boolean, default: false },
  providerReady: { type: Boolean, default: true },
  providerTip: { type: String, default: '' },
})
defineEmits(['edit', 'toggle-menu', 'sandboxes'])
// Provider 名 + 平台合成一行 tooltip（列表只给一行次要信息）
function providerTitle(w) {
  const name = props.helpers.providerLabel(w.provider_id) || ''
  const platform = String((w && w.platform) || '')
  return [name, platform].filter(Boolean).join(' · ')
}
</script>

<style scoped>
/* ---- 精简 Worker 列表：6 列、只保留可判断/可操作的信息 ----
   名称+ID / Provider·平台 / 状态 / 设备 / 引擎·沙箱 / 操作
   版本哈希、能力明细、校验维度都只进 tooltip（详情页才有完整信息）。 */
.gw-worker-scroll {
  width: 100%;
}
.gw-worker-table {
  table-layout: fixed;
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
}
.gw-col-worker {
  width: 28%;
}
.gw-col-provider {
  width: 18%;
}
.gw-col-status {
  width: 20%;
}
.gw-col-device {
  width: 14%;
}
.gw-col-usage {
  width: 10%;
}
.gw-col-actions {
  width: 10%;
}
.gw-worker-table thead th {
  padding: 10px 12px;
  background: var(--gw-soft);
  border-bottom: 1px solid var(--gw-line-3);
  color: var(--gw-muted-2);
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.02em;
  text-align: left;
  white-space: nowrap;
}
.gw-worker-table thead th:first-child {
  padding-left: 18px;
}
.gw-worker-table thead th:last-child {
  padding-right: 18px;
}
.gw-worker-table thead th.gw-th-end {
  text-align: right;
}
.gw-worker-table tbody tr {
  height: 56px;
}
.gw-worker-table tbody td {
  padding: 12px;
  border-bottom: 1px solid var(--gw-line-5);
  color: var(--gw-ink-2);
  vertical-align: middle;
}
.gw-worker-table tbody td:first-child {
  padding-left: 18px;
}
.gw-worker-table tbody td:last-child {
  padding-right: 18px;
}
.gw-worker-table tbody tr:last-child td {
  border-bottom: 0;
}
.gw-worker-table tbody tr:hover td {
  background: var(--gw-soft-hover);
}

/* 名称 + ID：一行主信息，不要版本 pill / 能力行 */
.gw-cell-main {
  min-width: 0;
}
.gw-worker-name {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 14px;
  font-weight: 600;
  line-height: 1.3;
  letter-spacing: -0.01em;
  color: var(--gw-strong);
}
.gw-worker-id {
  display: block;
  margin-top: 2px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: ui-monospace, Menlo, Consolas, monospace;
  font-size: 10.5px;
  line-height: 15px;
  color: var(--gw-muted-2);
}

/* Provider / 平台：一行次要信息，平台是 pill */
.gw-cell-secondary {
  min-width: 0;
  font-size: 12px;
}
.gw-provider-line,
.gw-platform-line {
  display: block;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.gw-provider-line {
  color: var(--gw-ink-2);
}
.gw-platform-line {
  margin-top: 2px;
}
.gw-ellipsis {
  display: block;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.gw-muted {
  color: var(--gw-faint);
}
.gw-pill {
  display: inline-block;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  vertical-align: middle;
  border: 1px solid var(--gw-blue-line);
  border-radius: 999px;
  background: var(--gw-blue-bg-2);
  padding: 0 7px;
  font-size: 10.5px;
  line-height: 18px;
  color: var(--gw-blue-3);
}

/* 状态：点 + 主状态 + 原因，一行；明细在 tooltip */
.gw-cell-status {
  min-width: 0;
}
.gw-status-line {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  color: var(--gw-ink);
  font-size: 12.5px;
  white-space: nowrap;
}
.gw-status-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}
.gw-dot {
  flex: 0 0 auto;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--gw-faint-2);
}
.gw-dot.is-on {
  background: var(--gw-green);
}
.gw-dot.is-warn {
  background: var(--gw-amber);
}
.gw-dot.is-bad {
  background: var(--gw-red);
}
.gw-dot.is-off {
  background: var(--gw-faint-2);
}
.gw-dot.is-neutral {
  background: var(--gw-muted-2);
}

/* 引擎 / 沙箱：右对齐数字 + 单位 */
.gw-cell-usage {
  text-align: right;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
  color: var(--gw-ink);
}
.gw-usage-item {
  display: inline-flex;
  align-items: baseline;
  gap: 3px;
}
.gw-usage-item b {
  font-size: 13px;
  font-weight: 600;
  color: var(--gw-ink);
}
.gw-usage-item em {
  font-style: normal;
  font-size: 10.5px;
  color: var(--gw-muted-2);
}
.gw-usage-sep {
  margin: 0 5px;
  color: var(--gw-faint);
  font-size: 10.5px;
}

/* 操作：单行不换行，右对齐；升级是主按钮，不支持时是禁用按钮 */
.gw-cell-actions {
  min-width: 0;
}
.gw-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  flex-wrap: nowrap;
  gap: 6px;
}
.gw-actions .btn {
  flex: 0 0 auto;
  white-space: nowrap;
  height: 28px;
  padding: 0 10px;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11.5px;
}
.gw-actions .gw-icon-btn {
  width: 28px;
  min-width: 28px;
  padding: 0;
  justify-content: center;
}
/* 有新版本：只读徽标（升级由 Worker 心跳自动完成，页面不再发起升级） */
.gw-ver-stale {
  display: inline-flex;
  align-items: center;
  border: 1px solid var(--gw-warn-line);
  background: var(--gw-warn-bg-3);
  color: var(--gw-amber);
  border-radius: var(--gw-pill);
  padding: 0 7px;
  font-size: 10.5px;
  line-height: 18px;
  white-space: nowrap;
}
.gw-btn-txt {
  min-width: 0;
}
.gw-ic {
  width: 14px;
  height: 14px;
  flex: 0 0 auto;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.8;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.gw-table-scroll .gw-worker-table {
  min-width: 680px;
}
@media (max-width: 1359px) {
  .gw-cell-actions .gw-action-edit .gw-btn-txt {
    display: none;
  }
  .gw-cell-actions .gw-action-edit {
    width: 28px;
    padding: 0;
    justify-content: center;
  }
}

/* <960px: 一行变卡片，不横向滚动 */
@media (max-width: 959px) {
  .gw-worker-scroll {
    overflow-x: visible;
  }
  .gw-table-scroll .gw-worker-table {
    min-width: 0;
  }
  .gw-worker-table {
    display: block;
  }
  .gw-worker-table thead {
    display: none;
  }
  .gw-worker-table tbody {
    display: block;
  }
  .gw-worker-table tbody tr {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-start;
    gap: 8px 14px;
    height: auto;
    margin: 0 0 10px;
    padding: 14px 16px;
    border: 1px solid var(--gw-line-3);
    border-radius: 12px;
    background: var(--gw-surface);
  }
  .gw-worker-table tbody tr:last-child {
    margin-bottom: 0;
  }
  .gw-worker-table tbody td,
  .gw-worker-table tbody td:first-child,
  .gw-worker-table tbody td:last-child {
    display: block;
    width: auto;
    min-width: 0;
    padding: 0;
    border: 0;
  }
  .gw-worker-table tbody tr:hover td {
    background: transparent;
  }
  .gw-cell-main {
    flex: 1 1 100%;
  }
  .gw-cell-status {
    flex: 1 1 100%;
    padding-top: 8px;
    border-top: 1px solid var(--gw-line-5);
  }
  .gw-cell-secondary,
  .gw-cell-usage {
    flex: 1 1 44%;
    text-align: left;
  }
  .gw-cell-secondary::before,
  .gw-cell-usage::before {
    display: block;
    margin-bottom: 2px;
    content: attr(data-label);
    color: var(--gw-faint);
    font-size: 10px;
    letter-spacing: 0.02em;
  }
  .gw-cell-actions {
    flex: 1 1 100%;
    padding-top: 8px;
    border-top: 1px solid var(--gw-line-5);
  }
  .gw-actions {
    justify-content: flex-start;
    gap: 8px;
  }
  .gw-cell-actions .gw-btn-txt {
    display: inline;
  }
  .gw-cell-actions .gw-action-edit {
    width: auto;
    padding: 0 10px;
  }
}

@media (max-width: 600px) {
  .gw-worker-table tbody .gw-cell-secondary,
  .gw-worker-table tbody .gw-cell-usage {
    flex: 1 1 100%;
  }
}
</style>