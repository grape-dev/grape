<template>
  <teleport to="body">
    <div v-if="open" id="feedbackOverlay" class="fb-overlay" @click="onOverlayClick">
      <div class="fb-dialog">
        <div class="fb-title">{{ tOr('title', '问题反馈') }}</div>

        <div class="fb-body">
        <!-- 任务上下文卡片（feedback-task-context：失败事件触发时自动搜集） -->
        <div v-if="contextState === 'loading'" class="fb-ctx fb-ctx-loading">
          <svg class="fb-ctx-ico" viewBox="0 0 24 24" aria-hidden="true">
            <rect x="8" y="3" width="8" height="4" rx="1" />
            <path d="M8 5H6a2 2 0 00-2 2v12a2 2 0 002 2h12a2 2 0 002-2V7a2 2 0 00-2-2h-2" />
          </svg>
          <span>{{ tOr('context_loading', '正在获取任务上下文...') }}</span>
        </div>
        <div v-else-if="contextState === 'error'" class="fb-ctx fb-ctx-error">
          <svg class="fb-ctx-ico" viewBox="0 0 24 24" aria-hidden="true">
            <path d="M10.29 3.86 1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0z" />
            <path d="M12 9v4m0 4h.01" />
          </svg>
          <span>{{
            tOr(
              'context_failed',
              '任务上下文获取失败，可直接填写提交（提交时服务端会再次尝试获取）'
            )
          }}</span>
        </div>
        <div v-else-if="contextState === 'ok' && context" class="fb-ctx">
          <div class="fb-ctx-head">
            <svg class="fb-ctx-ico" viewBox="0 0 24 24" aria-hidden="true">
              <rect x="8" y="3" width="8" height="4" rx="1" />
              <path d="M8 5H6a2 2 0 00-2 2v12a2 2 0 002 2h12a2 2 0 002-2V7a2 2 0 00-2-2h-2" />
            </svg>
            <span>{{ tOr('context_title', '任务上下文（自动搜集，只读）') }}</span>
          </div>
          <div class="fb-ctx-row">
            <span class="fb-ctx-label">{{ tOr('field_repo', '仓库') }}</span
            ><span class="fb-ctx-val">{{ context.repo_key || '—' }}</span>
          </div>
          <div v-if="context.issue_number" class="fb-ctx-row">
            <span class="fb-ctx-label">Issue</span
            ><span class="fb-ctx-val">#{{ context.issue_number }}</span>
          </div>
          <div v-if="context.agent_type" class="fb-ctx-row">
            <span class="fb-ctx-label">Agent</span
            ><span class="fb-ctx-val">{{ context.agent_type }}</span>
          </div>
          <div class="fb-ctx-row">
            <span class="fb-ctx-label">{{ tOr('field_task', '任务') }}</span><span class="fb-ctx-val">{{ taskLine }}</span>
          </div>
          <div class="fb-ctx-row">
            <span class="fb-ctx-label">{{ tOr('field_engine', '引擎') }}</span
            ><span class="fb-ctx-val" v-html="engineLine"></span>
          </div>
          <div v-if="context.fail_summary" class="fb-ctx-summary">
            <b>{{ tOr('context_fail_summary_colon', '失败摘要：') }}</b>
            <span v-if="!summaryExpanded" class="fb-ctx-sum-short"
              >{{ context.fail_summary.substring(0, 200)
              }}{{ context.fail_summary.length > 200 ? '… ' : '' }}</span
            >
            <a
              v-if="context.fail_summary.length > 200 && !summaryExpanded"
              class="fb-ctx-toggle"
              @click.prevent="summaryExpanded = true"
            >
              {{ tOr('context_expand', '展开') }}</a
            >
            <div v-if="summaryExpanded" class="fb-ctx-sum-full">{{ context.fail_summary }}</div>
            <a
              v-if="context.fail_summary.length > 200 && summaryExpanded"
              class="fb-ctx-toggle"
              @click.prevent="summaryExpanded = false"
            >
              {{ tOr('context_collapse', '收起') }}</a
            >
          </div>
        </div>

        <!-- 类型选择 -->
        <div class="fb-cats">
          <button
            v-for="c in categories"
            :key="c.key"
            type="button"
            class="fb-cat-btn"
            :class="{ active: selectedCategory === c.key }"
            @click="selectedCategory = c.key"
          >
            <svg class="fb-cat-icon" viewBox="0 0 24 24" aria-hidden="true">
              <template v-if="c.key === 'bug'">
                <path d="M8 7a4 4 0 018 0v6a4 4 0 01-8 0z" />
                <path d="M8 10H5m3 4H6m13-4h-3m3 4h-2M9 5 7.5 3.5M15 5l1.5-1.5M9 17l-1.5 1.5M15 17l1.5 1.5" />
              </template>
              <template v-else-if="c.key === 'suggestion'">
                <path d="M9 18h6M10 21h4M12 3a6 6 0 00-3.5 10.9c.6.5.9 1.2.9 2h5.2c0-.8.3-1.5.9-2A6 6 0 0012 3z" />
              </template>
              <template v-else-if="c.key === 'question'">
                <circle cx="12" cy="12" r="9" />
                <path d="M9.5 9a2.5 2.5 0 015 .5c0 1.5-2.5 2-2.5 3.5M12 17h.01" />
              </template>
              <template v-else>
                <path d="M14 3H6a2 2 0 00-2 2v14a2 2 0 002 2h12a2 2 0 002-2V9z" />
                <path d="M14 3v6h6M8 13h8M8 17h5" />
              </template>
            </svg>
            <span>{{ c.label }}</span>
          </button>
        </div>

        <!-- 标题 / 描述 -->
        <input
          id="fbTitle"
          v-model="formTitle"
          type="text"
          :placeholder="tOr('placeholder_title', '一句话概述问题')"
          class="fb-input"
        />
        <textarea
          id="fbDesc"
          v-model="formDesc"
          rows="4"
          :placeholder="tOr('placeholder_desc', '请详细描述遇到的问题、复现步骤、期望行为...')"
          class="fb-textarea"
        ></textarea>

        <!-- 附件 -->
        <div class="fb-file-row">
          <input
            id="fbFile"
            type="file"
            accept="image/*,.zip"
            style="display: none"
            @change="onFileChange"
          />
          <button id="fbFileBtn" type="button" class="fb-file-btn" @click="triggerFile">
            <svg class="fb-file-ico" viewBox="0 0 24 24" aria-hidden="true">
              <path
                d="M21.4 11.05 12.25 20.2a5 5 0 01-7.07-7.07l9.19-9.19a3.33 3.33 0 014.72 4.72l-9.2 9.19a1.67 1.67 0 01-2.36-2.36l8.49-8.48"
              />
            </svg>
            <span>{{ tOr('choose_file', '选择附件') }}</span>
          </button>
          <span id="fbFileName" class="fb-file-name">{{ fileName }}</span>
        </div>
        </div>

        <!-- 按钮 -->
        <div class="fb-actions">
          <button id="fbCancel" type="button" class="fb-cancel" @click="close">
            {{ tOr('cancel', '取消') }}
          </button>
          <button
            id="fbSubmit"
            type="button"
            class="fb-submit"
            :disabled="submitting"
            @click="submit"
          >
            {{ submitting ? '...' : tOr('submit', '提交反馈') }}
          </button>
        </div>

        <!-- 我的反馈入口 -->
        <div class="fb-myfeedback">
          <a id="fbMyFeedback" @click="goMyFeedback">{{
            tOr('view_my_feedback', '查看我的反馈 →')
          }}</a>
        </div>
      </div>
    </div>
  </teleport>
