<template>
          <div  class="gw-detail-body gw-overview">
            <section class="gw-inset">
              <div class="gw-inset-head"><h4>{{ tr('connection_info') }}</h4></div>
              <div class="gw-conn-groups">
                <section class="gw-conn-group gw-conn-access">
                  <h5>{{ tr('conn_access') }}</h5>
                  <div class="gw-conn-url-row">
                    <span class="gw-conn-url" :title="selected.endpoint || ''">{{ selected.endpoint || '—' }}</span>
                    <button type="button" class="gw-copy-btn"
                            :title="copiedField === 'endpoint' ? tr('copied') : tr('copy_value')"
                            :aria-label="copiedField === 'endpoint' ? tr('copied') : tr('copy_value')"
                            @click="copy(selected.endpoint, 'endpoint')">
                      <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use :href="copiedField === 'endpoint' ? '#gw-i-check' : '#gw-i-copy'"/></svg>
                    </button>
                  </div>
                  <div class="gw-conn-grid">
                    <div class="gw-ov-field"><span>{{ tr('platform') }}</span><b>{{ selected.platform }}</b></div>
                    <div class="gw-ov-field"><span>{{ tr('col_status') }}</span><b><span class="gw-status"><i :class="['gw-dot', selected.enabled ? '' : 'off']" aria-hidden="true"></i>{{ selected.enabled ? tr('enabled') : tr('disabled') }}</span></b></div>
                  </div>
                </section>
                <section v-if="selected.platform === 'cubesandbox'" class="gw-conn-group">
                  <h5>{{ tr('conn_proxy') }}</h5>
                  <div class="gw-conn-grid">
                    <div class="gw-ov-field"><span>{{ tr('cube_proxy_ip') }}</span><b>{{ proxyLabel(selected) }}</b></div>
                    <div class="gw-ov-field"><span>{{ tr('sandbox_domain') }}</span><b>{{ sandboxDomainLabel(selected) }}</b></div>
                  </div>
                </section>
                <section :class="['gw-conn-group', { 'is-full': selected.platform !== 'cubesandbox' }]">
                  <h5>{{ tr('conn_capacity_exec') }}</h5>
                  <div class="gw-conn-grid">
                    <div class="gw-ov-field"><span>{{ tr('metric_capacity') }}</span><b>{{ tr('capacity_value', { n: selected.max_sandboxes == null ? '—' : selected.max_sandboxes }) }}</b></div>
                    <div class="gw-ov-field"><span>{{ tr('metric_executor') }}</span><b class="gw-conn-exec">
                      <span :class="['gw-metric-exec', 'is-' + executorState(selected)]">{{ executorMetricLabel(selected) }}</span>
                      <button v-if="executorBlockedReason(selected)" type="button"
                              class="gw-risk-btn" :class="executorAlertTone(selected)"
                              :title="executorTitle(selected)"
                              :aria-expanded="riskPop.open && riskPop.key === 'executor-overview'"
                              aria-controls="gw-risk-pop"
                              @click.stop="toggleRiskPop('executor-overview', $event, executorAlertTitle(selected), executorAlertBody(selected), executorAlertTone(selected))">
                        <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-warn"/></svg>
                      </button>
                    </b></div>
                  </div>
                </section>
                <div class="gw-conn-id">
                  <span class="gw-conn-id-label">{{ tr('provider_id_label') }}</span>
                  <code class="gw-mono gw-conn-id-value" :title="selected.provider_id">{{ selected.provider_id }}</code>
                  <button type="button" class="gw-copy-btn"
                          :title="copiedField === 'provider_id' ? tr('copied') : tr('copy_value')"
                          :aria-label="copiedField === 'provider_id' ? tr('copied') : tr('copy_value')"
                          @click="copy(selected.provider_id, 'provider_id')">
                    <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use :href="copiedField === 'provider_id' ? '#gw-i-check' : '#gw-i-copy'"/></svg>
                  </button>
                </div>
              </div>
            </section>
            <section class="gw-inset">
              <div class="gw-inset-head"><h4>{{ tr('col_worker') }}</h4><span class="gw-inset-meta">{{ tr('worker_bound_count', { n: boundWorkers.length }) }}</span></div>
              <ul class="gw-ov-list">
                <li v-for="w in boundWorkers" :key="w.credential_id">
                  <span class="when">{{ w.last_seen_at || '—' }}</span>
                  <span class="gw-ov-worker">
                    <b>{{ w.name }}</b>
                    <div class="gw-small">{{ tr('worker_device_engines', { device: w.device_name || '—', n: w.online_engines || 0 }) }}</div>
                    <div class="gw-ov-cap">
                      <!-- 概览也只留状态与版本；能力/校验明细在 Worker 列表的 tooltip 里 -->
                      <span class="gw-we-status" :title="workerStatusTip(w)">
                        <i :class="['gw-dot', 'is-' + workerStatusView(w).tone]" aria-hidden="true"></i>
                        <span>{{ workerStatusView(w).text }}</span>
                      </span>
                      <span class="gw-ver-inline"><code :title="workerVersionTitle(w)">{{ workerVersionLabel(w) }}</code></span>
                    </div>
                  </span>
                </li>
                <li v-if="!boundWorkers.length"><span class="gw-small">{{ tr('empty_worker') }}</span></li>
              </ul>
            </section>
          </div>
