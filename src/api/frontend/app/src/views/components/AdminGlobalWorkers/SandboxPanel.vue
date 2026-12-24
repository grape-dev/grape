<template>
      <section  class="gw-card gw-sandbox-page">
        <div class="gw-sandbox-toolbar">
          <button type="button" class="gw-back-icon" @click="backFromSandboxes" :aria-label="tr('back')" :title="tr('back')"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg></button>
          <input v-model.trim="sandboxSearch" class="ipt gw-sandbox-search" :placeholder="tr('sandbox_search_placeholder')" @keyup.enter="applySandboxSearch" />
          <button class="btn btn-o btn-sm" :disabled="sandboxLoading || sandboxQuerying" :aria-busy="sandboxQuerying" :title="sandboxQuerying ? tr('querying') : ''" @click="applySandboxSearch">
            <span v-if="sandboxQuerying" class="gw-spinner"></span><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-search"/></svg>{{ sandboxQuerying ? tr('querying') : tr('query') }}
          </button>
          <button v-if="sandboxAppliedQ" class="btn btn-o btn-sm" :disabled="sandboxLoading || sandboxQuerying" :title="sandboxLoading ? tr('loading') : ''" @click="clearSandboxSearch"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-close"/></svg>{{ tr('clear') }}</button>
          <button class="btn btn-o btn-sm" :disabled="sandboxLoading || sandboxQuerying || !providerActionReady(sandboxProvider)" :title="providerActionTip(sandboxProvider)" @click="observeSandboxes"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-observe"/></svg>{{ tr('observe_now') }}</button>
          <span class="gw-spacer"></span>
          <span v-if="sandboxAppliedQ" class="gw-sandbox-search-tip">{{ tr('sandbox_searching') }}{{ sandboxAppliedQ }}</span>
        </div>
        <div v-if="sandboxGrandTotal > 0" class="gw-sandbox-stats">
          <button v-for="st in sandboxStats" :key="st.key"
                  :class="['gw-sandbox-stat', { on: sandboxStateFilter === st.key }]"
                  :disabled="sandboxLoading || sandboxQuerying"
                  @click="setSandboxState(st.key)">
            {{ st.label }} <b>{{ st.n }}</b>
          </button>
        </div>
        <!-- 错误态必须可操作：只报原因不让用户重试，等于把用户堵在这一页。 -->
        <div v-if="sandboxError" class="gw-err" role="alert" data-testid="sandboxes-error">
          <span class="gw-err-text">{{ humanizeErrorText(sandboxError) }}</span>
          <button class="btn btn-o btn-sm gw-err-retry" :disabled="sandboxLoading || sandboxQuerying" @click="loadSandboxes()">{{ tr('retry') }}</button>
        </div>
        <div class="gw-list-wrap">
          <div v-if="sandboxLoading || sandboxQuerying" class="gw-list-mask" role="status" aria-live="polite">
            <span class="gw-loader"></span>{{ sandboxQuerying ? tr('querying') : tr('loading') }}
          </div>
          <div class="gw-table-scroll">
            <table v-if="sandboxRows.length" class="tbl gw-tbl gw-sandbox-table">
              <thead><tr><th scope="col">{{ tr('sandbox_id') }}</th><th scope="col">{{ tr('sandbox_template') }}</th><th scope="col">{{ tr('sandbox_engine') }}</th><th scope="col">{{ tr('col_status') }}</th><th scope="col">{{ tr('sandbox_created') }}</th><th scope="col" :title="tr('sandbox_last_update_hint')">{{ tr('sandbox_last_refresh') }}</th><th scope="col">{{ tr('sandbox_freshness') }}</th><th scope="col">{{ tr('sandbox_task') }}</th></tr></thead>
              <tbody>
                <tr v-for="s in sandboxRows" :key="s.sandbox_id">
                  <td><code class="gw-sandbox-id" :title="s.sandbox_id">{{ shortId(s.sandbox_id) }}</code></td>
                  <td :title="s.template_name || s.template_id || ''">{{ s.template_name || '—' }}</td>
                  <td><span class="gw-pill">{{ s.engine_type || '—' }}</span></td>
                  <td>
                    <span :class="[sandboxStateClass(s.state), { 'is-residual': isSandboxResidual(s) }]"
                          :title="sandboxStatusTitle(s)">{{ sandboxStateLabel(s) }}</span>
                    <span v-if="isSandboxResidual(s)" class="gw-risk-note is-warning gw-sandbox-residual">
                      {{ tr('sandbox_residual') }}
                      <button type="button" class="gw-risk-btn is-warning gw-risk-btn-sm"
                              :title="tr('sandbox_residual_tip')"
                              :aria-expanded="riskPop.open && riskPop.key === 'sandbox-residual-' + s.sandbox_id"
                              aria-controls="gw-risk-pop"
                              @click.stop="toggleRiskPop('sandbox-residual-' + s.sandbox_id, $event, tr('sandbox_residual'), tr('sandbox_residual_tip'), 'is-warning')">
                        <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-warn"/></svg>
                      </button>
                    </span>
                  </td>
                  <td class="gw-small">{{ s.created_at || '—' }}</td>
                  <td class="gw-small">{{ s.last_refresh_at || '—' }}</td>
                  <td>
                    <span v-if="isTerminalSandbox(s)" class="gw-pill gw-fresh-terminal" :title="tr('sandbox_terminal_hint')">{{ tr('sandbox_terminal') }}</span>
                    <template v-else>
                      <span :class="['gw-pill', 'gw-fresh-' + (s.freshness || 'unknown')]" :title="s.observed_at || ''">{{ s.freshness || 'unknown' }}</span>
                      <div class="gw-small">{{ s.observed_at || '' }}</div>
                    </template>
                  </td>
                  <td>
                    <span class="gw-task-cell">
                      <span v-if="sandboxTaskDisplay(s).tag" class="gw-task-tag">{{ sandboxTaskDisplay(s).tag }}</span>
                      <code class="gw-task-id" :title="s.task_id || s.origin_job_id || ''">{{ sandboxTaskDisplay(s).label }}</code>
                    </span>
                    <button v-if="showSandboxError(s) && s.last_error" type="button"
                            class="gw-risk-btn is-danger gw-risk-btn-sm gw-sandbox-error-btn"
                            :title="tr('sandbox_error_tip')"
                            :aria-label="tr('sandbox_error_tip')"
                            :aria-expanded="riskPop.open && riskPop.key === 'sandbox-error-' + s.sandbox_id"
                            aria-controls="gw-risk-pop"
                            @click.stop="toggleRiskPop('sandbox-error-' + s.sandbox_id, $event, tr('sandbox_error_title'), s.last_error, 'is-danger')">
                      <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-warn"/></svg>
                    </button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-if="!sandboxRows.length && !sandboxLoading && !sandboxQuerying" class="gw-empty gw-sandbox-empty">
            <b>{{ (sandboxStateFilter || sandboxAppliedQ) ? tr('no_sandbox_match') : tr('no_sandboxes') }}</b>
            <p>{{ (sandboxStateFilter || sandboxAppliedQ) ? tr('sandbox_empty_filter_hint') : tr('sandbox_empty_hint') }}</p>
          </div>
        </div>
        <div v-if="sandboxTotal > sandboxPageSize" class="gw-pager">
          <span class="gw-pager-info">{{ tr('total', { n: sandboxTotal }) }}</span>
          <div class="gw-pager-btns">
            <button class="gw-pager-btn" :aria-label="tr('prev_page')" :disabled="sandboxPage <= 1" @click="prevSandboxPage">‹</button>
            <span class="gw-pager-label">{{ sandboxPage }} / {{ sandboxPages }}</span>
            <button class="gw-pager-btn" :aria-label="tr('next_page')" :disabled="sandboxPage >= sandboxPages" @click="nextSandboxPage">›</button>
          </div>
        </div>
      </section>
