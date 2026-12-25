<template>
          <div  class="gw-detail-body gw-detail-templates">
        <div class="gw-template-toolbar">
          <input v-model.trim="templateSearch" class="ipt gw-template-search" :placeholder="tr('template_search_placeholder')" @keyup.enter="applyTemplateSearch" />
          <button class="btn btn-o btn-sm" :disabled="templateQuerying" :aria-busy="templateQuerying" :title="templateQuerying ? tr('querying') : ''" @click="applyTemplateSearch">
            <span v-if="templateQuerying" class="gw-spinner"></span><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-search"/></svg>{{ templateQuerying ? tr('querying') : tr('query') }}
          </button>
          <button v-if="appliedTemplateQ" class="btn btn-o btn-sm" :disabled="templateQuerying" :title="tr('clear')" @click="clearTemplateSearch">
            <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-close"/></svg>{{ tr('clear') }}
          </button>
          <span v-if="executorBlockedReason(selected)" :class="['gw-risk-note', executorAlertTone(selected)]">
            {{ executorAlertTitle(selected) }}
            <button type="button" class="gw-risk-btn" :class="executorAlertTone(selected)"
                    :title="executorTitle(selected)"
                    :aria-expanded="riskPop.open && riskPop.key === 'executor'"
                    aria-controls="gw-risk-pop"
                    @click.stop="toggleRiskPop('executor', $event, executorAlertTitle(selected), executorAlertBody(selected), executorAlertTone(selected))">
              <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-warn"/></svg>
            </button>
          </span>
          <span v-else :class="['gw-exec-chip', 'is-' + executorState(selected)]" :title="executorTitle(selected)">
            {{ tr('executor_label') }} {{ executorCount(selected) }} · {{ executorLabel(selected) }}
          </span>
          <span v-if="legacyTemplateCount" class="gw-risk-note is-danger gw-legacy-note">
            {{ tr('legacy_short_title') }}
            <button type="button" class="gw-risk-btn is-danger"
                    :title="tr('legacy_banner', { n: legacyTemplateCount })"
                    :aria-expanded="riskPop.open && riskPop.key === 'legacy-toolbar'"
                    aria-controls="gw-risk-pop"
                    @click.stop="toggleRiskPop('legacy-toolbar', $event, tr('legacy_detail_title'), tr('legacy_banner', { n: legacyTemplateCount }), 'is-danger')">
              <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-warn"/></svg>
            </button>
          </span>
          <div class="gw-template-actions">
            <button class="btn btn-o btn-sm" :disabled="busy || !providerActionReady(selected)" :title="providerActionTip(selected)" @click="openSandboxes(selected)"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-box"/></svg>{{ tr('view_sandboxes') }}</button>
            <button class="btn btn-o btn-sm gw-primary" :disabled="busy" @click="openEditProvider(selected)"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-edit"/></svg>{{ tr('action_edit') }}</button>
            <button class="btn btn-o btn-sm" :disabled="busy" @click="attachTo(selected)"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-plug"/></svg>{{ tr('attach_worker') }}</button>
            <button class="btn btn-o btn-sm" :disabled="busy || scanActive" :title="tr('scan_queue_tip')" :aria-busy="scanActive" @click="scan">
              <span v-if="scanActive" class="gw-spinner"></span><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-scan"/></svg>{{ scanActive ? tr('scan_status_running') : tr('scan_templates') }}
            </button>
            <button class="btn btn-o btn-sm" :disabled="busy || !providerActionReady(selected)" :title="providerActionTip(selected)" @click="cleanupMissing">
              <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-trash"/></svg>{{ tr('cleanup_missing') }}
            </button>
          </div>
        </div>
        <div v-if="job" :class="['gw-scan-status', 'is-' + (job.status || 'queued'), { 'is-partial': scanPartial }]" :title="tr('scan_job') + ': ' + job.job_id">
          <span class="gw-scan-pill">{{ scanPartial ? tr('scan_status_partial') : scanStatusLabel(job.status) }}</span>
          <span class="gw-scan-msg">{{ job.status === 'failed' ? humanizeErrorText(job.error) : scanStatusText(job) }}</span>
          <button v-if="job.status === 'failed'" class="gw-scan-link" @click="openEditProvider(selected)">{{ tr('action_edit') }}</button>
          <button class="gw-scan-x" :aria-label="tr('close')" :disabled="scanActive" :title="scanActive ? tr('scan_status_running') : ''" @click="closeScan">×</button>
        </div>
        <div v-if="templatesError && !templatesLoading" class="gw-error-state" role="alert" data-testid="templates-error">
          <b>{{ tr('templates_error_title') }}</b>
          <p>{{ templatesError }}</p>
          <button class="btn btn-o btn-sm" @click="retryTemplates">{{ tr('retry') }}</button>
        </div>
        <div v-else class="gw-list-wrap">
        <div v-if="templatesLoading || templateQuerying" class="gw-list-mask" role="status" aria-live="polite">
          <span class="gw-loader"></span>{{ templateQuerying ? tr('querying') : tr('loading_templates') }}
        </div>
        <div class="gw-table-scroll">
        <table v-if="filteredTemplates.length" class="tbl gw-tbl gw-template-table">
          <colgroup><col style="width:30%"><col style="width:10%"><col style="width:8%"><col style="width:8%"><col style="width:16%"><col style="width:10%"><col style="width:18%"></colgroup>
          <thead><tr><th scope="col">{{ tr('col_template') }}</th><th scope="col">{{ tr('col_review') }}</th><th scope="col">{{ tr('col_runtime') }}</th><th scope="col">{{ tr('col_probe') }}</th><th scope="col">{{ tr('col_detected') }}</th><th scope="col">{{ tr('col_publish') }}</th><th scope="col">{{ tr('col_actions') }}</th></tr></thead>
          <tbody>
            <tr v-for="t in pagedTemplates" :key="t.id">
              <td><b class="gw-template-name" :title="t.name">{{ t.name }}</b></td>
              <td><span :class="['gw-pill', 'gw-review-' + (t.review_status || 'draft')]">{{ reviewLabel(t) }}</span></td>
              <td><span :class="['gw-run', t.enabled ? 'on' : 'off']">{{ t.enabled ? tr('run_enabled') : tr('run_disabled') }}</span></td>
              <td>
                <span class="gw-probe" :class="probeJobActive(t) ? 'is-running' : (t.probe_legacy_synthetic ? 'is-legacy' : 'is-' + (t.probe_status || 'pending'))" :title="probeJobTitle(t)">
                  {{ probeJobLabel(t) }}
                </span>
                <button v-if="!probeJobActive(t) && t.probe_legacy_synthetic"
                      type="button"
                      class="gw-risk-btn is-danger gw-risk-btn-sm"
                      :title="tr('probe_legacy_tip')"
                      :aria-expanded="riskPop.open && riskPop.key === 'legacy-row-' + t.id"
                      aria-controls="gw-risk-pop"
                      @click.stop="toggleRiskPop('legacy-row-' + t.id, $event, tr('legacy_detail_title'), tr('legacy_row_body'), 'is-danger')">
                  <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-warn"/></svg>
                </button>
                <div v-if="!probeJobActive(t) && probeJobError(t)" class="gw-probe-error" :title="probeJobError(t)">{{ probeJobError(t) }}</div>
                <div v-if="t.source_status && t.source_status !== 'ready'" class="gw-muted gw-small">{{ tr('source_status', { status: sourceStatusLabel(t.source_status) }) }}</div>
              </td>
              <td>
                <div v-if="boundEngines(t).length" class="gw-engine-list">
                  <span v-for="b in boundEngines(t)" :key="b.engine || b.engine_name" class="gw-engine-pill"
                        :title="engineSourceTitle(b)">
                    {{ b.engine_name || engineName(b.engine) }}
                    <small>{{ tr('engine_state_' + (b.state || 'unbound')) }}</small>
                  </span>
                </div>
                <span v-else class="gw-none">{{ tr('no_engines') }}</span>
                <div v-if="boundEngines(t).length" class="gw-muted gw-small">{{ tr('engine_count', { n: t.engine_count || boundEngines(t).length }) }}</div>
                <div v-if="t.last_probe_at && (t.probe_status === 'ok' || t.probe_status === 'failed')" class="gw-time">{{ t.last_probe_at }}</div>
              </td>
              <td>
                <div v-if="t.probe_status === 'ok'" class="gw-engine-config">
                  <label v-for="e in engineChoices(t)" :key="e"
                         :class="['gw-engine-check', { on: (engineDrafts[t.id] || []).includes(e) }]">
                    <input type="checkbox" :value="e" v-model="engineDrafts[t.id]" />
                    {{ e }}
                  </label>
                </div>
                <span v-else class="gw-none">—</span>
              </td>
              <td><div class="gw-row-actions">
                <button class="btn btn-o btn-sm gw-action-probe" :disabled="busy || rowLocked(t) || probeJobActive(t) || templateUnavailable(t) || !probeExecutorReady(selected)" :title="templateUnavailable(t) ? tr('template_unavailable') : probeBlockedTip(selected)" :aria-busy="probeJobActive(t)" @click="probe(t)">
                  <span v-if="probeJobActive(t)" class="gw-spinner"></span><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-probe"/></svg>{{ probeJobActive(t) ? tr('busy_probe') : tr('probe_action') }}
                </button>
                <button class="btn btn-o btn-sm gw-action-publish" :disabled="busy || rowLocked(t) || probeJobActive(t) || t.probe_status !== 'ok' || !(engineDrafts[t.id] || []).length"
                        :title="publishTitle(t)"
                        :aria-busy="isBusy(t, 'publish')" @click="publish(t)">
                  <span v-if="isBusy(t, 'publish')" class="gw-spinner"></span><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-publish"/></svg>{{ isBusy(t, 'publish') ? tr('busy_publish') : tr('publish_action') }}
                </button>
                <button class="btn btn-o btn-sm gw-action-disable" :disabled="busy || rowLocked(t)" :aria-busy="isBusy(t, 'disable')" @click="disableTemplate(t)">
                  <span v-if="isBusy(t, 'disable')" class="gw-spinner"></span><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-disable"/></svg>{{ isBusy(t, 'disable') ? tr('busy_disable') : tr('action_disable') }}
                </button>
                <button class="btn btn-o btn-sm gw-action-delete" :disabled="busy || rowLocked(t)" :aria-busy="isBusy(t, 'delete')" :title="deleteTitle(t)" @click="deleteTemplate(t)">
                  <span v-if="isBusy(t, 'delete')" class="gw-spinner"></span><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-trash"/></svg>{{ isBusy(t, 'delete') ? tr('busy_delete') : tr('action_delete') }}
                </button>
              </div></td>
            </tr>
          </tbody>
        </table>
        </div>
        <div v-if="filteredTemplates.length" class="gw-pager">
          <span class="gw-pager-info">{{ tr('total', { n: filteredTemplates.length }) }}</span>
          <div class="gw-pager-btns">
            <button class="gw-pager-btn" :aria-label="tr('prev_page')" :disabled="templatePage <= 1" @click="templatePage--">‹</button>
            <span class="gw-pager-label">{{ templatePage }} / {{ templatePages }}</span>
            <button class="gw-pager-btn" :aria-label="tr('next_page')" :disabled="templatePage >= templatePages" @click="templatePage++">›</button>
          </div>
        </div>
        <div v-if="!templatesError && !filteredTemplates.length && !templatesLoading" class="gw-empty gw-template-empty">
          <span class="gw-empty-ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-templates"/></svg></span>
          <b>{{ appliedTemplateQ ? tr('no_template_match') : tr('empty_templates_title') }}</b>
          <p>{{ appliedTemplateQ ? tr('no_template_match_hint') : tr('empty_templates_hint') }}</p>
        </div>
        </div>
          </div>
