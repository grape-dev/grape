<template>
  <div class="cv">
    <div class="chat-wrap cv__wrap">
      <!-- 会话列表 -->
      <div id="convList" class="chat-convlist">
        <div class="cv__newbar">
          <button class="bt bt-p bt-s cv__newbtn" @click="newConversation">
            {{ t('conversation.new') }}
          </button>
        </div>
        <section v-for="group in conversationGroups" :key="group.key" class="cv__group">
          <h2>{{ t('workbench.' + group.key) }}</h2>
          <div v-for="c in group.items" :key="c.id" :class="['conv-item', { cv__active: c.id === currentConvId }]" :title="convTitle(c)">
            <button type="button" class="cv__conv-open" @click="switchConversation(c.id)">
              <span class="conv-title">{{ convTitle(c) }}</span>
              <time class="conv-meta" :title="convMeta(c)">{{ shortConversationTime(c, group.key) }}</time>
            </button>
            <button type="button" class="conv-del" :aria-label="t('workbench.delete')" @click.stop="askDeleteConv(c, $event)">✕</button>
          </div>
        </section>
        <div v-if="!convs.length" class="cv__emptylist">{{ t('conversation.empty_hint') }}</div>
      </div>

      <!-- 主区 -->
      <div class="chat-main" :class="{ 'cv__welcome-state': showWelcome }">
        <div v-if="!showWelcome" class="chat-hdr">
          <h2><span v-html="hdrTitle"></span></h2>
        </div>
        <div id="chatBody" ref="chatBody" class="chat-body">
          <TinyLoadingTip v-if="bodyLoading" :text="tc('loading')" />
          <div v-else-if="bodyError" class="error">{{ t('load_failed') }}</div>
          <div v-else-if="showWelcome" class="cv__welcome">
            <img class="cv__welcome-logo" :src="welcomeLogo" alt="" />
            <h2>{{ userName ? t('workbench.greeting', { name: userName }) : t('workbench.greeting_generic') }}</h2>
            <p>{{ t('workbench.subtitle') }}</p>
          </div>
          <template v-else>
            <!-- Issue #6427：跨天日期分隔线；同日不重复，首条（前一条为空）也标日期 -->
            <template v-for="m in messageRows" :key="m.id || m._i">
              <div v-if="m.showDay" class="chat-day-sep">
                {{ m.day }}
              </div>
              <div
                :class="['msg', m.role === 'user' ? 'r' : 'l', m.recalled ? 'chat-msg-recalled' : '']"
                :data-msg-id="m.id || ''"
              >
              <div v-if="m.role !== 'user' && !m.recalled" class="cv__msg-hd">
                <img class="cv__msg-av" :src="welcomeLogo" alt="" />
                <span class="cv__msg-who">{{ t('workbench.assistant') }}</span>
                <span v-if="msgTime(m)" class="cv__msg-time">{{ msgTime(m) }}</span>
              </div>
                <!-- Issue #442：已撤回 → 原地提示 + 重新编辑；撤回入口只在有 id 的用户消息上悬停出现 -->
                <template v-if="m.recalled">
                  <span>{{ t('recall.hint') }}</span>
                  <a v-if="m.id" href="javascript:void(0)" @click.prevent="reEditRecalled(m)">{{
                    t('recall.re_edit')
                  }}</a>
                </template>
                <template v-else>
                  <button
                    v-if="m.role === 'user' && m.id"
                    class="msg-recall-btn"
                    type="button"
                    :title="t('recall.action')"
                    :aria-label="t('recall.action')"
                    @click.stop="recallMessage(m, m._i)"
                  >
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                      <path d="M9 14 4 9l5-5" />
                      <path d="M4 9h10a6 6 0 0 1 6 6v1" />
                    </svg>
                  </button>
                  <!-- eslint-disable-next-line vue/no-v-html — 老代码用 renderMarkdown+chat_img 替换产出 HTML -->
                  <span v-html="renderMsg(m)"></span>
                  <!-- Issue #5462：assistant 消息角标显示本条实际携带插件（历史回看仍可见） -->
                  <div
                    v-if="m.role !== 'user' && m.plugins && m.plugins.length"
                    class="chat-msg-plugins"
                  >
                    <span v-for="pn in m.plugins" :key="pn" class="chat-msg-plugin"
                      >🧩 {{ pn }}</span
                    >
                  </div>
                </template>
              </div>
            </template>
          </template>
          <!-- Issue #5445：离开底部时浮现，点击平滑回底并恢复自动跟随 -->
          <button
            v-show="showScrollBottom"
            class="cv__scrolldown"
            type="button"
            :title="t('back_to_bottom')"
            @click="scrollToBottom"
          >
            <span class="cv__scrolldown-arrow" aria-hidden="true">
              <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
                <path d="M8 3.2v8.2M4.4 8l3.6 3.6L11.6 8"></path>
              </svg>
            </span>
            <span class="cv__scrolldown-label">{{ t('back_to_bottom') }}</span>
          </button>
        </div>

        <!-- 图片/视频预览区 -->
        <div v-show="pendingImages.length || pendingVideo || pendingFiles.length" id="chatImgPreview" class="cv__preview">
          <div v-for="(img, i) in pendingImages" :key="'img' + i" class="cv__pv-item">
            <img :src="img.data" @click="G.window.open(img.data, '_blank')" />
            <button class="cv__pv-x" :title="t('remove_image')" @click="removeImage(i)">✕</button>
          </div>
          <div
            v-if="pendingImages.length && pendingImages.length < MAX_IMAGES"
            class="cv__pv-count"
          >
            {{ pendingImages.length + '/' + MAX_IMAGES }}
          </div>
          <div v-if="pendingVideo" class="cv__pv-item" data-video-preview="1">
            <div
              class="cv__pv-video"
              :title="pendingVideo.name"
              @click="G.window.open(pendingVideo.data, '_blank')"
            >
              <svg
                width="24"
                height="24"
                viewBox="0 0 24 24"
                fill="none"
                stroke="var(--t2)"
                stroke-width="2"
                stroke-linecap="round"
                stroke-linejoin="round"
              >
                <polygon points="23 7 16 12 23 17 23 7" />
                <rect x="1" y="5" width="15" height="14" rx="2" ry="2" />
              </svg>
            </div>
            <button class="cv__pv-x" @click="removeVideo">✕</button>
          </div>
          <div v-for="(f, i) in pendingFiles" :key="'file' + i" class="cv__pv-item" data-file-preview="1">
            <div class="cv__pv-video" :title="f.name" @click="G.window.open(f.data, '_blank')">
              <svg
                width="24"
                height="24"
                viewBox="0 0 24 24"
                fill="none"
                stroke="var(--t2)"
                stroke-width="2"
                stroke-linecap="round"
                stroke-linejoin="round"
              >
                <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
                <polyline points="14 2 14 8 20 8" />
              </svg>
            </div>
            <div class="cv__pv-fname">{{ f.name }}</div>
            <button class="cv__pv-x" :title="t('remove_file')" @click="removeFile(i)">✕</button>
          </div>
        </div>

        <!-- 输入区 -->
        <div class="chat-in">
          <textarea
            id="chatInput"
            v-model="draft"
            rows="1"
            :aria-label="t('workbench.placeholder')"
            :placeholder="t('workbench.placeholder')"
            @input="onChatInput"
            @keydown.enter.exact.prevent="sendChatStream"
          ></textarea>
          <details ref="attachmentMenu" class="cv__attachments">
            <summary :title="t('workbench.attach')" :aria-label="t('workbench.attach')">
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14" /></svg>
            </summary>
            <div class="cv__attachment-options">
              <button type="button" @click="openAttachment(imagePicker)">{{ t('upload_image') }}</button>
              <button type="button" @click="openAttachment(videoPicker)">{{ t('upload_video') }}</button>
              <button type="button" @click="openAttachment(filePicker)">{{ t('upload_file') }}</button>
            </div>
            <input ref="imagePicker" type="file" accept="image/*" multiple hidden @change="onImageSelect($event)" />
            <input ref="videoPicker" type="file" accept="video/*" hidden @change="onVideoSelect($event)" />
            <input ref="filePicker" type="file" :accept="fileAccept" multiple hidden @change="onFileSelect($event)" />
          </details>
          <button
            id="chatModelBtn"
            type="button"
            :class="['chat-inpicker-btn', { active: pickerOpen === 'model' }]"
            :title="engineTitle"
            :aria-label="engineAriaLabel"
            @click="togglePicker('model')"
          >
            <span class="cv__engine-name">
              <span class="cv__engine-primary">{{ enginePrimary || t('engine_label') }}</span>
              <span v-if="engineQualifier" class="cv__engine-qual">{{ engineQualifier }}</span>
            </span>
            <svg class="cv__engine-chevron" viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="m6 9 6 6 6-6" /></svg>
          </button>
          <button
            id="chatSkillBtn"
            type="button"
            :class="['chat-inpicker-btn', { active: pickerOpen === 'skill' }]"
            :title="t('skill_config_tip')"
            :aria-label="t('skill_config_tip')"
            @click="togglePicker('skill')"
          >
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <path d="M12 3 3 7.5 12 12l9-4.5L12 3Z" />
              <path d="m3 12.5 9 4.5 9-4.5" />
              <path d="m3 17 9 4.5 9-4.5" />
            </svg>
          </button>
          <button
            v-if="showPlugins"
            id="chatPluginBtn"
            type="button"
            :class="['chat-inpicker-btn', { active: pickerOpen === 'plugin' }]"
            :title="t('plugin_config_tip')"
            :aria-label="t('plugin_config_tip')"
            @click="togglePicker('plugin')"
          >
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <path d="M10 3a2 2 0 0 1 2 2v1h2a2 2 0 0 1 2 2v2h1a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-1v2a2 2 0 0 1-2 2h-2v1a2 2 0 0 1-4 0v-1H8a2 2 0 0 1-2-2v-2H5a2 2 0 0 1 0-4h1V8a2 2 0 0 1 2-2h2V5a2 2 0 0 1 2-2Z" />
            </svg>
            <span v-if="selectedPlugins.length" class="cv__plugin-count">{{ selectedPlugins.length }}</span>
          </button>
          <button v-if="!streaming" type="button" class="cv__send" :title="t('send')" :aria-label="t('send')" :disabled="!canSend" @click="sendChatStream">
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M22 2 11 13m11-11-7 20-4-9-9-4z" /></svg>
          </button>
          <button
            v-else
            class="bt bt-p chat-stop-btn"
            :disabled="stopping"
            @click="stopChatStream"
          >
            {{ t('stop') }}
          </button>
        </div>
        <div v-if="showWelcome" class="cv__suggestions">
          <button v-for="prompt in welcomePrompts" :key="prompt" type="button" @click="useWelcomePrompt(prompt)">
            {{ t('workbench.' + prompt) }}
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 7h10v10M7 17 17 7" /></svg>
          </button>
        </div>
        <p v-if="showWelcome" class="cv__notice">{{ t('workbench.notice') }}</p>
      </div>
    </div>

    <!-- ═══ 引擎选择浮层 ═══ -->
    <Teleport to="body">
      <!-- 不用全屏遮罩：它 inset:0 会把触发按钮自身的点击吃掉，
           变成「先关闭、没弹出」，观感是没反应。
           改成 document 捕获阶段监听：点浮层和触发按钮以外的地方才关。 -->
      <div v-if="pickerOpen" class="chat-picker-anchor">
        <div v-if="pickerOpen === 'model'" class="chat-picker-pop cv__pop show" :style="pickerStyle">
          <div class="cv__pop-label">{{ t('engine_label') }}</div>
          <div class="cv__pop-list">
            <div v-if="!backendsLoaded" class="cv__pop-hint">{{ tc('loading') }}</div>
            <div v-else-if="backendsError && !backends.length" class="cv__pop-hint">{{ t('engines_load_failed') }}<span v-if="enginesFailReason">（{{ reasonLabel(enginesFailReason) }}）</span></div>
            <div v-else-if="!backends.length" class="cv__pop-hint">{{ t('no_engines') }}</div>
            <div
              v-for="b in backends"
              :key="(b.engine_uid || b.runtime_id || '') + (b.name || '')"
              :class="['chat-picker-item', { active: isBackendActive(b), 'chat-picker-item--disabled': b.disabled }]"
              @click="saveModelConfig(b)"
            >
              <span class="cv__pop-name">{{ localEngineDisplayName(b.display_name || b.name) }}</span>
              <!-- I4（#3396 收尾）：离线/失联引擎灰显 + 状态徽标，当前选中项也如实展示（不静默） -->
              <span v-if="b.disabled" class="cv__pop-offline">{{ engineStatusText(b) }}</span>
              <span v-if="isBackendActive(b)" class="cv__pop-cur">
                {{ t('current_engine') }}
                <svg
                  width="14"
                  height="14"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="3"
                >
                  <polyline points="20 6 9 17 4 12" />
                </svg>
              </span>
            </div>
          </div>
        </div>
        <div
          v-else-if="showPlugins && pickerOpen === 'plugin'"
          class="chat-picker-pop cv__pop show"
          :style="pickerStyle"
        >
          <div class="cv__pop-label">{{ t('plugin_label') }}</div>
          <label class="cv__pop-search">
            <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" /></svg>
            <input v-model="pluginSearch" type="text" :placeholder="t('plugin.search_placeholder')" />
          </label>
          <div class="cv__pop-list">
            <div v-if="pluginLoading" class="cv__pop-hint">{{ tc('loading') }}</div>
            <div v-else-if="!hasVisiblePlugins" class="cv__pop-hint">
              {{ pluginSearch.trim() ? t('plugin.no_match') : t('plugin.no_installed') }}
            </div>
            <template v-for="g in filteredPluginGroups" :key="g.key">
              <template v-if="g.items.length">
                <div class="cv__pop-group">{{ t('plugin.group_' + g.key) }}</div>
                <div
                  v-for="p in g.items"
                  :key="g.key + ':' + p.name"
                  :class="['chat-picker-item', { active: selectedPlugins.includes(p.name) }]"
                  @click="togglePlugin(p.name)"
                >
                  <span class="cv__pop-name">{{ p.display_name || p.name }}</span>
                  <span v-if="p.version" class="cv__pop-meta">v{{ p.version }}</span>
                  <span :class="['cv__pop-tag', { 'cv__pop-tag--inst': p._source === 'installed' }]">
                    {{ p._source === 'installed' ? t('plugin.source_installed') : t('plugin.source_market') }}
                  </span>
                  <svg v-if="selectedPlugins.includes(p.name)" class="cv__pop-check" viewBox="0 0 24 24" aria-hidden="true">
                    <polyline points="20 6 9 17 4 12" />
                  </svg>
                </div>
              </template>
            </template>
          </div>
          <div v-if="selectedPlugins.length" class="cv__pop-footer">
            <label class="cv__pop-default">
              <input type="checkbox" :checked="saveAsDefault" @change="onToggleDefault" />
              {{ t('plugin.set_default') }}
            </label>
            <button type="button" class="cv__pop-clear" @click="clearPlugins">{{ t('plugin.clear') }}</button>
          </div>
        </div>
        <div v-else-if="pickerOpen === 'skill'" class="chat-picker-pop cv__pop show" :style="pickerStyle">
          <div class="cv__pop-label">{{ t('skill_label') }}</div>
          <div class="cv__pop-tabs">
            <button
              v-for="s in SKILL_SCOPES"
              :key="s"
              type="button"
              :class="['cv__pop-tab', { active: skillScope === s }]"
              @click="switchSkillScope(s)"
            >
              {{ scopeLabel(s) }}
            </button>
          </div>
          <div class="cv__pop-list">
            <div v-if="skillLoading" class="cv__pop-hint">{{ tc('loading') }}</div>
            <div v-else-if="!skillItems.length && skillScope !== 'official'" class="cv__pop-hint">
              {{ skillScope === 'repo' ? t('skill.no_repo_skill') : t('skill.no_personal_skill') }}
            </div>
            <div
              v-if="skillScope === 'official'"
              :class="['chat-picker-item', { active: !configData.skill_id }]"
              @click="saveSkillConfig(0)"
            >
              <span class="cv__pop-name">{{ t('skill.default_official') }}</span>
              <svg v-if="!configData.skill_id" class="cv__pop-check" viewBox="0 0 24 24" aria-hidden="true">
                <polyline points="20 6 9 17 4 12" />
              </svg>
            </div>
            <div
              v-for="s in skillItems"
              :key="s.id"
              :class="['chat-picker-item', { active: String(s.id) === String(configData.skill_id) }]"
              @click="saveSkillConfig(s.id)"
            >
              <span class="cv__pop-name">{{ s.display_name || s.name }}</span>
              <svg v-if="String(s.id) === String(configData.skill_id)" class="cv__pop-check" viewBox="0 0 24 24" aria-hidden="true">
                <polyline points="20 6 9 17 4 12" />
              </svg>
            </div>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ 会话删除确认气泡 ═══ -->
    <Teleport to="body">
      <div v-if="delPopover.open" class="chat-del-overlay" @click.self="closeDelPopover">
        <div class="chat-del-pop cv__delpop" :class="{ show: delPopover.show }" :style="delPopover.pos">
          <div class="chat-del-title">{{ t('conversation.delete_confirm') }}</div>
          <div class="chat-del-btns">
            <button class="chat-del-cancel" @click="closeDelPopover">{{ tc2('cancel') }}</button>
            <button class="chat-del-ok" @click="doDeleteConv">{{ tc2('confirm') }}</button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ 飞书扫码配置弹窗 ═══ -->
    <Teleport to="body">
      <div v-if="onboard.open" class="cv__onboard-mask" @click.self="cancelOnboard">
        <div class="cv__onboard">
          <div class="cv__onboard-hdr">
            <b>{{ t('onboard.modal_title') }}</b>
            <span class="cv__onboard-x" @click="cancelOnboard">✕</span>
          </div>
          <div class="cv__onboard-body">
            <template v-if="onboard.status === 'pending'">{{
              t('onboard.generating_qr')
            }}</template>
            <template v-else-if="onboard.status === 'waiting_confirm' && onboard.qrUrl">
              <div class="cv__qr-wrap"><div :id="'onboardQr' + uid" class="cv__qr"></div></div>
              <div class="cv__onboard-t">{{ t('onboard.step1_scan') }}</div>
              <div class="cv__onboard-t3">{{ t('onboard.step2_confirm') }}</div>
              <div :id="'onboardCountdown' + uid" class="cv__onboard-pk">
                {{ t('onboard.waiting_confirm') }}
              </div>
              <div class="cv__onboard-warn">{{ t('onboard.close_warning') }}</div>
            </template>
            <template v-else-if="onboard.status === 'connected'">
              <div class="cv__onboard-big">✅</div>
              <div class="cv__onboard-t">{{ t('onboard.success_title') }}</div>
              <div class="cv__onboard-t2">
                App ID: <span class="cv__mono">{{ onboard.appId || '' }}</span>
              </div>
              <div class="cv__onboard-t2">{{ t('onboard.secret_saved') }}</div>
              <div class="cv__onboard-pk">{{ t('onboard.bot_connected') }}</div>
              <button class="bt bt-p bt-s cv__onboard-btn" @click="closeOnboardModal(true)">
                {{ t('onboard.close') }}
              </button>
            </template>
            <template v-else-if="onboard.status === 'failed'">
              <div class="cv__onboard-big">❌</div>
              <div class="cv__onboard-r">{{ t('onboard.failed_title') }}</div>
              <div class="cv__onboard-t2">{{ onboardErrorMsg }}</div>
              <div class="cv__onboard-btns">
                <button class="bt bt-o bt-s" @click="restartOnboard">
                  {{ t('onboard.rescan') }}
                </button>
                <button class="bt bt-p bt-s" @click="closeOnboardModal()">
                  {{ t('onboard.cancel') }}
                </button>
              </div>
            </template>
            <template v-else>{{ t('onboard.generating_qr') }}</template>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, onBeforeUnmount, nextTick, watch } from 'vue'
