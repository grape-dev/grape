<template>
      <section v-if="wview === 'create'" class="gw-card gw-form-page">
        <div class="gw-page-head">
          <button type="button" class="gw-back-icon" @click="goWorkerList" :aria-label="tr('back')" :title="tr('back')"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg></button>
          <div class="gw-page-title"><h3>{{ tr('worker_create') }}<span class="gw-help-icon" :title="tr('worker_create_hint')" tabindex="0">?</span></h3></div>
        </div>
        <div class="gw-form-body">
          <section class="gw-form-section">
            <div class="gw-field-row">
              <label class="gw-field">
                <span>{{ tr('worker_name') }} <em>*</em></span>
                <input v-model.trim="wform.name" class="ipt" :placeholder="'cube-global-02'" maxlength="191" />
              </label>
              <!-- 这个下拉只过滤「可选 Provider」，不是 Worker 的平台字段（平台取自 Provider）；绑定表单私有状态，避免和 Worker 列表的平台筛选互相串味。 -->
              <label class="gw-field">
                <span>{{ tr('platform_filter') }}</span>
                <select v-model="wform.platform" class="ipt" @change="onWorkerPlatformChange">
                  <option value="">{{ tr('all_platforms') }}</option>
                  <option v-for="p in platforms" :key="p.platform" :value="p.platform">{{ p.display_name || p.platform }}</option>
                </select>
              </label>
            </div>
            <label class="gw-field">
              <span>{{ tr('select_provider') }} <em>*</em></span>
              <select v-model="wform.provider_id" class="ipt">
                <option value="">{{ tr('select_placeholder') }}</option>
                <option v-for="p in createProviderOptions" :key="p.provider_id" :value="p.provider_id">{{ p.name || p.platform }}</option>
              </select>
            </label>
          </section>
        </div>
        <div class="gw-form-footer">
          <button class="btn btn-o" @click="goWorkerList">{{ tr('cancel') }}</button>
          <button class="btn" :disabled="busy || !wform.name || !wform.provider_id" @click="attachWorker">{{ tr('attach_worker') }}</button>
        </div>
      </section>

      <section v-else class="gw-card gw-form-page gw-worker-edit">
        <header class="gw-we-head">
          <button type="button" class="gw-back-icon" @click="goWorkerList" :aria-label="tr('back')" :title="tr('back')"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg></button>
          <div class="gw-we-heading">
            <div class="gw-we-title">
              <h3>{{ tr('worker_edit') }}</h3>
              <!-- 版本只留一个小 pill，不放「控制面基线」等无关信息 -->
              <span v-if="workerEditTarget" class="gw-we-ver" :title="workerVersionTitle(workerEditTarget)">
                <code>{{ workerVersionLabel(workerEditTarget) }}</code>
              </span>
            </div>
            <div class="gw-we-sub">
              <!-- 状态只留一行摘要（点 + 主状态）；维度解释在 tooltip 里 -->
              <span v-if="workerEditTarget" class="gw-we-status" :title="workerStatusTip(workerEditTarget)">
                <i :class="['gw-dot', 'is-' + workerStatusView(workerEditTarget).tone]" aria-hidden="true"></i>
                <span>{{ workerStatusView(workerEditTarget).text }}</span>
              </span>
            </div>
          </div>
        </header>
        <!-- 本页只做改名：能力 / 版本升级 / 校验明细都在列表与详情页，不在这里重复。 -->
        <div class="gw-form-body gw-we-body">
          <label class="gw-field gw-we-field">
            <span>{{ tr('worker_name') }} <em>*</em></span>
            <input v-model.trim="wEdit.name" class="ipt" maxlength="191" />
          </label>
          <div class="gw-we-readonly-row">
            <div class="gw-we-readonly">
              <span>{{ tr('select_provider') }}</span>
              <b :title="providerLabel(wEdit.provider_id)">{{ providerLabel(wEdit.provider_id) || '—' }}</b>
            </div>
            <div class="gw-we-readonly">
              <span>{{ tr('platform') }}</span>
              <b :title="wEdit.platform || ''">{{ wEdit.platform || '—' }}</b>
            </div>
          </div>
          <div v-if="workerEditTarget && workerEditTarget.device_name" class="gw-we-readonly">
            <span>{{ tr('worker_device_label') }}</span>
            <b :title="workerEditTarget.device_name">{{ workerEditTarget.device_name }}</b>
          </div>
        </div>
        <div class="gw-form-footer gw-we-footer">
          <button class="btn btn-o" @click="goWorkerList">{{ tr('cancel') }}</button>
          <button class="btn" :disabled="busy || !wEdit.name" @click="saveWorkerEdit">{{ tr('save') }}</button>
        </div>
      </section>
</template>

<script setup>
defineProps([
  'attachWorker',
  'busy',
  'createProviderOptions',
  'goWorkerList',
  'onWorkerPlatformChange',
  'platforms',
  'providerLabel',
  'saveWorkerEdit',
  'wEdit',
  'wform',
  'workerEditTarget',
  'workerStatusTip',
  'workerStatusView',
  'workerVersionLabel',
  'workerVersionTitle',
  'wview',
])
// 文案仍走 admin.global_workers 命名空间：组件内自取短键 tr()，
// 语言切换由 useI18n 统一驱动，不复制页面语言状态。
import { useI18n } from '../../../composables/useI18n.js'
const { t } = useI18n('admin.global_workers')
const tr = (key, params) => t(key, params)
</script>

<style scoped>
.gw-worker-edit{border-color:var(--gw-line-5)}
/* 编辑页 = 改名表单：一个卡片、字段间距 16px、标签在上输入在下 */
.gw-we-head{display:flex;align-items:flex-start;gap:14px;padding:20px 24px 16px;border-bottom:1px solid var(--gw-line-5);background:var(--gw-surface)}
.gw-we-heading{display:flex;flex-direction:column;gap:6px;flex:1 1 auto;min-width:0}
.gw-we-title{display:flex;align-items:center;gap:10px;flex-wrap:wrap;min-width:0}
.gw-we-title h3{margin:0;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:18px;font-weight:600;letter-spacing:-.015em;color:var(--gw-strong)}
/* 版本 pill：只有「构建 8e17738」，不放基线/状态 */
.gw-we-ver{display:inline-flex;align-items:center;height:20px;padding:0 8px;border:1px solid var(--gw-line-3);border-radius:999px;background:var(--gw-soft-2);white-space:nowrap}
.gw-we-ver code{max-width:140px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;border:0;background:transparent;padding:0;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:10.5px;color:var(--gw-ink-3)}
.gw-we-sub{display:flex;align-items:center;gap:10px;flex-wrap:wrap;min-width:0;color:var(--gw-muted-2);font-size:11.5px}
.gw-we-body{display:flex;flex-direction:column;gap:16px;padding:20px 24px 8px}
.gw-we-field{margin-bottom:0}
.gw-we-readonly-row{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}
.gw-we-readonly{display:flex;flex-direction:column;gap:4px;min-width:0}
.gw-we-readonly span{font-size:11px;color:var(--gw-muted-2)}
.gw-we-readonly b{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:12.5px;font-weight:600;color:var(--gw-ink-2)}
.gw-we-footer{justify-content:flex-end;align-items:center;gap:12px}
</style>
