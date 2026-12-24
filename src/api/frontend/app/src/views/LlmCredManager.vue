<template>
  <div class="cd llmc">
    <div class="cd-h llmc-head">
      <h2>{{ t('title') }}</h2>
      <button class="bt bt-p" @click="openAdd">{{ t('add_btn') }}</button>
    </div>
    <p class="llmc-desc">{{ t('desc') }}</p>
    <!-- 告警：凭据以 env 方式整段注入沙箱引擎，非会话级隔离（会话级凭据待支持） -->
    <p class="llmc-warn">⚠ {{ t('env_inject_hint') }}</p>
    <TinyLoadingTip v-if="loading" />
    <div v-else-if="error" class="llmc-error">{{ error }}</div>
    <div v-else-if="!creds.length" class="llmc-empty">{{ t('empty') }}</div>
    <div v-else class="llmc-list">
      <div v-for="c in creds" :key="c.id" class="llmc-row">
        <div class="llmc-main">
          <div class="llmc-name">
            {{ c.provider || 'custom' }}
            <span
              class="llmc-tag"
              :class="(c.engine_type || 'common') === 'common' ? 'llmc-tag--common' : 'llmc-tag--engine'"
              >{{ (c.engine_type || 'common') === 'common' ? (isZh ? '通用' : 'Common') : c.engine_type }}</span
            >
            <span v-if="!c.enabled" class="llmc-off">({{ isZh ? '已禁用' : 'disabled' }})</span>
          </div>
          <div class="llmc-meta">{{ c.base_url || '—' }} · {{ c.model || '—' }}</div>
          <div class="llmc-time">{{ t('updated_at') }}: {{ c.updated_at || '—' }}</div>
        </div>
        <div class="llmc-acts">
          <button v-if="c.enabled" class="bt bt-o bt-s" @click="toggle(c.id, false)">{{ t('action.disable') }}</button>
          <button v-else class="bt bt-o bt-s llmc-btn-enable" @click="toggle(c.id, true)">{{ t('action.enable') }}</button>
          <button class="bt bt-o bt-s" @click="openEdit(c)">{{ t('action.edit') }}</button>
          <button class="bt bt-r bt-s" @click="remove(c.id)">{{ t('action.delete') }}</button>
        </div>
      </div>
    </div>

    <!-- 添加/编辑弹窗：Teleport 到 body——.cd 卡片带 backdrop-filter 会把 position:fixed
         困成相对卡片定位（containing block 陷阱），弹窗会溢出视口且不居中 -->
    <Teleport to="body">
      <div v-if="dlg.open" class="llmc-ov" @click.self="dlg.open = false">
        <div class="llmc-dlg">
          <div class="llmc-dlg-head">
            <h3>{{ dlg.id ? t('dialog.edit_title') : t('dialog.add_title') }}</h3>
          </div>
          <div class="llmc-dlg-body">
            <div class="llmc-fld-w">
              <label class="llmc-lbl">{{ t('dialog.engine_type') }}</label>
              <select v-model="dlg.engineType" class="llmc-fld">
                <option v-for="et in engineTypes" :key="et.value" :value="et.value">{{ et.label || et.value }}</option>
              </select>
              <p class="llmc-hint">{{ t('dialog.engine_type_desc') }}</p>
            </div>
            <div class="llmc-fld-w">
              <label class="llmc-lbl">{{ t('dialog.provider') }}</label>
              <select v-model="dlg.provider" class="llmc-fld">
                <option v-for="k in presetKeys" :key="k" :value="k">{{ k }}</option>
              </select>
              <p class="llmc-hint">{{ presets[dlg.provider] ? presets[dlg.provider].desc : '' }}</p>
            </div>
            <div class="llmc-fld-w">
              <label class="llmc-lbl"
                >{{ t('dialog.api_key') }}{{ dlg.id ? ' (' + t('dialog.api_key_keep_empty') + ')' : '' }}</label
              >
              <input
                v-model="dlg.apiKey"
                type="password"
                :placeholder="dlg.id ? t('dialog.api_key_keep_empty') : 'sk-...'"
                autocomplete="new-password"
                class="llmc-fld"
              />
            </div>
            <div class="llmc-fld-w">
              <label class="llmc-lbl">{{ t('dialog.base_url') }}</label>
              <input
                v-model="dlg.baseUrl"
                type="text"
                placeholder="https://api.openai.com/v1"
                class="llmc-fld"
              />
            </div>
            <div class="llmc-fld-w">
              <label class="llmc-lbl">{{ t('dialog.model') }}</label>
              <input
                v-model="dlg.model"
                type="text"
                :placeholder="isZh ? '单个模型名，如 gpt-4o / glm-4' : 'single model name, e.g. gpt-4o'"
                :title="isZh ? '仅支持单个模型名——引擎按此调用 LLM，多个候选请分别保存凭据' : 'Single model name only; save separate credentials for alternates'"
                class="llmc-fld"
              />
            </div>
          </div>
          <div class="llmc-dlg-foot">
            <button class="bt bt-o" @click="dlg.open = false">{{ t('dialog.cancel') }}</button>
            <button class="bt bt-p" @click="save">{{ t('dialog.save') }}</button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