</template>

<script setup>
// Batch 16 (feedback): equivalent of legacy feedback.js — a global body-level dialog
// (not a page view). Contract: window.openFeedbackDialog(opts) with optional
// { event_seq } for failed-event task-context auto collection.
import { ref } from 'vue'

const G = globalThis

const open = ref(false)
const selectedCategory = ref('bug')
const formTitle = ref('')
const formDesc = ref('')
const fileName = ref('')
const attachmentUrl = ref('')
const attachmentName = ref('')
const contextSeq = ref(0)
const context = ref(null)
const contextState = ref('') // '' | loading | ok | error
const summaryExpanded = ref(false)
const submitting = ref(false)

const categories = [
  { key: 'bug', label: 'Bug 缺陷', icon: '🐛' },
  { key: 'suggestion', label: '功能建议', icon: '💡' },
  { key: 'question', label: '使用疑问', icon: '❓' },
  { key: 'other', label: '其他', icon: '📝' },
]

function t(key) {
  try {
    return G.I18N.t('app.feedback.' + key)
  } catch (e) {
    return ''
  }
}
function tOr(key, fallback) {
  const v = t(key)
  return v === 'app.feedback.' + key || !v ? fallback : v
}
function isEnUI() {
  try {
    return G.I18N.getLang() === 'en'
  } catch (e) {
    return false
  }
}
// category labels are dynamic i18n — resolve at open time via method
function catLabel(c) {
  if (c.key === 'bug') return tOr('category_bug', 'Bug 缺陷')
  if (c.key === 'suggestion') return tOr('category_suggestion', '功能建议')
  if (c.key === 'question') return tOr('category_question', '使用疑问')
  return tOr('category_other', '其他')
}