</template>

<script setup>
defineProps([
  'applySandboxSearch',
  'backFromSandboxes',
  'clearSandboxSearch',
  'humanizeErrorText',
  'isSandboxResidual',
  'isTerminalSandbox',
  'loadSandboxes',
  'nextSandboxPage',
  'observeSandboxes',
  'prevSandboxPage',
  'providerActionReady',
  'providerActionTip',
  'riskPop',
  'sandboxAppliedQ',
  'sandboxError',
  'sandboxGrandTotal',
  'sandboxLoading',
  'sandboxPage',
  'sandboxPageSize',
  'sandboxPages',
  'sandboxProvider',
  'sandboxQuerying',
  'sandboxRows',
  'sandboxStateClass',
  'sandboxStateFilter',
  'sandboxStateLabel',
  'sandboxStats',
  'sandboxStatusTitle',
  'sandboxTaskDisplay',
  'sandboxTotal',
  'setSandboxState',
  'shortId',
  'showSandboxError',
  'toggleRiskPop',
])
const sandboxSearch = defineModel('sandboxSearch')
// 文案仍走 admin.global_workers 命名空间：组件内自取短键 tr()，
// 语言切换由 useI18n 统一驱动，不复制页面语言状态。
import { useI18n } from '../../../composables/useI18n.js'
const { t } = useI18n('admin.global_workers')
const tr = (key, params) => t(key, params)
</script>

<style scoped>
.gw-err{display:flex;align-items:center;gap:10px;flex-wrap:wrap;background:var(--gw-bad-bg);border:1px solid var(--gw-bad-line);color:var(--gw-bad-fg);padding:8px 10px;border-radius:8px;font-size:13px}
.gw-err-text{flex:1 1 220px;min-width:0;overflow-wrap:anywhere}
.gw-err-retry{flex:0 0 auto;margin-left:auto}
.gw-sandbox-toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:0 0 12px}
.gw-sandbox-search{flex:1 1 340px;max-width:420px;height:34px;background:var(--bg);border:1px solid var(--b);border-radius:8px;padding:0 10px}
.gw-sandbox-search-tip{font-size:11px;color:var(--gw-muted-2);max-width:240px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gw-task-id{font-size:10.5px}
.gw-sandbox-stats{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 14px}
.gw-sandbox-stat{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--gw-line-3);background:var(--gw-surface);color:var(--gw-muted-2);border-radius:8px;padding:5px 10px;font-size:11.5px;cursor:pointer;font-family:inherit}
.gw-sandbox-stat b{font-size:13px;color:var(--gw-strong)}
.gw-sandbox-table{table-layout:fixed;min-width:820px}
.gw-sandbox-table th,.gw-sandbox-table td{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gw-sandbox-id{font-size:10.5px;word-break:break-all}
.gw-sandbox-residual{display:inline-flex;align-items:center;gap:4px;margin-left:6px;font-size:10.5px;vertical-align:middle}
.gw-task-cell{display:inline-flex;align-items:center;gap:4px;max-width:100%;min-width:0}
.gw-task-tag{flex:0 0 auto;border:1px solid var(--gw-line-7);background:var(--gw-line-5);color:var(--gw-ink-4);border-radius:4px;padding:0 4px;font-size:10px;line-height:15px}
.gw-task-id{display:inline-block;max-width:150px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:10.5px;vertical-align:middle;margin:0}
.gw-sandbox-error-btn{margin-left:4px;vertical-align:middle}
</style>
