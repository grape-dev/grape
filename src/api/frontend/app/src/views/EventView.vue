<template>
  <div class="ev">
    <!-- Issue #3812：会话失效软横幅（保留页面，给明确的重新登录入口） -->
    <div v-if="sessionExpired" class="ev-session-banner">
      <span>⚠ {{ tb('session_expired') }}</span>
      <button class="bt bt-p bt-s" @click="relogin">{{ tb('relogin') }}</button>
    </div>
    <AGBreadcrumb :items="eventCrumbs" />

    <div
      id="evDetailGrid"
      class="ev__grid"
      :style="{ gridTemplateColumns: convPanelVisible ? '1fr 300px' : '1fr' }"
    >
      <!-- 左栏大框 -->
      <div class="cd ev__main">
        <!-- 顶部导航栏 -->
        <div class="ev__navbar">
          <span class="ts t3 ev__seq"
            >Event #{{ data.seq || '—' }}
            <button
              v-if="data.seq"
              class="ev__seqcopy"
              :title="t('seq_copy_title')"
              @click="copySeq"
            >
              ⧉
            </button></span
          >
          <!-- Issue #5415：阶段徽标（仅流水线事件） -->
          <span
            v-if="isPipelineEvent"
            class="ev__stagebadge"
            :class="'ev__stagebadge--' + pipelineStage"
            :title="stageHoverTitle"
          >
            {{ stageBadgeLabel }}
          </span>
          <span v-else class="ev__nonpipeline">{{ t('non_pipeline_event') }}</span>
          <span v-if="data.nav_scope === 'issue' && data.nav_issue_id" class="ts t3 ev__navscope"
            >{{ t('nav_same_issue', { id: data.nav_issue_id }) }}</span
          >
          <span class="ev__navactions">
            <button
              v-if="data.status === 'failed'"
              class="bt bt-o bt-s"
              :title="t('btn_feedback_title')"
              @click="openFeedback"
            >
              {{ t('btn_feedback') }}
            </button>
          </span>
        </div>

        <!-- 区块1：Context & Info（可折叠，默认展开） -->
        <div class="ev-section ev__section">
          <div class="ev-section-header ev__secheader" @click="toggleSection('ctxInfo')">
            <span :class="['ev-arrow', { ev__arrowOpen: openSections.ctxInfo }]">▶</span>
            <span class="ev__sectitle">{{ t('section_context_info') }}</span>
            <span id="evInfoSummary" class="ts t3 ev__secmeta">{{ infoSummaryText }}</span>
          </div>
          <div v-show="openSections.ctxInfo" class="ev__ctxgrid">
            <div>
              <h3 class="ev__h3">{{ t('section_context') }}</h3>
              <div class="tx t2 ev__ctxlines">
                <div><span class="ev__lbl">Trigger:</span> {{ data.event_type || '—' }}</div>
                <div><span class="ev__lbl">Repository:</span> {{ data.repo_key || '' }}</div>
                <div>
                  <span class="ev__lbl">{{ isPR ? 'PR' : 'Issue' }}:</span>
                  <a
                    v-if="issueUrl"
                    :href="issueUrl"
                    target="_blank"
                    rel="noopener"
                    class="ev__link"
                    >{{ issueLabel }}</a
                  ><template v-else>{{ issueLabel }}</template>
                </div>
                <div><span class="ev__lbl">Actor:</span> {{ data.actor || '—' }}</div>
                <div><span class="ev__lbl">Time:</span> {{ fmtLocalTime(data.created_at) || '' }}</div>
              </div>
            </div>
            <div>
              <h3 class="ev__h3">{{ t('section_info') }}</h3>
              <div class="ev__infolines">
                <div>
                  <span class="ev__lbl">Seq:</span> <b>#{{ data.seq || '—' }}</b>
                </div>
                <div id="evEngineRow" v-html="engineText"></div>
                <div><span class="ev__lbl">Skill:</span> {{ data.skill || agentName }}</div>
                <div id="evDurationRow" v-html="durationText"></div>
                <div id="evStatusRow" @click="onInfoClick($event)" v-html="statusText"></div>
                <div id="evFailReason" @click="onInfoClick($event)" v-html="failReasonText"></div>
                <div id="evLogRow" @click="onInfoClick($event)" v-html="logRowText"></div>
                <!-- Issue #35 遗留：老页把门禁徽标放在信息区但模板里恒 display:none（从未被
                     打开过），Vue 移植时照抄了 HTML 却漏掉了隐藏 → 信息区多出一行
                     「✔ 评论开放中」。状态本身已由右侧对话面板的输入行表达，这里恢复隐藏。 -->
                <div v-if="gateLoaded" id="convGate" v-html="gateText"></div>
              </div>
            </div>
          </div>
        </div>

        <!-- 区块2：接收上下文 prompt（可折叠，默认折叠） -->
        <div class="ev-section ev__section">
          <div class="ev-section-header ev__secheader" @click="togglePromptSection">
            <span :class="['ev-arrow', { ev__arrowOpen: openSections.promptBody }]">▶</span>
            <span class="ev__sectitle">{{ t('section_prompt') }}</span>
            <span id="promptMeta" class="ts t3 ev__secmeta">{{ promptMeta }}</span>
            <button
              v-show="openSections.promptBody"
              class="ev__fsbtn"
              :title="t('fullscreen_title')"
              @click.stop="togglePromptFullscreen"
            >
              {{ t('fullscreen_btn') }}
            </button>
          </div>
          <div v-show="openSections.promptBody" class="ev__promptbody">
            <div class="ev__promptcontent">{{ promptContent }}</div>
          </div>
        </div>

        <!-- 区块3：处理记录 -->
        <h3 class="ev__h3 ev__proctitle">{{ t('section_processing') }}</h3>
        <div id="evProcessingBody" class="ev__processing" v-html="processingText"></div>
        <!-- 对话产出 -->
        <div v-if="outcomeVisible" id="convOutcome" class="cd mt12 ev__outcome">
          <h3 class="ev__outcometitle">{{ t('outcome_title') }}</h3>
          <div v-if="knowledgeCards.length" class="ev__outcomeblock">
            <b>{{ t('outcome_knowledge') }}</b>
            <div class="ev__kcards">
              <div
                v-for="scope in knowledgeCards"
                :key="scope"
                class="k-card"
                @click="showKnowledgeDetail(scope)"
              >
                <span class="k-card-label">{{ scopeIcons[scope] }} {{ scopeLabels[scope] }}</span>
                <span class="k-card-summary">{{ knowledgeSummary(scope) }}</span>
                <button class="k-card-x" @click.stop="quickDeleteKnowledge(scope)">&times;</button>
              </div>
            </div>
          </div>
          <div v-if="flowRows.length" class="ev__outcomeblock">
            <b>{{ t('outcome_flow') }}</b>
            <div v-for="(r, i) in flowRows" :key="i" class="ev__flowrow">{{ r }}</div>
          </div>
        </div>
      </div>

      <!-- 右栏：对话面板 -->
      <div id="convPanel" v-show="convPanelVisible" class="cd ev__convpanel" :class="{ 'ev__convpanel--fs': convFs }">
        <div class="ev__convhdr">
          <h3 class="ev__convtitle">{{ t('section_conversation', { name: agentName }) }}</h3>
          <div class="ev__convbtns">
            <button
              class="ev__clearbtn"
              :title="t('clear_conv_title')"
              @click="askClearConv($event)"
            >
              {{ t('clear_conv_btn') }}
            </button>
            <button
              class="ev__fsbtn"
              :title="convFs ? t('exit_fullscreen_title') : t('fullscreen_title')"
              @click="toggleConvFullscreen"
            >
              {{ convFs ? t('fullscreen_restore_btn') : t('fullscreen_btn') }}
            </button>
          </div>
        </div>
        <div id="convMessages" class="ev__convmsgs">
          <div
            v-for="(m, i) in convMessages"
            :key="i"
            :class="['ev__bubblerow', m.role === 'user' ? 'ev__bubblerow--mine' : '']"
          >
            <div v-if="m.role === 'system'" class="ev__sysbubble">{{ m.content }}</div>
            <!-- eslint-disable-next-line vue/no-v-html — renderMarkdown 产出 -->
            <div
              v-else
              :class="['ev__bubble', m.role === 'user' ? 'ev__bubble--mine' : '']"
              v-html="renderBubble(m)"
            ></div>
          </div>
          <div v-if="convStreaming" class="ev__bubblerow">
            <div class="ev__bubble ev__bubble--progress">
              <span v-if="convQueuePos" class="ev__progress-text">{{
                t('conv_queued', { pos: convQueuePos })
              }}</span>
              <span v-else class="ev__progress-text">{{
                t('conv_processing', { sec: convElapsed })
              }}</span>
              <span class="chat-dots"><span></span><span></span><span></span></span>
            </div>
          </div>
          <div v-if="!convMessages.length" class="ev__convhint">
            {{ t('conv_start_hint', { name: agentName }) }}
          </div>
        </div>
        <div v-if="gateOpen" id="convInputRow" class="ev__convinput">
          <textarea
            id="convInput"
            v-model="convDraft"
            rows="1"
            :placeholder="t('conv_input_placeholder')"
            @input="autoResize($event)"
            @keydown.enter.exact.prevent="sendConversation"
          ></textarea>
          <button
            type="button"
            class="ev__convsend"
            :disabled="!convDraft.trim()"
            @click="sendConversation"
          >{{ t('btn_send') }}</button>
        </div>
      </div>
    </div>

    <!-- ═══ 任务日志模态（SSE 实时 / 内联） ═══ -->
    <Teleport to="body">
      <div v-if="taskLog.open" class="ev__tl-overlay" @click.self="closeTaskLog">
        <div class="ev__tl-box" :class="{ 'ev__tl-box--fs': tlFs }">
          <div class="ev__tl-hdr">
            <span class="ev__tl-title"
              >{{ taskLog.inline ? t('log_title_inline') : t('log_title_realtime') }}
              <span class="ev__tl-sub">· {{ taskLog.title }}</span></span
            >
            <span v-if="!taskLog.inline" class="ev__tl-status" v-html="taskLog.statusHtml"></span>
            <span v-else class="ev__tl-count">{{ taskLog.inlineCount }}{{ t('log_count_suffix') }}</span>
            <button class="ev__tl-btn" :title="t('log_copy_title')" @click="copyTaskLog">
              {{ t('log_copy') }}
            </button>
            <button
              v-if="!taskLog.inline && killBtnVisible"
              class="ev__tl-btn ev__tl-kill"
              :title="t('log_kill_title')"
              @click="terminateCurrentTask"
            >
              {{ t('log_kill') }}
            </button>
            <button
              v-if="!taskLog.inline"
              class="ev__tl-btn"
              :title="tlFs ? t('exit_fullscreen_title') : t('fullscreen_title')"
              @click="toggleTaskLogFullscreen"
            >
              {{ tlFs ? t('fullscreen_restore_btn') : t('fullscreen_btn') }}
            </button>
            <button class="ev__tl-btn" @click="closeTaskLog">{{ t('log_close') }}</button>
          </div>
          <div v-if="!taskLog.inline" class="ev__tl-info" v-html="taskLog.infoHtml"></div>
          <div ref="tlBody" class="ev__tl-body">
            <div v-if="taskLog.inline" v-html="taskLog.inlineHtml"></div>
            <div v-else v-html="taskLog.logHtml"></div>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ 重新派发确认 ═══ -->
    <Teleport to="body">
      <div v-if="redispatch.open" class="ev__glass-mask" @click.self="redispatch.open = false">
        <div class="ev__glass">
          <div class="ev__glass-ic ev__glass-ic--orange">🔄</div>
          <div>
            <div class="ev__glass-title">{{ t('redispatch_title') }}</div>
            <div class="ev__glass-sub">Seq #{{ redispatch.seq }}</div>
          </div>
          <div class="ev__glass-desc">{{ t('redispatch_desc') }}</div>
          <div class="ev__glass-btns">
            <button class="bt bt-o bt-s" @click="redispatch.open = false">
              {{ t('redispatch_cancel') }}
            </button>
            <button class="bt bt-p bt-s" @click="doRedispatch">
              {{ t('redispatch_confirm') }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ 清除自循环标记并重派（Issue #4965，owner/维护者） ═══ -->
    <Teleport to="body">
      <div v-if="clearSelfLoop.open" class="ev__glass-mask" @click.self="clearSelfLoop.open = false">
        <div class="ev__glass">
          <div class="ev__glass-ic ev__glass-ic--orange">🧹</div>
          <div>
            <div class="ev__glass-title">{{ t('clear_self_loop_title') }}</div>
            <div class="ev__glass-sub">Seq #{{ clearSelfLoop.seq }}</div>
          </div>
          <div class="ev__glass-desc">{{ t('clear_self_loop_desc', { reason: clearSelfLoop.reasonCode || 'unknown' }) }}</div>
          <div class="ev__glass-label">{{ t('clear_self_loop_reason_label') }}</div>
          <textarea
            v-model="clearSelfLoop.reason"
            class="ev__glass-input"
            rows="3"
            :placeholder="t('clear_self_loop_reason_placeholder')"
          ></textarea>
          <div class="ev__glass-btns">
            <button class="bt bt-o bt-s" @click="clearSelfLoop.open = false">
              {{ t('clear_self_loop_cancel') }}
            </button>
            <button class="bt bt-p bt-s" :disabled="clearSelfLoop.submitting" @click="doClearSelfLoop">
              {{ t('clear_self_loop_confirm') }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ A2A 补发选择 ═══ -->
    <Teleport to="body">
      <div v-if="a2aRedo.open" class="ev__glass-mask" @click.self="a2aRedo.open = false">
        <div class="ev__glass">
          <div class="ev__glass-ic ev__glass-ic--blue">🤝</div>
          <div>
            <div class="ev__glass-title">{{ t('a2a_redo_title') }}</div>
            <div class="ev__glass-sub">Seq #{{ a2aRedo.seq }}</div>
          </div>
          <div class="ev__glass-desc">
            {{ t('a2a_redo_desc') }}
          </div>
          <div class="ev__a2a-list">
            <div
              v-for="a in STAGE_ORDER"
              :key="a"
              :class="[
                'ev__a2a-item',
                {
                  'ev__a2a-item--sel': a2aRedo.sel === a,
                  'ev__a2a-item--off': a2aRedo.hasSceneInfo && !a2aRedo.inScene.includes(a),
                },
              ]"
              @click="pickA2aRedo(a)"
            >
              <span class="ev__a2a-ic">{{ a2aIcon(a) }}</span>
              <span class="ev__a2a-name">{{ a2aName(a) }}</span>
              <span v-if="a2aRedo.hasSceneInfo && !a2aRedo.inScene.includes(a)" class="ev__a2a-hint"
                >{{ t('a2a_not_in_loop') }}</span
              >
              <span v-else-if="a2aRedo.doneAgents.includes(a)" class="ev__a2a-warn"
                >{{ t('a2a_already_ran_warn') }}</span
              >
              <span v-else-if="a2aRedo.sel === a" class="ev__a2a-cur">{{ t('a2a_selected_count') }}</span>
            </div>
          </div>
          <div class="ev__glass-btns">
            <button class="bt bt-o bt-s" @click="a2aRedo.open = false">{{ tc('cancel') }}</button>
            <button
              class="bt bt-p bt-s"
              :style="{ opacity: a2aRedo.sel ? 1 : 0.5 }"
              @click="doA2aRedo"
            >
              {{ t('a2a_redo_submit') }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ 本机重试确认 ═══ -->
    <Teleport to="body">
      <div v-if="localRetry.open" class="ev__glass-mask" @click.self="localRetry.open = false">
        <div class="ev__glass">
          <div class="ev__glass-ic ev__glass-ic--green">🖥</div>
          <div>
            <div class="ev__glass-title">{{ t('local_retry_title') }}</div>
            <div class="ev__glass-sub">Seq #{{ localRetry.seq }}</div>
          </div>
          <div class="ev__glass-desc">{{ t('local_retry_desc') }}</div>
          <div class="ev__glass-btns">
            <button class="bt bt-o bt-s" @click="localRetry.open = false">
              {{ t('local_retry_cancel') }}
            </button>
            <button class="bt bt-g bt-s" @click="doLocalRetry">
              {{ t('local_retry_confirm') }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ 知识详情弹窗 ═══ -->
    <Teleport to="body">
      <div
        v-if="knowledgeModal.open"
        class="km-overlay show"
        @click.self="knowledgeModal.open = false"
      >
        <div class="km-modal">
          <div class="km-hdr">
            {{ scopeLabels[knowledgeModal.scope] }}{{ t('outcome_knowledge') }}
          </div>
          <!-- eslint-disable-next-line vue/no-v-html — renderMarkdown 产出 -->
          <div class="km-body" v-html="knowledgeModalHtml"></div>
          <div class="km-footer">
            <button class="km-close" @click="knowledgeModal.open = false">
              {{ t('knowledge_modal_close') }}
            </button>
            <button class="km-del" @click="deleteKnowledge(knowledgeModal.scope)">
              {{ t('delete_knowledge_btn') }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ 清空对话气泡确认 ═══ -->
    <Teleport to="body">
      <div v-if="clearConv.open" class="chat-del-overlay" @click.self="closeClearConv">
        <div class="chat-del-pop" :class="{ show: clearConv.show }" :style="clearConv.pos">
          <div class="chat-del-title">{{ t('clear_conv_confirm') }}</div>
          <div class="chat-del-btns">
            <button class="chat-del-cancel" @click="closeClearConv">
              {{ tc('cancel') }}
            </button>
            <button class="chat-del-ok" @click="doClearConv">{{ tc('confirm') }}</button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ project 级知识删除二次确认 ═══ -->
    <Teleport to="body">
      <div v-if="projectDel.open" class="chat-del-overlay" @click.self="closeProjectDel">
        <div class="chat-del-pop ev__centerpop" :class="{ show: projectDel.show }">
          <div class="chat-del-title" style="color: var(--r)">
            {{ t('knowledge_delete_confirm_project') }}
          </div>
          <div class="chat-del-btns">
            <button class="chat-del-cancel" @click="closeProjectDel">
              {{ tc('cancel') }}
            </button>
            <button class="chat-del-ok" @click="confirmProjectDelete">{{ tc('confirm') }}</button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, onBeforeUnmount, nextTick, watch } from 'vue'
import AGBreadcrumb from '@/components/ui/AGBreadcrumb.vue'
// Issue #3812：会话感知轮询器（401 停机 / 连续失败降频 / 会话事件订阅）
import { createSessionPoller } from '../lib/pollGuard.js'
// Issue #6693：事件所属需求号解析（PR 订阅伪 id / #0 不当作 Issue）
import { eventIssueNumber, parseIssueNumber, taskViewRestoreFromState } from '../lib/event-issue-nav.js'
// Issue #5415：阶段顺序/配色/节点状态与流水线页共用同一常量，避免双维护
import { normalizeStage, stageLabel, STAGE_ORDER } from '../lib/stage-meta.js'
import { ROLES, toRole, toLegacy, agentText } from '../lib/roles.js'
import { POPOVER_READY_DELAY_MS } from '../lib/constants.js'
// Issue #7421：失败/挂起/阻塞回执与普通事件共用同一展示映射（列表/详情/看板）
import { eventDisplay, traceOutcomeKind } from '../lib/event-receipt-status.js'

const G = globalThis

// ── I18N（events.*）──
function t(key, params) {
  const full = 'events.' + key
  const v = G.I18N.t(full, params)
  return v && v !== full ? v : DEFAULTS[key] || key
}
function tc(key) {
  const full = 'common.' + key
  const v = G.I18N.t(full)
  return v && v !== full
    ? v
    : key === 'back'
      ? '返回'
      : key === 'cancel'
        ? '取消'
        : key === 'confirm'
          ? '确认'
          : key
}
// Issue #3812：会话失效横幅文案复用看板已有词条（tasks.board.*，zh/en 双包齐备），
// 不新增语言包键、也不在视图里硬编码中文字面量（中文棘轮只减不增）。
function tb(key, params) {
  const full = 'tasks.board.' + key
  const v = G.I18N.t(full, params)
  return v && v !== full ? v : key
}
const DEFAULTS = {
  // 系统留痕事件（重派/停滞/阻塞）没有独立引擎：正常会被重定向到原事件，
  // 只有 payload 缺原事件号（老数据）才会真的看到这一行。
  trace_no_engine: '无独立引擎（系统留痕）',
  back_to_requirement: '返回需求详情',
  section_context_info: '事件上下文与信息',
  section_context: '上下文',
  section_info: '信息',
  section_prompt: '接收上下文（Prompt）',
  section_processing: 'Agent 处理记录与答复结论',
  section_conversation: '{name} 对话',
  outcome_title: '对话产出',
  outcome_knowledge: '知识沉淀',
  outcome_flow: '流程操作',
  nav_same_issue: '同需求 {id} 内',
  pipeline_entry: '→ 流水线',
  non_pipeline_event: '非流水线事件',
  stage_progress_title: '阶段进度',
  btn_feedback: '反馈',
  btn_feedback_title: '针对该失败事件提交问题反馈（自动携带仓库/任务/引擎上下文）',
  btn_redispatch: '重新派发',
  btn_local_retry: '本机重试',
  btn_a2a_redo: 'A2A 补发',
  btn_terminate: '终止',
  terminate_title: '终止当前任务',
  redispatch_title: '重新派发确认',
  redispatch_desc: '将此事件重新派发给可用引擎执行，原任务上下文保留。',
  redispatch_cancel: '取消',
  redispatch_confirm: '确认派发',
  btn_clear_self_loop: '清除自循环标记并重派',
  clear_self_loop_title: '清除自循环标记并重派',
  clear_self_loop_desc:
    '该事件曾被自循环检测拦截（{reason}）。清除标记后将立即重派，可能再次触发循环；影响范围为当前仓库该 issue 该事件类型的自循环留痕。请填写清除原因，操作将写入审计。',
  clear_self_loop_reason_label: '清除原因（必填）',
  clear_self_loop_reason_placeholder: '请说明清除原因，将写入审计…',
  clear_self_loop_cancel: '取消',
  clear_self_loop_confirm: '确认清除并重派',
  clear_self_loop_reason_required: '请填写清除原因',
  clear_self_loop_toast_success: '已清除自循环标记并重派',
  clear_self_loop_toast_not_cleared: '重派已完成，但标记清除未确认，请稍后重试',
  clear_self_loop_toast_failed: '清除并重派失败：{msg}',
  local_retry_title: '本机重试',
  local_retry_desc: '在本机直接重跑该任务（不经引擎调度）。',
  local_retry_cancel: '取消',
  local_retry_confirm: '本机重试',
  clear_conv_btn: '清空对话',
  clear_conv_title: '清空该事件的对话记录',
  clear_conv_confirm: '清空该事件的所有对话？',
  clear_conv_done: '已清空',
  knowledge_modal_close: '关闭',
  delete_knowledge_btn: '删除知识',
  knowledge_delete_confirm_project: '确认删除项目级知识？该仓库下所有需求共享，删除影响全局。',
  knowledge_deleted: '已删除',
  conv_start_hint: '向 {name} 发起对话…',
  conv_processing: '处理中 · 已 {sec} 秒',
  conv_queued: '排队中 · 第 {pos} 位（上一条仍在处理）',
  conv_input_placeholder: '输入消息，Enter 发送',
  btn_send: '发送',
  no_reply: '（无回复）',
  error_reply: '回复出错',
  send_failed_paren: '（发送失败）',
  fullscreen_btn: '全屏',
  fullscreen_title: '全屏查看',
  fullscreen_restore_btn: '还原',
  exit_fullscreen_title: '退出全屏',
  view_realtime_log: '查看实时日志',
  view_log: '查看日志',
  log_title_realtime: '实时运行日志',
  log_title_inline: '事件日志',
  log_count_suffix: ' 条',
  log_env_missing: '缺失变量',
  seq_copy_title: '复制事件序号',
  seq_copied: '已复制事件序号 #{seq}',
  seq_copy_failed: '复制失败',
  fail_phase: '失败阶段',
  fail_type: '异常类型',
  fail_engine: '执行引擎',
  fail_legacy_hint: '该事件为历史事件，未记录结构化失败原因；可查看下方处理记录与日志排查。',
  fail_actions: '建议操作',
  fail_retryable_hint: '该失败为上游瞬时抖动（可重试），可在状态行点「重新派发」后再执行，无需修改代码或凭据。',
  fail_manual_hint: '该失败需人工介入（通常为代码、凭据或模型配置问题），自动重试无效；请点「一键反馈」上报，会连同任务与引擎上下文一并提交。',
  btn_contact_human: '一键反馈',
  feedback_open_failed: '反馈弹窗加载失败，请刷新页面后重试',
  log_copy: '复制',
  log_copy_title: '复制日志',
  log_copied: '已复制',
  log_copy_failed: '复制失败',
  log_kill: '终止',
  log_kill_title: '终止任务',
  log_close: '关闭',
  status_connecting: '连接中…',
  status_connected: '已连接',
  status_disconnected: '连接断开，重连中…',
  status_stream_end: '已结束',
  status_engine_waiting: '引擎执行中，等待输出…',
  status_terminating: '终止指令已发送…',
  task_terminated_sent: '终止指令已发送',
  terminate_failed: '终止失败：{msg}',
  a2a_redo_confirm: '该 Agent 此前已执行过，补发将重跑。确认继续？',
  a2a_redo_success: '已补发（事件 #{seq}）',
  a2a_redo_failed: '补发失败：{msg}',
  a2a_redo_skipped: '已跳过：{reason}',
  a2a_redo_unknown: '未知返回',
  redispatch_toast_success: '已重新派发',
  redispatch_toast_failed: '派发失败：{msg}',
  redispatch_token_stale: '重派已发出，但任务凭据未能刷新：重跑时无法调用 grape CLI（git-repo / issues / a2a 等接口），请重建任务后再试',
  local_retry_toast_success: '已开始本机重试',
  local_retry_toast_failed: '本机重试失败：{msg}',
  prompt_expand_hint: '展开查看接收上下文',
  loading_prompt: '加载中…',
  no_task: '无关联任务',
  prompt_empty: '（空）',
  prompt_truncated: '\n\n（已截断，共 {len} 字符）',
  char_count: '{len} 字符',
  no_conclusion: '（暂无结论）',
  no_inline_log: '暂无日志',
  load_log_failed: '日志加载失败：{msg}',
  gate_open: '对话已开放',
  gate_closed: '对话未开放',
}
const scopeLabels = computed(() => ({
  project: t('scope_project'),
  issue: t('scope_issue'),
  issue_agent: t('scope_agent_solo'),
}))
const scopeIcons = { project: '📦', issue: '📋', issue_agent: '🤖' }
const A2A_NAME_FALLBACK = {
  aligner: 'VOD Agent',
  planner: 'Issue Agent',
  generator: 'Coding Agent',
  validator: 'QA Agent',
  releaser: 'SRE Agent',
}
const A2A_ICONS = { aligner: '🔍', planner: '📝', generator: '🤖', validator: '✅', releaser: '🔧' }
function a2aName(value) {
  const role = toRole(value)
  return agentText(
    function (key) {
      return G.I18N.t(key)
    },
    role,
    'name',
    A2A_NAME_FALLBACK[role] || role
  )
}
function a2aIcon(value) {
  return A2A_ICONS[toRole(value)] || ''
}

// ── helpers ──
function fmtLocalTime(utcStr) {
  return G.window.fmtLocalTime ? G.window.fmtLocalTime(utcStr) : String(utcStr || '')
}
function vcsUrl(repoKey, path) {
  return G.window._vcsUrl ? G.window._vcsUrl(repoKey, path) : ''
}
function renderMarkdown(text) {
  return G.window.renderMarkdown ? G.window.renderMarkdown(text) : String(text || '')
}
function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
}

// ── props & 数据 ──
const props = defineProps({ initialData: { type: Object, default: null } })
const data = ref(props.initialData || {})
const agentName = computed(() => {
  const raw = data.value.agent_type || ROLES[0]
  const localized = agentText(
    function (key) {
      return G.I18N.t(key)
    },
    raw,
    'name'
  )
  if (localized) return localized
  const meta =
    G.window._AGENT_TYPES &&
    (G.window._AGENT_TYPES[raw] || G.window._AGENT_TYPES[toLegacy(toRole(raw))])
  return (meta && meta.display_name) || toRole(raw)
})
const backToTask = computed(() => G.window._eventFromTask && G.window._eventFromTask.taskId)
// 「返回需求详情」打开事件所属 Issue 的具体详情，而不是回落需求列表。
// PR 等非 Issue 事件解析为空号，保留原返回任务详情行为。
const eventIssueNum = computed(() => eventIssueNumber(data.value))
// 路由上带入的需求上下文（详情进入时写进 state/hash 的 ?issue=N），刷新或单独打开事件页仍可回需求。
function readRouteIssueNum() {
  const st = G.window.history && G.window.history.state
  if (st && st.view === 'event' && /^\d+$/.test(String(st.issue || ''))) return String(st.issue)
  const hash = String((G.window.location && G.window.location.hash) || '')
  const qi = hash.indexOf('?')
  if (qi >= 0) {
    const m = hash.slice(qi + 1).match(/(?:^|&)issue=(\d+)(?:&|$)/)
    if (m) return m[1]
  }
  return ''
}
const hasTrailCtx = computed(() => {
  const _d = data.value
  void _d
  const st = G.window.history && G.window.history.state
  if (!st || !Array.isArray(st.trail)) return false
  return st.trail.some((entry) => entry && entry.view && entry.view !== 'event')
})
const crumbIssueNum = computed(() => {
  const _d = data.value
  void _d
  const route = readRouteIssueNum()
  if (route) return route
  // 单独打开的旧链接/外部链接（无来源链路）用事件自身所属需求兜底；从流水线等带链路进入的仍按来源展示。
  if (hasTrailCtx.value) return ''
  return eventIssueNumber(data.value)
})
const crumbRepoKey = computed(() => {
  const direct = String((data.value && data.value.repo_key) || '').trim()
  if (direct) return direct
  const st = G.window.history && G.window.history.state
  return st && st.repo && st.repo.repoKey ? String(st.repo.repoKey) : ''
})
const showTaskCrumbs = computed(() => !!backToTask.value || !!(crumbIssueNum.value && crumbRepoKey.value))
function currentEventTaskRestore() {
  return taskViewRestoreFromState(G.window.history && G.window.history.state)
}
// 事件数据所属仓库可能与当前选中仓库不同（裸链接/共享链接直达），回需求前把仓库上下文对齐。
function syncEventRepoContext(repoKey) {
  const raw = String(repoKey || '').trim()
  if (!raw || !G.app || typeof G.app.setRepoContext !== 'function') return
  const bare = raw.indexOf(':') > 0 ? raw.slice(raw.indexOf(':') + 1) : raw
  if (!bare || bare.indexOf('/') < 0) return
  const cur = typeof G.app.currentRepo === 'function' ? G.app.currentRepo() : null
  if (cur && cur.fullName === bare) return
  G.app.setRepoContext({ fullName: bare, repoKey: raw })
}
function goBackToTask() {
  const taskId = G.window._eventFromTask && G.window._eventFromTask.taskId
  const issueNum = crumbIssueNum.value
  const repoKey = crumbRepoKey.value
  if (issueNum && G.window._backToTaskDetail) {
    G.window._backToTaskDetail(taskId, issueNum, repoKey)
    return
  }
  // 单独打开事件页（IssuesView 未挂载 → 桥接函数不存在）时直接走需求详情深链。
  if (issueNum && G.app && typeof G.app.nav === 'function') {
    syncEventRepoContext(repoKey)
    const restore = currentEventTaskRestore()
    G.window._eventFromTask = null
    G.window._eventNavFromTask = false
    G.window._taskReturnView = null
    G.window._pendingTaskViewRestore = restore
    G.app.nav('tasks', issueNum, restore && (restore.taskView || restore.viewMode) ? { taskView: restore.taskView, viewMode: restore.viewMode } : undefined)
    return
  }
  if (taskId && G.window._backToTaskDetail) G.window._backToTaskDetail(taskId)
}
const PREV_VIEW_CRUMB_KEYS = {
  tasks: 'app.crumb.requirements',
  pipe: 'app.nav.pipeline',
  dash: 'dashboard.scene_detail',
  aligner: 'agents.event.history_title',
  planner: 'agents.event.history_title',
  generator: 'agents.event.history_title',
  validator: 'agents.event.history_title',
  releaser: 'agents.event.history_title',
}
function goTaskBoard() {
  G.window._eventFromTask = null
  G.window._eventNavFromTask = false
  const restore = G.window._taskReturnView || null
  G.window._pendingTaskViewRestore = restore || null
  G.window._taskReturnView = null
  syncEventRepoContext(crumbRepoKey.value)
  if (G.app && typeof G.app.nav === 'function') {
    G.app.nav('tasks', undefined, restore && (restore.taskView || restore.viewMode) ? { taskView: restore.taskView, viewMode: restore.viewMode } : undefined)
  }
}
const eventCrumbs = computed(function () {
  const items = []
  if (showTaskCrumbs.value) {
    items.push({ label: G.I18N.t('app.crumb.requirements'), onClick: goTaskBoard })
    items.push({ label: G.I18N.t('tasks.detail_title'), onClick: goBackToTask })
  } else {
    const st = G.window.history && G.window.history.state
    const trail = st && Array.isArray(st.trail) ? st.trail : []
    let idx = -1
    let key = ''
    for (let i = trail.length - 1; i >= 0; i--) {
      const v = String((trail[i] && trail[i].view) || '')
      if (v === 'event') continue
      const k = PREV_VIEW_CRUMB_KEYS[toRole(v)]
      if (k) { idx = i; key = k; break }
    }
    if (key) {
      const steps = trail.length - idx
      items.push({
        label: G.I18N.t(key),
        onClick: function () { G.window.history.go(-steps) },
      })
    }
  }
  items.push({ label: G.I18N.t('app.nav.event_detail') })
  return items
})

// Issue/PR 链接
const isPR = computed(() => String(data.value.issue_id || '').startsWith('#pr_'))
// 系统留痕事件（重派/停滞/阻塞时间线）：本身没有引擎、没有任务、没有执行日志，
// 真正的执行挂在 payload.event_seq 指向的原事件上。详情页必须点明这一点，
// 否则用户会以为「派了一个没人接的任务」，还会在这一行上点重派/重做。
// 口径单一来源：后端 attach_trace_origins 在事件上写 `is_trace` / `trace_kind`，
// 前端只消费，不再各自维护事件类型表（QA #5402 第二轮 CS1-11）。
function isTraceRow(d) {
  return !!(d && d.is_trace === true)
}
const isTraceEvent = computed(() => isTraceRow(data.value))
// 留痕行对应的原事件：后端已解析好 origin_event_seq（event_seq 或 task_id 反查）。
function traceOriginSeq(d) {
  if (!isTraceRow(d)) return 0
  return Number(d.origin_event_seq) || 0
}
// 留痕行不该单独成页：直接换成原事件（replaceState，历史里不留这张空页）。
// 取不到原事件号时不跳，按普通事件页展示（引擎行会注明这是系统留痕）。
function redirectIfTrace(d) {
  // 失败/挂起回执是用户要读的结论本身，不能像普通留痕一样直接跳走原事件。
  // traceOutcomeKind 只认 receipt_kind；无 receipt_kind 的 stalled/blocked 是在途
  // 观测，折叠成徽标后随普通留痕重定向到原事件。
  if (traceOutcomeKind(d)) return false
  const origin = traceOriginSeq(d)
  if (!origin || String(origin) === String((d && d.seq) || '')) return false
  navEvent(origin)
  return true
}
const issueLabel = computed(() => {
  const raw = String(data.value.issue_id || '')
  const num = isPR.value ? raw.replace(/^#pr_/, '').split('_')[0] : raw.replace(/^#/, '')
  return isPR.value ? 'PR #' + num : raw ? 'Issue ' + raw : 'Issue —'
})
const issueUrl = computed(() => {
  const raw = String(data.value.issue_id || '')
  const num = isPR.value ? raw.replace(/^#pr_/, '').split('_')[0] : raw.replace(/^#/, '')
  if (!num || !data.value.repo_key) return ''
  return vcsUrl(data.value.repo_key, isPR.value ? '/pull/' + num : '/issues/' + num)
})

// ── Issue #5415：阶段徽标 / 迷你进度条 / 流水线入口 ──
const pipelineStage = computed(() => normalizeStage(data.value.agent_type))
const pipelineIssueNum = computed(() => parseIssueNumber(data.value.issue_id))
const isPipelineEvent = computed(() => !!pipelineStage.value && !!pipelineIssueNum.value)
const stageBadgeLabel = computed(
  () => stageLabel(pipelineStage.value, (k) => G.I18N.t(k)) || data.value.agent_type || ''
)
const stageSkillName = computed(() => data.value.skill_display_name || data.value.skill || '')
const stageHoverTitle = computed(() => {
  const name = stageBadgeLabel.value
  return stageSkillName.value ? name + ' · ' + stageSkillName.value : name
})

function goPipeline() {
  if (!isPipelineEvent.value) return
  const nav = G.app && G.app.nav
  if (!nav) return
  nav('pipe', pipelineIssueNum.value, {
    repoKey: data.value.repo_key || '',
    stage: pipelineStage.value,
  })
}

// ── 动态片段（Issue #342 等价：全量渲染与轮询更新共用）──
const infoSummaryText = computed(() => {
  const d = data.value
  const ds = eventDisplay(d)
  const icon = ds.isReceipt
    ? ds.icon
    : d.status === 'completed'
      ? '✅'
      : d.status === 'failed'
        ? '❌'
        : '⏳'
  return (
    (d.event_type || '—') +
    ' · ' +
    (d.actor || '—') +
    ' · ' +
    icon +
    ' ' +
    (d.duration ? d.duration + 's' : '—')
  )
})
const engineText = computed(() => {
  const d = data.value
  let inner
  if (isTraceEvent.value)
    // 留痕行没有引擎：之前显示「未派发引擎」会被读成「任务没人领」
    inner = '<span class="ts t3">' + esc(t('trace_no_engine')) + '</span>'
  else if (!d.engine_instance)
    inner = '<span class="ts t3">' + esc(t('engine_undispatched')) + '</span>'
  else {
    const h = d.engine_health
    let health = ''
    if (h && h.score !== null && h.score !== undefined) {
      const sc = h.score === 0 ? 'var(--r)' : h.score < 50 ? 'var(--y)' : 'var(--g)'
      const hb = h.heartbeat_alive === false ? ' · <span class="ts t3">' + esc(t('engine_health_lost')) + '</span>' : ''
      health =
        ' · <span style="color:' +
        sc +
        ';font-weight:600">' +
        esc(t('engine_health_score')) +
        h.score +
        '</span>' +
        (h.consecutive_failures > 0
          ? ' <span class="ts t3" style="font-size:10px">' +
            esc(t('engine_health_failures')) +
            h.consecutive_failures +
            '</span>'
          : '') +
        hb
    }
    inner =
      '<b>' +
      esc(d.runtime || d.backend || t('engine_unknown')) +
      '</b>' +
      (d.engine_pending
        ? '<span class="ts t3"> · ' + esc(t('engine_pending')) + '</span>'
        : '') +
      (d.engine_device ? '<span class="ts t3"> · ' + esc(d.engine_device) + '</span>' : '') +
      (d.engine_ip ? '<span class="ts t3"> · ' + esc(d.engine_ip) + '</span>' : '') +
      health
    // Issue #1255：引擎行补模型段（用量优先；已派发但无模型 → 「模型未知」；未派发不展示）
    inner += modelSegment(d)
  }
  return '<span style="color:var(--t3)">Engine:</span> ' + inner
})
// Issue #1255 / #6456：引擎模型段——用量聚合优先；缺失时按后端 engine_model_state
// 区分「还没采集」与「真的没有」，不再一律「模型未知」。
function modelSegment(d) {
  if (!d || !d.engine_instance) return ''
  if (d.engine_model)
    return (
      ' · <span style="color:var(--t3)">' +
      esc(t('model') || '模型') +
      '</span> <b>' +
      esc(d.engine_model) +
      '</b>' +
      (d.engine_model_source === 'config'
        ? ' <span class="ts t3">' + esc(modelText('model_inferred', '配置推断')) + '</span>'
        : '')
    )
  const st = d.engine_model_state || ''
  const label = ' <span style="color:var(--t3)">' + esc(modelText('model', '模型')) + '</span> '
  const kv = MODEL_STATE_KEYS[st] || MODEL_STATE_KEYS.unknown
  // unknown 词条本身已含「模型」语义（模型未知/Model unknown），再拼前缀会渲染成「模型 模型未知」。
  // 空串同样走拼接分支会得到同一结果：滚动升级窗口里后端尚未附 engine_model_state。
  if (!st || st === 'unknown')
    return ' ·<span class="ts t3">' + esc(modelText(kv[0], kv[1])) + '</span>'
  return ' ·' + label + '<span class="ts t3">' + esc(modelText(kv[0], kv[1])) + '</span>'
}
// 模型段状态 -> (i18n key, 中文兜底) 的单源映射（与后端 model_state.py 的状态集对齐）
const MODEL_STATE_KEYS = {
  pending: ['model_pending', '待采集（任务结束后）'],
  unsupported: ['model_unsupported', '不采集（该引擎无用量）'],
  interrupted: ['model_interrupted', '未采集（任务未正常结束）'],
  missing: ['model_missing', '未采集（用量缺失）'],
  no_model: ['model_no_model', '已采集（缺模型名）'],
  unknown: ['model_unknown', '未知']
}

// t() 缺键时回显键名（truthy），`t(k) || 中文` 兜不住——这里把回显当缺失
function modelText(key, fallback) {
  const v = t(key)
  return v && v !== key ? v : fallback
}
const durationText = computed(() => {
  const d = data.value
  return '<span style="color:var(--t3)">Duration:</span> ' + (d.duration ? d.duration + 's' : '—')
})
function redispatchVisible(d) {
  // 系统留痕行不是执行载体：在它上面点「重新派发」会建出一条挂错 event_seq 的任务
  if (isTraceEvent.value) return false
  const _ts = d.started_at ? new Date(d.started_at).getTime() : 0
  const _created = d.created_at ? new Date(d.created_at).getTime() : 0
  return (
    d.status === 'failed' ||
    // Issue #566：cancelled 与 failed 同样可重新派发
    d.status === 'cancelled' ||
    ((d.status === 'running' || d.status === 'pending') &&
      ((_ts && Date.now() - _ts > 10 * 60 * 1000) ||
        (!_ts && _created && Date.now() - _created > 10 * 60 * 1000))) ||
    (d.task && d.task.task_status === 'dispatched')
  )
}
function receiptLabel(ds) {
  const v = t(ds.labelKey)
  return v && v !== ds.labelKey ? v : ds.labelKey
}
const statusText = computed(() => {
  const d = data.value
  const rv = redispatchVisible(d)
  // 留痕行不提供 A2A 重做入口：它没有任务可重做，点下去只会再建一条挂错 seq 的任务
  const a2a =
    !isTraceEvent.value &&
    d.status === 'completed' &&
    d.issue_id &&
    !String(d.issue_id).startsWith('#pr_')
  // Issue #7421：回执自身的 status 只代表留痕写入完成，结论看 receipt_kind；
  // 文案与颜色统一由 eventDisplay 的 labelKey / cls 给出，视图内不重排状态阶梯。
  const ds = eventDisplay(d)
  const label = ds.labelKey
    ? receiptLabel(ds)
    : t('status_running_prefix') + d.status
  let html =
    '<span class="' +
    ds.cls +
    '">' +
    esc(label) +
    '</span>'
  if (ds.isReceipt && ds.canJump)
    html +=
      ' <a href="javascript:void(0)" data-ev-act="receiptorigin" data-ev-seq="' +
      ds.originSeq +
      '" style="margin-left:8px;color:var(--a);white-space:nowrap">' +
      esc(t('receipt_origin_link', { seq: ds.originSeq })) +
      '</a>'
  if (rv)
    html +=
      ' <button class="bt bt-o bt-s" style="margin-left:8px" data-ev-act="redispatch">' +
      esc(t('btn_redispatch')) +
      '</button> <button class="bt bt-o bt-s" style="margin-left:4px" data-ev-act="localretry">' +
      esc(t('btn_local_retry')) +
      '</button>'
  // Issue #4965：自循环拦截事件的 owner/维护者自助清除入口（后端仍做权限强校验）
  const ss = d.self_service || {}
  if (ss.blocked && ss.allowed)
    html +=
      ' <button class="bt bt-o bt-s" style="margin-left:8px" data-ev-act="clearselfloop">' +
      esc(t('btn_clear_self_loop')) +
      '</button>'
  if (a2a)
    html +=
      ' <button class="bt bt-o bt-s" style="margin-left:8px" data-ev-act="a2aredo">' +
      esc(t('btn_a2a_redo')) +
      '</button>'
  if (d.status === 'running' || d.status === 'pending')
    html +=
      ' <button class="bt bt-r bt-s" style="margin-left:8px" data-ev-act="terminate" title="' +
      esc(t('terminate_title')) +
      '">' +
      esc(t('btn_terminate')) +
      '</button>'
  return html
})
const failExpanded = ref(false)
function parseFailureInfo(raw) {
  if (!raw) return null
  if (typeof raw === 'string') {
    try {
      const parsed = JSON.parse(raw)
      return parsed && typeof parsed === 'object' ? parsed : null
    } catch (e) {
      return null
    }
  }
  return typeof raw === 'object' ? raw : null
}
// 区分「未记录」与「记录但读不出」：解析失败时仍需给用户显式错误提示，而不是装作历史事件。
function hasRawFailureInfo(raw) {
  if (raw == null) return false
  if (typeof raw === 'string') return raw.trim() !== ''
  if (typeof raw === 'object') return Object.keys(raw).length > 0
  return false
}
const failReasonText = computed(() => {
  const d = data.value
  if (d.status !== 'failed') return ''
  const rawFailure = d.failure_info
  const fi = parseFailureInfo(rawFailure)
  // Issue #494：result 为空/不足时补 task.errors 归因（超时等失败此前零归因）
  const txt = (d.result || '').toString().trim()
  const errs = ((d.task && d.task.task_errors) || [])
    .map((e) => String(e || '').trim())
    .filter(Boolean)
  const parts = []
  if (txt) parts.push(txt)
  if (errs.length && errs.join('\n') !== txt) parts.push(errs.join('\n'))
  const full = parts.join('\n')
  const message = (fi && fi.message) || full
  // Issue #3433：结构化原因优先；历史事件缺字段降级提示，不报错
  const boxStyle =
    'margin-top:6px;background:color-mix(in srgb, var(--r) 8%, transparent);border:1px solid color-mix(in srgb, var(--r) 18%, transparent);border-radius:10px;padding:8px 12px;font-size:12px;color:var(--r);line-height:1.6'
  const row = (label, value) =>
    '<div><b>' + esc(label) + '：</b><span style="white-space:pre-wrap">' + esc(value) + '</span></div>'
  const emptyState = (text, colorStyle) =>
    '<div style="margin-top:4px;color:' + colorStyle + ';font-size:11px">' + esc(text) + '</div>'
  let html = '<div class="ev-fail-box" style="' + boxStyle + '">'
  const LIMIT = 200
  let hasDetail = false
  if (message) {
    const expandable = message.length > LIMIT
    const shown = expandable && failExpanded.value ? message : message.slice(0, LIMIT) + (expandable ? '…' : '')
    html += row(t('fail_reason'), shown)
    hasDetail = true
    if (expandable) {
      html +=
        ' <a href="javascript:void(0)" data-ev-act="failtoggle" style="color:var(--a);white-space:nowrap">' +
        esc(t(failExpanded.value ? 'fail_collapse' : 'fail_expand')) +
        '</a>'
    }
  }
  if (fi) {
    const phase = fi.phase_label || fi.phase
    if (phase) {
      html += row(t('fail_phase'), phase)
      hasDetail = true
    }
    if (fi.error_type) {
      html += row(t('fail_type'), fi.error_type)
      hasDetail = true
    }
    const engine = [fi.runtime, fi.agent].filter(Boolean).join(' / ')
    if (engine) {
      html += row(t('fail_engine'), engine)
      hasDetail = true
    }
    // Issue #5068：可重试类展示「重新派发」引导；永久错误提示需人工介入。
    // 旧事件缺 retryable 字段 → 不追加提示，保持原文案降级。
    if (fi.retryable === true) {
      html +=
        '<div style="margin-top:4px">' +
        esc(t('fail_retryable_hint')) +
        '</div>'
      hasDetail = true
    } else if (fi.retryable === false) {
      html +=
        '<div style="margin-top:4px">' +
        esc(t('fail_manual_hint')) +
        '</div>'
      hasDetail = true
    }
  }
  // AC2：无内容与加载失败必须可区分——结构化详情存在却解析失败时提示「加载失败」，
  // 完全没有失败详情时给出显式空态，历史事件（有结果文本但缺结构化字段）沿用降级提示。
  if (!fi) {
    if (hasRawFailureInfo(rawFailure)) {
      html += emptyState(t('fail_detail_load_failed'), 'var(--r)')
    } else if (!message) {
      html += emptyState(t('no_fail_reason'), 'var(--t3,#86868b)')
    } else {
      html += emptyState(t('fail_legacy_hint'), 'var(--t3,#86868b)')
    }
  } else if (!hasDetail) {
    html += emptyState(t('no_fail_reason'), 'var(--t3,#86868b)')
  }
  html +=
    '<div style="margin-top:8px"><b>' +
    esc(t('fail_actions')) +
    '：</b> <button class="bt bt-o bt-s" data-ev-act="failfeedback">' +
    esc(t('btn_contact_human')) +
    '</button></div>'
  html += '</div>'
  return html
})
// 换事件时收起失败原因（避免上一条的展开状态串到下一条）
watch(
  () => data.value && data.value.seq,
  () => {
    failExpanded.value = false
  }
)
const logRowText = computed(() => {
  const d = data.value
  if (d.task && d.task.task_id)
    return (
      '<div style="margin-top:4px"><a href="javascript:void(0)" data-ev-act="tasklog" style="color:var(--a);text-decoration:underline">' +
      esc(t('view_realtime_log')) +
      '</a></div>'
    )
  return (
    '<div style="margin-top:4px"><a href="javascript:void(0)" data-ev-act="inlinelog" style="color:var(--a);text-decoration:underline">' +
    esc(t('view_log')) +
    '</a></div>'
  )
})
function buildStructuredHtml(o) {
  if (!o) return ''
  const actions = Array.isArray(o.actions)
    ? o.actions
        .map(function (a) {
          return '<div>• ' + esc(a) + '</div>'
        })
        .join('')
    : ''
  const arts = Array.isArray(o.artifacts)
    ? o.artifacts
        .map(function (a) {
          return '<span class="tgx" style="margin-right:6px">' + esc(a) + '</span>'
        })
        .join('')
    : ''
  let html = ''
  if (o.conclusion)
    html +=
      '<div style="font-size:12px;margin-bottom:3px"><b>' +
      esc(t('label_conclusion')) +
      '</b> ' +
      esc(o.conclusion) +
      '</div>'
  if (actions)
    html +=
      '<div style="font-size:12px;margin-bottom:3px"><b>' +
      esc(t('label_actions')) +
      '</b> ' +
      actions +
      '</div>'
  if (arts)
    html +=
      '<div style="font-size:12px;margin-bottom:3px"><b>' +
      esc(t('label_artifacts')) +
      '</b> ' +
      arts +
      '</div>'
  if (o.next_step)
    html +=
      '<div style="font-size:12px;margin-bottom:3px"><b>' +
      esc(t('label_next_step')) +
      '</b> ' +
      esc(o.next_step) +
      '</div>'
  if (o.issue_summary)
    html +=
      '<div style="font-size:12px;color:var(--a)"><b>' +
      esc(t('label_issue_summary')) +
      '</b> ' +
      esc(o.issue_summary) +
      '</div>'
  return html
}
function tryStructuredResult(r) {
  if (!r) return null
  const s = String(r).trim()
  if (!(s.startsWith('{') && s.endsWith('}'))) return null
  try {
    const o = JSON.parse(s)
    return o && (o.conclusion || o.actions || o.artifacts || o.issue_summary) ? o : null
  } catch (e) {
    return null
  }
}
const processingText = computed(() => {
  const d = data.value
  const result = d.result || d.summary || ''
  const arch = d.archive || null
  const structuredHtml = buildStructuredHtml((arch && arch.output) || tryStructuredResult(result))
  if (structuredHtml)
    return (
      '<div style="margin-bottom:12px;padding:10px 12px;background:var(--bg);border-radius:8px;border-left:3px solid var(--a)">' +
      structuredHtml +
      '</div>'
    )
  return result
    ? renderMarkdown(result)
    : '<div style="color:var(--t3)">' + esc(t('no_conclusion')) + '</div>'
})

// statusText/logRowText 里动态按钮用事件委托（@click 绑在容器 div 上，v-html 渲染前后都有效）
function onInfoClick(ev) {
  const a = ev.target.closest('[data-ev-act]')
  if (!a) return
  const act = a.dataset.evAct
  if (act === 'redispatch') ((redispatch.open = true), (redispatch.seq = data.value.seq))
  else if (act === 'clearselfloop') openClearSelfLoop(data.value.seq, data.value.self_loop_reason)
  else if (act === 'localretry') ((localRetry.open = true), (localRetry.seq = data.value.seq))
  else if (act === 'a2aredo') openA2aRedo(data.value.seq)
  else if (act === 'terminate') doTerminateEvent(data.value.seq)
  else if (act === 'tasklog') openTaskLog(data.value.task.task_id, 'seq#' + data.value.seq)
  else if (act === 'inlinelog') openInlineLog(data.value.seq, 'seq#' + data.value.seq)
  else if (act === 'failtoggle') failExpanded.value = !failExpanded.value // Issue #494：失败原因展开/收起
  else if (act === 'failfeedback') openFeedback()
  else if (act === 'receiptorigin') {
    const seq = Number(a.dataset.evSeq || 0)
    if (seq && seq !== Number(data.value.seq || 0)) navEvent(seq)
  }
}
// ── 折叠区块 ──
const openSections = reactive({ ctxInfo: true, promptBody: false })
function toggleSection(id) {
  openSections[id] = !openSections[id]
}
function togglePromptSection() {
  openSections.promptBody = !openSections.promptBody
  if (openSections.promptBody) loadEventPrompt()
}

// ── prompt 加载 ──
const promptMeta = ref('')
const promptContent = ref('')
let promptLoadedSeq = 0
function loadEventPrompt() {
  const taskId = data.value.task && data.value.task.task_id
  const seq = data.value.seq
  if (!taskId) {
    promptContent.value = t('no_task')
    promptMeta.value = ''
    return
  }
  if (promptLoadedSeq === seq) return
  promptLoadedSeq = seq
  promptContent.value = t('loading_prompt')
  G.API.get('/task-logs/' + encodeURIComponent(taskId) + '/info')
    .then(function (info) {
      if (!info) {
        promptContent.value = t('load_failed')
        return
      }
      const prompt = info.prompt || ''
      const fullLen = info.prompt_full_length || 0
      promptMeta.value = fullLen > 0 ? t('char_count', { len: fullLen }) : ''
      if (!prompt) promptContent.value = t('prompt_empty')
      else {
        const truncated =
          fullLen > prompt.length ? '\n\n' + t('prompt_truncated', { len: fullLen }) : ''
        promptContent.value = prompt + truncated
      }
    })
    .catch(function (e) {
      if (e && e.name === 'AbortError' && e.silent) return
      promptContent.value = t('load_failed')
    })
}
// prompt 全屏
let promptFs = false
function togglePromptFullscreen() {
  const body = document.querySelector('.ev__promptbody')
  if (!body) return
  if (!promptFs) {
    if (!openSections.promptBody) return
    const fs = document.createElement('div')
    fs.id = 'promptFullscreen'
    fs.style.cssText =
      'position:fixed;inset:0;z-index:1001;background:#000;display:flex;flex-direction:column;box-sizing:border-box'
    const bar = document.createElement('div')
    bar.style.cssText =
      'display:flex;align-items:center;gap:8px;padding:10px 14px;border-bottom:1px solid #2a3140;flex-shrink:0'
    const title = document.createElement('span')
    title.style.cssText = 'font-size:13px;font-weight:600;color: var(--on-accent);margin-right:auto'
    title.textContent = t('section_prompt')
    const btn = document.createElement('button')
    btn.textContent = t('fullscreen_restore_btn')
    btn.style.cssText =
      'border:1px solid #3a4150;background:transparent;color:#c8d0e0;border-radius:6px;padding:3px 10px;font-size:12px;cursor:pointer'
    btn.onclick = togglePromptFullscreen
    bar.appendChild(title)
    bar.appendChild(btn)
    fs.appendChild(bar)
    body.style.maxHeight = 'none'
    body.style.flex = '1'
    body.style.borderRadius = '0'
    fs.appendChild(body)
    document.body.appendChild(fs)
    promptFs = true
  } else {
    const fs = document.getElementById('promptFullscreen')
    if (!fs) return
    // 还原到组件里的原位置：重新挂到 ev 容器
    const evRoot = document.querySelector('.ev')
    body.style.maxHeight = '400px'
    body.style.flex = ''
    body.style.borderRadius = '8px'
    if (evRoot) evRoot.appendChild(body)
    fs.remove()
    promptFs = false
  }
}

// ── 对话面板（Issue #35 条件渲染）──
const gateOpen = ref(false)
const gateLoaded = ref(false)
const gateText = computed(() =>
  gateOpen.value
    ? '<span class="tgx">' + esc(t('gate_open')) + '</span>'
    : '<span class="tr">' + esc(t('gate_closed')) + '</span>'
)
const convPanelVisible = ref(false)
const convMessages = ref([])
const convDraft = ref('')
const convStreaming = ref(false)
// Issue #5429：处理中计时 + 排队位次；断线重连与 /status 兜底轮询
const convElapsed = ref(0)
const convQueuePos = ref(0)
let convStartedAt = 0
let convElapsedTimer = null
let convPollTaskId = ''
let convPollSeq = 0
let convPrevTaskIds = []
const knowledge = ref({})
const knowledgeCards = computed(() =>
  Object.keys(knowledge.value || {}).filter(function (s) {
    return knowledge.value[s]
  })
)
const flowRows = computed(() =>
  (Array.isArray(convMessages.value) ? convMessages.value : [])
    .filter(function (m) {
      return m.role === 'system' && (m.content || '').indexOf('🔄') === 0
    })
    .map(function (m) {
      return m.content
    })
)
const outcomeVisible = computed(() => knowledgeCards.value.length > 0 || flowRows.value.length > 0)
function knowledgeSummary(scope) {
  const content = knowledge.value[scope] || ''
  return (
    content
      .substring(0, 30)
      .replace(/\n/g, ' ')
      .replace(/- \[seq[^\]]*\] /g, '') +
    '… (' +
    content.length +
    t('chars_suffix')
  )
}
function renderBubble(m) {
  return renderMarkdown(m.content || '')
}
function loadConversation() {
  const seq = data.value.seq
  if (!seq) return Promise.resolve()
  return G.API.get('/events/' + seq + '/thread')
    .then(function (d) {
      const gate = d.gate || {}
      const msgs = Array.isArray(d.messages) ? d.messages : []
      const hasMsgs = msgs.length > 0
      gateOpen.value = !!gate.open
      gateLoaded.value = true
      convPanelVisible.value = hasMsgs || !!gate.open
      convMessages.value = msgs
      knowledge.value = d.knowledge || {}
      nextTick(function () {
        const el = document.getElementById('convMessages')
        if (el) el.scrollTop = el.scrollHeight
      })
    })
    .catch(function () {
      /* ignore：与老代码同款静默降级 */
    })
}
function autoResize(ev) {
  const el = ev && ev.target
  if (!el) return
  el.style.overflowY = 'hidden'
  el.style.height = 'auto'
  const full = el.scrollHeight
  el.style.height = Math.min(full, 120) + 'px'
  if (full > 120) el.style.overflowY = 'auto'
}

// 对话发送（v31 submit/stream）
let convStreamAbort = null
function setConvTask(seq, task) {
  try {
    G.window.sessionStorage.setItem('conv_task_' + seq, JSON.stringify(task))
  } catch (e) {
    /* ignore */
  }
}
function getConvTask(seq) {
  try {
    const s = G.window.sessionStorage.getItem('conv_task_' + seq)
    return s ? JSON.parse(s) : null
  } catch (e) {
    return null
  }
}
function clearConvTask(seq) {
  try {
    G.window.sessionStorage.removeItem('conv_task_' + seq)
  } catch (e) {
    /* ignore */
  }
}
// Issue #5429：处理中计时（1s 刷新，显示「已 N 秒」）
function stopConvProgress() {
  if (convElapsedTimer) {
    clearTimeout(convElapsedTimer)
    convElapsedTimer = null
  }
  convElapsed.value = 0
  convQueuePos.value = 0
}
function tickConvElapsed() {
  convElapsed.value = Math.floor((Date.now() - convStartedAt) / 1000)
  convElapsedTimer = setTimeout(tickConvElapsed, 1000)
}
function startConvProgress(status, position) {
  stopConvProgress()
  convStartedAt = Date.now()
  convElapsed.value = 0
  convQueuePos.value = status === 'queued' ? position || 1 : 0
  convElapsedTimer = setTimeout(tickConvElapsed, 1000)
}
function stopConvPoll() {
  convStatusPoller.stop()
  convPollTaskId = ''
  convPollSeq = 0
  convPrevTaskIds = []
}
function startConvPoll(taskId, seq) {
  // 串行队列里前一条被新流 abort 后仍要轮询其终态，保证上一条回复也能及时补拉
  if (convPollTaskId && convPollTaskId !== taskId) convPrevTaskIds.push(convPollTaskId)
  convPollTaskId = taskId
  convPollSeq = seq
  convStatusPoller.start()
}
function pollPrevTasks() {
  if (!convPrevTaskIds.length) return
  convPrevTaskIds.slice().forEach(function (pid) {
    G.API.get('/events/chat/task/' + pid + '/status')
      .then(function (st) {
        if (st && (st.status === 'done' || st.status === 'error' || st.status === 'not_found')) {
          convPrevTaskIds = convPrevTaskIds.filter(function (x) {
            return x !== pid
          })
          loadConversation()
        }
      })
      .catch(function () {
        /* 上一轮兜底查询失败不阻断当前任务 */
      })
  })
}
function showConvFailure(reason) {
  convMessages.value = convMessages.value.filter(function (m) {
    return !m._streaming
  })
  convMessages.value.push({ role: 'agent', content: '⚠️ ' + (reason || t('error_reply')), _failed: true })
  nextTick(scrollConv)
}
function finishConvDone(seq) {
  convStreaming.value = false
  stopConvPoll()
  stopConvProgress()
  clearConvTask(seq)
  loadConversation()
}
function finishConvFailure(seq, reason) {
  convStreaming.value = false
  stopConvPoll()
  stopConvProgress()
  clearConvTask(seq)
  // 先补拉已落库内容，线程里没有终态气泡时再补一条可读失败原因
  Promise.resolve(loadConversation()).then(function () {
    const msgs = convMessages.value || []
    const last = msgs[msgs.length - 1]
    if (!last || last.role !== 'agent') showConvFailure(reason)
  })
}
// /status 兜底轮询：2s 一次，done/error 后立即补拉 /thread
const convStatusPoller = createSessionPoller({
  intervalMs: 2000,
  degradeIntervalMs: 10000,
  tick: function () {
    pollPrevTasks()
    const tid = convPollTaskId
    const sq = convPollSeq
    if (!tid) {
      convStatusPoller.stop()
      return
    }
    G.API.get('/events/chat/task/' + tid + '/status')
      .then(function (st) {
        convStatusPoller.noteSuccess()
        if (!st || !st.status) return
        if (st.status === 'queued') {
          convQueuePos.value = st.queue_position || 1
          convStreaming.value = true
          return
        }
        if (st.status === 'running') {
          convQueuePos.value = 0
          convStreaming.value = true
          return
        }
        if (st.status === 'done') finishConvDone(sq)
        else if (st.status === 'error')
          finishConvFailure(sq, st.reason || st.error || st.result || '')
        else if (st.status === 'not_found') finishConvFailure(sq, t('error_reply'))
      })
      .catch(function (e) {
        convStatusPoller.noteError(e)
      })
  },
  onSessionExpired: markSessionExpired,
})
function sendConversation() {
  const seq = data.value.seq
  const msg = (convDraft.value || '').trim()
  if (!msg || !seq) return
  convDraft.value = ''
  convMessages.value.push({ role: 'user', content: msg })
  convStreaming.value = true
  startConvProgress('running')
  nextTick(scrollConv)
  G.API.post('/events/' + seq + '/chat/submit', { message: msg })
    .then(function (r) {
      if (r.status === 'error' || !r.task_id) {
        convStreaming.value = false
        stopConvProgress()
        convMessages.value.push({ role: 'agent', content: r.error || t('send_failed_paren') })
        return
      }
      const status = r.status === 'queued' ? 'queued' : 'running'
      setConvTask(seq, { task_id: r.task_id, status: status })
      startConvProgress(status, r.queue_position)
      startConvPoll(r.task_id, seq)
      streamConvTask(r.task_id, seq)
    })
    .catch(function () {
      convStreaming.value = false
      stopConvProgress()
      convMessages.value.push({ role: 'agent', content: t('send_failed_paren') })
    })
}
function upsertConvBubble(html) {
  // 单气泡 upsert（批6同款）
  let idx = -1
  for (let i = convMessages.value.length - 1; i >= 0; i--) {
    if (convMessages.value[i]._streaming) {
      idx = i
      break
    }
  }
  if (idx < 0) {
    convMessages.value.push({ role: 'agent', content: '', _streaming: true })
    idx = convMessages.value.length - 1
  }
  convMessages.value[idx]._html = html
  nextTick(scrollConv)
}
function reconnectConvTask(taskId, seq) {
  // Issue #5429：断线按 task_id 重连；等兜底轮询判定终态后不再重连
  if (!getConvTask(seq) || convPollTaskId !== taskId) return
  setTimeout(function () {
    if (getConvTask(seq) && convPollTaskId === taskId) streamConvTask(taskId, seq)
  }, 1500)
}
async function streamConvTask(taskId, seq) {
  if (convStreamAbort) {
    convStreamAbort.abort()
    convStreamAbort = null
  }
  const ac = new AbortController()
  convStreamAbort = ac
  let finalText = ''
  let terminal = false
  try {
    const token = (await G.API.ensureTokenValid()) || ''
    const resp = await fetch('/api/events/chat/task/' + taskId + '/stream', {
      headers: { Authorization: 'Bearer ' + token },
      signal: ac.signal,
    })
    if (resp.status === 401) {
      markSessionExpired()
      return
    }
    if (!resp.ok || !resp.body) {
      reconnectConvTask(taskId, seq)
      return
    }
    const reader = resp.body.getReader()
    const dec = new TextDecoder()
    let buf = ''
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      buf += dec.decode(value, { stream: true })
      const lines = buf.split('\n')
      buf = lines.pop() || ''
      lines.forEach(function (line) {
        if (!line.startsWith('data: ')) return
        try {
          const d = JSON.parse(line.substring(6))
          if (d.type === 'done') {
            terminal = true
            finalText = d.text || finalText
            finishConvDone(seq)
          } else if (d.type === 'error') {
            terminal = true
            finishConvFailure(seq, d.text || t('error_reply'))
          } else if (d.type === 'text' && d.text) {
            finalText += d.text
            upsertConvBubble(renderMarkdown(finalText))
          } else if (d.type === 'thinking') {
            convStreaming.value = true
          }
        } catch (e) {
          /* ignore */
        }
      })
      nextTick(scrollConv)
    }
    if (!terminal) reconnectConvTask(taskId, seq)
  } catch (e) {
    if (e && e.name === 'AbortError') return
    reconnectConvTask(taskId, seq)
  }
}
function scrollConv() {
  const el = document.getElementById('convMessages')
  if (el) el.scrollTop = el.scrollHeight
}
// resume（app.js 切回 event 页时调）
G.window.resumeConvTask = function () {
  const seq = data.value.seq
  if (!seq) return
  const task = getConvTask(seq)
  if (task && task.task_id) {
    G.API.get('/events/chat/task/' + task.task_id + '/status')
      .then(function (st) {
        if (st.status === 'running' || st.status === 'queued') {
          convStreaming.value = true
          startConvProgress(st.status, st.queue_position)
          startConvPoll(task.task_id, seq)
          streamConvTask(task.task_id, seq)
        } else if (st.status === 'error') {
          finishConvFailure(seq, st.reason || st.error || st.result || '')
        } else if (st.status === 'not_found') {
          stopConvPoll()
          clearConvTask(seq)
          loadConversation()
        } else {
          finishConvDone(seq)
        }
      })
      .catch(function () {
        /* ignore：与老代码同款静默降级 */
      })
  } else {
    G.API.get('/events/' + seq + '/thread')
      .then(function (d) {
        const msgs = d.messages || []
        const lastMsg = msgs[msgs.length - 1]
        if (lastMsg && lastMsg.role === 'user' && lastMsg.task_id) {
          setConvTask(seq, { task_id: lastMsg.task_id, status: 'running' })
          G.window.resumeConvTask()
        }
      })
      .catch(function () {
        /* ignore：与老代码同款静默降级 */
      })
  }
}
// 对话全屏（CSS 类切换，DOM 不搬运）
const convFs = ref(false)
function toggleConvFullscreen() {
  convFs.value = !convFs.value
}

// 清空对话
const clearConv = reactive({ open: false, show: false, ready: false, pos: {} })
let clearConvReadyTimer = 0
function askClearConv(ev) {
  clearConv.pos = {
    left: Math.min(ev.clientX, G.window.innerWidth - 240) + 'px',
    top: Math.min(ev.clientY + 10, G.window.innerHeight - 140) + 'px',
  }
  clearConv.open = true
  clearConv.show = false
  clearConv.ready = false
  clearTimeout(clearConvReadyTimer)
  nextTick(function () {
    G.window.requestAnimationFrame(function () {
      clearConv.show = true
      clearConvReadyTimer = setTimeout(function () {
        clearConv.ready = true
      }, POPOVER_READY_DELAY_MS)
    })
  })
}
function closeClearConv() {
  clearTimeout(clearConvReadyTimer)
  clearConv.open = false
  clearConv.show = false
  clearConv.ready = false
}
function doClearConv() {
  if (!clearConv.ready) return
  closeClearConv()
  const seq = data.value.seq
  G.API.del('/events/' + seq + '/chat')
    .then(function (d) {
      if (d.ok) {
        G.app.showToast(t('clear_conv_done'))
        loadConversation()
      } else G.app.showToast((d.detail && d.detail.message) || t('clear_failed'))
    })
    .catch(function (e) {
      G.app.showToast(e.message || t('clear_failed'))
    })
}

// ── 知识弹窗/删除 ──
const knowledgeModal = reactive({ open: false, scope: '' })
const knowledgeModalHtml = computed(function () {
  return renderMarkdown((knowledge.value || {})[knowledgeModal.scope] || '')
})
function showKnowledgeDetail(scope) {
  knowledgeModal.scope = scope
  knowledgeModal.open = true
}
const projectDel = reactive({ open: false, show: false, ready: false, scope: '' })
let projectDelReadyTimer = 0
function quickDeleteKnowledge(scope) {
  if (scope === 'project') {
    projectDel.scope = scope
    projectDel.open = true
    projectDel.show = false
    projectDel.ready = false
    clearTimeout(projectDelReadyTimer)
    nextTick(function () {
      G.window.requestAnimationFrame(function () {
        projectDel.show = true
        projectDelReadyTimer = setTimeout(function () {
          projectDel.ready = true
        }, POPOVER_READY_DELAY_MS)
      })
    })
  } else deleteKnowledge(scope)
}
function closeProjectDel() {
  clearTimeout(projectDelReadyTimer)
  projectDel.open = false
  projectDel.show = false
  projectDel.ready = false
}
function confirmProjectDelete() {
  if (!projectDel.ready) return
  const scope = projectDel.scope
  closeProjectDel()
  deleteKnowledge(scope)
}
function deleteKnowledge(scope) {
  knowledgeModal.open = false
  G.API.del('/events/' + data.value.seq + '/knowledge/' + scope)
    .then(function (d) {
      if (d.ok) {
        G.app.showToast(t('knowledge_deleted'))
        loadConversation()
      } else G.app.showToast((d.detail && d.detail.message) || G.I18N.t('common.delete_failed'))
    })
    .catch(function (e) {
      G.app.showToast(e.message || G.I18N.t('common.delete_failed'))
    })
}

// ── 轮询（Issue #342：非终态 5s 局部更新，指纹防抖；
//    Issue #3812：会话失效即停机，杜绝登录页已切换但后台仍每 5s 打 401）──
const EVENT_POLL_INTERVAL_MS = 5000
const EVENT_POLL_DEGRADE_MS = 15000
let pollSeq = 0
let pollBusy = false
let lastFp = ''
function fingerprint(d) {
  return JSON.stringify([
    d.status,
    d.duration,
    d.result,
    d.summary,
    d.engine_instance,
    d.runtime,
    d.backend,
    d.engine_device,
    d.engine_ip,
    (d.engine_health && d.engine_health.score) || null,
    d.archive && d.archive.output ? JSON.stringify(d.archive.output) : null,
    (d.task && d.task.task_status) || '',
    (d.task && d.task.task_id) || '',
    (d.agent_logs || []).length,
  ])
}
// Issue #3812：会话失效态（横幅 + 重新登录入口），与 IssuesView #3734 同构
const sessionExpired = ref(false)
// Issue #3812：停机收口——所有常驻定时器 + 在途流一并收敛（幂等）
function markSessionExpired() {
  stopPoll()
  tlStatusPoller.stop()
  if (tlAborter) {
    tlAborter.abort()
    tlAborter = null
  }
  sessionExpired.value = true
}
// Issue #3812：登录恢复后仅回启「仍在看着的」详情/日志（隐藏视图不复活，避免后台打点）
function resumeAfterSessionRestored() {
  if (!sessionExpired.value) return
  sessionExpired.value = false
  if (G.window._currentView === 'event' && data.value && data.value.seq) startPoll(data.value)
  if (taskLog.open && !taskLog.inline && taskLog.taskId) {
    tlStatusPoller.start()
    if (!tlAborter) taskLogStream()
  }
}
function relogin() {
  if (G.app && G.app.showLogin) G.app.showLogin()
}
function pollTick() {
  if (!pollSeq || pollBusy) return
  if (G.window._currentView !== 'event') {
    stopPoll()
    return
  }
  pollBusy = true
  G.API.get('/events/detail/' + pollSeq)
    .then(function (d2) {
      pollBusy = false
      detailPoller.noteSuccess()
      if (G.window._currentView !== 'event' || pollSeq !== d2.seq) return
      if (d2.status === 'completed' || d2.status === 'failed' || d2.status === 'cancelled') {
        stopPoll()
        data.value = d2
        return
      }
      const fp = fingerprint(d2)
      if (fp === lastFp) return
      lastFp = fp
      data.value = d2
    })
    .catch(function (e) {
      pollBusy = false
      // Issue #3812：旧实现此处静默吞错（401 也继续 5s 打点）；现在 401 立即停机并
      // 亮横幅，非 401 连续 3 次降频 15s，任一次成功即复位常规节奏。
      detailPoller.noteError(e)
    })
}
const detailPoller = createSessionPoller({
  intervalMs: EVENT_POLL_INTERVAL_MS,
  degradeIntervalMs: EVENT_POLL_DEGRADE_MS,
  tick: pollTick,
  onSessionExpired: markSessionExpired,
  onSessionRestored: resumeAfterSessionRestored,
})
function startPoll(d) {
  const st = (d && d.status) || ''
  if (st === 'completed' || st === 'failed' || st === 'cancelled') {
    stopPoll()
    return
  }
  const seq = d && d.seq
  if (!seq) {
    stopPoll()
    return
  }
  if (sessionExpired.value) {
    stopPoll()
    return
  }
  if (detailPoller.isRunning() && pollSeq === seq) return
  stopPoll()
  pollSeq = seq
  detailPoller.start()
}
function stopPoll() {
  detailPoller.stop()
  pollSeq = 0
}
G.window._stopEventPoll = stopPoll

// ── 导航 ──
function navEvent(seq) {
  if (!seq || seq < 1) return
  G.API.get('/events/detail/' + seq)
    .then(function (d) {
      // 留痕行不是执行载体：跳到（或被人手动翻到）它时直接换成原事件页
      if (redirectIfTrace(d)) return
      const titleEl = document.getElementById('pageTitle')
      if (titleEl) titleEl.textContent = G.I18N.t('events.page_title_prefix', { seq: seq })
      data.value = d
      lastFp = fingerprint(d)
      openSections.ctxInfo = true
      openSections.promptBody = false
      promptLoadedSeq = 0
      loadConversation()
      startPoll(d)
      try {
        const issueCtx = readRouteIssueNum()
        const nextHash = '#event/' + seq + (issueCtx ? '?issue=' + encodeURIComponent(issueCtx) : '')
        const st = G.window.history && G.window.history.state
        if (st && st.view === 'event') {
          G.window.history.replaceState(Object.assign({}, st, { param: String(seq), seq: null, issue: issueCtx || null }), '', nextHash)
        } else if (issueCtx) {
          G.window.history.replaceState(null, '', nextHash)
        } else {
          G.window.history.replaceState(null, '', '#event/' + seq)
        }
      } catch (e) {
        /* ignore */
      }
    })
    .catch(function (e) {
      const status = (e && e.status) || 0
      if (status === 403) {
        G.app.showToast(t('nav_forbidden', { seq: seq }))
        return
      }
      const detail = (e && e.detail) || {}
      const maxSeq = detail.max_seq
      if (maxSeq && maxSeq > 0 && maxSeq !== seq) navEvent(maxSeq)
    })
}
// 契约由入口 entries/event-view.js 持有（fresh mount + initialData 注入）。
// 组件内只暴露「就地更新」内部钩子，不占用 window.renderEventDetail —— 否则
// nav('event', seq) 第二次进来会命中本函数：它只改 data/轮询，不重建 DOM，
// 而 nav 已把主区写成 loading 占位，页面就永久停在「加载中...」（刷新才恢复）。
G.window.__eventViewApply = function (d) {
  // 留痕行（重派/停滞/阻塞）直接重定向到原事件，不渲染空事件页
  if (redirectIfTrace(d)) return
  data.value = d
  lastFp = fingerprint(d)
  loadConversation()
  startPoll(d)
}

// ── 反馈 ──
let feedbackDialogEntry = null
function loadFeedbackDialogEntry() {
  if (!feedbackDialogEntry) feedbackDialogEntry = import('./feedback-dialog-host.js')
  return feedbackDialogEntry
}
function showFeedbackOpenFailed() {
  if (!G.app || !G.app.showToast) return
  G.app.showToast(t('feedback_open_failed'))
}
function openFeedback() {
  const seq = data.value.seq
  const opener = G.window.openFeedbackDialog
  if (typeof opener === 'function') {
    opener({ event_seq: seq })
    return
  }
  loadFeedbackDialogEntry()
    .then(function () {
      if (typeof G.window.openFeedbackDialog === 'function') {
        G.window.openFeedbackDialog({ event_seq: seq })
        return
      }
      showFeedbackOpenFailed()
    })
    .catch(function () {
      feedbackDialogEntry = null
      showFeedbackOpenFailed()
    })
}

// ── 重派发/本机重试/A2A ──
const redispatch = reactive({ open: false, seq: 0 })
// Issue #4965：owner/维护者受控清除自循环标记并重派
const clearSelfLoop = reactive({ open: false, seq: 0, reason: '', reasonCode: '', submitting: false })
function openClearSelfLoop(seq, reasonCode) {
  clearSelfLoop.seq = seq
  clearSelfLoop.reason = ''
  clearSelfLoop.reasonCode = reasonCode || ''
  clearSelfLoop.submitting = false
  clearSelfLoop.open = true
}
function doClearSelfLoop() {
  const reason = (clearSelfLoop.reason || '').trim()
  if (!reason) {
    G.app.showToast(t('clear_self_loop_reason_required'))
    return
  }
  clearSelfLoop.submitting = true
  G.API.post('/events/' + clearSelfLoop.seq + '/redispatch', {
    clear_self_loop: true,
    reason: reason,
  })
    .then(function (d) {
      clearSelfLoop.open = false
      clearSelfLoop.submitting = false
      const cleared = d && d.self_loop_cleared
      const clearedAny = cleared && (cleared.cleared_skipped || cleared.cleared_ledger)
      G.app.showToast(t(clearedAny
        ? 'clear_self_loop_toast_success'
        : 'clear_self_loop_toast_not_cleared'))
      G.app.nav('event', d && d.event_seq ? d.event_seq : clearSelfLoop.seq)
    })
    .catch(function (e) {
      clearSelfLoop.submitting = false
      G.app.showToast(
        t('clear_self_loop_toast_failed', {
          msg: (e.detail && e.detail.message) || e.message || e
        })
      )
    })
}
function doRedispatch() {
  redispatch.open = false
  G.API.post('/events/' + redispatch.seq + '/redispatch')
    .then(function (d) {
      // Issue #2508: token_reissued=false means the task credential was not
      // refreshed, so the rerun cannot call the grape CLI at all.
      if (d && d.token_reissued === false) {
        G.app.showToast(t('redispatch_token_stale'))
      } else {
        G.app.showToast(t('redispatch_toast_success'))
      }
      G.app.nav('event', (d && d.event_seq) ? d.event_seq : redispatch.seq)
    })
    .catch(function (e) {
      const ss = e.detail && e.detail.self_service
      if (ss && ss.blocked && ss.allowed) {
        // Issue #4965：失败响应携带自助入口标识——有权限的 owner 直接进入清除确认
        openClearSelfLoop(ss.event_seq || redispatch.seq, ss.reason_code)
      }
      G.app.showToast(
        t('redispatch_toast_failed', { msg: (e.detail && e.detail.message) || e.message || e })
      )
    })
}
const localRetry = reactive({ open: false, seq: 0 })
function doLocalRetry() {
  localRetry.open = false
  G.API.post('/events/' + localRetry.seq + '/redispatch?local_only=true')
    .then(function () {
      G.app.showToast(t('local_retry_toast_success'))
      G.app.nav('event', localRetry.seq)
    })
    .catch(function (e) {
      G.app.showToast(
        t('local_retry_toast_failed', { msg: (e.detail && e.detail.message) || e.message || e })
      )
    })
}
const a2aRedo = reactive({
  open: false,
  seq: 0,
  sel: '',
  inScene: [],
  doneAgents: [],
  next: '',
  hasSceneInfo: false,
})
function openA2aRedo(seq) {
  G.API.get('/events/' + seq + '/a2a-redo/scene')
    .then(function (s) {
      showA2aRedo(seq, s || {})
    })
    .catch(function () {
      showA2aRedo(seq, {})
    })
}
function showA2aRedo(seq, sceneInfo) {
  const agents = STAGE_ORDER
  a2aRedo.seq = seq
  a2aRedo.inScene = (sceneInfo.agents_in_scene || []).map(toRole)
  a2aRedo.doneAgents = (sceneInfo.upstream_agents || []).map(toRole)
  a2aRedo.next = toRole(sceneInfo.next_agent || '')
  a2aRedo.hasSceneInfo = a2aRedo.inScene.length > 0
  a2aRedo.sel = a2aRedo.next && agents.includes(a2aRedo.next) ? a2aRedo.next : ''
  a2aRedo.open = true
}
function pickA2aRedo(a) {
  if (a2aRedo.hasSceneInfo && !a2aRedo.inScene.includes(a)) return
  a2aRedo.sel = a
}
function doA2aRedo() {
  const agent = a2aRedo.sel
  const seq = a2aRedo.seq
  if (!agent) return
  const fire = function () {
    a2aRedo.open = false
    G.API.post('/events/' + seq + '/a2a-redo', { agent: toLegacy(agent) })
      .then(function (d) {
        if (d && d.skipped) G.app.showToast(t('a2a_redo_skipped', { reason: d.skipped }))
        else if (d && d.seq) {
          G.app.showToast(t('a2a_redo_success', { seq: d.seq }))
          G.app.nav('event', d.seq)
        } else
          G.app.showToast(
            t('a2a_redo_failed', { msg: (d && (d.error || d.message)) || t('a2a_redo_unknown') })
          )
      })
      .catch(function (e) {
        G.app.showToast(
          t('a2a_redo_failed', { msg: (e.detail && e.detail.message) || e.message || e })
        )
      })
  }
  if (a2aRedo.doneAgents.includes(agent)) {
    G.app.showConfirm(t('a2a_redo_confirm'), fire, { danger: true })
    return
  }
  fire()
}

// ── 终止 ──
function doTerminateEvent(seq) {
  G.API.post('/events/' + seq + '/terminate')
    .then(function () {
      G.app.showToast(t('task_terminated_sent'))
      G.API.get('/events/detail/' + seq).then(function (d) {
        data.value = d
      })
    })
    .catch(function (e) {
      G.app.showToast(t('terminate_failed', { msg: e.message || e }))
    })
}

// ── 任务日志模态（SSE 实时 + 内联）──
const taskLog = reactive({
  open: false,
  inline: false,
  title: '',
  taskId: '',
  seq: 0,
  following: true,
  statusHtml: '',
  infoHtml: '',
  logHtml: '',
  inlineHtml: '',
  inlineCount: 0,
  hasMsg: false,
})
const killBtnVisible = ref(false)
let tlAborter = null
let tlWaitTimer = null
// Issue #3812：任务日志弹窗状态轮询（5s）——401 即停机，非 401 连续 3 次降频 15s
const TL_POLL_INTERVAL_MS = 5000
const TL_POLL_DEGRADE_MS = 15000
function tlStatus(text, color) {
  taskLog.statusHtml = '<span style="color:' + (color || 'var(--t3)') + '">' + esc(text) + '</span>'
}
function tlLine(payload) {
  const type = payload.type || 'log'
  const time = payload.created_at
    ? '<span style="color:var(--wb-muted,#6e6e73);margin-right:6px;font-size:13px">' +
      fmtLocalTime(payload.created_at).substring(11, 19) +
      '</span>'
    : ''
  if (type === 'tool_use') {
    let inputHtml = ''
    try {
      inputHtml =
        '<div style="margin:4px 0 4px 24px;white-space:pre-wrap;word-break:break-all;color:var(--wb-muted,#6e6e73);font-size:13px">' +
        esc(JSON.stringify(payload.input || {}, null, 2)) +
        '</div>'
    } catch (e) {
      /* ignore */
    }
    return (
      '<div style="margin-bottom:8px">' +
      time +
      '🔧 <span style="color:var(--wb-blue,#0071e3);font-weight:600">' +
      esc(payload.tool || 'tool') +
      '</span>' +
      inputHtml +
      '</div>'
    )
  }
  const icon =
    type === 'error'
      ? '❌'
      : type === 'task:retry'
        ? '↻'
        : type === 'reasoning'
          ? '🤔'
          : type === 'step_start'
            ? '▶'
            : type === 'step_finish'
              ? '✅'
              : type === 'text'
                ? '💬'
                : '·'
  const color =
    type === 'error'
      ? 'var(--r,#dc2828)'
      : type === 'task:retry'
        ? 'var(--or,#ea5a0c)'
        : type === 'reasoning'
          ? 'var(--wb-muted,#6e6e73)'
          : 'var(--wb-ink,#1d1d1f)'
  return (
    '<div style="margin-bottom:8px">' +
    time +
    icon +
    ' <span style="color:' +
    color +
    ';white-space:pre-wrap;word-break:break-all">' +
    esc(payload.content || '') +
    '</span></div>'
  )
}
// Issue #701：设备显示名唯一来源 runtime_credentials.name，空名统一占位「未命名设备」
function logWorkerName(v) {
  const s = String(v || '').trim()
  if (s) return s
  const lbl = tc('unnamed_worker')
  return lbl && lbl !== 'unnamed_worker' ? lbl : '未命名设备'
}
function fmtTok(v) {
  v = Number(v) || 0
  return v >= 1e6 ? (v / 1e6).toFixed(1) + 'M' : v >= 1000 ? (v / 1000).toFixed(1) + 'K' : String(v)
}
// Issue #1255：执行模型 + 该任务真实 token 明细（主模型内联 ↑in ↓out，其余模型收成 +N 悬浮）。
// 与老页 events.js 的 _tlLoadInfo 同口径；Vue 移植时整段丢失，实时日志只剩 CPU/MEM。
function logModelSegment(info) {
  if (!info.model) {
    // Issue #6456：与事件详情同一状态机——running 是「待采集」，不是「未知」
    const st = info.model_state || ''
    const kv = MODEL_STATE_KEYS[st] || MODEL_STATE_KEYS.unknown
    // unknown 词条本身已含「模型」语义，再拼前缀会渲染成「模型 模型未知」；
    // 空串（后端未附 model_state）同属缺省，不得拼接。
    if (!st || st === 'unknown')
      return (
        '🧠 <span class="ts t3">' + esc(modelText(kv[0], kv[1])) + '</span>'
      )
    return (
      '🧠 <span style="color:var(--t3)">' +
      esc(modelText('model', '模型')) +
      ' ' +
      esc(modelText(kv[0], kv[1])) +
      '</span>'
    )
  }
  const ms = Array.isArray(info.models) ? info.models : []
  const top = ms.find(function (m) {
    return m && m.model === info.model
  }) || ms[0] || null
  let out = '🧠 ' + esc(info.model)
  if (info.model_source === 'config')
    out += ' <span class="ts t3">' + esc(modelText('model_inferred', '配置推断')) + '</span>'
  if (top && (top.input || top.output))
    out +=
      ' <span style="color:var(--t3)">· ↑' +
      fmtTok(top.input) +
      ' ↓' +
      fmtTok(top.output) +
      '</span>'
  const others = ms.filter(function (m) {
    return m && m.model !== info.model
  })
  const tip = others
    .map(function (m) {
      return m.model + ' (↑' + fmtTok(m.input) + ' ↓' + fmtTok(m.output) + ')'
    })
    .join('、')
  if (tip) out += ' <span class="t3" title="' + esc(tip) + '">+' + others.length + '</span>'
  return out
}
function openTaskLogModal(taskId, title) {
  closeTaskLog()
  taskLog.open = true
  taskLog.inline = false
  taskLog.taskId = taskId
  taskLog.title = title || taskId
  taskLog.seq = 0
  taskLog.following = true
  taskLog.logHtml = ''
  taskLog.hasMsg = false
  tlStatus(t('status_connecting'))
  G.API.get('/task-logs/' + encodeURIComponent(taskId) + '/info')
    .then(function (info) {
      if (!info) return
      const bits = []
      if (info.agent_name)
        bits.push(
          '🤖 ' +
            esc(info.agent_name) +
            (info.agent_version
              ? ' <span style="color:var(--t3)">v' + esc(info.agent_version) + '</span>'
              : '')
        )
      // [B5 沙箱迁移 → spec 2026-11-14 cred_uid8 修正] 云沙箱引擎：🖥 Provider 名 + #cred_uid8
      // （title 留 systemctl 服务名线索；服务名实为 sandbox-worker-<credential_uid 前 8 位>，
      //  非 credential_id——走读误判已勘误，spec 2026-11-14-eventview-cred-uid8-fix）
      if (info.sandbox_provider)
        bits.push(
          '🖥 ' +
            esc(info.sandbox_provider) +
            (info.credential_uid8
              ? ' <span style="color:var(--t3)" title="Credential (systemctl: sandbox-worker-' +
                esc(info.credential_uid8) +
                ')">#' +
                esc(info.credential_uid8) +
                '</span>'
              : '')
        )
      // 🌐 沙箱 id 位本期不激活（spec 拍板②：task→sandbox 关联键未核，后端不下发 sandbox_id）
      if (info.sandbox_id) bits.push('🌐 ' + esc(info.sandbox_id))
      if (info.device_name) bits.push('🖥 ' + esc(info.device_name))
      if (info.last_ip) bits.push('🌐 ' + esc(info.last_ip))
      if (info.owner_name) bits.push('👤 ' + esc(info.owner_name))
      if (info.spec) bits.push('⚙️ ' + esc(info.spec))
      bits.push(logModelSegment(info))
      // [B5 沙箱迁移] 云沙箱引擎的心跳指标是 worker 宿主机的（非沙箱容器）——不展示防语义误导
      if (info.cpu_percent && !info.sandbox_provider)
        bits.push('📊 CPU ' + Number(info.cpu_percent).toFixed(1) + '%')
      if (info.memory_percent && !info.sandbox_provider)
        bits.push('💾 MEM ' + Number(info.memory_percent).toFixed(1) + '%')
      // 派发期声明的变量缺失/不可用（仅变量名，任务详情快照携带）
      if (info.dispatch_env_missing && info.dispatch_env_missing.length)
        bits.push(
          '⚠️ ' +
            esc(t('log_env_missing')) +
            ': ' +
            esc(info.dispatch_env_missing.join(', '))
        )
      taskLog.infoHtml = bits
        .map(function (b) {
          return '<span>' + b + '</span>'
        })
        .join('')
    })
    .catch(function () {
      /* ignore：与老代码同款静默降级 */
    })
  taskLogStream()
  tlCheckTaskStatus()
  tlStatusPoller.start()
}
function openTaskLog(taskId, title) {
  openTaskLogModal(taskId, title)
}
async function taskLogStream() {
  const token = (await G.API.ensureTokenValid()) || ''
  const ac = new AbortController()
  tlAborter = ac
  fetch('/api/task-logs/' + encodeURIComponent(taskLog.taskId) + '/stream?since=' + taskLog.seq, {
    headers: { Authorization: 'Bearer ' + token },
    signal: ac.signal,
  })
    .then(function (resp) {
      if (!resp.ok) {
        // Issue #3812：状态码挂到 error 上，供 catch 区分 401（停机）与网络抖动（重连）
        const httpErr = new Error('HTTP ' + resp.status)
        httpErr.status = resp.status
        throw httpErr
      }
      tlStatus(t('status_connected'), 'var(--g, #2ecc71)')
      taskLog.hasMsg = false
      const reader = resp.body.getReader()
      const dec = new TextDecoder()
      let buf = ''
      function read() {
        return reader.read().then(function (_a2) {
          const done = _a2.done,
            value = _a2.value
          if (done) {
            tlStatus(t('status_stream_end'), 'var(--t3)')
            killBtnVisible.value = false
            return
          }
          buf += dec.decode(value, { stream: true })
          const parts = buf.split('\n\n')
          buf = parts.pop()
          for (const part of parts) {
            if (!part.startsWith('data: ')) continue
            let evt
            try {
              evt = JSON.parse(part.slice(6))
            } catch (e) {
              continue
            }
            if (typeof evt.seq === 'number' && evt.seq <= taskLog.seq) continue
            taskLog.seq =
              typeof evt.seq === 'number' && evt.seq > taskLog.seq ? evt.seq : taskLog.seq
            if (!taskLog.hasMsg) {
              taskLog.hasMsg = true
              tlStatus(t('status_connected'), 'var(--g, #2ecc71)')
            }
            taskLog.logHtml += tlLine(evt)
            if (taskLog.following)
              nextTick(function () {
                const el = document.querySelector('.ev__tl-body')
                if (el) el.scrollTop = el.scrollHeight
              })
          }
          return read()
        })
      }
      return read()
    })
    .catch(function (err) {
      if (err && err.name === 'AbortError') return
      tlStatus(t('status_disconnected'), 'var(--r, #e74c3c)')
      // Issue #3812：日志流是裸 fetch（不走 api.js 401 链路），旧实现在 token 已失效时
      // 每 2s 重连一次 = 又一条静默 401 循环。401 → 判失效停机，不再重连；网络抖动仍重连。
      if (err && (err.status === 401 || err.status === '401')) {
        markSessionExpired()
        return
      }
      if (sessionExpired.value) return
      setTimeout(function () {
        if (taskLog.open && !taskLog.inline) taskLogStream()
      }, 2000)
    })
}
function tlCheckTaskStatus() {
  if (!taskLog.taskId || taskLog.inline) return
  G.API.get('/runtime/tasks/' + encodeURIComponent(taskLog.taskId) + '/status')
    .then(function (d) {
      tlStatusPoller.noteSuccess()
      if (!d || !d.status) return
      killBtnVisible.value = d.status === 'running' || d.status === 'dispatched'
    })
    .catch(function (e) {
      // Issue #3812：旧实现同款静默降级，但 401 现在会停机（不再每 5s 白打点）
      tlStatusPoller.noteError(e)
    })
}
const tlStatusPoller = createSessionPoller({
  intervalMs: TL_POLL_INTERVAL_MS,
  degradeIntervalMs: TL_POLL_DEGRADE_MS,
  tick: tlCheckTaskStatus,
  onSessionExpired: markSessionExpired,
  onSessionRestored: resumeAfterSessionRestored,
})
function terminateCurrentTask() {
  if (!taskLog.taskId) return
  G.API.post('/runtime/tasks/' + encodeURIComponent(taskLog.taskId) + '/cancel')
    .then(function () {
      tlStatus(t('status_terminating'), 'var(--r, #e74c3c)')
      killBtnVisible.value = false
    })
    .catch(function (e) {
      G.app.showToast(t('terminate_failed', { msg: e.message || e }))
    })
}
function copySeq() {
  const seq = data.value && data.value.seq
  if (!seq) return
  const text = '#' + seq
  const ok = function () {
    G.app.showToast(t('seq_copied', { seq: seq }))
  }
  const fail = function () {
    G.app.showToast(t('seq_copy_failed'))
  }
  if (G.window.navigator.clipboard && G.window.navigator.clipboard.writeText) {
    G.window.navigator.clipboard.writeText(text).then(ok, fail)
  } else {
    const ta = document.createElement('textarea')
    ta.value = text
    document.body.appendChild(ta)
    ta.select()
    try {
      document.execCommand('copy')
      ok()
    } catch (e) {
      fail()
    }
    ta.remove()
  }
}
function copyTaskLog() {
  const el = document.querySelector('.ev__tl-body')
  if (!el) return
  const txt = el.innerText
  if (G.window.navigator.clipboard && G.window.navigator.clipboard.writeText) {
    G.window.navigator.clipboard.writeText(txt).then(
      function () {
        G.app.showToast(t('log_copied'))
      },
      function () {
        G.app.showToast(t('log_copy_failed'))
      }
    )
  } else {
    const ta = document.createElement('textarea')
    ta.value = txt
    document.body.appendChild(ta)
    ta.select()
    try {
      document.execCommand('copy')
      G.app.showToast(t('log_copied'))
    } catch (e) {
      G.app.showToast(t('log_copy_failed'))
    }
    ta.remove()
  }
}
function openInlineLog(seq, title) {
  closeTaskLog()
  if (!seq) return
  G.API.get('/events/detail/' + seq)
    .then(function (d) {
      const logs = d.agent_logs || []
      let bodyHtml
      if (logs.length) {
        bodyHtml = logs
          .map(function (l) {
            if (!l) return ''
            const type = l.type || 'log'
            const time = l.time
              ? '<span style="color:var(--wb-muted,#6e6e73);margin-right:6px">' +
                (l.time.substring(11, 19) || '') +
                '</span>'
              : ''
            const msg = l.msg || ''
            if (type === 'tool_use') {
              let toolName = msg
              let inputHtml = ''
              try {
                const parsed = JSON.parse(msg)
                if (parsed.tool) toolName = esc(parsed.tool)
                if (parsed.input)
                  inputHtml =
                    '<div style="margin:4px 0 4px 24px;white-space:pre-wrap;word-break:break-all;color:var(--wb-muted,#6e6e73);font-size:13px">' +
                    esc(JSON.stringify(parsed.input, null, 2)) +
                    '</div>'
              } catch (e) {
                /* ignore */
              }
              return (
                '<div style="margin-bottom:8px">' +
                time +
                '🔧 <span style="color:var(--wb-blue,#0071e3);font-weight:600">' +
                toolName +
                '</span>' +
                inputHtml +
                '</div>'
              )
            }
            const icon =
              type === 'error'
                ? '❌'
                : type === 'task:retry'
                  ? '↻'
                  : type === 'reasoning'
                    ? '🤔'
                    : type === 'step_start'
                      ? '▶'
                      : type === 'text'
                        ? '💬'
                        : '·'
            const color =
              type === 'error'
                ? 'var(--r,#dc2828)'
                : type === 'task:retry'
                  ? 'var(--or,#ea5a0c)'
                  : type === 'reasoning'
                    ? 'var(--wb-muted,#6e6e73)'
                    : 'var(--wb-ink,#1d1d1f)'
            return (
              '<div style="margin-bottom:8px">' +
              time +
              icon +
              ' <span style="color:' +
              color +
              ';white-space:pre-wrap;word-break:break-all">' +
              esc(msg) +
              '</span></div>'
            )
          })
          .join('')
      } else {
        bodyHtml =
          '<div style="margin-bottom:8px">❌ <span style="color:var(--r,#dc2828);white-space:pre-wrap;word-break:break-all">' +
          esc(d.result || t('no_inline_log')) +
          '</span></div>'
      }
      taskLog.open = true
      taskLog.inline = true
      taskLog.title = title || 'seq#' + seq
      taskLog.inlineCount = logs.length
      taskLog.inlineHtml = bodyHtml
    })
    .catch(function (e) {
      G.app.showToast(t('load_log_failed', { msg: e.message }))
    })
}
function closeTaskLog() {
  taskLog.open = false
  if (tlAborter) {
    tlAborter.abort()
    tlAborter = null
  }
  if (tlWaitTimer) {
    clearTimeout(tlWaitTimer)
    tlWaitTimer = null
  }
  tlStatusPoller.stop()
  killBtnVisible.value = false
  tlFs.value = false
}
G.window.openTaskLog = openTaskLog
G.window.closeTaskLog = closeTaskLog

// 全屏切换（task log）
const tlFs = ref(false)
function toggleTaskLogFullscreen() {
  tlFs.value = !tlFs.value
}

// Esc 退出全屏（对话/任务日志），与事件页 v1 的键位一致
function onFsKeydown(e) {
  if (e.key !== 'Escape') return
  if (tlFs.value) tlFs.value = false
  if (convFs.value) convFs.value = false
}

onBeforeUnmount(function () {
  stopPoll()
  closeTaskLog()
  detailPoller.dispose()
  tlStatusPoller.dispose()
  G.window.removeEventListener('grape:session-expired', markSessionExpired)
  G.window.removeEventListener('grape:session-restored', resumeAfterSessionRestored)
  document.removeEventListener('keydown', onFsKeydown)
  if (convStreamAbort) convStreamAbort.abort()
  stopConvPoll()
  stopConvProgress()
  clearTimeout(clearConvReadyTimer)
  clearTimeout(projectDelReadyTimer)
})

onMounted(function () {
  document.addEventListener('keydown', onFsKeydown)
  // Issue #3812：api.js 401 清 token 后广播；本页收到即停机 + 亮横幅（幂等），
  // 重新登录（失效→恢复跳变）后仅回启仍处于打开态的详情/日志。
  G.window.addEventListener('grape:session-expired', markSessionExpired)
  G.window.addEventListener('grape:session-restored', resumeAfterSessionRestored)
  if (redirectIfTrace(data.value)) return
  if (data.value.seq) {
    lastFp = fingerprint(data.value)
    loadConversation()
    startPoll(data.value)
  }
})
</script>

<style scoped>
.ev {
  min-height: 100%;
}
/* Issue #3812：会话失效横幅（与看板 #3734 的 isk-session-banner 同款视觉，文档流内，
   不遮挡详情内容；按钮复用存量 bt bt-p bt-s） */
.ev-session-banner {
  position: relative;
  z-index: 6;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
  margin-bottom: 10px;
  padding: 6px 12px;
  background: color-mix(in srgb, var(--c-issue) 14%, transparent);
  color: var(--c-issue);
  font-size: 12px;
}
.ev__back {
  margin-bottom: 12px;
}
.ev__grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 14px;
  height: calc(100vh - 160px);
  overflow: hidden;
}
.ev__main {
  padding: 16px 20px;
  display: flex;
  flex-direction: column;
  overflow-x: hidden;
  overflow-y: auto;
}
.ev__navbar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
  margin-bottom: 10px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--b);
}
.ev__seq {
  font-size: 12px;
  font-weight: 600;
}
.ev__seqcopy {
  margin-left: 4px;
  padding: 0 4px;
  font-size: 11px;
  color: var(--a);
  background: transparent;
  border: 1px solid var(--b);
  border-radius: 4px;
  cursor: pointer;
}
.ev__feedback {
  margin-left: auto;
}
/* Issue #5415：阶段徽标 + 流水线入口 */
.ev__navactions {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 8px;
}
.ev__stagebadge {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 2px 8px;
  border: 0;
  border-radius: 4px;
  color: var(--wb-muted, #6e6e73);
  background: #eeeef1;
  font-size: 11px;
  font-weight: 400;
  line-height: 1.55;
  white-space: nowrap;
}
.ev__stagebadge--aligner { color: #1d5db3; background: #e8f1fd; }
.ev__stagebadge--planner { color: #c53030; background: #fdecec; }
.ev__stagebadge--generator { color: #b26a00; background: #fff4e3; }
.ev__stagebadge--validator { color: #8b3fbf; background: #f6ecfc; }
.ev__stagebadge--releaser { color: #1f8a3b; background: #e6f6ec; }
.ev__nonpipeline {
  font-size: 11px;
  color: var(--t3);
  padding: 1px 8px;
  border-radius: 999px;
  background: var(--chip-bg, rgba(120, 120, 128, 0.12));
  white-space: nowrap;
}
.ev__section {
  flex-shrink: 0;
  margin-bottom: 8px;
}
.ev__secheader {
  display: flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  padding: 6px 0;
  user-select: none;
}
/* 箭头导航的作用域提示：说明左右箭头只在「同需求」内跳（2026-11-20） */
.ev__navscope {
  font-size: 11px;
  color: var(--t3);
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--chip-bg, rgba(120, 120, 128, 0.12));
  white-space: nowrap;
}
.ev-arrow {
  font-size: 10px;
  transition: transform var(--popover-ready-delay);
  display: inline-block;
}
.ev__arrowOpen {
  transform: rotate(90deg);
}
.ev__sectitle {
  font-size: 12px;
  font-weight: 600;
}
.ev__secmeta {
  font-size: 11px;
  margin-left: auto;
}
/* 次要按钮（全屏/日志工具）：白底 + 灰描边 + 墨字，hover 中性加深 */
.ev__fsbtn {
  border: 1px solid var(--b);
  background: var(--c);
  color: var(--t);
  border-radius: 10px;
  padding: 3px 12px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition:
    background 0.18s,
    color 0.18s,
    border-color 0.18s;
}
.ev__fsbtn:hover {
  background: color-mix(in srgb, var(--t) 6%, var(--c));
  border-color: color-mix(in srgb, var(--t) 16%, var(--b));
  color: var(--t);
}
.ev__ctxgrid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 14px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--b);
}
.ev__h3 {
  font-size: 12px;
  font-weight: 600;
  margin-bottom: 6px;
}
.ev__ctxlines {
  line-height: 1.6;
}
.ev__infolines {
  font-size: 11px;
  color: var(--t2);
  line-height: 1.8;
}
/* 门禁徽标：老页在信息区恒隐藏（模板 display:none 且无人打开），状态由右侧对话面板表达 */
.ev__infolines #convGate {
  display: none;
}
.ev__lbl {
  color: var(--t3);
}
.ev__link {
  color: var(--a);
  text-decoration: underline;
}
.ev__promptbody {
  max-height: 400px;
  overflow-y: auto;
  background: #000;
  color: var(--on-accent);
  border-radius: 8px;
  padding: 14px 18px 28px;
  font-size: 14px;
  font-family: 'JetBrains Mono', 'Fira Code', 'Cascadia Code', Consolas, Menlo, monospace;
  line-height: 1.75;
  letter-spacing: 0.2px;
  white-space: pre-wrap;
  word-break: break-all;
}
.ev__promptcontent {
  color: #e0e6f0;
}
.ev__proctitle {
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 6px;
  flex-shrink: 0;
}
.ev__processing {
  flex: 1 0 auto;
  overflow-y: auto;
  background: var(--bg);
  color: var(--t);
  border-radius: 8px;
  padding: 14px;
  font-size: 13px;
  line-height: 1.6;
}
.ev__outcome {
  padding: 10px;
  font-size: 11px;
  flex-shrink: 0;
}
.ev__outcometitle {
  font-size: 11px;
  font-weight: 600;
  margin-bottom: 4px;
  color: var(--a);
}
.ev__outcomeblock {
  margin-top: 2px;
}
.ev__kcards {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 4px;
}
.ev__flowrow {
  padding: 3px 0;
  border-bottom: 1px dashed var(--b);
}
/* 对话面板 */
.ev__convpanel {
  padding: 14px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  height: 100%;
  overflow: hidden;
}
/* 对话全屏：CSS 类切换（DOM 不搬运），沿用事件页 v1 的 fixed 铺满语义 */
.ev__convpanel--fs {
  position: fixed;
  inset: 0;
  z-index: 1001;
  height: auto;
  border-radius: 0;
  border: none;
  padding: 18px;
  box-sizing: border-box;
  background: var(--bg, #11151c);
}
.ev__convhdr {
  flex-shrink: 0;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.ev__convtitle {
  font-size: 12px;
  font-weight: 600;
  margin: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  flex: 1;
}
.ev__convbtns {
  display: flex;
  gap: 6px;
  align-items: center;
  flex-shrink: 0;
}
/* 删除/危险（清空对话）：白底 + 红描边 + 红字，hover 实心红 */
.ev__clearbtn {
  border: 1px solid color-mix(in srgb, var(--r) 55%, transparent);
  background: var(--c);
  color: var(--r);
  border-radius: 10px;
  padding: 3px 12px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
  transition:
    background 0.18s,
    color 0.18s,
    border-color 0.18s;
}
.ev__clearbtn:hover {
  background: var(--r);
  border-color: var(--r);
  color: var(--on-accent);
}
.ev__convmsgs {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 8px;
  font-size: 12px;
}
.ev__bubblerow {
  display: flex;
  justify-content: flex-start;
}
.ev__bubblerow--mine {
  justify-content: flex-end;
}
.ev__sysbubble {
  max-width: 92%;
  padding: 5px 10px;
  border-radius: 8px;
  font-size: 11px;
  color: var(--t2);
  background: var(--chip-bg);
  text-align: center;
  line-height: 1.4;
}
.ev__bubble {
  max-width: 85%;
  padding: 8px 10px;
  border-radius: 8px;
  font-size: 12px;
  line-height: 1.5;
  background: var(--bg);
  color: var(--t);
  border: 1px solid var(--b);
}
.ev__bubble--mine {
  background: var(--a);
  color: var(--on-accent);
  border: none;
}
.ev__bubble--progress {
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--t2);
}
.ev__progress-text {
  font-size: 12px;
}
.ev__convhint {
  color: var(--t3);
  font-size: 11px;
}
.ev__convinput {
  display: flex;
  gap: 6px;
  flex-shrink: 0;
}
.ev__convinput textarea {
  flex: 1;
  padding: 6px 10px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 12px;
  background: var(--bg);
  resize: vertical;
  max-height: 120px;
  overflow-y: auto;
}
/* 任务日志模态 */
.ev__tl-overlay {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.6);
  z-index: 1001;
  display: flex;
  align-items: center;
  justify-content: center;
}
.ev__tl-box {
  width: min(960px, 94vw);
  height: min(720px, 90vh);
  background: var(--bg, #11151c);
  border: 1px solid var(--b, #2a3140);
  border-radius: 10px;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  box-shadow: 0 10px 40px rgba(0, 0, 0, 0.5);
}
.ev__tl-box:fullscreen {
  width: 100vw;
  height: 100vh;
  border-radius: 0;
}
/* 任务日志全屏（按钮切换，不依赖浏览器 Fullscreen API） */
.ev__tl-box--fs {
  width: 100vw;
  height: 100vh;
  max-width: none;
  max-height: none;
  border-radius: 0;
  border: none;
}
.ev__tl-hdr {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 14px;
  border-bottom: 1px solid var(--b, #2a3140);
  flex-shrink: 0;
}
.ev__tl-title {
  font-size: 13px;
  font-weight: 600;
}
.ev__tl-sub {
  color: var(--t3);
  font-weight: 400;
}
.ev__tl-status {
  font-size: 11px;
  margin-left: auto;
}
/* 内联日志：老页在标题栏显示「N 条」（events.js openInlineLog），Vue 移植时漏掉 */
.ev__tl-count {
  font-size: 11px;
  margin-left: auto;
  color: var(--t3);
}
/* 日志弹窗工具按钮（Teleport 到 body，不进 #pageContent，所以样式只能写这里）*/
.ev__tl-btn {
  border: 1px solid var(--b);
  background: var(--c);
  color: var(--t);
  border-radius: 10px;
  padding: 3px 12px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition:
    background 0.18s,
    color 0.18s,
    border-color 0.18s;
}
.ev__tl-btn:hover {
  background: color-mix(in srgb, var(--t) 6%, var(--c));
  border-color: color-mix(in srgb, var(--t) 16%, var(--b));
  color: var(--t);
}
.ev__tl-kill {
  border-color: color-mix(in srgb, var(--r) 55%, transparent);
  color: var(--r);
}
.ev__tl-kill:hover {
  background: var(--r);
  border-color: var(--r);
  color: var(--on-accent);
}
.ev__tl-info {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
  padding: 7px 14px;
  border-bottom: 1px solid var(--b, #2a3140);
  flex-shrink: 0;
  font-size: 11px;
  color: var(--t2, #8a94a6);
}
.ev__tl-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  background: #000;
  color: var(--on-accent);
  padding: 14px 18px;
  font-size: 15px;
  font-family:
    'JetBrains Mono', 'Fira Code', 'Cascadia Code', 'Source Code Pro', 'SF Mono', Consolas,
    'Liberation Mono', Menlo, monospace;
  line-height: 1.75;
  letter-spacing: 0.2px;
}
/* 玻璃弹窗（重派发/A2A/本机重试） */
.ev__glass-mask {
  position: fixed;
  inset: 0;
  z-index: 1001;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(0, 0, 0, 0.45);
  backdrop-filter: blur(6px);
}
.ev__glass {
  width: 340px;
  background: var(--glass-strong);
  backdrop-filter: blur(28px);
  border-radius: 18px;
  border: 1px solid var(--hairline);
  box-shadow:
    0 24px 64px rgba(0, 0, 0, 0.5),
    0 2px 8px rgba(0, 0, 0, 0.24);
  overflow: hidden;
  padding: 18px 20px 14px;
}
.ev__glass-ic {
  width: 34px;
  height: 34px;
  border-radius: 10px;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 17px;
  flex-shrink: 0;
  margin-bottom: 10px;
}
.ev__glass-ic--orange {
  background: var(--y);
  box-shadow: 0 4px 12px color-mix(in srgb, var(--y) 30%, transparent);
}
.ev__glass-ic--blue {
  background: var(--a);
  box-shadow: 0 4px 12px color-mix(in srgb, var(--a) 30%, transparent);
}
.ev__glass-ic--green {
  background: var(--g-fill);
  box-shadow: 0 4px 12px color-mix(in srgb, var(--g) 30%, transparent);
}
.ev__glass-title {
  font-size: 14px;
  font-weight: 700;
  color: var(--t, #1d1d1f);
  letter-spacing: -0.2px;
}
.ev__glass-sub {
  font-size: 11px;
  color: var(--t3, #86868b);
}
.ev__glass-desc {
  font-size: 12px;
  color: var(--t2, #6e6e73);
  line-height: 1.6;
  margin-bottom: 14px;
}
.ev__glass-btns {
  display: flex;
  gap: 8px;
  justify-content: flex-end;
}
.ev__glass-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--t2, #6e6e73);
  margin-bottom: 6px;
}
.ev__glass-input {
  width: 100%;
  box-sizing: border-box;
  resize: vertical;
  min-height: 64px;
  margin-bottom: 14px;
  padding: 8px 10px;
  border-radius: 10px;
  border: 1px solid var(--hairline);
  background: var(--bg);
  color: var(--t, #1d1d1f);
  font-size: 12px;
  line-height: 1.5;
  font-family: inherit;
}
.ev__a2a-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 14px;
}
.ev__a2a-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  border-radius: 12px;
  cursor: pointer;
  border: 1px solid var(--b);
  background: color-mix(in srgb, var(--c) 60%, transparent);
  transition: all 0.15s;
}
.ev__a2a-item--sel {
  border-color: color-mix(in srgb, var(--a) 45%, transparent);
  background: color-mix(in srgb, var(--a) 8%, transparent);
}
.ev__a2a-item--off {
  opacity: 0.4;
  cursor: not-allowed;
  background: var(--chip-bg);
}
.ev__a2a-ic {
  font-size: 15px;
}
.ev__a2a-name {
  font-size: 12px;
  font-weight: 600;
  color: var(--t, #1d1d1f);
}
.ev__a2a-hint {
  font-size: 10px;
  color: var(--t3, #86868b);
  margin-left: auto;
}
.ev__a2a-warn {
  font-size: 10px;
  color: var(--y);
  margin-left: auto;
}
.ev__a2a-cur {
  font-size: 11px;
  color: var(--a, #0071e3);
  margin-left: auto;
}
.ev__centerpop {
  left: 50% !important;
  top: 50% !important;
}

/* ── 事件详情：对齐工作台视觉规范 ── */
.ev {
  color: var(--wb-ink, #1d1d1f);
  font-family: -apple-system, huaweisans, "Helvetica Neue", Helvetica, Arial,
    "PingFang SC", "Hiragino Sans GB", stheiti, "Microsoft YaHei", "Microsoft JhengHei", simsun, sans-serif;
  font-size: 13px;
  line-height: 1.55;
}
.ev__grid { gap: 12px; }
.ev .ev__main,
.ev .ev__convpanel {
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 14px;
  background: var(--c);
  box-shadow: none;
}
.ev .ev__main { padding: 18px 20px; }
.ev .ev__convpanel { padding: 16px; gap: 12px; }
.ev__navbar {
  gap: 8px;
  margin-bottom: 12px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--wb-line, #ececee);
}
.ev__seq { color: var(--wb-muted, #6e6e73); font-size: 12px; font-weight: 600; }
.ev__seqcopy {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  margin-left: 4px;
  padding: 0;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 6px;
  background: var(--c);
  color: var(--wb-muted, #6e6e73);
  font-size: 11px;
  line-height: 1;
  transition: background-color .14s ease, color .14s ease;
}
.ev__seqcopy:hover { background: var(--wb-side, #f7f7f8); color: var(--wb-ink, #1d1d1f); }
.ev__nonpipeline,
.ev__navscope {
  padding: 2px 8px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 4px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-muted, #6e6e73);
  font-size: 11px;
  line-height: 1.4;
}
.ev__section { margin-bottom: 4px; }
.ev__secheader {
  gap: 8px;
  padding: 8px 0;
  border-radius: 8px;
}
.ev__sectitle { color: var(--wb-ink, #1d1d1f); font-size: 13px; font-weight: 600; }
.ev__secmeta { color: var(--wb-subtle, #86868b); font-size: 12px; }
.ev-arrow { color: var(--wb-subtle, #86868b); font-size: 9px; }
.ev__ctxgrid {
  gap: 16px;
  padding: 2px 0 14px;
  border-bottom: 1px solid var(--wb-line, #ececee);
}
.ev__h3 {
  margin-bottom: 6px;
  color: var(--wb-muted, #6e6e73);
  font-size: 12px;
  font-weight: 600;
  line-height: 1.4;
}
.ev__ctxlines { color: var(--wb-muted, #6e6e73); font-size: 12px; line-height: 1.7; }
.ev__infolines { color: var(--wb-muted, #6e6e73); font-size: 12px; line-height: 1.75; }
.ev__infolines b { color: var(--wb-ink, #1d1d1f); font-weight: 600; }
.ev__lbl { color: var(--wb-subtle, #86868b); }
.ev__link { color: var(--wb-blue, #0071e3); text-decoration: none; }
.ev__link:hover { text-decoration: underline; }
.ev__promptbody {
  max-height: 400px;
  padding: 14px 16px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 10px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-ink, #1d1d1f);
  font-size: 12px;
  line-height: 1.7;
  letter-spacing: 0;
}
.ev__promptcontent { color: inherit; }
.ev__proctitle {
  margin-bottom: 10px;
  color: var(--wb-ink, #1d1d1f);
  font-size: 14px;
  font-weight: 600;
  line-height: 1.5;
}
.ev__processing {
  padding: 16px 18px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 12px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-ink, #1d1d1f);
  font-size: 13px;
  line-height: 1.7;
}
.ev__processing :deep(p) { margin: 0 0 8px; }
.ev__processing :deep(p:last-child) { margin-bottom: 0; }
.ev__processing :deep(ul),
.ev__processing :deep(ol) { margin: 0; padding-left: 18px; }
.ev__processing :deep(li) { margin: 3px 0; }
.ev__processing :deep(code) {
  padding: 1px 5px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 4px;
  background: var(--c);
  font-family: 'JetBrains Mono', 'Fira Code', 'Cascadia Code', Consolas, Menlo, monospace;
  font-size: 12px;
}
.ev .ev__outcome {
  margin-top: 12px;
  padding: 14px 16px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 12px;
  background: var(--c);
  box-shadow: none;
}
.ev__outcometitle { color: var(--wb-ink, #1d1d1f); font-size: 13px; font-weight: 600; }
.ev__flowrow { border-bottom-color: var(--wb-line, #ececee); font-size: 12px; }
.ev__convhdr { padding-bottom: 10px; border-bottom: 1px solid var(--wb-line, #ececee); }
.ev__convtitle { color: var(--wb-ink, #1d1d1f); font-size: 13px; font-weight: 600; }
.ev__convmsgs { gap: 10px; font-size: 12.5px; }
.ev__convhint { padding: 8px 2px; color: var(--wb-subtle, #86868b); font-size: 12px; line-height: 1.6; }
.ev__sysbubble {
  padding: 6px 10px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 8px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-muted, #6e6e73);
  font-size: 11.5px;
  line-height: 1.5;
}
.ev__bubble {
  max-width: 88%;
  padding: 9px 12px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 10px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-ink, #1d1d1f);
  font-size: 12.5px;
  line-height: 1.6;
}
.ev__bubble--mine {
  border-color: var(--wb-ink, #1d1d1f);
  background: var(--wb-ink, #1d1d1f);
  color: var(--c);
}
.ev__bubble--progress { color: var(--wb-muted, #6e6e73); }
.ev__convinput {
  align-items: flex-end;
  gap: 8px;
  padding: 6px 6px 6px 12px;
  border: 1px solid var(--wb-field-line, #e3e3e7);
  border-radius: 12px;
  background: var(--c);
  transition: border-color .14s ease, box-shadow .14s ease;
}
.ev__convinput:focus-within {
  border-color: var(--wb-blue, #0071e3);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, .12);
}
.ev__convinput textarea {
  box-sizing: border-box;
  flex: 1;
  min-width: 0;
  min-height: 32px;
  padding: 6px 0;
  border: 0;
  border-radius: 0;
  background: transparent;
  color: var(--wb-ink, #1d1d1f);
  font-family: inherit;
  font-size: 13px;
  line-height: 20px;
  overflow-y: hidden;
  resize: none;
  outline: none;
  box-shadow: none;
  transition: border-color .14s ease, box-shadow .14s ease;
}
.ev__convinput textarea::placeholder { color: var(--wb-subtle, #86868b); }
.ev__convinput textarea:focus {
  border-color: transparent;
  box-shadow: none;
}
.ev__convsend {
  flex-shrink: 0;
  box-sizing: border-box;
  height: 32px;
  min-height: 32px;
  padding: 0 14px;
  border: 1px solid var(--wb-ink, #1d1d1f);
  border-radius: 9px;
  background: var(--wb-ink, #1d1d1f);
  color: var(--c, #fff);
  font-family: inherit;
  font-size: 12px;
  font-weight: 600;
  line-height: 1;
  white-space: nowrap;
  cursor: pointer;
  transition: background .14s ease, border-color .14s ease, opacity .14s ease;
}
.ev__convsend:hover:not(:disabled) {
  border-color: color-mix(in srgb, var(--wb-ink, #1d1d1f) 82%, var(--c, #fff));
  background: color-mix(in srgb, var(--wb-ink, #1d1d1f) 82%, var(--c, #fff));
}
.ev__convsend:disabled {
  opacity: .35;
  cursor: not-allowed;
}

/* 任务日志 / 重派发等弹框对齐工作台弹窗规范 */
.ev__tl-overlay,
.ev__glass-mask {
  padding: 16px;
  background: rgba(0, 0, 0, .28);
  -webkit-backdrop-filter: none;
  backdrop-filter: none;
}
.ev__tl-box {
  width: min(960px, calc(100vw - 32px));
  height: min(760px, 86vh);
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 14px;
  background: var(--c);
  color: var(--wb-ink, #1d1d1f);
  box-shadow: 0 24px 60px -20px rgba(0, 0, 0, .4);
  font-family: -apple-system, huaweisans, "Helvetica Neue", Helvetica, Arial,
    "PingFang SC", "Hiragino Sans GB", stheiti, "Microsoft YaHei", "Microsoft JhengHei", simsun, sans-serif;
}
.ev__tl-hdr {
  gap: 10px;
  padding: 14px 18px;
  border-bottom: 1px solid var(--wb-line, #ececee);
}
.ev__tl-title { color: var(--wb-ink, #1d1d1f); font-size: 15px; font-weight: 700; line-height: 1.5; }
.ev__tl-sub,
.ev__tl-count,
.ev__tl-status { color: var(--wb-muted, #6e6e73); font-size: 12px; }
.ev__tl-info {
  gap: 16px;
  padding: 10px 18px;
  border-bottom: 1px solid var(--wb-line, #ececee);
  color: var(--wb-muted, #6e6e73);
  font-size: 12px;
  line-height: 1.6;
}
.ev__tl-body {
  padding: 16px 18px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-ink, #1d1d1f);
  font-size: 12.5px;
  line-height: 1.7;
  letter-spacing: 0;
}
.ev__glass {
  width: min(420px, calc(100vw - 32px));
  padding: 20px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 14px;
  background: var(--c);
  color: var(--wb-ink, #1d1d1f);
  box-shadow: 0 24px 60px -20px rgba(0, 0, 0, .4);
  -webkit-backdrop-filter: none;
  backdrop-filter: none;
  font-family: -apple-system, huaweisans, "Helvetica Neue", Helvetica, Arial,
    "PingFang SC", "Hiragino Sans GB", stheiti, "Microsoft YaHei", "Microsoft JhengHei", simsun, sans-serif;
}
.ev__glass-title { margin-bottom: 2px; color: var(--wb-ink, #1d1d1f); font-size: 15px; font-weight: 700; letter-spacing: 0; line-height: 1.5; }
.ev__glass-sub { color: var(--wb-subtle, #86868b); font-size: 12px; }
.ev__glass-desc { color: var(--wb-muted, #6e6e73); font-size: 12px; line-height: 1.6; }
.ev__glass-label { color: var(--wb-muted, #6e6e73); font-size: 12px; font-weight: 600; }
.ev__glass-input {
  min-height: 76px;
  padding: 9px 11px;
  border: 1px solid var(--wb-field-line, #e3e3e7);
  border-radius: 8px;
  background: var(--c);
  color: var(--wb-ink, #1d1d1f);
  font-family: inherit;
  font-size: 13px;
  line-height: 1.55;
  outline: none;
  box-shadow: none;
  transition: border-color .14s ease, box-shadow .14s ease;
}
.ev__glass-input::placeholder { color: var(--wb-subtle, #86868b); }
.ev__glass-input:focus {
  border-color: var(--wb-blue, #0071e3);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, .12);
}
.ev__a2a-list { gap: 8px; }
.ev__a2a-item {
  padding: 10px 12px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 10px;
  background: var(--c);
}
.ev__a2a-item:hover { background: var(--wb-side, #f7f7f8); }
.ev__a2a-item--sel {
  border-color: var(--wb-ink, #1d1d1f);
  background: var(--wb-side, #f7f7f8);
}
.ev__a2a-name { color: var(--wb-ink, #1d1d1f); font-size: 12.5px; font-weight: 600; }
.ev__a2a-hint { color: var(--wb-subtle, #86868b); font-size: 11px; }
.ev__a2a-cur { color: var(--wb-blue, #0071e3); font-size: 11px; }

/* 顶住全局卡片/输入框/字号皮肤对事件详情内部控件的覆盖 */
.ev .ev__main { padding: 18px 20px !important; }
.ev .ev__convpanel { padding: 16px !important; }
.ev .ev__h3 {
  color: var(--wb-ink, #1d1d1f) !important;
  font-size: 14px !important;
  font-weight: 600 !important;
  letter-spacing: 0 !important;
}
.ev .ev__proctitle {
  color: var(--wb-ink, #1d1d1f) !important;
  font-size: 14px !important;
  font-weight: 600 !important;
}
.ev .ev__ctxlines { font-size: 12px !important; line-height: 1.7 !important; }
.ev .ev__convtitle {
  color: var(--wb-ink, #1d1d1f) !important;
  font-size: 14px !important;
  font-weight: 600 !important;
}
.ev__convinput #convInput,
#convInputRow textarea {
  box-sizing: border-box;
  min-height: 32px !important;
  padding: 6px 0 !important;
  border: 0 !important;
  border-radius: 0 !important;
  background: transparent !important;
  color: var(--wb-ink, #1d1d1f) !important;
  font-family: inherit !important;
  font-size: 13px !important;
  line-height: 20px !important;
  resize: none !important;
  outline: none !important;
  box-shadow: none !important;
}
.ev__convinput #convInput:focus,
#convInputRow textarea:focus {
  border-color: transparent !important;
  box-shadow: none !important;
}
.ev__convinput .ev__convsend {
  height: 32px !important;
  min-height: 32px !important;
  padding: 0 14px !important;
  border: 1px solid var(--wb-ink, #1d1d1f) !important;
  border-radius: 9px !important;
  background: var(--wb-ink, #1d1d1f) !important;
  color: var(--c, #fff) !important;
  font-size: 12px !important;
  font-weight: 600 !important;
}
.ev__convinput .ev__convsend:hover:not(:disabled) {
  border-color: color-mix(in srgb, var(--wb-ink, #1d1d1f) 82%, var(--c, #fff)) !important;
  background: color-mix(in srgb, var(--wb-ink, #1d1d1f) 82%, var(--c, #fff)) !important;
}
.ev__convinput .ev__convsend:disabled { opacity: .35 !important; cursor: not-allowed; }

/* ── 事件详情主卡内容：对齐工作台视觉规范 ── */
.ev .ev__main { border-color: var(--wb-card-line, #e7e7e7) !important; }
.ev__seq {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--wb-ink, #1d1d1f) !important;
  font-size: 14px !important;
  font-weight: 600 !important;
  line-height: 1.4;
}
.ev__seqcopy {
  width: 24px;
  height: 24px;
  border-color: var(--wb-line, #ececee) !important;
  border-radius: 6px !important;
  color: var(--wb-muted, #6e6e73) !important;
  font-size: 12px !important;
}
.ev__nonpipeline,
.ev__navscope {
  padding: 2px 8px !important;
  border: none !important;
  border-radius: 4px !important;
  background: var(--wb-hover, #ececee) !important;
  color: var(--wb-muted, #6e6e73) !important;
  font-size: 11px !important;
  line-height: 1.5 !important;
}
.ev__secheader {
  margin: 0 -8px 2px;
  padding: 8px 8px !important;
  border-radius: 8px;
  transition: background-color .14s ease;
}
.ev__secheader:hover { background: var(--wb-side, #f7f7f8); }
.ev__sectitle { font-size: 13px !important; font-weight: 600 !important; }
.ev__secmeta { color: var(--wb-subtle, #86868b) !important; font-size: 12px !important; }
.ev__fsbtn {
  height: 28px;
  padding: 0 10px !important;
  border: 1px solid var(--wb-line, #ececee) !important;
  border-radius: 8px !important;
  background: var(--c) !important;
  color: var(--wb-muted, #6e6e73) !important;
  font-size: 12px !important;
  font-weight: 400 !important;
  line-height: 1;
  transition: background-color .14s ease, color .14s ease, border-color .14s ease;
}
.ev__fsbtn:hover {
  border-color: var(--wb-field-line, #e3e3e7) !important;
  background: var(--wb-side, #f7f7f8) !important;
  color: var(--wb-ink, #1d1d1f) !important;
}
.ev__ctxgrid { gap: 16px !important; padding: 4px 0 16px !important; }
.ev__ctxgrid > div { min-width: 0; }
.ev__h3 {
  margin-bottom: 8px !important;
  color: var(--wb-ink, #1d1d1f) !important;
  font-size: 13px !important;
  font-weight: 600 !important;
}
.ev__ctxlines,
.ev__infolines {
  color: var(--wb-muted, #6e6e73) !important;
  font-size: 12px !important;
  line-height: 1.85 !important;
}
.ev__ctxlines .ev__lbl { color: var(--wb-subtle, #86868b); }
.ev__infolines :deep(b) { color: var(--wb-ink, #1d1d1f); font-weight: 600; }
.ev__infolines :deep(.ts.t3) {
  color: var(--wb-subtle, #86868b) !important;
  font-size: 12px !important;
}
.ev__infolines :deep(a) {
  color: var(--wb-blue, #0071e3) !important;
  font-size: 12px;
  text-decoration: none !important;
}
.ev__infolines :deep(a:hover) { text-decoration: underline !important; }
.ev__infolines #evStatusRow {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-top: 4px;
  line-height: 1.4;
}
.ev__infolines #evStatusRow :deep(.tgx),
.ev__infolines #evStatusRow :deep(.ty),
.ev__infolines #evStatusRow :deep(.tr),
.ev__infolines #evStatusRow :deep(.t3) {
  display: inline-flex;
  align-items: center;
  height: 22px;
  padding: 0 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 500;
  line-height: 1;
}
.ev__infolines #evStatusRow :deep(.tgx) { background: #e6f6ec; color: #1f8a3b; }
.ev__infolines #evStatusRow :deep(.ty) { background: #fff4e3; color: #b26a00; }
.ev__infolines #evStatusRow :deep(.tr) { background: #fdecec; color: #c53030; }
.ev__infolines #evStatusRow :deep(.t3) { background: #eeeef1; color: #6e6e73; }
.ev__infolines #evStatusRow :deep(.bt) {
  margin-left: 0 !important;
  height: 28px;
  padding: 0 10px !important;
  border: 1px solid var(--wb-line, #ececee) !important;
  border-radius: 8px !important;
  background: var(--c) !important;
  color: var(--wb-muted, #6e6e73) !important;
  font-size: 12px !important;
  font-weight: 400 !important;
  line-height: 1;
}
.ev__infolines #evStatusRow :deep(.bt:hover) {
  background: var(--wb-side, #f7f7f8) !important;
  color: var(--wb-ink, #1d1d1f) !important;
}
.ev__infolines #evStatusRow :deep(.bt-r) {
  border-color: color-mix(in srgb, #ff3b30 28%, transparent) !important;
  background: color-mix(in srgb, #ff3b30 8%, var(--c)) !important;
  color: #d93025 !important;
}
.ev__infolines #evLogRow > div { margin-top: 2px !important; }
.ev__infolines :deep(.ev-fail-box .bt) {
  height: 28px;
  margin-left: 4px;
  padding: 0 10px !important;
  border: 1px solid var(--wb-line, #ececee) !important;
  border-radius: 8px !important;
  background: var(--c) !important;
  color: var(--wb-ink, #1d1d1f) !important;
  font-size: 12px !important;
  font-weight: 400 !important;
}
.ev__promptbody { border-radius: 10px !important; }
.ev__processing { line-height: 1.75 !important; }
</style>