const taskLine = ref('')
const engineLine = ref('')
const emptyContextLine = () => esc(tOr('not_dispatched', '未派发'))

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

function show(opts) {
  opts = opts || {}
  // legacy toggle behavior: clicking again closes the existing dialog
  if (open.value) {
    close()
    return
  }
  contextSeq.value = opts.event_seq || 0
  selectedCategory.value = 'bug'
  formTitle.value = ''
  formDesc.value = ''
  fileName.value = ''
  attachmentUrl.value = ''
  attachmentName.value = ''
  summaryExpanded.value = false
  submitting.value = false
  open.value = true
  // resolve category labels (i18n may load after module init)
  categories.forEach((c) => {
    c.label = catLabel(c)
  })
  if (contextSeq.value) {
    contextState.value = 'loading'
    G.API.get('/feedback/context/' + contextSeq.value)
      .then((ctx) => {
        if (!ctx) {
          contextState.value = 'error'
          return
        }
        context.value = ctx
        contextState.value = 'ok'
        const task = ctx.task || null
        const engine = ctx.engine || null
        const separators = isEnUI()
          ? { open: ' (', exit: ', exit ', close: ')' }
          : { open: '（', exit: '，exit ', close: '）' }
        taskLine.value = task
          ? esc(
              (task.task_id || '—') +
                (task.task_status
                  ? separators.open +
                    task.task_status +
                    (task.exit_code !== null && task.exit_code !== undefined
                      ? separators.exit + task.exit_code
                      : '') +
                    separators.close
                  : '')
            )
          : emptyContextLine()
        engineLine.value = engine
          ? '<b>' +
            esc(engine.runtime || '—') +
            '</b>' +
            (engine.engine_instance ? ' · ' + esc(engine.engine_instance) : '') +
            (engine.engine_ip ? ' · ' + esc(engine.engine_ip) : '') +
            (engine.health_score !== null && engine.health_score !== undefined
              ? esc(tOr('context_health_score', ' · 健康分 ')) + esc(engine.health_score)
              : '')
          : emptyContextLine()
      })
      .catch(() => {
        contextState.value = 'error'
      })
  } else {
    contextState.value = ''
    context.value = null
  }
}

function close() {
  open.value = false
}

function onOverlayClick(e) {
  if (e.target === e.currentTarget) close()
}

function goMyFeedback() {
  close()
  G.app.nav('my-feedback')
}

function triggerFile() {
  const input = document.getElementById('fbFile')
  if (input) input.click()
}