import { pluginsEnabled } from '@/lib/features'
import TinyLoadingTip from '@/components/ui/TinyLoadingTip.vue'

import { ONBOARD_POLL_MS } from '@/lib/onboard.js'
import { POPOVER_READY_DELAY_MS } from '@/lib/constants.js'

const G = globalThis
const uid = Math.random().toString(36).slice(2, 8)
// Issue #3395：插件市场前端入口开关（服务端注入 window.__FEATURES__，默认开）
const showPlugins = pluginsEnabled()

// ── I18N（chat.* 命名空间；规避 t(key) 返回 key 本身的陷阱）──
function t(key, params) {
  const full = 'chat.' + key
  const v = G.I18N.t(full, params)
  return v && v !== full ? v : DEFAULTS[key] || key
}
function localEngineDisplayName(name) {
  const raw = String(name || '')
  if (G.I18N.getLang() !== 'en' || !raw) return raw
  const direct = t('direct')
  const m = /^(.*?)[（(]([^（）()]+?)\s+直连[）)]\s*$/.exec(raw)
  if (m) return m[1] + ' (' + m[2].trim() + ' ' + direct + ')'
  return raw.replace(/直连/g, direct)
}
function tc(key) {
  const full = 'common.' + key
  const v = G.I18N.t(full)
  return v && v !== full
    ? v
    : key === 'loading'
      ? '加载中...'
      : key === 'cancel'
        ? '取消'
        : key === 'confirm'
          ? '确认'
          : key
}
function tc2(key) {
  const v = G.I18N.t('common.' + key)
  return v && v !== 'common.' + key ? v : key
}
const DEFAULTS = {
  'no_engines': '暂无可用执行引擎：请先在「Workers 设备」页接入引擎',
  'engines_load_failed': '引擎列表加载失败，请重试',
  'engine_fail_reason.query_failed': '引擎查询失败',
  'engine_fail_reason.runtime_domain_unavailable': '引擎服务不可用',
  'header.title': 'Chat Agent',
  placeholder: '输入消息，Enter 发送，Shift+Enter 换行',
  send: '发送',
  stop: '停止',
  stopped: '已停止',
  'stop_failed': '停止失败: {msg}',
  back_to_bottom: '回到底部',
  upload_image: '上传图片',
  upload_video: '上传视频',
  upload_file: '上传文件',
  video_tooltip: '上传视频（≤50MB）',
  file_tooltip: '上传文件（.xlsx/.xlsm/.csv/.txt/.md/.json，≤5MB）',
  remove_image: '移除图片',
  remove_file: '移除文件',
  engine_config_tip: '切换引擎',
  engine_label: '引擎',
  skill_label: '技能',
  skill_config_tip: '切换技能',
  'skill.default_official': '默认官方技能（自动匹配）',
  'skill.select_required': '请选择技能',
  'skill.no_repo_skill': '该仓库暂无专属技能',
  'skill.no_personal_skill': '暂无个人技能',
  plugin_label: '插件',
  plugin_config_tip: '选择插件',
  'plugin.install_guide': '所选包含未安装插件，请先在插件市场安装',
  'plugin.search_placeholder': '搜索插件',
  'plugin.no_match': '没有匹配的插件',
  'plugin.no_installed': '暂无可用插件',
  'plugin.source_installed': '已安装',
  'plugin.source_market': '市场',
  'plugin.group_installed': '已安装',
  'plugin.group_official': '官方',
  'plugin.group_repo': '仓库',
  'plugin.group_user': '个人',
  'plugin.set_default': '设为默认',
  'plugin.clear': '清除',
  current_engine: '当前',
  // D1: i18n 兜底——与 locales/{zh,en}/chat.json 平齐
  'chat_unavailable_guide_issue_label': 'Issue #{{number}}',
  // I4（#3396 收尾）：离线引擎状态文案兜底（与 locales/{zh,en}/chat.json 平齐）
  'engine.unavailable': '该引擎当前不可用，请选择在线引擎',
  'engine.status_offline': '已离线',
  'engine.status_recently_lost': '已失联',
  'engine.status_about_to_gc': '已失联（即将回收）',
  'conversation.new': '＋ 新会话',
  'conversation.default_title': '新会话',
  'conversation.empty_hint': '暂无会话',
  'conversation.start_hint': '选择或创建一个会话开始',
  'conversation.start_new': '开始新的对话',
  'conversation.delete_confirm': '删除此会话？',
  'conversation.deleted': '已删除',
  'conversation.issue_deleted_hint': '该 Issue 会话已删除，可新建会话继续',
  'conversation.create_conv_failed': '创建会话失败',
  'conversation.create_failed': '创建会话失败',
  'conversation.delete_failed': '删除失败',
  no_reply: '（无回复）',
  load_failed: '加载失败',
  'config.saved': '已保存',
  'config.save_failed': '保存失败',
  // Issue #442：撤回
  'recall.action': '撤回',
  'recall.confirm': '撤回会删除该消息，并停止 agent 的执行',
  'recall.hint': '消息已撤回',
  'recall.re_edit': '重新编辑',
  'recall.failed': '撤回失败: {msg}',
  image_max_reached: '最多 {max} 张图片',
  image_max_exceeded: '最多 {max} 张图片，超出部分已忽略',
  image_too_large: '图片/视频过大',
  'onboard.modal_title': '扫码配置飞书机器人',
  'onboard.generating_qr': '正在生成二维码...',
  'onboard.step1_scan': '1. 用飞书扫码',
  'onboard.step2_confirm': '2. 在飞书中确认授权',
  'onboard.waiting_confirm': '等待确认...',
  'onboard.close_warning': '关闭窗口将取消本次配置',
  'onboard.success_title': '配置成功',
  'onboard.secret_saved': 'App Secret 已安全保存',
  'onboard.bot_connected': '机器人已连接',
  'onboard.close': '完成',
  'onboard.failed_title': '配置失败',
  'onboard.rescan': '重新扫码',
  'onboard.cancel': '取消',
  'onboard.qr_expired': '二维码已过期',
  'onboard.error_access_denied': '授权被拒绝',
  'onboard.error_unknown': '未知错误',
  'onboard.confirm_close': '本次扫码配置尚未完成，关闭将取消配置，确认关闭？',
  'onboard.confirm_restart':
    '当前已有飞书机器人正在配置中，是否放弃并重新开始配置？（旧配置不会保存）',
  'onboard.confirm_rebind':
    '当前已绑定飞书机器人（{appId}）。更换后将使旧配置失效且不可恢复，确认继续扫码换绑？',
  'onboard.start_failed': '启动配置失败',
  'onboard.waiting_countdown': '等待确认（{time}）',
}

// ── 老壳共享工具 ──
function fmtLocalTime(utcStr) {
  return G.window.fmtLocalTime ? G.window.fmtLocalTime(utcStr) : String(utcStr || '')
}
// Issue #6427：跨天由日期分隔线区分，按本地日取 created_at。
// 缺 created_at（流式占位/旧数据）返回空串，模板据此不渲染，不补造日期。
function localTimeOf(m) {
  const formatted = String(fmtLocalTime(m && m.created_at) || '')
  const match = formatted.match(/^(\d{4}-\d{2}-\d{2}) \d{2}:\d{2}:\d{2}$/)
  return match ? { day: match[1] } : { day: '' }
}
// CS4-25（架构守护 round-1）：流式 chunk 只改末位 agent 气泡的 _html，原
// computed 每次把全部行 Object.assign 重建一遍，历史消息多时每 chunk 都是
// 全量重建。这里按「消息引用」做行缓存：引用未变的行直接复用上一次的行对象，
// 只有新增/替换（引用变化）才重算该行；末位行（流式气泡所在）不做拷贝、
// 直接用源对象并就地补展示字段，让模板对 _html 的依赖落在响应式消息上，
// chunk 到达只重渲染该行，不触发整表重建。非末位行保持拷贝语义不变。
function rowExtras(list, i) {
  const times = localTimeOf(list[i])
  const prevDay = i > 0 ? localTimeOf(list[i - 1]).day : ''
  return {
    _i: i,
    day: times.day,
    showDay: !!times.day && times.day !== prevDay,
  }
}
let _messageRowCache = []
const messageRows = computed(function computeMessageRows() {
  const list = messages.value || []
  const out = new Array(list.length)
  const next = new Array(list.length)
  for (let i = 0; i < list.length; i++) {
    const hit = _messageRowCache[i]
    if (hit && hit.src === list[i]) {
      out[i] = hit.row
      next[i] = hit
      continue
    }
    const isLast = i === list.length - 1
    const row = Object.assign(isLast ? list[i] : {}, list[i], rowExtras(list, i))
    next[i] = { src: list[i], row: row }
    out[i] = row
  }
  _messageRowCache = next
  return out
})
function withCreatedAt(m, iso) {
  return Object.assign({}, m, { created_at: iso || new Date().toISOString() })
}
function pushAgentBubble(list) {
  list.push(withCreatedAt({ role: 'agent', content: '__stream__' }))
  return list.length - 1
}
function recalledMessage(cur, id) {
  return { role: 'user', id: id, recalled: true, created_at: cur && cur.created_at }
}
function vcsUrl(repoKey, path) {
  return G.window._vcsUrl ? G.window._vcsUrl(repoKey, path) : ''
}
function renderMarkdown(text) {
  return G.window.renderMarkdown ? G.window.renderMarkdown(text) : String(text || '')
}

