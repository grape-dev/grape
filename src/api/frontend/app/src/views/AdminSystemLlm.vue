<template>
  <div class="sysllm">
    <div v-if="toast.text" id="sysllmToast" :class="['sysllm-toast', toast.type]" role="alert" aria-live="assertive">
      <span class="sysllm-toast-msg">{{ toast.text }}</span>
      <button class="sysllm-toast-x" :aria-label="tr('close')" @click="hideToast">×</button>
    </div>
    <!-- 统一确认弹层：替代 window.confirm（仓库统一 AGModal + AGButton）。
         删除凭据是危险动作，确认按钮走 danger；遮罩点击不关闭。 -->
    <AGModal
      :open="confirmDlg.open"
      :title="confirmDlg.title"
      :close-on-mask="false"
      @close="answerConfirm(false)"
    >
      <p class="sysllm-confirm-msg">{{ confirmDlg.message }}</p>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="answerConfirm(false)">{{ tr('cancel') }}</AGButton>
        <AGButton size="sm" variant="danger" @click="answerConfirm(true)">{{ tr('confirm_ok') }}</AGButton>
      </template>
    </AGModal>
    <div class="sysllm-head">
      <div>
        <h2>{{ tr('title') }}</h2>
        <p>{{ tr('subtitle') }}</p>
      </div>

    </div>

    <div class="sysllm-toolbar">
      <input v-model.trim="searchInput" class="ipt" :placeholder="tr('search_placeholder')"
             @keyup.enter="applySearch" />
      <button class="btn btn-o btn-sm" :disabled="querying" :aria-busy="querying" @click="applySearch">
        <span v-if="querying" class="sysllm-spin"></span>{{ querying ? tr('querying') : tr('query') }}
      </button>
      <button v-if="searchInput || appliedSearch" class="btn btn-o btn-sm" @click="clearSearch">{{ tr('clear') }}</button>
      <span class="sysllm-spacer"></span>
      <button class="btn btn-o btn-sm" @click="openAdd">{{ tr('add') }}</button>
    </div>

    <div v-if="loading" class="sysllm-panel">
      <p class="sysllm-empty">{{ tr('loading') }}</p>
    </div>
    <div v-else class="sysllm-panel">
      <div v-if="querying" class="sysllm-query-mask" role="status" aria-live="polite">
        <span class="sysllm-spin"></span>{{ tr('querying') }}
      </div>
      <p v-if="!rows.length" class="sysllm-empty">{{ tr('empty') }}</p>
      <p v-else-if="!filteredRows.length" class="sysllm-empty">
        {{ tr('empty_filter') }}
        <button class="sysllm-clear-link" @click="clearSearch">{{ tr('clear_filter') }}</button>
      </p>
      <template v-else>
      <div class="sysllm-table-wrap">
        <table class="tbl sysllm-table">
          <thead>
            <tr>
              <th style="width:10%">{{ tr('col_engine') }}</th>
              <th style="width:12%">{{ tr('col_provider') }}</th>
              <th style="width:15%">{{ tr('col_model') }}</th>
              <th style="width:17%">{{ tr('col_base_url') }}</th>
              <th style="width:8%">{{ tr('col_key') }}</th>
              <th style="width:7%">{{ tr('col_status') }}</th>
              <th style="width:11%">{{ tr('col_updated') }}</th>
              <th style="width:20%">{{ tr('col_actions') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in pagedRows" :key="r.id">
              <td><span class="sysllm-badge" :class="{ on: (r.engine_type || 'common') !== 'common' }">{{ r.engine_type || 'common' }}</span></td>
              <td><b class="sysllm-provider">{{ r.provider || 'custom' }}</b></td>
              <td class="sysllm-mono">{{ r.model || '—' }}</td>
              <td class="sysllm-url" :title="r.base_url || ''">{{ r.base_url || '—' }}</td>
              <td><span :class="['sysllm-key', r.has_key ? 'ok' : 'bad']">{{ r.has_key ? tr('key_saved') : tr('key_missing') }}</span></td>
              <td><span :class="['gw-run', r.enabled ? 'on' : 'off']">{{ r.enabled ? tr('enabled') : tr('disabled') }}</span></td>
              <td class="sysllm-sub">{{ r.updated_at || '—' }}</td>
              <td><div class="sysllm-actions">
                <button class="btn btn-o btn-sm" :disabled="!!rowBusy" @click="check(r)">{{ rowBusy === r.id + ':check' ? tr('checking') : tr('check') }}</button>
                <button class="btn btn-o btn-sm" :disabled="!!rowBusy" @click="toggle(r)">{{ rowBusy === r.id + ':toggle' ? tr('processing') : (r.enabled ? tr('disabled') : tr('enabled')) }}</button>
                <button class="btn btn-o btn-sm" :disabled="!!rowBusy" @click="openEdit(r)">{{ tr('action_edit') }}</button>
                <button class="btn btn-o btn-sm sysllm-danger" :disabled="!!rowBusy" @click="remove(r)">{{ rowBusy === r.id + ':remove' ? tr('busy_delete') : tr('action_delete') }}</button>
              </div></td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="filteredRows.length" class="sysllm-pager">
        <span class="sysllm-pager-info">{{ tr('total', { n: filteredRows.length }) }}</span>
        <div class="sysllm-pager-btns">
          <button class="sysllm-pager-btn" :aria-label="tr('prev_page')" :disabled="page <= 1" @click="page--">‹</button>
          <span class="sysllm-pager-label">{{ page }} / {{ pageCount }}</span>
          <button class="sysllm-pager-btn" :aria-label="tr('next_page')" :disabled="page >= pageCount" @click="page++">›</button>
        </div>
      </div>
      </template>
    </div>


    <Teleport to="body">
      <div v-if="dlg.open" class="sysllm-mask" @click.self="dlg.open = false">
        <div class="sysllm-modal">
          <div class="sysllm-modal-head">
            <div>
              <h3>{{ dlg.id ? tr('edit_title') : tr('create_title') }}</h3>
              <p>{{ tr('modal_desc') }}</p>
            </div>
            <button class="sysllm-modal-x" :aria-label="tr('close')" @click="dlg.open = false">×</button>
          </div>
          <div class="sysllm-modal-body">
            <div class="sysllm-form-grid">
              <label class="sysllm-field">
                <span>{{ tr('col_engine') }} <em>*</em><span class="sysllm-tip" :title="tr('engine_hint')" tabindex="0">?</span></span>
                <select v-model="dlg.engineType" class="ipt" :disabled="!!dlg.id">
                  <option v-for="et in engineTypes" :key="et.value" :value="et.value">{{ et.labelKey ? tr(et.labelKey) : et.label }}</option>
                </select>
              </label>
              <label class="sysllm-field">
                <span>{{ tr('provider_label') }} <em>*</em><span class="sysllm-tip" :title="presets[dlg.provider] ? tr(presets[dlg.provider].descKey) : tr('provider_hint')" tabindex="0">?</span></span>
                <select v-model="dlg.provider" class="ipt" @change="onProviderChange">
                  <option v-for="k in presetKeys" :key="k" :value="k">{{ k }}</option>
                </select>
              </label>
            </div>
            <label class="sysllm-field">
              <span>{{ dlg.id ? tr('api_key_keep') : tr('api_key_label') }}<em v-if="!dlg.id">*</em><span class="sysllm-tip" :title="tr('api_key_hint')" tabindex="0">?</span></span>
              <div class="sysllm-key-wrap">
                <input v-model.trim="dlg.apiKey" class="ipt" :type="showKey ? 'text' : 'password'"
                       autocomplete="new-password" :placeholder="dlg.id ? tr('api_key_keep_ph') : 'sk-...'" />
                <button class="sysllm-key-toggle" type="button" @click="showKey = !showKey">{{ showKey ? tr('hide') : tr('show') }}</button>
              </div>
            </label>
            <div class="sysllm-form-grid">
              <label class="sysllm-field">
                <span>{{ tr('base_url_label') }} <em>*</em><span class="sysllm-tip" :title="tr('base_url_hint')" tabindex="0">?</span></span>
                <input v-model.trim="dlg.baseUrl" class="ipt" placeholder="https://api.openai.com/v1" />
              </label>
              <label class="sysllm-field">
                <span>{{ tr('model_label') }} <em>*</em><span class="sysllm-tip" :title="tr('model_hint')" tabindex="0">?</span></span>
                <input v-model.trim="dlg.model" class="ipt" placeholder="deepseek-chat" />
              </label>
            </div>
          </div>
          <div class="sysllm-modal-actions">
            <button class="btn btn-o" @click="dlg.open = false">{{ tr('cancel') }}</button>
            <button class="btn" :disabled="busy || !dlg.baseUrl || !dlg.model || (!dlg.id && !dlg.apiKey)" @click="save">
              {{ busy ? tr('saving') : (dlg.id ? tr('save') : tr('create_btn')) }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import AGModal from '../components/ui/AGModal.vue'
import AGButton from '../components/ui/AGButton.vue'
// 组件内不再持有 UI_TEXT 中文兜底表：文案统一走 shell 语言包 admin.system_llm.*
// （locales/{zh,en}/admin.json 已同步补键），语言切换由 grape:langchange 驱动重渲染。
import { useI18n } from '../composables/useI18n.js'
const { t } = useI18n('admin.system_llm')
// 模板沿用 tr() 名称：只是 useI18n 的薄别名，键缺失时回退到 key 本身。
const tr = (key, params) => t(key, params)
const props = defineProps({ api: { type: Function, required: true } })
const rows = ref([])
const searchInput = ref('')
const appliedSearch = ref('')
const page = ref(1)
const pageSize = ref(20)
const loading = ref(false)
const querying = ref(false)
const busy = ref(false)
const toast = reactive({ type: 'success', text: '' })
let toastTimer = null
function hideToast() { if (toastTimer) clearTimeout(toastTimer); toast.text = '' }
// 统一确认弹层（AGModal）：原生 confirm 的确认/取消包成 Promise，resolve 后调用方
// 再发请求；取消不产生 DELETE。文案走 tr()，危险动作按钮固定 danger。
const confirmDlg = reactive({ open: false, title: '', message: '', resolve: null })
function askConfirm(message) {
  if (confirmDlg.resolve) {
    const prev = confirmDlg.resolve
    confirmDlg.resolve = null
    prev(false)
  }
  Object.assign(confirmDlg, { open: true, title: tr('confirm_title'), message: String(message || ''), resolve: null })
  return new Promise((resolve) => { confirmDlg.resolve = resolve })
}
function answerConfirm(ok) {
  const resolve = confirmDlg.resolve
  confirmDlg.resolve = null
  confirmDlg.open = false
  if (resolve) resolve(!!ok)
}
function notify(type, text) {
  if (toastTimer) clearTimeout(toastTimer)
  toast.type = type
  toast.text = text
  toastTimer = setTimeout(() => { toast.text = '' }, 5000)
}
function friendlyError(e) {
  const s = String((e && e.message) || e || '').trim()
  if (!s) return tr('err_generic')
  const low = s.toLowerCase()
  // 401（会话过期）与 403（权限不足）分开：此前 403 会落成平台原始文案/通用失败。
  if (s.includes('401') || low.includes('unauthorized') || low.includes('session expired')) {
    return tr('err_login')
  }
  if (s.includes('403') || low.includes('forbidden')) return tr('err_forbidden')
  if (/^[45]\d{2}\b/.test(s) || s.includes('error_code')) return tr('err_generic')
  return s.length > 220 ? s.slice(0, 220) + '…' : s
}
const showKey = ref(false)
const engineTypes = [
  { value: 'common', labelKey: 'engine_common' },
  { value: 'hermes', label: 'hermes' },
  { value: 'opencode', label: 'opencode' },
  { value: 'codearts', label: 'codearts' },
]
const presetKeys = ['custom', 'deepseek', 'openai', 'zhipu', 'moonshot', 'qwen', 'azure']
const presets = {
  custom: { url: '', model: '', descKey: 'preset_custom' },
  openai: { url: 'https://api.openai.com/v1', model: 'gpt-4o', descKey: 'preset_openai' },
  deepseek: { url: 'https://api.deepseek.com/v1', model: 'deepseek-chat', descKey: 'preset_deepseek' },
  zhipu: { url: 'https://open.bigmodel.cn/api/paas/v4', model: 'glm-4', descKey: 'preset_zhipu' },
  moonshot: { url: 'https://api.moonshot.cn/v1', model: 'moonshot-v1-8k', descKey: 'preset_moonshot' },
  qwen: { url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen-plus', descKey: 'preset_qwen' },
  azure: { url: '', model: '', descKey: 'preset_azure' },
}
const dlg = reactive({ open: false, id: '', engineType: 'common', provider: 'custom', apiKey: '', baseUrl: '', model: '' })
const rowBusy = ref('')
const isEdit = computed(() => !!dlg.id)

const filteredRows = computed(() => {
  const q = appliedSearch.value.toLowerCase()
  if (!q) return rows.value
  return rows.value.filter(r => [r.engine_type, r.provider, r.model, r.base_url].join(' ').toLowerCase().includes(q))
})
const pageCount = computed(() => Math.max(1, Math.ceil(filteredRows.value.length / pageSize.value)))
const pagedRows = computed(() => filteredRows.value.slice((page.value - 1) * pageSize.value, page.value * pageSize.value))
async function applySearch() {
  if (querying.value) return
  querying.value = true
  // Local filtering still needs visible feedback, otherwise the button looks inert.
  await new Promise((resolve) => setTimeout(resolve, 180))
  appliedSearch.value = searchInput.value.trim()
  page.value = 1
  querying.value = false
}
function clearSearch() { searchInput.value = ''; appliedSearch.value = ''; page.value = 1 }
async function load() {
  loading.value = true
  try { rows.value = (await props.api('/system-llm-credentials')).credentials || [] }
  catch (e) { notify('error', friendlyError(e)) } finally { loading.value = false; page.value = 1 }
}
function openAdd() {
  Object.assign(dlg, { open: true, id: '', engineType: 'common', provider: 'custom', apiKey: '', baseUrl: '', model: '' })
  showKey.value = false
}
function openEdit(r) {
  Object.assign(dlg, { open: true, id: r.id, engineType: r.engine_type || 'common', provider: r.provider || 'custom', apiKey: '', baseUrl: r.base_url || '', model: r.model || '' })
  showKey.value = false
}
function onProviderChange() {
  if (dlg.id) return
  const p = presets[dlg.provider]
  if (p) { dlg.baseUrl = p.url; dlg.model = p.model }
}
async function save() {
  busy.value = true
  try {
    await props.api('/system-llm-credentials', { method: 'POST', body: {
      engine_type: dlg.engineType, provider: dlg.provider, api_key: dlg.apiKey,
      base_url: dlg.baseUrl, model: dlg.model, enabled: true,
    } })
    dlg.open = false
    await load()
    notify('success', tr('saved'))
  } catch (e) { notify('error', friendlyError(e)) } finally { busy.value = false }
}
async function toggle(r) {
  if (rowBusy.value) return
  rowBusy.value = r.id + ':toggle'
  try { await props.api(`/system-llm-credentials/${r.id}/toggle`, { method: 'PUT', body: { enabled: !r.enabled } }); await load(); notify('success', r.enabled ? tr('disable_done') : tr('enabled_toast')) }
  catch (e) { notify('error', friendlyError(e)) }
  finally { rowBusy.value = '' }
}
async function remove(r) {
  if (rowBusy.value) return
  if (!(await askConfirm(tr('confirm_delete', { engine: r.engine_type, provider: r.provider })))) return
  rowBusy.value = r.id + ':remove'
  try { await props.api(`/system-llm-credentials/${r.id}`, { method: 'DELETE' }); await load(); notify('success', tr('deleted')) }
  catch (e) { notify('error', friendlyError(e)) }
  finally { rowBusy.value = '' }
}
async function check(r) {
  if (rowBusy.value) return
  rowBusy.value = r.id + ':check'
  try {
    const h = await props.api(`/system-llm-credentials/${r.id}/health-check`, { method: 'POST', body: {} })
    if (h.ok) notify('success', tr('check_ok'))
    else notify('error', h.message || tr('check_failed'))
  } catch (e) { notify('error', friendlyError(e)) }
  finally { rowBusy.value = '' }
}
onMounted(() => { load() })
</script>

<style scoped>
/* D2（架构守护）：本页状态底色/文字一律走主题令牌，不落裸色值。
   admin.html 只加载 assets/css/tokens.css，现有 --g/--r 是「亮色圆点/描边」语义，
   缺「软底 + 深字」组合；故在此文件内补三组页面私有令牌（--llm- 前缀），浅色值
   等于原字面色（本仓既有的 slate / emerald / rose 调色板），未新造颜色体系。
   暗色档只把底色换成同色低透明叠层、文字按 AA 提亮（各配对 ≥4.5:1，对比度不降）。 */
:global(:root) {
  --llm-ok-bg: #ecfdf5;
  --llm-ok-line: #a7f3d0;
  --llm-ok-fg: #047857;
  --llm-bad-bg: #fef2f2;
  --llm-bad-line: #fecaca;
  --llm-bad-fg: #991b1b;
  --llm-on-bg: #e3f0ff;
  --llm-on-fg: #0071e3;
  --llm-toast-shadow: 0 12px 30px rgba(15,23,42,.22);
  --llm-modal-shadow: 0 18px 52px rgba(15,23,42,.24);
}
:global(:root[data-theme-mode='dark']) {
  --llm-ok-bg: rgba(48,209,88,.13);
  --llm-ok-line: rgba(48,209,88,.4);
  --llm-ok-fg: #5ee08a;
  --llm-bad-bg: rgba(255,69,58,.12);
  --llm-bad-line: rgba(255,69,58,.36);
  --llm-bad-fg: #ff8a80;
  --llm-on-bg: color-mix(in srgb, var(--a) 18%, var(--c));
  --llm-on-fg: #4da3ff;
  --llm-toast-shadow: 0 12px 30px rgba(0,0,0,.45);
  --llm-modal-shadow: 0 18px 52px rgba(0,0,0,.5);
}
/* 'auto' 只在系统偏好深色时跟随，键位与 tokens.css 同源。 */
@media (prefers-color-scheme: dark) {
  :global(:root[data-theme-mode='auto']) {
    --llm-ok-bg: rgba(48,209,88,.13);
    --llm-ok-line: rgba(48,209,88,.4);
    --llm-ok-fg: #5ee08a;
    --llm-bad-bg: rgba(255,69,58,.12);
    --llm-bad-line: rgba(255,69,58,.36);
    --llm-bad-fg: #ff8a80;
    --llm-on-bg: color-mix(in srgb, var(--a) 18%, var(--c));
    --llm-on-fg: #4da3ff;
    --llm-toast-shadow: 0 12px 30px rgba(0,0,0,.45);
    --llm-modal-shadow: 0 18px 52px rgba(0,0,0,.5);
  }
}
.sysllm{max-width:none;width:100%}
.sysllm-head{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;margin:4px 0 12px}
.sysllm-head h2{font-size:17px;margin:0 0 4px;color:var(--t)}
.sysllm-head p{margin:0;font-size:12px;color:var(--t3);line-height:1.6}
.sysllm-toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:0 0 12px}
.sysllm-toolbar .ipt{height:34px;box-sizing:border-box;flex:0 1 320px;width:320px;min-width:220px}
.sysllm-toolbar .btn{height:34px;display:inline-flex;align-items:center;justify-content:center}
.sysllm-spacer{flex:1}
.sysllm-pager{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 14px;border-top:1px solid var(--b,#e2e8f0);background:var(--bg,#f8fafc);font-size:11px;color:var(--t3)}
.sysllm-pager-btns{display:flex;align-items:center;gap:8px}
.sysllm-pager-btn{width:24px;height:24px;border:1px solid var(--b,#e2e8f0);border-radius:6px;background:var(--c,#fff);color:var(--t2);cursor:pointer;line-height:1}
.sysllm-pager-btn:disabled{opacity:.4;cursor:not-allowed}
.sysllm-pager-label{min-width:44px;text-align:center;color:var(--t3)}
.sysllm-clear-link{border:0;background:none;color:var(--a);cursor:pointer;font-size:11px;padding:0 2px}
.sysllm-clear-link:hover{text-decoration:underline}
.sysllm-hint,.sysllm-empty{font-size:12px;color:var(--t3);padding:24px 0}
.sysllm-err{color:var(--r);font-size:12px}
.sysllm-panel{position:relative;background:var(--c,#fff);border:1px solid var(--b,#e2e8f0);border-radius:12px;overflow:hidden}
.sysllm-query-mask{position:absolute;inset:0;z-index:3;display:flex;align-items:center;justify-content:center;gap:8px;background:color-mix(in srgb,var(--c) 72%,transparent);backdrop-filter:blur(1px);color:var(--t2);font-size:12px}
.sysllm-spin{width:14px;height:14px;border:2px solid var(--b-strong);border-top-color:var(--a);border-radius:50%;animation:sysllmSpin .7s linear infinite;display:inline-block;flex:0 0 auto}
@keyframes sysllmSpin{to{transform:rotate(360deg)}}
.sysllm-table-wrap{width:100%;overflow:auto}
.sysllm-table{width:100%;min-width:980px;border-collapse:collapse;table-layout:fixed;font-size:12px}
.sysllm-table th{padding:10px 12px;text-align:left;font-size:11px;font-weight:600;color:var(--t3);background:var(--bg,#f8fafc);border-bottom:1px solid var(--b,#e2e8f0);white-space:nowrap}
.sysllm-table td{padding:10px 12px;border-bottom:1px solid var(--b,#e2e8f0);vertical-align:middle;color:var(--t2)}
.sysllm-table tr:last-child td{border-bottom:0}
.sysllm-table tr:hover td{background:var(--bg,#f8fafc)}
.sysllm-provider{font-size:12px;color:var(--t);font-weight:600}
.sysllm-mono{font-family:monospace;font-size:11px;color:var(--t2)}
.sysllm-url{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:11px;color:var(--t3)}
.sysllm-table td{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sysllm-key{font-size:10px;padding:1px 6px;border-radius:999px}
.sysllm-key.ok{color:var(--llm-ok-fg);background:var(--llm-ok-bg)}
.sysllm-key.bad{color:var(--llm-bad-fg);background:var(--llm-bad-bg)}
.sysllm-badge{display:inline-block;font-size:10px;font-weight:500;padding:1px 7px;border-radius:10px;color:var(--t3);background:var(--chip-bg);white-space:nowrap}
.sysllm-badge.on{color:var(--llm-on-fg);background:var(--llm-on-bg)}
.sysllm-sub{font-size:11px;color:var(--t3);overflow-wrap:anywhere}
.sysllm-actions{display:flex;gap:6px;flex-wrap:nowrap;justify-content:flex-end}
.sysllm-actions .btn{height:28px;padding:0 10px;font-size:11.5px;white-space:nowrap;min-width:44px}
.sysllm-danger{color:var(--r)}
.sysllm-toast{position:fixed;right:20px;bottom:20px;z-index:10001;min-width:220px;max-width:420px;padding:11px 38px 11px 13px;border-radius:10px;font-size:12.5px;line-height:1.5;box-shadow:var(--llm-toast-shadow);animation:sysllmToastIn .18s ease-out}
.sysllm-toast.success{background:var(--llm-ok-bg);border:1px solid var(--llm-ok-line);color:var(--llm-ok-fg)}
.sysllm-toast.error{background:var(--llm-bad-bg);border:1px solid var(--llm-bad-line);color:var(--llm-bad-fg)}
.sysllm-toast-msg{overflow-wrap:anywhere}
/* 统一确认弹层正文（AGModal slot 内容仍带本组件 scopeId，可用主题令牌） */
.sysllm-confirm-msg{margin:0;font-size:13px;line-height:1.7;color:var(--t2);overflow-wrap:anywhere}
.sysllm-toast-x{position:absolute;right:8px;top:6px;width:24px;height:24px;border:0;background:transparent;color:inherit;font-size:18px;line-height:1;cursor:pointer;opacity:.65}
.sysllm-toast-x:hover{opacity:1}
@keyframes sysllmToastIn{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.sysllm-mask{position:fixed;inset:0;background:var(--scrim);display:flex;align-items:center;justify-content:center;z-index:9999;padding:16px}
.sysllm-modal{width:min(560px,94vw);max-height:calc(100vh - 32px);overflow:auto;background:var(--c,#fff);border-radius:16px;box-shadow:var(--llm-modal-shadow);display:flex;flex-direction:column}
.sysllm-modal-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;padding:18px 20px 12px;border-bottom:1px solid var(--b,#e2e8f0)}
.sysllm-modal-head h3{font-size:16px;margin:0 0 3px;color:var(--t)}
.sysllm-modal-head p{margin:0;font-size:11.5px;color:var(--t3);line-height:1.55}
.sysllm-modal-x{width:28px;height:28px;flex:0 0 auto;border:0;background:transparent;color:var(--t3);font-size:22px;line-height:1;cursor:pointer}
.sysllm-modal-body{padding:14px 20px 4px}
.sysllm-form-grid{display:grid;grid-template-columns:1fr 1fr;gap:0 12px}
.sysllm-field{display:flex;flex-direction:column;gap:4px;margin-bottom:11px;font-size:11px;color:var(--t3);min-width:0}
.sysllm-field > span{display:flex;align-items:center;gap:4px;font-weight:600;color:var(--t2,#475569)}
.sysllm-tip{display:inline-flex;align-items:center;justify-content:center;width:15px;height:15px;border:1px solid var(--b-strong);border-radius:50%;color:var(--t3);font-size:9px;font-weight:600;line-height:1;cursor:help;flex:0 0 auto}
.sysllm-tip:hover{border-color:var(--b-strong);color:var(--t2)}
.sysllm-field em{color:var(--r,#dc2626);font-style:normal;margin-left:2px}
.sysllm-field .ipt{width:100%;box-sizing:border-box;height:36px;flex:0 0 auto}
.sysllm-field small{font-size:10px;color:var(--t3);line-height:1.45}
.sysllm-key-wrap{display:flex;align-items:stretch;gap:6px}
.sysllm-key-wrap .ipt{flex:1 1 auto;width:auto;min-width:0}
.sysllm-key-toggle{flex:0 0 auto;border:1px solid var(--b,#e2e8f0);background:var(--bg,#f8fafc);color:var(--t2,#475569);border-radius:8px;padding:0 10px;font-size:11px;cursor:pointer}
.sysllm-key-toggle:hover{border-color:var(--t3)}
.sysllm-modal-err{margin:2px 0 4px;padding:7px 9px;border-radius:7px;background:var(--llm-bad-bg);border:1px solid var(--llm-bad-line);color:var(--llm-bad-fg);font-size:11px}
.sysllm-modal-actions{display:flex;justify-content:flex-end;gap:8px;padding:12px 20px 16px;border-top:1px solid var(--b,#e2e8f0);background:var(--bg,#fbfcfd)}
@media(max-width:640px){.sysllm-form-grid{grid-template-columns:1fr}.sysllm-modal{width:94vw}}
</style>