function onFileChange(e) {
  const file = e.target.files[0]
  if (!file) return
  if (file.size > 5 * 1024 * 1024) {
    if (G.app && G.app.showToast) {
      const msg = G.I18N.t('app.feedback.file_too_large', { max: 5, size: Math.round(file.size / 1024) })
      G.app.showToast(msg || 'Attachment cannot exceed 5MB')
    }
    e.target.value = ''
    return
  }
  fileName.value = file.name + tOr('uploading_suffix', '（上传中...）')
  const fd = new FormData()
  fd.append('file', file)
  G.API.upload('/feedback/upload', fd)
    .then((resp) => {
      if (resp && resp.error) {
        attachmentUrl.value = ''
        fileName.value = ''
        if (G.app && G.app.showToast) G.app.showToast(tOr('upload_failed_colon', '上传失败: ') + resp.error)
      } else {
        attachmentUrl.value = resp.url || ''
        attachmentName.value = resp.original_name || file.name || ''
        fileName.value = attachmentName.value + ' ✓'
      }
    })
    .catch((err) => {
      attachmentUrl.value = ''
      let msg = tOr('upload_failed', '上传失败')
      if (err && err.message)
        msg = G.I18N.t('app.feedback.upload_failed_detail', { msg: err.message }) || tOr('upload_failed', '上传失败')
      fileName.value = msg
      if (G.app && G.app.showToast) G.app.showToast(msg)
    })
  e.target.value = ''
}

function submit() {
  const title = formTitle.value.trim()
  const desc = formDesc.value.trim()
  if (!title) {
    if (G.app && G.app.showToast) G.app.showToast(tOr('placeholder_title', '请输入标题'))
    const el = document.getElementById('fbTitle')
    if (el) el.focus()
    return
  }
  if (!desc) {
    if (G.app && G.app.showToast) G.app.showToast(tOr('placeholder_desc', '请输入描述'))
    const el = document.getElementById('fbDesc')
    if (el) el.focus()
    return
  }
  let repoKey = ''
  try {
    const r = typeof G.app !== 'undefined' && G.app.currentRepo ? G.app.currentRepo() : null
    if (r) repoKey = (r.owner || '') + '/' + (r.name || '')
  } catch (e) {
    /* ignore */
  }
  submitting.value = true
  G.API.post('/feedback', {
    category: selectedCategory.value,
    title,
    description: desc,
    page_url: window.location.hash || '',
    repo_key: repoKey,
    attachment_url: attachmentUrl.value || '',
    attachment_name: attachmentName.value || '',
    event_seq: contextSeq.value || 0,
  })
    .then((resp) => {
      if (resp && resp.error) {
        if (G.app && G.app.showToast) G.app.showToast(resp.error)
        submitting.value = false
        return
      }
      close()
      if (G.app && G.app.showToast) G.app.showToast(tOr('success', '反馈已提交，感谢您的反馈！'))
    })
    .catch((err) => {
      const msg = (err && err.message) || tOr('failed', '反馈提交失败，请稍后重试')
      if (G.app && G.app.showToast) G.app.showToast(msg)
      submitting.value = false
    })
}

defineExpose({ show, close })
</script>

