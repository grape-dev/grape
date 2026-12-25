<template>
      <section v-if="selected" class="gw-detail-page">
        <div class="gw-page-header">
          <div class="gw-page-heading">
            <button type="button" class="gw-back-icon" @click="backToProviderList" :aria-label="tr('back')" :title="tr('back')"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg></button>
            <div class="gw-page-heading-text">
              <h2>{{ selected.name }}</h2>
              <p class="gw-page-meta">
                <span class="gw-status"><i :class="['gw-dot', selected.enabled ? '' : 'off']" aria-hidden="true"></i>{{ selected.enabled ? tr('enabled') : tr('disabled') }}</span>
              </p>
            </div>
          </div>
          <div class="gw-actions">
            <button class="btn btn-o btn-sm gw-primary" :disabled="busy" @click="openEditProvider(selected)"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-edit"/></svg>{{ tr('action_edit') }}</button>
            <button class="btn btn-o btn-sm" :disabled="busy" @click="attachTo(selected)"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-plug"/></svg>{{ tr('attach_worker') }}</button>
            <button class="btn btn-o btn-sm gw-more-btn" :aria-label="tr('more_actions')" @click.stop="toggleRowMenu('provider', selected, $event)"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-more"/></svg>{{ tr('more_actions') }}</button>
          </div>
        </div>

        <div class="gw-metricbar">
          <div class="gw-metric"><span class="gw-metric-label">{{ tr('metric_workers') }}</span><span class="gw-metric-value"><b>{{ boundWorkers.length }}</b><em class="gw-metric-unit">{{ tr('metric_workers_unit') }}</em></span></div>
          <div class="gw-metric"><span class="gw-metric-label">{{ tr('metric_capacity') }}</span><span class="gw-metric-value"><b>{{ selected.max_sandboxes == null ? '—' : selected.max_sandboxes }}</b><em class="gw-metric-unit">{{ tr('metric_capacity_unit') }}</em></span></div>
          <div class="gw-metric"><span class="gw-metric-label">{{ tr('metric_templates') }}</span><span class="gw-metric-value"><b>{{ templates.length }}</b><em class="gw-metric-unit">{{ tr('metric_templates_unit') }}</em></span></div>
          <div class="gw-metric"><span class="gw-metric-label">{{ tr('metric_executor') }}</span><span class="gw-metric-value"><b :class="['gw-metric-exec', 'is-' + executorState(selected)]">{{ executorMetricLabel(selected) }}</b><em class="gw-metric-unit" aria-hidden="true"></em></span></div>
        </div>

        <div class="gw-card gw-detail-card">
          <div class="gw-detail-tabs" role="tablist">
            <button type="button" role="tab" :aria-selected="activeDetailTab === 'overview'" :class="{ on: activeDetailTab === 'overview' }" @click="setDetailTab('overview')">{{ tr('tab_overview') }}</button>
            <button type="button" role="tab" :aria-selected="activeDetailTab === 'templates'" :class="{ on: activeDetailTab === 'templates' }" @click="setDetailTab('templates')">{{ tr('tab_templates') }}</button>
            <button type="button" role="tab" :aria-selected="activeDetailTab === 'workers'" :class="{ on: activeDetailTab === 'workers' }" @click="setDetailTab('workers')">{{ tr('tab_workers') }}</button>
          </div>

        <slot />
        </div>
      </section>
</template>

<script setup>
defineProps([
  'activeDetailTab',
  'attachTo',
  'backToProviderList',
  'boundWorkers',
  'busy',
  'executorMetricLabel',
  'executorState',
  'openEditProvider',
  'selected',
  'setDetailTab',
  'templates',
  'toggleRowMenu',
])
// 文案仍走 admin.global_workers 命名空间：组件内自取短键 tr()，
// 语言切换由 useI18n 统一驱动，不复制页面语言状态。
import { useI18n } from '../../../composables/useI18n.js'
const { t } = useI18n('admin.global_workers')
const tr = (key, params) => t(key, params)
</script>

<style scoped>
.gw-actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
/* ── v7 primitives ──────────────────────────────────────────────────── */
/* page header */
.gw-page-header{display:flex;align-items:flex-start;justify-content:space-between;gap:16px;margin:0 0 14px}
.gw-page-heading{display:flex;align-items:flex-start;gap:12px;min-width:0}
.gw-page-heading-text{min-width:0}
.gw-page-header h2{margin:0;font-size:22px;line-height:1.2;letter-spacing:-.03em;color:var(--gw-ink);overflow-wrap:anywhere}
.gw-page-meta{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:6px 0 0;color:var(--gw-muted);font-size:12px;line-height:1.5;min-width:0}
/* actions */
.gw-actions{display:flex;gap:4px;align-items:center;flex-wrap:wrap}
/* metricbar */
.gw-metricbar{display:flex;align-items:stretch;background:var(--gw-surface);border:1px solid var(--gw-line);border-radius:14px;margin:0 0 14px;padding:10px 0;box-shadow:var(--sh,0 2px 8px rgba(0,0,0,.04));min-width:0}
.gw-metric{flex:1 1 0;padding:0 14px;border-right:1px solid var(--gw-line2);min-width:0;display:flex;flex-direction:column;min-height:38px}
.gw-metric:last-child{border-right:0}
/* label 一行、数值行一行：数值行用 flex baseline 对齐，第 4 格即使没有单位也和
   前三格的数字同基线（em 为空时只占位不撑高）。 */
.gw-metric-label{display:block;font-size:10px;text-transform:uppercase;letter-spacing:.5px;color:var(--gw-muted2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.gw-metric-value{display:flex;align-items:baseline;gap:4px;min-height:20px;min-width:0;margin-top:3px}
.gw-metric-value b{display:block;font-size:16px;line-height:20px;letter-spacing:-.2px;font-weight:600;color:var(--gw-ink);min-width:0;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gw-metric-unit{font-style:normal;font-size:10.5px;line-height:20px;color:var(--gw-muted);white-space:nowrap;flex:0 0 auto}
/* detail tabs / body */
.gw-detail-card{padding:0;overflow:hidden}
.gw-detail-tabs{display:flex;gap:2px;border-bottom:1px solid var(--gw-line);padding:0 20px;overflow-x:auto}
.gw-detail-tabs button{border:0;background:transparent;padding:11px 12px;color:var(--gw-muted);font-size:12.5px;cursor:pointer;border-bottom:2px solid transparent;white-space:nowrap;font-family:inherit}
</style>