</template>

<script setup>
defineProps([
  'appliedTemplateQ',
  'applyTemplateSearch',
  'attachTo',
  'busy',
  'cleanupMissing',
  'clearTemplateSearch',
  'closeScan',
  'deleteTemplate',
  'deleteTitle',
  'disableTemplate',
  'engineChoices',
  'engineDrafts',
  'engineName',
  'executorAlertBody',
  'executorAlertTitle',
  'executorAlertTone',
  'executorBlockedReason',
  'executorCount',
  'executorLabel',
  'executorState',
  'executorTitle',
  'filteredTemplates',
  'humanizeErrorText',
  'isBusy',
  'job',
  'legacyTemplateCount',
  'openEditProvider',
  'openSandboxes',
  'pagedTemplates',
  'probe',
  'probeBlockedTip',
  'probeExecutorReady',
  'probeJobActive',
  'probeJobError',
  'probeJobLabel',
  'probeJobTitle',
  'providerActionReady',
  'providerActionTip',
  'publish',
  'publishTitle',
  'retryTemplates',
  'reviewLabel',
  'riskPop',
  'rowLocked',
  'scan',
  'scanActive',
  'scanPartial',
  'scanStatusLabel',
  'scanStatusText',
  'selected',
  'templatePage',
  'templatePages',
  'templateQuerying',
  'templateUnavailable',
  'templates',
  'templatesError',
  'templatesLoading',
  'toggleRiskPop',
])
const templateSearch = defineModel('templateSearch')
// 文案仍走 admin.global_workers 命名空间：组件内自取短键 tr()，
// 语言切换由 useI18n 统一驱动，不复制页面语言状态。
import { useI18n } from '../../../composables/useI18n.js'
const { t } = useI18n('admin.global_workers')
const tr = (key, params) => t(key, params)
function sourceStatusLabel(st) {
  const s = String(st || '').trim().toLowerCase()
  if (!s) return tr('source_status_unknown')
  const key = 'source_status_' + s
  const v = tr(key)
  return v === key ? tr('source_status_unknown') : v
}
function boundEngines(tpl) {
  if (Array.isArray(tpl && tpl.bound_engines)) return tpl.bound_engines
  return ((tpl && tpl.engines) || []).map((e) => ({
    engine: e, engine_name: '', state: '', source_device: '', source_credential: '',
  }))
}
function engineSourceTitle(b) {
  const parts = []
  if (b.source_credential) parts.push(b.source_credential)
  if (b.source_device) parts.push(b.source_device)
  return parts.join(' · ')
}
</script>