// Issue 前缀剥离 + #N 链接化（与老 _stripIssuePrefix / linkifyIssueNumbers 等价）
function stripIssuePrefix(title) {
  // 后端标题有两种写法：「[Issue #12] 摘要」和「Issue #12 · 摘要」，
  // 两种都要剥掉，否则列表里会先出现「Issue #12」再被 meta 的「#12」重复一遍。
  const m = String(title || '').match(/^\[?Issue\s*#(\d+)\]?\s*(?:[·:：\-—]\s*)?(.*)$/i)
  return m
    ? { issueNumber: parseInt(m[1], 10), title: (m[2] || '').trim() }
    : { issueNumber: 0, title: String(title || '') }
}
function esc(s) {
  return String(s || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}
// Issue #6099：PR#/Issue# 前缀分流 + 已渲染 <a> 保护（避免嵌套 <a> 与二次改写）
function linkifyIssueNumbers(safeHtml, repoKey) {
  const html = String(safeHtml || '')
  if (!repoKey) return html
  const re = /\b(PR)\s*#(\d{1,6})\b|\b(Issue)\s*#(\d{1,6})\b|#(\d{1,6})\b/gi
  function linkifyText(text) {
    return text.replace(re, function (m, prWord, prNum, issueWord, issueNum, bareNum) {
      const num = prNum || issueNum || bareNum
      const path = prNum ? '/pull/' + num : '/issues/' + num
      const url = vcsUrl(repoKey, path)
      return url ? '<a href="' + url + '" target="_blank" rel="noopener">' + m + '</a>' : m
    })
  }
  // 按已存在的 <a>…</a> 切分：奇数段原样保留，偶数段才做链接化，保证不产生嵌套 <a>
  return html
    .split(/(<a\b[^>]*>[\s\S]*?<\/a>)/i)
    .map(function (seg, i) {
      return i % 2 === 1 ? seg : linkifyText(seg)
    })
    .join('')
}

// ── 会话状态 ──
const props = defineProps({ openConvId: { type: String, default: '' } })
const convs = ref([])
const currentConvId = ref(null)
const messages = ref([])
const bodyLoading = ref(false)
const bodyError = ref(false)
// Issue #5445：滚动跟随条件化——仅当用户位于底部时自动跟随，上滑离开底部后锁定阅读位置。
const SCROLL_BOTTOM_TOLERANCE = 32
// Policy bound (arch gate B2, Issue #5445): 32px bottom-detection tolerance is
// not a measured value. <undecided: needs measured sub-pixel/async height
// drift on target browsers to tighten; env override not applicable for compiled
// frontend constants. Tracked in docs/issue-5416/pending-values.md.>
const followBottom = ref(true)
const showScrollBottom = ref(false)
let scrollRafId = 0
let programmaticScroll = false
let programmaticScrollTimer = 0
const draft = ref('')
const hdrTitle = ref('')
const userName = G.document.getElementById('userName')?.textContent?.trim() || ''
const attachmentMenu = ref(null)
const imagePicker = ref(null)
const videoPicker = ref(null)
const filePicker = ref(null)
function openAttachment(input) {
  input?.click()
  if (attachmentMenu.value) attachmentMenu.value.open = false
}
const welcomeLogo = '/static/img/workbench-chat-logo.jpg'
const welcomePrompts = ['prompt_create', 'prompt_failures', 'prompt_loops', 'prompt_summary']
const showWelcome = computed(() => !bodyLoading.value && !bodyError.value && !messages.value.length && !streaming.value)
const canSend = computed(
  () => Boolean(draft.value.trim() || pendingImages.value.length || pendingVideo.value || pendingFiles.value.length)
)

function localDay(date) {
  return [date.getFullYear(), date.getMonth() + 1, date.getDate()].map(n => String(n).padStart(2, '0')).join('-')
}

const conversationGroups = computed(() => {
  const today = new Date()
  const yesterday = new Date(today)
  yesterday.setDate(today.getDate() - 1)
  const groups = { today: [], yesterday: [], earlier: [] }
  const todayKey = localDay(today)
  const yesterdayKey = localDay(yesterday)
  for (const conversation of convs.value) {
    const day = fmtLocalTime(conversation.created_at).slice(0, 10)
    groups[day === todayKey ? 'today' : day === yesterdayKey ? 'yesterday' : 'earlier'].push(conversation)
  }
  return Object.entries(groups).filter(([, items]) => items.length).map(([key, items]) => ({ key, items }))
})

function shortConversationTime(conversation, group) {
  const date = fmtLocalTime(conversation.created_at)
  return group === 'earlier' ? date.slice(5, 10) : date.slice(11, 16)
}

function useWelcomePrompt(prompt) {
  draft.value = t('workbench.' + prompt)
  onDraftInput()
  nextTick(() => {
    const input = G.document.getElementById('chatInput')
    if (input) {
      input.focus()
      autoResize({ target: input })
    }
  })
}

// props.openConvId 是外部导航参数：conv_id 直连 或 issue:N:repoKey
let openTarget = props.openConvId || null
let issueParam = null
if (openTarget && openTarget.startsWith('issue:')) {
  const parts = openTarget.split(':')
  if (parts.length >= 3) issueParam = { num: parts[1], repo: parts.slice(2).join(':') }
  openTarget = null
}

function currentRepo() {
  try {
    const c = G.app.currentRepo()
    return c || null
  } catch (e) {
    return null
  }
}
function repoKeyOf() {
  const c = currentRepo()
  return c ? c.repoKey || c.fullName || '' : ''
}
function convTitle(c) {
  const s = stripIssuePrefix(c.title || '')
  // 只有 Issue 号、没有摘要的会话（标题就是「Issue #12」）→ 标题直接用「Issue #12」，
  // 这时 meta 不再重复号；有摘要则标题只放摘要。
  if (s.issueNumber && !s.title) return 'Issue #' + s.issueNumber
  return s.title || (c.title ? '' : t('conversation.default_title')) || 'Issue #' + s.issueNumber
}
function convMeta(c) {
  const s = stripIssuePrefix(c.title || '')
  const issueNum = c.issue_number && c.issue_number > 0 ? c.issue_number : s.issueNumber
  const ts = fmtLocalTime(c.created_at).substring(0, 16)
  // 标题已经显示 Issue 号时不再重复
  if (issueNum > 0 && s.title) return '#' + issueNum + ' · ' + ts
  return ts
}

// ── 草稿持久化（Issue #407，sessionStorage 1h）──
const DRAFT_TTL = 3600000
function draftKey(convId) {
  return 'chatDraft_' + convId
}
function saveDraft(convId, text) {
  if (!convId) return
  try {
    if (!text) {
      G.window.sessionStorage.removeItem(draftKey(convId))
      return
    }
    G.window.sessionStorage.setItem(
      draftKey(convId),
      JSON.stringify({ text: String(text), ts: Date.now() })
    )
  } catch (e) {
    /* storage 不可用降级 */
  }
}
function restoreDraft(convId) {
  if (!convId) return null
  try {
    const raw = G.window.sessionStorage.getItem(draftKey(convId))
    if (!raw) return null
    const o = JSON.parse(raw)
    if (o && o.ts && Date.now() - o.ts > DRAFT_TTL) {
      G.window.sessionStorage.removeItem(draftKey(convId))
      return null
    }
    return o && typeof o.text === 'string' ? o.text : null
  } catch (e) {
    return null
  }
}
function clearDraft(convId) {
  if (convId) {
    try {
      G.window.sessionStorage.removeItem(draftKey(convId))
    } catch (e) {
      /* ignore：与老代码同款静默降级 */
    }
  }
}
function onDraftInput() {
  saveDraft(currentConvId.value, draft.value)
}
function onChatInput(ev) {
  autoResize(ev)
  onDraftInput()
}

// 最后会话记忆（Issue #407）
function saveLastConv(convId) {
  try {
    convId
      ? G.window.sessionStorage.setItem('chatLastConv', convId)
      : G.window.sessionStorage.removeItem('chatLastConv')
  } catch (e) {
    /* storage 不可用降级 */
  }
}
function getLastConv() {
  try {
    return G.window.sessionStorage.getItem('chatLastConv')
  } catch (e) {
    return null
  }
}

// ── 任务状态持久化（v31，sessionStorage）──
function getStoredTask(convId) {
  try {
    const s = G.window.sessionStorage.getItem('chat_task_' + convId)
    return s ? JSON.parse(s) : null
  } catch (e) {
    return null
  }
}
function setStoredTask(convId, task) {
  try {
    G.window.sessionStorage.setItem('chat_task_' + convId, JSON.stringify(task))
  } catch (e) {
    /* storage 不可用降级 */
  }
}
function clearStoredTask(convId) {
  try {
    G.window.sessionStorage.removeItem('chat_task_' + convId)
  } catch (e) {
    /* storage 不可用降级 */
  }
}

// ── 图片/视频附件（Issue #407：IndexedDB 持久化 + 编辑守卫）──
const MAX_IMAGES = 9
const MAX_VIDEO_SIZE = 50 * 1024 * 1024
// Issue #5214：chat 文件附件（至少 .xlsx），与后端 CHAT_FILE_* 白名单/上限对齐
const MAX_FILES = 5
const MAX_FILE_SIZE = 5 * 1024 * 1024
const FILE_ACCEPT_EXTS = ['xlsx', 'xlsm', 'csv', 'txt', 'md', 'json']
const fileAccept = FILE_ACCEPT_EXTS.map(ext => '.' + ext).join(',')
const pendingImages = ref([])
const pendingVideo = ref(null)
const pendingFiles = ref([])
function updateEditingGuard() {
  try {
    G.window._chatEditing =
      pendingImages.value.length > 0 || !!pendingVideo.value || pendingFiles.value.length > 0
  } catch (e) {
    /* storage 不可用降级 */
  }
}
// IndexedDB（grapeChatDB.chatImages）
const IMG_TTL = 3600000
let imgDB = null
let imgDBPromise = null
function openImgDB() {
  if (imgDB) return Promise.resolve(imgDB)
  if (imgDBPromise) return imgDBPromise
  const idb = G.window.indexedDB
  if (!idb) return Promise.resolve(null)
  imgDBPromise = new Promise(function (resolve) {
    try {
      const req = idb.open('grapeChatDB', 1)
      req.onupgradeneeded = function (e) {
        const db = e.target.result
        if (!db.objectStoreNames.contains('chatImages'))
          db.createObjectStore('chatImages', { keyPath: 'convId' })
      }
      req.onsuccess = function (e) {
        imgDB = e.target.result
        resolve(imgDB)
      }
      req.onerror = function () {
        imgDB = null
        resolve(null)
      }
    } catch (e) {
      imgDB = null
      resolve(null)
    }
  })
  return imgDBPromise
}
function saveChatImages(convId, images) {
  if (!convId) return
  openImgDB().then(function (db) {
    if (!db) return
    try {
      const store = db.transaction('chatImages', 'readwrite').objectStore('chatImages')
      if (!images || images.length === 0) store.delete(String(convId))
      else store.put({ convId: String(convId), images: images, ts: Date.now() })
    } catch (e) {
      /* ignore：与老代码同款静默降级 */
    }
  })
}
function loadChatImages(convId) {
  return openImgDB().then(function (db) {
    if (!db || !convId) return []
    return new Promise(function (resolve) {
      try {
        const req = db
          .transaction('chatImages', 'readonly')
          .objectStore('chatImages')
          .get(String(convId))
        req.onsuccess = function () {
          const rec = req.result
          if (!rec) return resolve([])
          if (rec.ts && Date.now() - rec.ts > IMG_TTL) {
            clearChatImages(convId)
            return resolve([])
          }
          resolve(rec.images && Array.isArray(rec.images) ? rec.images : [])
        }
        req.onerror = function () {
          resolve([])
        }
      } catch (e) {
        resolve([])
      }
    })
  })
}
function clearChatImages(convId) {
  if (!convId) return
  openImgDB().then(function (db) {
    if (!db) return
    try {
      db.transaction('chatImages', 'readwrite').objectStore('chatImages').delete(String(convId))
    } catch (e) {
      /* ignore：与老代码同款静默降级 */
    }
  })
}
function onImageSelect(ev) {
  const files = ev.target.files
  if (!files || !files.length) return
  const remaining = MAX_IMAGES - pendingImages.value.length
  if (remaining <= 0) {
    G.app.showToast(t('image_max_reached', { max: MAX_IMAGES }))
    ev.target.value = ''
    return
  }
  const toLoad = Math.min(files.length, remaining)
  if (files.length > remaining) G.app.showToast(t('image_max_exceeded', { max: MAX_IMAGES }))
  let loaded = 0
  for (let i = 0; i < toLoad; i++) {
    ;(function (file) {
      if (file.size > 5 * 1024 * 1024) {
        G.app.showToast(t('image_too_large') + ': ' + (file.name || ''))
        return
      }
      const reader = new FileReader()
      reader.onload = function (e) {
        pendingImages.value.push({ data: e.target.result, name: file.name || t('image_fallback') })
        loaded++
        if (loaded === toLoad || pendingImages.value.length === MAX_IMAGES) {
          saveChatImages(currentConvId.value, pendingImages.value)
          updateEditingGuard()
        }
      }
      reader.readAsDataURL(file)
    })(files[i])
  }
  ev.target.value = ''
}
function removeImage(idx) {
  pendingImages.value.splice(idx, 1)
  saveChatImages(currentConvId.value, pendingImages.value)
  updateEditingGuard()
}
function onVideoSelect(ev) {
  const files = ev.target.files
  if (!files || !files.length) return
  const file = files[0]
  if (file.size > MAX_VIDEO_SIZE) {
    G.app.showToast(t('image_too_large') + ': ' + (file.name || ''))
    ev.target.value = ''
    return
  }
  const reader = new FileReader()
  reader.onload = function (e) {
    pendingVideo.value = { data: e.target.result, name: file.name || 'video' }
    updateEditingGuard()
  }
  reader.readAsDataURL(file)
  ev.target.value = ''
}
function removeVideo() {
  pendingVideo.value = null
  updateEditingGuard()
}
function clearVideo() {
  pendingVideo.value = null
  updateEditingGuard()
}
function _fileExt(name) {
  const n = String(name || '')
  const i = n.lastIndexOf('.')
  return i >= 0 ? n.slice(i + 1).toLowerCase() : ''
}
function onFileSelect(ev) {
  const files = ev.target.files
  if (!files || !files.length) return
  const remaining = MAX_FILES - pendingFiles.value.length
  if (remaining <= 0) {
    G.app.showToast(t('file_max_reached', { max: MAX_FILES }))
    ev.target.value = ''
    return
  }
  if (files.length > remaining) G.app.showToast(t('file_max_exceeded', { max: MAX_FILES }))
  const toLoad = Math.min(files.length, remaining)
  for (let i = 0; i < toLoad; i++) {
    ;(function (file) {
      if (FILE_ACCEPT_EXTS.indexOf(_fileExt(file.name)) === -1) {
        G.app.showToast(t('file_type_unsupported') + ': ' + (file.name || ''))
        return
      }
      if (file.size > MAX_FILE_SIZE) {
        G.app.showToast(t('file_too_large') + ': ' + (file.name || ''))
        return
      }
      const reader = new FileReader()
      reader.onload = function (e) {
        pendingFiles.value.push({ data: e.target.result, name: file.name || t('file_unnamed') })
        updateEditingGuard()
      }
      reader.readAsDataURL(file)
    })(files[i])
  }
  ev.target.value = ''
}
function removeFile(idx) {
  pendingFiles.value.splice(idx, 1)
  updateEditingGuard()
}
function clearFiles() {
  pendingFiles.value = []
  updateEditingGuard()
}

// ── 会话列表 ──
function loadConversations(autoSelect) {
  const repoKey = issueParam && issueParam.repo ? issueParam.repo : openTarget ? '' : repoKeyOf()
  G.API.get('/chat/conversations' + (repoKey ? '?repo_key=' + encodeURIComponent(repoKey) : ''))
    .then(function (d) {
      convs.value = d.conversations || []
      // 首条消息创建会话后由后端自动命名，只有列表带得回来：当前会话的标题在这里补刷。
      const activeConv = convs.value.find(function (c) {
        return c.id === currentConvId.value
      })
      if (activeConv) applyHdrTitle(activeConv)
      if (!convs.value.length) {
        messages.value = []
        bodyLoading.value = false
      }
      if (autoSelect && !currentConvId.value) {
        if (issueParam) {
          G.API.post('/chat/conversations/ensure-issue', {
            repo_key: issueParam.repo,
            issue_number: parseInt(issueParam.num, 10),
          })
            .then(function (r) {
              loadConversations(false)
              if (r.conversation_id) switchConversation(r.conversation_id)
              else if (r.deleted) G.app.showToast(t('conversation.issue_deleted_hint'))
            })
            .catch(function () {
              if (convs.value.length) switchConversation(convs.value[0].id)
            })
        } else if (convs.value.length) {
          const lastConv = getLastConv()
          const target =
            openTarget &&
            convs.value.some(function (c) {
              return c.id === openTarget
            })
              ? openTarget
              : lastConv &&
                  convs.value.some(function (c) {
                    return c.id === lastConv
                  })
                ? lastConv
                : convs.value[0].id
          openTarget = null
          switchConversation(target)
        }
      }
    })
    .catch(function () {})
}
// 点「新对话」只重置界面，会话由 sendChatStream 在首条消息发出时按需创建：
// 提前建会话会让左侧列表堆满没有消息的空条目。
function newConversation() {
  if (streamAbort) { try { streamAbort.abort() } catch (e) { /* 已中止/不可中止则忽略 */ } streamAbort = null }
  streaming.value = null
  pendingStop = false
  stopping.value = false
  if (currentConvId.value) {
    saveDraft(currentConvId.value, draft.value)
    saveChatImages(currentConvId.value, pendingImages.value)
  }
  currentConvId.value = null
  draft.value = ''
  pendingImages.value = []
  clearVideo()
  clearFiles()
  messages.value = []
  hdrTitle.value = ''
  bodyLoading.value = false
  bodyError.value = false
  // Issue #5445：新会话默认处于底部并恢复跟随。
  followBottom.value = true
  showScrollBottom.value = false
}
const delPopover = reactive({ open: false, show: false, ready: false, convId: '', pos: {} })
let delPopoverReadyTimer = 0
function askDeleteConv(c, ev) {
  delPopover.convId = c.id
  delPopover.pos = {
    left: Math.min(ev.clientX, G.window.innerWidth - 240) + 'px',
    top: Math.min(ev.clientY + 8, G.window.innerHeight - 120) + 'px',
  }
  delPopover.open = true
  delPopover.show = false
  delPopover.ready = false
  clearTimeout(delPopoverReadyTimer)
  nextTick(function () {
    G.window.requestAnimationFrame(function () {
      delPopover.show = true
      delPopoverReadyTimer = setTimeout(function () {
        delPopover.ready = true
      }, POPOVER_READY_DELAY_MS)
    })
  })
}
function closeDelPopover() {
  clearTimeout(delPopoverReadyTimer)
  delPopover.open = false
  delPopover.show = false
  delPopover.ready = false
}
function doDeleteConv() {
  if (!delPopover.ready) return
  const convId = delPopover.convId
  closeDelPopover()
  clearDraft(convId)
  clearChatImages(convId)
  G.API.del('/chat/conversations/' + convId)
    .then(function () {
      if (currentConvId.value === convId) {
        currentConvId.value = null
        saveLastConv(null)
        messages.value = []
        hdrTitle.value = ''
      }
      loadConversations()
      G.app.showToast(t('conversation.deleted'))
    })
    .catch(function (e) {
      G.app.showToast(t('conversation.delete_failed') + (e.message ? ': ' + e.message : ''))
    })
}

// ── 消息渲染 ──
// ═══════════ Issue #442：消息撤回（二次确认 → 终止该轮执行 → 原文可重新编辑） ═══════════
const recallTexts = new Map() // msgId → 原文（剥离 [chat_img:] 标记，供「重新编辑」）
// 飞书/Web 双通道同一条消息可能重复下发（同 id 或同 task 的 agent 回复）→ 渲染前去重，
// 避免对话框出现两个气泡。规则：普通消息按 id 保留首条；agent 回复按 task_id 保留最新一条。
function dedupeMessages(list) {
  const out = []
  const seenId = new Set()
  ;(list || []).forEach(function (m) {
    if (!m) return
    if (m.id != null) {
      const k = String(m.id)
      if (seenId.has(k)) return
      seenId.add(k)
    }
    // Only agent messages that belong to an execution round carry a non-empty
    // task_id. Session-synced Issue comments, task assignment cards and approval
    // notices have an empty task_id (the backend normalizes NULL to ""), and
    // folding them by task_id would collapse every such message into the last
    // one, leaving a single bubble per conversation.
    if (m.role === 'agent' && m.task_id) {
      const idx = out.findIndex(function (x) {
        return x.role === 'agent' && x.task_id === m.task_id
      })
      if (idx >= 0) {
        out[idx] = m
        return
      }
    }
    out.push(m)
  })
  return out
}
function stripChatImgMarkers(content) {
  return String(content || '')
    .replace(/\[chat_img:[^\]]+\]/g, '')
    .trim()
}
// 消息列表变化时登记用户消息原文（撤回后仍能重新编辑）
watch(messages, function (list) {
  ;(list || []).forEach(function (m) {
    const id = m && parseInt(m.id, 10)
    if (!id || m.role !== 'user' || m.recalled) return
    const text = stripChatImgMarkers(m.content || '')
    if (text) recallTexts.set(id, text)
  })
  nextTick(hydrateChatImages)
})
// 当前 SSE 的 AbortController（必须先声明：switchConversation 在 setup 期间就会读它）
let streamAbort = null

function recallMessage(m, idx) {
  const id = parseInt(m && m.id, 10) || 0
  if (!id) return
  G.app.showConfirm(
    t('recall.confirm'),
    function () {
      G.API.post('/chat/messages/' + id + '/recall')
        .then(function () {
          // 原地换成撤回提示（服务端软删除，刷新后该条不再返回）
          const cur = messages.value[idx]
          if (cur && (parseInt(cur.id, 10) || 0) === id) {
            messages.value[idx] = recalledMessage(cur, id)
          }
          // 终止该轮的前端表现：中止 SSE + 移除三点占位（后端已终止任务）
          if (streamAbort) {
            streamAbort.abort()
            streamAbort = null
          }
          streaming.value = null
        })
        .catch(function (e) {
          G.app.showToast(t('recall.failed', { msg: (e && e.message) || '' }))
        })
    },
    { danger: true, confirmText: t('recall.action') }
  )
}
// 「重新编辑」：原文追加到输入框现有内容之后（不覆盖）
function reEditRecalled(m) {
  const id = parseInt(m && m.id, 10) || 0
  const text = recallTexts.get(id) || ''
  if (!text) return
  draft.value = draft.value ? draft.value + '\n' + text : text
  nextTick(function () {
    const el = G.window.document.getElementById('chatInput')
    if (el) {
      el.focus()
      if (typeof G.window._autoResizeTextarea === 'function') G.window._autoResizeTextarea(el)
    }
  })
}

const RESULT_SECTIONS = [
  { key: 'actions', label: 'result.actions' },
  { key: 'artifacts', label: 'result.artifacts' },
  { key: 'next_step', label: 'result.next_step' },
  { key: 'issue_summary', label: 'result.issue_summary' },
  { key: 'conclusion', label: 'result.conclusion' },
  { key: 'verdict', label: 'result.verdict' },
  { key: 'test_evidence', label: 'result.test_evidence' },
]
const RESULT_FIELDS = RESULT_SECTIONS.map(function (sec) {
  return sec.key
})
const AGENT_PREFIX_RE = /^\[[^\]]{1,60}\s+Agent\]\s*/i
const NEXT_STEP_LABEL_KEYS = {
  a2a_issue: 'result.action.a2a_issue',
  reply_comment: 'result.action.reply_comment',
  a2a_need_clarify: 'result.action.a2a_clarify',
  a2a_clarify: 'result.action.a2a_clarify',
  done: 'result.action.done',
  a2a_qa: 'result.action.a2a_qa',
  a2a_review: 'result.action.a2a_review',
  a2a_coding: 'result.action.a2a_coding',
  a2a_handoff: 'result.action.a2a_handoff',
}
const VERDICT_LABEL_KEYS = {
  pass: 'result.verdict_value.pass',
  fail: 'result.verdict_value.fail',
  skipped: 'result.verdict_value.skipped',
}

function resultList(value) {
  if (Array.isArray(value)) {
    return value
      .map(function (x) {
        return x == null ? '' : String(x).trim()
      })
      .filter(Boolean)
  }
  if (value == null) return []
  const text = String(value).trim()
  return text ? [text] : []
}

function localizedCodeLabel(keys, value) {
  const raw = String(value == null ? '' : value).trim()
  if (!raw) return ''
  const code = raw.toLowerCase().replace(/[\s-]+/g, '_')
  const key = keys[code]
  if (!key) return ''
  const label = t(key)
  return label === key ? '' : label
}

function nextStepLabels(value) {
  return resultList(value)
    .map(function (v) {
      return localizedCodeLabel(NEXT_STEP_LABEL_KEYS, v)
    })
    .filter(Boolean)
}

function verdictLabels(value) {
  return resultList(value)
    .map(function (v) {
      return localizedCodeLabel(VERDICT_LABEL_KEYS, v)
    })
    .filter(Boolean)
}

function evidenceLines(value) {
  if (value == null) return []
  if (typeof value !== 'object' || Array.isArray(value)) return resultList(value)
  const parts = []
  const commit = String(value.commit_sha || '').trim()
  if (commit) parts.push(t('result.evidence.commit') + ': ' + commit)
  const log = String(value.execution_log || '').trim()
  if (log) parts.push(t('result.evidence.log') + ': ' + log)
  const total = value.total != null ? value.total : value.method_count
  if (total != null) parts.push(t('result.evidence.total') + ': ' + String(total))
  if (value.added != null) parts.push(t('result.evidence.added') + ': ' + String(value.added))
  if (Array.isArray(value.categories) && value.categories.length) {
    const categories = value.categories
      .map(function (category) {
        if (!category || typeof category !== 'object') return ''
        const name = String(category.name || '').trim()
        if (!name) return ''
        const count =
          category.count != null
            ? category.count
            : Array.isArray(category.method_ids)
              ? category.method_ids.length
              : ''
        return count === '' ? name : name + ' (' + count + ')'
      })
      .filter(Boolean)
    if (categories.length) {
      parts.push(t('result.evidence.categories') + ': ' + categories.join(', '))
    }
  }
  return parts
}

function resultSectionValues(key, structured) {
  if (key === 'next_step') return nextStepLabels(structured.next_step)
  if (key === 'verdict') return verdictLabels(structured.verdict)
  if (key === 'test_evidence') return evidenceLines(structured.test_evidence)
  return resultList(structured[key])
}

function normalizeStructuredResult(obj) {
  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return null
  for (let i = 0; i < RESULT_FIELDS.length; i++) {
    if (Object.prototype.hasOwnProperty.call(obj, RESULT_FIELDS[i])) return obj
  }
  return null
}

function parseStructuredContent(raw) {
  let text = String(raw || '').trim()
  if (!text) return null
  text = text.replace(AGENT_PREFIX_RE, '').trim()
  text = text.replace(/^```[a-zA-Z0-9_-]*\s*/, '').replace(/```\s*$/, '').trim()
  if (text.charCodeAt(0) !== 123) return null
  const start = text.indexOf(String.fromCharCode(123))
  const end = text.lastIndexOf(String.fromCharCode(125))
  if (end > start) text = text.slice(start, end + 1)
  try {
    return normalizeStructuredResult(JSON.parse(text))
  } catch (e) {
    return null
  }
}

function parseStructuredResult(m) {
  if (!m) return null
  const stored = m.structured_result
  if (stored && typeof stored === 'object') return normalizeStructuredResult(stored)
  if (typeof stored === 'string' && stored.trim()) {
    try {
      return normalizeStructuredResult(JSON.parse(stored))
    } catch (e) {
      void e
    }
  }
  if (m.role === 'user') return null
  return parseStructuredContent(m.content || '')
}

function structuredSummaryText(m, structured) {
  const content = String((m && m.content) || '').trim()
  const prefixMatch = content.match(AGENT_PREFIX_RE)
  const prefix = prefixMatch ? prefixMatch[0] : ''
  const stripped = content.replace(AGENT_PREFIX_RE, '').trim()
  const isRawJson = stripped.charCodeAt(0) === 123 && parseStructuredContent(content) !== null
  if (content && !isRawJson) return content
  const separatorKey = t('result.list_separator')
  const separator = separatorKey && separatorKey !== 'result.list_separator' ? separatorKey : ', '
  const candidates = [
    structured.conclusion,
    structured.issue_summary,
    resultList(structured.actions).join(separator),
    resultList(structured.artifacts).join(separator),
    verdictLabels(structured.verdict).join(separator),
    evidenceLines(structured.test_evidence).join(separator),
  ]
  for (let i = 0; i < candidates.length; i++) {
    const value = candidates[i] == null ? '' : String(candidates[i]).trim()
    if (value) return prefix + value
  }
  return ''
}

function renderStructuredFields(structured) {
  const blocks = []
  RESULT_SECTIONS.forEach(function (sec) {
    const values = resultSectionValues(sec.key, structured)
    if (!values.length) return
    const lines = values
      .map(function (v) {
        return '<div class="cv__result-value">' + esc(v) + '</div>'
      })
      .join('')
    blocks.push(
      '<div class="cv__result-field"><div class="cv__result-label">' +
        esc(t(sec.label)) +
        '</div>' +
        lines +
        '</div>'
    )
  })
  if (!blocks.length) return ''
  return (
    '<details class="cv__result-fields"><summary>' +
    esc(t('result.details')) +
    '</summary>' +
    blocks.join('') +
    '</details>'
  )
}

function replaceChatImages(html) {
  return String(html || '').replace(/\[chat_img:([^\]]+)\]/g, function (match, url) {
    return (
      '<img class="chat-img" data-chat-img="' +
      esc(url) +
      '" alt="" style="max-width:140px;max-height:140px;border-radius:6px;margin-top:4px;display:inline-block;cursor:pointer">'
    )
  })
}