<style scoped>
.fb-overlay {
  position: fixed;
  top: 0;
  left: 0;
  width: 100%;
  height: 100%;
  background: rgba(0, 0, 0, 0.25);
  backdrop-filter: blur(4px);
  -webkit-backdrop-filter: blur(4px);
  z-index: 1001;
  opacity: 1;
  display: flex;
  align-items: center;
  justify-content: center;
}
.fb-dialog {
  width: 480px;
  max-width: 92vw;
  max-height: 90vh;
  overflow-y: auto;
  background: var(--c, #fff);
  border-radius: 16px;
  padding: 24px 28px;
  box-shadow: 0 12px 50px rgba(0, 0, 0, 0.18);
  font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Helvetica Neue', sans-serif;
}
.fb-title {
  font-size: 17px;
  font-weight: 600;
  color: var(--t, #1d1d1f);
  margin-bottom: 16px;
}
.fb-ctx {
  background: rgba(0, 0, 0, 0.04);
  border-radius: 10px;
  padding: 10px 14px;
  margin-bottom: 16px;
  font-size: 12px;
}
.fb-ctx-loading {
  color: var(--t3, #86868b);
}
.fb-ctx-error {
  background: rgba(255, 59, 48, 0.06);
  color: var(--r);
}
.fb-ctx-head {
  font-size: 12px;
  font-weight: 600;
  color: var(--t2, #3a3a3c);
  margin-bottom: 4px;
}
.fb-ctx-row {
  display: flex;
  gap: 8px;
  line-height: 1.7;
}
.fb-ctx-label {
  color: var(--t3, #86868b);
  flex: 0 0 48px;
  font-size: 12px;
}
.fb-ctx-val {
  color: var(--t, #1d1d1f);
  font-size: 12px;
  word-break: break-all;
}
.fb-ctx-summary {
  margin-top: 6px;
  padding-top: 6px;
  border-top: 1px dashed rgba(0, 0, 0, 0.1);
  font-size: 12px;
  color: var(--t2, #3a3a3c);
  line-height: 1.6;
}
.fb-ctx-sum-full {
  white-space: pre-wrap;
}
.fb-ctx-toggle {
  color: var(--a-text);
  text-decoration: none;
  cursor: pointer;
  font-weight: 500;
  white-space: nowrap;
}
.fb-cats {
  display: flex;
  gap: 8px;
  margin-bottom: 16px;
}
.fb-cat-btn {
  flex: 1;
  padding: 10px 4px;
  border-radius: 10px;
  border: 1.5px solid var(--b, rgba(0, 0, 0, 0.1));
  background: var(--c, #fff);
  font-size: 12px;
  font-weight: 500;
  color: var(--t2, #3a3a3c);
  cursor: pointer;
  font-family: inherit;
  transition: all 0.15s;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
}
.fb-cat-btn.active {
  border-color: var(--a-text);
  background: rgba(0, 113, 227, 0.06);
  color: var(--a-text);
}
.fb-cat-icon {
  font-size: 18px;
}
.fb-input {
  width: 100%;
  box-sizing: border-box;
  padding: 10px 14px;
  border-radius: 10px;
  border: 1.5px solid var(--b, rgba(0, 0, 0, 0.12));
  background: var(--c, #fff);
  font-size: 14px;
  color: var(--t, #1d1d1f);
  font-family: inherit;
  margin-bottom: 12px;
  outline: none;
}
.fb-textarea {
  width: 100%;
  box-sizing: border-box;
  padding: 10px 14px;
  border-radius: 10px;
  border: 1.5px solid var(--b, rgba(0, 0, 0, 0.12));
  background: var(--c, #fff);
  font-size: 13px;
  color: var(--t, #1d1d1f);
  font-family: inherit;
  margin-bottom: 12px;
  outline: none;
  resize: vertical;
  line-height: 1.5;
}
.fb-file-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 16px;
}
.fb-file-btn {
  padding: 8px 14px;
  border-radius: 10px;
  border: 1.5px solid var(--b, rgba(0, 0, 0, 0.12));
  background: var(--c, #fff);
  font-size: 12px;
  font-weight: 600;
  color: var(--t, #1d1d1f);
  cursor: pointer;
  font-family: inherit;
}
.fb-file-btn:hover {
  background: var(--hover-row, #f5f5f7);
  border-color: var(--t3, #86868b);
}
.fb-file-name {
  font-size: 12px;
  color: var(--t3, #86868b);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  flex: 1;
}
.fb-actions {
  display: flex;
  gap: 10px;
  justify-content: flex-end;
}
.fb-cancel {
  padding: 9px 20px;
  border-radius: 10px;
  border: 1px solid var(--b, rgba(0, 0, 0, 0.12));
  background: var(--c, #fff);
  font-size: 13px;
  font-weight: 600;
  color: var(--t, #1d1d1f);
  cursor: pointer;
  font-family: inherit;
}
.fb-cancel:hover {
  background: var(--hover-row, #f5f5f7);
  border-color: var(--t3, #86868b);
}
.fb-submit {
  padding: 9px 24px;
  border-radius: 10px;
  border: none;
  background: var(--t, #1d1d1f);
  font-size: 13px;
  font-weight: 600;
  color: var(--c, #fff);
  cursor: pointer;
  font-family: inherit;
}
.fb-submit:disabled {
  opacity: 0.6;
}
.fb-myfeedback {
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid var(--b, rgba(0, 0, 0, 0.08));
  text-align: center;
}
.fb-myfeedback a {
  font-size: 12px;
  color: var(--a-text);
  text-decoration: none;
  cursor: pointer;
  font-weight: 500;
}

/* 对齐工作台弹窗规范：520px / 14px 圆角 / 细分隔线 / 38px 输入 / 32px 按钮 */
.fb-overlay {
  inset: 0;
  padding: 16px;
  background: rgba(0, 0, 0, 0.28) !important;
  backdrop-filter: none !important;
  -webkit-backdrop-filter: none !important;
}
.fb-dialog {
  box-sizing: border-box;
  width: min(520px, calc(100vw - 32px));
  max-width: calc(100vw - 32px);
  max-height: min(86vh, 720px);
  padding: 0;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 14px;
  background: var(--c, #fff);
  color: var(--wb-ink, #1d1d1f);
  box-shadow: 0 24px 60px -20px rgba(0, 0, 0, 0.4);
  font-family: -apple-system, huaweisans, "Helvetica Neue", Helvetica, Arial, "PingFang SC",
    "Hiragino Sans GB", stheiti, "Microsoft YaHei", "Microsoft JhengHei", simsun, sans-serif;
  font-size: 13px;
  line-height: 1.55;
}
.fb-title {
  margin: 0;
  padding: 16px 20px;
  border-bottom: 1px solid var(--wb-line, #ececee);
  color: var(--wb-ink, #1d1d1f);
  font-size: 15px;
  font-weight: 700;
  line-height: 1.55;
}
.fb-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 18px 20px;
}
.fb-ctx {
  margin: 0;
  padding: 10px 12px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 8px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-muted, #6e6e73);
  font-size: 12px;
  line-height: 1.55;
}
.fb-ctx-loading,
.fb-ctx-error {
  display: flex;
  align-items: flex-start;
  gap: 8px;
}
.fb-ctx-error {
  border-color: color-mix(in srgb, #ff3b30 24%, var(--wb-line, #ececee));
  background: color-mix(in srgb, #ff3b30 6%, var(--c, #fff));
  color: var(--wb-ink, #1d1d1f);
}
.fb-ctx-ico {
  width: 15px;
  height: 15px;
  flex: none;
  margin-top: 2px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.7;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.fb-ctx-head {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 6px;
  color: var(--wb-ink, #1d1d1f);
  font-size: 12px;
  font-weight: 600;
}
.fb-ctx-head .fb-ctx-ico {
  margin-top: 0;
}
.fb-ctx-row {
  display: flex;
  gap: 8px;
  line-height: 1.65;
}
.fb-ctx-label {
  flex: 0 0 48px;
  color: var(--wb-subtle, #86868b);
  font-size: 12px;
}
.fb-ctx-val {
  color: var(--wb-ink, #1d1d1f);
  font-size: 12px;
  word-break: break-all;
}
.fb-ctx-summary {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px dashed var(--wb-line, #ececee);
  color: var(--wb-muted, #6e6e73);
  font-size: 12px;
  line-height: 1.6;
}
.fb-ctx-sum-full {
  white-space: pre-wrap;
}
.fb-ctx-toggle {
  color: var(--wb-blue, #0071e3);
  text-decoration: none;
  cursor: pointer;
  font-weight: 500;
  white-space: nowrap;
}
.fb-cats {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
  margin: 0;
}
.fb-cat-btn {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-height: 60px;
  padding: 10px 6px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 10px;
  background: var(--c, #fff);
  color: var(--wb-muted, #6e6e73);
  font-family: inherit;
  font-size: 12px;
  font-weight: 500;
  line-height: 1.35;
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
}
.fb-cat-btn:hover {
  border-color: var(--wb-field-line, #e3e3e7);
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-ink, #1d1d1f);
}
.fb-cat-btn.active {
  border-color: var(--wb-ink, #1d1d1f);
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-ink, #1d1d1f);
  font-weight: 600;
}
.fb-cat-icon {
  width: 18px;
  height: 18px;
  flex: none;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.7;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.fb-input,
.fb-textarea {
  width: 100%;
  box-sizing: border-box;
  margin: 0;
  padding: 9px 11px;
  border: 1px solid var(--wb-field-line, #e3e3e7);
  border-radius: 8px;
  background: var(--c, #fff);
  color: var(--wb-ink, #1d1d1f);
  font-family: inherit;
  font-size: 13px;
  line-height: 1.55;
  outline: none;
  transition: border-color 0.14s ease, box-shadow 0.14s ease;
}
.fb-input {
  height: 38px;
  border-radius: 8px !important;
}
.fb-textarea {
  min-height: 104px;
  resize: vertical;
}
.fb-input::placeholder,
.fb-textarea::placeholder {
  color: var(--wb-subtle, #86868b);
}
.fb-input:focus,
.fb-textarea:focus {
  border-color: var(--wb-blue, #0071e3);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.12);
}
.fb-file-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 0;
}
.fb-file-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  box-sizing: border-box;
  height: 32px;
  padding: 0 12px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 10px;
  background: var(--c, #fff);
  color: var(--wb-ink, #1d1d1f);
  font-family: inherit;
  font-size: 12px;
  font-weight: 400;
  line-height: 1.2;
  white-space: nowrap;
  cursor: pointer;
  transition: background 0.14s ease;
}
.fb-file-btn:hover {
  border-color: var(--wb-line, #ececee);
  background: var(--wb-hover, #ececee);
}
.fb-file-ico {
  width: 15px;
  height: 15px;
  flex: none;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.7;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.fb-file-name {
  flex: 1;
  min-width: 0;
  color: var(--wb-muted, #6e6e73);
  font-size: 12px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.fb-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin: 0;
  padding: 14px 20px;
  border-top: 1px solid var(--wb-line, #ececee);
  background: var(--c, #fff);
}
.fb-cancel,
.fb-submit {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  box-sizing: border-box;
  height: 32px;
  min-height: 32px;
  padding: 0 16px;
  border-radius: 10px;
  font-family: inherit;
  font-size: 13px;
  font-weight: 400;
  line-height: 1.55;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 0.14s ease, border-color 0.14s ease, color 0.14s ease,
    transform 0.05s ease;
}
.fb-cancel {
  border: 1px solid var(--wb-line, #ececee);
  background: var(--c, #fff);
  color: var(--wb-ink, #1d1d1f);
}
.fb-cancel:hover {
  border-color: var(--wb-line, #ececee);
  background: var(--wb-hover, #ececee);
}
.fb-submit {
  border: 1px solid var(--wb-btn-fill, var(--wb-ink, #1d1d1f));
  background: var(--wb-btn-fill, var(--wb-ink, #1d1d1f));
  color: var(--wb-btn-on-fill, var(--c, #fff));
}
.fb-submit:hover {
  border-color: var(--wb-btn-fill-hover, #000);
  background: var(--wb-btn-fill-hover, #000);
}
.fb-cancel:not(:disabled):active,
.fb-submit:not(:disabled):active {
  transform: scale(0.98);
}
.fb-submit:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.fb-cancel:focus-visible,
.fb-submit:focus-visible,
.fb-file-btn:focus-visible,
.fb-cat-btn:focus-visible {
  outline: 2px solid rgba(0, 113, 227, 0.45);
  outline-offset: 1px;
}
.fb-myfeedback {
  margin: 0;
  padding: 0 20px 16px;
  border-top: 0;
  text-align: right;
}
.fb-myfeedback a {
  color: var(--wb-blue, #0071e3);
  font-size: 12px;
  font-weight: 400;
  text-decoration: none;
  cursor: pointer;
}
.fb-myfeedback a:hover {
  text-decoration: underline;
}
</style>