<style scoped>
.gw-switch-card.on{border-color:var(--gw-blue-2);background:var(--gw-blue-bg);box-shadow:0 0 0 1px var(--gw-blue-2) inset}
.gw-tab.on{color:var(--gw-strong);border-bottom-color:var(--gw-blue-2);font-weight:600}
.gw-empty-ic{font-size:26px;line-height:1}
.gw-probe{display:inline-block;border-radius:999px;padding:1px 8px;font-size:11px;background:var(--gw-soft-2);color:var(--gw-muted-2)}
.gw-probe.is-ok{background:var(--gw-ok-bg-2);color:var(--gw-ok-fg-2)}
.gw-probe.is-failed{background:var(--gw-bad-bg-3);color:var(--gw-bad-fg)}
.gw-probe.is-running{background:var(--gw-warn-bg);color:var(--gw-warn-fg)}
.gw-probe-error{max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gw-template-table{table-layout:fixed}
.gw-template-table th,.gw-template-table td{overflow:hidden;text-overflow:ellipsis}
.gw-engine-config{display:flex;flex-wrap:wrap;gap:4px;margin-bottom:4px}
.gw-engine-check{display:inline-flex;align-items:center;gap:4px;border:1px solid var(--gw-line-3);border-radius:999px;padding:1px 7px;font-size:11px;color:var(--gw-muted-2);background:var(--gw-surface);cursor:pointer}
.gw-engine-check.on{border-color:var(--gw-ok-accent);background:var(--gw-ok-bg);color:var(--gw-ok-fg)}
.gw-engine-check input{width:12px;height:12px;margin:0}
.gw-engine-list{display:flex;gap:4px;flex-wrap:wrap;margin-bottom:4px}
.gw-engine-pill{display:inline-block;background:var(--gw-ok-bg);color:var(--gw-ok-fg);border:1px solid var(--gw-ok-line);border-radius:999px;padding:1px 7px;font-size:11px}
.gw-run{display:inline-block;border-radius:999px;padding:1px 7px;font-size:11px;background:var(--gw-soft-2);color:var(--gw-muted-2)}
.gw-run.on{background:var(--gw-ok-bg);color:var(--gw-ok-fg)}
.gw-row-actions{display:flex;gap:4px;flex-wrap:nowrap;align-items:center}
.gw-action-probe{min-width:66px}
.gw-probe{min-width:54px;text-align:center}
.gw-row-actions{min-height:24px}
.gw-template-actions{display:flex;gap:8px;margin-left:auto;align-self:center}
.gw-run.bad{background:var(--gw-bad-bg-3);color:var(--gw-bad-fg-2)}
.gw-scan-status{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:0 0 10px;padding:7px 10px;border:1px solid var(--gw-line-3);border-radius:8px;background:var(--gw-soft);font-size:11.5px;color:var(--gw-muted-2)}
.gw-scan-pill{display:inline-flex;align-items:center;padding:1px 7px;border-radius:999px;font-size:10.5px;font-weight:600;background:var(--gw-indigo-bg-2);color:var(--gw-indigo-fg-2);white-space:nowrap}
.gw-scan-status.is-succeeded .gw-scan-pill{background:var(--gw-ok-bg-2);color:var(--gw-ok-fg-2)}
.gw-scan-status.is-failed .gw-scan-pill{background:var(--gw-bad-bg-3);color:var(--gw-bad-fg)}
.gw-scan-status.is-partial .gw-scan-pill{background:var(--gw-warn-bg);color:var(--gw-warn-fg)}
.gw-scan-status.is-running .gw-scan-pill{background:var(--gw-blue-bg-4);color:var(--gw-link-2)}
.gw-scan-msg{min-width:0;overflow-wrap:anywhere}
.gw-scan-link{border:0;background:none;color:var(--gw-link);cursor:pointer;font-size:11.5px;padding:0}
.gw-scan-link:hover{text-decoration:underline}
.gw-scan-x{margin-left:auto;border:0;background:none;color:var(--gw-faint);cursor:pointer;font-size:15px;line-height:1;padding:0 2px}
.gw-scan-x:disabled{opacity:.4;cursor:not-allowed}
.gw-template-empty{padding-top:34px}
.gw-template-toolbar{display:flex;align-items:center;gap:8px;flex-wrap:nowrap;overflow-x:auto;margin:0 0 12px;padding-bottom:2px}
.gw-template-toolbar .gw-template-actions{display:flex;align-items:center;gap:6px;flex-wrap:nowrap;margin-left:auto}
.gw-template-search{flex:0 0 220px;height:34px;background:var(--bg);border:1px solid var(--b);border-radius:8px;padding:0 10px}
.gw-template-name{display:block;font-size:12.5px;font-weight:600;color:var(--gw-strong);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gw-none{color:var(--gw-faint);font-size:12px}
.gw-time{font-size:10px;color:var(--gw-faint);margin-top:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.gw-probe-error{max-width:190px;font-size:11px;color:var(--gw-bad-fg-2);background:var(--gw-bad-bg);border:1px solid var(--gw-bad-line);border-radius:5px;padding:3px 6px;margin-top:4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gw-probe{background:var(--gw-soft-2);color:var(--gw-ink-4);font-size:10.5px;padding:2px 8px;border-radius:5px}
.gw-probe.is-pending{background:var(--gw-blue-bg);color:var(--gw-ink-4)}
.gw-probe.is-ok{background:var(--gw-ok-bg-2);color:var(--gw-ok-fg-3)}
.gw-probe.is-failed{background:var(--gw-bad-bg-3);color:var(--gw-bad-fg-2)}
.gw-probe.is-running{background:var(--gw-warn-bg);color:var(--gw-warn-fg)}
.gw-template-table th{background:var(--gw-soft);color:var(--gw-ink-4);font-size:10px;font-weight:600;text-transform:none;letter-spacing:0;border-bottom:1px solid var(--gw-line-3);padding:9px 10px}
.gw-template-table td{border-bottom:1px solid var(--gw-line-5);padding:10px;color:var(--gw-ink-2);font-size:12px}
.gw-template-table tbody tr:hover td{background:var(--gw-soft-hover)}
.gw-template-table tbody tr:last-child td{border-bottom:0}
.gw-action-probe{color:var(--gw-blue-2)!important;border-color:var(--gw-blue-line)!important;background:var(--gw-blue-bg)!important}
.gw-action-probe:hover{background:var(--gw-blue-bg-4)!important}
.gw-action-publish{color:var(--gw-blue-2)!important;border-color:var(--gw-blue-line)!important}
.gw-action-publish:not(:disabled){background:var(--gw-blue-bg)!important}
.gw-action-disable{color:var(--gw-bad-fg-2)!important;border-color:var(--gw-bad-line)!important}
.gw-action-disable:hover{background:var(--gw-bad-bg)!important}
.gw-engine-check{border-color:var(--gw-blue-bg-4);color:var(--gw-ink-4);background:var(--gw-surface);padding:2px 8px;border-radius:6px;font-size:10.5px}
.gw-engine-check.on{border-color:var(--gw-blue-line-2);background:var(--gw-blue-bg);color:var(--gw-blue-2);font-weight:600}
.gw-engine-pill{background:var(--gw-blue-bg);color:var(--gw-blue-2);border-color:var(--gw-blue-line);border-radius:5px;font-size:10.5px;padding:2px 7px}
.gw-run.on{background:var(--gw-ok-bg-2);color:var(--gw-ok-fg-3)}
.gw-muted{color:var(--gw-ink-4)}
/* executor chip */
.gw-exec-chip{display:inline-flex;align-items:center;gap:5px;border:1px solid var(--gw-ok-line-2);background:var(--gw-ok-bg-4);color:var(--gw-green);border-radius:var(--gw-pill);padding:2px 9px;font-size:11px;white-space:nowrap}
.gw-exec-chip.is-busy{background:var(--gw-warn-bg-3);border-color:var(--gw-warn-line);color:var(--gw-amber)}
.gw-exec-chip.is-capability_mismatch{background:var(--gw-bad-bg-2);border-color:var(--gw-bad-line);color:var(--gw-bad-fg-2)}
.gw-exec-chip.is-none,.gw-exec-chip.is-unknown{background:var(--gw-soft-2);border-color:var(--gw-line-3);color:var(--gw-muted-2)}
.gw-exec-chip.is-blocked{background:var(--gw-bad-bg-2);border-color:var(--gw-bad-line);color:var(--gw-bad-fg-2);font-weight:600}
.gw-exec-chip.is-blocked.is-unknown{background:var(--gw-soft-2);border-color:var(--gw-line-3);color:var(--gw-ink-4);font-weight:500}
/* detail templates: let the toolbar wrap instead of horizontal-scrolling the page */
.gw-template-toolbar{flex-wrap:wrap;overflow:visible}
.gw-template-toolbar .gw-template-actions{margin-left:auto}
.gw-template-toolbar .gw-exec-chip{max-width:100%;overflow:hidden;text-overflow:ellipsis}
.gw-probe.is-legacy{background:var(--gw-warn-bg-4);color:var(--gw-warn-fg);border:1px solid var(--gw-warn-line);font-weight:600;max-width:96px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;vertical-align:middle}
.gw-probe.is-failed{background:var(--gw-bad-bg-3);color:var(--gw-bad-fg);border:1px solid var(--gw-bad-line);font-weight:600}
.gw-probe.is-pending{background:var(--gw-line-5);color:var(--gw-ink-2);border:1px solid var(--gw-line-4)}
.gw-exec-chip.is-none{background:var(--gw-bad-bg-2);border-color:var(--gw-bad-line);color:var(--gw-bad-fg-2);font-weight:600}
.gw-exec-chip.is-capability_mismatch{background:var(--gw-bad-bg-2);border-color:var(--gw-bad-line);color:var(--gw-bad-fg-2);font-weight:600}
.gw-exec-chip.is-unknown{background:var(--gw-warn-bg-3);border-color:var(--gw-warn-line);color:var(--gw-warn-fg);font-weight:600}
.gw-exec-chip.is-blocked{background:var(--gw-bad-bg-2);border-color:var(--gw-bad-line);color:var(--gw-bad-fg-2);font-weight:600}
.gw-run.bad{background:var(--gw-bad-bg-3);color:var(--gw-bad-fg);border:1px solid var(--gw-bad-line);font-weight:600}
</style>