function renderStructuredMessage(m) {
  const structured = parseStructuredResult(m)
  if (!structured) return replaceChatImages(renderMarkdown((m && m.content) || ''))
  const summary = structuredSummaryText(m, structured)
  const fieldsHtml = renderStructuredFields(structured)
  return replaceChatImages((summary ? renderMarkdown(summary) : '') + fieldsHtml)
}

function renderResultText(text, structured) {
  return renderStructuredMessage({ role: 'agent', content: text, structured_result: structured || null })
}

function renderStreamText(text) {
  const stripped = String(text || '').replace(AGENT_PREFIX_RE, '').trim()
  if (stripped.charCodeAt(0) === 123 && !parseStructuredContent(text)) return ''
  return renderResultText(text)
}

function renderMsg(m) {
  const repoKey = (convMeta2.value && convMeta2.value.repo_key) || ''
  // 流式转正气泡带 _html（SSE 阶段渲染好的 markdown），优先使用
  if (m._html) return linkifyIssueNumbers(m._html, repoKey)
  let rendered = renderStructuredMessage(m)
  // Issue #7346：刷新后已停止的回复仍带「已停止」标记（generate_status=4）
  if (m.role === 'agent' && Number(m.generate_status) === 4) {
    rendered += '<div class="chat-stopped-hint">' + esc(t('stopped')) + '</div>'
  }
  return linkifyIssueNumbers(rendered, repoKey)
}
const chatImgObjectUrls = new Map()
const chatImgPending = new Map()
let chatImgGeneration = 0