/* 列表面板按工作台视觉规范：12px 说明文字、中性标签、细分隔线；弹窗按 520px 模态规范。 */
.llmc-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}
.llmc-desc {
  margin: 0 0 10px;
  color: var(--wb-muted, var(--t2));
  font-size: 12px;
  line-height: 1.55;
}
.llmc-warn {
  margin: 0 0 12px;
  padding: 8px 10px;
  border: 1px solid color-mix(in srgb, #ff9f0a 30%, var(--wb-line, var(--b)));
  border-radius: 8px;
  background: color-mix(in srgb, #ff9f0a 8%, var(--c));
  color: var(--wb-ink, var(--t));
  font-size: 12px;
  line-height: 1.5;
}
.llmc-loading {
  padding: 24px 16px;
  color: var(--wb-muted, var(--t2));
  font-size: 12px;
  text-align: center;
}
.llmc-error {
  color: var(--wb-btn-danger, var(--r));
  font-size: 12px;
  line-height: 1.5;
}
.llmc-empty {
  padding: 28px 16px;
  color: var(--wb-muted, var(--t2));
  font-size: 12px;
  text-align: center;
}
.llmc-list {
  margin-top: 2px;
  border-top: 1px solid var(--wb-line, var(--b));
}
.llmc-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 12px 0;
  border-bottom: 1px solid var(--wb-line, var(--b));
}
.llmc-row:last-child {
  padding-bottom: 0;
  border-bottom: 0;
}
.llmc-main {
  flex: 1;
  min-width: 0;
}
.llmc-name {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  color: var(--wb-ink, var(--t));
  font-size: 13px;
  font-weight: 600;
  line-height: 1.4;
}
.llmc-tag {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 4px;
  font-size: 11px;
  font-weight: 400;
  line-height: 1.5;
  white-space: nowrap;
}
.llmc-tag--common {
  background: color-mix(in srgb, var(--wb-ink, var(--t)) 7%, var(--c));
  color: var(--wb-muted, var(--t2));
}
.llmc-tag--engine {
  background: color-mix(in srgb, var(--wb-blue, var(--a)) 12%, var(--c));
  color: color-mix(in srgb, var(--wb-blue, var(--a)) 72%, var(--wb-ink, var(--t)));
}
.llmc-off {
  color: var(--wb-subtle, var(--t3));
  font-size: 11px;
  font-weight: 400;
}
.llmc-meta {
  margin-top: 3px;
  color: var(--wb-muted, var(--t2));
  font-size: 12px;
  line-height: 1.45;
  overflow-wrap: anywhere;
}
.llmc-time {
  margin-top: 2px;
  color: var(--wb-subtle, var(--t3));
  font-size: 11.5px;
  line-height: 1.4;
}
.llmc-acts {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: none;
}
#mainView #pageContent .llmc .llmc-btn-enable {
  border-color: color-mix(in srgb, #34c759 45%, var(--wb-line, var(--b))) !important;
  color: color-mix(in srgb, #34c759 62%, var(--wb-ink, var(--t))) !important;
}
#mainView #pageContent .llmc .llmc-btn-enable:hover {
  border-color: color-mix(in srgb, #34c759 60%, var(--wb-line, var(--b))) !important;
  background: color-mix(in srgb, #34c759 10%, var(--c)) !important;
  color: color-mix(in srgb, #34c759 62%, var(--wb-ink, var(--t))) !important;
}
/* 添加/编辑弹窗 */
.llmc-ov {
  position: fixed;
  inset: 0;
  z-index: 9999;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 16px;
  background: rgba(0, 0, 0, 0.28);
}
.llmc-dlg {
  box-sizing: border-box;
  width: min(520px, calc(100vw - 32px));
  max-width: calc(100vw - 32px);
  max-height: min(86vh, 720px);
  overflow-y: auto;
  border: 1px solid var(--wb-line, var(--b));
  border-radius: 14px;
  background: var(--c);
  color: var(--wb-ink, var(--t));
  box-shadow: 0 24px 60px -20px rgba(0, 0, 0, 0.4);
  font-family: -apple-system, huaweisans, "Helvetica Neue", Helvetica, Arial, "PingFang SC",
    "Hiragino Sans GB", stheiti, "Microsoft YaHei", "Microsoft JhengHei", simsun, sans-serif;
  font-size: 13px;
  line-height: 1.55;
}
.llmc-dlg-head {
  padding: 16px 20px;
  border-bottom: 1px solid var(--wb-line, var(--b));
}
.llmc-dlg-head h3 {
  margin: 0;
  color: var(--wb-ink, var(--t));
  font-size: 15px;
  font-weight: 700;
  line-height: 1.55;
}
.llmc-dlg-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 18px 20px;
}
.llmc-fld-w {
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.llmc-lbl {
  display: block;
  color: var(--wb-muted, var(--t2));
  font-size: 12px;
  font-weight: 600;
  line-height: 1.4;
}
.llmc-hint {
  margin: 0;
  color: var(--wb-muted, var(--t2));
  font-size: 12px;
  line-height: 1.55;
}
.llmc-dlg-foot {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  padding: 14px 20px;
  border-top: 1px solid var(--wb-line, var(--b));
  background: var(--c);
}
.llmc-dlg-foot .bt {
  display: inline-flex !important;
  align-items: center !important;
  justify-content: center !important;
  box-sizing: border-box;
  height: 32px !important;
  min-height: 32px !important;
  padding: 0 16px !important;
  border: 1px solid var(--wb-btn-line, var(--wb-line, var(--b))) !important;
  border-radius: 10px !important;
  background: var(--c) !important;
  color: var(--wb-ink, var(--t)) !important;
  font-family: inherit;
  font-size: 13px !important;
  font-weight: 400 !important;
  line-height: 1.55 !important;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 0.14s ease, border-color 0.14s ease, color 0.14s ease, transform 0.05s ease;
}
.llmc-dlg-foot .bt:hover {
  border-color: var(--wb-btn-line, var(--wb-line, var(--b))) !important;
  background: var(--wb-hover, var(--bg)) !important;
}
.llmc-dlg-foot .bt:not(:disabled):active {
  transform: scale(0.98);
}
.llmc-dlg-foot .bt:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.llmc-dlg-foot .bt:focus-visible {
  outline: 2px solid rgba(0, 113, 227, 0.45);
  outline-offset: 1px;
}
.llmc-dlg-foot .bt.bt-p {
  border-color: var(--wb-btn-fill, var(--wb-ink, var(--t))) !important;
  background: var(--wb-btn-fill, var(--wb-ink, var(--t))) !important;
  color: var(--wb-btn-on-fill, var(--c)) !important;
}
.llmc-dlg-foot .bt.bt-p:hover {
  border-color: var(--wb-btn-fill-hover, #000) !important;
  background: var(--wb-btn-fill-hover, #000) !important;
  color: var(--wb-btn-on-fill, var(--c)) !important;
}
/* 添加/编辑弹窗的表单控件：暗色下面板是 --c(#2c2c2e)，而控件要么只写了
   `background: var(--c)` 没写字色（字落回 UA 黑）、要么只写了字色没写底色
   （底色落回 UA 白：白底白字完全看不见）。统一由 .llmc-fld 承载字色+底色，
   option / placeholder 一并跟随主题，浅色档取到的仍是原来的白底近黑字。 */
.llmc-fld {
  width: 100%;
  height: 38px;
  box-sizing: border-box;
  padding: 9px 11px;
  border: 1px solid var(--wb-field-line, var(--b));
  border-radius: 8px;
  font-family: inherit;
  font-size: 13px;
  line-height: 1.55;
  color: var(--t);
  background: var(--c);
  outline: none;
  transition: border-color 0.14s ease, box-shadow 0.14s ease;
}
select.llmc-fld {
  padding-right: 32px;
  background-image: url("data:image/svg+xml;charset=utf-8,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20viewBox='0%200%2016%2016'%20fill='%2386868b'%3E%3Cpath%20d='M3.16%205.36a.61.61%200%200%201%20.79-.07l.09.07L8%209.32l3.96-3.96a.61.61%200%200%201%20.79-.07l.09.07c.22.22.24.55.07.79l-.07.09-4.4%204.4a.61.61%200%200%201-.79.07l-.09-.07-4.4-4.4a.628.628%200%200%201%200-.88z'/%3E%3C/svg%3E");
  background-repeat: no-repeat;
  background-position: right 10px center;
  background-size: 12px;
  appearance: none;
  -webkit-appearance: none;
  cursor: pointer;
}
.llmc-fld:focus {
  border-color: var(--wb-blue, var(--a));
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.12);
}
.llmc-fld::placeholder {
  color: var(--t3);
}
.llmc-fld option {
  background: var(--c);
  color: var(--t);
}
</style>

<script>
// LLM 凭据管理（B4 移植，legacy account.js _llm* 族 + settings.js _repoLlm* 族）。
// 双模式共享组件：mode='user'（用户设置 tab，/settings/llm-credentials）；
// mode='repo'（仓库设置子页签，/settings/llm-credentials/repo?repo_key=…）。
// 文案走 shell locales sandbox.llm.* 词条。
import { ref, reactive, computed, onMounted, watch } from 'vue'
import TinyLoadingTip from '@/components/ui/TinyLoadingTip.vue'

const G = globalThis

export default {
  components: { TinyLoadingTip },
  props: {
    mode: { type: String, default: 'user' }, // 'user' | 'repo'
    repoKey: { type: String, default: '' }, // mode=repo 必填
  },
  setup(props) {
    const t = (key, vars) => {
      const v = G.I18N.t('sandbox.llm.' + key, vars)
      return v && v !== 'sandbox.llm.' + key ? v : key
    }
    const isZh = computed(() => !!(G.I18N && G.I18N.getLang && G.I18N.getLang() === 'zh'))
    const creds = ref([])
    const loading = ref(false)
    const error = ref('')
    const engineTypes = ref([])
    const dlg = reactive({ open: false, id: null, provider: 'custom', apiKey: '', baseUrl: '', model: '', engineType: 'common' })

    const _presets = (zh) => ({
      custom: { url: '', model: '', desc: zh ? '自定义兼容 OpenAI API 的厂商' : 'Custom OpenAI-compatible provider' },
      openai: { url: 'https://api.openai.com/v1', model: 'gpt-4o', desc: zh ? 'OpenAI 官方 API' : 'OpenAI official API' },
      deepseek: { url: 'https://api.deepseek.com/v1', model: 'deepseek-chat', desc: zh ? 'DeepSeek（深度求索）' : 'DeepSeek' },
      zhipu: { url: 'https://open.bigmodel.cn/api/paas/v4', model: 'glm-4', desc: zh ? '智谱 GLM 系列' : 'Zhipu GLM series' },
      moonshot: { url: 'https://api.moonshot.cn/v1', model: 'moonshot-v1-8k', desc: zh ? 'Moonshot AI（月之暗面）' : 'Moonshot AI' },
      qwen: { url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen-plus', desc: zh ? '通义千问（阿里云）' : 'Tongyi Qianwen (Alibaba)' },
      azure: { url: '', model: '', desc: zh ? 'Azure OpenAI（需填完整 deployment URL）' : 'Azure OpenAI (fill full deployment URL)' },
    })
    const presets = computed(() => _presets(isZh.value))
    const presetKeys = Object.keys(_presets(true))

    async function loadEngineTypes() {
      if (props.mode !== 'user') {
        // 仓库级弹窗（legacy _repoLlmShowDialog）：引擎类型固定三档
        engineTypes.value = [
          { value: 'common', label: isZh.value ? '通用' : 'Common' },
          { value: 'hermes', label: 'Hermes' },
          { value: 'opencode', label: 'OpenCode' },
        ]
        return
      }
      try {
        const d = await G.API.get('/settings/llm-engine-types')
        const list = (d && d.engine_types) || []
        engineTypes.value = list.length
          ? list
          : [
              { value: 'common', label: isZh.value ? '通用' : 'Common' },
              { value: 'hermes', label: 'Hermes' },
              { value: 'opencode', label: 'OpenCode' },
            ]
      } catch (e) {
        engineTypes.value = [
          { value: 'common', label: isZh.value ? '通用' : 'Common' },
          { value: 'hermes', label: 'Hermes' },
          { value: 'opencode', label: 'OpenCode' },
        ]
      }
    }

    async function load() {
      loading.value = true
      error.value = ''
      try {
        const url = props.mode === 'repo' ? '/settings/llm-credentials/repo?repo_key=' + encodeURIComponent(props.repoKey) : '/settings/llm-credentials'
        const d = await G.API.get(url)
        creds.value = d.credentials || []
      } catch (e) {
        error.value = (isZh.value ? '加载失败: ' : 'Load failed: ') + (e.message || '')
        creds.value = []
      }
      loading.value = false
    }

    function openAdd() {
      const p = presets.value.custom
      dlg.id = null
      dlg.provider = 'custom'
      dlg.apiKey = ''
      dlg.baseUrl = p.url
      dlg.model = p.model
      dlg.engineType = 'common'
      dlg.open = true
    }
    function openEdit(c) {
      dlg.id = c.id
      dlg.provider = c.provider || 'custom'
      dlg.apiKey = ''
      dlg.baseUrl = c.base_url || ''
      dlg.model = c.model || ''
      dlg.engineType = c.engine_type || 'common'
      dlg.open = true
    }
    // 厂商切换联动 base_url/model 预填（legacy _llmProviderChange；编辑态不覆盖用户已改值——
    // openEdit 已带入原值，这里只在新增语义下预填：以 open 时的初值对比判断）
    let _openedWith = null
    watch(
      () => dlg.open,
      (v) => {
        if (v) _openedWith = { baseUrl: dlg.baseUrl, model: dlg.model }
      }
    )
    watch(
      () => dlg.provider,
      (nv, ov) => {
        if (!dlg.open || nv === ov) return
        const p = presets.value[nv] || presets.value.custom
        // 新增态（无 id）：直接预填；编辑态：仅当用户未手改 open 时的值才跟随
        if (!dlg.id || dlg.baseUrl === _openedWith.baseUrl) dlg.baseUrl = p.url
        if (!dlg.id || dlg.model === _openedWith.model) dlg.model = p.model
      }
    )

    async function save() {
      const model = (dlg.model || '').trim()
      // [model 单值校验 2026-10-30 seq#6] 多值列表整串传引擎 → 404 Model not found
      if (/[,;\s]/.test(model)) {
        G.app.showToast(t('toast.model_single'), 'warning')
        return
      }
      if (!dlg.id && !dlg.apiKey.trim()) {
        G.app.showToast(t('toast.api_key_required'))
        return
      }
      let body = {
        provider: dlg.provider,
        base_url: (dlg.baseUrl || '').trim(),
        model: model,
        engine_type: dlg.engineType,
      }
      if (dlg.apiKey.trim()) body.api_key = dlg.apiKey.trim()
      if (props.mode === 'repo') {
        if (!props.repoKey) return
        body.repo_key = props.repoKey
      }
      try {
        await G.API.post(props.mode === 'repo' ? '/settings/llm-credentials/repo' : '/settings/llm-credentials', body)
        G.app.showToast(t('toast.saved'))
        dlg.open = false
        load()
      } catch (e) {
        G.app.showToast(t('toast.save_failed') + ': ' + (e.message || ''))
      }
    }

    async function toggle(id, enabled) {
      try {
        const base = props.mode === 'repo' ? '/settings/llm-credentials/repo/' : '/settings/llm-credentials/'
        await G.API.put(base + id + '/toggle', { enabled: enabled })
        G.app.showToast(enabled ? t('toast.enabled') : t('toast.disabled'))
        load()
      } catch (e) {
        G.app.showToast(t('toast.toggle_failed') + ': ' + (e.message || ''))
      }
    }

    function remove(id) {
      G.app.showConfirm(t('confirm_delete'), async function () {
        try {
          const base = props.mode === 'repo' ? '/settings/llm-credentials/repo/' : '/settings/llm-credentials/'
          await G.API.del(base + id)
          G.app.showToast(t('toast.deleted'))
          load()
        } catch (e) {
          G.app.showToast(t('toast.delete_failed') + ': ' + (e.message || ''))
        }
      }, { danger: true })
    }

    onMounted(function () {
      loadEngineTypes()
      load()
    })
    // 仓库切换时重新加载（repo 模式）
    watch(
      () => props.repoKey,
      function () {
        if (props.mode === 'repo' && props.repoKey) load()
      }
    )

    return { t, isZh, creds, loading, error, engineTypes, dlg, presets, presetKeys, openAdd, openEdit, save, toggle, remove }
  },
}
</script>