</template>

<script setup>
defineProps([
  'boundWorkers',
  'copied',
  'copiedField',
  'copy',
  'executorAlertBody',
  'executorAlertTitle',
  'executorAlertTone',
  'executorBlockedReason',
  'executorMetricLabel',
  'executorState',
  'executorTitle',
  'proxyLabel',
  'riskPop',
  'sandboxDomainLabel',
  'selected',
  'toggleRiskPop',
  'workerStatusTip',
  'workerStatusView',
  'workerVersionLabel',
  'workerVersionTitle',
])
// 文案仍走 admin.global_workers 命名空间：组件内自取短键 tr()，
// 语言切换由 useI18n 统一驱动，不复制页面语言状态。
import { useI18n } from '../../../composables/useI18n.js'
const { t } = useI18n('admin.global_workers')
const tr = (key, params) => t(key, params)
</script>

<style scoped>
.gw-mono{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:10.5px;color:var(--gw-muted2);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-top:2px}
.gw-provider-name-cell .gw-mono{max-width:100%}
.gw-ov-cap{display:flex;align-items:center;gap:5px;flex-wrap:wrap;margin-top:4px;font-size:10.5px;color:var(--gw-muted-2)}
.gw-ver-inline code{font-size:10.5px;color:var(--gw-ink-3);background:var(--gw-soft-2);border-radius:4px;padding:0 4px}
/* overview */
.gw-overview{display:grid;grid-template-columns:minmax(0,1fr) 380px;gap:18px;align-items:start}
.gw-inset{border:1px solid var(--gw-line2);border-radius:var(--gw-radius-sm);overflow:hidden;min-width:0;background:var(--gw-surface)}
.gw-inset-head{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:11px 14px;border-bottom:1px solid var(--gw-line2);background:var(--gw-bg)}
.gw-inset-head h4{margin:0;font-size:13px;color:var(--gw-ink)}
.gw-inset-meta{font-size:10.5px;color:var(--gw-muted2);white-space:nowrap}
.gw-ov-field{min-width:0}
.gw-ov-field.wide{grid-column:1/-1}
.gw-ov-field span{display:block;font-size:10.5px;color:var(--gw-muted2)}
.gw-ov-field b{display:block;font-size:12.5px;margin-top:2px;color:var(--gw-ink);font-weight:600;overflow-wrap:anywhere}
.gw-ov-list{list-style:none;margin:0;padding:4px 14px 8px}
.gw-ov-list li{display:flex;gap:10px;padding:9px 0;border-bottom:1px solid var(--gw-line2);font-size:11.5px;min-width:0}
.gw-ov-list li:last-child{border-bottom:0}
.gw-ov-list .when{min-width:44px;color:var(--gw-muted2);font-size:10.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gw-ov-worker{min-width:0}
.gw-ov-worker b{display:block;font-size:12px;color:var(--gw-ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* ── Provider Overview connection cards ─────────────────────────────── */
.gw-conn-groups{display:grid;grid-template-columns:1fr 1fr;gap:14px;padding:14px}
.gw-conn-group{border:1px solid var(--gw-line2);border-radius:10px;padding:12px 14px;min-width:0;background:var(--gw-surface)}
.gw-conn-group.gw-conn-access{grid-column:1/-1}
.gw-conn-group.is-full{grid-column:1/-1}
.gw-conn-group h5{margin:0 0 10px;font-size:10.5px;font-weight:600;letter-spacing:.4px;text-transform:uppercase;color:var(--gw-muted2)}
.gw-conn-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px 16px}
.gw-conn-grid .gw-ov-field b{margin-top:2px}
.gw-conn-url-row{display:flex;align-items:center;gap:8px;margin:0 0 10px;min-width:0}
.gw-conn-url{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;color:var(--gw-ink)}
.gw-copy-btn{width:24px;height:24px;flex:0 0 24px;display:inline-flex;align-items:center;justify-content:center;border:1px solid var(--gw-line);border-radius:6px;background:var(--gw-surface);color:var(--gw-muted);cursor:pointer;padding:0}
.gw-copy-btn:hover{color:var(--gw-blue);border-color:color-mix(in srgb,var(--gw-blue) 45%,transparent);background:var(--gw-blue-bg-3)}
.gw-copy-btn:focus-visible{outline:2px solid color-mix(in srgb,var(--gw-blue) 45%,transparent);outline-offset:1px}
.gw-conn-exec{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.gw-conn-id{grid-column:1/-1;display:flex;align-items:center;gap:8px;padding-top:10px;border-top:1px solid var(--gw-line2);min-width:0}
.gw-conn-id-label{font-size:10.5px;color:var(--gw-muted2);white-space:nowrap}
.gw-conn-id-value{flex:1;min-width:0;font-size:10.5px;color:var(--gw-muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin:0}
</style>