function isChatImageUrl(url) {
  if (typeof url !== 'string') return false
  if (!/^\/api\/chat\/image\/[A-Za-z0-9_-]+\/[A-Za-z0-9_-]+\.(png|jpg|jpeg)$/.test(url)) return false
  try {
    const parsed = new URL(url, G.window.location.origin)
    return parsed.origin === G.window.location.origin && parsed.pathname === url
  } catch (e) {
    return false
  }
}

function chatImgFetch(url, thumb) {
  if (!isChatImageUrl(url)) return Promise.reject(new Error('invalid chat image url'))
  const sep = url.indexOf('?') >= 0 ? '&' : '?'
  const target = thumb ? url + sep + 'thumb=1' : url
  return G.API.ensureTokenValid().then(function (token) {
    const headers = {}
    if (token) headers.Authorization = 'Bearer ' + token
    return fetch(target, { headers: headers })
  }).then(function (resp) {
    if (!resp.ok) throw new Error('chat image ' + resp.status)
    return resp.blob()
  })
}

function getChatImgObjectUrl(url, thumb) {
  const key = (thumb ? 't:' : 'o:') + url
  if (chatImgObjectUrls.has(key)) return Promise.resolve(chatImgObjectUrls.get(key))
  if (chatImgPending.has(key)) return chatImgPending.get(key)
  const gen = chatImgGeneration
  const pending = chatImgFetch(url, thumb).then(function (blob) {
    if (gen !== chatImgGeneration) {
      if (chatImgPending.get(key) === pending) chatImgPending.delete(key)
      throw new Error('chat image request superseded')
    }
    const objectUrl = URL.createObjectURL(blob)
    chatImgObjectUrls.set(key, objectUrl)
    if (chatImgPending.get(key) === pending) chatImgPending.delete(key)
    return objectUrl
  }).catch(function (e) {
    if (chatImgPending.get(key) === pending) chatImgPending.delete(key)
    throw e
  })
  chatImgPending.set(key, pending)
  return pending
}

function revokeChatImgUrls() {
  chatImgGeneration += 1
  chatImgObjectUrls.forEach(function (objectUrl) {
    try {
      URL.revokeObjectURL(objectUrl)
    } catch (e) {
      /* ignore */
    }
  })
  chatImgObjectUrls.clear()
  chatImgPending.clear()
}

function hydrateChatImages() {
  const root = G.document.getElementById('chatBody')
  if (!root) return
  const imgs = root.querySelectorAll('img[data-chat-img]')
  for (let i = 0; i < imgs.length; i++) {
    const img = imgs[i]
    const url = img.getAttribute('data-chat-img')
    if (!url || img.dataset.chatImgState) continue
    img.dataset.chatImgState = 'loading'
    getChatImgObjectUrl(url, true)
      .then(function (objectUrl) {
        if (img.getAttribute('data-chat-img') !== url) return
        img.src = objectUrl
        img.dataset.chatImgState = 'loaded'
      })
      .catch(function () {
        if (img.getAttribute('data-chat-img') !== url) return
        img.dataset.chatImgState = 'error'
      })
  }
}

function openChatImage(url) {
  if (!url) return
  const win = G.window.open('', '_blank')
  if (win) win.opener = null
  getChatImgObjectUrl(url, false)
    .then(function (objectUrl) {
      if (win && !win.closed) win.location.href = objectUrl
      else G.window.open(objectUrl, '_blank')
    })
    .catch(function () {
      if (win && !win.closed) win.close()
      G.app.showToast(t('load_failed'))
    })
}

function onChatBodyClick(ev) {
  const target = ev.target
  const img = target && target.closest ? target.closest('img[data-chat-img]') : null
  if (!img) return
  ev.preventDefault()
  openChatImage(img.getAttribute('data-chat-img'))
}

const convMeta2 = ref(null)

function msgTime(m) {
  const date = m && m.created_at ? fmtLocalTime(m.created_at) : ''
  return date.length >= 16 ? date.slice(11, 16) : ''
}

// 头部标题唯一来源：会话元信息（列表项与详情同形状）。首条消息创建会话时只有列表有
// 这条元信息，抽成独立入口才能让头部在发送后立刻有标题，而不是切走再切回才出现。
function applyHdrTitle(conv) {
  const titleBase = conv.title || 'Personal Assistant'
  const stripped = stripIssuePrefix(titleBase)
  const issueNumber = conv.conv_type === 'task' && conv.issue_number ? conv.issue_number : 0
  if (issueNumber) {
    const url = vcsUrl(conv.repo_key || '', '/issues/' + issueNumber)
    // 编号只由前缀链接承担。剥不出名称时（旧会话标题就是「Issue #N」）不能回填 titleBase，
    // 否则同一个 Issue 编号在头部渲染成两个相同链接。
    const name = stripped.title || ''
    let html =
      '<a class="cv__hdr-issue" href="' +
      url +
      '" target="_blank" rel="noopener">Issue #' +
      issueNumber +
      '</a>'
    if (name) {
      html +=
        '<span class="cv__hdr-sep" aria-hidden="true">·</span>' +
        '<span class="cv__hdr-name">' +
        linkifyIssueNumbers(esc(name), conv.repo_key || '') +
        '</span>'
    }
    hdrTitle.value = html
    return
  }
  hdrTitle.value = linkifyIssueNumbers(esc(stripped.title || titleBase), conv.repo_key || '')
}

function switchConversation(convId) {
  if (currentConvId.value !== convId) {
    revokeChatImgUrls()
    // 切会话即中止上一个会话的 SSE：不中止会白占连接与定时器（事件已被 isOwnerConv 丢弃）；
    // 任务态留在 storedTask，切回时由 resume 逻辑重新订阅。
    if (streamAbort) { try { streamAbort.abort() } catch (e) { /* 已中止/不可中止则忽略 */ } streamAbort = null }
    streaming.value = null
    pendingStop = false
    stopping.value = false
    if (currentConvId.value) saveDraft(currentConvId.value, draft.value)
    draft.value = ''
    if (currentConvId.value) saveChatImages(currentConvId.value, pendingImages.value)
    pendingImages.value = []
    clearVideo()
    clearFiles()
  }
  currentConvId.value = convId
  saveLastConv(convId)
  loadConversations()
  bodyLoading.value = true
  bodyError.value = false
  G.API.get('/chat/messages/' + convId)
    .then(function (d) {
      if (currentConvId.value !== convId) return
      const msgs = d.messages || []
      const conv = d.conversation || {}
      convMeta2.value = conv
      applyHdrTitle(conv)
      messages.value = dedupeMessages(msgs)
      bodyLoading.value = false
      // Issue #5445：首次进入 / 切换会话强制定位最新消息（突破条件跟随）。
      nextTick(function () {
        scrollBody(true)
      })
      // v31: 最后一条 user 消息带 task_id → 检查运行中任务并 SSE 重连
      const lastMsg = msgs[msgs.length - 1]
      if (lastMsg && lastMsg.role === 'user' && lastMsg.task_id) {
        const hasAgentReply = msgs.some(function (m) {
          return m.role === 'agent' && m.task_id === lastMsg.task_id
        })
        G.API.get('/chat/task/' + lastMsg.task_id + '/status')
          .then(function (st) {
            if (st.status === 'running' && !hasAgentReply) {
              if (currentConvId.value !== convId) return
              // 复用上次的气泡 id，并记录任务态供切回后恢复流式。
              const _stored = getStoredTask(convId)
              const elId = (_stored && _stored.el_id) || 't' + Date.now()
              setStoredTask(convId, {
                task_id: lastMsg.task_id,
                conv_id: convId,
                el_id: elId,
                status: 'running',
              })
              if (!streaming.value) streaming.value = {}
              startStream(lastMsg.task_id, convId)
            } else if (st.status === 'done' || st.status === 'error' || hasAgentReply) {
              if (hasAgentReply) clearStoredTask(convId)
              else {
                G.API.get('/chat/messages/' + convId).then(function (d2) {
                  messages.value = dedupeMessages(d2.messages || [])
                  loadConversations()
                })
                clearStoredTask(convId)
              }
            } else {
              clearStoredTask(convId)
            }
          })
          .catch(function () {
            clearStoredTask(convId)
          })
      }
      // 草稿回填
      const _draft = restoreDraft(convId)
      if (_draft) draft.value = _draft
      // 图片附件回填（守卫防竞态）
      loadChatImages(convId).then(function (imgs) {
        if (currentConvId.value !== convId) return
        if (imgs && imgs.length > 0) pendingImages.value = imgs.slice(0, MAX_IMAGES)
        updateEditingGuard()
      })
    })
    .catch(function () {
      if (currentConvId.value !== convId) return
      bodyLoading.value = false
      bodyError.value = true
    })
}
// Issue #5445：底部判定（阈值容差），流式渲染存在亚像素/异步高度变化，用容差更稳定。
function isNearBottom(el) {
  if (!el) return true
  return el.scrollHeight - el.scrollTop - el.clientHeight <= SCROLL_BOTTOM_TOLERANCE
}
function updateFollowState() {
  const el = document.getElementById('chatBody')
  if (!el) return
  const near = isNearBottom(el)
  // 平滑回底动画期间位置会短暂离开底部：到达底部或超时后再结算，避免按钮闪动。
  if (programmaticScroll) {
    if (!near) return
    programmaticScroll = false
    if (programmaticScrollTimer) {
      clearTimeout(programmaticScrollTimer)
      programmaticScrollTimer = 0
    }
  }
  followBottom.value = near
  showScrollBottom.value = !near
}
function onBodyScroll() {
  if (scrollRafId) return
  scrollRafId = G.window.requestAnimationFrame(function () {
    scrollRafId = 0
    updateFollowState()
  })
}
// force=true：首次进入 / 切换会话 / 主动发送，强制定位最新消息并恢复跟随。
function scrollBody(force) {
  const el = document.getElementById('chatBody')
  if (!el) return
  if (force) {
    followBottom.value = true
    showScrollBottom.value = false
  } else if (!followBottom.value) {
    return
  }
  el.scrollTop = el.scrollHeight
}
// 「回到底部」浮层按钮：平滑回底并恢复自动跟随。
function scrollToBottom() {
  const el = document.getElementById('chatBody')
  if (!el) return
  followBottom.value = true
  showScrollBottom.value = false
  programmaticScroll = true
  if (typeof el.scrollTo === 'function') {
    el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' })
  } else {
    el.scrollTop = el.scrollHeight
  }
  if (programmaticScrollTimer) clearTimeout(programmaticScrollTimer)
// Policy bound (arch gate B2, Issue #5445): 1000ms programmatic-scroll settle
// window is not a measured value. <undecided: needs measured smooth-scroll
// settle duration on target browsers; env override not applicable for compiled
// frontend constants. Tracked in docs/issue-5416/pending-values.md.>
  programmaticScrollTimer = setTimeout(function () {
    programmaticScrollTimer = 0
    programmaticScroll = false
    updateFollowState()
  }, 1000)
}
function autoResize(ev) {
  const el = ev && ev.target
  if (!el) return
  el.style.height = 'auto'
  el.style.height = Math.min(el.scrollHeight, 120) + 'px'
}

