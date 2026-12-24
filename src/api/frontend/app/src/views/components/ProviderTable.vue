<template>
  <div class="gw-table-scroll">
    <table v-if="rows.length" class="tbl gw-tbl gw-provider-table">
      <colgroup>
        <col class="gw-col-provider-name" />
        <col class="gw-col-provider-platform" />
        <col class="gw-col-provider-url" />
        <col class="gw-col-provider-status" />
        <col class="gw-col-provider-capacity" />
        <col class="gw-col-provider-executor" />
        <col class="gw-col-provider-actions" />
      </colgroup>
      <thead>
        <tr>
          <th scope="col">{{ tr('col_name') }}</th>
          <th scope="col">{{ tr('col_platform') }}</th>
          <th scope="col">{{ tr('api_url') }}</th>
          <th scope="col">{{ tr('col_status') }}</th>
          <th scope="col">{{ tr('col_capacity') }}</th>
          <th scope="col">{{ tr('col_executor') }}</th>
          <th scope="col" class="gw-th-end">{{ tr('col_actions') }}</th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="p in rows"
          :key="p.provider_id"
          :class="{ 'is-selected': String(p.provider_id) === selectedId }"
        >
          <td class="gw-provider-name-cell" :title="p.name || p.platform">
            <button type="button" class="gw-name-link" @click="$emit('open-detail', p)">
              {{ p.name || p.platform }}
            </button>
            <div class="gw-mono" :title="p.provider_id">
              {{ helpers.shortId(p.provider_id, 18) }}
            </div>
          </td>
          <td>
            <span class="gw-pill is-blue">{{ p.platform }}</span>
          </td>
          <td class="gw-provider-url-cell" :title="p.endpoint">{{ p.endpoint || '—' }}</td>
          <td>
            <span class="gw-status"
              ><i :class="['gw-dot', p.enabled ? '' : 'off']" aria-hidden="true"></i
              >{{ p.enabled ? tr('enabled') : tr('disabled') }}</span
            ><ValidationBadge
              :visible="helpers.validationChipVisible(p)"
              :state="helpers.validationState(p)"
              :label="helpers.validationLabel(p)"
              :title="helpers.validationTitle(p)"
            /><span
              v-if="p.credential_ref_state === 'missing'"
              class="gw-val-chip is-invalid"
              :title="tr('credential_missing_tip')"
              >{{ tr('credential_missing') }}</span
            >
          </td>
          <td class="gw-num">{{ p.max_sandboxes == null ? '—' : p.max_sandboxes }}</td>
          <td class="gw-executor-cell" :title="helpers.executorTitle(p)">
            <span :class="['gw-exec-chip', 'is-' + helpers.executorState(p)]">{{
              helpers.executorLabel(p)
            }}</span>
            <span
              v-if="helpers.llmChipVisible(p)"
              :class="['gw-llm-chip', 'is-' + helpers.llmState(p)]"
              :title="helpers.llmTitle(p)"
              >{{ helpers.llmLabel(p) }}</span
            >
            <div class="gw-exec-meta">
              {{ tr('executor_workers', { n: helpers.executorCount(p) }) }}
            </div>
          </td>
          <td>
            <div class="gw-actions">
              <button
                class="btn btn-o btn-sm"
                :title="tr('action_templates')"
                :aria-label="tr('action_templates')"
                @click="$emit('select', p)"
              >
                <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                  <use href="#gw-i-templates" />
                </svg>
                <span class="gw-btn-txt">{{ tr('action_templates') }}</span>
              </button>
              <button
                class="btn btn-o btn-sm gw-more-btn gw-icon-btn"
                :aria-label="tr('more_actions')"
                :title="tr('more_actions')"
                @click.stop="$emit('toggle-menu', p, $event)"
              >
                <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                  <use href="#gw-i-more" />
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
import ValidationBadge from './ValidationBadge.vue'

defineProps({
  tr: { type: Function, required: true },
  helpers: { type: Object, required: true },
  rows: { type: Array, default: () => [] },
  selectedId: { type: String, default: '' },
})
defineEmits(['open-detail', 'select', 'toggle-menu'])
</script>

