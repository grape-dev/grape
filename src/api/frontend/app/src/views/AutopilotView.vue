<template>
  <div class="apv">
    <!-- Issue #3812：会话失效软横幅（保留页面，给明确的重新登录入口） -->
    <div v-if="sessionExpired" class="apv-session-banner">
      <span>⚠ {{ tb('session_expired') }}</span>
      <button class="bt bt-p bt-s" @click="relogin">{{ tb('relogin') }}</button>
    </div>
    <!-- ═══ 列表页 ═══ -->
    <template v-if="!detailId">
      <div class="wb-automation">
        <div class="apv-head">
          <div>
            <h1>{{ tt('title') }}</h1>
            <p>{{ tt('list.workbench_description') }}</p>
          </div>
          <button class="bt bt-p" @click="showCreate()">{{ tt('list.create') }}</button>
        </div>
        <div class="apv-toolbar">
          <div class="apv-scopes">
            <button
              v-for="sc in ['all', 'mine', 'enabled', 'disabled']"
              :key="sc"
              :class="['bt bt-s', scope === sc ? 'bt-tg' : 'bt-o']"
              @click="scope = sc"
            >
              {{ tt('list.scope_' + sc) }} <span class="c">{{ scopeCount(sc) }}</span>
            </button>
          </div>
          <div class="wb-automation-filters">
          <input
            v-model="search"
            type="text"
            class="apv-search"
            :placeholder="tt('list.search_placeholder')"
          />
          <select v-model="sortField" class="apv-sel">
            <option value="name">{{ tt('list.sort_by_name') }}</option>
            <option value="lastRun">{{ tt('list.sort_by_last_run') }}</option>
            <option value="nextRun">{{ tt('list.sort_by_next_run') }}</option>
            <option value="created">{{ tt('list.sort_by_created') }}</option>
          </select>
          <button class="bt bt-s bt-o" @click="sortDir = sortDir === 'asc' ? 'desc' : 'asc'">
            {{ sortDir === 'asc' ? '↑' : '↓' }}
          </button>
          <span class="ts t3">{{ filtered.length }} / {{ tasks.length }}</span>
          </div>
          <div class="apv-layout-switch">
            <button v-for="mode in ['cards', 'table']" :key="mode" type="button" :aria-pressed="listLayout === mode" @click="listLayout = mode">
              <svg viewBox="0 0 24 24" aria-hidden="true">
                <path v-if="mode === 'cards'" d="M3 3h7v7H3zm11 0h7v7h-7zM3 14h7v7H3zm11 0h7v7h-7z"/>
                <path v-else d="M3 4h18v16H3zm0 5h18M3 14h18M9 4v16"/>
              </svg>
              {{ tt('list.layout_' + mode) }}
            </button>
          </div>
        </div>
        <!-- 表格 -->
        <div v-if="loadError" class="error">{{ loadError }}</div>
        <TinyLoadingTip v-else-if="!loaded" :text="tc('loading')" />
        <!-- 无任务时卡片 / 表格共用同一份空态与模板引导 -->
        <div v-else-if="tasks.length === 0" class="apv-empty">
          <div class="apv-empty-ic" aria-hidden="true">
            <svg viewBox="0 0 32 32">
              <path d="M11.7 24.6 10.2 26.6M20.3 24.6l1.5 2" fill="none" stroke="#5A4788" stroke-width="1.3" stroke-linecap="round"/>
              <rect x="14.45" y="4.6" width="3.1" height="4.2" rx="1.55" fill="#B7A5DF"/>
              <circle cx="16" cy="17.4" r="9.4" fill="#F6F2FD" stroke="#5A4788" stroke-width="1.25"/>
              <path d="M16 12.6v4.8l3.2 2" fill="none" stroke="#5A4788" stroke-width="1.25" stroke-linecap="round" stroke-linejoin="round"/>
              <circle cx="16" cy="17.4" r="1.05" fill="#5A4788"/>
            </svg>
          </div>
          <h2 class="apv-empty-t">{{ tt('list.empty_title') }}</h2>
          <p class="apv-empty-d">{{ tt('list.empty_desc') }}</p>
          <div class="apv-tplgrid">
            <button
              v-for="tpl in TEMPLATES"
              :key="tpl.id"
              class="apv-tplcard"
              @click="showCreate(tpl.id)"
            >
              <span class="apv-tpl-ic" aria-hidden="true">
                <svg viewBox="0 0 24 24">
                  <template v-if="tpl.id === 'issue_patrol'">
                    <rect x="5.2" y="4.6" width="13.6" height="16" rx="3.2" fill="#F7F4FD" stroke="#B7A5DF" stroke-width="1.4"/>
                    <rect x="9.2" y="2.8" width="5.6" height="3.8" rx="1.9" fill="#B7A5DF"/>
                    <path d="M9 11.1l1.8 1.8 3.7-3.9" fill="none" stroke="#5A4788" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
                    <path d="M9.4 17.2h4.6" fill="none" stroke="#C9B8E8" stroke-width="1.3" stroke-linecap="round"/>
                  </template>
                  <template v-else-if="tpl.id === 'pr_review'">
                    <circle cx="6.2" cy="6" r="2" fill="#FBFAFE" stroke="#5A4788" stroke-width="1.6"/>
                    <circle cx="6.2" cy="18" r="2" fill="#FBFAFE" stroke="#5A4788" stroke-width="1.6"/>
                    <circle cx="17.9" cy="18" r="2" fill="#FBFAFE" stroke="#5A4788" stroke-width="1.6"/>
                    <path d="M6.2 8.3v7.4" fill="none" stroke="#5A4788" stroke-width="1.6" stroke-linecap="round"/>
                    <path d="M8.4 6h4.3a4.7 4.7 0 0 1 4.7 4.7v3.5" fill="none" stroke="#5A4788" stroke-width="1.6" stroke-linecap="round"/>
                    <path d="M15.9 12.6 17.9 14.6 19.9 12.6" fill="none" stroke="#5A4788" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
                  </template>
                  <template v-else-if="tpl.id === 'bug_triage'">
                    <ellipse cx="12" cy="13.4" rx="4.2" ry="5.1" fill="#EFE9FA" stroke="#5A4788" stroke-width="1.6"/>
                    <path d="M12 8.9v9" fill="none" stroke="#C9B8E8" stroke-width="1.2"/>
                    <path d="M9.9 8.7 8.7 7.2M14.1 8.7l1.2-1.5" fill="none" stroke="#5A4788" stroke-width="1.6" stroke-linecap="round"/>
                    <path d="M8.2 11H5.8M7.9 13.4H5.2M8.2 15.8H5.9M15.8 11h2.4M16.1 13.4h2.7M15.8 15.8h2.3" fill="none" stroke="#5A4788" stroke-width="1.6" stroke-linecap="round"/>
                  </template>
                  <template v-else-if="tpl.id === 'weekly_report'">
                    <rect x="4.4" y="18.6" width="15.2" height="1.6" rx=".8" fill="#D9CEF0"/>
                    <rect x="6.1" y="12.4" width="3.4" height="6.2" rx="1.3" fill="#D9CEF0"/>
                    <rect x="10.3" y="8.8" width="3.4" height="9.8" rx="1.3" fill="#B7A5DF"/>
                    <rect x="14.5" y="4.9" width="3.4" height="13.7" rx="1.3" fill="#8C74CB"/>
                  </template>
                  <template v-else-if="tpl.id === 'dep_audit'">
                    <path d="M12 3.2 18.4 5.6v5.4c0 4.3-2.9 7.1-6.4 9.1-3.5-2-6.4-4.8-6.4-9.1V5.6z" fill="#F7F4FD" stroke="#B7A5DF" stroke-width="1.4" stroke-linejoin="round"/>
                    <path d="M9.2 11.5l2.1 2.1 3.9-4.1" fill="none" stroke="#5A4788" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
                  </template>
                  <template v-else-if="tpl.id === 'doc_check'">
                    <rect x="4.4" y="3.2" width="10.9" height="14.9" rx="2.6" fill="#F7F4FD" stroke="#B7A5DF" stroke-width="1.4"/>
                    <path d="M7.9 8.1h4.4M7.9 11.6h3" fill="none" stroke="#C9B8E8" stroke-width="1.3" stroke-linecap="round"/>
                    <circle cx="15.5" cy="14.7" r="3.3" fill="#E9DFF8" stroke="#5A4788" stroke-width="1.6"/>
                    <path d="M17.9 17.1 20.3 19.5" fill="none" stroke="#5A4788" stroke-width="1.6" stroke-linecap="round"/>
                  </template>
                </svg>
              </span>
              <div class="apv-tpl-body">
                <div class="apv-tpl-t">{{ tt(tpl.title_key) }}</div>
                <div class="apv-tpl-d">{{ tt(tpl.desc_key) }}</div>
              </div>
            </button>
          </div>
          <button class="apv-tpl-more bt bt-p" @click="showCreate()">{{ tt('list.empty_create') }}</button>
        </div>
        <div v-else-if="filtered.length === 0 && tasks.length > 0" class="apv-empty">
          <EmptyState
            kind="search"
            :title="tt('list.no_match')"
            :desc="tt('list.no_match_desc')"
          >
            <button class="bt bt-o" @click="clearFilters()">{{ tt('list.clear_filters') }}</button>
          </EmptyState>
        </div>
        <div v-else class="apv-grid" :class="{ 'apv-grid--cards': listLayout === 'cards' }">
          <div class="apv-gridrow apv-gridhead">
            <div class="apv-c-name apv-th" @click="sortBy('name')">
              {{ tt('list.col_name') }}
              <span v-if="sortField === 'name'">{{ sortDir === 'asc' ? '↑' : '↓' }}</span>
            </div>
            <div class="apv-c-wb apv-th">{{ tt('list.col_work_branch') }}</div>
            <div class="apv-c-cron apv-th">{{ tt('list.col_schedule') }}</div>
            <div class="apv-c-last apv-th" @click="sortBy('lastRun')">
              {{ tt('list.col_last_run') }}
              <span v-if="sortField === 'lastRun'">{{ sortDir === 'asc' ? '↑' : '↓' }}</span>
            </div>
            <div class="apv-c-next apv-th" @click="sortBy('nextRun')">
              {{ tt('list.col_next_run') }}
              <span v-if="sortField === 'nextRun'">{{ sortDir === 'asc' ? '↑' : '↓' }}</span>
            </div>
            <div class="apv-c-st apv-th">{{ tt('list.col_status') }}</div>
            <div class="apv-c-act apv-th"></div>
          </div>
          <div
            v-for="t in apPagedTasks"
            :key="t.id"
            class="apv-gridrow"
            @click="listLayout === 'cards' && goDetail(t.id)"
          >
            <div class="apv-c-name apv-cname" @click.stop="goDetail(t.id)">
              <span class="apv-card-icon" aria-hidden="true"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg></span>
              <span :title="t.name">{{ t.name }}</span>
              <span v-if="t.work_branch && listLayout === 'cards'" class="apv-wb-chip" :title="t.work_branch">
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <circle cx="6.5" cy="5" r="2.3" />
                  <circle cx="6.5" cy="19" r="2.3" />
                  <circle cx="17.5" cy="8.5" r="2.3" />
                  <path d="M6.5 7.3v9.4" />
                  <path d="M17.5 10.8c0 4-5 4.7-11 4.7" />
                </svg>
                <span class="br">{{ t.work_branch }}</span>
              </span>
              <span
                v-if="t.dispatchable === false && hasPayloadKinds(t.payload_kinds)"
                class="apv-payload-tag"
                >{{ payloadKindsLabels(t.payload_kinds) }}</span
              >
            </div>
            <div class="apv-c-wb">
              <span v-if="t.work_branch" class="apv-wb-chip" :title="t.work_branch">
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <circle cx="6.5" cy="5" r="2.3" />
                  <circle cx="6.5" cy="19" r="2.3" />
                  <circle cx="17.5" cy="8.5" r="2.3" />
                  <path d="M6.5 7.3v9.4" />
                  <path d="M17.5 10.8c0 4-5 4.7-11 4.7" />
                </svg>
                <span class="br">{{ t.work_branch }}</span>
              </span>
              <span v-else class="apv-wb-none">—</span>
            </div>
            <div class="apv-c-cron apv-mono"><span class="apv-trig-label">{{ tt('list.trigger_schedule') }}</span><span>{{ t.cron }}</span></div>
            <div class="apv-c-last">
              <span class="apv-card-label">{{ tt('list.col_last_run') }}</span>
              <span class="apv-dot" :style="{ background: lastColor(t) }"></span>
              <span class="apv-time">{{ relativeTime(t.last_run_at) }}</span>
            </div>
            <div class="apv-c-next">
              <span class="apv-card-label">{{ tt('list.col_next_run') }}</span>
              <span class="apv-time">{{ formatTime(t.next_run_at) }}</span>
            </div>
            <div class="apv-c-st">
              <!-- Issue #3733：已启用但指令为空 → 显式不可派发（不再只靠后端日志）。
                   只在启用状态下提示：暂停的任务本来就不派发，不该常年挂告警。 -->
              <span
                v-if="t.enabled && t.dispatchable === false"
                class="apv-warn"
                :title="dispatchReasonText(t.dispatch_state_reason, 'list') + payloadKindsTitleSuffix(t.payload_kinds)"
                >⚠</span
              >
              <!-- Issue #3909：解绑记录查询失败 → 列表显式降级（不与「无解绑」同形） -->
              <span
                v-if="t.engine_detached_degraded"
                class="apv-warn"
                :title="tt('detail.engine_detached_unavailable')"
                >⚠</span
              >
              <span v-if="t.enabled" class="apv-state apv-state-on"><i class="apv-state-dot"></i>{{ tt('list.state_enabled') }}</span>
              <span v-else class="apv-state apv-state-off"><i class="apv-state-dot"></i>{{ tt('list.state_disabled') }}</span>
            </div>
            <div class="apv-c-act">
              <button class="apv-kebab" @click.stop="toggleRowMenu(t.id, $event)">⋯</button>
            </div>
          </div>
        </div>
        <!-- 卡片 / 表格共用同一客户端分页口径 -->
        <div
          v-if="apPagerVisible"
          class="tiny-pager tiny-pager__number"
          role="navigation"
          :aria-label="pt('nav')"
        >
          <div class="tiny-pager__group tiny-pager__pull-left">
            <div class="tiny-pager__total">
              <span>{{ pt('total') }}</span>
              <span class="tiny-pager__total-num">{{ apTotal }}</span>
            </div>
          </div>
          <div class="tiny-pager__group tiny-pager__sizes">
            <select
              class="tiny-pager__size-select"
              :value="apPageSize"
              :aria-label="pt('size')"
              :title="pt('size')"
              @change="apOnPageSizeChange"
            >
              <option v-for="s in PAGE_SIZES" :key="s" :value="s">{{ s }}</option>
            </select>
          </div>
          <button
            type="button"
            class="tiny-pager__btn-prev"
            :title="pt('prev')"
            :aria-label="pt('prev')"
            :disabled="apPage <= 1"
            @click="apPrevPage"
          >
            <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
              <path
                d="M5.42 7.42c-.31.32-.31.83 0 1.14l4.1 4.1c.23.23.62.23.85 0a.61.61 0 0 0 0-.85L6.56 8l3.81-3.83c.21-.2.23-.53.06-.76-.23-.24-.67-.3-.91-.08l-4.1 4.09Z"
              ></path>
            </svg>
          </button>
          <div class="tiny-pager__group">
            <ul class="tiny-pager__pages">
              <template v-for="(pn, i) in apPageNums" :key="i">
                <li v-if="pn === '…'" class="is-ellipsis">…</li>
                <li
                  v-else
                  role="button"
                  tabindex="0"
                  :class="{ 'is-active': pn === apPage }"
                  :aria-label="pt('page_label', { page: pn })"
                  :aria-current="pn === apPage ? 'page' : undefined"
                  @click="apGotoPage(pn)"
                  @keydown.enter.prevent="apGotoPage(pn)"
                >
                  {{ pn }}
                </li>
              </template>
            </ul>
          </div>
          <button
            type="button"
            class="tiny-pager__btn-next"
            :title="pt('next')"
            :aria-label="pt('next')"
            :disabled="apPage >= apTotalPages"
            @click="apNextPage"
          >
            <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
              <path
                d="M10.56 7.43c.32.31.32.82 0 1.13l-4.1 4.1c-.23.24-.61.24-.85 0a.61.61 0 0 1 0-.85L9.43 8 5.61 4.18a.607.607 0 0 1-.06-.78l.06-.07c.24-.24.62-.24.85 0l4.1 4.1Z"
              ></path>
            </svg>
          </button>
          <div class="tiny-pager__group">
            <div class="tiny-pager__goto">
              <span class="tiny-pager__goto-text">{{ pt('goto') }}</span>
              <input
                v-model="apGotoDraft"
                type="text"
                inputmode="numeric"
                :aria-label="pt('goto_page')"
                @change="apApplyGoto"
                @keydown.enter.prevent="apApplyGoto"
              />
              <span class="tiny-pager__goto-text tiny-pager__goto-text-sufix">{{ pt('unit') }}</span>
            </div>
          </div>
        </div>
      </div>
    </template>

    <!-- ═══ 详情页 ═══ -->
    <template v-else>
      <div v-if="detailError" class="error">{{ detailError }}</div>
      <TinyLoadingTip v-else-if="!detail" :text="tc('loading')" />
      <div v-else>
        <AGBreadcrumb :items="detailCrumbs" />
        <!-- 标题行 -->
        <div class="apv-dp-head">
          <span class="apv-dp-status">{{
            detail.enabled ? tt('detail.status_enabled') : tt('detail.status_paused')
          }}</span>
          <span
            class="apv-switch"
            :class="{ on: detail.enabled }"
            @click.stop="toggleEnabled(detail.id, !detail.enabled)"
            ><span class="apv-knob"></span
          ></span>
          <button class="bt bt-o" @click="editTask(detail.id)">{{ tt('detail.edit') }}</button>
          <button class="bt bt-p" @click="trigger(detail.id)">{{ tt('detail.trigger') }}</button>
          <button :class="['bt', subscribed ? 'bt-p' : 'bt-o']" @click="toggleSubscribe(detail.id)">
            {{ subscribed ? tt('detail.subscribed') : tt('detail.subscribe') }}
          </button>
        </div>
        <!-- Issue #3733：已启用但不可派发（指令为空）——原因可见 + 补齐入口。
             后端只在状态变更时留痕一次，任务页必须把这件事说清楚，否则运营只看到「不跑」。
             条件带 enabled：暂停态不算异常，只有在跑却永远不派发才提示。 -->
        <div v-if="detail.enabled && detail.dispatchable === false" class="apv-blocked">
          <span class="apv-blocked-ic">⚠</span>
          <div class="apv-blocked-txt">
            <b>{{ tt('detail.not_dispatchable_title') }}</b>
            <span>{{ dispatchReasonText(detail.dispatch_state_reason, 'detail') }}</span>
          </div>
          <button class="bt bt-p bt-s" @click="editTask(detail.id)">
            {{ tt('detail.not_dispatchable_fix') }}
          </button>
        </div>
        <div
          v-if="detail.dispatchable === false && detailPayloadBlocked"
          class="apv-payload-info"
        >
          <div v-for="(it, i) in detailPayloadItems" :key="i" class="apv-payload-item">
            <b>{{ it.title }}</b>
            <span>{{ it.fix }}</span>
          </div>
          <div class="apv-payload-recover">{{ tt('payload_guard.detail_recover_hint') }}</div>
        </div>
        <!-- 任务信息卡 -->
        <div class="cd apv-card">
          <div class="cd-h">
            <h2>{{ tt('detail.info_title') }}</h2>
          </div>
          <div class="apv-infogrid">
            <div>
              <span class="apv-lbl">{{ tt('detail.name_label') }}</span> <b>{{ detail.name }}</b>
            </div>
            <div>
              <span class="apv-lbl">{{ tt('detail.repo_label') }}</span> {{ detail.repo_key }}
            </div>
            <div>
              <span class="apv-lbl">Skill:</span>
              {{ detail.display_name || detail.skill_name || '—' }}
            </div>
            <div>
              <span class="apv-lbl">{{ tt('detail.engine_label') }}</span> {{ engineNamesText }}
            </div>
            <div>
              <span class="apv-lbl">{{ tt('detail.max_retry_label') }}</span>
              {{ typeof detail.max_retry === 'number' ? detail.max_retry : 3 }}
            </div>
            <div>
              <span class="apv-lbl">{{ tt('detail.created_at_label') }}</span>
              {{ formatTime(detail.created_at) }}
            </div>
          </div>
          <div v-if="engineDetachedHtml" v-html="engineDetachedHtml"></div>
          <div class="apv-instr-wrap">
            <span class="apv-lbl" style="font-size: 12px">{{
              tt('detail.instruction_label')
            }}</span>
            <pre class="apv-instr">{{ detail.instruction || '' }}</pre>
          </div>
        </div>
        <!-- 时间表卡 -->
        <div class="cd apv-card">
          <div class="cd-h">
            <h2>{{ tt('detail.schedule_title') }}</h2>
          </div>
          <div class="apv-cronrow">
            <span style="font-size: 16px">🕒</span>
            <code class="apv-mono">{{ detail.cron }}</code>
            <span class="apv-lbl">→ {{ describeCron(detail.cron) }}</span>
          </div>
          <div v-if="detail.next_run_at" class="apv-cronsub">
            {{ tt('detail.next_run', { time: formatTime(detail.next_run_at) }) }}
          </div>
          <div v-if="detail.last_run_at" class="apv-cronsub">
            {{ tt('detail.last_run', { time: formatTime(detail.last_run_at) }) }}
          </div>
        </div>
        <!-- 高级选项卡 -->
        <div class="cd apv-card">
          <div class="cd-h apv-adv-head">
            <h2>{{ tt('detail.advanced_title') }}</h2>
            <button class="bt bt-p bt-s" @click="saveAdvanced()">{{ tt('advanced.save') }}</button>
          </div>
          <div class="apv-adv-wb">
            <label class="apv-lbl-s">{{ tt('advanced.work_branch_label') }}</label>
            <span
              class="apv-switch sm"
              :class="{ on: detailWbOn }"
              @click="detailWbOn = !detailWbOn"
            >
              <span class="apv-knob"></span>
            </span>
            <span class="apv-wb-lbl" :class="{ on: detailWbOn }">{{
              detailWbOn ? tt('advanced.enabled') : tt('advanced.disabled')
            }}</span>
          </div>
          <div class="apv-adv-wbsel apv-branchsel" :class="{ off: !detailWbOn }">
            <AGSearchSelect
              v-model="detailWbBranch"
              :options="detailBranchOptions"
              :placeholder="tt('advanced.branch_search_placeholder')"
              :search-placeholder="tt('advanced.branch_search_placeholder')"
              :loading="detailBranchState.loading"
              :loading-text="tc('loading')"
              :empty-text="detailBranchEmptyText"
              :error-text="
                detailBranchState.error
                  ? tt('advanced.branch_failed', { msg: detailBranchState.error })
                  : ''
              "
              :retry-text="tc('retry')"
              @retry="retryDetailBranches()"
            />
          </div>
          <div>
            <label class="apv-lbl-s">{{ tt('advanced.custom_fields_label') }}</label>
            <div class="apv-cf-list">
              <div v-for="(f, i) in detailCustomFields" :key="i" class="apv-cf-row">
                <input
                  v-model="f.name"
                  class="apv-cf-key"
                  :class="{ 'cf-invalid': nameError(f.name) }"
                  placeholder="NAME"
                />
                <input
                  v-model="f.value"
                  :type="f.show ? 'text' : 'password'"
                  class="apv-cf-val"
                  placeholder="value"
                />
                <button class="apv-cf-eye" @click="f.show = !f.show">
                  {{ f.show ? '🙈' : '👁' }}
                </button>
                <button class="apv-cf-del" @click="detailCustomFields.splice(i, 1)">×</button>
              </div>
            </div>
            <button class="bt bt-o bt-s apv-cf-add" @click="addDetailField()">
              {{ tt('advanced.custom_fields_add') }}
            </button>
          </div>
        </div>
        <!-- 执行历史卡 -->
        <div class="cd">
          <div class="cd-h">
            <h2>{{ tt('detail.history_title') }}</h2>
          </div>
          <TinyLoadingTip v-if="execLoading" :text="tc('loading')" />
          <div v-else-if="execError" class="error">{{ execError }}</div>
          <div v-else-if="!executions.length" class="apv-nomatch">{{ tt('exec.no_records') }}</div>
          <template v-else>
            <div
              v-for="e in executions"
              :key="e.id"
              :class="['apv-exec-row', openExec.has(e.id) ? 'apv-exec-open' : '']"
              @click="toggleExecDetail(e)"
            >
              <div class="apv-exec-main">
                <span class="apv-exec-ic">{{ execIcon(e.status) }}</span>
                <span class="apv-exec-st" :style="{ color: execColor(e.status) }">{{
                  e.status
                }}</span>
                <span class="apv-exec-time">{{ formatTime(e.started_at || e.created_at) }}</span>
                <span class="apv-exec-res">{{ execResult(e) }}</span>
                <span v-if="e.has_findings" class="apv-badge">{{ tt('exec.has_issues') }}</span>
                <span class="apv-exec-rtry">{{
                  tt('exec.retry_count', { count: e.retry_count || 0 })
                }}</span>
                <button v-if="e.agent_task_id" class="apv-logbtn" @click.stop="openTaskLog(e)">
                  {{ tt('exec.log_btn') }}
                </button>
                <span class="apv-exec-arrow" :class="{ open: openExec.has(e.id) }">▼</span>
              </div>
              <div v-if="openExec.has(e.id)" class="apv-exec-detail" @click.stop>
                <div class="apv-exec-lbl">{{ tt('exec.result_label') }}</div>
                <pre ref="execPre" class="apv-exec-pre">{{
                  e.result || e.error || tt('exec.no_result')
                }}</pre>
                <!-- findings 懒加载 -->
                <div v-if="e.id === findingsLoadingFor" class="apv-muted">{{ tc('loading') }}</div>
                <div v-else-if="findingsMap[e.id]">
                  <div v-if="!findingsMap[e.id].length" class="apv-muted">
                    {{ tt('findings.none_found') }}
                  </div>
                  <template v-else>
                    <div class="apv-muted apv-findings-t">
                      {{ tt('findings.found_title', { count: findingsMap[e.id].length }) }}
                    </div>
                    <div v-for="f in findingsMap[e.id]" :key="f.id" class="apv-finding">
                      <span class="apv-find-ic">{{ sevIcon(f.severity) }}</span>
                      <div class="apv-find-body">
                        <div class="apv-find-t">
                          {{ f.title }}
                          <!-- Issue #697：疑似重复（根因不一致）需 owner 确认后再派发 -->
                          <span
                            v-if="f.dedup_level === 'suspected_duplicate'"
                            class="apv-dup-badge"
                            :title="f.dedup_note || ''"
                            >{{ tt('findings.suspected_dup_badge') }}</span
                          >
                        </div>
                        <div class="apv-find-d">{{ f.description || '' }}</div>
                        <div class="apv-find-sev" :style="{ color: sevColor(f.severity) }">
                          {{ f.severity || 'medium' }}{{ f.category ? ' · ' + f.category : '' }}
                        </div>
                      </div>
                      <div class="apv-find-act">
                        <span v-if="f.dispatched_issue_number" class="apv-muted">
                          {{ tt('findings.dispatched', { n: f.dispatched_issue_number }) }}
                        </span>
                        <button v-else class="bt bt-s bt-p" @click="dispatchFinding(e.id, f)">
                          {{ tt('findings.dispatch_btn') }}
                        </button>
                      </div>
                    </div>
                  </template>
                </div>
              </div>
            </div>
          </template>
        </div>
      </div>
    </template>

    <!-- ═══ 创建/编辑弹窗 ═══ -->
    <div v-if="dlg.open" class="apv-modal-ov">
      <div class="apv-dialog" :class="{ expanded: dlg.expanded }">
        <div class="apv-dlg-head">
          <span class="apv-dlg-title">
            <span class="apv-dlg-ic">⚡</span
            >{{ dlg.editingId ? tt('form.edit_title') : tt('form.create_title') }}
          </span>
          <div class="apv-dlg-tools">
            <button
              class="apv-dlg-tool"
              :title="dlg.expanded ? tt('form.shrink') : tt('form.expand')"
              @click="dlg.expanded = !dlg.expanded"
            >
              {{ dlg.expanded ? '⤡' : '⤢' }}
            </button>
            <button class="apv-dlg-close" @click="dlg.open = false">×</button>
          </div>
        </div>
        <div class="apv-dlg-body">
          <!-- 左列 -->
          <div class="apv-dlg-left">
            <div class="apv-fld">
              <label class="apv-lbl-s"
                >{{ tt('form.name_label') }} <span class="apv-req">*</span></label
              >
              <input
                v-model="dlg.name"
                type="text"
                :placeholder="tt('form.name_placeholder')"
                class="apv-input lg"
              />
              <div class="apv-hint">{{ tt('form.name_hint') }}</div>
            </div>
            <div class="apv-fld">
              <label class="apv-lbl-s">{{ tt('form.engine_label') }}</label>
              <div class="apv-pickerbtn" @click="openEnginePicker">
                <span
                  :style="{ color: selectedEngines.size ? 'var(--a-text)' : 'var(--g)', fontWeight: 500 }"
                >
                  {{
                    selectedEngines.size
                      ? tt('engine_picker.selected_count', { count: selectedEngines.size })
                      : tt('form.engine_broadcast')
                  }}
                </span>
              </div>
              <div class="apv-hint">{{ tt('form.engine_hint') }}</div>
            </div>
            <div class="apv-fld">
              <label class="apv-lbl-s">{{ tt('form.skill_label') }}</label>
              <div class="apv-pickerbtn" @click="openSkillPicker">
                <span :style="{ color: selectedSkill ? 'var(--a)' : 'var(--t3)', fontWeight: 500 }">
                  {{ selectedSkill || tt('form.skill_empty') }}
                </span>
              </div>
              <div class="apv-hint">{{ tt('form.skill_hint') }}</div>
            </div>
            <div class="apv-fld apv-dlg-instr">
              <div class="apv-instr-head">
                <label class="apv-lbl-s"
                  >{{ tt('form.instruction_label') }} <span class="apv-req">*</span></label
                >
                <button class="bt bt-s bt-o" :disabled="dlg.polishing" @click="polishInstruction()">
                  {{ dlg.polishing ? tt('form.polishing') : tt('form.polish_btn') }}
                </button>
              </div>
              <textarea
                v-model="dlg.instruction"
                rows="6"
                :placeholder="tt('form.instruction_placeholder')"
                class="apv-input area"
              ></textarea>
              <div v-if="formPayloadError" class="apv-payload-err" role="alert">
                <div class="apv-payload-err-hd">
                  ⚠ {{ tt('payload_guard.form_blocked_title') }}
                </div>
                <div
                  v-for="(it, i) in formPayloadError.items"
                  :key="i"
                  class="apv-payload-err-it"
                >
                  <div class="apv-payload-err-title">{{ it.title }}</div>
                  <div class="apv-payload-err-fix">
                    {{ tt('payload_guard.form_fix_label') }}: {{ it.fix }}
                  </div>
                  <div v-if="it.trigger && it.trigger.word" class="apv-payload-err-trig">
                    {{ tt('payload_guard.form_trigger_label') }}:
                    <code>{{ it.trigger.word }}</code>
                    <span v-if="it.range" class="apv-payload-err-pos"
                      >({{ tt('payload_guard.form_trigger_range', {
                        start: it.range.start,
                        end: it.range.end,
                      }) }})</span
                    >
                  </div>
                </div>
              </div>
              <div class="apv-hint">{{ tt('form.instruction_hint') }}</div>
            </div>
          </div>
          <!-- 右列 -->
          <aside class="apv-dlg-right">
            <div class="apv-fld">
              <div class="apv-sect">
                {{ tt('form.schedule_title') }} <span class="apv-req">*</span>
              </div>
              <div class="apv-schedbox">
                <!-- 高级模式 -->
                <template v-if="sched.advanced">
                  <div class="apv-lbl-s">{{ tt('schedule.advanced_mode') }}</div>
                  <input
                    :value="sched.rawCron"
                    type="text"
                    class="apv-input mono"
                    :placeholder="tt('schedule.advanced_placeholder')"
                    @input="onRawCron($event)"
                  />
                  <div class="apv-hint">{{ tt('schedule.advanced_hint') }}</div>
                  <button class="bt bt-s bt-o apv-mt6" @click="exitAdvanced()">
                    {{ tt('schedule.back_to_structured') }}
                  </button>
                </template>
                <!-- 结构化模式 -->
                <template v-else>
                  <fieldset class="apv-fset">
                    <legend class="apv-lbl-s">{{ tt('schedule.time_legend') }}</legend>
                    <div class="apv-seg">
                      <button :class="{ on: sched.timeKind === 'at' }" @click="setTimeKind('at')">
                        {{ tt('schedule.time_at') }}
                      </button>
                      <button
                        :class="{ on: sched.timeKind === 'every' }"
                        @click="setTimeKind('every')"
                      >
                        {{ tt('schedule.time_every') }}
                      </button>
                    </div>
                    <div v-if="sched.timeKind === 'at'" class="apv-mt6">
                      <input
                        v-model="sched.timeAt"
                        type="time"
                        class="apv-input time"
                        @input="syncCron"
                      />
                    </div>
                    <template v-else>
                      <div class="apv-everyrow">
                        <div class="apv-inputgrp">
                          <span class="apv-igrp-lbl">{{ tt('schedule.every_prefix') }}</span>
                          <input
                            v-model.number="sched.everyInterval"
                            type="number"
                            min="1"
                            :max="sched.everyUnit === 'hours' ? 23 : 59"
                            class="apv-num"
                            @input="syncCron"
                          />
                          <select
                            v-model="sched.everyUnit"
                            class="apv-igrp-sel"
                            @change="onUnitChange"
                          >
                            <option value="minutes">{{ tt('schedule.unit_minutes') }}</option>
                            <option value="hours">{{ tt('schedule.unit_hours') }}</option>
                          </select>
                        </div>
                        <div class="apv-inputgrp">
                          <span class="apv-igrp-lbl">🕒</span>
                          <template v-if="sched.everyUnit === 'minutes'">
                            <select
                              v-model="sched.winFrom"
                              class="apv-igrp-sel flex"
                              @change="onWinFrom"
                            >
                              <option v-for="h in 24" :key="'f' + h" :value="pad(h - 1) + ':00'">
                                {{ pad(h - 1) }}:00
                              </option>
                            </select>
                            <span class="apv-tilde">~</span>
                            <select
                              v-model="sched.winTo"
                              class="apv-igrp-sel flex"
                              @change="onWinTo"
                            >
                              <option v-for="h in 24" :key="'t' + h" :value="pad(h - 1) + ':59'">
                                {{ pad(h - 1) }}:59
                              </option>
                            </select>
                          </template>
                          <template v-else>
                            <input
                              v-model="sched.winFrom"
                              type="time"
                              class="apv-igrp-sel flex"
                              @change="onWinFrom"
                            />
                            <span class="apv-tilde">~</span>
                            <input
                              v-model="sched.winTo"
                              type="time"
                              class="apv-igrp-sel flex"
                              @change="onWinTo"
                            />
                          </template>
                        </div>
                      </div>
                      <div v-if="sched.everyUnit === 'hours'" class="apv-minrow">
                        <span class="apv-hint">{{ tt('schedule.monthly_prefix') }}</span>
                        <input
                          v-model.number="sched.everyMinute"
                          type="number"
                          min="0"
                          max="59"
                          class="apv-num sm"
                          @input="syncCron"
                        />
                        <span class="apv-hint">{{ tt('schedule.monthly_suffix') }}</span>
                      </div>
                    </template>
                  </fieldset>
                  <fieldset class="apv-fset">
                    <legend class="apv-lbl-s">{{ tt('schedule.date_legend') }}</legend>
                    <div class="apv-dayrow">
                      <select v-model="sched.dayKind" class="apv-input flex" @change="syncCron">
                        <option value="every">{{ tt('schedule.day_every') }}</option>
                        <option value="weekly">{{ tt('schedule.day_weekly') }}</option>
                        <option value="monthly">{{ tt('schedule.day_monthly') }}</option>
                      </select>
                      <input
                        v-if="sched.dayKind === 'monthly'"
                        v-model.number="sched.monthlyDay"
                        type="number"
                        min="1"
                        max="31"
                        class="apv-input"
                        @input="syncCron"
                      />
                    </div>
                    <div v-if="sched.dayKind === 'weekly'" class="apv-weekdays">
                      <button
                        v-for="(dk, i) in DAY_KEYS"
                        :key="dk"
                        :class="{ on: sched.weeklyDays.includes(i) }"
                        @click="toggleDay(i)"
                      >
                        {{ tt('cron.' + dk) }}
                      </button>
                    </div>
                    <div
                      v-if="sched.dayKind === 'monthly' && sched.monthlyDay >= 29"
                      class="apv-hint"
                    >
                      {{ tt('schedule.feb_hint') }}
                    </div>
                  </fieldset>
                  <div class="apv-advlink">
                    <span @click="enterAdvanced()">{{ tt('schedule.advanced_link') }}</span>
                  </div>
                </template>
              </div>
              <!-- cron 预览 -->
              <div class="apv-cronpreview">
                <div class="apv-mono apv-cronstr">{{ cron }}</div>
                <div v-if="schedDesc" class="apv-cron-desc">🕒 {{ schedDesc }}</div>
                <div v-else class="apv-hint">{{ tt('schedule.advanced_expr') }}</div>
                <div v-if="nextRuns.length" class="apv-hint apv-nextrun-l">
                  {{ tt('schedule.next_run') }}
                </div>
                <div v-for="(nr, i) in nextRuns" :key="i" class="apv-hint">{{ nr }}</div>
                <div v-if="!nextRuns.length" class="apv-hint">
                  {{ tt('schedule.next_run_invalid') }}
                </div>
              </div>
            </div>
            <div class="apv-fld">
              <div class="apv-sect">{{ tt('form.settings_title') }}</div>
              <div class="apv-retryrow">
                <label class="apv-lbl-m">{{ tt('form.max_retry_label') }}</label>
                <input
                  v-model.number="dlg.maxRetry"
                  type="number"
                  min="0"
                  max="10"
                  class="apv-num"
                />
                <span class="apv-hint">{{ tt('form.max_retry_hint') }}</span>
              </div>
            </div>
            <div class="apv-fld">
              <div class="apv-sect">{{ tt('form.advanced_title') }}</div>
              <div class="apv-adv-wb">
                <label class="apv-lbl-s">{{ tt('form.work_branch_label') }}</label>
                <span class="apv-switch sm" :class="{ on: dlg.wbOn }" @click="dlg.wbOn = !dlg.wbOn">
                  <span class="apv-knob"></span>
                </span>
                <span class="apv-wb-lbl" :class="{ on: dlg.wbOn }">{{
                  dlg.wbOn ? tt('advanced.enabled') : tt('advanced.disabled')
                }}</span>
              </div>
              <div class="apv-adv-wbsel apv-branchsel" :class="{ off: !dlg.wbOn }">
                <AGSearchSelect
                  v-model="dlg.workBranch"
                  :options="dlgBranchOptions"
                  :placeholder="tt('advanced.branch_search_placeholder')"
                  :search-placeholder="tt('advanced.branch_search_placeholder')"
                  :loading="dlgBranchState.loading"
                  :loading-text="tc('loading')"
                  :empty-text="dlgBranchEmptyText"
                  :error-text="
                    dlgBranchState.error
                      ? tt('advanced.branch_failed', { msg: dlgBranchState.error })
                      : ''
                  "
                  :retry-text="tc('retry')"
                  @retry="loadDlgBranches()"
                />
                <div v-if="!dlgBranchState.error" class="apv-hint">{{ tt('form.work_branch_hint') }}</div>
              </div>
              <div>
                <label class="apv-lbl-s">{{ tt('form.custom_fields_label') }}</label>
                <div class="apv-cf-list">
                  <div v-for="(f, i) in dlgCustomFields" :key="i" class="apv-cf-row">
                    <input
                      v-model="f.name"
                      class="apv-cf-key"
                      :class="{ 'cf-invalid': nameError(f.name) }"
                      placeholder="NAME"
                    />
                    <input
                      v-model="f.value"
                      :type="f.show ? 'text' : 'password'"
                      class="apv-cf-val"
                      placeholder="value"
                    />
                    <button class="apv-cf-eye" @click="f.show = !f.show">
                      {{ f.show ? '🙈' : '👁' }}
                    </button>
                    <button class="apv-cf-del" @click="dlgCustomFields.splice(i, 1)">×</button>
                  </div>
                </div>
                <button class="bt bt-o bt-s apv-cf-add" @click="addDlgField()">
                  {{ tt('form.custom_fields_add') }}
                </button>
                <div class="apv-hint">{{ tt('form.custom_fields_hint') }}</div>
              </div>
            </div>
          </aside>
        </div>
        <div class="apv-dlg-foot">
          <span class="apv-hint">{{ tt('form.required_hint') }}</span>
          <div class="apv-dlg-btns">
            <button class="bt bt-o" @click="dlg.open = false">{{ tc('cancel') }}</button>
            <button class="bt bt-p" :disabled="dlg.submitting" @click="submitForm()">
              {{
                dlg.submitting
                  ? tt('form.submitting')
                  : dlg.editingId
                    ? tt('form.btn_save')
                    : tt('form.btn_create')
              }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- ═══ 引擎选择弹窗（与场景详情编辑模式同一套版式） ═══ -->
    <div v-if="engPicker.open" class="apv-modal-ov" @click.self="engPicker.open = false">
      <div class="dbv-engmodal">
        <h3>{{ tt('engine_picker.title') }}</h3>
        <div class="dbv-eng-sub">
          {{ tt('engine_picker.available_count', { count: engines.length }) }}
        </div>
        <div class="dbv-engfilters">
          <span v-if="engAvailTypes.length" class="dbv-enggrp">{{ tt('engine_picker.fgrp_type') }}</span>
          <span
            v-for="ty in engAvailTypes"
            :key="'t' + ty"
            :class="{ on: engPicker.type === ty }"
            @click="engPicker.type = engPicker.type === ty ? '' : ty"
            >{{ ty }}</span
          >
          <span v-if="engAvailScopes.length" class="dbv-engsep"></span>
          <span v-if="engAvailScopes.length" class="dbv-enggrp">{{ tt('engine_picker.fgrp_scope') }}</span>
          <span
            v-for="sc in engAvailScopes"
            :key="'s' + sc"
            :class="{ on: engPicker.scope === sc }"
            @click="engPicker.scope = engPicker.scope === sc ? '' : sc"
            >{{ scopeLabel(sc) }}</span
          >
          <span class="dbv-engspacer"></span>
          <span class="dbv-engclear" @click="selectedEngines.clear()">{{ tt('engine_picker.clear_all') }}</span>
        </div>
        <input
          v-model="engPicker.q"
          class="dbv-engsearch"
          :placeholder="tt('engine_picker.search_placeholder')"
        />
        <div class="dbv-englist">
          <div
            v-if="!engFiltered.length"
            style="padding: 20px 0; text-align: center; color: var(--t3); font-size: 13px"
          >
            {{ tt('engine_picker.no_engines') }}
          </div>
          <template v-for="sc in SCOPE_ORDER" :key="'grp' + sc">
            <template v-if="engByScope[sc]">
              <div class="dbv-enggroup">{{ scopeLabel(sc) }} ({{ engByScope[sc].length }})</div>
              <label
                v-for="e in engByScope[sc]"
                :key="e.id"
                :class="['dbv-engitem', { on: selectedEngines.has(engineKey(e)) }]"
              >
                <input
                  type="checkbox"
                  :checked="selectedEngines.has(engineKey(e))"
                  @change="toggleEngine(engineKey(e))"
                />
                <div class="dbv-engbody">
                  <div class="dbv-engname">
                    {{ e.alias || engineDisplayName(e) }}
                    <span v-if="e.alias" class="dbv-engalias">({{ engineDisplayName(e) }})</span>
                    <span
                      v-for="tg in e.tags || []"
                      :key="tg"
                      class="dbv-engtag"
                      :style="{ background: tagColor(tg) }"
                      >{{ tgTag(tg) }}</span
                    >
                    <span class="dbv-engtag" :style="{ background: scopeColor(e.scope) }">{{
                      scopeLabel(e.scope)
                    }}</span>
                  </div>
                  <div class="dbv-engmeta">
                    {{ engineDisplayName(e) !== e.name ? engineDisplayName(e) + ' · ' : ''
                    }}{{ e.host_name || e.worker_name || e.name }}
                  </div>
                </div>
                <span class="dbv-engstatus" style="color: var(--g)">{{ tt('engine_picker.online') }}</span>
              </label>
            </template>
          </template>
          <!-- Issue #486：编辑态原绑定但已超出当前可见范围的引擎，仅可移除 -->
          <template v-if="detachedEngineKeys.length">
            <div class="dbv-enggroup">
              {{ tt('engine_picker.detached_group') }} ({{ detachedEngineKeys.length }})
            </div>
            <label v-for="eid in detachedEngineKeys" :key="'detached-' + eid" class="dbv-engitem on">
              <input type="checkbox" :checked="true" @change="toggleEngine(eid)" />
              <div class="dbv-engbody">
                <div class="dbv-engname">#{{ eid }}</div>
                <div class="dbv-engmeta">{{ tt('engine_picker.detached_hint') }}</div>
              </div>
              <span class="dbv-engstatus">⚠️</span>
            </label>
          </template>
        </div>
        <div class="dbv-engfoot">
          <button class="skm-ghost" @click="engPicker.open = false">{{ tc('cancel') }}</button>
          <button class="skm-cta" @click="engPicker.open = false">{{ tc('confirm') }}</button>
        </div>
      </div>
    </div>

    <!-- ═══ 技能选择弹窗（与场景详情编辑模式同一套版式） ═══ -->
    <div v-if="skillPicker.open" class="apv-modal-ov" @click.self="skillPicker.open = false">
      <div class="dbv-skillmodal">
        <div class="skm-head">
          <div class="skm-kicker">{{ tt('skill_picker.kicker') }}</div>
          <h3 class="skm-title">{{ tt('skill_picker.title') }}</h3>
          <div class="skm-sub">
            <span class="skm-agent">{{ tt('skill_picker.agent_auto') }}</span>
            <span class="skm-dash">—</span>
            <span class="skm-count">{{ autoSkills.length }}</span>
            <span class="skm-unit">{{ tt('skill_picker.unit') }}</span>
          </div>
        </div>
        <div class="skm-search">
          <input
            v-model="skillPicker.q"
            class="skm-input"
            :placeholder="tt('skill_picker.search_placeholder')"
          />
          <span v-if="skillPicker.q" class="skm-qclear" @click="skillPicker.q = ''">✕</span>
        </div>
        <div class="skm-well">
          <div class="skm-list">
            <button
              type="button"
              class="skm-row skm-row--none"
              :class="{ on: !selectedSkill }"
              @click="pickSkill('')"
            >
              <span class="skm-num">—</span>
              <span class="skm-body">
                <span class="skm-name">{{ tt('skill_picker.no_selection') }}</span>
                <span class="skm-desc">{{ tt('skill_picker.no_selection_desc') }}</span>
              </span>
              <span class="skm-tick"></span>
            </button>
            <template v-for="g in skillAutoGroups" :key="g.key">
              <div class="skm-group">
                <span class="skm-glabel">{{ g.label }}</span>
                <i class="skm-gline"></i>
                <span class="skm-gcount">{{ String(g.items.length).padStart(2, '0') }}</span>
              </div>
              <button
                v-for="(sk, si) in g.items"
                :key="sk.skill_name"
                type="button"
                class="skm-row"
                :class="{ on: selectedSkill === sk.skill_name }"
                @click="pickSkill(sk.skill_name)"
              >
                <span class="skm-num">{{ String(si + 1).padStart(2, '0') }}</span>
                <span class="skm-body">
                  <span class="skm-line1">
                    <span class="skm-name">{{ sk.display_name || sk.skill_name }}</span>
                    <span
                      v-if="sk.display_name && sk.display_name !== sk.skill_name"
                      class="skm-alias"
                      >{{ sk.skill_name }}</span
                    >
                  </span>
                  <span v-if="sk.description" class="skm-desc">{{ sk.description }}</span>
                </span>
                <span class="skm-tick"></span>
              </button>
            </template>
            <div v-if="!skillFiltered.length" class="skm-empty">{{ tt('skill_picker.no_skills') }}</div>
          </div>
        </div>
        <div class="skm-foot">
          <button type="button" class="skm-ghost" @click="skillPicker.open = false">
            {{ tc('cancel') }}
          </button>
          <button type="button" class="skm-cta" @click="skillPicker.open = false">
            {{ tc('confirm') }}
          </button>
        </div>
      </div>
    </div>

    <!-- ═══ 派发问题弹窗 ═══ -->
    <div v-if="dispatchDlg.open" class="apv-modal-ov" @click.self="dispatchDlg.open = false">
      <div class="apv-dispmodal">
        <div class="apv-dlg-head">
          <span class="apv-dlg-title">{{ tt('dispatch.title') }}</span>
          <button class="apv-dlg-close" @click="dispatchDlg.open = false">×</button>
        </div>
        <div class="apv-disp-body">
          <!-- Issue #697：疑似重复（根因不一致）派发前给 owner 明确提示 -->
          <div
            v-if="dispatchDlg.finding && dispatchDlg.finding.dedup_level === 'suspected_duplicate'"
            class="apv-dup-warn"
          >
            <span class="apv-dup-ic">⚠️</span>
            <div>
              <b>{{ tt('findings.suspected_dup_badge') }}</b>
              <div class="apv-dup-note">{{ dispatchDlg.finding.dedup_note || '' }}</div>
            </div>
          </div>
          <div class="apv-fld">
            <label class="apv-lbl-s">{{ tt('dispatch.field_title') }}</label>
            <input v-model="dispatchDlg.title" type="text" class="apv-input" />
          </div>
          <div class="apv-fld">
            <label class="apv-lbl-s">{{ tt('dispatch.field_desc') }}</label>
            <textarea v-model="dispatchDlg.desc" rows="5" class="apv-input area"></textarea>
          </div>
          <div class="apv-fld">
            <label class="apv-lbl-s">{{ tt('dispatch.field_scene') }}</label>
            <select v-model="dispatchDlg.sceneId" class="apv-input">
              <option value="">{{ tt('dispatch.scene_smart') }}</option>
              <option
                v-for="s in dispatchScenes"
                :key="s.id || s.scene_id"
                :value="s.id || s.scene_id"
              >
                {{ s.name || s.id }}
              </option>
            </select>
          </div>
        </div>
        <div class="apv-dlg-foot">
          <span></span>
          <div class="apv-dlg-btns">
            <button class="bt bt-o" @click="dispatchDlg.open = false">{{ tc('cancel') }}</button>
            <button class="bt bt-p" :disabled="dispatchDlg.submitting" @click="confirmDispatch()">
              {{ dispatchDlg.submitting ? tt('dispatch.creating') : tt('dispatch.confirm') }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- ═══ 执行日志弹窗（与事件详情页同一套 UI：ev__tl-*） ═══ -->
    <Teleport to="body">
      <div v-if="logDlg.open" class="ev__tl-overlay" @click.self="closeLog()">
        <div class="ev__tl-box" :class="{ 'ev__tl-box--fs': logDlg.fs }">
          <div class="ev__tl-hdr">
            <span class="ev__tl-title"
              >{{ tt('exec.log_title_realtime') }}
              <span class="ev__tl-sub">· {{ logDlg.title }}</span></span
            >
            <span class="ev__tl-status" v-html="logDlg.statusHtml"></span>
            <button class="ev__tl-btn" @click="copyLog()">{{ tt('exec.log_copy') }}</button>
            <button
              v-if="logDlg.killVisible"
              class="ev__tl-btn ev__tl-kill"
              :title="ev('log_kill_title')"
              @click="terminateLogTask()"
            >
              {{ ev('log_kill') }}
            </button>
            <button class="ev__tl-btn" @click="logDlg.fs = !logDlg.fs">
              {{ logDlg.fs ? tt('exec.log_fs_exit') : tt('exec.log_fs') }}
            </button>
            <button class="ev__tl-btn" @click="closeLog()">{{ tt('exec.log_close') }}</button>
          </div>
          <div class="ev__tl-info" v-html="logDlg.infoHtml"></div>
          <div ref="logBody" class="ev__tl-body">
            <div v-if="logDlg.loading" class="apv-muted">{{ tt('exec.log_loading') }}</div>
            <div v-else-if="!logDlg.html && !logDlg.lines.length" class="apv-muted">
              {{ tt('exec.log_empty') }}
            </div>
            <div v-else v-html="logDlg.html || escapedPlainLog"></div>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ 行 kebab 菜单 ═══ -->
    <Teleport to="body">
      <div
        v-if="rowMenu.open"
        class="apv-rowmenu"
        :style="{ top: rowMenu.y + 'px', left: rowMenu.x + 'px' }"
      >
        <div @click="triggerFromMenu()">{{ tt('list.menu_trigger') }}</div>
        <div @click="toggleFromMenu()">
          {{ menuTaskEnabled ? tt('list.menu_pause') : tt('list.menu_enable') }}
        </div>
        <div @click="editFromMenu()">{{ tt('list.menu_edit') }}</div>
        <div class="apv-rowmenu-del" @click="deleteFromMenu()">{{ tt('list.menu_delete') }}</div>
      </div>
    </Teleport>
  </div>
</template>

<script setup>
import { providerFromRepoKey, repoKeyOf } from '../lib/repo-provider.js'
import { uiConfig } from '../lib/features.js'
import { stripRepoPrefix } from '../lib/repo-key.js'
import {
  payloadErrorFrom as buildPayloadErrorFrom,
  buildDetailPayloadItems,
  payloadKindsLabels as buildPayloadKindsLabels,
  payloadKindsTitleSuffix as buildPayloadKindsTitleSuffix,
} from '../lib/payloadFeedback.js'
import { ref, reactive, computed, watch, onMounted, onBeforeUnmount } from 'vue'
import AGBreadcrumb from '@/components/ui/AGBreadcrumb.vue'
import AGSearchSelect from '@/components/AGSearchSelect.vue'
import TinyLoadingTip from '@/components/ui/TinyLoadingTip.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
// Issue #3812：会话感知轮询器（401 停机 / 连续失败降频 / 会话事件订阅）
import { createSessionPoller, DEGRADE_FACTOR } from '../lib/pollGuard.js'

const G = globalThis

// ═══ 模板 ═══
const TEMPLATES = [
  {
    id: 'issue_patrol',
    icon: '📋',
    title_key: 'tpl_issue_patrol_t',
    desc_key: 'tpl_issue_patrol_d',
    inst_key: 'tpl_issue_patrol_i',
    cron: '0 9 * * *',
  },
  {
    id: 'pr_review',
    icon: '🔀',
    title_key: 'tpl_pr_review_t',
    desc_key: 'tpl_pr_review_d',
    inst_key: 'tpl_pr_review_i',
    cron: '0 10 * * 1-5',
  },
  {
    id: 'bug_triage',
    icon: '🐛',
    title_key: 'tpl_bug_triage_t',
    desc_key: 'tpl_bug_triage_d',
    inst_key: 'tpl_bug_triage_i',
    cron: '0 9 * * 1-5',
  },
  {
    id: 'weekly_report',
    icon: '📊',
    title_key: 'tpl_weekly_report_t',
    desc_key: 'tpl_weekly_report_d',
    inst_key: 'tpl_weekly_report_i',
    cron: '0 17 * * 1',
  },
  {
    id: 'dep_audit',
    icon: '🛡',
    title_key: 'tpl_dep_audit_t',
    desc_key: 'tpl_dep_audit_d',
    inst_key: 'tpl_dep_audit_i',
    cron: '0 8 * * 1',
  },
  {
    id: 'doc_check',
    icon: '🔍',
    title_key: 'tpl_doc_check_t',
    desc_key: 'tpl_doc_check_d',
    inst_key: 'tpl_doc_check_i',
    cron: '0 14 * * 1',
  },
]
const DAY_KEYS = ['day_sun', 'day_mon', 'day_tue', 'day_wed', 'day_thu', 'day_fri', 'day_sat']
const SCOPE_ORDER = ['user', 'repo', 'global', 'local']

// ═══ props / 状态 ═══
const props = defineProps({ initialDetailId: { type: [String, Number], default: null } })
const tasks = ref([])
const loaded = ref(false)
const loadError = ref('')
const scope = ref('all')
// 列表展示形态挂 window：进入详情再返回会重建视图，不挂则表格形态会退回卡片
const listLayout = ref(G.window._autopilotLayout === 'table' ? 'table' : 'cards')
watch(listLayout, function (v) {
  G.window._autopilotLayout = v
})
const sortField = ref('name')
const sortDir = ref('asc')
const search = ref('')
// 详情页状态
const detailId = ref(null)
const detail = ref(null)
const detailCrumbs = computed(function () {
  const name = (detail.value && detail.value.name) || tt('title')
  return [
    { label: tt('title'), onClick: function () { G.app.nav('autopilot') } },
    { label: name },
  ]
})
const detailError = ref('')
const subscribed = ref(false)
const executions = ref([])
const execLoading = ref(false)
const execError = ref('')
const openExec = reactive(new Set())
const findingsMap = ref({})
const findingsLoadingFor = ref(null)
const detailWbOn = ref(false)
const detailWbBranch = ref('')
const detailBranches = ref([])
function buildBranchOptions(branches, current) {
  const options = (branches || [])
    .filter((b) => b && b.name)
    .map((b) => ({
      value: String(b.name),
      name: String(b.name),
      label: String(b.name) + (b.protected ? ' 🔒' : ''),
    }))
  if (current && !options.some((o) => o.value === current)) {
    options.unshift({ value: current, name: current, label: current })
  }
  return options
}
const detailBranchOptions = computed(function () {
  return buildBranchOptions(detailBranches.value, detailWbBranch.value)
})
const detailBranchEmptyText = computed(function () {
  return detailBranchOptions.value.length ? tt('advanced.branch_no_match') : tt('advanced.branch_empty')
})
// 空列表 ≠ 仍在加载：请求失败也要落到可见结果，否则下拉永远停在「加载中」。
const detailBranchState = reactive({ loading: false, error: '' })
const detailCustomFields = ref([])
// Issue #3812：会话失效态（横幅 + 重新登录入口）与高频轮询节奏常量。
// logPollers 替代旧的 logPollTimers：每个执行槽一个会话感知轮询器，
// 停机时整表清空（Object.keys(logPollers).length === 0），恢复时按打开态重建。
const sessionExpired = ref(false)
const APV_LOG_POLL_INTERVAL_MS = 2000 // 日志弹窗
const APV_EXEC_POLL_INTERVAL_MS = 3000 // 执行卡片内联日志
// 降频间隔与 pollGuard.DEGRADE_FACTOR 同源推导（2s→6s / 3s→9s），不再各自硬编码 10s。
// 不直接用 POLL_DEGRADE_INTERVAL_MS(60s)：日志/执行是用户正在看的交互面板，1 分钟粒度
// 会让「还在跑吗」不可见；60s 档留给后台列表类轮询。
const APV_LOG_POLL_DEGRADE_MS = APV_LOG_POLL_INTERVAL_MS * DEGRADE_FACTOR
const APV_EXEC_POLL_DEGRADE_MS = APV_EXEC_POLL_INTERVAL_MS * DEGRADE_FACTOR
const logPollers = {}
// 弹窗状态
const dlg = reactive({
  open: false,
  editingId: null,
  name: '',
  instruction: '',
  maxRetry: 3,
  workBranch: '',
  wbOn: false,
  expanded: false,
  polishing: false,
  submitting: false,
  repoKey: '', // Issue #486：编辑态原任务仓库（新建时空 = 取当前仓库）
})
const formPayloadError = ref(null)
watch(
  () => dlg.instruction,
  () => {
    formPayloadError.value = null
  }
)
const dlgCustomFields = ref([])
const dlgBranches = ref([])
const dlgBranchState = reactive({ loading: false, error: '' })
const dlgBranchOptions = computed(function () {
  return buildBranchOptions(dlgBranches.value, dlg.workBranch)
})
const dlgBranchEmptyText = computed(function () {
  return dlgBranchOptions.value.length ? tt('advanced.branch_no_match') : tt('advanced.branch_empty')
})
const selectedEngines = reactive(new Set())
const engines = ref([])
// Issue #486：引擎列表按表单所属仓库过滤并缓存，切仓需重拉（避免跨仓串缓存）
let enginesRepoKey = ''
const enginesLoaded = ref(false)
const selectedSkill = ref('')
const autoSkills = ref([])
const engPicker = reactive({ open: false, q: '', type: '', scope: '' })
const skillPicker = reactive({ open: false, q: '' })
const dispatchDlg = reactive({
  open: false,
  execId: null,
  finding: null,
  title: '',
  desc: '',
  sceneId: '',
  submitting: false,
})
const dispatchScenes = ref([])
const rowMenu = reactive({ open: false, id: null, x: 0, y: 0 })

// ═══ 工具 ═══
const API = () => G.API
const app = () => G.app
// 后端 dispatch_state_reason 只下发稳定 code（D1：不下发用户可见文案）。
// 已知 code → 语言包 key；未知/自由文本 → 回落该位置默认文案，避免直出非当前语言。
const _DISPATCH_REASON_I18N = {
  blocked_empty_instruction: { list: 'list.not_dispatchable',
                               detail: 'detail.not_dispatchable_desc' },
  // Issue #3818：载荷审查拦截 / 同载荷重复投递熔断（后端 reason 为 payload_rejected:<规则名>
  // 或 payload_repeat_rejection，按状态 code 归一后取语言包，不再误显示「指令为空」）。
  blocked_payload: { list: 'list.not_dispatchable_payload',
                     detail: 'detail.not_dispatchable_payload_desc' },
  blocked_payload_repeat: { list: 'list.not_dispatchable_payload_repeat',
                            detail: 'detail.not_dispatchable_payload_repeat_desc' },
}

function _normalizeDispatchReason(code) {
  if (typeof code !== 'string' || !code) return ''
  if (code === 'payload_rejected' || code.indexOf('payload_rejected:') === 0) return 'blocked_payload'
  if (code === 'payload_repeat_rejection' ||
      code.indexOf('payload_repeat_rejection:') === 0) return 'blocked_payload_repeat'
  return code
}

function dispatchReasonText(code, where) {
  const norm = _normalizeDispatchReason(code)
  const mapped = _DISPATCH_REASON_I18N[norm] && _DISPATCH_REASON_I18N[norm][where]
  return tt(mapped || (where === 'list' ? 'list.not_dispatchable'
                                        : 'detail.not_dispatchable_desc'))
}

function pgTr(key, fallback) {
  const full = 'autopilot.' + key
  const val = G.I18N.t(full)
  if (val && val !== full) return val
  if (!fallback) return ''
  const fbFull = 'autopilot.' + fallback
  const fbVal = G.I18N.t(fbFull)
  return fbVal && fbVal !== fbFull ? fbVal : ''
}

function hasPayloadKinds(kinds) {
  return Array.isArray(kinds) && kinds.length > 0
}

function payloadKindsLabels(kinds) {
  return buildPayloadKindsLabels(kinds, pgTr)
}

function payloadKindsTitleSuffix(kinds) {
  return buildPayloadKindsTitleSuffix(kinds, pgTr)
}

function payloadErrorFrom(e) {
  return buildPayloadErrorFrom(e, pgTr)
}

const detailPayloadItems = computed(() => {
  const d = detail.value
  if (!d) return []
  const state = d.dispatch_state
  if (state !== 'blocked_payload' && state !== 'blocked_payload_repeat') return []
  const kinds = Array.isArray(d.payload_kinds) ? d.payload_kinds : []
  return buildDetailPayloadItems(kinds, pgTr)
})
const detailPayloadBlocked = computed(() => detailPayloadItems.value.length > 0)

function tt(key, vars) {
  return G.I18N.t('autopilot.' + key, vars)
}
function tc(key) {
  const map = { loading: '加载中...', cancel: '取消', confirm: '确认' }
  const v = G.I18N.t('common.' + key)
  return v && v !== 'common.' + key ? v : map[key] || key
}
// Issue #3812：会话失效横幅文案复用看板已有词条（tasks.board.*，zh/en 双包齐备），
// 不新增语言包键、也不在视图里硬编码中文字面量（中文棘轮只减不增）。
function tb(key, params) {
  const full = 'tasks.board.' + key
  const v = G.I18N.t(full, params)
  return v && v !== full ? v : key
}
function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}
function pad(n) {
  return String(n).padStart(2, '0')
}
function relativeTime(utcStr) {
  if (!utcStr) return '—'
  const ts = Date.parse(utcStr)
  if (!ts) return utcStr
  const diff = Date.now() - ts
  if (diff < 60000) return 'just now'
  if (diff < 3600000) return Math.floor(diff / 60000) + 'm ago'
  if (diff < 86400000) return Math.floor(diff / 3600000) + 'h ago'
  if (diff < 604800000) return Math.floor(diff / 86400000) + 'd ago'
  return Math.floor(diff / 604800000) + 'w ago'
}
function formatTime(utcStr) {
  if (!utcStr) return '—'
  const d = new Date(utcStr)
  if (isNaN(d)) return utcStr
  return d.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
}
function currentRepo() {
  return app().currentRepo ? app().currentRepo() : null
}
// 自定义字段名校验（复用 app.js 全局 _cfNameError / _cfComputeIsSecret）
function nameError(name) {
  if (!name) return ''
  const fn = G.window._cfNameError
  return fn ? fn(name) : ''
}
function computeIsSecret(name, isSecret) {
  const fn = G.window._cfComputeIsSecret
  return fn ? fn(name, isSecret) : !!isSecret
}
function collectFields(fields) {
  for (const f of fields) {
    const err = nameError(f.name)
    if (err) return { error: err }
  }
  return {
    fields: fields
      .filter((f) => (f.name || '').trim())
      .map((f) => ({
        name: f.name.trim(),
        value: (f.value || '').trim(),
        is_secret: computeIsSecret(f.name, f.show === false),
        scope: ['all'],
      })),
  }
}

// ═══ 列表逻辑 ═══
function loadTasks() {
  const repo = currentRepo()
  if (!repo) {
    tasks.value = []
    loaded.value = true
    return
  }
  const repoKey = repo.repoKey || repoKeyOf({ full_name: repo.fullName || '', provider: repo.provider })
  API()
    .get('/autopilot/tasks?repo_key=' + repoKey)
    .then(function (d) {
      if (G.window._currentView !== 'autopilot') return
      tasks.value = d.tasks || []
      loaded.value = true
      loadError.value = ''
    })
    .catch(function (e) {
      if (e.name === 'AbortError' && e.silent) return
      if (G.window._currentView !== 'autopilot') return
      loadError.value = tt('list.load_failed', { msg: e.message })
      loaded.value = true
    })
}
const filtered = computed(() => {
  let list = tasks.value.slice()
  if (scope.value === 'mine') list = list.filter(isMine)
  else if (scope.value === 'enabled') list = list.filter((t) => t.enabled)
  else if (scope.value === 'disabled') list = list.filter((t) => !t.enabled)
  if (search.value) {
    const q = search.value.toLowerCase()
    list = list.filter((t) => (t.name || '').toLowerCase().indexOf(q) >= 0)
  }
  const dir = sortDir.value === 'asc' ? 1 : -1
  list.sort(function (a, b) {
    if (sortField.value === 'name') return (a.name || '').localeCompare(b.name || '') * dir
    if (sortField.value === 'nextRun') {
      const av = a.next_run_at ? Date.parse(a.next_run_at) : 0
      const bv = b.next_run_at ? Date.parse(b.next_run_at) : 0
      return (av - bv) * dir
    }
    if (sortField.value === 'created')
      return (Date.parse(a.created_at) - Date.parse(b.created_at)) * dir
    const al = a.last_run_at ? Date.parse(a.last_run_at) : 0
    const bl = b.last_run_at ? Date.parse(b.last_run_at) : 0
    return (al - bl) * dir
  })
  return list
})
// ═══ 分页（卡片 / 表格共用，客户端切片；每页条数与页码挂 window 与 LOOP 同口径） ═══
// B2 待定数值：分页档位只读服务端下发的 window.__FEATURES__.ui（src/api/frontend_flags.py），
// 未配置时为 <undecided: ...> 占位，前端不写入默认值/边界，此时不分页展示全部；登记见
// docs/10-design/grape-context/pending-values.md。
const _UI = uiConfig()
const PAGE_SIZES = _UI.pageSizes
const PAGER_FALLBACK = {
  nav: '分页',
  total: '总条数：',
  size: '每页显示条数',
  prev: '上一页',
  next: '下一页',
  page_label: '第 {{page}} 页',
  goto: '跳至',
  goto_page: '跳至页码',
  unit: '页',
}
// 与需求页 / LOOP 共用 tasks.pager 文案键；语言包缺失时回退中文默认值
function pt(key, params) {
  const full = 'tasks.pager.' + key
  const v = G.I18N && typeof G.I18N.t === 'function' ? G.I18N.t(full, params) : ''
  if (v && v !== full) return v
  return String(PAGER_FALLBACK[key] || key).replace(/\{\{(\w+)\}\}/g, function (_, k) {
    return params && params[k] != null ? params[k] : ''
  })
}
const initialApPageSize = Number(G.window._autopilotPageSize)
const apPageSize = ref(PAGE_SIZES.includes(initialApPageSize) ? initialApPageSize : _UI.pageSizeDefault)
const initialApPage = Math.floor(Number(G.window._autopilotPage))
const apPage = ref(initialApPage > 0 ? initialApPage : 1)
const apGotoDraft = ref(String(apPage.value))
const apTotal = computed(() => filtered.value.length)
const apPagerVisible = computed(
  () => loaded.value && !loadError.value && apTotal.value > 0
    && PAGE_SIZES.length > 0 && apPageSize.value != null
)
const apTotalPages = computed(() => {
  if (!apPageSize.value) return 1
  return Math.max(1, Math.ceil(apTotal.value / apPageSize.value))
})
const apPageNums = computed(() => {
  const tp = apTotalPages.value
  const cur = apPage.value
  if (tp <= 7) {
    const all = []
    for (let i = 1; i <= tp; i++) all.push(i)
    return all
  }
  const wanted = [1, tp, cur - 1, cur, cur + 1]
    .filter((n) => n >= 1 && n <= tp)
    .sort((a, b) => a - b)
  const nums = []
  let prev = 0
  for (const n of wanted) {
    if (n === prev) continue
    if (prev && n - prev > 1) nums.push('…')
    nums.push(n)
    prev = n
  }
  return nums
})
const apPagedTasks = computed(() => {
  if (!apPageSize.value) return filtered.value
  const cur = Math.min(apPage.value, apTotalPages.value)
  const start = (cur - 1) * apPageSize.value
  return filtered.value.slice(start, start + apPageSize.value)
})
watch(apPage, function (p) {
  G.window._autopilotPage = p
  apGotoDraft.value = String(p)
})
// 筛选 / 搜索 / 排序改变了结果集，页码回到首页，避免停在超出范围的一页
watch([scope, search, sortField, sortDir], function () {
  apPage.value = 1
})
watch([apTotalPages, loaded], function () {
  if (!loaded.value) return
  if (apPage.value > apTotalPages.value) apPage.value = apTotalPages.value
  if (apPage.value < 1) apPage.value = 1
})
function apGotoPage(n) {
  const target = Math.min(Math.max(1, Math.floor(Number(n) || 1)), apTotalPages.value)
  if (target === apPage.value) {
    apGotoDraft.value = String(apPage.value)
    return
  }
  apPage.value = target
}
function apPrevPage() {
  if (apPage.value > 1) apGotoPage(apPage.value - 1)
}
function apNextPage() {
  if (apPage.value < apTotalPages.value) apGotoPage(apPage.value + 1)
}
function apApplyGoto() {
  const digits = String(apGotoDraft.value == null ? '' : apGotoDraft.value).replace(/\D/g, '')
  if (!digits) {
    apGotoDraft.value = String(apPage.value)
    return
  }
  apGotoPage(parseInt(digits, 10))
}
function apOnPageSizeChange(ev) {
  const size = Number(ev.target.value)
  if (!PAGE_SIZES.includes(size) || size === apPageSize.value) return
  apPageSize.value = size
  G.window._autopilotPageSize = size
  apPage.value = 1
}
// 归属只看后端下发的 created_by（用户 id）；拿不到当前用户时一律不算「我的」，
// 不按名字或角色猜，避免把别人的自动化显示在自己名下。
function isMine(t) {
  if (t.created_by === null || t.created_by === undefined) return false
  let uid = null
  try {
    const u = JSON.parse(G.localStorage.getItem('user') || 'null')
    uid = u && u.id
  } catch (e) {
    uid = null
  }
  if (uid === null || uid === undefined) return false
  return String(t.created_by) === String(uid)
}
function scopeCount(sc) {
  if (sc === 'mine') return tasks.value.filter(isMine).length
  if (sc === 'enabled') return tasks.value.filter((t) => t.enabled).length
  if (sc === 'disabled') return tasks.value.filter((t) => !t.enabled).length
  return tasks.value.length
}
function sortBy(field) {
  if (sortField.value === field) sortDir.value = sortDir.value === 'asc' ? 'desc' : 'asc'
  else {
    sortField.value = field
    sortDir.value = 'asc'
  }
}
function lastColor(t) {
  return t.last_run_at
    ? t.last_run_status === 'success'
      ? '#28a745'
      : t.last_run_status === 'failed'
        ? '#dc3545'
        : 'var(--t3)'
    : 'var(--t3)'
}
// kebab 菜单
function toggleRowMenu(id, e) {
  if (rowMenu.open && rowMenu.id === id) {
    rowMenu.open = false
    return
  }
  const rect = e.currentTarget.getBoundingClientRect()
  rowMenu.open = true
  rowMenu.id = id
  rowMenu.y = rect.bottom + 2
  rowMenu.x = rect.right - 140
}
const menuTask = computed(() => tasks.value.find((t) => t.id === rowMenu.id) || null)
const menuTaskEnabled = computed(() => (menuTask.value ? menuTask.value.enabled : false))
function closeRowMenu() {
  rowMenu.open = false
  rowMenu.id = null
}
function triggerFromMenu() {
  const id = rowMenu.id
  closeRowMenu()
  trigger(id)
}
function toggleFromMenu() {
  const t = menuTask.value
  closeRowMenu()
  if (t) toggleTask(t.id)
}
function editFromMenu() {
  const id = rowMenu.id
  closeRowMenu()
  editTask(id)
}
function deleteFromMenu() {
  const id = rowMenu.id
  closeRowMenu()
  deleteTask(id)
}
// 单个操作
function toggleTask(id) {
  const t = tasks.value.find(function (x) {
    return x.id === id
  })
  const enabled = t ? !t.enabled : false
  API()
    .put('/autopilot/tasks/' + id, { enabled: enabled })
    .then(function () {
      loadTasks()
    })
    .catch(function (e) {
      app().showToast(tt('op_failed', { msg: e.message || e }))
    })
}
function trigger(id) {
  API()
    .post('/autopilot/tasks/' + id + '/trigger')
    .then(function (d) {
      app().showToast(d.message || tt('trigger.done'))
      loadTasks()
      if (G.window._currentView === 'autopilot-detail' && String(detailId.value) === String(id)) {
        setTimeout(function () {
          loadExecutions(id)
        }, 2000)
      }
    })
    .catch(function (e) {
      app().showToast(tt('trigger.failed', { msg: e.message || e }))
    })
}
function deleteTask(id) {
  app().showConfirm(
    tt('list.confirm_delete_one'),
    function () {
      API()
        .del('/autopilot/tasks/' + id)
        .then(function () {
          app().showToast(tt('deleted'))
          loadTasks()
        })
        .catch(function (e) {
          app().showToast(tt('delete_failed', { msg: e.message || e }))
        })
    },
    { danger: true }
  )
}
function goDetail(id) {
  app().nav('autopilot-detail', String(id))
}

// ═══ Schedule 结构化模型（与老 _apParseCron/_apToCron 等价） ═══
const sched = reactive({
  advanced: false,
  rawCron: '',
  timeKind: 'at', // 'at' | 'every'
  timeAt: '09:00',
  everyInterval: 30,
  everyUnit: 'minutes',
  everyMinute: 0,
  winFrom: '',
  winTo: '',
  dayKind: 'every', // 'every' | 'weekly' | 'monthly'
  weeklyDays: [1],
  monthlyDay: 1,
})
const cron = ref('0 9 * * *')
function expandDow(dow) {
  const days = []
  if (dow === '*') return [0, 1, 2, 3, 4, 5, 6]
  dow.split(',').forEach(function (part) {
    if (part.indexOf('-') >= 0) {
      const r = part.split('-')
      for (let d = parseInt(r[0]); d <= parseInt(r[1]); d++) days.push(d)
    } else {
      days.push(parseInt(part))
    }
  })
  return days.length > 0 ? days : [1]
}
function dowFromDays(days) {
  const sorted = days.slice().sort(function (a, b) {
    return a - b
  })
  const parts = []
  let i = 0
  while (i < sorted.length) {
    let j = i
    while (j + 1 < sorted.length && sorted[j + 1] === sorted[j] + 1) j++
    parts.push(j > i ? sorted[i] + '-' + sorted[j] : String(sorted[i]))
    i = j + 1
  }
  return parts.join(',')
}
function parseCron(c) {
  const parts = String(c || '')
    .trim()
    .split(/\s+/)
  if (parts.length !== 5) {
    sched.advanced = true
    return
  }
  const m = parts[0]
  const h = parts[1]
  const dom = parts[2]
  const mon = parts[3]
  const dow = parts[4]
  if (mon !== '*') {
    sched.advanced = true
    return
  }
  sched.advanced = false
  if (dom !== '*' && dow === '*') {
    sched.dayKind = 'monthly'
    sched.monthlyDay = parseInt(dom) || 1
  } else if (dom === '*' && dow !== '*') {
    sched.dayKind = 'weekly'
    sched.weeklyDays = expandDow(dow)
  } else {
    sched.dayKind = 'every'
  }
  const mi = parseInt(m) || 0
  const hi = parseInt(h) || 0
  if (m.indexOf('*/') === 0) {
    sched.timeKind = 'every'
    sched.everyUnit = 'minutes'
    sched.everyInterval = parseInt(m.slice(2)) || 30
    sched.everyMinute = 0
    if (h !== '*' && h.indexOf(',') >= 0) {
      const hs = h.split(',')
      sched.winFrom = pad(parseInt(hs[0])) + ':00'
      sched.winTo = pad(parseInt(hs[hs.length - 1])) + ':59'
    } else {
      sched.winFrom = ''
      sched.winTo = ''
    }
  } else if (h.indexOf('*/') === 0) {
    sched.timeKind = 'every'
    sched.everyUnit = 'hours'
    sched.everyInterval = parseInt(h.slice(2)) || 1
    sched.everyMinute = mi
    sched.winFrom = ''
    sched.winTo = ''
  } else if (h.indexOf(',') >= 0 && mi === 0) {
    sched.timeKind = 'every'
    sched.everyUnit = 'hours'
    sched.everyInterval = 1
    sched.everyMinute = 0
    const hs2 = h.split(',')
    sched.winFrom = pad(parseInt(hs2[0])) + ':00'
    sched.winTo = pad(parseInt(hs2[hs2.length - 1])) + ':59'
  } else if (h.indexOf('-') >= 0) {
    const range = h.split('-')
    const step = 1
    let hi2 = range[1]
    if (hi2.indexOf('/') >= 0) {
      hi2 = hi2.split('/')[0]
    }
    sched.timeKind = 'every'
    sched.everyUnit = 'hours'
    sched.everyInterval = parseInt(h.split('/')[1] || step) || 1
    sched.everyMinute = mi
    sched.winFrom = pad(parseInt(range[0])) + ':' + pad(mi)
    sched.winTo = pad(parseInt(hi2)) + ':' + pad(mi)
  } else {
    sched.timeKind = 'at'
    sched.timeAt = pad(hi) + ':' + pad(mi)
  }
}
function toCron() {
  if (sched.advanced) return cron.value
  let m
  let h
  let dom = '*'
  let dow = '*'
  if (sched.dayKind === 'monthly') {
    dom = String(sched.monthlyDay)
  } else if (sched.dayKind === 'weekly') {
    if (sched.weeklyDays.length === 0 || sched.weeklyDays.length === 7) {
      dow = '*'
    } else {
      dow = dowFromDays(sched.weeklyDays)
    }
  }
  if (sched.timeKind === 'at') {
    const parts = String(sched.timeAt || '09:00').split(':')
    m = String(parseInt(parts[1]) || 0)
    h = String(parseInt(parts[0]) || 0)
  } else if (sched.everyUnit === 'minutes') {
    m = '*/' + sched.everyInterval
    if (sched.winFrom && sched.winTo) {
      const fh = parseInt(sched.winFrom.split(':')[0])
      const th = parseInt(sched.winTo.split(':')[0])
      const hours = []
      for (let hh = fh; hh <= th; hh++) hours.push(hh)
      h = hours.join(',')
    } else {
      h = '*'
    }
  } else {
    m = String(sched.everyMinute)
    if (sched.winFrom && sched.winTo) {
      const wfh = parseInt(sched.winFrom.split(':')[0])
      const wth = parseInt(sched.winTo.split(':')[0])
      h = sched.everyInterval === 1 ? wfh + '-' + wth : wfh + '-' + wth + '/' + sched.everyInterval
    } else {
      h = sched.everyInterval === 1 ? '*' : '*/' + sched.everyInterval
    }
  }
  return m + ' ' + h + ' ' + dom + ' * ' + dow
}
function syncCron() {
  cron.value = toCron()
}
function setTimeKind(kind) {
  sched.timeKind = kind
  syncCron()
}
function onUnitChange() {
  sched.everyInterval = Math.min(sched.everyInterval, sched.everyUnit === 'hours' ? 23 : 59)
  syncCron()
}
function onWinFrom() {
  if (sched.winFrom && sched.winTo) {
    const fh = parseInt(sched.winFrom.split(':')[0])
    const th = parseInt(sched.winTo.split(':')[0])
    if (th < fh) sched.winTo = sched.winFrom
  }
  if (sched.winFrom === '00:00' && (sched.winTo === '23:59' || sched.winTo === '24:00')) {
    sched.winFrom = ''
    sched.winTo = ''
  }
  syncCron()
}
function onWinTo() {
  if (sched.winFrom && sched.winTo) {
    const fh = parseInt(sched.winFrom.split(':')[0])
    const th = parseInt(sched.winTo.split(':')[0])
    if (th < fh) sched.winFrom = sched.winTo
  }
  if (sched.winFrom === '00:00' && (sched.winTo === '23:59' || sched.winTo === '24:00')) {
    sched.winFrom = ''
    sched.winTo = ''
  }
  syncCron()
}
function toggleDay(day) {
  const idx = sched.weeklyDays.indexOf(day)
  if (idx >= 0) {
    if (sched.weeklyDays.length > 1) sched.weeklyDays.splice(idx, 1)
  } else {
    sched.weeklyDays.push(day)
  }
  syncCron()
}
function enterAdvanced() {
  sched.advanced = true
  sched.rawCron = cron.value
}
function exitAdvanced() {
  sched.advanced = false
  parseCron(cron.value || '0 9 * * *')
  syncCron()
}
function onRawCron(e) {
  sched.rawCron = e.target.value
  cron.value = e.target.value.trim()
}
// 人类可读描述（与老 _apDescribeSchedule 等价）
const schedDesc = computed(() => {
  if (sched.advanced) return null
  let desc = ''
  if (sched.timeKind === 'at') {
    desc += sched.timeAt
  } else if (sched.everyUnit === 'minutes') {
    desc += tt('cron.every_minutes', { n: sched.everyInterval })
  } else {
    desc += tt('cron.every_hours', { n: sched.everyInterval })
    if (sched.everyMinute > 0)
      desc +=
        ' ' + tt('cron.every_minute_at', { n: sched.everyInterval, m: pad(sched.everyMinute) })
  }
  if (sched.timeKind === 'every' && sched.winFrom && sched.winTo) {
    desc += '（' + sched.winFrom + '-' + sched.winTo + '）'
  }
  desc += ' · '
  if (sched.dayKind === 'every') {
    desc += tt('cron.daily')
  } else if (sched.dayKind === 'weekly') {
    desc += tt('cron.weekly', {
      days: sched.weeklyDays
        .slice()
        .sort((a, b) => a - b)
        .map((d) => tt('cron.' + DAY_KEYS[d]))
        .join('、'),
    })
  } else {
    desc += tt('cron.monthly', { n: sched.monthlyDay })
  }
  return desc
})
// 未来 3 次运行（与老 _apComputeNextRuns 等价的暴力分钟步进）
const nextRuns = computed(() => {
  try {
    const parts = cron.value.trim().split(/\s+/)
    if (parts.length !== 5) return []
    const [m, h, dom, , dow] = parts
    let now = new Date()
    const results = []
    for (let iter = 0; iter < 20000 && results.length < 3; iter++) {
      now = new Date(now.getTime() + 60000)
      if (!cronMatch(m, now.getMinutes())) continue
      if (!cronMatch(h, now.getHours())) continue
      if (!cronMatch(dom, now.getDate())) continue
      if (!cronMatch(dow, now.getDay())) continue
      results.push(
        now.toLocaleString('zh-CN', {
          month: '2-digit',
          day: '2-digit',
          hour: '2-digit',
          minute: '2-digit',
        })
      )
    }
    return results
  } catch (e) {
    return []
  }
})
function cronMatch(pattern, value) {
  if (pattern === '*') return true
  if (pattern.indexOf('*/') === 0) {
    const step = parseInt(pattern.slice(2))
    return step > 0 && value % step === 0
  }
  if (pattern.indexOf(',') >= 0) {
    return pattern.split(',').some((p) => parseInt(p) === value)
  }
  if (pattern.indexOf('-') >= 0) {
    const r = pattern.split('-')
    let hi2 = r[1]
    if (hi2.indexOf('/') >= 0) hi2 = hi2.split('/')[0]
    return value >= parseInt(r[0]) && value <= parseInt(hi2)
  }
  return parseInt(pattern) === value
}
// 详情页静态描述（与老 _apDescribeCron 等价）
function dayName(d) {
  return tt('cron.' + DAY_KEYS[d])
}
function describeCron(c) {
  const parts = String(c || '')
    .trim()
    .split(/\s+/)
  if (parts.length !== 5) return c
  const m = parts[0]
  const h = parts[1]
  const dom = parts[2]
  const mon = parts[3]
  const dow = parts[4]
  const mi = parseInt(m) || 0
  const hi = parseInt(h) || 0
  const time = pad(hi) + ':' + pad(mi)
  if (m.indexOf('*/') === 0 && h.indexOf(',') >= 0) {
    const hs = h.split(',')
    return tt('cron.daily_window_minutes', {
      from: pad(parseInt(hs[0])),
      to: parseInt(hs[hs.length - 1]) + 1,
      n: m.slice(2),
    })
  }
  if (m.indexOf('*/') === 0) return tt('cron.every_n_minutes_exec', { n: m.slice(2) })
  if (h.indexOf('*/') === 0 && mi === 0) return tt('cron.every_n_hours_exec', { n: h.slice(2) })
  if (mi === 0 && h.indexOf(',') >= 0) {
    const hs2 = h.split(',')
    return tt('cron.daily_window_hours', {
      from: pad(parseInt(hs2[0])),
      to: parseInt(hs2[hs2.length - 1]) + 1,
    })
  }
  if (dom === '*' && mon === '*' && dow === '*') return tt('cron.daily_at', { time: time })
  if (dom === '*' && mon === '*' && dow !== '*') {
    if (dow === '1-5') return tt('cron.workdays_at', { time: time })
    const days = dow.split(',').map((d) => dayName(parseInt(d)) || d)
    return tt('cron.weekly_at', { days: days.join('、'), time: time })
  }
  if (dom !== '*' && mon === '*' && dow === '*')
    return tt('cron.monthly_at', { n: parseInt(dom), time: time })
  return c
}

// ═══ 详情页 ═══
const engineNamesText = computed(() => {
  const t = detail.value
  if (!t) return ''
  // Issue #1011：展示 uid 优先，旧数据（uids 空）回落 ids 不报错
  const engCount = t.engine_runtime_uids && t.engine_runtime_uids.length
    ? t.engine_runtime_uids.length
    : (t.engine_runtime_ids || []).length
  if (engCount) {
    return tt('detail.engine_count', { count: engCount })
  }
  return tt('detail.engine_unlimited')
})
const engineDetachedHtml = computed(() => {
  const t = detail.value
  if (!t) return ''
  const hasHints = !!(t.engine_detached && t.engine_detached.engines && t.engine_detached.engines.length)
  // Issue #3909：解绑提示查询失败 → 显式降级文案（不与「无解绑」同形）
  if (!hasHints && !t.engine_detached_degraded) return ''
  if (!hasHints) {
    return (
      '<div class="apv-detach">' +
      esc(tt('detail.engine_detached_unavailable')) +
      '</div>'
    )
  }
  return (
    '<div class="apv-detach">' +
    (tt('detail.engine_detached_hint')) +
    '<b>' +
    esc(t.engine_detached.engines.join(G.I18N.getLang && G.I18N.getLang() === 'en' ? ', ' : '、')) +
    '</b>' +
    (tt('detail.engine_detached_rebind')) +
    '</div>'
  )
})
function loadDetail(id) {
  detailId.value = id
  detail.value = null
  detailError.value = ''
  API()
    .get('/autopilot/tasks/' + id)
    .then(function (t) {
      if (G.window._currentView !== 'autopilot-detail') return
      detail.value = t
      detailWbOn.value = !!t.work_branch
      detailWbBranch.value = t.work_branch || ''
      detailCustomFields.value = (t.custom_fields || []).map((f) => ({
        name: f.name || '',
        value: f.value || '',
        show: !computeIsSecret(f.name, f.is_secret),
      }))
      loadExecutions(id)
      loadBranches(t.repo_key, detailBranches, detailBranchState, function (branches) {
        if (!detailWbBranch.value) detailWbBranch.value = branches[0].name
      })
      API()
        .get('/autopilot/tasks/' + id + '/subscription')
        .then(function (d) {
          subscribed.value = !!d.subscribed
        })
        .catch(function () {})
    })
    .catch(function (e) {
      detailError.value = tt('detail.load_failed', { msg: e.message || e })
    })
}
function loadBranches(repoKeyRaw, target, state, pickDefault) {
  const repoKey = repoKeyRaw || ''
  target.value = []
  state.loading = false
  state.error = ''
  const rk = stripRepoPrefix(repoKey)
  const parts = rk.split('/')
  if (!parts[0] || parts.length !== 2) return
  state.loading = true
  API()
    .get('/scenes/branches/' + parts[0] + '/' + parts[1] + '?repo_key=' + encodeURIComponent(rk))
    .then(function (b) {
      const branches = (b && b.branches) || []
      target.value = branches
      state.loading = false
      // 默认选第一项（若当前值为空）；哪个选择器在加载由调用方决定
      if (branches.length) pickDefault(branches)
    })
    .catch(function (e) {
      state.loading = false
      state.error = (e && e.message) || String(e || '')
    })
}
function retryDetailBranches() {
  if (!detail.value) return
  loadBranches(detail.value.repo_key, detailBranches, detailBranchState, function (branches) {
    if (!detailWbBranch.value) detailWbBranch.value = branches[0].name
  })
}
function dialogBranchRepoKey() {
  const repo = dlg.editingId ? null : currentRepo()
  const rkFull = dlg.editingId
    ? dlg.repoKey || ''
    : repo
      ? repo.repoKey || repoKeyOf({ full_name: repo.fullName || '', provider: repo.provider })
      : ''
  const prov = providerFromRepoKey(rkFull)
  const rk = rkFull.slice(rkFull.indexOf(':') + 1)
  if (prov && rk.split('/').length === 2) return prov + ':' + rk
  return dlg.editingId ? rkFull : ''
}
function loadDlgBranches() {
  loadBranches(dialogBranchRepoKey(), dlgBranches, dlgBranchState, function (branches) {
    if (!dlg.workBranch) dlg.workBranch = branches[0].name
  })
}
function toggleEnabled(id, enabled) {
  API()
    .put('/autopilot/tasks/' + id, { enabled: !!enabled })
    .then(function () {
      app().showToast(enabled ? tt('toggle.enabled') : tt('toggle.paused'))
      if (detail.value && detail.value.id === id) detail.value.enabled = enabled
    })
    .catch(function (e) {
      app().showToast(tt('toggle.failed', { msg: e.message || e }))
    })
}
function toggleSubscribe(taskId) {
  const target = !subscribed.value
  const done = function () {
    subscribed.value = target
    app().showToast(target ? tt('detail.subscribe_on') : tt('detail.subscribe_off'))
  }
  if (subscribed.value) {
    API()
      .del('/autopilot/tasks/' + taskId + '/subscribe')
      .then(done)
      .catch((e) => app().showToast(e.message || e))
  } else {
    API()
      .post('/autopilot/tasks/' + taskId + '/subscribe', {})
      .then(done)
      .catch((e) => app().showToast(e.message || e))
  }
}
// ═══ 执行历史 ═══
const EXEC_ICONS = {
  success: '✅',
  failed: '❌',
  running: '🔄',
  pending: '⏳',
  retrying: '🔁',
  skipped: '⏭',
  dispatched: '📤',
  cancelled: '🚫',
}
const EXEC_COLORS = {
  success: '#28a745',
  failed: '#dc3545',
  running: 'var(--a-text)',
  pending: 'var(--t3)',
  retrying: 'var(--c-warning)',
  skipped: 'var(--t3)',
  dispatched: 'var(--a-text)',
  cancelled: 'var(--c-warning)',
}
function execIcon(st) {
  return EXEC_ICONS[st] || '•'
}
function execColor(st) {
  return EXEC_COLORS[st] || 'var(--t3)'
}
function execResult(e) {
  return e.error ? String(e.error).substring(0, 100) : String(e.result || '').substring(0, 100)
}
function loadExecutions(taskId) {
  execLoading.value = true
  execError.value = ''
  API()
    .get('/autopilot/executions?task_id=' + taskId + '&limit=50')
    .then(function (d) {
      execLoading.value = false
      executions.value = d.executions || []
    })
    .catch(function (e) {
      execLoading.value = false
      execError.value = tt('exec.load_failed', { msg: e.message || e })
    })
}
function toggleExecDetail(e) {
  if (openExec.has(e.id)) {
    openExec.delete(e.id)
    stopLogPoll(e.id)
  } else {
    openExec.add(e.id)
    // findings 懒加载
    if (!(e.id in findingsMap.value)) {
      findingsLoadingFor.value = e.id
      API()
        .get('/autopilot/executions/' + e.id + '/findings')
        .then(function (d) {
          findingsMap.value = Object.assign({}, findingsMap.value, { [e.id]: d.findings || [] })
        })
        .catch(function () {
          findingsMap.value = Object.assign({}, findingsMap.value, { [e.id]: [] })
        })
        .finally(function () {
          findingsLoadingFor.value = null
        })
    }
    // 进行中任务 → 日志轮询
    if ((e.status === 'running' || e.status === 'dispatched') && e.agent_task_id) {
      startLogPoll(e)
    }
  }
}
// ═══ 执行日志弹窗（与事件详情页 EventView 的 ev__tl-* 完全同一套视觉/交互） ═══
const logDlg = reactive({
  open: false,
  taskId: '',
  execId: null,
  title: '',
  status: '',
  statusHtml: '',
  infoHtml: '',
  html: '',
  lines: [],
  loading: false,
  fs: false,
  killVisible: false,
  terminating: false,
})
const escapedPlainLog = computed(function () {
  return logDlg.lines
    .map(function (l) {
      return '<div style="margin-bottom:8px">' + escHtml(l) + '</div>'
    })
    .join('')
})
let logSince = 0
let logInfoLoaded = false

function escHtml(v) {
  return String(v == null ? '' : v)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}
function logTimeHtml(t) {
  if (!t) return ''
  const str = String(t)
  const m = str.indexOf('T') >= 0 ? str.split('T')[1] : str
  return '<span style="color:#7a85a0;margin-right:6px">' + escHtml(m.substring(0, 8)) + '</span>'
}
// 与 EventView.tlLine 同款：图标/配色/工具输入块
function logMsgHtml(m) {
  const type = m.type || ''
  if (type === 'tool_use') {
    let inputHtml = ''
    try {
      inputHtml =
        '<div style="margin:4px 0 4px 24px;white-space:pre-wrap;word-break:break-all;color:#b8c2d6;font-size:13px">' +
        escHtml(JSON.stringify(m.input || {}, null, 2)) +
        '</div>'
    } catch (e) {
      /* ignore */
    }
    return (
      '<div style="margin-bottom:8px">' +
      logTimeHtml(m.time) +
      '🔧 <span style="color:#5b9eff;font-weight:600">' +
      escHtml(m.tool || 'tool') +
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
      ? '#ff5b5b'
      : type === 'task:retry'
        ? '#f0a741'
        : type === 'reasoning'
          ? '#a0aac0'
          : '#e0e6f0'
  return (
    '<div style="margin-bottom:8px">' +
    logTimeHtml(m.time) +
    icon +
    ' <span style="color:' +
    color +
    ';white-space:pre-wrap;word-break:break-all">' +
    escHtml(m.content || m.tool || '') +
    '</span></div>'
  )
}
function logStatusHtml(st) {
  const color =
    st === 'success'
      ? '#2ecc71'
      : st === 'failed'
        ? '#ff5b5b'
        : st === 'running' || st === 'dispatched'
          ? '#5b9eff'
          : '#8a94a6'
  return '<span style="color:' + color + '">●</span> ' + escHtml(st || '')
}
function logScrollToEnd() {
  setTimeout(function () {
    const el = document.querySelector('.ev__tl-body')
    if (el) el.scrollTop = el.scrollHeight
  }, 0)
}
function logLoadInfo(tid) {
  API()
    .get('/task-logs/' + encodeURIComponent(tid) + '/info')
    .then(function (info) {
      if (!info || !logDlg.open || logDlg.taskId !== tid) return
      const bits = []
      if (info.agent_name) {
        bits.push(
          '🤖 ' +
            escHtml(info.agent_name) +
            (info.agent_version
              ? ' <span style="color:var(--t3)">v' + escHtml(info.agent_version) + '</span>'
              : '')
        )
      }
      if (info.device_name) bits.push('🖥 ' + escHtml(info.device_name))
      if (info.last_ip) bits.push('🌐 ' + escHtml(info.last_ip))
      if (info.owner_name) bits.push('👤 ' + escHtml(info.owner_name))
      if (info.spec) bits.push('⚙️ ' + escHtml(info.spec))
      if (info.model) bits.push('🧠 ' + escHtml(info.model))
      if (info.cpu_percent) bits.push('📊 CPU ' + Number(info.cpu_percent).toFixed(1) + '%')
      if (info.memory_percent) bits.push('💾 MEM ' + Number(info.memory_percent).toFixed(1) + '%')
      logDlg.infoHtml = bits
        .map(function (b) {
          return '<span>' + b + '</span>'
        })
        .join('')
      if (info.status) {
        logDlg.status = info.status
        logDlg.statusHtml = logStatusHtml(info.status)
      }
      logInfoLoaded = true
    })
    .catch(function () {
      /* 静默降级，与 EventView 一致 */
    })
}
function pollLog() {
  if (!logDlg.open || !logDlg.taskId) return
  const tid = logDlg.taskId
  // Issue #3812：两条请求合并成一轮——任一条失败只计一次失败（不加速降频），
  // 401 由轮询器停机并亮横幅（旧实现两条 catch 各自静默吞错、2s 无限打点）。
  Promise.all([
    API()
      .get('/task-logs/' + encodeURIComponent(tid) + '/messages?since=' + logSince)
      .then(function (d) {
        if (!logDlg.open || logDlg.taskId !== tid) return
        const msgs = Array.isArray(d) ? d : ((d && d.messages) || [])
        logDlg.loading = false
        if (msgs.length) {
          logSince = msgs[msgs.length - 1].seq
          let add = ''
          msgs.forEach(function (m) {
            const line = logMsgHtml(m)
            if (line) add += line
          })
          if (add) {
            logDlg.html += add
            logScrollToEnd()
          }
        }
      }),
    API()
      .get('/runtime/tasks/' + encodeURIComponent(tid) + '/status')
      .then(function (d) {
        if (!logDlg.open || logDlg.taskId !== tid) return
        if (d && d.status) {
          logDlg.status = d.status
          logDlg.statusHtml = logStatusHtml(d.status)
          logDlg.killVisible = d.status === 'running' || d.status === 'dispatched'
          if (d.status !== 'running' && d.status !== 'dispatched') {
            stopLogTimer()
            if (!logInfoLoaded) logLoadInfo(tid)
          }
        }
      }),
  ]).then(
    function () {
      logDlgPoller.noteSuccess()
    },
    function (e) {
      logDlg.loading = false
      if (!logDlg.html) logDlg.lines.push((e && e.message) || String(e))
      logDlgPoller.noteError(e)
    }
  )
}
// Issue #3812：日志弹窗轮询器（2s）——401 停机，非 401 连续 3 次降频 10s
const logDlgPoller = createSessionPoller({
  intervalMs: APV_LOG_POLL_INTERVAL_MS,
  degradeIntervalMs: APV_LOG_POLL_DEGRADE_MS,
  tick: pollLog,
  onSessionExpired: markSessionExpired,
  onSessionRestored: resumeAfterSessionRestored,
})
function stopLogTimer() {
  logDlgPoller.stop()
}
// 日志按钮：页面内弹窗（不依赖 event-view 的 window.openTaskLog）
function openTaskLog(e) {
  if (!e || !e.agent_task_id) return
  closeLog()
  logDlg.open = true
  logDlg.taskId = e.agent_task_id
  logDlg.execId = e.id
  logDlg.title = tt('exec.log_title', { id: e.id })
  logDlg.status = e.status || ''
  logDlg.statusHtml = logStatusHtml(e.status || '')
  logDlg.html = ''
  logDlg.lines = []
  logDlg.infoHtml = ''
  logDlg.loading = true
  logDlg.fs = false
  logDlg.killVisible = logDlg.status === 'running' || logDlg.status === 'dispatched'
  logDlg.terminating = false
  logSince = 0
  logInfoLoaded = false
  logLoadInfo(e.agent_task_id)
  if (sessionExpired.value) return // 失效态不恢复打点，等重新登录（session-restored）
  pollLog()
  logDlgPoller.start()
}
function closeLog() {
  logDlg.open = false
  logDlg.taskId = ''
  logDlg.html = ''
  logDlg.lines = []
  logDlg.infoHtml = ''
  logDlg.loading = false
  logDlg.fs = false
  logDlg.killVisible = false
  logDlg.terminating = false
  logSince = 0
  stopLogTimer()
}
// 终止按钮/提示文案复用事件页词条（events.*），不新增语言包键
function ev(key, vars) {
  return G.I18N.t('events.' + key, vars)
}
function terminateLogTask() {
  const tid = logDlg.taskId
  if (!tid || logDlg.terminating) return
  logDlg.terminating = true
  API()
    .post('/runtime/tasks/' + encodeURIComponent(tid) + '/cancel')
    .then(function () {
      logDlg.terminating = false
      logDlg.killVisible = false
      app().showToast(ev('task_terminated_sent'))
    })
    .catch(function (e) {
      logDlg.terminating = false
      app().showToast(ev('terminate_failed', { msg: (e && e.message) || String(e) }))
    })
}
function copyLog() {
  const box = document.querySelector('.ev__tl-body')
  const text = box ? box.innerText : ''
  if (!text) return
  const nav = G.window.navigator
  if (nav && nav.clipboard && nav.clipboard.writeText) {
    nav.clipboard.writeText(text).then(
      function () {
        app().showToast(tt('exec.log_copied'))
      },
      function () {}
    )
    return
  }
  const ta = document.createElement('textarea')
  ta.value = text
  document.body.appendChild(ta)
  ta.select()
  try {
    document.execCommand('copy')
    app().showToast(tt('exec.log_copied'))
  } catch (err) {}
  ta.remove()
}
function startLogPoll(e) {
  if (!e || !e.id || !e.agent_task_id) return
  if (sessionExpired.value) return // 失效态不打点，等重新登录后按打开态重建
  stopLogPoll(e.id)
  let since = 0
  const poller = createSessionPoller({
    intervalMs: APV_EXEC_POLL_INTERVAL_MS,
    degradeIntervalMs: APV_EXEC_POLL_DEGRADE_MS,
    onSessionExpired: markSessionExpired,
    onSessionRestored: resumeAfterSessionRestored,
    // Issue #3812：两条请求合并成一轮——任一条失败只计一次失败；401 停机 + 横幅，
    // 非 401 连续 3 次降频 10s（旧实现两条 catch 都静默吞错、3s 无限打点）。
    tick: function () {
      Promise.all([
        API()
          .get('/task-logs/' + e.agent_task_id + '/messages?since=' + since)
          .then(function (d) {
            const msgs = Array.isArray(d) ? d : ((d && d.messages) || [])
            if (!msgs.length) return
            since = msgs[msgs.length - 1].seq
            const lines = msgs
              .map(function (m) {
                const ty = m.type || ''
                const content = m.content || m.tool || ''
                if (ty === 'text') return content.substring(0, 200)
                if (ty === 'step_start') return '▶ ' + content
                if (ty === 'step_finish') return '✓ ' + content
                if (ty === 'tool_use') return '🔧 ' + (m.tool || '')
                if (ty === 'error') return '❌ ' + content
                return ''
              })
              .filter(Boolean)
            if (lines.length) {
              // 追加到对应 pre（DOM 直更，等价老代码）
              const pres = document.querySelectorAll('.apv-exec-pre')
              pres.forEach(function (pre) {
                pre.textContent += lines.join('\n') + '\n'
                pre.scrollTop = pre.scrollHeight
              })
            }
          }),
        // 检查执行是否结束
        API()
          .get('/autopilot/executions?task_id=' + detailId.value + '&limit=50')
          .then(function (d) {
            const cur = (d.executions || []).find(function (x) {
              return x.id === e.id
            })
            if (cur && cur.status !== 'running' && cur.status !== 'dispatched') {
              stopLogPoll(e.id)
              loadExecutions(detailId.value)
            }
          }),
      ]).then(
        function () {
          poller.noteSuccess()
        },
        function (err) {
          poller.noteError(err)
        }
      )
    },
  })
  logPollers[e.id] = poller
  poller.start()
}
function stopLogPoll(execId) {
  if (logPollers[execId]) {
    logPollers[execId].dispose()
    delete logPollers[execId]
  }
}
function stopAllLogPolls() {
  Object.keys(logPollers).forEach(stopLogPoll)
}
// Issue #3812：会话失效收口——两条高频日志轮询 + 弹窗轮询全停（幂等）
function markSessionExpired() {
  stopLogTimer()
  stopAllLogPolls()
  sessionExpired.value = true
}
// Issue #3812：登录恢复后只回启「仍在打开态」的日志（隐藏/已结束的不复活）
function resumeAfterSessionRestored() {
  if (!sessionExpired.value) return
  sessionExpired.value = false
  const view = String(G.window._currentView || '')
  if (view.indexOf('autopilot') !== 0) return
  if (
    logDlg.open &&
    logDlg.taskId &&
    (logDlg.status === 'running' || logDlg.status === 'dispatched')
  ) {
    pollLog()
    logDlgPoller.start()
  }
  ;(executions.value || []).forEach(function (ex) {
    if (!ex || !openExec.has(ex.id)) return
    if (ex.status !== 'running' && ex.status !== 'dispatched') return
    if (!ex.agent_task_id) return
    startLogPoll(ex)
  })
}
function relogin() {
  if (app() && app().showLogin) app().showLogin()
}
// findings 徽标
function sevIcon(sev) {
  return { high: '🔴', medium: '🟡', low: '🔵' }[sev] || '•'
}
function sevColor(sev) {
  return { high: '#dc3545', medium: 'var(--c-warning)', low: 'var(--a-text)' }[sev] || 'var(--t3)'
}
// 高级选项保存
function saveAdvanced() {
  if (!detailId.value) return
  const wb = detailWbOn.value ? detailWbBranch.value || '' : ''
  const cf = collectFields(detailCustomFields.value)
  if (cf.error) {
    app().showToast(cf.error)
    return
  }
  API()
    .put('/autopilot/tasks/' + detailId.value, { work_branch: wb, custom_fields: cf.fields })
    .then(function () {
      app().showToast(tt('advanced.saved'))
    })
    .catch(function (e) {
      app().showToast(tt('advanced.save_failed', { msg: e.message || e }))
    })
}
function addDetailField() {
  detailCustomFields.value.push({ name: '', value: '', show: false })
}
// ═══ 派发问题 ═══
function dispatchFinding(execId, f) {
  dispatchDlg.open = true
  dispatchDlg.execId = execId
  dispatchDlg.finding = f
  dispatchDlg.title = f.title || ''
  dispatchDlg.desc = f.description || ''
  dispatchDlg.sceneId = ''
  dispatchDlg.submitting = false
  // 从详情 task 取 repo_key（详情页不在 currentRepo 上下文）
  const repo = stripRepoPrefix((detail.value && detail.value.repo_key) || '')
  API()
    .get('/scenes?repo=' + encodeURIComponent(repo))
    .then(function (d) {
      dispatchScenes.value = d.scenes || []
    })
    .catch(function (e) {
      app().showToast(tt('dispatch.scenes_load_failed', { msg: e.message || e }))
    })
}
function confirmDispatch() {
  if (!dispatchDlg.title.trim()) {
    app().showToast(tt('dispatch.title_required'))
    return
  }
  if (!dispatchDlg.desc.trim()) {
    app().showToast(tt('dispatch.desc_required'))
    return
  }
  dispatchDlg.submitting = true
  API()
    .post('/autopilot/executions/' + dispatchDlg.execId + '/dispatch', {
      finding_id: dispatchDlg.finding.id,
      title: dispatchDlg.title.trim(),
      description: dispatchDlg.desc.trim(),
      scene_id: dispatchDlg.sceneId,
    })
    .then(function (d) {
      app().showToast(tt('dispatch.created', { n: d.issue_number || '' }))
      dispatchDlg.open = false
      // 重载 findings
      delete findingsMap.value[dispatchDlg.execId]
      API()
        .get('/autopilot/executions/' + dispatchDlg.execId + '/findings')
        .then(function (dd) {
          findingsMap.value = Object.assign({}, findingsMap.value, {
            [dispatchDlg.execId]: dd.findings || [],
          })
        })
        .catch(function () {})
    })
    .catch(function (e) {
      dispatchDlg.submitting = false
      app().showToast(tt('dispatch.failed', { msg: e.message || e }))
    })
}

// ═══ 创建/编辑弹窗 ═══
function clearFilters() {
  scope.value = 'all'
  search.value = ''
}
function showCreate(templateId) {
  const tpl = templateId ? TEMPLATES.find((t) => t.id === templateId) : null
  formPayloadError.value = null
  dlg.open = true
  dlg.editingId = null
  dlg.repoKey = ''
  dlg.name = tpl ? tt(tpl.title_key) : ''
  dlg.instruction = tpl ? tt(tpl.inst_key) : ''
  dlg.maxRetry = 3
  dlg.workBranch = ''
  dlg.wbOn = false
  dlg.expanded = false
  dlg.polishing = false
  dlg.submitting = false
  dlgCustomFields.value = []
  selectedSkill.value = ''
  cron.value = tpl ? tpl.cron : '0 9 * * *'
  parseCron(cron.value)
  syncCron()
  // 加载分支列表（当前仓库）
  loadDlgBranches()
}
function editTask(id) {
  dlg.editingId = id
  API()
    .get('/autopilot/tasks/' + id)
    .then(function (t) {
      formPayloadError.value = null
      dlg.open = true
      dlg.repoKey = t.repo_key || '' // Issue #486：引擎列表按该仓库过滤
      dlg.name = t.name || ''
      dlg.instruction = t.instruction || ''
      dlg.maxRetry = typeof t.max_retry === 'number' ? t.max_retry : 3
      dlg.workBranch = t.work_branch || ''
      dlg.wbOn = !!t.work_branch
      dlg.expanded = false
      dlg.polishing = false
      dlg.submitting = false
      selectedEngines.clear()
      // Issue #1011：引擎选择键 uid 优先——uid 模式任务直接用 uids；legacy 任务回落 ids
      const engineKeys = t.engine_runtime_uids && t.engine_runtime_uids.length
        ? t.engine_runtime_uids
        : t.engine_runtime_ids || []
      engineKeys.forEach((k) => selectedEngines.add(String(k)))
      selectedSkill.value = t.skill_name || ''
      dlgCustomFields.value = (t.custom_fields || []).map((f) => ({
        name: f.name || '',
        value: f.value || '',
        show: !computeIsSecret(f.name, f.is_secret),
      }))
      cron.value = t.cron || '0 9 * * *'
      parseCron(cron.value)
      syncCron()
      // 分支列表：用 task.repo_key
      loadBranches(t.repo_key, dlgBranches, dlgBranchState, function (branches) {
        if (!dlg.workBranch) dlg.workBranch = branches[0].name
      })
    })
    .catch(function (e) {
      app().showToast(tt('list.load_failed', { msg: e.message || e }))
    })
}
function addDlgField() {
  dlgCustomFields.value.push({ name: '', value: '', show: false })
}
// 润色指令（20s 超时）
function polishInstruction() {
  if (!dlg.instruction.trim()) {
    app().showToast(tt('form.polish_empty_instruction'))
    return
  }
  dlg.polishing = true
  API()
    .post('/autopilot/polish', { name: dlg.name, instruction: dlg.instruction }, 20000)
    .then(function (d) {
      if (d.instruction) {
        dlg.instruction = d.instruction
        app().showToast(tt('form.polish_done'))
      }
      dlg.polishing = false
    })
    .catch(function (e) {
      app().showToast(tt('form.polish_failed', { msg: e.message || e }))
      dlg.polishing = false
    })
}
// 提交
function submitForm() {
  const name = dlg.name.trim()
  const instruction = dlg.instruction.trim()
  let retry = parseInt(dlg.maxRetry, 10)
  if (isNaN(retry) || retry < 0 || retry > 10) retry = 3
  if (!name) {
    app().showToast(tt('form.name_required'))
    return
  }
  if (!instruction) {
    app().showToast(tt('form.instruction_required'))
    return
  }
  const cf = collectFields(dlgCustomFields.value)
  if (cf.error) {
    app().showToast(cf.error)
    return
  }
  const wb = dlg.wbOn ? dlg.workBranch || '' : ''
  const repo = currentRepo()
  // 同名仓跨平台隔离：平台缺失时宁可拦下也不猜——猜错的代价是任务被建到另一个平台的同名仓
  //（正是「GitCode 侧建自定义任务却建到 GitHub」这个现象）。
  const _rk = (repo && (repo.repoKey || repoKeyOf({ full_name: repo.fullName || '', provider: repo.provider }))) || ''
  if (!_rk || _rk.indexOf(':') <= 0) {
    const _msg = tt('form.repo_required')
    app().showToast(_msg)
    return
  }
  const body = {
    name: name,
    repo_key: _rk,
    instruction: instruction,
    skill_name: selectedSkill.value,
    cron: cron.value,
    max_retry: retry,
    // Issue #1011 姊妹字段升格：选中引擎全部有 uid → 提交 engine_runtime_uids（清空 ids）；
    // 存在无 uid 引擎（未迁移）→ 回落 legacy ids 提交（两字段不同时非空）
    engine_runtime_uids: [],
    engine_runtime_ids: [],
    custom_fields: cf.fields,
    work_branch: wb,
  }
  {
    const selKeys = Array.from(selectedEngines)
    const uidSel = []
    const idSel = []
    selKeys.forEach(function (k) {
      const e = engineByKey(k)
      if (e && e.engine_uid) uidSel.push(String(e.engine_uid))
      else if (/^\d+$/.test(String(k))) idSel.push(parseInt(k, 10))
      else if (e) idSel.push(e.id)
    })
    if (selKeys.length && uidSel.length === selKeys.length) {
      body.engine_runtime_uids = uidSel
      body.engine_runtime_ids = []
    } else {
      body.engine_runtime_uids = []
      body.engine_runtime_ids = idSel
    }
  }
  if (!dlg.editingId) body.enabled = true
  dlg.submitting = true
  const req = dlg.editingId
    ? API().put('/autopilot/tasks/' + dlg.editingId, body)
    : API().post('/autopilot/tasks', body)
  req
    .then(function () {
      app().showToast(dlg.editingId ? tt('form.saved') : tt('form.created'))
      formPayloadError.value = null
      dlg.open = false
      loadTasks()
      // 详情页编辑后刷新
      if (
        G.window._currentView === 'autopilot-detail' &&
        detailId.value &&
        String(detailId.value) === String(dlg.editingId)
      ) {
        loadDetail(detailId.value)
      }
    })
    .catch(function (e) {
      dlg.submitting = false
      const pe = payloadErrorFrom(e)
      if (pe) {
        formPayloadError.value = pe
        app().showToast(tt('payload_guard.form_toast', { kinds: pe.summary }))
        return
      }
      formPayloadError.value = null
      app().showToast(
        tt(dlg.editingId ? 'form.save_failed' : 'form.create_failed', { msg: e.message || e })
      )
    })
}

// ═══ 引擎选择器 ═══
// Issue #1310：引擎显示名统一「引擎名（凭据名）」——instance_name 仅作最后兼容
function engineDisplayName(e) {
  if (!e) return ''
  return e.display_name || e.engine_name || e.name || e.instance_name || ''
}
// Issue #486：表单对应仓库 full_name（无平台前缀）；编辑态用原任务仓库，新建用当前仓库
function formRepoKey() {
  let rk = stripRepoPrefix(dlg.repoKey || '')
  if (!rk) {
    const cur = currentRepo()
    rk = stripRepoPrefix((cur && (cur.repoKey || cur.fullName)) || '')
  }
  return rk.split('/').length === 2 ? rk : ''
}
function loadEngines(force) {
  const key = formRepoKey()
  if (!force && enginesLoaded.value && enginesRepoKey === key) return Promise.resolve()
  // 后端按 #277 口径过滤：当前仓库 + 本人 + 全局引擎
  const qs = key ? '?repo=' + encodeURIComponent(key) : ''
  return API()
    .get('/settings/agent-runtimes' + qs)
    .then(function (d) {
      engines.value = (d.runtimes || d || []).filter((e) => e.status === 'online' && e.healthy !== false)
      enginesRepoKey = key
      enginesLoaded.value = true
    })
    .catch(function () {
      engines.value = []
      enginesRepoKey = key
      enginesLoaded.value = true
    })
}
function openEnginePicker() {
  loadEngines()
  engPicker.open = true
  engPicker.q = ''
  engPicker.type = ''
  engPicker.scope = ''
}
// Issue #1011：选择键 uid 优先（无 uid 引擎回落 id）——字符串键统一存 Set
function engineKey(e) {
  return String((e && e.engine_uid) || (e && e.id) || '')
}
// Issue #1011：选择键 → 引擎行（uid 优先，id 兜底；键统一字符串比较）
function engineByKey(key) {
  const k = String(key)
  for (let i = 0; i < engines.value.length; i++) {
    const e = engines.value[i]
    if (String(e.id) === k || String(e.engine_uid || '') === k) return e
  }
  return null
}
function toggleEngine(key) {
  if (selectedEngines.has(key)) {
    selectedEngines.delete(key)
    return
  }
  // Issue #486：已超出当前可见范围的引擎只允许取消，不允许重新选中
  if (detachedEngineKeys.value.indexOf(key) >= 0) return
  selectedEngines.add(key)
}
// Issue #486：编辑态原绑定但不在当前可见列表里的引擎（仅可移除）
// Issue #1011：双轨匹配——选中键按 uid 或 id 都算可见（防 uid 任务被误判 detached）
const detachedEngineKeys = computed(() => {
  if (!enginesLoaded.value) return []
  const visible = new Set(engines.value.map((e) => engineKey(e)))
  return Array.from(selectedEngines).filter((k) => !visible.has(k))
})
const engAvailTypes = computed(() => {
  // [B6 尾/C08-A2] 类型归并读后端 annotate 的 page_type（单源派生），前端零引擎名判定
  const types = []
  engines.value.forEach(function (e) {
    const tn = e.page_type || ''
    if (tn && !types.includes(tn)) types.push(tn)
  })
  return types
})
const engAvailScopes = computed(() => {
  const scopes = []
  engines.value.forEach(function (e) {
    const sc = e.scope || 'global'
    if (SCOPE_ORDER.includes(sc) && !scopes.includes(sc)) scopes.push(sc)
  })
  return scopes
})
const engFiltered = computed(() => {
  const q = engPicker.q.toLowerCase().trim()
  return engines.value.filter(function (e) {
    if (q) {
      const hay = [
        engineDisplayName(e),
        e.name,
        e.alias,
        e.host_name,
        e.worker_name,
        e.instance_name,
        e.scope,
        (e.tags || []).join(' '),
      ]
        .join(' ')
        .toLowerCase()
      if (hay.indexOf(q) < 0) return false
    }
    if (engPicker.type) {
      const ename = (e.name || '').toLowerCase()
      if (ename.indexOf(engPicker.type) < 0) return false
    }
    if (engPicker.scope && (e.scope || 'global') !== engPicker.scope) return false
    return true
  })
})
const engByScope = computed(() => {
  const groups = {}
  engFiltered.value.forEach(function (e) {
    const s = e.scope || 'global'
    if (!groups[s]) groups[s] = []
    groups[s].push(e)
  })
  return groups
})
const ENG_TAG_COLORS = {
  all: '#6366f1',
  vod: '#ec4899',
  issue: '#ef4444',
  coding: '#3b82f6',
  qa: '#a855f7',
  sre: '#f59e0b',
}
const SCOPE_COLORS = { global: '#6366f1', user: 'var(--g)', repo: '#f59e0b', local: 'var(--t3)' }
function tagColor(t) {
  return ENG_TAG_COLORS[t] || '#999'
}
function tgTag(t) {
  const tn = typeof t === 'string' ? t : t.tag || ''
  return tn === 'all' ? 'All' : tn.charAt(0).toUpperCase() + tn.slice(1)
}
function scopeColor(s) {
  return SCOPE_COLORS[s] || '#999'
}
function scopeLabel(s) {
  const v = tt('engine_picker.scope_' + s)
  return v && v !== 'autopilot.engine_picker.scope_' + s ? v : s
}

// ═══ 技能选择器 ═══
function openSkillPicker() {
  // 每次打开重新拉取（老代码注释：全局缓存切仓库不失效）
  // Issue #6274：定时任务候选改走 Autopilot 专用接口——包含当前仓库 repo 级技能
  // （不限 agent_type）与通用技能；不再只按 agent_type=auto 过滤（该类型恒空）。
  const repo = currentRepo()
  const rk = repo && (repo.repoKey || repo.fullName) ? repo.repoKey || repo.fullName : ''
  const url = '/autopilot/skill-candidates' + (rk ? '?repo_key=' + encodeURIComponent(rk) : '')
  API()
    .get(url)
    .then(function (d) {
      autoSkills.value = (d.skills || []).map(function (s) {
        return {
          skill_name: s.name || s.skill_name,
          display_name: s.display_name || s.name || s.skill_name,
          description: s.description || '',
          scope: s.scope || '',
        }
      })
      skillPicker.open = true
      skillPicker.q = ''
    })
    .catch(function () {
      autoSkills.value = []
      skillPicker.open = true
      skillPicker.q = ''
    })
}
function pickSkill(name) {
  selectedSkill.value = name
}
const SKILL_SCOPE_COLORS = { official: '#6366f1', user: 'var(--g)', repo: '#f59e0b' }
function skillScopeColor(s) {
  return SKILL_SCOPE_COLORS[s] || '#999'
}
function skillScopeLabel(s) {
  const v = tt('skill_picker.scope_' + s)
  return v && v !== 'autopilot.skill_picker.scope_' + s ? v : s
}
const SKILL_GROUP_ORDER = ['official', 'repo', 'user']
// 与场景详情编辑模式一致：按来源分组、组内保持接口顺序，组头带数量
const skillAutoGroups = computed(() => {
  const buckets = {}
  skillFiltered.value.forEach(function (sk) {
    const sc = sk.scope || 'official'
    if (!buckets[sc]) buckets[sc] = []
    buckets[sc].push(sk)
  })
  const order = SKILL_GROUP_ORDER.filter(function (k) { return buckets[k] })
  Object.keys(buckets).forEach(function (k) {
    if (order.indexOf(k) < 0) order.push(k)
  })
  return order.map(function (k) {
    return { key: k, label: skillScopeLabel(k), items: buckets[k] }
  })
})
const skillFiltered = computed(() => {
  const q = skillPicker.q.toLowerCase().trim()
  if (!q) return autoSkills.value
  return autoSkills.value.filter(function (s) {
    const hay = [s.skill_name, s.display_name, s.description].join(' ').toLowerCase()
    return hay.indexOf(q) >= 0
  })
})

// ═══ 生命周期 ═══
function onDocClick(e) {
  // 关闭 kebab 菜单
  if (rowMenu.open && !e.target.closest('.apv-rowmenu') && !e.target.closest('.apv-kebab')) {
    closeRowMenu()
  }
}
onMounted(function () {
  document.addEventListener('click', onDocClick)
  // Issue #3812：api.js 401 清 token 后广播；本页收到即停机 + 亮横幅（幂等）。
  G.window.addEventListener('grape:session-expired', markSessionExpired)
  G.window.addEventListener('grape:session-restored', resumeAfterSessionRestored)
  if (props.initialDetailId) {
    G.window._currentView = 'autopilot-detail' // renderAutopilotDetail 契约（入口已设，防御）
    loadDetail(props.initialDetailId)
  } else {
    G.window._currentView = 'autopilot'
    loadTasks()
  }
})
onBeforeUnmount(function () {
  document.removeEventListener('click', onDocClick)
  stopAllLogPolls()
  closeLog()
  logDlgPoller.dispose()
  G.window.removeEventListener('grape:session-expired', markSessionExpired)
  G.window.removeEventListener('grape:session-restored', resumeAfterSessionRestored)
})
</script>

<style scoped>
.apv {
  min-height: 100%;
}
/* Issue #3812：会话失效横幅（与看板 #3734 的 isk-session-banner 同款视觉，文档流内，
   不遮挡列表/详情；按钮复用存量 bt bt-p bt-s） */
.apv-session-banner {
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
.apv-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.apv-toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 12px;
  flex-wrap: wrap;
}
.apv-scopes {
  display: flex;
  gap: 0;
}
.apv-search {
  flex: 1;
  min-width: 120px;
  padding: 6px 10px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 12px;
  background: var(--c);
  color: var(--t);
  outline: none;
}
.apv-sel {
  padding: 6px 10px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 12px;
  background: var(--c);
  color: var(--t);
}
/* 表格 */
.apv-grid {
  display: grid;
  grid-template-columns: minmax(120px, 1fr) 140px 130px 110px 110px 60px 36px;
  gap: 0;
  font-size: 12px;
  margin-top: 12px;
}
.apv-gridrow {
  display: contents;
}
.apv-gridrow > div {
  border-bottom: 1px solid var(--b);
}
.apv-gridhead > div {
  height: 36px;
  display: flex;
  align-items: center;
  padding: 0 8px;
  color: var(--t2);
  font-size: 11px;
  font-weight: 600;
  border-bottom: 2px solid var(--b);
}
.apv-gridrow > div {
  height: 44px;
  display: flex;
  align-items: center;
  padding: 0 8px;
}
.apv-grid--cards .apv-gridrow:not(.apv-gridhead) {
  cursor: pointer;
}
.apv-th {
  cursor: pointer;
}
.apv-c-name {
  cursor: pointer;
  overflow: hidden;
}
.apv-cname {
  font-weight: 500;
  font-size: 12px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}
.apv-wb-chip {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  flex: 0 1 auto;
  min-width: 0;
  max-width: 100%;
  height: 21px;
  padding: 0 6px;
  border-radius: 5px;
  background: #f5f5f7;
  color: #5f6b7a;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 10.5px;
  font-weight: 500;
  line-height: 1;
  letter-spacing: 0.1px;
  white-space: nowrap;
  vertical-align: middle;
}
.apv-wb-chip svg {
  flex: none;
  width: 10px;
  height: 10px;
  fill: none;
  stroke: #8b93a0;
  stroke-width: 1.8;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.apv-wb-chip .br {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.apv-c-wb {
  overflow: hidden;
}
.apv-c-wb .apv-wb-chip {
  margin-left: 0;
}
.apv-wb-none {
  color: var(--t3);
}
.apv-c-cron {
  color: var(--t3);
}
.apv-mono {
  font-family: monospace;
  font-size: 10px;
  color: var(--t3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.apv-c-last {
  gap: 4px;
}
.apv-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
}
.apv-time {
  font-size: 11px;
  color: var(--t2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}
/* Issue #3733：不可派发徽标（列表状态列） */
.apv-warn {
  color: var(--c-warning);
  font-size: 11px;
  margin-right: 2px;
  cursor: help;
}
/* Issue #3733：详情页不可派发提示条（原因 + 补齐入口） */
.apv-blocked {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 10px 12px;
  margin-bottom: 16px;
  border: 1px solid var(--c-warning);
  border-radius: 8px;
  background: color-mix(in srgb, var(--c-warning) 8%, transparent);
}
.apv-blocked-ic {
  font-size: 14px;
  line-height: 1.4;
  color: var(--c-warning);
  flex-shrink: 0;
}
.apv-blocked-txt {
  display: flex;
  flex-direction: column;
  gap: 2px;
  flex: 1;
  min-width: 0;
  font-size: 12px;
  color: var(--t2);
}
.apv-blocked-txt b {
  color: var(--a-text);
  font-weight: 600;
}
.apv-payload-tag {
  margin-left: 6px;
  padding: 1px 6px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--c-warning) 12%, transparent);
  color: var(--c-warning);
  font-size: 10px;
  font-weight: 500;
}
.apv-payload-info {
  margin: -8px 0 16px;
  padding: 10px 12px;
  border: 1px solid color-mix(in srgb, var(--c-warning) 35%, transparent);
  border-radius: 8px;
  background: color-mix(in srgb, var(--c-warning) 5%, transparent);
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 12px;
  color: var(--t2);
}
.apv-payload-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.apv-payload-item b {
  color: var(--a-text);
  font-weight: 600;
}
.apv-payload-recover {
  color: var(--t3);
  font-size: 11px;
}
.apv-payload-err {
  margin-top: 8px;
  padding: 10px 12px;
  border: 1px solid color-mix(in srgb, var(--c-warning) 45%, transparent);
  border-radius: 8px;
  background: color-mix(in srgb, var(--c-warning) 8%, transparent);
  display: flex;
  flex-direction: column;
  gap: 8px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--t2);
}
.apv-payload-err-hd {
  font-weight: 600;
  color: var(--c-warning);
}
.apv-payload-err-it {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.apv-payload-err-title {
  font-weight: 600;
  color: var(--a-text);
}
.apv-payload-err-trig code {
  padding: 1px 4px;
  border-radius: 4px;
  background: var(--bg);
  font-size: 11px;
}
.apv-payload-err-pos {
  color: var(--t3);
  margin-left: 4px;
}
.apv-c-act {
  padding: 0 4px;
  justify-content: center;
  position: relative;
}
.apv-kebab {
  border: none;
  background: transparent;
  cursor: pointer;
  padding: 4px;
  border-radius: 4px;
  color: var(--t3);
  font-size: 16px;
  line-height: 1;
}
.apv-gridrow:not(.apv-gridhead):hover > div {
  background: rgba(0, 0, 0, 0.03);
}
/* 空状态 */
.apv-empty {
  padding: 8px 0 24px;
  text-align: center;
}
.apv-tplgrid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 10px;
  max-width: 720px;
  margin: 0 auto;
  text-align: left;
}
.apv-tplcard {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 12px;
  border: 1px solid var(--b);
  border-radius: 10px;
  background: var(--c);
  cursor: pointer;
  text-align: left;
  transition: all 0.15s;
  font-family: inherit;
}
.apv-tplcard:hover {
  border-color: var(--a);
}
.apv-tpl-ic {
  font-size: 20px;
  flex-shrink: 0;
}
.apv-tpl-t {
  font-size: 13px;
  font-weight: 600;
  color: var(--t);
}
.apv-tpl-d {
  font-size: 11px;
  color: var(--t2);
  margin-top: 2px;
}
.apv-nomatch {
  padding: 24px;
  text-align: center;
  color: var(--t3);
}
/* 详情页 */
.apv-dp-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 16px;
}
.apv-dp-status {
  font-size: 12px;
  color: var(--t2);
}
.apv-switch {
  position: relative;
  width: 36px;
  height: 20px;
  border-radius: 10px;
  background: var(--b);
  transition: background 0.2s;
  cursor: pointer;
  flex-shrink: 0;
  display: inline-block;
}
.apv-switch.on {
  background: #28a745;
}
.apv-switch.sm {
  width: 32px;
  height: 18px;
  border-radius: 9px;
}
.apv-knob {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 16px;
  height: 16px;
  border-radius: 50%;
  background: var(--on-accent);
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.2);
  transition: left 0.2s;
}
.apv-switch.on .apv-knob {
  left: 18px;
}
.apv-switch.sm .apv-knob {
  width: 14px;
  height: 14px;
}
.apv-switch.sm.on .apv-knob {
  left: 16px;
}
.apv-card {
  margin-bottom: 16px;
}
.apv-infogrid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
  font-size: 13px;
}
.apv-lbl {
  color: var(--t2);
}
.apv-detach {
  background: rgba(255, 59, 48, 0.08);
  border: 1px solid rgba(255, 59, 48, 0.18);
  border-radius: 12px;
  padding: 10px 14px;
  margin-top: 12px;
  font-size: 11px;
  color: var(--r);
  line-height: 1.6;
}
.apv-instr-wrap {
  margin-top: 12px;
}
.apv-instr {
  white-space: pre-wrap;
  font-size: 13px;
  margin-top: 4px;
  padding: 10px;
  background: var(--bg);
  border-radius: 6px;
  font-family: inherit;
}
.apv-cronrow {
  display: flex;
  align-items: center;
  gap: 12px;
  font-size: 13px;
}
.apv-cronrow .apv-mono {
  font-size: 13px;
  color: var(--t);
}
.apv-cronsub {
  margin-top: 8px;
  font-size: 12px;
  color: var(--t2);
}
.apv-cronsub + .apv-cronsub {
  margin-top: 4px;
}
/* 高级选项 */
.apv-adv-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.apv-adv-wb {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.apv-lbl-s {
  font-size: 12px;
  font-weight: 600;
  color: var(--t2);
}
.apv-lbl-m {
  font-size: 13px;
  color: var(--t3);
  white-space: nowrap;
}
.apv-wb-lbl {
  font-size: 11px;
  color: var(--t3);
}
.apv-wb-lbl.on {
  color: #28a745;
}
.apv-adv-wbsel {
  margin-bottom: 12px;
}
.apv-adv-wbsel.off {
  opacity: 0.5;
  pointer-events: none;
}
.apv-branchsel :deep(.agss) {
  display: flex;
  width: 100%;
  max-width: none;
}
.apv-branchsel :deep(.agss-trigger) {
  width: 100%;
  max-width: none;
  padding: 8px 12px;
  border-color: var(--b);
  border-radius: 8px;
  background: var(--c);
  font-size: 13px;
}
.apv-input {
  width: 100%;
  padding: 8px 12px;
  border: 1px solid var(--b);
  border-radius: 8px;
  font-size: 13px;
  background: var(--c);
  color: var(--t);
  outline: none;
  min-width: 0;
}
.apv-input.lg {
  font-size: 14px;
  font-weight: 500;
}
.apv-input.area {
  resize: none;
  font-family: inherit;
}
/* 自定义字段 */
.apv-cf-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.apv-cf-row {
  display: flex;
  gap: 8px;
  align-items: center;
}
.apv-cf-key {
  width: 130px;
  flex-shrink: 0;
  padding: 6px 8px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 12px;
  background: var(--c);
  color: var(--t);
  outline: none;
}
.apv-cf-val {
  flex: 1;
  min-width: 0;
  padding: 6px 8px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 12px;
  background: var(--c);
  color: var(--t);
  outline: none;
}
.cf-invalid {
  border-color: var(--r, #dc3545) !important;
}
.apv-cf-eye {
  border: 1px solid var(--b);
  background: var(--c);
  border-radius: 999px;
  width: 26px;
  height: 26px;
  padding: 0;
  font-size: 12px;
  cursor: pointer;
  color: var(--t3);
  flex-shrink: 0;
}
.apv-cf-del {
  border: none;
  background: transparent;
  font-size: 16px;
  cursor: pointer;
  color: var(--t3);
  padding: 0 4px;
  flex-shrink: 0;
}
.apv-cf-add {
  margin-top: 8px;
  font-size: 12px;
  padding: 4px 14px;
}
/* 执行历史 */
.apv-exec-row {
  border-bottom: 1px solid var(--b);
  cursor: pointer;
  transition: background 0.15s;
}
.apv-exec-row:hover {
  background: rgba(0, 0, 0, 0.02);
}
.apv-exec-main {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
}
.apv-exec-ic {
  font-size: 14px;
  flex-shrink: 0;
}
.apv-exec-st {
  font-size: 12px;
  font-weight: 600;
  min-width: 70px;
}
.apv-exec-time {
  font-size: 11px;
  color: var(--t3);
  white-space: nowrap;
}
.apv-exec-res {
  flex: 1;
  font-size: 12px;
  color: var(--t2);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.apv-badge {
  font-size: 10px;
  background: rgba(49, 104, 224, 0.12);
  color: var(--a-text);
  padding: 2px 8px;
  border-radius: 8px;
  flex-shrink: 0;
}
.apv-exec-rtry {
  font-size: 10px;
  color: var(--t3);
  flex-shrink: 0;
}
.apv-logbtn {
  font-size: 10px;
  color: var(--t);
  border: 1px solid var(--b);
  border-radius: 10px;
  padding: 2px 10px;
  flex-shrink: 0;
  cursor: pointer;
  white-space: nowrap;
  background: var(--c);
  font-weight: 600;
}
.apv-exec-arrow {
  font-size: 10px;
  color: var(--t3);
  transition: transform 0.3s;
  flex-shrink: 0;
}
.apv-exec-arrow.open {
  transform: rotate(180deg);
}
.apv-exec-detail {
  padding: 4px 12px 14px 36px;
}
.apv-exec-lbl {
  font-size: 11px;
  color: var(--t3);
  margin-bottom: 6px;
}
.apv-exec-pre {
  white-space: pre-wrap;
  font-size: 12px;
  color: var(--t);
  background: var(--bg);
  border-radius: 8px;
  padding: 10px 12px;
  max-height: 300px;
  overflow-y: auto;
  margin-bottom: 12px;
  font-family: inherit;
}
.apv-muted {
  font-size: 11px;
  color: var(--t3);
}
.apv-findings-t {
  margin-bottom: 6px;
}
.apv-finding {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 8px 0;
  border-bottom: 1px solid var(--b);
}
.apv-find-ic {
  font-size: 12px;
  flex-shrink: 0;
}
.apv-find-body {
  flex: 1;
  min-width: 0;
}
.apv-find-t {
  font-size: 12px;
  font-weight: 500;
  color: var(--t);
}
.apv-find-d {
  font-size: 11px;
  color: var(--t2);
  margin-top: 2px;
  white-space: pre-wrap;
}
.apv-find-sev {
  font-size: 10px;
  margin-top: 2px;
}
.apv-find-act {
  flex-shrink: 0;
  align-self: center;
}
/* 弹窗通用 */
.apv-modal-ov {
  position: fixed;
  inset: 0;
  z-index: 1001;
  background: rgba(0, 0, 0, 0.25);
  backdrop-filter: blur(4px);
  display: flex;
  align-items: center;
  justify-content: center;
}
.apv-dialog {
  background: var(--c, #fff);
  border-radius: 12px;
  width: 900px;
  max-width: calc(100vw - 32px);
  height: min(680px, calc(100vh - 64px));
  box-shadow: 0 12px 48px rgba(0, 0, 0, 0.15);
  display: flex;
  flex-direction: column;
  overflow: hidden;
  transition: all 0.3s ease;
}
.apv-dialog.expanded {
  width: calc(100vw - 32px);
  height: calc(100vh - 32px);
}
.apv-dlg-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 20px;
  border-bottom: 1px solid var(--b);
  flex-shrink: 0;
}
.apv-dlg-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  font-weight: 600;
}
.apv-dlg-ic {
  display: inline-flex;
  width: 20px;
  height: 20px;
  align-items: center;
  justify-content: center;
  border-radius: 4px;
  background: rgba(49, 104, 224, 0.15);
  color: var(--a-text);
  font-size: 11px;
}
.apv-dlg-tools {
  display: flex;
  align-items: center;
  gap: 2px;
}
.apv-dlg-tool {
  padding: 4px 8px;
  border: none;
  background: transparent;
  cursor: pointer;
  color: var(--t3);
  border-radius: 4px;
}
.apv-dlg-close {
  cursor: pointer;
  font-size: 18px;
  color: var(--t3);
  padding: 4px 8px;
  border-radius: 999px;
  line-height: 1;
  background: none;
  border: none;
}
.apv-dlg-body {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: row;
  overflow: hidden;
}
.apv-dlg-left {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  border-right: 1px solid var(--b);
  overflow-y: auto;
}
.apv-dlg-left .apv-fld {
  padding: 8px 20px;
}
.apv-dlg-left .apv-fld:first-child {
  padding-top: 16px;
}
.apv-dlg-left .apv-fld:last-child {
  padding-bottom: 16px;
  flex: 1;
  display: flex;
  flex-direction: column;
  min-height: 0;
}
.apv-dlg-right {
  flex: 1.2;
  min-width: 340px;
  overflow-y: auto;
  padding: 16px 20px;
  background: var(--bg, rgba(0, 0, 0, 0.02));
}
.apv-fld {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.apv-fld + .apv-fld {
  margin-top: 8px;
}
.apv-hint {
  font-size: 11px;
  color: var(--t3);
}
.apv-req {
  color: var(--r, #dc3545);
}
.apv-pickerbtn {
  width: 100%;
  padding: 8px 12px;
  border: 1px solid var(--b);
  border-radius: 8px;
  background: var(--c);
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 38px;
  font-size: 13px;
}
.apv-instr-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 4px;
}
.apv-dlg-instr textarea {
  flex: 1;
  min-height: 120px;
}
.apv-dlg-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 20px;
  border-top: 1px solid var(--b);
  flex-shrink: 0;
  background: var(--c, #fff);
}
.apv-dlg-btns {
  display: flex;
  gap: 8px;
}
/* schedule editor */
.apv-sect {
  font-size: 13px;
  font-weight: 600;
  color: var(--t2);
  margin-bottom: 8px;
}
.apv-schedbox {
  border: 1px solid var(--b);
  border-radius: 8px;
  padding: 12px;
  background: var(--c, #fff);
}
.apv-fset {
  border: none;
  padding: 0;
  margin: 0 0 16px 0;
}
.apv-seg {
  display: inline-grid;
  grid-auto-flow: column;
  grid-auto-columns: 1fr;
  gap: 2px;
  padding: 2px;
  background: var(--chip-bg);
  border-radius: 999px;
}
.apv-seg button {
  padding: 4px 14px;
  border: none;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  background: transparent;
  color: var(--t3);
}
.apv-seg button.on {
  background: var(--a);
  color: #fff;
  
}
.apv-mt6 {
  margin-top: 6px;
}
.apv-everyrow {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 6px;
  align-items: center;
}
.apv-inputgrp {
  display: flex;
  align-items: center;
  border: 1px solid var(--b);
  border-radius: 6px;
  overflow: hidden;
  min-width: 0;
  flex: 1;
  background: var(--c);
}
.apv-igrp-lbl {
  padding: 6px 8px;
  font-size: 11px;
  color: var(--t3);
  white-space: nowrap;
}
.apv-num {
  width: 44px;
  text-align: center;
  padding: 6px 4px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 13px;
  background: var(--c);
  color: var(--t);
  outline: none;
}
.apv-num.sm {
  width: 36px;
}
.apv-inputgrp .apv-num {
  border: none;
  border-radius: 0;
  flex: 1;
  width: auto;
}
.apv-igrp-sel {
  border: none;
  border-left: 1px solid var(--b);
  padding: 6px 8px;
  font-size: 11px;
  background: var(--c);
  color: var(--t);
  outline: none;
  cursor: pointer;
  min-width: 0;
}
.apv-igrp-sel.flex {
  flex: 1;
}
.apv-tilde {
  padding: 0 2px;
  font-size: 10px;
  color: var(--t3);
}
.apv-minrow {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 4px;
}
.apv-dayrow {
  display: grid;
  grid-template-columns: 7fr 4fr;
  gap: 6px;
  align-items: center;
}
.apv-input.flex {
  flex: 1;
}
.apv-weekdays {
  display: flex;
  gap: 2px;
  margin-top: 6px;
}
.apv-weekdays button {
  flex: 1;
  min-width: 0;
  height: 26px;
  border: none;
  border-radius: 4px;
  font-size: 11px;
  font-weight: 500;
  cursor: pointer;
  background: var(--bg);
  color: var(--t3);
}
.apv-weekdays button.on {
  background: var(--t);
  color: var(--c);
}
.apv-advlink {
  font-size: 10px;
  margin-top: 2px;
}
.apv-advlink span {
  cursor: pointer;
  color: var(--a);
}
.apv-cronpreview {
  font-size: 12px;
  color: var(--t2);
  margin-top: 6px;
  padding: 8px 10px;
  background: var(--c, #fff);
  border-radius: 6px;
}
.apv-cronstr {
  font-size: 11px;
  color: var(--t);
}
.apv-cron-desc {
  font-size: 12px;
  color: var(--t2);
  margin-top: 2px;
}
.apv-nextrun-l {
  margin-top: 4px;
}
.apv-retryrow {
  display: flex;
  align-items: center;
  gap: 8px;
}
/* 选择器弹窗 */
.apv-pickmodal {
  background: var(--c, #fff);
  border-radius: 12px;
  padding: 20px 24px;
  width: 460px;
  height: 600px;
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.12);
  display: flex;
  flex-direction: column;
}
.apv-pickmodal.short {
  height: 560px;
}
.apv-pickmodal h3 {
  margin: 0 0 4px;
  font-size: 17px;
  font-weight: 600;
  color: var(--t, #1d1d1f);
}
.apv-pick-sub {
  font-size: 12px;
  color: var(--t3);
  margin-bottom: 12px;
}
.apv-pick-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 10px;
  flex-shrink: 0;
  align-items: center;
}
.apv-pick-tags > span {
  cursor: pointer;
  font-size: 11px;
  padding: 3px 10px;
  border-radius: 999px;
  border: 1px solid var(--b, #e8e8ed);
  color: var(--t, #1d1d1f);
  background: var(--bg, #f5f5f7);
  font-weight: 500;
  transition: all 0.15s;
}
.apv-pick-tags > span.on {
  border-color: var(--a, #0071e3);
  color: var(--on-accent);
  background: var(--a, #0071e3);
}
.apv-tag-sep {
  width: 1px;
  height: 14px;
  background: var(--b, #e8e8ed);
  margin: 0 4px;
  padding: 0 !important;
  cursor: default !important;
  border: none !important;
}
.apv-tag-clear {
  color: var(--t3, #86868b) !important;
}
.apv-pick-search {
  width: 100%;
  padding: 8px 12px;
  border: 1px solid var(--b);
  border-radius: 8px;
  font-size: 13px;
  background: var(--c);
  color: var(--t);
  outline: none;
  margin-bottom: 12px;
  flex-shrink: 0;
}
.apv-pick-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  flex: 1;
  overflow-y: auto;
  min-height: 0;
}
.apv-pick-empty {
  padding: 20px 0;
  text-align: center;
  color: var(--t3);
  font-size: 13px;
}
.apv-pick-group {
  margin-top: 12px;
  margin-bottom: 4px;
  font-size: 11px;
  font-weight: 600;
  color: var(--t3);
  text-transform: uppercase;
}
.apv-pick-item {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 12px 16px;
  border: none;
  border-radius: 14px;
  cursor: pointer;
  background: var(--bg, #f5f5f7);
  transition: all 0.2s ease;
}
.apv-pick-item.on {
  background: rgba(0, 113, 227, 0.06);
}
.apv-pick-item input {
  width: 18px;
  height: 18px;
  cursor: pointer;
  accent-color: var(--a-text);
}
.apv-pick-body {
  flex: 1;
  min-width: 0;
}
.apv-pick-name {
  font-weight: 600;
  font-size: 13px;
  color: var(--t, #1d1d1f);
  display: flex;
  align-items: center;
  flex-wrap: wrap;
}
.apv-pick-alias {
  font-size: 10px;
  color: var(--t3);
  font-weight: 400;
  margin-left: 4px;
}
.apv-pick-meta {
  font-size: 10px;
  color: var(--t3);
  margin-top: 3px;
}
.apv-pick-online {
  font-size: 11px;
  font-weight: 500;
  color: var(--g);
  flex-shrink: 0;
}
.apv-engtag,
.apv-scopetag {
  font-size: 9px;
  padding: 2px 7px;
  border-radius: 999px;
  color: var(--on-accent);
  margin-left: 4px;
  font-weight: 500;
}
.apv-pick-foot {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 16px;
  flex-shrink: 0;
}
/* 派发弹窗 */
.apv-dispmodal {
  background: var(--c, #fff);
  border-radius: 12px;
  width: 520px;
  max-width: calc(100vw - 32px);
  max-height: calc(100vh - 64px);
  display: flex;
  flex-direction: column;
  overflow: hidden;
  box-shadow: 0 12px 48px rgba(0, 0, 0, 0.15);
}
.apv-disp-body {
  flex: 1;
  overflow-y: auto;
  padding: 16px 20px;
}
/* kebab 菜单 */
.apv-rowmenu {
  position: fixed;
  z-index: 1001;
  width: 140px;
  background: var(--c, #fff);
  border: 1px solid var(--b);
  border-radius: 8px;
  box-shadow: 0 4px 16px rgba(0, 0, 0, 0.12);
  padding: 4px;
}
.apv-rowmenu > div {
  padding: 8px 10px;
  font-size: 12px;
  cursor: pointer;
  border-radius: 4px;
  color: var(--t);
  white-space: nowrap;
}
.apv-rowmenu > div:hover {
  background: var(--bg);
}
.apv-rowmenu-del {
  color: #dc3545 !important;
}
.apv-rowmenu-del:hover {
  background: rgba(220, 53, 69, 0.08) !important;
}
/* Issue #486：超范围引擎分组 */
.apv-detached-g {
  color: var(--r);
}
.apv-detached {
  background: color-mix(in srgb, var(--r) 8%, transparent);
  opacity: 0.85;
}
.apv-detached-warn {
  color: var(--r);
}
/* Issue #697：疑似重复徽标与派发提示 */
.apv-dup-badge {
  display: inline-block;
  margin-left: 6px;
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--c-warning) 12.5%, transparent);
  color: var(--c-warning);
  vertical-align: middle;
}
.apv-dup-warn {
  display: flex;
  gap: 8px;
  align-items: flex-start;
  margin-bottom: 12px;
  padding: 10px 12px;
  border-radius: 10px;
  background: color-mix(in srgb, var(--c-warning) 8%, transparent);
  border: 1px solid color-mix(in srgb, var(--c-warning) 20%, transparent);
  font-size: 12px;
  color: var(--t2, #5b667b);
  line-height: 1.6;
}
.apv-dup-ic {
  flex-shrink: 0;
}
.apv-dup-note {
  margin-top: 2px;
  color: var(--t3, #86868b);
}

/* 执行日志弹窗（与 EventView 的 ev__tl-* 同一套样式，作用域互不影响） */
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
.ev__tl-body .apv-muted {
  color: #8b96a8;
}
/* ═══ 列表分页（与 LOOP 同款 TinyVUE pager 样式） ═══ */
.tiny-pager {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  padding: 12px 0;
  font-size: 14px;
  color: #1d1d1f;
  row-gap: 8px;
}
.tiny-pager__group {
  display: inline-flex;
  align-items: center;
  min-width: 0;
}
.tiny-pager__pull-left {
  margin-right: auto;
}
.tiny-pager__total {
  display: inline-flex;
  align-items: center;
  font-size: 14px;
  line-height: 32px;
  white-space: nowrap;
  color: #1d1d1f;
}
.tiny-pager__total-num {
  margin-left: 8px;
  font-variant-numeric: tabular-nums;
}
.tiny-pager__sizes {
  display: inline-flex;
  align-items: center;
  margin-right: 16px;
  font-size: 14px;
  line-height: 32px;
  white-space: nowrap;
}
.tiny-pager__size-select {
  height: 32px;
  min-width: 70px;
  padding: 0 26px 0 12px;
  border: 1px solid #e3e3e7;
  border-radius: 6px;
  background-color: #fff;
  background-image: url("data:image/svg+xml;charset=utf-8,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20viewBox='0%200%2016%2016'%20fill='%23595959'%3E%3Cpath%20d='M3.16%205.36a.61.61%200%200%201%20.79-.07l.09.07L8%209.32l3.96-3.96a.61.61%200%200%201%20.79-.07l.09.07c.22.22.24.55.07.79l-.07.09-4.4%204.4a.61.61%200%200%201-.79.07l-.09-.07-4.4-4.4a.628.628%200%200%201%200-.88z'/%3E%3C/svg%3E");
  background-repeat: no-repeat;
  background-position: right 9px center;
  background-size: 12px;
  box-shadow: none;
  font-size: 14px;
  color: #1d1d1f;
  outline: none;
  cursor: pointer;
  appearance: none;
  -webkit-appearance: none;
  font-variant-numeric: tabular-nums;
  transition: border-color 0.15s;
}
.tiny-pager__size-select:hover {
  border-color: #c2c2c2;
}
.tiny-pager__size-select:focus {
  border-color: #1d1d1f;
  box-shadow: none;
}
.tiny-pager__btn-prev,
.tiny-pager__btn-next {
  width: 22px;
  height: 32px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: none;
  border-radius: 0;
  background: none;
  color: #c2c2c2;
  flex: none;
  transition: color 0.15s;
}
.tiny-pager__btn-prev {
  margin-left: 6px;
}
.tiny-pager__btn-next {
  margin-left: 10px;
  margin-right: 10px;
}
.tiny-pager__btn-prev:hover:not(:disabled),
.tiny-pager__btn-next:hover:not(:disabled) {
  background: none;
  color: #1d1d1f;
}
.tiny-pager__btn-prev svg,
.tiny-pager__btn-next svg {
  width: 16px;
  height: 16px;
  display: block;
  fill: currentColor;
}
.tiny-pager__btn-prev:disabled,
.tiny-pager__btn-next:disabled {
  color: #e0e0e0;
  cursor: not-allowed;
  background: none;
}
.tiny-pager__pages {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  margin: 0;
  padding: 0;
  list-style: none;
}
.tiny-pager__pages li {
  min-width: 32px;
  height: 32px;
  padding: 0 9px;
  margin-right: 2px;
  border-radius: 999px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 14px;
  line-height: 1;
  color: #595959;
  font-variant-numeric: tabular-nums;
  cursor: pointer;
  user-select: none;
  transition: background 0.15s, color 0.15s;
}
.tiny-pager__pages li:last-child {
  margin-right: 0;
}
.tiny-pager__pages li:hover {
  background: #f5f5f5;
  color: #1d1d1f;
}
.tiny-pager__pages li.is-ellipsis {
  cursor: default;
  color: #a1a1a6;
}
.tiny-pager__pages li.is-ellipsis:hover {
  background: none;
  color: #a1a1a6;
}
.tiny-pager__pages li.is-active {
  background: #f0f0f0;
  color: #1d1d1f;
  font-weight: 700;
}
.tiny-pager__pages li.is-active:hover {
  background: #f0f0f0;
  color: #1d1d1f;
}
.tiny-pager__goto {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  line-height: 32px;
  white-space: nowrap;
  color: #1d1d1f;
}
.tiny-pager__goto input {
  width: 44px;
  height: 32px;
  padding: 0 6px;
  border: 1px solid #e3e3e7;
  border-radius: 6px;
  background: #fff;
  box-shadow: none;
  font-size: 14px;
  line-height: 30px;
  text-align: center;
  color: #1d1d1f;
  outline: none;
  font-variant-numeric: tabular-nums;
  transition: border-color 0.15s;
}
.tiny-pager__goto input:hover {
  border-color: #c2c2c2;
}
.tiny-pager__goto input:focus {
  border-color: #1d1d1f;
  box-shadow: none;
}
@media (max-width: 760px) {
  .tiny-pager {
    padding: 12px 4px;
    justify-content: center;
  }
  .tiny-pager__pull-left {
    margin-right: 0;
    width: 100%;
    justify-content: center;
  }
  .tiny-pager__sizes {
    width: 100%;
    justify-content: center;
    margin-right: 0;
  }
  .tiny-pager__goto {
    margin-left: 0;
  }
  .tiny-pager__btn-prev {
    margin-left: 0;
  }
  .tiny-pager__btn-next {
    margin-right: 0;
  }
}
</style>

<!-- 复用场景详情页编辑模式的弹窗版式（skm-* / dbv-eng*），非 scoped：
     本文件是唯一使用这些类的视图，随本视图 CSS 一起下发。 -->
<style>
.skm-badge {
  display: inline-block;
  margin-left: 8px;
  padding: 0 8px;
  border-radius: 999px;
  font-size: 10px;
  line-height: 16px;
  color: var(--g);
  border: 1px solid var(--g);
  white-space: nowrap;
}
.skm-risk {
  margin: 2px 8px 6px;
  padding: 8px 10px;
  border-radius: 8px;
  font-size: 11px;
  line-height: 1.5;
  color: var(--t2);
  background: color-mix(in srgb, var(--g) 8%, transparent);
  border: 1px solid color-mix(in srgb, var(--g) 35%, transparent);
}
/* ═══ 技能选择弹窗（2026-11-18 · 保时捷/香奈儿式排版 + 明确的可点框）═══
 * 三层底色，一眼看清「哪里能点」：
 *   ① 弹窗面板 var(--c) 实心面（不再透出页面，避免底色发灰）
 *   ② 列表底槽 var(--bg) + 内描边 hairline，框住可滚动区域
 *   ③ 每一行是 var(--c) 的圆角小卡 + 1px 描边；hover 描边转强调色，选中再加 3px 左缘实心条
 * 排版仍是编辑式：微字距小标 + 负字距大标题 + tabular 规格行 + 单一实心 CTA。
 * 滚动条与全局同一几何（6px / 圆角 3px），只是把颜色换成主题感知的 t3 透明度，
 * 避免全局 rgba(0,0,0,.15) 在暗色玻璃上几乎看不见。 */
.dbv-skillmodal {
  width: min(620px, calc(100vw - 32px));
  max-height: min(88vh, 780px);
  display: flex;
  flex-direction: column;
  background: var(--c);
  border: 1px solid var(--hairline);
  border-radius: 18px;
  box-shadow:
    0 32px 80px rgba(0, 0, 0, 0.32),
    0 2px 10px rgba(0, 0, 0, 0.14);
  overflow: hidden;
}
.skm-head {
  padding: 30px 32px 0;
  flex-shrink: 0;
}
.skm-kicker {
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.34em;
  color: var(--t3);
  text-transform: uppercase;
}
.skm-title {
  margin: 13px 0 0;
  font-size: 26px;
  font-weight: 600;
  letter-spacing: -0.9px;
  line-height: 1.1;
  color: var(--t);
}
.skm-sub {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin-top: 10px;
  font-size: 12px;
  color: var(--t3);
}
.skm-agent {
  font-weight: 500;
  color: var(--t2, var(--t));
  letter-spacing: 0.02em;
}
.skm-dash {
  opacity: 0.45;
}
.skm-count {
  font-size: 15px;
  font-weight: 600;
  color: var(--t);
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.02em;
}
.skm-unit {
  font-size: 10px;
  letter-spacing: 0.2em;
  color: var(--t3);
}
.skm-search {
  position: relative;
  margin: 18px 32px 0;
  flex-shrink: 0;
}
.skm-search::after {
  content: '';
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  height: 1px;
  background: var(--hairline);
  transition: background 0.2s ease;
}
.skm-search:focus-within::after {
  background: var(--a);
}
.skm-input {
  width: 100%;
  box-sizing: border-box;
  border: 1px solid var(--hairline);
  border-radius: 10px;
  background: var(--bg);
  color: var(--t);
  font-family: inherit;
  font-size: 13px;
  letter-spacing: 0.01em;
  padding: 10px 28px 10px 12px;
  outline: none;
}
.skm-input::placeholder {
  color: var(--t3);
  letter-spacing: 0.06em;
}
.skm-search:focus-within .skm-input {
  border-color: var(--a);
  background: var(--c);
}
.skm-qclear {
  position: absolute;
  right: 10px;
  top: 50%;
  transform: translateY(-50%);
  font-size: 11px;
  line-height: 1;
  color: var(--t3);
  cursor: pointer;
  padding: 3px;
}
.skm-qclear:hover {
  color: var(--t);
}
/* 底槽：把可滚动区域框出来 */
.skm-well {
  flex: 1;
  min-height: 0;
  display: flex;
  margin: 14px 32px 0;
  border: 1px solid var(--hairline);
  border-radius: 14px;
  background: var(--bg);
  overflow: hidden;
}
.skm-list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 8px 8px 14px;
  scrollbar-width: thin;
  scrollbar-color: color-mix(in srgb, var(--t3) 45%, transparent) transparent;
}
.skm-list::-webkit-scrollbar {
  width: 6px;
}
.skm-list::-webkit-scrollbar-track {
  background: transparent;
}
.skm-list::-webkit-scrollbar-thumb {
  background: color-mix(in srgb, var(--t3) 45%, transparent);
  border-radius: 3px;
}
.skm-list::-webkit-scrollbar-thumb:hover {
  background: color-mix(in srgb, var(--t3) 68%, transparent);
}
/* 每一行 = 明确可点的小卡 */
.skm-row {
  width: 100%;
  display: flex;
  align-items: flex-start;
  gap: 14px;
  padding: 12px 14px;
  margin: 0 0 8px;
  border: 1px solid var(--hairline);
  border-radius: 12px;
  background: var(--c);
  text-align: left;
  cursor: pointer;
  font-family: inherit;
  transition:
    border-color 0.16s ease,
    background 0.16s ease,
    box-shadow 0.16s ease;
}
.skm-row:last-child {
  margin-bottom: 0;
}
.skm-row:hover {
  border-color: color-mix(in srgb, var(--a) 40%, var(--hairline));
  background: var(--hover-card, var(--c));
}
.skm-row:focus-visible {
  outline: 2px solid var(--a);
  outline-offset: 2px;
}
.skm-row.on {
  border-color: color-mix(in srgb, var(--a) 62%, transparent);
  background: color-mix(in srgb, var(--a) 7%, var(--c));
  box-shadow: inset 3px 0 0 var(--a);
}
.skm-row--none {
  background: transparent;
  border-style: dashed;
}
.skm-row--none:hover {
  background: var(--hover-card, var(--c));
}
.skm-num {
  flex-shrink: 0;
  width: 22px;
  font-size: 10px;
  letter-spacing: 0.08em;
  color: var(--t3);
  font-variant-numeric: tabular-nums;
}
.skm-body {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.skm-line1 {
  display: flex;
  align-items: baseline;
  gap: 8px;
  min-width: 0;
}
.skm-name {
  font-size: 13.5px;
  font-weight: 500;
  letter-spacing: -0.1px;
  color: var(--t);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  transition: color 0.16s ease;
}
.skm-row.on .skm-name {
  font-weight: 600;
  color: var(--a-text);
}
.skm-alias {
  flex-shrink: 0;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 9.5px;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  color: var(--t3);
}
.skm-desc {
  font-size: 11.5px;
  color: var(--t3);
  line-height: 1.45;
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
  overflow-wrap: anywhere;
}
.skm-tick {
  flex-shrink: 0;
  width: 16px;
  text-align: right;
  font-size: 12px;
  font-weight: 700;
  color: var(--a-text);
}
.skm-row.on .skm-tick::after {
  content: '✓';
}
.skm-group {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 14px 8px 8px;
}
.skm-group:first-child {
  padding-top: 6px;
}
.skm-glabel {
  flex-shrink: 0;
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.28em;
  color: var(--t3);
}
.skm-gline {
  flex: 1;
  height: 1px;
  background: var(--hairline);
}
.skm-gcount {
  flex-shrink: 0;
  font-size: 10px;
  letter-spacing: 0.12em;
  color: var(--t3);
  font-variant-numeric: tabular-nums;
}
.skm-empty {
  padding: 44px 0;
  text-align: center;
  font-size: 11.5px;
  letter-spacing: 0.16em;
  color: var(--t3);
}
.skm-foot {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  padding: 16px 32px 20px;
}
.skm-ghost {
  border: 1px solid var(--b);
  background: var(--c);
  color: var(--t);
  font-family: inherit;
  font-size: 12.5px;
  font-weight: 600;
  letter-spacing: 0.06em;
  padding: 9px 16px;
  border-radius: 10px;
  cursor: pointer;
  transition:
    color 0.16s ease,
    background 0.16s ease,
    border-color 0.16s ease;
}
.skm-ghost:hover {
  color: var(--t);
  border-color: color-mix(in srgb, var(--t) 16%, var(--b));
  background: color-mix(in srgb, var(--t) 6%, var(--c));
}
.skm-cta {
  border: none;
  background: var(--t);
  color: var(--c);
  font-family: inherit;
  font-size: 12.5px;
  font-weight: 600;
  letter-spacing: 0.1em;
  padding: 10px 28px;
  border-radius: 10px;
  cursor: pointer;
  box-shadow: none;
  transition:
    transform 0.16s ease,
    box-shadow 0.16s ease,
    background 0.16s ease;
}
.skm-cta:hover {
  background: color-mix(in srgb, var(--t) 82%, var(--c));
  transform: translateY(-1px);
  box-shadow: none;
}
.skm-cta:active {
  transform: translateY(0) scale(0.99);
}
.skm-head {
    padding: 24px 20px 0;
  }
.skm-search {
    margin: 14px 20px 0;
  }
.skm-well {
    margin: 12px 20px 0;
  }
.skm-foot {
    padding: 14px 20px 18px;
  }
.skm-title {
    font-size: 22px;
  }
.skm-row,
  .skm-name,
  .skm-cta,
  .skm-ghost,
  .skm-search::after {
    transition: none !important;
  }
/* ── Issue #1208 selector 两模式弹窗 ── */
.dbv-engmodes {
  display: flex;
  gap: 18px;
  align-items: center;
  flex-shrink: 0;
  margin-bottom: 10px;
  padding: 10px 12px;
  background: var(--bg, #f5f5f7);
  border-radius: 12px;
}
.dbv-engmodes label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  font-size: 12px;
  font-weight: 400;
  color: var(--t1, var(--t, #1d1d1f));
}
.dbv-engmodes label.on {
  font-weight: 600;
  color: var(--a, #0071e3);
}
.dbv-engmodes input {
  accent-color: var(--a, #0071e3);
}
.dbv-selpanel {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
}
.dbv-selhint {
  font-size: 11.5px;
  color: var(--t3, #86868b);
  line-height: 1.6;
  margin-bottom: 8px;
  flex-shrink: 0;
}
.dbv-engmodal {
  background: var(--glass-hero-strong);
  backdrop-filter: blur(20px);
  border-radius: 18px;
  padding: 28px;
  /* Issue #1208 用户口径 2026-11-09：两模式同尺寸（640×min(90vh,760)），切换只换内容不跳尺寸 */
  width: min(640px, calc(100vw - 32px));
  height: min(90vh, 760px);
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.12);
  display: flex;
  flex-direction: column;
}
.dbv-engmodal h3 {
  margin: 0 0 4px;
  font-size: 17px;
  font-weight: 600;
  color: var(--t);
  letter-spacing: -0.3px;
}
.dbv-eng-sub {
  font-size: 12px;
  color: var(--t3);
  margin-bottom: 12px;
}
.dbv-engfilters {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 10px;
  flex-shrink: 0;
  align-items: center;
}
.dbv-engfilters > span {
  cursor: pointer;
  font-size: 11px;
  padding: 3px 10px;
  border-radius: 999px;
  border: 1px solid var(--hairline);
  color: var(--t);
  background: var(--bg);
  font-weight: 500;
}
.dbv-engfilters > span.on {
  border-color: var(--a-text);
  color: var(--on-accent);
  background: var(--a);
}
.dbv-engsep {
  width: 1px;
  height: 14px;
  background: var(--hairline);
  margin: 0 4px;
  padding: 0 !important;
  border: none !important;
  cursor: default !important;
}
/* 右侧弹簧：`.dbv-engfilters > span` 的胶囊样式会给空 span 画出长条，必须整类摘掉 */
.dbv-engspacer {
  flex: 1;
  border: none !important;
  background: none !important;
  padding: 0 !important;
  cursor: default !important;
}
/* 分组标题（类型 / 归属）：不能被 `.dbv-engfilters > span` 的胶囊样式收编 */
/* 选择器必须带 .dbv-engfilters 前缀提高优先级：`.dbv-engfilters > span` 也是 (0,1,1)，
   只写 .dbv-enggrp 会被它的胶囊字色/字重盖掉（只有 !important 的几何生效） */
.dbv-engfilters > .dbv-enggrp {
  font-size: 11px;
  color: var(--t2);
  font-weight: 600;
  white-space: nowrap;
  border: none !important;
  background: none !important;
  padding: 0 !important;
  margin-right: 2px;
  cursor: default !important;
}
/* 场景多选下拉（实例面板） */
.dbv-engfilters .dbv-ddwrap {
  position: relative;
  display: inline-block;
}
.dbv-engfilters .dbv-engdd {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  cursor: pointer;
  font-size: 11px;
  padding: 3px 10px;
  border-radius: 999px;
  border: 1px solid var(--hairline);
  color: var(--t);
  background: var(--bg);
  font-weight: 500;
}
.dbv-engfilters .dbv-engdd.on {
  border-color: var(--a-text);
  color: var(--on-accent);
  background: var(--a);
}
.dbv-engclear {
  color: var(--t3) !important;
}
.dbv-engsearch {
  width: 100%;
  padding: 8px 12px;
  border: none;
  border-radius: 12px;
  font-size: 13px;
  background: var(--bg);
  color: var(--t);
  outline: none;
  margin-bottom: 12px;
  flex-shrink: 0;
  font-family: inherit;
}
.dbv-englist {
  display: flex;
  flex-direction: column;
  gap: 4px;
  flex: 1;
  overflow-y: auto;
  min-height: 0;
}
.dbv-enggroup {
  margin-top: 12px;
  margin-bottom: 4px;
  font-size: 11px;
  font-weight: 600;
  color: var(--t3);
  text-transform: uppercase;
}
.dbv-engpersonalhint {
  font-size: 10px;
  color: var(--t3);
  font-weight: 400;
  margin-left: 6px;
  text-transform: none;
}
.dbv-engitem {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 12px 16px;
  border: none;
  border-radius: 14px;
  cursor: pointer;
  background: var(--bg);
  transition: all 0.2s ease;
}
.dbv-engitem.on {
  background: color-mix(in srgb, var(--a) 10%, transparent);
}
.dbv-engitem input {
  width: 18px;
  height: 18px;
  cursor: pointer;
  accent-color: var(--a-text);
}
.dbv-engbody {
  flex: 1;
  min-width: 0;
}
.dbv-engname {
  font-weight: 600;
  font-size: 13px;
  color: var(--t);
  display: flex;
  align-items: center;
  flex-wrap: wrap;
}
.dbv-engalias {
  font-size: 10px;
  color: var(--t3);
  font-weight: 400;
  margin-left: 4px;
}
.dbv-engmeta {
  font-size: 10px;
  color: var(--t3);
  margin-top: 3px;
}
.dbv-engtag {
  font-size: 9px;
  padding: 2px 7px;
  border-radius: 999px;
  color: var(--on-accent);
  margin-left: 4px;
  font-weight: 500;
}
.dbv-engstatus {
  font-size: 11px;
  font-weight: 500;
  flex-shrink: 0;
}
.dbv-engfoot {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 16px;
  flex-shrink: 0;
}
/* ═══ 引擎选择弹窗：视觉与技能弹窗同步（2026-11-18）═══
 * 只改配色/描边/字体，不动结构、尺寸、两模式、筛选、分组折叠与底部按钮。
 * 层级同技能弹窗：实心面板 → var(--bg) 底槽 → 每行 var(--c) 小卡。
 * §23 全局「弹窗统一」用 !important 把 .dbv-engmodal 压成玻璃，这里用「遮罩>面板」双类 + !important 夺回控制权。 */
.rtv-modal-ov .dbv-engmodal {
  background: var(--c) !important;
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
  border: 1px solid var(--hairline) !important;
  border-radius: 18px !important;
  box-shadow:
    0 32px 80px rgba(0, 0, 0, 0.32),
    0 2px 10px rgba(0, 0, 0, 0.14) !important;
}
.rtv-modal-ov .dbv-engmodal h3 {
  font-size: 26px;
  font-weight: 600;
  letter-spacing: -0.9px;
  margin: 0 0 2px;
}
.dbv-eng-sub {
  margin-bottom: 14px;
  letter-spacing: 0.01em;
}
/* 两模式切换：细线分段控件（radio 仍可见，交互不变） */
.dbv-engmodes {
  background: var(--bg);
  border: 1px solid var(--hairline);
  border-radius: 10px;
  padding: 3px 4px;
  gap: 2px;
}
.dbv-engmodes label {
  padding: 6px 12px;
  border-radius: 8px;
  transition: background 0.16s ease;
}
.dbv-engmodes label.on {
  background: var(--c);
  color: var(--a-text);
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.08);
}
/* 列表底槽：把可滚区框出来 */
.dbv-englist,
.dbv-selpanel {
  background: var(--bg);
  border: 1px solid var(--hairline);
  border-radius: 14px;
}
.dbv-englist {
  gap: 8px;
  padding: 8px;
}
.dbv-selpanel {
  padding: 10px 8px 8px;
}
/* 每行 = 明确可点的小卡 */
.dbv-engitem {
  background: var(--c);
  border: 1px solid var(--hairline);
  border-radius: 12px;
  transition:
    border-color 0.16s ease,
    background 0.16s ease,
    box-shadow 0.16s ease;
}
.dbv-engitem:hover {
  border-color: color-mix(in srgb, var(--a) 40%, var(--hairline));
  background: var(--hover-card, var(--c));
}
.dbv-engitem.on {
  border-color: color-mix(in srgb, var(--a) 62%, transparent);
  background: color-mix(in srgb, var(--a) 7%, var(--c));
  box-shadow: inset 3px 0 0 var(--a);
}
/* 分组小标：同一套字距 */
.dbv-enggroup,
.dbv-selgroup-t,
.dbv-selprevtitle {
  font-size: 10px;
  letter-spacing: 0.28em;
  color: var(--t3);
}
.dbv-enggroup {
  margin: 12px 8px 6px;
}
/* 搜索框：灰底细描边，聚焦转强调色 */
.dbv-engsearch {
  border: 1px solid var(--hairline);
  border-radius: 10px;
  padding: 10px 12px;
  transition:
    border-color 0.16s ease,
    background 0.16s ease;
}
.dbv-engsearch:focus {
  border-color: var(--a);
  background: var(--c);
}
.dbv-selhint,
.dbv-selsummary {
  letter-spacing: 0.02em;
}
/* 底部：一条细线收口，按钮本身不动 */
.dbv-engfoot {
  border-top: 1px solid var(--hairline);
  margin-top: 12px;
  padding-top: 16px;
}
</style>