// ── 发送 + SSE 流式（v31 submit/stream 分离）──
const streaming = ref(null) // {taskId?: string}
const stopping = ref(false)
let pendingStop = false // submit 在途（无 task_id）时的停止意图，task_id 一到即补发取消
function sendChatStream() {
  // Issue #7346：生成中按钮已切换为停止，键盘 Enter 不得绕开入口再发一轮
  if (streaming.value) return
  const text = (draft.value || '').trim()
  if (!text && pendingImages.value.length === 0 && !pendingVideo.value && pendingFiles.value.length === 0)
    return
  if (!currentConvId.value) {
    G.API.post('/chat/conversations', currentRepo() ? { repo_key: repoKeyOf() } : {})
      .then(function (d) {
        currentConvId.value = d.conversation_id
        saveLastConv(d.conversation_id)
        loadConversations()
        doSend()
      })
      .catch(function (e) {
        G.app.showToast(t('conversation.create_conv_failed', { msg: e.message }))
      })
    return
  }
  doSend()
}
function doSend() {
  const msg = (draft.value || '').trim()
  const imgs = pendingImages.value.slice()
  const vid = pendingVideo.value ? pendingVideo.value.data : ''
  const files = pendingFiles.value.slice()
  if (!msg && imgs.length === 0 && !vid && files.length === 0) return
  const convId = currentConvId.value
  draft.value = ''
  clearDraft(convId)
  pendingImages.value = []
  clearVideo()
  clearFiles()
  // 用户消息立即上屏
  const userMsg = withCreatedAt({ role: 'user', content: msg })
  messages.value.push(userMsg)
  // 流式占位
  const tid = 't' + Date.now()
  streaming.value = {}
  // Issue #5445：用户主动发送时强制回底并恢复跟随（发送动作即表达关注最新消息）。
  nextTick(function () {
    scrollBody(true)
  })
  const hasMedia = imgs.length > 0 || !!vid || files.length > 0
  // plugins=会话默认插件名数组，随消息提交后由后端注入 C2 能力清单
  const submitBody = {
    message: msg || t(files.length ? 'analyze_files_prompt' : 'analyze_images_prompt'),
    repo_key: repoKeyOf(),
    conversation_id: convId,
    image_data:
      imgs.length > 0
        ? JSON.stringify(
            imgs.map(function (i) {
              return i.data
            })
          )
        : '',
    video_data: vid || '',
    // Issue #5214：文件附件（[{name, data}]，与后端 file_data 契约一致）
    file_data:
      files.length > 0
        ? JSON.stringify(
            files.map(function (f) {
              return { name: f.name, data: f.data }
            })
          )
        : '',
  }
  // 始终显式携带 plugins：空数组表示本条消息不带插件。省略该键时后端按会话默认回退，
  // 用户「本条取消全部」会被静默反转。
  if (showPlugins) submitBody.plugins = selectedPlugins.value.slice()
  G.API.post('/chat/submit', submitBody, hasMedia ? 120000 : undefined)
    .then(function (r) {
      const cid = r.conversation_id || convId
      // 未勾「设为会话默认」的选择只对本次消息生效，发送后回到会话默认
      if (showPlugins && !saveAsDefault.value) selectedPlugins.value = defaultPlugins.value.slice()
      // 未安装插件软引用引导（缺失仅告警，不阻塞）
      const missing = (r && r.plugin_warnings) || []
      if (missing.length) G.app.showToast(t('plugin.install_guide') + ': ' + missing.join(', '))
      // Issue #6840：task 会话回复在 Issue 待澄清时等价 clarify，直接回执不再起流。
      if (r.status === 'clarified') {
        finishStream(renderMarkdown(r.reply || t('clarified_sent')), cid)
        clearStoredTask(cid)
        loadConversations()
        return
      }
      if (r.status === 'error') {
        finishStream(renderMarkdown((r.error || t('no_reply')) + engineErrorGuide(r)), cid)
        clearStoredTask(cid)
        loadConversations()
        return
      }
      setStoredTask(cid, { task_id: r.task_id, conv_id: cid, el_id: tid, status: 'running' })
      if (currentConvId.value !== cid) return
      startStream(r.task_id, cid)
    })
    .catch(function (e) {
      pendingStop = false
      stopping.value = false
      finishStream(renderMarkdown((e && e.message) || t('request_failed')), convId)
      if (convId && currentConvId.value === convId && !draft.value) {
        draft.value = msg
        saveDraft(convId, msg)
      }
    })
}
function engineErrorGuide(r) {
  if (!r || !r.engine_guide) return ''
  const conv = convMeta2.value || {}
  const guide = t('chat_unavailable_guide')
  if (conv.conv_type === 'task' && conv.issue_number && conv.repo_key) {
    const url = vcsUrl(conv.repo_key, '/issues/' + conv.issue_number)
    const issueLabel = t('chat_unavailable_guide_issue_label', { number: conv.issue_number })
    return '\n\n' + guide + ' [' + issueLabel + '](' + url + ')'
  }
  return '\n\n' + guide
}

// Issue #6009：按服务端透传的稳定错误类别渲染专属提示（额度/上游超时/流式网络中断）。
function modelErrorText(d) {
  const code = (d && (d.error_code || d.category)) || ''
  const keyMap = {
    quota_exhausted: 'model_error.quota',
    upstream_timeout: 'model_error.timeout',
    stream_network: 'model_error.network',
  }
  const key = keyMap[code]
  if (!key) return (d && d.text) || ''
  let msg = t(key)
  const extras = []
  if (d.upstream_status) extras.push(t('model_error.upstream_status', { code: d.upstream_status }))
  if (d.elapsed_ms != null) extras.push(t('model_error.elapsed', { sec: (Number(d.elapsed_ms) / 1000).toFixed(1) }))
  if (extras.length) msg += ' ' + extras.join('，')
  return msg
}

function finishStream(html, convId) {
  // 流式气泡转正：追加为普通 agent 消息（submit 失败/立即错误路径）
  // convId 给了且已切走 → 不写 UI（否则 A 会话的失败气泡会追加到 B 会话列表）
  if (convId && currentConvId.value !== convId) return
  if (streaming.value) {
    pushAgentBubble(messages.value)
    const last = messages.value[messages.value.length - 1]
    last._html = html
    streaming.value = null
    pendingStop = false
    stopping.value = false
  }
}
// Issue #7346：用户停止 → 定格已输出内容并标注「已停止」。服务端 cancelled 事件携带的
// 落库文本优先（跨主控/重连后本地没有正文），否则回退本地流式累积。
function stoppedBubbleHtml(serverText, localText) {
  const text = serverText || localText || ''
  return (
    (text ? renderResultText(text) : '') +
    '<div class="chat-stopped-hint">' + esc(t('stopped')) + '</div>'
  )
}
// Issue #7346：停止当前一轮生成（不删除消息）。cancelled SSE 负责定格气泡。
async function stopChatStream() {
  if (stopping.value) return
  const task = currentConvId.value ? getStoredTask(currentConvId.value) : null
  const taskId = (streaming.value && streaming.value.taskId) || (task && task.task_id)
  if (!taskId) {
    // submit 尚未返回 task_id（在途窗口）：记下停止意图，startStream 拿到 id 后立即取消
    if (streaming.value) {
      pendingStop = true
      stopping.value = true
    }
    return
  }
  stopping.value = true
  try {
    await G.API.post('/chat/tasks/' + taskId + '/cancel')
  } catch (e) {
    G.app.showToast(t('stop_failed', { msg: (e && e.message) || '' }))
  } finally {
    stopping.value = false
  }
}
async function startStream(taskId, convId) {
  if (streamAbort) {
    streamAbort.abort()
    streamAbort = null
  }
  if (streaming.value) streaming.value.taskId = taskId
  if (pendingStop) {
    // 在途窗口的停止意图：task_id 一到手就补发取消
    pendingStop = false
    stopping.value = false
    stopChatStream()
  }
  const ac = new AbortController()
  streamAbort = ac
  // 归属会话：切走后 SSE 仍在吐事件（后端继续执行），必须丢弃，否则思考日志/正文
  // 会写进「当前」会话的消息列表——用户在 B 会话看到 A 会话的思考滚动。
  const isOwnerConv = () => currentConvId.value === convId
  let finalText = ''
  try {
    const token = (await G.API.ensureTokenValid()) || ''
    const resp = await fetch('/api/chat/task/' + taskId + '/stream', {
      headers: { Authorization: 'Bearer ' + token },
      signal: ac.signal,
    })
    if (!resp.ok || !resp.body) {
      finishStream(tc('error') || '错误', convId)
      clearStoredTask(convId)
      return
    }
    const reader = resp.body.getReader()
    const dec = new TextDecoder()
    let buf = ''
    // 单气泡流式：一个 agent 气泡，_html 随 chunk 更新（不重复 push）
    let bubbleIdx = -1
    function upsertBubble(html) {
      if (bubbleIdx < 0) {
        bubbleIdx = pushAgentBubble(messages.value)
      }
      messages.value[bubbleIdx]._html = html
    }
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      buf += dec.decode(value, { stream: true })
      const lines = buf.split('\n')
      buf = lines.pop() || ''
      lines.forEach(function (line) {
        if (!line.startsWith('data: ')) return
        if (!isOwnerConv()) return   // 已切到别的会话：丢弃事件，不写 UI
        try {
          const d = JSON.parse(line.substring(6))
          if (d.type === 'done') {
            finalText = d.text || finalText
            const doneContent = d.text || (d.structured_result ? '' : finalText)
            upsertBubble(renderResultText(doneContent, d.structured_result) || t('no_reply'))
            streaming.value = null
          } else if (d.type === 'cancelled') {
            // Issue #7346：撤回（cause=recall）删除该轮回复，不追加「已停止」标记；
            // 停止（cause=stop）定格已输出内容并标注。撤回先于 abort 到达也不误显示。
            if (d.cause !== 'recall') {
              // 优先用服务端 cancelled 携带的落库文本（跨主控/重连无本地累积）
              upsertBubble(stoppedBubbleHtml(d.text, finalText))
            }
            streaming.value = null
            stopping.value = false
            pendingStop = false
          } else if (d.type === 'error') {
            upsertBubble(renderMarkdown(modelErrorText(d)) || t('no_reply'))
            streaming.value = null
          } else if (d.type === 'text' && d.text) {
            finalText += d.text
            upsertBubble(renderStreamText(finalText))
          } else if (d.text && streaming.value) {
            // 中间步骤 → ticker + dots 动画
            const prefix = d.type === 'step_start' ? '▸ ' : d.type === 'step_finish' ? '✓ ' : ''
            streaming.value.stepText = prefix + d.text
          }
        } catch (e) {
          /* ignore：与老代码同款静默降级 */
        }
      })
      if (!isOwnerConv()) { try { ac.abort() } catch (e) { /* 已中止/不可中止则忽略 */ } break }
      nextTick(scrollBody)
    }
    // SSE 结束仍无 done（异常断流）→ 保留任务态供切回恢复
    if (isOwnerConv() && streaming.value) streaming.value = null
    clearStoredTask(convId)
    if (isOwnerConv()) loadConversations()
  } catch (e) {
    if (e && e.name === 'AbortError') return
    // 连接断开 → 后端继续执行，保留任务态供切回恢复
    if (streaming.value && isOwnerConv()) streaming.value = null
  }
}

// ── 引擎/技能选择 ──
const pickerOpen = ref(null)
const configData = ref({})
const selectedEngine = computed(function () {
  return (configData.value && configData.value.selectedEngine) || {}
})
// 完整身份只用于 title 与选择浮层；按钮本体走 enginePrimary/engineQualifier 的主副表达
const engineLabel = computed(function () {
  const sel = selectedEngine.value
  return localEngineDisplayName(sel.display_name || sel.name || '')
})
// 本机直连主名是引擎类型，远端主名是实例名（后端 name 已按此口径精简）
const enginePrimary = computed(function () {
  const sel = selectedEngine.value || {}
  return localEngineDisplayName(sel.name || engineLabel.value || '')
})
// 副文本从后端已格式化的 display_name 取限定身份：本机形态「引擎（设备 直连）」取括号内，
// 远端形态「实例 · 引擎」取中点末段；设备与连接词之间的末段空格统一换成中点节奏
const engineQualifier = computed(function () {
  const sel = selectedEngine.value || {}
  const full = localEngineDisplayName(sel.display_name || '')
  const paren = /[（(]([^（）()]+)[）)]\s*$/.exec(full)
  if (paren) return paren[1].replace(/\s+(?=\S+$)/, ' · ')
  const i = full.lastIndexOf(' · ')
  return i >= 0 ? full.slice(i + 3) : ''
})
const engineTitle = computed(function () {
  const tip = t('engine_config_tip')
  return engineLabel.value ? engineLabel.value + ' · ' + tip : tip
})
const engineAriaLabel = computed(function () {
  const tip = t('engine_config_tip')
  return engineLabel.value ? tip + '：' + engineLabel.value : tip
})
const backends = ref([])
// Issue: chat engine picker showed "loading..." forever when the engine list
// legitimately came back empty (pure-scheduler deployment with no engines at
// all). Track request completion separately from list emptiness.
const backendsLoaded = ref(false)
// Issue #3857 (PR #2865 QA F1): "query failed" must not look like "no engines".
// Backend sets engines_degraded=true when the runtime-domain read fails; the
// picker then shows a retry hint instead of misleading "register a worker".
const backendsError = ref(false)
// QA round-4 O2: expose the structured reason code alongside the failure hint
// so the field has a consumer (diagnostics in the picker, not just API surface).
const enginesFailReason = ref('')
// QA round-7 O1：reason 标签走 i18n（chat.engine_fail_reason.*，zh/en 双语包），
// t() 自带 DEFAULTS 中文首屏兜底——en 界面不再显示中文诊断。
function reasonLabel(code) {
  return t('engine_fail_reason.' + code) || code
}
// ── 选择浮层：引擎 / 技能 / 插件共用同一套定位与开合 ──
const PICKER_BTN_IDS = { model: 'chatModelBtn', skill: 'chatSkillBtn', plugin: 'chatPluginBtn' }
const SKILL_SCOPES = ['official', 'repo', 'user']
const skillScope = ref('official')
const skillItems = ref([])
const skillLoading = ref(false)
function scopeLabel(scope) {
  const key = 'chat.scope_short.' + (scope === 'official' ? 'global' : scope)
  const v = G.I18N.t(key)
  return v && v !== key ? v : scope === 'official' ? '全局' : scope === 'repo' ? '仓库' : '个人'
}
function switchSkillScope(scope) {
  skillScope.value = scope
  loadSkillItems()
}
// 技能是会话级配置：选中即 PUT /chat/config，不随单条消息提交
function loadSkillItems() {
  skillLoading.value = true
  const repo = repoKeyOf()
  let qs = '?scope=' + skillScope.value
  if (repo) qs += '&repo=' + encodeURIComponent(repo)
  G.API.get('/skills' + qs)
    .then(function (data) {
      skillItems.value = (data.skills || []).filter(function (s) {
        return s.agent_type === 'chat'
      })
      skillLoading.value = false
    })
    .catch(function () {
      skillItems.value = []
      skillLoading.value = false
    })
}
function saveSkillConfig(skillId) {
  if (skillScope.value !== 'official' && !skillId) {
    G.app.showToast(t('skill.select_required'))
    return
  }
  const repo = currentRepo()
  const qs = repo ? '?repo=' + encodeURIComponent(repo.fullName) : ''
  G.API.put('/chat/config' + qs, { skill_id: skillId })
    .then(function () {
      G.app.showToast(t('config.saved'))
      if (configData.value) configData.value.skill_id = skillId
    })
    .catch(function (e) {
      G.app.showToast(t('config.save_failed') + (e.message ? ': ' + e.message : ''))
    })
    .finally(closePicker)
}
const pickerStyle = ref({})
function positionPicker() {
  const btnId = PICKER_BTN_IDS[pickerOpen.value]
  const btn = btnId ? G.document.getElementById(btnId) : null
  if (!btn) return
  const r = btn.getBoundingClientRect()
  const W = 300
  const vw = G.window.innerWidth || 0
  const vh = G.window.innerHeight || 0
  // 贴按钮上方弹出：left 夹到视口内，bottom 以「按钮顶 - 10px」为基线
  pickerStyle.value = {
    left: Math.max(12, Math.min(r.left, vw - W - 12)) + 'px',
    bottom: Math.max(12, vh - r.top + 10) + 'px',
    maxHeight: Math.max(160, Math.min(360, r.top - 24)) + 'px',
  }
}
function onPickerResize() {
  if (pickerOpen.value) positionPicker()
}
function togglePicker(type) {
  pickerOpen.value = pickerOpen.value === type ? null : type
  if (pickerOpen.value === 'skill') loadSkillItems()
  if (pickerOpen.value === 'plugin') loadPluginItems()
  // PR #2865 QA round-3 O2：失败态给重试入口——重开引擎浮层时若上次取数失败，
  // 重新拉一次 /chat/config（此前用户只能刷新整页）。
  // QA round-4 O1：重取前复位 loaded/error，让重试期间回到 loading 分支，
  // 用户能看到「重试已发起」而非一直停在旧失败文案。
  if (pickerOpen.value === 'model' && backendsError.value) {
    backendsLoaded.value = false
    backendsError.value = false
    loadConfigData()
  }
  if (pickerOpen.value) nextTick(positionPicker)
}
// 点浮层与触发按钮之外的地方关闭（捕获阶段，不阻挡按钮自身事件）
function onPickerDocClick(ev) {
  const t = ev.target
  const inside = t && typeof t.closest === 'function'
  if (attachmentMenu.value && attachmentMenu.value.open && !(inside && t.closest('.cv__attachments'))) {
    attachmentMenu.value.open = false
  }
  if (!pickerOpen.value) return
  if (!inside) return
  if (t.closest('.chat-picker-pop')) return
  if (t.closest('#chatModelBtn') || t.closest('#chatSkillBtn') || t.closest('#chatPluginBtn')) return
  closePicker()
}