<style scoped>
/* Apple 风格 Provider 栅格：与 Worker 表同一套表头 / 行高 / 留白 / 1px 低对比分隔线 */
.gw-provider-table {
  table-layout: fixed;
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
}
.gw-col-provider-name {
  width: 31%;
}
.gw-col-provider-platform {
  width: 8%;
}
.gw-col-provider-url {
  width: 19%;
}
.gw-col-provider-status {
  width: 12%;
}
.gw-col-provider-capacity {
  width: 7%;
}
.gw-col-provider-executor {
  width: 12%;
}
.gw-col-provider-actions {
  width: 11%;
}
.gw-provider-table thead th {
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
.gw-provider-table thead th:first-child {
  padding-left: 18px;
}
.gw-provider-table thead th:last-child {
  padding-right: 18px;
}
.gw-provider-table thead th.gw-th-end {
  text-align: right;
}
.gw-provider-table tbody tr {
  height: 64px;
}
.gw-provider-table tbody td {
  padding: 12px;
  border-bottom: 1px solid var(--gw-line-5);
  color: var(--gw-ink-2);
  vertical-align: middle;
}
.gw-provider-table tbody td:first-child {
  padding-left: 18px;
}
.gw-provider-table tbody td:last-child {
  padding-right: 18px;
}
.gw-provider-table tbody tr:last-child td {
  border-bottom: 0;
}
.gw-provider-table tbody tr:hover td {
  background: var(--gw-soft-hover);
}
.gw-provider-table tbody tr.is-selected td {
  background: var(--gw-blue-bg);
}
.gw-provider-table tbody tr.is-selected td:first-child {
  box-shadow: inset 3px 0 0 var(--gw-blue);
}
.gw-provider-name-cell {
  font-weight: 600;
  color: var(--gw-strong);
}
.gw-provider-url-cell {
  max-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--gw-ink-4);
  font-size: 12px;
}
.gw-name-link {
  display: block;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  border: 0;
  background: none;
  padding: 0;
  font: inherit;
  font-size: 14px;
  font-weight: 600;
  line-height: 1.3;
  color: var(--gw-strong);
  cursor: pointer;
  text-align: left;
}
.gw-name-link:hover {
  color: var(--gw-blue-2);
  text-decoration: none;
}
.gw-mono {
  margin-top: 3px;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: ui-monospace, Menlo, Consolas, monospace;
  font-size: 10.5px;
  color: var(--gw-muted-2);
}
.gw-status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--gw-ink);
  font-size: 12px;
  white-space: nowrap;
}
.gw-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--gw-green);
  flex: 0 0 auto;
  display: inline-block;
}
.gw-dot.off {
  background: var(--gw-faint-2);
}
.gw-pill {
  display: inline-block;
  background: var(--gw-blue-bg-5);
  color: var(--gw-blue-4);
  border-radius: 999px;
  padding: 1px 7px;
  font-size: 11px;
}
.gw-pill.is-blue {
  background: var(--gw-blue-bg-2);
  color: var(--gw-blue-3);
  border-color: var(--gw-blue-line);
}
.gw-num {
  font-variant-numeric: tabular-nums;
  color: var(--gw-ink);
}
.gw-executor-cell {
  white-space: nowrap;
}
.gw-exec-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  border: 1px solid var(--gw-ok-line-2);
  background: var(--gw-ok-bg-4);
  color: var(--gw-green);
  border-radius: var(--gw-pill);
  padding: 2px 9px;
  font-size: 11px;
  white-space: nowrap;
}
.gw-exec-chip.is-busy {
  background: var(--gw-warn-bg-3);
  border-color: var(--gw-warn-line);
  color: var(--gw-amber);
}
.gw-exec-chip.is-capability_mismatch {
  background: var(--gw-bad-bg-2);
  border-color: var(--gw-bad-line);
  color: var(--gw-bad-fg-2);
}
.gw-exec-chip.is-none,
.gw-exec-chip.is-unknown {
  background: var(--gw-soft-2);
  border-color: var(--gw-line-3);
  color: var(--gw-muted-2);
}
.gw-exec-chip.is-blocked {
  background: var(--gw-bad-bg-2);
  border-color: var(--gw-bad-line);
  color: var(--gw-bad-fg-2);
  font-weight: 600;
}
.gw-exec-chip.is-blocked.is-unknown {
  background: var(--gw-soft-2);
  border-color: var(--gw-line-3);
  color: var(--gw-ink-4);
  font-weight: 500;
}
.gw-llm-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 1px solid var(--gw-line-3);
  background: var(--gw-soft-2);
  color: var(--gw-muted-2);
  border-radius: var(--gw-pill);
  padding: 2px 8px;
  font-size: 11px;
  line-height: 1.5;
  white-space: nowrap;
  margin-left: 6px;
  vertical-align: middle;
}
.gw-llm-chip.is-missing_system,
.gw-llm-chip.is-missing_user {
  background: var(--gw-warn-bg-3);
  border-color: var(--gw-warn-line);
  color: var(--gw-amber);
}
.gw-llm-chip.is-configured {
  background: var(--gw-ok-bg-4);
  border-color: var(--gw-ok-line-2);
  color: var(--gw-green);
}
.gw-llm-chip.is-unknown {
  background: var(--gw-soft-2);
  border-color: var(--gw-line-3);
  color: var(--gw-ink-4);
}
.gw-val-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 1px solid var(--gw-warn-line);
  background: var(--gw-warn-bg-3);
  color: var(--gw-amber);
  border-radius: var(--gw-pill);
  padding: 2px 8px;
  font-size: 11px;
  line-height: 1.5;
  white-space: nowrap;
  margin-left: 6px;
  vertical-align: middle;
}
.gw-val-chip.is-validating {
  background: var(--gw-warn-bg-2);
  border-color: var(--gw-warn-line);
  color: var(--gw-warn-fg-2);
}
.gw-val-chip.is-invalid {
  background: var(--gw-bad-bg-2);
  border-color: var(--gw-bad-line);
  color: var(--gw-bad-fg-2);
}
.gw-ver-stale,
.gw-upgrade-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 1px solid var(--gw-line-3);
  background: var(--gw-soft-2);
  color: var(--gw-muted-2);
  border-radius: var(--gw-pill);
  padding: 1px 7px;
  font-size: 10.5px;
  line-height: 1.5;
  white-space: nowrap;
  vertical-align: middle;
}
.gw-upgrade-chip.is-warn {
  border-color: var(--gw-warn-line);
  background: var(--gw-warn-bg-3);
  color: var(--gw-amber);
  font-weight: 600;
}
.gw-upgrade-chip.is-danger {
  border-color: var(--gw-bad-line);
  background: var(--gw-bad-bg-2);
  color: var(--gw-bad-fg-2);
  font-weight: 600;
}
.gw-upgrade-chip.is-unknown {
  border-color: var(--gw-line-3);
  background: var(--gw-soft-2);
  color: var(--gw-ink-4);
}
.gw-exec-meta {
  font-size: 11px;
  color: var(--gw-faint);
}
.gw-actions {
  display: flex;
  gap: 6px;
  align-items: center;
  justify-content: flex-end;
  flex-wrap: nowrap;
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
.gw-table-scroll .gw-provider-table {
  min-width: 720px;
}
@media (max-width: 1359px) {
  .gw-cell-actions .gw-btn-txt,
  .gw-actions .gw-btn-txt {
    display: none;
  }
  .gw-actions .btn {
    width: 28px;
    padding: 0;
    justify-content: center;
  }
}
@media (max-width: 959px) {
  .gw-table-scroll .gw-provider-table {
    min-width: 0;
  }
  .gw-provider-table {
    display: block;
  }
  .gw-provider-table thead {
    display: none;
  }
  .gw-provider-table tbody {
    display: block;
  }
  .gw-provider-table tbody tr {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-start;
    gap: 10px 14px;
    height: auto;
    margin: 0 0 10px;
    padding: 14px 16px;
    border: 1px solid var(--gw-line-3);
    border-radius: 12px;
    background: var(--gw-surface);
  }
  .gw-provider-table tbody tr:last-child {
    margin-bottom: 0;
  }
  .gw-provider-table tbody td,
  .gw-provider-table tbody td:first-child,
  .gw-provider-table tbody td:last-child {
    display: block;
    width: auto;
    min-width: 0;
    padding: 0;
    border: 0;
  }
  .gw-provider-table tbody tr:hover td {
    background: transparent;
  }
  .gw-provider-table tbody tr.is-selected td:first-child {
    box-shadow: none;
  }
  .gw-provider-table tbody tr.is-selected {
    border-color: var(--gw-blue-line-2);
  }
  .gw-provider-name-cell {
    flex: 1 1 100%;
  }
  .gw-provider-url-cell {
    flex: 1 1 100%;
    max-width: none;
  }
  .gw-provider-table tbody td {
    flex: 1 1 44%;
  }
  .gw-provider-table tbody td:last-child {
    flex: 1 1 100%;
    padding-top: 8px;
    border-top: 1px solid var(--gw-line-5);
  }
  .gw-actions {
    justify-content: flex-start;
    gap: 8px;
  }
  .gw-actions .gw-btn-txt {
    display: inline;
  }
  .gw-actions .btn {
    width: auto;
    padding: 0 10px;
  }
}
.gw-ic {
  width: 14px;
  height: 14px;
  flex: 0 0 auto;
  margin-right: 0;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.8;
  stroke-linecap: round;
  stroke-linejoin: round;
  vertical-align: -2px;
}
</style>