function closePicker() {
  pickerOpen.value = null
}
function isBackendActive(b) {
  // I1（#3396 收尾，方案 A）：uid 是唯一稳定选中键（D11 口径，后端 #868 T10 双读），
  // runtime_id 仅为旧数据兜底；名字兜底分支删除——同实例多引擎会并列高亮并静默串台。
  const d = configData.value || {}
  const sel = d.selectedEngine || {}
  const selUid = String(sel.engine_uid || '').toLowerCase()
  const uid = String(b.engine_uid || '').toLowerCase()
  if (selUid) return !!uid && uid === selUid
  const selRid = parseInt(sel.runtime_id || 0, 10)
  const rid = parseInt(b.runtime_id || 0, 10)
  return selRid > 0 && rid === selRid
}
function engineStatusText(b) {
  // I4：状态文案走 i18n；未映射的状态原样透出（t() 缺 key 时返回 key 本身，此处退回原始状态码）
  const s = String(b.status || 'offline').toLowerCase()
  const k = 'engine.status_' + s
  const v = t(k)
  return v === k ? s : v
}
function loadConfigData() {
  const repo = currentRepo()
  const qs = repo ? '?repo=' + encodeURIComponent(repo.fullName) : ''
  G.API.get('/chat/config' + qs)
    .then(function (d) {
      configData.value = d
      backends.value = d._backends || []
      // Issue #5462：会话默认插件回显，发送时随消息提交
      defaultPlugins.value = Array.isArray(d.plugins) ? d.plugins.slice() : []
      // 用户还没在本轮会话里改过选择时，消息级选择跟随会话默认
      if (!selectedPlugins.value.length) {
        selectedPlugins.value = defaultPlugins.value.slice()
        saveAsDefault.value = defaultPlugins.value.length > 0
      }
      skillScope.value =
        d.skill_scope === 'repo' ? 'repo' : d.skill_scope === 'user' ? 'user' : 'official'
      backendsLoaded.value = true
      backendsError.value = !!d.engines_degraded
      enginesFailReason.value = String(d.engines_unavailable_reason || '')
    })
    .catch(function () {
      // PR #2865 QA O1: request failure must not leave the picker stuck on
      // "loading..." — mark as loaded with an explicit error state.
      // QA round-6 Optional: also clear the stale reason code from the previous
      // degraded response so it is not appended to this new failure.
      backendsLoaded.value = true
      backendsError.value = true
      enginesFailReason.value = ''
    })
}

// ── 插件：选择对单条消息生效，勾「设为默认」才写回服务端会话默认 ──
const defaultPlugins = ref([])
const pluginItems = ref([])
const pluginLoading = ref(false)
const selectedPlugins = ref([])
const pluginSearch = ref('')
const saveAsDefault = ref(false)
const PLUGIN_GROUPS = ['installed', 'official', 'repo', 'user']

function pluginListEquals(a, b) {
  const x = (a || []).slice().sort()
  const y = (b || []).slice().sort()
  return x.length === y.length && x.every(function (v, i) { return v === y[i] })
}
function pluginMarketUrl() {
  const repo = repoKeyOf()
  let qs = '?page=1&page_size=100'
  if (repo) qs += '&repo=' + encodeURIComponent(repo)
  return '/plugins' + qs
}
function pluginConfigQs() {
  const repo = currentRepo()
  return repo ? '?repo=' + encodeURIComponent(repo.fullName) : ''
}
function pluginGroupOf(p) {
  if (p._source === 'installed') return 'installed'
  if (p.scope === 'official' || p.scope === 'repo' || p.scope === 'user') return p.scope
  return 'installed'
}
const filteredPluginGroups = computed(function () {
  const q = pluginSearch.value.trim().toLowerCase()
  const buckets = { installed: [], official: [], repo: [], user: [] }
  ;(pluginItems.value || []).forEach(function (p) {
    if (!p || !p.name) return
    const hay = ((p.name || '') + ' ' + (p.display_name || '') + ' ' + (p.description || '')).toLowerCase()
    if (q && hay.indexOf(q) < 0) return
    buckets[pluginGroupOf(p)].push(p)
  })
  return PLUGIN_GROUPS.map(function (k) {
    return { key: k, items: buckets[k] }
  })
})
const hasVisiblePlugins = computed(function () {
  return filteredPluginGroups.value.some(function (g) { return g.items.length > 0 })
})

// 双源合并：已安装列表为骨架（带 version 与来源徽标），市场列表补齐缺失条目；
// 按 name 去重且已安装优先，市场补充项标注 _source='market'
function mergePluginItems(installed, market) {
  const out = (installed || []).map(function (p) {
    return Object.assign({}, p, { _source: 'installed' })
  })
  const names = {}
  out.forEach(function (p) {
    names[p.name] = true
  })
  ;(market || []).forEach(function (p) {
    if (p && p.name && !names[p.name]) {
      out.push(Object.assign({}, p, { _source: 'market' }))
      names[p.name] = true
    }
  })
  return out
}

function loadPluginItems() {
  if (!showPlugins) return
  pluginLoading.value = true
  G.API.get('/plugins/installed')
    .then(function (inst) {
      const installed = (inst && inst.plugins) || []
      // 市场列表补齐骨架（注册表未就绪时已安装列表可能为空）；带 repo 参数使仓库组随当前仓库过滤
      G.API.get(pluginMarketUrl())
        .then(function (mkt) {
          pluginItems.value = mergePluginItems(installed, (mkt && mkt.plugins) || [])
          pluginLoading.value = false
        })
        .catch(function () {
          pluginItems.value = mergePluginItems(installed, [])
          pluginLoading.value = false
        })
    })
    .catch(function () {
      // 已安装清单不可用 → 退到市场全量，来源徽标标出「市场」，用户仍可挑选
      G.API.get(pluginMarketUrl())
        .then(function (d) {
          pluginItems.value = mergePluginItems([], (d && d.plugins) || [])
          pluginLoading.value = false
        })
        .catch(function () {
          pluginItems.value = []
          pluginLoading.value = false
        })
    })
}
function togglePlugin(name) {
  const i = selectedPlugins.value.indexOf(name)
  if (i >= 0) selectedPlugins.value.splice(i, 1)
  else selectedPlugins.value.push(name)
  // 选择已回到持久化默认 → 本次不再是一次性覆盖
  saveAsDefault.value =
    defaultPlugins.value.length > 0 && pluginListEquals(selectedPlugins.value, defaultPlugins.value)
}
function clearPlugins() {
  selectedPlugins.value = []
  if (saveAsDefault.value) {
    saveAsDefault.value = false
    persistDefaultPlugins([])
  }
}
function persistDefaultPlugins(plugins) {
  return G.API.put('/chat/config' + pluginConfigQs(), { plugins: plugins.slice() })
    .then(function () {
      defaultPlugins.value = plugins.slice()
      G.app.showToast(t('config.saved'))
    })
    .catch(function (e) {
      G.app.showToast(t('config.save_failed') + (e.message ? ': ' + e.message : ''))
    })
}
function onToggleDefault(ev) {
  const checked = !!(ev && ev.target && ev.target.checked)
  saveAsDefault.value = checked
  persistDefaultPlugins(checked ? selectedPlugins.value.slice() : [])
}

function saveModelConfig(b) {
  // I4（#3396 收尾）：离线/失联引擎不可选——前端短路，不再把失败延后到发消息
  if (b.disabled) {
    G.app.showToast(t('engine.unavailable'))
    return
  }
  const repo = currentRepo()
  const qs = repo ? '?repo=' + encodeURIComponent(repo.fullName) : ''
  // I1（方案 A，对齐后端 #868 T10 uid 优先口径）：engine_uid 优先提交，runtime_id 兜底旧数据
  const body = { backend: b.name }
  if (b.engine_uid) body.engine_uid = b.engine_uid
  if (b.runtime_id) body.runtime_id = parseInt(b.runtime_id, 10)
  G.API.put('/chat/config' + qs, body)
    .then(function () {
      G.app.showToast(t('config.saved'))
      loadConfigData()
    })
    .catch(function (e) {
      G.app.showToast(t('config.save_failed') + (e.message ? ': ' + e.message : ''))
    })
    .finally(closePicker)
}

// ── 飞书扫码配置（复用组件：Chat/VOD）──
const onboard = reactive({ open: false, status: 'pending', qrUrl: '', appId: '', error: '' })
let onboardTimer = null
let onboardTaskId = null
let onboardExpireAt = 0
let onboardQrRendered = false
let onboardBotType = 'chat_bot'
let onboardRepoKey = ''
let countdownTimer = null
const onboardErrorMsg = computed(function () {
  const s = String(onboard.error || '')
  if (s.includes('access_denied')) return t('onboard.error_access_denied')
  if (s.includes('expired') || s.includes('timeout')) return t('onboard.qr_expired')
  if (s.includes('已被')) return s
  return s || t('onboard.error_unknown')
})
function startFeishuOnboard(botType, repoKey, skipRebindCheck) {
  onboardBotType = botType || 'chat_bot'
  onboardRepoKey = repoKey || ''
  if (!skipRebindCheck) {
    G.API.get('/chat/config')
      .then(function (cfg) {
        const existing = (cfg && cfg.im && cfg.im.feishu && cfg.im.feishu.app_id) || ''
        if (existing) {
          G.app.showConfirm(
            t('onboard.confirm_rebind', { appId: existing }),
            function () {
              startFeishuOnboard(onboardBotType, onboardRepoKey, true)
            },
            { danger: true }
          )
          return
        }
        doStartOnboard()
      })
      .catch(function () {
        doStartOnboard()
      })
    return
  }
  doStartOnboard()
  function doStartOnboard() {
    const body = { bot_type: onboardBotType }
    if (onboardRepoKey) body.repo_key = onboardRepoKey
    G.API.post('/feishu/onboard/start', body)
      .then(function (d) {
        onboardTaskId = d.task_id
        onboard.open = true
        onboard.status = 'pending'
        onboardQrRendered = false
        pollOnboardStatus()
      })
      .catch(function (e) {
        if (e && e.status === 409) {
          const oldTaskId = (e.detail && e.detail.task_id) || ''
          G.app.showConfirm(
            t('onboard.confirm_restart'),
            function () {
              if (oldTaskId) {
                G.API.post('/feishu/onboard/cancel', { task_id: oldTaskId }).finally(function () {
                  startFeishuOnboard(onboardBotType, onboardRepoKey, true)
                })
              } else startFeishuOnboard(onboardBotType, onboardRepoKey, true)
            },
            { danger: true }
          )
        } else {
          G.app.showToast(t('onboard.start_failed') + (e.message ? ': ' + e.message : ''))
        }
      })
  }
}
function pollOnboardStatus() {
  if (onboardTimer) clearInterval(onboardTimer)
  onboardTimer = setInterval(async function () {
    if (!onboardTaskId) {
      clearInterval(onboardTimer)
      onboardTimer = null
      return
    }
    try {
      const d = await G.API.get('/feishu/onboard/status?task_id=' + onboardTaskId)
      onboard.status = d.status
      onboard.appId = d.app_id || onboard.appId
      onboard.error = d.error || ''
      if (d.status === 'waiting_confirm' && d.qr_url && !onboardQrRendered) {
        onboardQrRendered = true
        onboard.qrUrl = d.qr_url
        onboardExpireAt = d.expire_in ? Date.now() + d.expire_in * 1000 : 0
        nextTick(function () {
          const el = document.getElementById('onboardQr' + uid)
          if (el && G.window.QRCode)
            new G.window.QRCode(el, { text: d.qr_url, width: 200, height: 200 })
          startCountdown()
        })
      }
      if (d.status === 'connected' || d.status === 'failed') {
        clearInterval(onboardTimer)
        onboardTimer = null
      }
    } catch (e) {
      clearInterval(onboardTimer)
      onboardTimer = null
    }
  }, ONBOARD_POLL_MS)
}
function stopOnboardPoll() {
  if (onboardTimer) {
    clearInterval(onboardTimer)
    onboardTimer = null
  }
}
function startCountdown() {
  if (countdownTimer) clearInterval(countdownTimer)
  countdownTimer = setInterval(function () {
    const el = document.getElementById('onboardCountdown' + uid)
    if (!el || !onboardExpireAt) {
      clearInterval(countdownTimer)
      countdownTimer = null
      return
    }
    const remain = Math.max(0, Math.round((onboardExpireAt - Date.now()) / 1000))
    if (remain <= 0) {
      el.textContent = t('onboard.qr_expired')
      clearInterval(countdownTimer)
      countdownTimer = null
      return
    }
    const mm = String(Math.floor(remain / 60)).padStart(2, '0')
    const ss = String(remain % 60).padStart(2, '0')
    el.textContent = t('onboard.waiting_countdown', { time: mm + ':' + ss })
  }, 1000)
}
function restartOnboard() {
  const botType = onboardBotType || 'chat_bot'
  const repoKey = onboardRepoKey || ''
  onboardTaskId = null
  onboardExpireAt = 0
  onboardQrRendered = false
  onboard.status = 'pending'
  onboard.qrUrl = ''
  startFeishuOnboard(botType, repoKey)
}
function cancelOnboard() {
  if (onboardTaskId) {
    G.app.showConfirm(
      t('onboard.confirm_close'),
      function () {
        if (onboardTaskId)
          G.API.post('/feishu/onboard/cancel', { task_id: onboardTaskId }).catch(function () {})
        closeOnboardModal()
      },
      { danger: true }
    )
    return
  }
  closeOnboardModal()
}
function closeOnboardModal(refresh) {
  onboardTaskId = null
  onboardExpireAt = 0
  onboardQrRendered = false
  onboard.open = false
  onboard.status = 'pending'
  onboard.qrUrl = ''
  if (onboardTimer) {
    clearInterval(onboardTimer)
    onboardTimer = null
  }
  if (countdownTimer) {
    clearInterval(countdownTimer)
    countdownTimer = null
  }
  if (refresh) {
    // 按当前所处页面刷新对应数据源（im-channel 页 / VOD 页 / chat 页）
    if (
      G.window._currentView === 'im-channel' &&
      typeof G.window.loadImChannelConfig === 'function'
    ) {
      G.window.loadImChannelConfig()
    } else if (onboardBotType === 'vod_bot' && typeof G.window.refreshVodOnboard === 'function') {
      G.window.refreshVodOnboard()
    } else {
      loadConfigData()
    }
  }
}

// ── app.js nav 契约 ──
// app.js nav('chat', param) 调 renderChat(param)；离开 chat 页时 app.js 直接 abort window._chatStreamAbort
G.window.resumeChatTask = function () {
  // 切回 Chat 页恢复活跃查询（app.js nav('chat') 后 setTimeout 调用）
  if (!currentConvId.value) return
  const task = getStoredTask(currentConvId.value)
  if (task && task.task_id) {
    G.API.get('/chat/task/' + task.task_id + '/status')
      .then(function (st) {
        if (st.status === 'running') {
          G.API.get('/chat/messages/' + currentConvId.value)
            .then(function (d2) {
              const msgs2 = d2.messages || []
              const hasAgent = msgs2.some(function (m) {
                return m.role === 'agent' && m.task_id === task.task_id
              })
              if (hasAgent) {
                clearStoredTask(currentConvId.value)
                messages.value = msgs2
                loadConversations()
                return
              }
              if (!streaming.value) {
                streaming.value = {}
                startStream(task.task_id, currentConvId.value)
              }
            })
            .catch(function () {
              if (!streaming.value) {
                streaming.value = {}
                startStream(task.task_id, currentConvId.value)
              }
            })
        } else {
          clearStoredTask(currentConvId.value)
          G.API.get('/chat/messages/' + currentConvId.value)
            .then(function (d) {
              messages.value = d.messages || []
              loadConversations()
            })
            .catch(function () {})
        }
      })
      .catch(function () {})
  } else {
    G.API.get('/chat/messages/' + currentConvId.value)
      .then(function (d) {
        const msgs = d.messages || []
        const lastMsg = msgs[msgs.length - 1]
        if (lastMsg && lastMsg.role === 'user' && lastMsg.task_id) {
          setStoredTask(currentConvId.value, {
            task_id: lastMsg.task_id,
            conv_id: currentConvId.value,
            status: 'running',
          })
          G.window.resumeChatTask()
        }
      })
      .catch(function () {})
  }
}
// app.js 离开 chat 页调用 _stopOnboardPoll / abort _chatStreamAbort（模块级变量在 Vue 域内，导出同名句柄）
G.window._stopOnboardPoll = stopOnboardPoll
try {
  G.window._chatStreamAbort = null
} catch (e) {
  /* ignore：与老代码同款静默降级 */
}
// 让 app.js 的 abort 语句能触达本实例的 AbortController：
// app.js 引用的是 window._chatStreamAbort，我们同步一个 setter 桥
let _lastAbortRef = null
// 同步 streamAbort 引用到 window._chatStreamAbort（app.js 离开 chat 页时 abort 它）
function syncAbortBridge() {
  if (streamAbort !== _lastAbortRef) {
    _lastAbortRef = streamAbort
    G.window._chatStreamAbort = streamAbort
  }
}

onBeforeUnmount(function () {
  G.window.removeEventListener('resize', onPickerResize)
  G.document.removeEventListener('click', onPickerDocClick, true)
  const chatBodyEl = document.getElementById('chatBody')
  if (chatBodyEl) {
    chatBodyEl.removeEventListener('scroll', onBodyScroll)
    chatBodyEl.removeEventListener('click', onChatBodyClick)
  }
  revokeChatImgUrls()
  if (scrollRafId) {
    G.window.cancelAnimationFrame(scrollRafId)
    scrollRafId = 0
  }
  if (programmaticScrollTimer) {
    clearTimeout(programmaticScrollTimer)
    programmaticScrollTimer = 0
  }
  stopOnboardPoll()
  if (countdownTimer) clearInterval(countdownTimer)
  clearTimeout(delPopoverReadyTimer)
  if (streamAbort) streamAbort.abort()
  syncAbortBridge()
  try {
    G.window._chatEditing = false
  } catch (e) {
    /* storage 不可用降级 */
  }
})

onMounted(function () {
  G.window._currentView = 'chat'
  loadConversations(true)
  loadConfigData()
  G.window.addEventListener('resize', onPickerResize)
  G.document.addEventListener('click', onPickerDocClick, true)
  // Issue #5445：监听消息容器滚动，维护底部判定与「回到底部」按钮显隐。
  const chatBodyEl = document.getElementById('chatBody')
  if (chatBodyEl) {
    chatBodyEl.addEventListener('scroll', onBodyScroll, { passive: true })
    chatBodyEl.addEventListener('click', onChatBodyClick)
  }
  nextTick(hydrateChatImages)
})
</script>

<style scoped>
.cv {
  min-height: 100%;
}
/* 「已停止」标记由 v-html 注入（无 data-v），须经 :deep() 才能命中 scoped 样式。 */
.msg :deep(.chat-stopped-hint) {
  margin-top: 6px;
  color: var(--t3);
  font-size: 12px;
}
.bt.bt-p.chat-stop-btn {
  background: var(--danger, #c0392b);
  color: #fff;
}
.cv__wrap {
  height: calc(100vh - 96px);
}
.cv__newbar {
  padding: 10px 12px;
  border-bottom: 1px solid var(--b);
}
.cv__newbtn {
  width: 100%;
}
.cv__active {
  background: var(--b);
}
.cv__emptylist {
  padding: 20px;
  text-align: center;
  color: var(--t3);
  font-size: 12px;
}
.cv__loading {
  text-align: center;
  color: var(--t3);
  padding: 60px 20px;
}
.cv__starthint {
  text-align: center;
  color: var(--t3);
  padding: 40px;
}
.cv__preview {
  padding: 6px 12px;
  border-top: 1px solid var(--b);
  flex-wrap: wrap;
  gap: 6px;
  display: flex;
}
.cv__pv-item {
  position: relative;
  display: inline-block;
}
.cv__pv-item img {
  width: 56px;
  height: 56px;
  border-radius: 4px;
  object-fit: cover;
  cursor: pointer;
}
.cv__pv-video {
  width: 56px;
  height: 56px;
  border-radius: 4px;
  background: var(--bg);
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
}
.cv__pv-x {
  position: absolute;
  top: -4px;
  right: -4px;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: rgba(0, 0, 0, 0.6);
  color: var(--on-accent);
  border: none;
  cursor: pointer;
  font-size: 12px;
  line-height: 18px;
  text-align: center;
  padding: 0;
}
.cv__pv-count {
  font-size: 11px;
  color: var(--t3);
  align-self: center;
}
/* 选择浮层（复用壳里 .chat-picker-* 类） */
.chat-picker-anchor {
  position: static;
  width: 0;
  height: 0;
}
.cv__pop {
  /* 定位由 positionPicker() 内联给出（贴触发按钮上方），这里只保证内容可滚动 */
  left: auto;
  right: auto;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  /* 上弹起点在按钮上方 → 缩放从底部展开 */
  transform-origin: 50% 100%;
}
.cv__pop-label {
  padding: 12px 14px 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--wb-subtle, var(--t3));
}
.cv__pop-list {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  padding: 4px 6px 6px;
}
.cv__pop-list::-webkit-scrollbar {
  width: 8px;
}
.cv__pop-list::-webkit-scrollbar-thumb {
  background: var(--wb-line, var(--b));
  border: 2px solid transparent;
  background-clip: content-box;
  border-radius: 999px;
}
.cv__pop-list::-webkit-scrollbar-track {
  background: transparent;
}
.cv__pop-hint {
  padding: 22px 16px;
  text-align: center;
  color: var(--wb-subtle, var(--t3));
  font-size: 12px;
  line-height: 1.6;
}
.cv__pop-name {
  flex: 1;
  font-size: 13px;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.cv__pop-cur {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 0 6px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 600;
  line-height: 16px;
  color: var(--wb-blue, var(--a));
  background: var(--wb-active, color-mix(in srgb, var(--a) 12%, transparent));
}
/* I4（#3396 收尾）：离线/失联引擎灰显不可选 + 右侧状态徽标 */
.chat-picker-item--disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.chat-picker-item--disabled:hover {
  background: transparent;
}
.cv__pop-offline {
  margin-left: auto;
  flex-shrink: 0;
  padding: 0 6px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 600;
  line-height: 16px;
  color: var(--c-danger);
  background: var(--c-danger-soft);
}

/* 技能作用域分段控件 */
.cv__pop-tabs {
  display: flex;
  gap: 2px;
  margin: 0 12px 8px;
  padding: 2px;
  border-radius: 8px;
  background: var(--wb-side, var(--bg));
}
.cv__pop-tab {
  flex: 1 1 0;
  padding: 5px 0;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--wb-muted, var(--t2));
  font-size: 12.5px;
  cursor: pointer;
}
.cv__pop-tab:hover {
  color: var(--wb-ink, var(--t));
}
.cv__pop-tab.active {
  background: var(--c);
  color: var(--wb-ink, var(--t));
  font-weight: 600;
  box-shadow: 0 1px 2px #0002;
}

/* 插件搜索与分组 */
.cv__pop-search {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 0 12px 8px;
  padding: 0 10px;
  height: 32px;
  border: 1px solid var(--wb-field-line, var(--b));
  border-radius: 8px;
  color: var(--wb-subtle, var(--t3));
}
.cv__pop-search:focus-within {
  border-color: var(--wb-blue, var(--a));
}
.cv__pop-search svg {
  width: 14px;
  height: 14px;
  flex: none;
  fill: none;
  stroke: currentColor;
  stroke-width: 2;
  stroke-linecap: round;
}
.cv__pop-search input {
  flex: 1 1 auto;
  min-width: 0;
  border: 0;
  outline: none;
  background: transparent;
  color: var(--wb-ink, var(--t));
  font-size: 12.5px;
}
.cv__pop-group {
  padding: 10px 8px 4px;
  font-size: 12px;
  font-weight: 500;
  color: var(--wb-subtle, var(--t3));
}
.cv__pop-meta {
  flex: none;
  font-size: 11px;
  color: var(--wb-subtle, var(--t3));
}
.cv__pop-tag {
  flex: none;
  padding: 0 6px;
  border: 0;
  border-radius: 999px;
  background: var(--wb-hover, var(--b));
  color: var(--wb-muted, var(--t2));
  font-size: 10px;
  font-weight: 600;
  line-height: 16px;
}
.cv__pop-tag--inst {
  background: var(--wb-active, color-mix(in srgb, var(--g) 14%, transparent));
  color: var(--wb-blue, var(--g));
}
.cv__pop-check {
  width: 14px;
  height: 14px;
  flex: none;
  fill: none;
  stroke: var(--wb-blue, var(--a));
  stroke-width: 2.5;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.cv__pop-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 12px 10px;
}
.cv__pop-default {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--wb-muted, var(--t2));
  cursor: pointer;
}
.cv__pop-default input {
  accent-color: var(--wb-blue, var(--a));
}
.cv__pop-clear {
  padding: 3px 8px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--wb-subtle, var(--t3));
  font-size: 12px;
  cursor: pointer;
}
.cv__pop-clear:hover {
  background: var(--wb-hover, var(--b));
  color: var(--wb-ink, var(--t));
}

/* 删除气泡（复用 .chat-del-* 壳类） */
.cv__delpop {
}
/* 飞书扫码弹窗 */
.cv__onboard-mask {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.45);
  z-index: 1001;
  display: flex;
  align-items: center;
  justify-content: center;
}
.cv__onboard {
  width: 340px;
  background: var(--bg);
  border: 1px solid var(--b);
  border-radius: 12px;
  padding: 20px;
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.25);
  font-size: 12px;
}
.cv__onboard-hdr {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 14px;
}
.cv__onboard-hdr b {
  font-size: 14px;
}
.cv__onboard-x {
  cursor: pointer;
  color: var(--t3);
}
.cv__onboard-body {
  text-align: center;
  color: var(--t3);
  padding: 10px 0;
}
.cv__qr-wrap {
  background: var(--c);
  border: 1px solid var(--b);
  border-radius: 8px;
  padding: 12px;
  display: inline-block;
  margin-bottom: 10px;
}
.cv__onboard-t {
  color: var(--t);
  margin-bottom: 4px;
}
.cv__onboard-t2 {
  color: var(--t2);
  font-size: 11px;
  margin-bottom: 2px;
}
.cv__onboard-t3 {
  color: var(--t3);
  margin-bottom: 10px;
}
.cv__onboard-pk {
  color: var(--pk);
  font-size: 11px;
  margin-bottom: 8px;
}
.cv__onboard-warn {
  color: var(--r);
  font-size: 11px;
  font-weight: 600;
  border-top: 1px solid var(--b);
  padding-top: 8px;
}
.cv__onboard-big {
  font-size: 34px;
  margin-bottom: 8px;
}
.cv__onboard-r {
  color: var(--r);
  font-weight: 600;
  margin-bottom: 8px;
}
.cv__onboard-btn {
  width: 100%;
  margin-top: 4px;
}
.cv__onboard-btns {
  display: flex;
  gap: 8px;
}
.cv__mono {
  font-family: monospace;
}

/* 链接（Issue #N、正文里的 #123）用 accent 文字档，别用浏览器默认的深蓝 #0000EE。
   注意这些 <a> 是 v-html 生成的（没有 data-v），必须走 :deep() 才匹配得到。 */
.chat-hdr :deep(a),
.chat-body :deep(a),
.conv-item :deep(a) {
  color: var(--a-text);
  text-decoration: none;
}
.chat-hdr :deep(a:hover),
.chat-body :deep(a:hover),
.conv-item :deep(a:hover) {
  text-decoration: underline;
}
/* 编号链接与需求名称之间的分隔点：v-html 注入无 data-v，必须 :deep() */
.chat-hdr :deep(.cv__hdr-sep) {
  margin: 0 0.55em;
  font-weight: 400;
}


.chat-msg-plugins {
  margin-top: 5px;
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.chat-msg-plugin {
  font-size: 10px;
  color: var(--t2);
  background: var(--bg);
  border-radius: 6px;
  padding: 1px 6px;
  white-space: nowrap;
}
/* Issue #6427：跨天日期分隔线 */
.chat-day-sep {
  margin: 4px 0 10px;
  text-align: center;
  font-size: 10px;
  color: var(--c-text-3);
}
.chat-msg-time {
  display: block;
  margin-top: 4px;
  font-size: 10px;
  line-height: 1.2;
  color: var(--c-text-3);
  text-align: right;
}
.msg.r .chat-msg-time {
  color: color-mix(in srgb, var(--on-accent) 78%, transparent);
}
.msg.r.chat-msg-recalled .chat-msg-time {
  color: var(--c-text-3);
}
.cv__result-fields {
  margin-top: 6px;
  border-top: 1px solid var(--c-border-2);
  padding-top: 6px;
  font-size: 12px;
}
.cv__result-fields summary {
  cursor: pointer;
  color: var(--c-text-3);
}
.cv__result-field {
  margin-top: 6px;
}
.cv__result-label {
  font-size: 11px;
  color: var(--c-text-3);
  margin-bottom: 2px;
}
.cv__result-value {
  line-height: 1.5;
  overflow-wrap: anywhere;
}
</style>
