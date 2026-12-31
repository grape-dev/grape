<template>
  <div class="tsk-page isk">
    <!-- Issue #3734：会话失效软横幅（保留页面，给明确重新登录入口） -->
    <div v-if="sessionExpired" class="isk-session-banner">
      <span>⚠ {{ t('board.session_expired') }}</span>
      <button class="tsk-btn tsk-btn-primary" @click="relogin">
        {{ t('board.relogin') }}
      </button>
    </div>
    <!-- ═══ 加载/错误态 ═══ -->
    <div v-if="loadError" class="error">{{ loadError }}</div>
    <TinyLoadingTip v-else-if="!loaded" :text="t('loading')" />

    <!-- ═══ 主视图（列表/看板） ═══ -->
    <template v-else-if="!detailView">
      <!-- ═══ 顶部：标题 + 部署URL + 视图Tab + 工具栏 ═══ -->
      <div class="tsk-top">
        <h1>{{ t('page_title') }}</h1>
        <!-- 部署地址：仓库级属性，挂在标题旁；悬停/右键可改名，编辑态才展开输入 -->
        <div class="isk-deploy">
          <template v-if="deployEditing">
            <span class="isk-deploy-label">{{ t('board.deploy_url') }}</span>
            <input
              v-model="deployDraft"
              class="isk-deploy-input"
              :placeholder="td('deploy_placeholder')"
              @keydown.enter.exact.prevent="saveDeployUrl"
            />
            <button class="tsk-btn tsk-btn-primary isk-deploy-btn" @click="saveDeployUrl">
              {{ tc('save') }}
            </button>
            <button class="tsk-btn tsk-btn-ghost isk-deploy-btn" @click="deployEditing = false">
              {{ tc('cancel') }}
            </button>
          </template>
          <a
            v-else-if="deployUrl"
            :href="deployUrl"
            target="_blank"
            rel="noopener"
            class="isk-deploy-link"
            :title="deployUrl"
            @contextmenu.prevent="startDeployEdit"
            @mousedown="deployLongPressStart"
            @mouseup="deployLongPressEnd"
            @mouseleave="deployLongPressEnd"
            @touchend="deployLongPressEnd"
            >🌐</a
          >
          <span
            v-else
            class="isk-deploy-empty"
            :title="td('deploy_hint')"
            @click="startDeployEdit"
            @contextmenu.prevent="startDeployEdit"
            >🌐</span
          >
        </div>
        <button type="button" class="isk-create" @click="openCreateModal">
          {{ t('create.btn_new') }}
        </button>
        <div class="tsk-controls">
          <div class="isk-viewtabs isk-scope-tabs">
            <button :class="{ on: viewMode === 'mine' }" @click="switchViewMode('mine')">
              {{ t('view_mine') }}
            </button>
            <button :class="{ on: viewMode === 'repo_all' }" @click="switchViewMode('repo_all')">
              {{ t('view_repo_all') }}
            </button>
          </div>
          <!-- 筛选 popover：状态多选 + 创建人多选 + 时间排序 -->
          <div class="isk-pop-wrap">
            <button type="button" class="isk-filter-btn" :aria-expanded="filterPopover" @click="filterPopover = !filterPopover">
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 5h18l-7 8v6l-4 2v-8z"/></svg> {{ t('filter') }}
              <span v-if="filterActive" class="isk-dot"></span>
            </button>
            <div v-if="filterPopover" class="isk-popover">
              <div class="isk-pop-head">
                <span>{{ t('filter') }}</span>
                <button @click="filterPopover = false">✕</button>
              </div>
              <div class="isk-pop-sec" @click="statusExpanded = !statusExpanded">
                {{ t('filter_status') }}<span>{{ statusExpanded ? '▾' : '▸' }}</span>
              </div>
              <div v-if="statusExpanded" class="isk-pop-body">
                <label class="isk-chk" @click="clearStatusFilter">
                  <span class="isk-box"></span>
                  {{ t('tab.all') }} <span class="isk-cnt">{{ tasks.length }}</span>
                </label>
                <label
                  v-for="o in statusOpts"
                  :key="o.k"
                  class="isk-chk"
                  :class="{ on: filterStatuses.includes(o.k) }"
                  @click="toggleFilterStatus(o.k)"
                >
                  <span class="isk-box" :class="{ on: filterStatuses.includes(o.k) }">
                    <i v-if="filterStatuses.includes(o.k)">✓</i>
                  </span>
                  {{ o.lbl }} <span class="isk-cnt">{{ countStatus(o.k) }}</span>
                </label>
              </div>
              <div class="isk-pop-sec" @click="creatorExpanded = !creatorExpanded">
                {{ t('filter_creator') }}<span>{{ creatorExpanded ? '▾' : '▸' }}</span>
              </div>
              <div v-if="creatorExpanded" class="isk-pop-body">
                <label class="isk-chk" @click="clearAssigneeFilter">
                  <span class="isk-box"></span>
                  {{ t('tab.all') }} <span class="isk-cnt">{{ tasks.length }}</span>
                </label>
                <label
                  v-for="a in assignees"
                  :key="a"
                  class="isk-chk"
                  :class="{ on: filterAssignees.includes(a) }"
                  @click="toggleFilterAssignee(a)"
                >
                  <span class="isk-box" :class="{ on: filterAssignees.includes(a) }">
                    <i v-if="filterAssignees.includes(a)">✓</i>
                  </span>
                  {{ a }} <span class="isk-cnt">{{ countAssignee(a) }}</span>
                </label>
              </div>
              <div v-if="repoOf() && viewMode === 'repo_all'" class="isk-pop-sec" @click="sceneExpanded = !sceneExpanded">
                {{ t('filter_scene') }}<span>{{ sceneExpanded ? '▾' : '▸' }}</span>
              </div>
              <div v-if="repoOf() && viewMode === 'repo_all' && sceneExpanded" class="isk-pop-body isk-pop-scroll">
                <input
                  v-if="sceneOptions.length > SCENE_SEARCH_MIN"
                  v-model="sceneQuery"
                  class="isk-scene-search"
                  :placeholder="t('filter_scene_search')"
                />
                <label class="isk-chk" @click="clearSceneFilter">
                  <span class="isk-box"></span>
                  {{ t('tab.all') }}
                </label>
                <label
                  v-for="s in sceneOptionRows"
                  :key="s.id"
                  class="isk-chk"
                  :class="{ on: filterScene === s.id }"
                  @click="toggleFilterScene(s.id)"
                >
                  <span class="isk-box" :class="{ on: filterScene === s.id }">
                    <i v-if="filterScene === s.id">✓</i>
                  </span>
                  {{ s.name }} <span class="isk-cnt">{{ countScene(s.id) }}</span>
                </label>
              </div>
              <button class="isk-sort-btn" @click="toggleSort">
                {{ t('sort.time') }} {{ sortOrder === 'desc' ? '↓' : '↑' }}
              </button>
            </div>
          </div>
          <span v-if="filterActive" class="isk-filter-chip">
            <span class="isk-filter-chip-txt" :title="filterSummary">{{ filterSummary }}</span>
            <button
              class="isk-filter-chip-x"
              :title="t('filter_clear')"
              @click="clearAllFilters"
            >
              ✕
            </button>
          </span>
          <div style="flex: 1"></div>
          <div class="isk-searchwrap">
            <div class="isk-searchbox">
              <svg class="isk-search-ic" viewBox="0 0 24 24" aria-hidden="true"><circle cx="10.8" cy="10.8" r="6.5"/><path d="m16 16 4 4"/></svg>
              <input
                v-model="queryDraft"
                :placeholder="t('search_placeholder')"
                @keydown.enter.exact.prevent="applySearch"
                @change="applySearch"
              />
            </div>
          </div>
          <div class="isk-viewtabs isk-layout-tabs">
            <button v-for="mode in ['board', 'list']" :key="mode" type="button" :class="{ on: taskView === mode }" :aria-pressed="taskView === mode" @click="switchTaskView(mode)">
              <svg viewBox="0 0 24 24" aria-hidden="true">
                <path v-if="mode === 'board'" d="M3 3h7v7H3zm11 0h7v7h-7zM3 14h7v7H3zm11 0h7v7h-7z"/>
                <path v-else d="M3 4h18v16H3zm0 5h18M3 14h18M9 4v16"/>
              </svg>
              {{ mode === 'board' ? t('view_board') : t('workbench_columns.table') }}
            </button>
          </div>
        </div>
      </div>

      <!-- ═══ 列表模式 ═══ -->
      <div v-if="taskView === 'list'" class="tsk-layout isk-layout">
        <div ref="listScrollEl" class="tsk-list isk-list">
          <div v-if="pageRows.length" class="wb-table-scroll">
            <table class="wb-data-table">
              <thead><tr>
                <th scope="col">{{ t('workbench_columns.task') }}</th>
                <th scope="col">{{ t('filter_status') }}</th>
                <th scope="col">{{ t('workbench_columns.owner') }}</th>
                <th scope="col">{{ t('workbench_columns.repo') }}</th>
                <th scope="col">{{ t('detail.created_at') }}</th>
              </tr></thead>
              <tbody>
                <tr v-for="tk in pageRows" :key="tk.id" @click="openDetailFromBoard(tk, $event)" @auxclick.middle="openDetailFromBoard(tk, $event)">
                  <td>
                    <div class="isk-cell-task">
                      <span class="isk-task-code">{{ tk.is_pr_event ? 'PR #' : '#' }}{{ tk.issue_number }}</span>
                      <button type="button" class="wb-table-title">{{ tk.title }}</button>
                    </div>
                  </td>
                  <td><span :class="['tsk-tag', statusInfo(tk).cls, 'isk-status-' + statusInfo(tk).key]"><StatusIcon :k="statusInfo(tk).key" /><span>{{ statusInfo(tk).text }}</span></span></td>
                  <td>
                    <div class="isk-owner-cell">
                      <span v-if="cardOwner(tk)" class="isk-owner-avatar" aria-hidden="true">{{ cardOwner(tk).charAt(0).toUpperCase() }}</span>
                      <span :class="cardOwner(tk) ? 'isk-card-owner' : 'isk-owner-empty'">{{ cardOwner(tk) || '—' }}</span>
                    </div>
                  </td>
                  <td>{{ bareRepo(tk.repo_key) }}</td>
                  <td>{{ fmtLocal(tk.created_at).substring(0, 16) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <EmptyState
            v-else
            class="isk-list-emp"
            :kind="searchEmpty ? 'search' : 'empty'"
            :title="searchEmpty ? t('empty.search_title') : t('empty.no_tasks_title')"
            :desc="searchEmpty ? t('empty.search_desc') : t('empty.no_tasks_desc')"
          >
            <button v-if="searchEmpty" type="button" class="tsk-btn tsk-btn-ghost" @click="clearEmptyState">
              {{ t('filter_clear') }}
            </button>
            <button v-else type="button" class="tsk-btn tsk-btn-primary" @click="openCreateModal">
              {{ t('create.btn_new') }}
            </button>
          </EmptyState>
          <div v-if="pagerVisible" class="tiny-pager tiny-pager__number" role="navigation" :aria-label="t('pager.nav')">
            <div class="tiny-pager__group tiny-pager__pull-left">
              <div class="tiny-pager__total">
                <span>{{ t('pager.total') }}</span>
                <span class="tiny-pager__total-num">{{ pagerTotal }}</span>
              </div>
            </div>
            <div class="tiny-pager__group tiny-pager__sizes">
              <select
                class="tiny-pager__size-select"
                :value="pageSize"
                :aria-label="t('pager.size')"
                :title="t('pager.size')"
                @change="onPageSizeChange"
              >
                <option v-for="s in PAGE_SIZES" :key="s" :value="s">{{ s }}</option>
              </select>
            </div>
            <button
              type="button"
              class="tiny-pager__btn-prev"
              :title="t('pager.prev')"
              :aria-label="t('pager.prev')"
              :disabled="page <= 1"
              @click="prevPage"
            >
              <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
                <path
                  d="M5.42 7.42c-.31.32-.31.83 0 1.14l4.1 4.1c.23.23.62.23.85 0a.61.61 0 0 0 0-.85L6.56 8l3.81-3.83c.21-.2.23-.53.06-.76-.23-.24-.67-.3-.91-.08l-4.1 4.09Z"
                ></path>
              </svg>
            </button>
            <div class="tiny-pager__group">
              <ul class="tiny-pager__pages">
                <template v-for="(pn, i) in pageNums" :key="i">
                  <li v-if="pn === '…'" class="is-ellipsis">…</li>
                  <li
                    v-else
                    role="button"
                    tabindex="0"
                    :class="{ 'is-active': pn === page }"
                    :aria-label="t('pager.page_label', { page: pn })"
                    :aria-current="pn === page ? 'page' : undefined"
                    @click="goToPage(pn)"
                    @keydown.enter.prevent="goToPage(pn)"
                  >
                    {{ pn }}
                  </li>
                </template>
              </ul>
            </div>
            <button
              type="button"
              class="tiny-pager__btn-next"
              :title="t('pager.next')"
              :aria-label="t('pager.next')"
              :disabled="page >= totalPages"
              @click="nextPage"
            >
              <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
                <path
                  d="M10.56 7.43c.32.31.32.82 0 1.13l-4.1 4.1c-.23.24-.61.24-.85 0a.61.61 0 0 1 0-.85L9.43 8 5.61 4.18a.607.607 0 0 1-.06-.78l.06-.07c.24-.24.62-.24.85 0l4.1 4.1Z"
                ></path>
              </svg>
            </button>
            <div class="tiny-pager__group">
              <div class="tiny-pager__goto">
                <span class="tiny-pager__goto-text">{{ t('pager.goto') }}</span>
                <input
                  v-model="gotoDraft"
                  type="text"
                  inputmode="numeric"
                  :aria-label="t('pager.goto_page')"
                  @change="applyGoto"
                  @keydown.enter.prevent="applyGoto"
                />
                <span class="tiny-pager__goto-text tiny-pager__goto-text-sufix">{{ t('pager.unit') }}</span>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- ═══ 看板模式：六状态列 ═══ -->
      <div v-else class="isk-boardwrap" tabindex="0" :aria-label="t('view_board')">
        <!-- Issue #2649：整刷失败保留旧帧，给可重试软横幅（不清空看板） -->
        <div v-if="boardRefreshFailed" class="isk-board-banner">
          <span>⚠ {{ t('board.refresh_failed_keep') }}</span>
          <button class="tsk-btn tsk-btn-ghost" @click="retryBoardRefresh">
            ↻ {{ t('board.retry') }}
          </button>
        </div>
        <div
          v-for="col in boardCols"
          :key="col.k"
          class="isk-board-col"
          :class="{ dim: col.k === 'cancelled' }"
        >
          <div class="isk-board-head">
            <StatusIcon :k="col.k" />
            <span class="isk-board-name">{{ col.lbl }}</span>
            <span class="isk-board-cnt">{{ boardColCount(col.k) }}</span>
            <div class="isk-column-actions">
              <button type="button" :aria-label="t('create.btn_new')" :title="t('create.btn_new')" @click="openCreateModal">
                <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 3v10M3 8h10"/></svg>
              </button>
              <details class="isk-column-menu" @keydown.esc.stop="closeColumnMenu">
                <summary :aria-label="t('board.column_actions', { status: col.lbl })">
                  <svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="3" cy="8" r="1.2"/><circle cx="8" cy="8" r="1.2"/><circle cx="13" cy="8" r="1.2"/></svg>
                </summary>
                <div class="isk-column-menu-options">
                  <button type="button" :aria-pressed="filterStatuses.includes(col.k)" @click="toggleFilterStatus(col.k); closeColumnMenu($event)">
                    {{ filterStatuses.includes(col.k) ? t('board.remove_status_filter') : t('board.apply_status_filter') }}
                  </button>
                </div>
              </details>
            </div>
          </div>
          <div class="isk-board-body" @scroll.passive="onBoardScroll(col.k, $event)">
            <div v-if="!boardGrouped[col.k].length" class="isk-board-empty">
              {{ t('empty.no_tasks_title') }}
            </div>
            <div
              v-for="tk in boardGrouped[col.k]"
              :key="tk.id"
              :class="[
                'isk-bcard',
                isRunning(tk) ? 'tsk-card-radar' : '',
              ]"
              @click="openDetailFromBoard(tk, $event)"
              @auxclick.middle="openDetailFromBoard(tk, $event)"
            >
              <div v-if="isRunning(tk)" class="tsk-radar-sweep" :style="radarBg(tk)"></div>
              <div class="isk-bcard-in">
                <div class="isk-bcard-top">
                  <span v-if="tk.issue_number" class="isk-card-number">#{{ tk.issue_number }}</span>
                  <span class="isk-bcard-right">
                    <span v-if="tk.is_pr_event" class="isk-pr-pill">PR</span>
                    <span v-else-if="hasStage(tk)" class="isk-stage" :style="stageStyle(tk)">{{ stageLabel(tk) }}</span>
                    <button
                      v-if="takeoverOf(tk)"
                      type="button"
                      class="isk-tko-pill"
                      :title="takeoverTitle(tk)"
                      @click.stop="abortTakeover(tk)"
                      >{{ t('takeover.active') }}</button
                    >
                  </span>
                </div>
                <button type="button" class="isk-bcard-title" :title="tk.title" @click.stop="openDetailFromBoard(tk, $event)">{{ tk.title || '—' }}</button>
                <div class="isk-bcard-meta">
                  <span v-if="cardOwner(tk)" class="isk-owner-avatar" aria-hidden="true">{{ cardOwner(tk).charAt(0).toUpperCase() }}</span>
                  <span class="isk-card-owner" :title="cardOwner(tk) || bareRepo(tk.repo_key)">{{ cardOwner(tk) || bareRepo(tk.repo_key) }}</span>
                  <time :title="fmtLocal(tk.created_at)">{{ boardCardTime(tk.created_at) }}</time>
                </div>
              </div>
            </div>
            <!-- 列底：分屏提示（仅「仓库全部」看板；列内触底加载该列下一页） -->
            <div v-if="boardPagedView && (boardCursorOf(col.k).loading || boardCursorOf(col.k).hasMore)" class="isk-board-foot">
              <span v-if="boardCursorOf(col.k).loading">{{ tc('loading') }}</span>
              <span
                v-else-if="boardCursorOf(col.k).hasMore"
                class="isk-loadmore-btn"
                :title="t('load_more')"
                @click="boardFetch(BOARD_CURSOR_OF_COL[col.k])"
                >↓ {{ t('load_more') }}</span
              >
            </div>
          </div>
        </div>
      </div>
    </template>

    <!-- ═══ 全屏任务详情（看板/深链进入） ═══ -->
    <div v-if="detailView" class="isk-detailpage">
      <!-- PR 详情 -->
      <template v-if="detailView.is_pr_event">
        <AGBreadcrumb :items="prDetailCrumbs" />
        <div class="isk-dp-head">
          <h1 class="isk-dp-title">{{ detailView.title || '' }}</h1>
          <div class="isk-dp-actions">
            <button class="tsk-btn tsk-btn-ghost" @click="openPrLink(detailView)">{{ td('pr_detail.view_pr') }} ↗</button>
            <button class="tsk-btn tsk-btn-ghost" @click="G.app.nav('event', detailView.pr_seq)">
              {{ td('pr_detail.event_detail') }}
            </button>
            <button class="tsk-btn tsk-btn-primary" @click="openPrInterveneModal(detailView)">
              {{ td('pr_detail.intervene') }}
            </button>
          </div>
        </div>
        <div class="isk-card">
          <div class="isk-card-tt">{{ td('pr_detail.pr_review') }}</div>
          <div class="isk-row">
            <span>{{ td('pr_detail.status') }}</span><b :style="{ color: prStatus.color }">{{ prStatus.text }}</b>
          </div>
          <div class="isk-row">
            <span>PR</span
            ><b
              ><a :href="prLink" target="_blank" rel="noopener" class="isk-link"
                >#{{ detailView.issue_number }} ↗</a
              ></b
            >
          </div>
          <div class="isk-row">
            <span>{{ td('pr_detail.repo') }}</span><b>{{ repoLabel(detailView.repo_key) }}</b>
          </div>
          <div class="isk-row">
            <span>{{ td('pr_detail.creator') }}</span><b :title="detailView.creator || ''">{{ displayPerson(detailView.creator, detailView.creator_nickname) }}</b>
          </div>
          <div class="isk-row">
            <span>{{ td('pr_detail.trigger_time') }}</span><b>{{ fmtLocal(detailView.created_at).substring(0, 16) }}</b>
          </div>
          <div class="isk-row isk-row-last">
            <span>{{ td('pr_detail.event_count') }}</span><b>{{ detailView.events_count || 0 }}</b>
          </div>
        </div>
        <div class="isk-card">
          <div class="isk-card-tt">{{ td('pr_detail.qa_review_result') }}</div>
          <template v-if="!prQaHtml">{{ tc('loading') }}...</template>
          <template v-else><div v-html="prQaHtml"></div></template>
        </div>
      </template>
      <!-- 普通任务详情 -->
      <template v-else>
        <AGBreadcrumb :items="detailCrumbs" />
        <div class="isk-dp-head">
          <h1 class="isk-dp-title">{{ detailView.title || '' }}</h1>
          <span
            v-if="takeoverOf(detailView)"
            class="isk-tko-pill"
            :title="takeoverTitle(detailView)"
            @click="abortTakeover(detailView)"
            >{{ t('takeover.active') }}</span
          >
          <div class="isk-dp-actions">
            <button class="tsk-btn tsk-btn-ghost" @click="openTaskConversation(detailView)">
              <svg class="isk-act-ic" viewBox="0 0 24 24" aria-hidden="true">
                <path
                  d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"
                />
              </svg>
              {{ td('detail.go_conversation') }}
            </button>
            <button class="tsk-btn tsk-btn-ghost" @click="openIssueLink(detailView)">
              <svg class="isk-act-ic" viewBox="0 0 24 24" aria-hidden="true">
                <path d="M7 17 17 7" />
                <path d="M8 7h9v9" />
              </svg>
              {{ td('detail.view_issue') }}
            </button>
            <button class="tsk-btn tsk-btn-ghost" @click="openCopyModal(detailView)">
              <svg class="isk-act-ic" viewBox="0 0 24 24" aria-hidden="true">
                <rect x="9" y="9" width="12" height="12" rx="2.2" />
                <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
              </svg>
              {{ td('detail.copy_task') }}
            </button>
            <span class="isk-dp-sep" aria-hidden="true"></span>
            <template v-if="!isTerminal(detailView.status)">
              <button class="tsk-btn tsk-btn-primary" @click="confirmTaskDone(detailView, $event)">
                <svg class="isk-act-ic" viewBox="0 0 24 24" aria-hidden="true">
                  <path d="m5 12.5 4.5 4.5L19 7.5" />
                </svg>
                {{ t('confirm_done') }}
              </button>
              <button
                :class="
                  isRepoAdmin ? 'tsk-btn tsk-btn-primary isk-admin-btn' : 'tsk-btn tsk-btn-ghost'
                "
                :disabled="!isRepoAdmin"
                :title="isRepoAdmin ? '' : t('admin_only_hint')"
                @click="adminConfirmTaskDone(detailView, $event)"
              >
                <svg class="isk-act-ic" viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M12 3l7 2.8v5.6c0 4.5-3 7.8-7 9.1-4-1.3-7-4.6-7-9.1V5.8z" />
                </svg>
                {{ t('admin_confirm_done') }}
              </button>
            </template>
            <button
              v-if="detailView.status === 'cancelled' || detailView.status === 'failed'"
              class="tsk-btn tsk-btn-primary"
              :disabled="actionBusy"
              @click="resumeTask(detailView)"
            >
              <svg class="isk-act-ic" viewBox="0 0 24 24" aria-hidden="true">
                <path d="M20 11a8 8 0 1 0-2.3 6.3" />
                <path d="M20 5v6h-6" />
              </svg>
              {{ t('resume_task') }}
            </button>
            <!-- 已完成需求回到处理中（误触完成的回退口，不自动重派） -->
            <button
              v-if="detailView.status === 'completed'"
              class="tsk-btn tsk-btn-ghost"
              @click="reopenTask(detailView, $event)"
            >
              <svg class="isk-act-ic" viewBox="0 0 24 24" aria-hidden="true">
                <path d="m9 14-5-5 5-5" />
                <path d="M4 9h11a5 5 0 0 1 5 5v5" />
              </svg>
              {{ t('reopen_task') }}
            </button>
            <button
              class="tsk-btn tsk-btn-ghost isk-handoff"
              @click="openCrossPipelineModal(detailView)"
            >
              <svg class="isk-act-ic" viewBox="0 0 24 24" aria-hidden="true">
                <path d="M4 8h15" />
                <path d="m15 4 4 4-4 4" />
                <path d="M20 16H5" />
                <path d="m9 12-4 4 4 4" />
              </svg>
              {{ t2('cross_pipeline.handoff_btn') }}
            </button>
            <template v-if="!isTerminal(detailView.status)">
              <button
                class="tsk-btn tsk-btn-ghost isk-danger"
                @click="cancelTask(detailView, $event)"
              >
                <svg class="isk-act-ic" viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M6 6l12 12M18 6 6 18" />
                </svg>
                {{ t('cancel_task') }}
              </button>
            </template>
            <template v-if="detailView.status === 'failed'">
              <button
                class="tsk-btn tsk-btn-ghost isk-danger"
                @click="cancelTask(detailView, $event)"
              >
                <svg class="isk-act-ic" viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M6 6l12 12M18 6 6 18" />
                </svg>
                {{ t('cancel_task') }}
              </button>
            </template>
          </div>
        </div>
        <div
          ref="detailCardEl"
          class="isk-detail-card"
          :class="{ 'isk-desc-open': descExpanded, 'isk-desc-overflow': descOverflow }"
          v-html="detailCardHtml"
          @click="onDetailCardClick"
        ></div>
        <div class="isk-vhtml-review" v-html="reviewBannerHtml"></div>
        <div v-if="descLoadFailed" class="isk-attach-card" role="alert">
          <div class="isk-card-tt">{{ td('desc_load_failed') }}</div>
          <button type="button" class="tsk-btn tsk-btn-ghost" @click="retryDetailDescription">
            {{ t('board.retry') }}
          </button>
        </div>
        <div class="isk-attach-card">
          <div class="isk-card-tt">{{ td('attachments') }}</div>
          <div class="isk-attach-list">
            <div v-if="attachments.state === 'loading'" class="isk-muted">{{ tc('loading') }}</div>
            <div v-else-if="attachments.state === 'error'" class="isk-muted">
              {{ td('attach_load_failed') }}
            </div>
            <div v-else-if="!attachments.list.length" class="isk-muted">
              {{ td('no_attachments') }}
            </div>
            <div v-for="a in attachments.list" :key="a.filename" class="isk-attach-item">
              <img v-if="a.is_image" :src="a.url" class="isk-attach-thumb" />
              <span v-else class="isk-attach-clip">📎</span>
              <a :href="a.url" target="_blank" rel="noopener">{{ a.filename }}</a>
              <span class="isk-muted">{{ formatSize(a.size) }}</span>
              <button class="isk-attach-del" @click="deleteAttach(a.filename)">{{ td('delete_attachment') }}</button>
            </div>
          </div>
          <label v-if="detailView.status === 'active'" class="isk-upload-label">
            ⬆ {{ td('upload_attach') }}
            <input type="file" style="display: none" @change="onAttachSelect" />
          </label>
        </div>
        <div v-if="dispatchLoading" class="isk-card isk-dispatch-card">
          <div class="isk-card-tt">{{ t('dispatch.title') }}</div>
          <div class="isk-muted">{{ t('loading') }}</div>
        </div>
        <div v-else-if="dispatchPersonal" class="isk-card isk-dispatch-card">
          <div class="isk-card-tt">{{ t('dispatch.title') }}</div>
          <div class="isk-muted">{{ t('dispatch.personal_hint') }}</div>
        </div>
        <div v-else-if="dispatchEligible && !dispatchDetails.length" class="isk-card isk-dispatch-card">
          <div class="isk-card-tt">{{ t('dispatch.title') }}</div>
          <div class="isk-muted">{{ t('dispatch.no_records') }}</div>
        </div>
        <div v-else-if="dispatchDetails.length" class="isk-card isk-dispatch-card">
          <div class="isk-card-tt">{{ t('dispatch.title') }}</div>
          <div
            v-for="d in dispatchDetails"
            :key="'dispatch-' + d.id"
            class="isk-dispatch"
          >
            <div class="isk-dispatch-head">
              <b>{{ t('dispatch.batch') }} #{{ d.id }}</b>
              <span class="isk-dispatch-badge">{{ dispatchStatusLabel(d.status) }}</span>
              <span class="isk-muted">{{ fmtLocal(d.created_at).substring(0, 16) }}</span>
              <span v-if="(d.targets || []).length" class="isk-muted">
                {{ (d.targets || []).length }} {{ t('dispatch.targets') }}
              </span>
            </div>
            <div v-if="!(d.targets || []).length" class="isk-muted">
              {{ t('dispatch.empty') }}
            </div>
            <div
              v-for="tgt in d.targets || []"
              :key="d.id + '-' + tgt.repo_key"
              class="isk-dispatch-target"
            >
              <div class="isk-dispatch-row">
                <span>{{ t('dispatch.repo') }}</span>
                <a class="isk-link" @click.prevent="openDispatchRepo(tgt)">
                  {{ bareRepo(tgt.repo_key) }} ↗
                </a>
              </div>
              <div class="isk-dispatch-row">
                <span>{{ t('dispatch.scene') }}</span>
                <b>{{ tgt.scene_name || tgt.scene_id || '—' }}</b>
                <span v-if="tgt.scene_name && tgt.scene_id" class="isk-muted"
                  >({{ tgt.scene_id }})</span
                >
              </div>
              <div class="isk-dispatch-row">
                <span>{{ t('dispatch.issue') }}</span>
                <a
                  v-if="tgt.child_issue_number"
                  class="isk-link"
                  :href="vcsUrl(tgt.repo_key, '/issues/' + tgt.child_issue_number)"
                  target="_blank"
                  rel="noopener"
                  >#{{ tgt.child_issue_number }} ↗</a
                >
                <span v-else class="isk-muted">—</span>
              </div>
              <div v-if="tgt.pr_number" class="isk-dispatch-row">
                <span>PR</span>
                <a
                  class="isk-link"
                  :href="vcsUrl(tgt.repo_key, '/pull/' + tgt.pr_number)"
                  target="_blank"
                  rel="noopener"
                  >#{{ tgt.pr_number }} ↗</a
                >
              </div>
              <div v-if="tgt.error" class="isk-dispatch-row">
                <span></span>
                <span class="isk-dispatch-error">{{ dispatchTargetError(tgt) }}</span>
              </div>
            </div>
          </div>
        </div>
        <div
          class="isk-vhtml-agent"
          @click="onPipelineClick($event)"
          v-html="agentStatusCardHtml"
        ></div>
        <div v-if="agentFallback" class="isk-card isk-state-card">
          <div class="isk-card-tt">{{ t('agent_status.title') }}</div>
          <div class="isk-state-body">
            <span class="isk-muted">{{
              agentFallback === 'loading'
                ? t('loading')
                : t('load_failed', { msg: t('agent_status.title') })
            }}</span>
            <button
              v-if="agentFallback === 'error'"
              type="button"
              class="tsk-btn tsk-btn-ghost isk-state-retry"
              @click="retryDetailPipeline"
            >
              {{ t('board.retry') }}
            </button>
          </div>
        </div>
        <div class="isk-pipeline-card">
          <template v-if="pipelineCardHtml">
            <div @click="onPipelineClick($event)" v-html="pipelineCardHtml"></div>
          </template>
          <TinyLoadingTip v-else-if="detailPipelineLoading" :text="t('loading')" />
          <div v-else-if="pipelineFallback" class="isk-card isk-state-card">
            <div class="isk-card-tt">{{ t('event_history') }}</div>
            <div class="isk-state-body">
              <span class="isk-muted">{{
                pipelineFallback === 'error'
                  ? t('load_failed', { msg: t('event_history') })
                  : t('ev_no_events')
              }}</span>
              <button
                v-if="pipelineFallback === 'error'"
                type="button"
                class="tsk-btn tsk-btn-ghost isk-state-retry"
                @click="retryDetailPipeline"
              >
                {{ t('board.retry') }}
              </button>
            </div>
          </div>
        </div>
      </template>
    </div>

    <!-- ═══ 通用弹窗：新建/复制/PR介入/跨流水线移交 ═══ -->
    <div v-if="modal.open" class="isk-modal-ov">
      <div class="isk-modal">
        <div class="isk-modal-head">
          <h3>{{ modalTitle() }}</h3>
          <button class="isk-modal-close" @click="modal.open = false">✕</button>
        </div>
        <div class="isk-modal-body">
          <div class="isk-modal-meta">
            {{ t('create.repo_label') }}<b>{{ defaultRepoName() || t('create.repo_empty') }}</b>
          </div>
          <div class="isk-modal-meta">
            {{ t('create.creator_label') }}<b>{{ currentUsername() || '—' }}</b>
          </div>
          <!-- 跨流水线移交 -->
          <template v-if="modal.mode === 'cross'">
            <div class="isk-modal-meta">
              {{ td('cross_pipeline.issue_label') }}:
              <b
                >#{{ modal.task ? modal.task.issue_number : '' }}
                {{ modal.task ? modal.task.title : '' }}</b
              >
            </div>
            <div class="isk-fld">
              <label>
                {{ td('cross_pipeline.target_scene') }}
                <select v-model="modal.sceneId" @change="modal.crossHint = !!modal.sceneId">
                  <option value="">
                    {{
                      modal.submitting
                        ? td('cross_pipeline.loading_scenes')
                        : td('cross_pipeline.scene_placeholder')
                    }}
                  </option>
                  <option v-for="s in modal.crossTargets" :key="s.id" :value="s.id">
                    {{ s.display_name || s.name || s.id }}
                  </option>
                </select>
              </label>
            </div>
            <div v-if="modal.crossHint" class="isk-cross-hint">
              {{ td('cross_pipeline.assignee_hint') }}
            </div>
          </template>
          <!-- PR 介入：诊断 → 动作选择 → 建单/处置 -->
          <template v-if="modal.mode === 'pr'">
            <div class="isk-modal-meta">
              {{ 'PR' }}<b>#{{ modal.task ? modal.task.issue_number : '' }}</b>
            </div>
            <div v-if="modal.prDiagLoading" class="isk-fld-hint">{{ td('pr_intervention.loading_diag') }}</div>
            <div v-else-if="modal.prDiagError" class="isk-scene-warn">
              ⚠️ {{ modal.prDiagError }}
              <a @click="loadPrDiagnosis(modal.task)">{{ td('retry') }}</a>
            </div>
            <template v-else-if="modal.prDiag">
              <div class="isk-card isk-pr-diag">
                <div class="isk-card-tt">{{ td('pr_intervention.diag_title') }}</div>
                <div class="isk-row">
                  <span>{{ td('pr_intervention.facts') }}</span><b>{{ prDiagFactSummary() }}</b>
                </div>
                <div class="isk-row">
                  <span>{{ td('pr_intervention.suggestion') }}</span><b>{{ prDiagSuggestion() }}</b>
                </div>
                <div class="isk-row">
                  <span>{{ td('pr_intervention.failure_reason') }}</span
                  ><b class="isk-pr-wrap">{{
                    (modal.prDiag.facts && modal.prDiag.facts.failure_reason) || td('pr_intervention.unknown')
                  }}</b>
                </div>
                <div class="isk-row">
                  <span>{{ td('pr_intervention.scene') }}</span
                  ><b>{{
                    (modal.prDiag.facts && (modal.prDiag.facts.scene_name || modal.prDiag.facts.scene_id)) ||
                    td('pr_intervention.unknown')
                  }}</b>
                </div>
                <div v-if="modal.prDiag.unknown && modal.prDiag.unknown.length" class="isk-row">
                  <span>{{ td('pr_intervention.unknown_items') }}</span
                  ><b>{{ (modal.prDiag.unknown || []).map(unknownLabel).join('、') }}</b>
                </div>
                <div
                  v-if="modal.prDiag.facts && modal.prDiag.facts.existing_intervention_issue"
                  class="isk-row"
                >
                  <span>{{ td('pr_intervention.intervention_issue') }}</span>
                  <b>
                    <a class="isk-link" @click="openExistingIntervention"
                      >#{{ modal.prDiag.facts.existing_intervention_issue }} ↗</a
                    >
                  </b>
                </div>
                <div class="isk-row isk-row-last">
                  <span>{{ td('pr_intervention.evidence') }}</span>
                  <b>
                    <a v-if="modal.prDiag.pr_url" class="isk-link" :href="modal.prDiag.pr_url" target="_blank" rel="noopener">PR ↗</a>
                    <a class="isk-link" style="margin-left: 8px" @click="openPrDiagEvidence">{{ td('pr_intervention.original_event') }} ↗</a>
                  </b>
                </div>
              </div>
              <div
                v-if="
                  (modal.prStage === 'create' || modal.prStage === 'dispose') &&
                  modal.prDiag.failure_events &&
                  modal.prDiag.failure_events.length
                "
                class="isk-fld"
              >
                <label>
                  <span class="isk-fld-lbl">{{ td('pr_intervention.failure_round') }}</span>
                  <select v-model.number="modal.prEventSeq" @change="onPrEventChange">
                    <option
                      v-for="ev in modal.prDiag.failure_events"
                      :key="ev.seq"
                      :value="ev.seq"
                    >
                      {{ fmtLocal(ev.created_at).substring(0, 16) }} ·
                      {{ ev.title || td('pr_intervention.failure_event_prefix') + ev.seq }}{{ ev.disposed ? td('pr_intervention.disposed_tag') : '' }}
                    </option>
                  </select>
                </label>
              </div>
              <div v-if="modal.prStage === 'actions'" class="isk-pr-actions">
                <button
                  v-for="a in modal.prDiag.suggestions || []"
                  :key="a.action"
                  class="isk-pr-action"
                  :class="{ 'is-blocked': a.blocked }"
                  :disabled="a.blocked"
                  @click="choosePrAction(a)"
                >
                  <b>{{ td('pr_intervention.action_' + a.action) }}</b>
                  <span v-if="a.blocked" class="isk-pr-action-why">{{ a.blocked_reason ? td('pr_intervention.blocked_' + a.blocked_reason) : '' }}</span>
                  <span v-else class="isk-pr-action-why"
                    >{{ td('pr_intervention.target_label') }}{{ td('pr_intervention.target_' + a.target) }} · {{ a.creates_issue ? td('pr_intervention.creates_issue') : td('pr_intervention.disposition_only') }}</span
                  >
                </button>
              </div>
              <template v-if="modal.prStage === 'create'">
                <div class="isk-fld">
                  <label>
                    <span class="isk-fld-lbl">{{ t('create.title_label') }} <span class="isk-required">*</span></span>
                    <input v-model="modal.title" :placeholder="td('pr_intervention.title_placeholder')" />
                  </label>
                </div>
                <div class="isk-fld">
                  <label>
                    <span class="isk-fld-lbl">{{ td('pr_intervention.context_label') }} <span class="isk-required">*</span></span>
                    <span class="isk-fld-hint">{{ td('pr_intervention.context_hint') }}</span>
                    <textarea v-model="modal.desc" rows="5"></textarea>
                  </label>
                </div>
                <div class="isk-fld">
                  <label>
                    {{ td('pr_intervention.scene_label') }}
                    <select v-model="modal.sceneId">
                      <option v-for="s in modal.scenes" :key="s.id" :value="s.id">
                        {{ s.label }}
                      </option>
                    </select>
                  </label>
                </div>
              </template>
              <template v-if="modal.prStage === 'dispose'">
                <div class="isk-fld">
                  <label>
                    <span class="isk-fld-lbl">{{ td('pr_intervention.disposition_reason') }} <span class="isk-required">*</span></span>
                    <span class="isk-fld-hint">{{ td('pr_intervention.disposition_reason_hint') }}</span>
                    <textarea v-model="modal.disposeReason" rows="3"></textarea>
                  </label>
                </div>
                <div class="isk-fld">
                  <label>
                    {{ td('pr_intervention.evidence_link_label') }}
                    <textarea v-model="modal.disposeEvidence" rows="2"></textarea>
                  </label>
                </div>
                <div class="isk-fld">
                  <label>
                    {{ td('pr_intervention.link_issue_label') }}
                    <input v-model="modal.linkIssue" :placeholder="td('pr_intervention.link_issue_placeholder')" @blur="onLinkIssueChange" />
                    <span v-if="modal.linkIssueError" class="isk-fld-hint">{{ modal.linkIssueError }}</span>
                  </label>
                </div>
              </template>
            </template>
          </template>
          <!-- 创建/复制 -->
          <template v-if="modal.mode === 'create' || modal.mode === 'copy'">
            <div class="isk-fld">
              <label>
                <span class="isk-fld-lbl"
                  >{{ t('create.title_label') }} <span class="isk-required">*</span></span
                >
                <span class="isk-fld-hint">{{ t('create.title_hint') }}</span>
                <input v-model="modal.title" :placeholder="t('create.title_placeholder')" />
              </label>
            </div>
            <div class="isk-fld">
              <label>
                <span class="isk-fld-lbl"
                  >{{ t('create.desc_label') }} <span class="isk-required">*</span></span
                >
                <span class="isk-fld-hint">{{ t('create.desc_hint') }}</span>
                <textarea
                  v-model="modal.desc"
                  rows="4"
                  :placeholder="t('create.desc_placeholder')"
                ></textarea>
              </label>
            </div>
            <div class="isk-fld">
              <label>
                {{ t('create.scene_label') }}
                <span class="isk-fld-hint">{{ t('create.scene_hint') }}</span>
                <select v-model="modal.sceneId" @change="updateSceneWarn">
                  <option value="">{{ t('create.scene_vod_auto') }}</option>
                  <option v-for="s in modal.scenes" :key="s.id" :value="s.id" :disabled="s.ready === false" :title="s.hint || undefined">{{ s.label }}</option>
                </select>
              </label>
              <div v-if="selectedSceneHint" class="isk-fld-hint isk-scene-not-ready-hint">
                {{ selectedSceneHint }}
              </div>
              <div v-if="modal.sceneWarn" class="isk-scene-warn">
                ⚠️ {{ modal.sceneWarn.reason }}
                <a @click="goSceneRebind">{{ td('go_rebind') }}</a>
              </div>
              <!-- Issue #3508：健康探测接口失败兜底——可读错误 + 重试，不白屏 -->
              <div v-else-if="modal.sceneHealth.error" class="isk-scene-warn">
                ⚠️ {{ modal.sceneHealth.error }}
                <a @click="retrySceneWarn">{{ td('retry') }}</a>
              </div>
              <div v-else-if="modal.sceneHealth.loading" class="isk-fld-hint">
                {{ td('engine_health_checking') }}
              </div>
            </div>
            <div v-if="modal.mode === 'create'" class="isk-fld">
              <label>
                {{ t('create.assignee_label') }}
                <select v-model="modal.assignee">
                  <option value="">{{ t('create.assignee_auto') }}</option>
                  <option v-for="m in modal.members" :key="m.value" :value="m.value">{{ m.label }}</option>
                </select>
                <span class="isk-fld-hint">{{ t('create.assignee_hint') }}</span>
              </label>
            </div>
            <!-- 附件（创建/PR介入） -->
            <div v-if="modal.mode !== 'copy'" class="isk-fld">
              <span style="font-size: 12px"
                >{{ td('attachments') }} <span class="isk-fld-hint">{{ td('attach_create_hint') }}</span></span
              >
              <div class="isk-attach-row">
                <div v-for="(a, i) in createAttachments" :key="i" class="isk-attach-chip">
                  <span>📎 {{ a.filename }}</span>
                  <span v-if="!a.loading" class="isk-fld-hint">{{ formatSize(a.size) }}</span>
                  <span v-else class="isk-fld-hint">…</span>
                  <button @click="removeModalAttach(i)">✕</button>
                </div>
              </div>
              <label class="isk-upload-label">
                ⬆ {{ td('upload_attach') }}
                <input type="file" multiple style="display: none" @change="onModalAttachSelect" />
              </label>
            </div>
          </template>
          <div v-if="modal.error" class="isk-modal-err">{{ modal.error }}</div>
        </div>
        <div class="isk-modal-foot">
          <button class="tsk-btn tsk-btn-ghost" @click="modal.open = false">
            {{ t('create.btn_cancel') }}
          </button>
          <button class="tsk-btn tsk-btn-primary" :disabled="modal.submitting" @click="submitModal">
            {{ submitBtnLabel() }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import {
  h, ref, shallowRef, reactive, computed, onMounted, onBeforeUnmount, watch, nextTick } from 'vue'
import AGBreadcrumb from '@/components/ui/AGBreadcrumb.vue'
import TinyLoadingTip from '@/components/ui/TinyLoadingTip.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import { stripRepoPrefix } from '../lib/repo-key.js'
// Issue #6879：按仓库收敛的唯一入口（卡片归属判定 / 列表过滤 / 仓库展示名）
import {
  repoKeyOf,
  sameRepo,
  scopeTasks,
  resolveViewMode,
  repoLabel as formatRepoLabel,
} from '../lib/repo-scope.js'
// Issue #6693：事件返回落点判定（有真实 Issue 号且带仓库才直达详情）
import { resolveBackTarget, taskViewRestoreFromState, normalizeTaskViewState } from '../lib/event-issue-nav.js'
import { buildPersonalOrgMap, isPersonalOrg } from '../lib/personalOrg.js'
import { rowsFromNodes, rowsFromStatuses } from '../lib/agentStatusCard.js'
import {
  boardFrameKey,
  createBoardRound,
  settleBoardRound,
  aggregateBoardTasks,
  decideBoardRound,
} from '../lib/boardRound.js'
// Issue #3734：轮询决策纯函数（401 立即停机 / 连续失败降频 / 成功复位）
import { nextPollAction, pollIntervalFor, POLL_INTERVAL_MS } from '../lib/pollGuard.js'
// Issue #6788：QA 结论以执行状态优先判定，避免过程正文关键词误判为「审查通过」
import { qaVerdict, qaStatusLabel, qaConclusionLabel } from '../lib/qaVerdict.js'
// Issue #7421：失败/挂起/阻塞回执与详情/列表共用同一展示映射
import { eventDisplay, receiptOriginSeq } from '../lib/event-receipt-status.js'
import { ROLES, toRole } from '../lib/roles.js'

const G = globalThis

// 看板列头与表格状态共用同一套状态图形，改其一即两处生效。
const StatusIcon = (props) => {
  const k = props.k
  const filled = k === 'pending_review' || k === 'done'
  const children = [
    h('circle', { cx: 8, cy: 8, r: 6, fill: filled ? 'currentColor' : 'none' }),
  ]
  if (k === 'in_progress') children.push(h('path', { d: 'M8 2a6 6 0 0 0 0 12z', fill: 'currentColor', stroke: 'none' }))
  else if (k === 'failed') children.push(h('path', { d: 'm4 4 8 8m0-8-8 8' }))
  else if (filled) children.push(h('path', { d: 'm4.9 8 2.2 2.2 4-4', fill: 'none', stroke: 'white' }))
  else if (k === 'cancelled') children.push(h('path', { d: 'M5 8h6' }))
  return h('svg', { class: ['isk-board-status', 'isk-status-' + k], viewBox: '0 0 16 16', 'aria-hidden': 'true' }, children)
}

// Issue #1740：「我的需求 / 仓库全部」视图模式持久化（刷新后保持上次选择）
const VIEW_MODE_KEY = 'tasks_view_mode'
// Issue #6879：模式选择记住归属仓库——换仓后不得沿用上一仓库的「仓库全部」范围。
const VIEW_MODE_REPO_KEY = 'tasks_view_mode_repo'
function loadViewMode() {
  try {
    // 无归属记录（旧会话）或归属其它仓库时，一律回退当前仓库的默认范围。
    return resolveViewMode(
      localStorage.getItem(VIEW_MODE_KEY),
      String(localStorage.getItem(VIEW_MODE_REPO_KEY) || ''),
      currentRepoKey(),
    )
  } catch (e) {
    /* localStorage 不可用 → 回退默认 */
  }
  return 'mine'
}
function saveViewMode(mode) {
  try {
    if (mode === 'mine' || mode === 'repo_all') {
      localStorage.setItem(VIEW_MODE_KEY, mode)
      localStorage.setItem(VIEW_MODE_REPO_KEY, currentRepoKey())
    }
  } catch (e) {
    /* ignore */
  }
}

const loaded = ref(false)
const props = defineProps({ initialParam: { type: [String, Number], default: null } })
const tasks = ref([]) // Issue #926：已加载卡片缓存（分屏增量追加，不是全量）
const detailView = ref(null) // 全屏详情（看板/深链）
let detailHistoryPushed = false
const detailCardEl = ref(null)
const descExpanded = ref(false)
const descOverflow = ref(false)
const query = ref('')
const queryDraft = ref('')
const page = ref(1) // 列表页码（服务端分页口径；非仓库分屏时本地切页）
const taskView = ref('board') // 'board' | 'list'（老代码默认 board）
const viewMode = ref(loadViewMode()) // 'mine' | 'repo_all'
// Issue #6879：组件生命周期内当前查询归属的仓库键。仓库上下文在组件挂载期间变化
// （关联仓库跳转 / 前进后退回放）时以此识别并一次性丢弃上一仓库的全部查询状态。
const repoScopeKey = ref(currentRepoKey())
const sortOrder = ref('desc')
const filterStatuses = ref([])
const filterAssignees = ref([])
const filterScene = ref('')
const filterPopover = ref(false)
const statusExpanded = ref(false)
const creatorExpanded = ref(false)
const sceneExpanded = ref(false)
const sceneQuery = ref('')
const sceneOptions = ref([])
// Issue #6843：选项多到一屏放不下时用搜索收窄；与后端全量返回配合，不靠分页截断。
// 搜索框常显（无条数阈值），长列表由 .isk-pop-scroll 的 CSS max-height+滚动兜底。
const SCENE_SEARCH_MIN = Number(import.meta.env.VITE_SCENE_SEARCH_MIN) || null  // null=始终显示搜索框
let sceneOptionsRepo = ''
const loadError = ref('')
// Issue #3734：会话失效态（横幅 + 停轮询）；连续失败计数与当前轮询节奏
const sessionExpired = ref(false)
let pollFailures = 0
let pollIntervalMs = POLL_INTERVAL_MS
const attachments = reactive({ state: 'idle', list: [] })
const descLoadFailed = ref(false)
const pipeline = reactive({
  loading: false,
  data: null,
  taskId: null,
  frame: null,
  loadingTaskId: null,
  error: false,
  errorTaskId: null,
})
const deployUrl = ref('')
const deployEditing = ref(false)
const deployDraft = ref('')
let deployLongPressTimer = null
let pollTimer = null
const PAGE_SIZES = [10, 20, 50, 100]
const DEFAULT_PAGE_SIZE = 10
const SERVER_PAGE = 20 // 看板列游标：每列一页 20 条
const pageSize = ref(DEFAULT_PAGE_SIZE) // 列表每页条数（服务端分页同口径）
const gotoDraft = ref('1') // 跳页输入框草稿
const tasksHasMore = ref(false) // 服务端 has_more（total=null 时用于推下一页页码）
const tasksTotal = ref(null) // 服务端 total；null = 未给精确值（q 模式省 COUNT）
const tasksLoading = ref(false)
let taskReqSeq = 0 // Issue #2984d027a：请求序号——重置类请求让旧在途响应失效
// 首屏请求被 silent abort（导航取消）后自动重拉一次；重拉再被取消才转终态，
// 避免「同 hash 重复点菜单 → abort 旧请求但视图不重挂载 → 无人重发」造成永久加载中。
let _silentAbortRetried = false
const listScrollEl = ref(null) // 列表滚动容器（翻页后回到顶部）
// 深链/场景跳转：从 window 实时读（onMounted 已在 loadTasks 前设置，dashboard.js 场景跳转先设再 nav）

// ═══════════ I18N ═══════════
const TASK_DEFAULTS = {
  page_title: '需求',
  'board.refresh_failed_keep': '看板刷新失败，已保留上次数据',
  'board.retry': '重试',
  'board.session_expired': '登录已失效，请重新登录',
  'board.relogin': '重新登录',
  view_mine: '我的需求',
  view_repo_all: '仓库全部',
  view_list: '列表',
  view_board: '看板',
  filter: '筛选',
  filter_status: '状态',
  filter_creator: '创建人',
  'sort.time': '时间排序',
  loading: '加载中...',
  back_to_board: '返回看板',
  confirm_done: '确认完成',
  admin_confirm_done: '管理员确认完成',
  admin_only_hint: '仅仓库管理员可用',
  cancel_task: '取消任务',
  resume_task: '恢复任务',
  'create.btn_new': '+ 新建需求',
  'empty.no_tasks_title': '暂无需求',
  'empty.no_tasks_desc': '无需求',
  'empty.select_task_title': '选择一个需求',
  'empty.select_task_desc': '从左侧列表选择需求查看详情',
  'tab.all': '全部',
  load_more: '滚动加载更多',
  load_failed: '加载失败：{msg}',
  'status.tag_pending': '待处理',
  'status.tag_processing': '处理中',
  'status.tag_awaiting_input': '待澄清',
  'status.tag_pending_review': '待审核',
  'status.tag_completed': '已完成',
  'status.tag_cancelled': '已取消',
  'status.tag_failed': '失败待处置',
  'status.detail_completed': '已完成',
  'status.detail_processing': '处理中',
  'status.detail_pending': '待处理',
  'status.reason_issue_closed': '（Issue 已关闭）',
  'status.reason_reassigned': '（已转派）',
  'status.reason_bot_takeover': '（引擎接管）',
  'agent_status.title': 'Agent 节点状态',
  'agent_status.pending': '待执行',
  'agent_status.running': '执行中',
  'agent_status.completed': '已完成',
  'agent_status.failed': '失败',
  'agent_status.cancelled': '已取消',
  'agent_status.skipped': '已跳过',
  pipeline_scene: '流水线',
  event_history: '事件历史',
  // 系统留痕折叠：原事件行尾的重派徽标 / 无法归属原事件时的紧凑行标签
  retry_badge: '已重派',
  stalled_badge: '停滞留痕',
  blocked_badge: '阻塞留痕',
  scene_default_badge: '默认',
  multi_task_badge: '多任务',
  single_task_badge: '单任务',
  parent_task: '父任务',
  task_mode: '任务模式',
  deeplink_not_found: '未找到需求 #{n}，已返回列表',
  processing: '处理中...',
  confirm: '确认',
  cancel: '取消',
  task_done_toast: '任务已确认完成',
  task_cancelled_toast: '任务已取消',
  task_resumed_toast: '任务已恢复',
  operation_failed: '操作失败：{msg}',
  // Issue #4237（架构 I-1）：t() 的兜底只查本表，键必须落在 TASK_DEFAULTS 才生效
  'dispatch.personal_hint': '个人空间无组织派发',
  // Issue #5486：场景未就绪提示已移 locales/{zh,en}/tasks.json（create.scene_not_ready_*），
  // zh 兜底串随之删除（chinese_literal_ratchet 只减不增）。
}
const ISSUE_DEFAULTS = {
  detail_title: '需求详情',
  'detail.status': '状态',
  'detail.issue_id': 'ID',
  'detail.assignee': '创建人',
  'review_status.pending_review_hint': '需求待人工确认：阶段执行完成 ≠ 需求/生产发布完成',
  'review_status.sre_pending': 'SRE 验收任务在途，尚无结论',
  'review_status.sre_unavailable': '暂无 SRE 验收结论（无关联任务或结果不可读）',
  'review_status.sre_task_ref': '验收任务',
  'review_status.sre_result_title': 'SRE 验收结论',
  'detail.repo': '仓库',
  'detail.created_at': '创建时间',
  'detail.completed_at': '完成时间',
  'detail.view_issue': '查看 Issue ↗',
  'detail.go_conversation': '进入对话',
  'detail.copy_task': '复制需求',
  'detail.expand_desc': '展开全部',
  'detail.collapse_desc': '收起',
  'cross_pipeline.handoff_btn': '移交到其他流水线',
  attachments: '附件',
  no_attachments: '暂无附件',
  upload_attach: '上传附件',
  attach_load_failed: '附件加载失败',
  desc_load_failed: '描述加载失败',
  deploy_hint: '部署地址（可选）',
  deploy_placeholder: 'https://...',
  'cross_pipeline.issue_label': '需求',
  'cross_pipeline.target_scene': '目标 Loop',
  'cross_pipeline.scene_placeholder': '选择目标 Loop',
  'cross_pipeline.assignee_hint': '移交后由目标 Loop 的 Agent 接手',
  'cross_pipeline.loading_scenes': 'Loop 加载中...',
  'dispatch.title': '任务派发详情',
  'dispatch.batch': '批次',
  'dispatch.targets': '个目标',
  'dispatch.repo': '仓库',
  'dispatch.scene': 'Loop',
  'dispatch.issue': 'Issue',
  'dispatch.status': '状态',
  'dispatch.empty': '尚未派发',
  // D1 residual: PR intervention & PR detail zh fallbacks (keys in locales/{zh,en}/issues.json)
  'pr_intervention.pr_merged': '已合入',
  'pr_intervention.pr_open': '开放中',
  'pr_intervention.pr_closed': '已关闭',
  'pr_intervention.task_not_started': '任务未启动',
  'pr_intervention.task_started': '任务已启动',
  'pr_intervention.task_start_unknown': '启动态未知',
  'pr_intervention.fact_summary': 'PR {{status}}，{{started}}，失败 {{rounds}} 轮',
  'pr_intervention.unknown_pr_status': 'PR 状态',
  'pr_intervention.unknown_related_issue': '关联需求',
  'pr_intervention.unknown_task_started': '任务启动情况',
  'pr_intervention.unknown_failure': '失败记录',
  'pr_intervention.unknown_failed_version': '失败版本',
  'pr_intervention.unknown_current_version': '当前版本',
  'pr_intervention.unknown_other': '其他信息',
  'pr_intervention.desc_pr_link': 'PR 链接: ',
  'pr_intervention.desc_failure_event_seq': '失败事件编号: ',
  'pr_intervention.desc_failure_round': '失败轮次: 第 {{n}} 轮',
  'pr_intervention.desc_failed_version': '失败版本: ',
  'pr_intervention.desc_current_version': '当前版本: ',
  'pr_intervention.desc_failure_reason': '失败原因: ',
  'pr_intervention.desc_action': '介入动作: ',
  'pr_intervention.desc_target': '执行目标: ',
  'pr_intervention.desc_acceptance': '验收条件: 完成{{action}}并回填结果，确认该失败事件已处置。',
  'pr_intervention.title_suffix': ' — PR #{{n}} 失败处置',
  'pr_intervention.err_missing_fields': '请补充介入目标与验收条件后再提交',
  'pr_intervention.acceptance_text': '完成{{action}}并回填结果',
  'pr_intervention.toast_existing_issue': '该失败事件已有介入单 #{{n}}，已打开继续处理',
  'pr_intervention.toast_created': '已创建介入单，开始执行{{action}}',
  'pr_intervention.err_create_failed': '创建介入单失败',
  'pr_intervention.err_missing_dispose_reason': '请填写处置原因',
  'pr_intervention.err_missing_event_seq': '缺少失败事件编号，不能登记处置',
  'pr_intervention.toast_disposed': '已登记处置，失败卡片将移出待处置',
  'pr_intervention.err_dispose_failed': '处置登记失败，请重试',
  'pr_intervention.err_repo_unresolved': '无法确定仓库，不能读取失败诊断',
  'pr_intervention.err_diag_failed': '读取失败诊断失败',
  // D1: action/target/blocked/summary code → zh fallback
  'pr_intervention.action_verify_merged': '补验合入版本',
  'pr_intervention.action_investigate_schedule': '排查调度异常',
  'pr_intervention.action_mark_disposed': '已有补验证据，标记已处置',
  'pr_intervention.action_retry': '重试当前适用版本',
  'pr_intervention.action_modify_request': '另提修改需求',
  'pr_intervention.target_merged_version': '合入版本',
  'pr_intervention.target_failure_events': '该 PR 的失败事件',
  'pr_intervention.blocked_pr_merged': 'PR 已合入，不能对过期版本重派',
  'pr_intervention.blocked_pr_closed': 'PR 已关闭，不能对过期版本重派',
  'pr_intervention.blocked_pr_closed_modify': 'PR 已关闭，不能对过期版本另提修改需求',
  'pr_intervention.blocked_pr_unknown': 'PR 状态不可核实，不能对过期版本重派',
  'pr_intervention.blocked_pr_unknown_modify': 'PR 状态不可核实，不能确认是否需要对过期版本另提修改需求',
  'pr_intervention.blocked_version_changed': '失败版本与当前 PR 版本不一致（失败后已有新提交），不能对过期版本重派',
  'pr_intervention.blocked_version_changed_modify': '失败版本与当前 PR 版本不一致（失败后已有新提交），不能对过期版本另提修改需求',
  'pr_intervention.blocked_pr_unknown_verify': 'PR 状态不可核实，无法判定是否需要补验或排查调度',
  'pr_intervention.summary_no_failures': '未发现失败事件，无需处置。',
  'pr_intervention.summary_undisposed': '，已有未处置失败',
  'pr_intervention.summary_all_disposed': '，失败均已处置',
  'pr_detail.view_pr': '查看 PR',
  'pr_detail.event_detail': '事件详情',
  'pr_detail.intervene': '介入解决',
  'pr_detail.pr_review': 'PR 审查',
  'pr_detail.status': '状态',
  'pr_detail.repo': '仓库',
  'pr_detail.creator': '创建人',
  'pr_detail.trigger_time': '触发时间',
  'pr_detail.event_count': '事件数',
  'pr_detail.qa_review_result': 'QA 审查结果',
}
function t(key, params) {
  const full = 'tasks.' + key
  const v = G.I18N.t(full, params)
  return v && v !== full ? v : TASK_DEFAULTS[key] || key
}
// 派发目标的 error 只带稳定码（sre_failed:<state>）；文案在此按当前语言映射。
function dispatchTargetError(tgt) {
  const err = String((tgt && tgt.error) || '')
  const m = /^sre_failed:([a-z_]+)$/.exec(err)
  if (m) return t('dispatch.sre_failed', { state: m[1] })
  return err
}
function td(key, params) {
  const full = 'issues.' + key
  const v = G.I18N.t(full, params)
  if (v && v !== full) return v
  // 默认表按 detail.* 命名；兼容未带 detail. 前缀的历史写法，两种都要能命中，
  // 否则按钮会直接显示 view_issue 这种标识符（2026-11-12 主人报的「按钮显示函数名」）
  const alt = key.indexOf('.') === -1 ? 'detail.' + key : key.replace(/^detail\./, '')
  return ISSUE_DEFAULTS[key] || ISSUE_DEFAULTS[alt] || key
}
function t2(key, params) {
  return td(key, params)
}
function tp(key, params) {
  const full = 'pipeline.' + key
  const v = G.I18N.t(full, params)
  return v && v !== full ? v : key
}
function tc(key) {
  const full = 'common.' + key
  const v = G.I18N.t(full)
  return v && v !== full ? v : key
}

// ═══════════ 工具函数 ═══════════
// 函数声明而非 const：setup 期（loadViewMode / repoScopeKey）就会经 currentRepo()
// 调用它们，const 箭头函数在初始化前调用会落进 TDZ 抛 ReferenceError，需求中心无法挂载。
function API() {
  return G.API
}
function app() {
  return G.app
}
function fmtLocal(s) {
  return G.fmtLocalTime ? G.fmtLocalTime(s) : String(s || '')
}
function vcsUrl(repoKey, path) {
  return G._vcsUrl ? G._vcsUrl(repoKey, path) : ''
}
function bareRepo(rk) {
  return stripRepoPrefix(rk)
}
// Issue #6879：卡片/详情展示带平台标识的仓库名，跨平台同名仓仍能区分。
// 比较与过滤口径见 lib/repo-scope.js（视图侧不重复实现）。
function repoLabel(rk) {
  return formatRepoLabel(rk, G.window && G.window.platformLabel)
}
function currentRepoKey() {
  return repoKeyOf(currentRepo())
}
// Issue #805：卡片上展示的「人」——需求卡是创建人（creator），PR 伪卡是触发人（assignee）。
// 回退链：creator → assignee，兼容旧库里 created_by 为空的行。
function cardOwner(tk) {
  if (!tk) return ''
  if (tk.is_pr_event) return tk.assignee || tk.creator || ''
  return tk.creator || tk.assignee || ''
}
// Issue #6441：人员展示「昵称优先、账号兜底」——卡片展示的账号由 cardOwner 决定，
// 其昵称必须取同一来源（PR 卡优先 assignee，需求卡优先 creator），账号缺失时回退 '—' 不留空。
function cardOwnerNickname(tk) {
  if (!tk) return ''
  if (tk.is_pr_event) return tk.assignee ? tk.assignee_nickname || '' : tk.creator_nickname || ''
  return tk.creator ? tk.creator_nickname || '' : tk.assignee_nickname || ''
}
function displayPerson(name, nickname) {
  return String(nickname || '').trim() || String(name || '').trim() || '—'
}
function boardCardTime(timestamp) {
  const localTime = fmtLocal(timestamp)
  return localTime.match(/(?:T|\s)(\d{2}:\d{2})/)?.[1] || localTime.slice(5, 10)
}
function closeColumnMenu(event) {
  const menu = event.currentTarget.closest('details')
  if (!menu) return
  menu.open = false
  menu.querySelector('summary')?.focus()
}
function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}
// 系统留痕事件（重派/停滞/阻塞时间线）——由后端 record_observability_timeline 写入，
// 天生没有引擎、没有执行日志；真正的执行挂在 payload.event_seq 指向的原事件上。
// 列表里必须折叠到原事件上，否则用户会把它读成「派了一个没人接的任务」。
// 口径单一来源：后端 attach_trace_origins 在事件上写 `is_trace` / `trace_kind` /
// `trace_marks`，前端只消费，不再各自维护事件类型表（QA #5402 第二轮 CS1-11）。
function isSystemTraceEvent(e) {
  return !!(e && e.is_trace === true)
}
function traceKindLabel(kind) {
  if (kind === 'stalled') return t('stalled_badge')
  if (kind === 'blocked') return t('blocked_badge')
  return t('retry_badge')
}
// 回执文案在 events 命名空间（与详情页同源），本视图的 t() 前缀是 tasks。
function receiptLabel(key) {
  const full = 'events.' + key
  const v = G.I18N.t(full)
  return v && v !== full ? v : key
}
function nodeDisplayName(n) {
  if (!n) return ''
  const custom = typeof n.display_name === 'string' ? n.display_name.trim() : ''
  if (custom) return custom
  const role = toRole(n.tag || n.id || '')
  if (role) return role.charAt(0).toUpperCase() + role.slice(1)
  return n.name || n.id || ''
}
function eventNodeLabel(e, nodes) {
  const at = e && e.agent_type ? String(e.agent_type) : ''
  if (!at) return (e && e.event_type) || ''
  const role = toRole(at)
  const list = Array.isArray(nodes) ? nodes : []
  for (let i = 0; i < list.length; i++) {
    const n = list[i] || {}
    const nid = n.id || ''
    const ntag = n.tag || ''
    if (nid === at || ntag === at || toRole(ntag || nid) === role) {
      const nm = nodeDisplayName(n)
      if (nm) return nm
    }
  }
  return role ? role.charAt(0).toUpperCase() + role.slice(1) : at
}
// 原事件行尾的留痕徽标：按种类分别计数（重派/停滞/阻塞），不再一律写成「已重派」。
function traceBadges(e) {
  const marks = e && e.trace_marks
  if (!marks || typeof marks !== 'object') {
    // 兼容老响应：只有 retry_count 时仍按重派徽标渲染。
    return e && e.retry_count > 0
      ? ' <span class="isk-retry-badge">↻ ' + esc(t('retry_badge')) + ' ×' + Number(e.retry_count) + '</span>'
      : ''
  }
  return ['retry', 'stalled', 'blocked']
    .filter(function (k) { return Number(marks[k]) > 0 })
    .map(function (k) {
      return ' <span class="isk-retry-badge">↻ ' + esc(traceKindLabel(k)) + ' ×' + Number(marks[k]) + '</span>'
    })
    .join('')
}
function currentRepo() {
  const a = app()
  return a && a.currentRepo ? a.currentRepo() : null
}
// 事件时间友好格式（与老 _fmtEventTime 等价）
function fmtEventTime(utcStr) {
  if (!utcStr) return ''
  const local = fmtLocal(utcStr)
  if (!local) return utcStr
  const d = new Date(local.replace(' ', 'T'))
  if (isNaN(d.getTime())) return local
  let diff = Date.now() - d.getTime()
  if (diff < 0) diff = 0
  const mins = Math.floor(diff / 60000)
  if (mins < 1) return td('time_just_now')
  if (mins < 60) return td('time_minutes_ago', { n: mins })
  const hours = Math.floor(mins / 60)
  if (hours < 24) return td('time_hours_ago', { n: hours })
  const pad = (n) => String(n).padStart(2, '0')
  return (
    pad(d.getMonth() + 1) +
    '-' +
    pad(d.getDate()) +
    ' ' +
    pad(d.getHours()) +
    ':' +
    pad(d.getMinutes())
  )
}
function formatSize(bytes) {
  if (bytes < 1024) return bytes + 'B'
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + 'KB'
  return (bytes / 1024 / 1024).toFixed(1) + 'MB'
}

// ═══════════ 排序偏好（localStorage per-repo，Issue #42） ═══════════
function sortPrefKey() {
  const repo = currentRepo()
  return 'task_sort_' + (repo ? repo.fullName : 'all')
}
function loadSortPref() {
  try {
    const saved = JSON.parse(G.localStorage.getItem(sortPrefKey()) || '{}')
    if (saved.order === 'asc' || saved.order === 'desc') sortOrder.value = saved.order
  } catch (e) {
    /* ignore */
  }
}
function saveSortPref() {
  try {
    G.localStorage.setItem(sortPrefKey(), JSON.stringify({ order: sortOrder.value, mode: 'time' }))
  } catch (e) {
    /* ignore */
  }
}
function toggleSort() {
  sortOrder.value = sortOrder.value === 'desc' ? 'asc' : 'desc'
  saveSortPref()
  page.value = 1
  loadTasks()
}

// ═══════════ 状态映射（与老 _mapStatusL/_mapStatus 等价） ═══════════
function mapStatusL(tk) {
  if (tk.status === 'cancelled') return 'cancelled'
  if (tk.status === 'failed') return 'failed'
  // Issue #6789：失败已全部处置的 PR 用独立状态，落在完成列但文案显示「已处置」。
  if (tk.status === 'disposed') return 'done'
  if (tk.status === 'completed' || tk.stage === 'done') return 'done'
  if (tk.status === 'pending_review' || tk.stage === 'pending_review') return 'pending_review'
  if (tk.status === 'awaiting_input') return 'awaiting_input'
  if (ROLES.includes(toRole(tk.stage))) return 'in_progress'
  if (tk.status === 'processing') return 'in_progress'
  return 'pending'
}
// Issue #4234：统一状态词表（单一事实来源）。每个视图状态在这里集中定义：
//   api      → 看板列游标 / statuses= 筛选下发的服务端原始 status 集（行为不变：pending=active、in_progress=active,processing）
//   labelKey → 列头、卡片、详情共用的展示名词条键（列名与卡片名从此同源，杜绝两套口径）
//   fallback → 词条缺失时的兜底文案；strip=true 的词条过 stripTag（与旧 STATUS_LABELS 行为一致）
const STATUS_VIEW_MAP = {
  pending: { api: ['active'], labelKey: 'status.tag_pending', fallback: '待处理', strip: true },
  in_progress: { api: ['active', 'processing'], labelKey: 'status.tag_processing', fallback: '处理中', strip: true },
  awaiting_input: { api: ['awaiting_input'], labelKey: 'status.tag_awaiting_input', fallback: '待澄清' },
  pending_review: { api: ['pending_review'], labelKey: 'status.tag_pending_review', fallback: '待审核' },
  done: { api: ['completed', 'disposed'], labelKey: 'status.tag_completed', fallback: '已完成', strip: true },
  cancelled: { api: ['cancelled'], labelKey: 'status.tag_cancelled', fallback: '已取消' },
  failed: { api: ['failed'], labelKey: 'status.tag_failed', fallback: '失败待处置' },
}
function viewStatusLabel(k) {
  const v = STATUS_VIEW_MAP[k]
  if (!v) return ''
  const raw = t(v.labelKey) || v.fallback
  return v.strip ? stripTag(raw) : raw
}
// Issue #4234：列游标 / statuses= 筛选的下发口径改由 STATUS_VIEW_MAP 派生（原字面量搬移，值不变）
const TASK_STATUS_TO_API = Object.fromEntries(
  Object.entries(STATUS_VIEW_MAP).map(([k, v]) => [k, v.api])
)
function stripTag(v) {
  return String(v || '').replace(/<[^>]*>/g, '')
}
// 列头文案（看板列名、状态筛选选项、卡片/详情状态点共用）同样从 STATUS_VIEW_MAP 派生
const STATUS_LABELS = computed(() => {
  const out = {}
  Object.keys(STATUS_VIEW_MAP).forEach((k) => {
    out[k] = viewStatusLabel(k)
  })
  return out
})
// #4234 状态色走主题语义 token（QA Medium：原硬编码 hex 不随暗色主题适配）：
// 进行中=accent、待输入=橙、待审核/完成=绿、未开始/已取消=次级文本色。

const STAGE_LABELS = computed(() => ({
  vod: 'Aligner',
  issue: 'Planner',
  coding: 'Generator',
  qa: 'Validator',
  sre: 'Releaser',
  pending_review: t('status.tag_pending_review') || '待审核',
  done: t('status.tag_completed') || '已完成',
  created: '—',
  '': '—',
}))
// 阶段标签色同走语义 token：vod=粉、issue=红、coding=accent、qa=紫、sre=橙、
// 待审核/完成=绿。
const STAGE_COLORS = {
  vod: 'var(--pk)',
  issue: 'var(--r)',
  coding: 'var(--a)',
  qa: 'var(--pu)',
  sre: 'var(--or)',
  pending_review: 'var(--g)',
  done: 'var(--g)',
  '': 'var(--t3)',
}
// Issue #4238：卡片终态判定单点（completed/cancelled/failed 均不可再走确认完成/管理员确认）。
function isTerminal(status) {
  return status === 'completed' || status === 'cancelled' || status === 'failed' || status === 'disposed'
}
function statusInfo(tk) {
  const ms = mapStatusL(tk)
  const m = {
    pending: { ic: '#', cls: 'tsk-tag-p', rIc: 'tsk-ic-p' },
    in_progress: { ic: '⏳', cls: 'tsk-tag-pr', rIc: 'tsk-ic-pr' },
    awaiting_input: { ic: '?', cls: 'tsk-tag-pr', rIc: 'tsk-ic-pr' },
    pending_review: { ic: '◉', cls: 'tsk-tag-pr', rIc: 'tsk-ic-pr' },
    done: { ic: '✓', cls: 'tsk-tag-d', rIc: 'tsk-ic-d' },
    cancelled: { ic: '✕', cls: 'tsk-tag-d', rIc: 'tsk-ic-d' },
    // Issue #4238：失败待处置用独立失败样式，不再复用完成/取消的绿色完成态。
    failed: { ic: '!', cls: 'tsk-tag-f', rIc: 'tsk-ic-f' },
  }
  const c = m[ms] || m.pending
  // Issue #4234：卡片状态点文案与列头同源（STATUS_VIEW_MAP），列「处理中」卡「待处理」不再出现
  // Issue #6789：「已处置」与「已完成」分开呈现，读感不混同 QA 通过。
  // key 供列表状态取看板那套语义色（--isk-status-*），两处不再各写一份色值
  const disposed = tk.status === 'disposed'
  return {
    ic: disposed ? '⊘' : c.ic,
    cls: disposed ? 'tag-muted' : c.cls,
    rIc: disposed ? 'rIc-muted' : c.rIc,
    key: ms,
    text: disposed ? td('pr_intervention.disposed_status') : viewStatusLabel(ms) || viewStatusLabel('pending'),
  }
}

// ═══════════ 过滤/分页 ═══════════
const tasksById = computed(() => {
  const m = {}
  tasks.value.forEach((tk) => {
    m[tk.id] = tk
  })
  return m
})
// 同步到 window（与老代码 window._tasksById 契约一致，跨模块引用）
watch(
  tasksById,
  function (m) {
    G.window._tasksById = m
  },
  { immediate: true }
)
const filtered = computed(() => {
  let list = tasks.value
  if (filterStatuses.value.length > 0) {
    list = list.filter((tk) => filterStatuses.value.includes(mapStatusL(tk)))
  }
  if (filterAssignees.value.length > 0) {
    // Issue #805：值域改为创建人（cardOwner），与后端 creators= 过滤同口径
    list = list.filter((tk) => filterAssignees.value.includes(cardOwner(tk)))
  }
  if (filterScene.value) {
    list = list.filter((tk) => String(tk.scene_id || '') === filterScene.value)
  }
  if (query.value) {
    const q = query.value.toLowerCase().trim()
    if (q) {
      list = list.filter((tk) => {
        const haystack = [
          String(tk.id || ''),
          tk.title || '',
          tk.task_description || '',
          String(tk.issue_number || ''),
          tk.repo_key || '',
          tk.assignee || '',
          tk.creator || '',
          tk.scene_name || '',
          tk.status || '',
          tk.repo_display || '',
        ]
          .join(' ')
          .toLowerCase()
        return haystack.includes(q)
      })
    }
  }
  return list
})
// Issue #926：分页模式判定
// - 列表分屏：「仓库全部」+ 列表视图（服务端 per_page 滚动追加）
// - 看板按列分屏：「仓库全部」+ 看板视图（每列一条游标，各拉各的）
// 「我的需求」条数有限，保持全量拉取 + 客户端分页（与老口径一致）
function repoOf() {
  return currentRepo()
}
// 列表分屏：mine 同样分页（N2-①：此前只认 repo_all → mine 列表第 2 屏不可达）
const serverPagedView = computed(() => taskView.value === 'list' && !!repoOf())
// 看板按列分页：仓库全部 / 我的需求 一视同仁（mine 也走列游标，各自一页懒加载）
const boardPagedView = computed(() => taskView.value === 'board' && !!repoOf())
// total 缺省（q 模式省 COUNT）时按 has_more 推下一页是否存在；其余按精确条数算页数
const totalPages = computed(() => {
  if (serverPagedView.value) {
    if (tasksTotal.value !== null) return Math.max(1, Math.ceil(tasksTotal.value / pageSize.value))
    return Math.max(1, tasksHasMore.value ? page.value + 1 : page.value)
  }
  return Math.max(1, Math.ceil(filtered.value.length / pageSize.value))
})
const pageRows = computed(() => {
  if (serverPagedView.value) return filtered.value // 服务端已按页返回，本地不再切页
  const s = (page.value - 1) * pageSize.value
  return filtered.value.slice(s, s + pageSize.value)
})
const pagerTotal = computed(() => {
  if (serverPagedView.value && tasksTotal.value === null) {
    return (page.value - 1) * pageSize.value + tasks.value.length
  }
  return serverPagedView.value ? Number(tasksTotal.value || 0) : filtered.value.length
})
const pagerVisible = computed(() => pagerTotal.value > 0 || pageRows.value.length > 0)
// 页码：不超过 7 页全展开，否则保留首页/末页/当前页及相邻页，缺口用省略号
const pageNums = computed(() => {
  const tp = totalPages.value
  if (tp <= 7) return Array.from({ length: tp }, (_, i) => i + 1)
  const wanted = new Set([1, tp, page.value, page.value - 1, page.value + 1])
  const sorted = [...wanted].filter((n) => n >= 1 && n <= tp).sort((a, b) => a - b)
  const out = []
  sorted.forEach((n, i) => {
    if (i > 0 && n - sorted[i - 1] > 1) out.push('…')
    out.push(n)
  })
  return out
})
watch(page, function (p) {
  gotoDraft.value = String(p)
})
const statusOpts = computed(() => [
  { k: 'pending', lbl: STATUS_LABELS.value.pending },
  { k: 'in_progress', lbl: STATUS_LABELS.value.in_progress },
  { k: 'failed', lbl: STATUS_LABELS.value.failed },
  { k: 'pending_review', lbl: STATUS_LABELS.value.pending_review },
  { k: 'done', lbl: STATUS_LABELS.value.done },
  { k: 'cancelled', lbl: STATUS_LABELS.value.cancelled },
])
const assignees = computed(() =>
  [...new Set(tasks.value.map((tk) => cardOwner(tk)).filter(Boolean))].sort()
)
// Issue #6832：筛选条件按仓库持久化（与排序 task_sort_* 同风格）。
// 创建人选项来自已加载任务，首屏请求前拿不到，所以把选项快照随筛选一起落盘，
// 恢复时据此校验创建人是否仍在该仓库出现；失效项丢弃，避免恢复出一个空看板。
const FILTER_PREF_PREFIX = 'task_filter_'
let filterCreators = new Set()
// 恢复出的创建人需在首屏数据到齐后对账一次：快照只增不减，只能证明「历史上出现过」。
let reconcilePending = false
function filterPrefKey() {
  const repo = currentRepo()
  return FILTER_PREF_PREFIX + (repo ? repo.fullName : 'all')
}
function loadFilters() {
  try {
    const saved = JSON.parse(G.localStorage.getItem(filterPrefKey()) || '{}')
    const knownStatuses = new Set(statusOpts.value.map((o) => o.k))
    filterCreators = new Set(
      Array.isArray(saved.creators)
        ? saved.creators.filter((c) => typeof c === 'string' && c)
        : []
    )
    filterStatuses.value = Array.isArray(saved.statuses)
      ? [...new Set(saved.statuses.filter((k) => knownStatuses.has(k)))]
      : []
    filterAssignees.value = Array.isArray(saved.assignees)
      ? [
          ...new Set(
            saved.assignees.filter(
              (a) => typeof a === 'string' && a && filterCreators.has(a)
            )
          ),
        ]
      : []
  } catch (e) {
    /* localStorage 不可用/内容损坏 → 保持空筛选，不阻断主流程 */
  }
  reconcilePending = filterAssignees.value.length > 0
}
function saveFilters() {
  // 创建人选项只增不减：当前选项受筛选影响，历史值仍需留在快照里参与下次校验
  assignees.value.forEach((a) => filterCreators.add(a))
  try {
    G.localStorage.setItem(
      filterPrefKey(),
      JSON.stringify({
        statuses: filterStatuses.value.slice(),
        assignees: filterAssignees.value.slice(),
        creators: [...filterCreators],
      })
    )
  } catch (e) {
    /* ignore */
  }
}
// Issue #6832：快照只增不减，恢复校验只能证明创建人「历史上出现过」。仓库里已消失的
// 创建人仍会通过校验，creators= 返回空即空看板。首屏数据到齐后丢弃结果中不存在的
// 已恢复创建人并重拉一次，避免恢复出空看板。
function reconcileRestoredFilters() {
  if (!reconcilePending) return
  reconcilePending = false
  if (!filterAssignees.value.length) return
  const present = new Set(tasks.value.map((tk) => cardOwner(tk)).filter(Boolean))
  const kept = filterAssignees.value.filter((a) => present.has(a))
  if (kept.length === filterAssignees.value.length) return
  filterAssignees.value = kept
  saveFilters()
  page.value = 1
  resetAndLoad()
}
const filterSummary = computed(() => {
  const parts = []
  if (filterStatuses.value.length) {
    parts.push(
      t('filter_status') +
        ' ' +
        filterStatuses.value.map((k) => STATUS_LABELS.value[k] || k).join(' / ')
    )
  }
  if (filterAssignees.value.length) {
    parts.push(t('filter_creator') + ' ' + filterAssignees.value.join(' / '))
  }
  if (filterScene.value) {
    const scene = sceneOptions.value.find((s) => String(s.id) === String(filterScene.value))
    parts.push(t('filter_scene') + (scene ? ' ' + scene.name : ''))
  }
  return parts.length ? t('filter_summary', { text: parts.join(' · ') }) : ''
})
// Issue #6843：选项来自服务端全量去重集，不从已加载 issue 行反推；本地只做搜索收窄。
const sceneOptionRows = computed(() => {
  const needle = sceneQuery.value.trim().toLowerCase()
  const rows = sceneOptions.value.filter((s) => s && s.id)
  if (!needle) return rows
  return rows.filter((s) => String(s.name || '').toLowerCase().includes(needle))
})
const filterActive = computed(
  () =>
    filterStatuses.value.length > 0 ||
    filterAssignees.value.length > 0 ||
    !!filterScene.value
)
const searchEmpty = computed(() => filterActive.value || !!query.value.trim())
function clearEmptyState() {
  if (query.value || queryDraft.value) {
    query.value = ''
    queryDraft.value = ''
    if (!filterActive.value) {
      page.value = 1
      resetAndLoad()
      return
    }
  }
  clearAllFilters()
}
function countStatus(k) {
  return tasks.value.filter((tk) => mapStatusL(tk) === k).length
}
function countAssignee(a) {
  return tasks.value.filter((tk) => cardOwner(tk) === a).length
}
function countScene(id) {
  return tasks.value.filter((tk) => String(tk.scene_id || '') === String(id)).length
}
function toggleFilterScene(id) {
  filterScene.value = filterScene.value === id ? '' : id
  page.value = 1
  // 场景过滤由服务端 scene_id= 下发，避免只对已加载分页做本地过滤而漏卡
  if (repoOf()) resetAndLoad()
  else loadTasks()
}
function clearSceneFilter() {
  filterScene.value = ''
  page.value = 1
  if (repoOf()) resetAndLoad()
}
// 场景选项随列表响应下发（服务端按仓库关联场景全量去重）；换仓库时清空旧选项与选中项，
// 避免同名场景在另一个仓库被误用。
function syncSceneOptions(list) {
  const repo = repoOf()
  const key = repo ? repo.repoKey || repo.fullName || '' : ''
  if (key !== sceneOptionsRepo) {
    sceneOptionsRepo = key
    sceneOptions.value = []
    filterScene.value = ''
    sceneQuery.value = ''
  }
  if (Array.isArray(list)) sceneOptions.value = list
}
function toggleFilterStatus(k) {
  const i = filterStatuses.value.indexOf(k)
  if (i >= 0) filterStatuses.value.splice(i, 1)
  else filterStatuses.value.push(k)
  saveFilters()
  page.value = 1
  // 状态筛选映射 statuses= 走服务端过滤；分页后本地只作用于当前页，须重置从第 1 页重拉
  resetAndLoad()
}
function toggleFilterAssignee(a) {
  const i = filterAssignees.value.indexOf(a)
  if (i >= 0) filterAssignees.value.splice(i, 1)
  else filterAssignees.value.push(a)
  saveFilters()
  page.value = 1
  resetAndLoad() // 创建人过滤走后端参数
}
function clearAssigneeFilter() {
  filterAssignees.value = []
  saveFilters()
  page.value = 1
  resetAndLoad()
}
function clearStatusFilter() {
  filterStatuses.value = []
  saveFilters()
  page.value = 1
  resetAndLoad()
}
function clearAllFilters() {
  filterStatuses.value = []
  filterAssignees.value = []
  filterScene.value = ''
  sceneQuery.value = ''
  saveFilters()
  page.value = 1
  resetAndLoad()
}
function switchTaskView(k) {
  taskView.value = k
  page.value = 1
  // 板↔列表切换 → 分页链路从头拉（列表按页请求，看板走列游标）
  resetAndLoad()
}
function scrollListTop() {
  const el = listScrollEl.value
  if (el) el.scrollTop = 0
}
function changePage(n) {
  const target = Math.min(Math.max(1, Math.floor(Number(n) || 1)), totalPages.value)
  if (target === page.value) {
    gotoDraft.value = String(page.value)
    return
  }
  page.value = target
  scrollListTop()
  if (serverPagedView.value) loadTasks()
}
function goToPage(n) {
  changePage(n)
}
function prevPage() {
  if (page.value > 1) changePage(page.value - 1)
}
function nextPage() {
  if (page.value < totalPages.value) changePage(page.value + 1)
}
function applyGoto() {
  const digits = String(gotoDraft.value == null ? '' : gotoDraft.value).replace(/\D/g, '')
  if (!digits) {
    gotoDraft.value = String(page.value)
    return
  }
  changePage(parseInt(digits, 10))
}
function onPageSizeChange(ev) {
  const size = Number(ev.target.value)
  if (!PAGE_SIZES.includes(size) || size === pageSize.value) return
  pageSize.value = size
  page.value = 1
  scrollListTop()
  resetAndLoad()
}
function applySearch() {
  query.value = queryDraft.value
  page.value = 1
  // 分屏列表带 q= 走服务端搜索
  if (serverPagedView.value) resetAndLoad()
}
function switchViewMode(mode) {
  if (viewMode.value === mode) return
  viewMode.value = mode
  saveViewMode(mode) // Issue #1740：记住上次视图模式
  page.value = 1
  // Issue #6832：视图切换保留筛选口径（筛选按仓库持久化，不随视图切换清空）
  // Issue #6843：场景选项随仓库/视图取数刷新，切换视图时清掉选择避免沿用另一视图的取值域
  filterScene.value = ''
  sceneQuery.value = ''
  resetAndLoad()
  loadTasks()
}

// ═══════════ 看板 ═══════════
const boardCols = computed(() => [
  { k: 'pending', lbl: STATUS_LABELS.value.pending },
  { k: 'in_progress', lbl: STATUS_LABELS.value.in_progress },
  { k: 'failed', lbl: STATUS_LABELS.value.failed },
  { k: 'awaiting_input', lbl: STATUS_LABELS.value.awaiting_input },
  { k: 'pending_review', lbl: STATUS_LABELS.value.pending_review },
  { k: 'done', lbl: STATUS_LABELS.value.done },
  { k: 'cancelled', lbl: STATUS_LABELS.value.cancelled },
])
const boardGrouped = computed(() => {
  const grouped = {}
  boardCols.value.forEach((c) => {
    grouped[c.k] = []
  })
  filtered.value.forEach((tk) => {
    grouped[mapStatusL(tk)].push(tk)
  })
  return grouped
})

// ═══════════ Issue #1077-F：看板按列独立分页 ═══════════
// 每列一条游标，首屏 30 条；列内触底只拉该列下一页（不靠整页哨兵）。
// 约束：服务端只能按 issue.status 过滤，而看板列是 status+stage 的派生映射，
// 所以「待处理」「进行中」共享同一游标（statuses=active,processing），
// 行最终落哪一列仍由 mapStatusL 决定（同一行不会重复渲染）。
const BOARD_CURSOR_OF_COL = {
  pending: 'active_flow',
  in_progress: 'active_flow',
  awaiting_input: 'awaiting_input',
  pending_review: 'pending_review',
  done: 'done',
  cancelled: 'cancelled',
  failed: 'failed',
}
// Issue #4234：游标 statuses 口径同样由 STATUS_VIEW_MAP 派生（待处理+进行中共用一条
// active_flow 游标 = 两列 api 集合并集，值仍为 'active,processing'，行为不变）
const BOARD_CURSOR_STATUSES = {
  active_flow: [...new Set([...TASK_STATUS_TO_API.pending, ...TASK_STATUS_TO_API.in_progress])].join(','),
  awaiting_input: TASK_STATUS_TO_API.awaiting_input.join(','),
  pending_review: TASK_STATUS_TO_API.pending_review.join(','),
  done: TASK_STATUS_TO_API.done.join(','),
  cancelled: TASK_STATUS_TO_API.cancelled.join(','),
  failed: TASK_STATUS_TO_API.failed.join(','),
}
const colCursor = reactive({}) // cursor -> {page, hasMore, loading, total, seq}
// Issue #2649：整刷回合化（旧前端 issues.js 的语义等价迁移）
const boardEpoch = ref(0) // 全局回合序号：reset 自增，旧 epoch 的在途响应一律丢弃
const boardRound = shallowRef(null) // 进行中的整刷回合（createBoardRound 产出）。必须 shallowRef：ref 会把 round 深度 reactive 化 → round !== boardRound.value 恒成立 → commitBoardRound 永早退、boardRound 永不清空 → 列内翻页(滚动/点击)全被 boardRound 守卫拦死（#2649 粘合层缺陷，浏览器内实测 identity=false）
const boardRefreshFailed = ref(false) // 软失败态：保留旧帧 + 可重试提示
const boardFrameId = ref('') // 帧身份：只有身份变化才允许清空旧帧
function boardFrameIdNow() {
  const repo = repoOf()
  const repoKey = repo
    ? repo.repoKey || repo.fullName || (repo.owner || '') + '/' + (repo.name || '')
    : ''
  return boardFrameKey([
    repoKey,
    viewMode.value,
    sortOrder.value,
    query.value || '',
    (filterStatuses.value || []).join(','),
    (filterAssignees.value || []).join(','),
  ])
}
function resetBoardCursors() {
  boardEpoch.value += 1 // 乱序保护：旧 epoch 的响应不得回填新回合
  Object.keys(BOARD_CURSOR_STATUSES).forEach((k) => {
    colCursor[k] = { page: 1, hasMore: true, loading: false, total: null, seq: 0 }
  })
  // 同身份（如确认完成同仓刷新）保留旧帧到回合 commit 原子替换，消除中间态空板；
  // 身份变化（切仓/切视图/切搜索/切筛选）才清空，避免 A 仓卡片被当旧帧长期展示。
  const fk = boardFrameIdNow()
  if (fk !== boardFrameId.value) {
    boardFrameId.value = fk
    tasks.value = []
    G.window._tasksById = {}
  }
  page.value = 1
  gotoDraft.value = '1'
  tasksHasMore.value = false
  tasksTotal.value = null
  boardRefreshFailed.value = false // 新回合开始即清软失败态（重试也走这条链路）
}
resetBoardCursors() // 先建空游标：看板分屏关闭时模板也能安全读取
// Issue #6879：仓库上下文变化时一次性作废旧仓库的全部查询与展示状态。
// 在途请求靠请求序号 / 看板 epoch 丢弃，无需等待；
function resetRepoScopedState(nextRepoKey) {
  repoScopeKey.value = String(nextRepoKey || '')
  taskReqSeq += 1
  dispatchReqSeq += 1
  tasksLoading.value = false
  dispatchLoading.value = false
  dispatchPersonal.value = false
  dispatchEligible.value = false
  dispatchDetails.value = []
  tasks.value = []
  detailView.value = null
  G.window._tasksById = {}
  pipeline.data = null
  pipeline.frame = null
  pipeline.taskId = null
  attachments.state = 'idle'
  attachments.list = []
  prQaHtml.value = ''
  page.value = 1
  query.value = ''
  queryDraft.value = ''
  filterStatuses.value = []
  filterAssignees.value = []
  filterScene.value = ''
  sceneQuery.value = ''
  sceneOptions.value = []
  sceneOptionsRepo = ''
  // 「仓库全部」不是跨仓范围：换仓即回到当前仓库默认范围，并持久化到新仓库名下，
  // 否则返回原仓时 loadViewMode 仍会读回 repo_all（重置只活在内存里）。
  viewMode.value = 'mine'
  saveViewMode(viewMode.value)
  resetBoardCursors()
}
function syncRepoContext() {
  const next = currentRepoKey()
  if (next === repoScopeKey.value) return false
  resetRepoScopedState(next)
  return true
}
function boardCursorOf(colKey) {
  return colCursor[BOARD_CURSOR_OF_COL[colKey]] || { page: 1, hasMore: false, loading: false }
}
function mergeBoardItems(items) {
  const repoKey = currentRepoKey()
  const byId = {}
  // 先剔除不属于当前仓库的残留行：轮询/切仓交错时旧行不得留在新仓库看板上。
  tasks.value = scopeTasks(tasks.value, repoKey)
  tasks.value.forEach((t) => {
    byId[t.id] = t
  })
  scopeTasks(items, repoKey).forEach((t) => {
    if (byId[t.id]) Object.assign(byId[t.id], t)
    else tasks.value.push(t)
  })
  if (detailView.value) {
    const upd = tasks.value.find((t) => t.id === detailView.value.id)
    if (upd) detailView.value = upd
  }
}
// 取某游标的一页（merge=true 只刷新第 1 屏用于轮询对账；round=整刷回合，先缓冲后原子提交）
function boardFetch(key, opts) {
  if (syncRepoContext()) return Promise.resolve()
  const repo = repoOf()
  const repoKey = repo ? repoKeyOf(repo) : ''
  const cur = colCursor[key]
  if (!repo || !cur) return Promise.resolve()
  const merge = !!(opts && opts.merge)
  const round = (opts && opts.round) || null
  // Issue #3734：会话已失效时整轮短路（把每轮 5 条 401 压到 1 条），回合照常收敛。
  if (sessionExpired.value) {
    if (round) abandonBoardRound(round)
    return Promise.resolve()
  }
  const epoch = boardEpoch.value // Issue #2649：捕获回合序号，reset 后过期响应整体丢弃
  if (cur.loading) {
    // Issue #2649（QA 第 2 轮）：列在途时本次取数跳过，但回合必须收敛——否则
    // pending 永不归零，boardRound 长期非空会静默挡住列内翻页且不提示。按 keep
    // 处理：保留旧帧 + 可重试软横幅。
    if (round) {
      round.failed = true
      round.error = new Error('column still loading: ' + key)
      if (settleBoardRound(round)) commitBoardRound(round)
    }
    return Promise.resolve()
  }
  // Issue #2649：回合在途时暂停列内滚动追加，防回合提交后跳页
  if (!merge && !round && boardRound.value) return Promise.resolve()
  if (!merge && !round && !cur.hasMore) return Promise.resolve()
  cur.loading = true
  const seq = ++cur.seq
  const page = merge ? 1 : cur.page
  // URL 按 viewMode 分支：仓库全部→仓库列表；我的需求→mine（statuses 下推同口径）
  const baseMine =
    viewMode.value === 'mine'
      ? '/issues/mine?status=&repo_key=' + encodeURIComponent(repo.repoKey || (repo.owner + '/' + repo.name))
      : '/issues/' + repo.owner + '/' + repo.name + '?status='
  let url =
    baseMine +
    '&sort_order=' +
    sortOrder.value +
    '&mode=time&per_page=' +
    SERVER_PAGE +
    '&page=' +
    page +
    '&statuses=' +
    encodeURIComponent(BOARD_CURSOR_STATUSES[key])
  if (query.value) url += '&q=' + encodeURIComponent(query.value)
  if (filterAssignees.value.length)
    url += '&creators=' + encodeURIComponent(filterAssignees.value.join(','))
  if (filterScene.value) url += '&scene_id=' + encodeURIComponent(filterScene.value)
  return API()
    .get(url)
    .then(function (d) {
      if (epoch !== boardEpoch.value) return // Issue #2649：过期回合（then 侧丢弃）
      if (seq !== cur.seq) return // 已被本列更新的请求取代
      if (repoKey !== currentRepoKey()) {
        // 在途期间仓库已切换：本响应属于旧仓库，丢弃并让组件按新仓库重建。
        syncRepoContext()
        return
      }
      cur.loading = false
      notePollSuccess() // Issue #3734：任一列成功即复位失败计数与 30s 节奏
      syncSceneOptions(d.scene_options)
      const items = scopeTasks(d.issues || d.tasks || [], repoKey)
      // 游标推进：整刷（含渐进）与滚动追加都要推进——否则滚到底永远重拉 page=1
      if (!merge || round) cur.page = page + 1
      cur.hasMore = !!d.has_more
      cur.total = d.total === null || d.total === undefined ? null : d.total
      if (round) {
        // 整刷：先缓冲到回合，收敛后一次提交（无中间态空板）。
        // 首屏例外：无旧帧时列到列渐进上屏——先到的列先渲染，最慢的列
        // 不再阻塞整个看板（每列 header 的 loaded/total 也随本列响应到达）。
        round.items[key] = items
        if (round.progressive && items.length) {
          mergeBoardItems(items)
          loaded.value = true
          loadError.value = ''
        }
        if (settleBoardRound(round)) commitBoardRound(round)
        return
      }
      mergeBoardItems(items)
      loaded.value = true
      loadError.value = ''
    })
    .catch(function (e) {
      if (epoch !== boardEpoch.value) return // 过期回合（catch 侧同样丢弃）
      if (seq !== cur.seq) return
      if (repoKey !== currentRepoKey()) {
        syncRepoContext()
        return
      }
      cur.loading = false
      if (e && e.name === 'AbortError' && e.silent) {
        if (round) abandonBoardRound(round)
        return
      }
      // Issue #3734：401/会话失效 → 收敛回合并立即停轮询（不再等下一个 30s 周期）。
      // 放在 left-view 守卫之前：api.js 先 showLogin 再广播，_currentView 已清空，
      // 若被守卫拦掉就看板不会进入失效态（横幅丢失）。
      if (isAuthError(e) || sessionExpired.value) {
        if (round) abandonBoardRound(round)
        markSessionExpired()
        return
      }
      if (G.window._currentView !== 'tasks') {
        if (round) abandonBoardRound(round)
        return
      }
      notePollFailure(e) // Issue #3734：非 401 连续失败达 3 次 → 降频 60s
      if (round) {
        round.failed = true
        round.error = e
        if (settleBoardRound(round)) commitBoardRound(round)
        return
      }
      loadError.value = t('load_failed', { msg: e.message })
      loaded.value = true
    })
}
// ── 接管会话（Issue #2346 的前端状态面）──
// 正式界面不建运维面板：任务卡/详情只打一枚「接管中」药丸（谁、在哪台机器），
// 点它就是结束接管（abort；只停本节点，不重派）。
const takeovers = ref({})
function loadTakeovers() {
  const repo = currentRepo()
  const key =
    repo && (repo.repoKey || (repo.owner && repo.name ? repo.owner + '/' + repo.name : ''))
  if (!key) {
    takeovers.value = {}
    return
  }
  G.API.get('/takeover/sessions?repo_key=' + encodeURIComponent(key) + '&status=active&limit=50')
    .then(function (d) {
      const map = {}
      ;((d && d.sessions) || []).forEach(function (s) {
        const k = String(s.issue_id || '').replace('#', '')
        if (k) map[k] = s
      })
      takeovers.value = map
    })
    .catch(function () {
      takeovers.value = {}
    })
}
function takeoverOf(tk) {
  if (!tk || !tk.issue_number) return null
  return takeovers.value[String(tk.issue_number)] || null
}
function takeoverTitle(tk) {
  const s = takeoverOf(tk)
  if (!s) return ''
  return [s.username, s.host, s.agent_type].filter(Boolean).join(' · ')
}
function abortTakeover(tk) {
  const s = takeoverOf(tk)
  if (!s) return
  G.app.showConfirm(t('takeover.abort_confirm'), function () {
    G.API.post('/takeover/sessions/' + s.id + '/abort', { reason: 'aborted from task board' })
      .then(function () {
        G.app.showToast(t('takeover.abort_done'))
        loadTakeovers()
      })
      .catch(function (e) {
        G.app.showToast((e && e.message) || t('takeover.abort_failed'))
      })
  })
}
function loadBoardAll(opts) {
  // Issue #2649：整刷回合——列数即 pending，全部收敛后一次性原子替换旧帧
  const round =
    opts && opts.round
      ? opts.round
      : opts && opts.merge
        ? null
        : createBoardRound(Object.keys(BOARD_CURSOR_STATUSES))
  // 首屏渐进：无旧帧的整刷，每列到即渲（列头 loaded/total 随各列响应到达）；
  // 有旧帧的刷新保持 #2649 原子替换（无中间态空板）。
  if (round) {
    round.progressive = !tasks.value.length
    boardRound.value = round
  }
  return Promise.all(
    Object.keys(BOARD_CURSOR_STATUSES).map((k) =>
      boardFetch(k, round ? Object.assign({}, opts, { round }) : opts)
    )
  )
}
// Issue #2649：回合收敛点——成功=单次赋值原子替换；失败=保留旧帧 + 可重试软横幅
function commitBoardRound(round) {
  if (round !== boardRound.value) return // 已被更新的整刷取代
  boardRound.value = null
  const decision = decideBoardRound(round, {
    inBoardView: boardPagedView.value && G.window._currentView === 'tasks',
    hasOldFrame: tasks.value.length > 0,
  })
  if (decision.action === 'drop') return
  if (decision.action === 'error') {
    loadError.value = t('load_failed', {
      msg: (round.error && round.error.message) || 'board refresh failed',
    })
    loaded.value = true
    return
  }
  if (decision.action === 'keep') {
    boardRefreshFailed.value = true // 保留旧帧 + 软横幅，不清空看板
    return
  }
  const agg = aggregateBoardTasks(Object.keys(BOARD_CURSOR_STATUSES).map((k) => round.items[k]))
  // Issue #6879：回合缓冲可能跨仓落盘（提交前切仓），提交时再按当前仓库收敛一次。
  tasks.value = agg.list // 原子替换：渲染一帧完成新旧切换
  tasks.value = scopeTasks(tasks.value, currentRepoKey())
  if (detailView.value) {
    const upd = agg.byId[detailView.value.id]
    if (upd) detailView.value = Object.assign(detailView.value, upd)
  }
  loaded.value = true
  loadError.value = ''
  boardRefreshFailed.value = false
  reconcileRestoredFilters()
}
// Issue #2649：导航/切页导致回合作废——不视为刷新失败，收敛后由 commit 直接丢弃
function abandonBoardRound(round) {
  if (!round || round !== boardRound.value) return
  round.aborted = true
  if (settleBoardRound(round)) commitBoardRound(round)
}
function retryBoardRefresh() {
  resetBoardCursors()
  loadBoardAll()
}
// 列内滚到接近底部 → 只加载该列所属游标的下一页
function onBoardScroll(colKey, ev) {
  if (!boardPagedView.value) return
  const el = ev && ev.target
  if (!el) return
  if (el.scrollTop + el.clientHeight >= el.scrollHeight - 48) {
    boardFetch(BOARD_CURSOR_OF_COL[colKey])
  }
}
// 列头计数：单列游标给「已加载/服务端总数」；共享游标（待处理+进行中）只给已加载数，
// 因为一份 total 覆盖两列，直接展示会误导。
function boardColCount(colKey) {
  const loadedN = boardGrouped.value[colKey] ? boardGrouped.value[colKey].length : 0
  if (!boardPagedView.value) return String(loadedN)
  const key = BOARD_CURSOR_OF_COL[colKey]
  const cur = colCursor[key]
  const shared = boardCols.value.filter((c) => BOARD_CURSOR_OF_COL[c.k] === key).length > 1
  if (shared || !cur || cur.total === null || cur.total === undefined) return String(loadedN)
  return loadedN + '/' + cur.total
}

function isRunning(tk) {
  return (
    mapStatusL(tk) === 'in_progress' &&
    tk.is_running &&
    ROLES.includes(toRole(tk.stage || ''))
  )
}
// created 是待处理占位哨兵，需求尚未进入流水线，卡片不展示 Stage 胶囊。
function hasStage(tk) {
  return !!tk.stage && tk.stage !== 'created'
}
function stageLabel(tk) {
  const st = tk.stage || ''
  // 2026-12-28 用户拍板：详情上下文优先显示场景节点的自定义名（display_name），
  // 无自定义名回落固定角色名（Aligner/...）。仅详情卡（有 scene 上下文）走此分支。
  const sameTask = pipeline.data && String(pipeline.taskId) === String(tk.id)
  if (sameTask) {
    const node = (pipeline.data.nodes || []).find(function (n) {
      return (n.tag || n.id) === st
    })
    if (node) {
      const dn = typeof node.display_name === 'string' ? node.display_name.trim() : ''
      if (dn) return dn
    }
  }
  return STAGE_LABELS.value[st] || st || '—'
}
function stageColor(tk) {
  return STAGE_COLORS[tk.stage || ''] || 'var(--t3)'
}
function stageStyle(tk) {
  const c = stageColor(tk)
  return { color: c, background: 'color-mix(in srgb, ' + c + ' 9%, transparent)' }
}
function radarBg(tk) {
  // R-Δ1：token 迁移后不得按位拼 alpha（var(--xx) 拼不上）；改 color-mix 生成半透明档，
  // 明暗主题与 token 同源，雷达扫描在两主题下均可见（同 stageStyle 的既有先例）。
  const c = stageColor(tk)
  return {
    background:
      'conic-gradient(from 0deg, transparent 0deg, ' +
      'color-mix(in srgb, ' + c + ' 10%, transparent) 40deg, transparent 90deg)',
  }
}

// ═══════════ 详情卡 HTML（等价老 _detailHtml，computed 替代手工 DOM patch） ═══════════
const detailTarget = computed(() => detailView.value)
const detailCardHtml = computed(() => {
  const tk = detailTarget.value
  if (!tk || tk.is_pr_event) return ''
  // Issue #4234：详情状态点改走 mapStatusL 派生口径（与看板列/卡片同源）——
  // status=active 且 stage 已在流水线内时不再误显「待处理」
  const ms = mapStatusL(tk)
  const isDone = ms === 'done'
  const isProc = ms === 'in_progress'
  const isCancelled = ms === 'cancelled'
  const isFailed = ms === 'failed'
  const reasonText =
    tk.completed_reason === 'issue_closed'
      ? t('status.reason_issue_closed')
      : tk.completed_reason === 'reassigned'
        ? t('status.reason_reassigned')
        : tk.completed_reason === 'bot_takeover'
          ? t('status.reason_bot_takeover')
          : tk.completed_reason === 'user_cancelled'
            ? t('cancel_task') || '已取消'
            : tk.completed_reason || ''
  const tagText = isCancelled
    ? t('status.tag_cancelled') || '已取消'
    : isFailed
      ? t('status.tag_failed') || '失败待处置'
      : isDone
        ? t('status.detail_completed') + reasonText
        : isProc
          ? t('status.detail_processing')
          : t('status.detail_pending')
  const sceneName = tk.scene_id ? tk.scene_name || tk.scene_id : '—'
  const sceneBadge =
    tk.scene_source === 'vod'
      ? ''
      : tk.scene_id && tk.scene_source === 'repo_default'
        ? ' <span style="font-size:10px;color:var(--t3)">' +
          esc(t('scene_default_badge')) +
          '</span>'
        : ''
  const subtaskBadge = tk.is_subtask_mode
    ? '<span class="tg tg-q" style="font-size:10px">' + esc(t('multi_task_badge')) + '</span>'
    : '<span class="ts t3" style="font-size:10px">' + esc(t('single_task_badge')) + '</span>'
  const parentIssue = tk.parent_issue_number
    ? ' · ' + t('parent_task') + ' #' + tk.parent_issue_number
    : ''
  const issueLink = vcsUrl(tk.repo_key, (tk.is_pr ? '/pull/' : '/issues/') + tk.issue_number)
  const stageC = stageColor(tk)
  // 状态胶囊的底色与字色取自看板同一组 isk-status-* 变量，文案沿用 tagText。
  return `
    <div class="isk-card isk-card-rel">
      <div class="isk-row"><span>${esc(td('detail.status'))}</span><b><span class="tsk-tag isk-status-${ms}">${esc(tagText)}</span></b></div>
      <div class="isk-row"><span>${esc(td('detail.issue_id'))}</span><b>#${tk.id}</b></div>
      <div class="isk-row"><span>${esc(td('detail.assignee'))}</span><b title="${esc(cardOwner(tk))}">${esc(displayPerson(cardOwner(tk), cardOwnerNickname(tk)))}</b></div>
      <div class="isk-row"><span>${tk.is_pr ? 'PR' : 'Issue'}</span><b><a href="${esc(issueLink)}" target="_blank" rel="noopener" class="isk-link">#${tk.issue_number} ↗</a></b></div>
      <div class="isk-row"><span>${esc(td('detail.repo'))}</span><b>${esc(bareRepo(tk.repo_key))}</b></div>
      <div class="isk-row"><span>Stage</span><b><span class="isk-stage" style="color:${stageC};background:color-mix(in srgb, ${stageC} 9%, transparent)">${esc(stageLabel(tk))}</span></b></div>
      <div class="isk-row"><span>${esc(t('pipeline_scene'))}</span><b>${esc(sceneName)}${sceneBadge}</b></div>
      <div class="isk-row"><span>${esc(t('task_mode'))}</span><b>${subtaskBadge}${esc(parentIssue)}</b></div>
      <div class="isk-row"><span>${esc(td('detail.created_at'))}</span><b>${esc(fmtLocal(tk.created_at).substring(0, 16))}</b></div>
      ${tk.completed_at ? `<div class="isk-row"><span>${esc(td('detail.completed_at'))}</span><b>${esc(fmtLocal(tk.completed_at).substring(0, 16))}</b></div>` : ''}
      ${tk.task_description ? `<div class="isk-row isk-row-desc"><span>${esc(td('detail.no_description') || '任务描述')}</span><div class="isk-desc-wrap"><b class="isk-desc">${esc(tk.task_description)}</b><button type="button" class="isk-desc-toggle" data-isk-desc-toggle aria-expanded="false"><span class="isk-desc-toggle-more">${esc(td('detail.expand_desc'))}</span><span class="isk-desc-toggle-less">${esc(td('detail.collapse_desc'))}</span></button></div></div>` : ''}
    </div>`
})

// ═══════════ Agent 节点状态卡（Issue #126 等价） ═══════════
const agentStatusCardHtml = computed(() => {
  const tk = detailTarget.value
  // PR 伪卡片仍不显示该卡（AC：PR 订阅卡无 AGENT 节点概念）
  if (!tk || tk.is_pr_event) return ''
  // Issue #4707：节点集合按本 Issue 实际场景派生——优先消费 pipeline.nodes（与下方
  // 「流水线场景」卡同一批对象，天然按场景配置、任意视图/入口同一详情接口）；
  // pipeline.data 未就绪（刷新在途/首帧）时，用该需求「上一帧」节点集合过滤
  // tk.agent_statuses 兜底；从未成功加载过（无帧）→ 整卡不渲染，绝不回退固定 5 节点
  // （否则 4 节点场景的 SRE 又被画回来）。
  const sameTask = !!pipeline.data && String(pipeline.taskId) === String(tk.id)
  const freshNodes = sameTask ? pipeline.data.nodes || [] : []
  const frameNodes =
    pipeline.frame && String(pipeline.frame.taskId) === String(tk.id)
      ? pipeline.frame.nodes || []
      : []
  let statuses = []
  if (freshNodes.length) statuses = rowsFromNodes(freshNodes)
  else if (frameNodes.length) statuses = rowsFromStatuses(frameNodes, tk.agent_statuses)
  if (!statuses.length) return ''
  const sm = {
    pending: {
      color: 'var(--t3)',
      bg: 'var(--chip-bg)',
      icon: '○',
      label: t('agent_status.pending'),
    },
    running: { color: '#3b82f6', bg: '#3b82f6', icon: '●', label: t('agent_status.running') },
    completed: { color: 'var(--g)', bg: 'var(--g)', icon: '✓', label: t('agent_status.completed') },
    failed: { color: '#ef4444', bg: '#ef4444', icon: '✕', label: t('agent_status.failed') },
    cancelled: {
      color: 'var(--t3)',
      bg: 'var(--chip-bg)',
      icon: '⊘',
      label: t('agent_status.cancelled'),
    },
    skipped: {
      color: 'var(--t3)',
      bg: 'var(--chip-bg)',
      icon: '–',
      label: t('agent_status.skipped'),
    },
  }
  let html =
    '<div class="isk-card"><div class="isk-card-tt">' + esc(t('agent_status.title')) + '</div>'
  html += '<div class="isk-nodebar">'
  statuses.forEach(function (s, i) {
    const si = sm[s.status] || sm.pending
    const isRunningS = s.status === 'running'
    const isCompletedS = s.status === 'completed'
    const isFailedS = s.status === 'failed'
    // Pulse via a class: Vue renames @keyframes inside a scoped style block
    // (iskPulse-<hash>) and never rewrites an inline animation name, so an
    // inline `animation:iskPulse ...` silently stops matching and the dot
    // stops breathing.
    const pulseCls = isRunningS ? ' isk-pulse' : ''
    const seq = s.latest_seq
    const clickable = (isRunningS || isCompletedS || isFailedS) && seq
    const clickAttr = clickable ? ` data-isk-jump="${seq}" style="cursor:pointer"` : ''
    html += `<div class="isk-node"${clickAttr}>`
    html += `<div class="isk-node-dot${pulseCls}" style="background:${si.bg}">${si.icon}</div>`
    html += `<span class="isk-node-lbl" style="color:${si.color}">${esc(s.label || s.agent || '')}</span>`
    html += '</div>'
    if (i < statuses.length - 1) {
      const lineCol = isCompletedS ? 'var(--g)' : isFailedS ? '#ef4444' : 'rgba(0,0,0,.1)'
      html += `<div class="isk-node-line" style="background:${lineCol}"></div>`
    }
  })
  html += '</div></div>'
  return html
})

// ═══════════ Issue #539：需求级业务状态 + SRE 验收结论 ═══════════
// 数据来自 GET /issues/{id}/pipeline（review_status / sre_result）。
// 目的：把「节点/事件执行结束」和「需求待人工确认 / 生产发布完成」分开说清，
// 避免用户把节点 completed 误读成需求完成。
const reviewBannerHtml = computed(() => {
  const data = pipelineData()
  const reviewStatus = data.review_status || ''
  const sre = data.sre_result || null
  const rr = (sre && sre.result_ref) || null
  if (reviewStatus !== 'pending_review' && !rr) return ''
  let html = ''
  if (reviewStatus === 'pending_review') {
    html +=
      '<div class="isk-review-banner"><span class="isk-review-ic">◉</span><span><b>' +
      esc(t('status.tag_pending_review')) +
      '</b> — ' +
      esc(td('review_status.pending_review_hint')) +
      '</span></div>'
  }
  if (rr) {
    const tr = (sre && sre.task_ref) || {}
    let body
    if (rr.status === 'available' && rr.summary) {
      body = '<div class="isk-sre-summary">' + esc(String(rr.summary)) + '</div>'
    } else if (rr.status === 'pending') {
      body = '<div class="isk-sre-muted">' + esc(td('review_status.sre_pending')) + '</div>'
    } else {
      body = '<div class="isk-sre-muted">' + esc(td('review_status.sre_unavailable')) + '</div>'
    }
    let trLine = ''
    if (tr.task_id) {
      trLine =
        '<div class="isk-sre-tref">' +
        esc(td('review_status.sre_task_ref')) +
        ': <b>' +
        esc(String(tr.task_id)) +
        '</b>' +
        (tr.task_status ? ' (' + esc(String(tr.task_status)) + ')' : '') +
        '</div>'
    }
    html +=
      '<div class="isk-card"><div class="isk-card-tt">' +
      esc(td('review_status.sre_result_title')) +
      '</div>' +
      body +
      trLine +
      '</div>'
  }
  return html
})

// ═══════════ 流水线卡片 ═══════════
function pipelineData() {
  // Issue #4707：data 若属于别的需求（切换详情时旧帧按「保留旧帧」策略仍在），对本需求视为空，
  // 避免把上一条需求的流水线/节点画到当前卡片上；「保留旧帧」只服务本需求刷新在途/失败。
  const tk = detailTarget.value
  if (tk && pipeline.taskId !== null && String(pipeline.taskId) !== String(tk.id)) return {}
  return pipeline.data || {}
}
const pipelineCardHtml = computed(() => {
  const data = pipelineData()
  const nodes = data.nodes || []
  const events = data.events || []
  if (!nodes.length && !events.length) return ''
  let html = ''
  // 流水线：节点推进状态（整卡可点进流水线页）
  if (nodes.length > 0 || data.failed_node_name) {
    html += '<div class="isk-card">'
    html += '<div class="isk-card-tt" data-isk-noop="1">' + esc(t('pipeline_scene')) + '</div>'
    // Issue #2432：失败节点提示（失败状态 + 失败节点名，不展示失败原因）
    if (data.failed_node_name) {
      html +=
        '<div style="font-size:11px;color:var(--r);background:rgba(255,59,48,.08);' +
        'border-radius:8px;padding:6px 10px;margin-bottom:10px"><b>' +
        esc(tp('status_failed')) +
        '</b> · ' +
        esc(String(data.failed_node_name)) +
        '</div>'
    }
    // 节点进度条
    if (nodes.length > 0) {
      html += '<div class="isk-flowbar">'
      nodes.forEach(function (n, i) {
        const ns = n.node_status
        const isCompleted = ns === 'completed' || ns === 2
        const isCurrent = ns === 'current' || ns === 1
        const isFailed = ns === 'failed' || ns === 3
        // Issue #6539: failed earlier, later stages already advanced.
        const isPassedFail = ns === 'failed_passed' || ns === 6
        const isCancelledN = ns === 'cancelled' || ns === 4
        const isSkipped = ns === 'skipped' || ns === 5
        const col = isCompleted
          ? 'var(--g)'
          : isCurrent
            ? 'var(--a-text)'
            : isFailed
              ? 'var(--r)'
              : isPassedFail
                ? 'var(--chart-warn)'
                : isCancelledN
                  ? 'var(--t3)'
                  : isSkipped
                    ? 'var(--t3)'
                    : 'var(--t3)'
        const bg = isCompleted
          ? 'var(--g)'
          : isCurrent
            ? 'var(--a-text)'
            : isFailed
              ? 'var(--r)'
              : isPassedFail
                ? 'var(--chart-warn)'
                : isCancelledN
                  ? 'var(--t3)'
                  : isSkipped
                    ? 'var(--t3)'
                    : 'var(--chip-bg)'
        // Pulse via a class, for the same reason as the agent-status dots above.
        const pulseCls = isCurrent ? ' isk-pulse' : ''
        const nodeSeq = (n.latest_event && n.latest_event.seq) || ''
        // Issue #566：failed/cancelled 终态节点也可点进事件详情执行重新派发
        const clickable = isCurrent || isCompleted || isFailed || isPassedFail || isCancelledN
        const jumpable = clickable && !!nodeSeq
        const clickAttr = jumpable ? ` data-isk-jump="${nodeSeq}"` : ' data-isk-noop="1"'
        const cursor = jumpable ? ';cursor:pointer' : ''
        const icon = isCompleted
          ? '✓'
          : isFailed
            ? '✕'
            : isPassedFail
              ? '!'
              : isCancelledN
                ? '⊘'
                : isSkipped
                  ? '–'
                  : i + 1
        html += `<div class="isk-fnode"${clickAttr} style="cursor:${jumpable ? 'pointer' : 'default'}">`
        html += `<div class="isk-fdot${pulseCls}" style="background:${bg}">${icon}</div>`
        html += `<span class="isk-flbl" style="color:${col}${cursor}">${esc(nodeDisplayName(n))}`
        if (isPassedFail) {
          html += `<span style="font-size:10px;color:var(--chart-warn);margin-left:4px">${esc(tp('status_failed_passed'))}</span>`
        }
        html += '</span>'
        html += '</div>'
        if (i < nodes.length - 1) {
          const nextNs = nodes[i + 1].node_status
          const nextCompleted = nextNs === 'completed' || nextNs === 2
          const lineCol = nextCompleted || isCompleted ? 'var(--g)' : 'rgba(0,0,0,.1)'
          html += `<div class="isk-fline" style="background:${lineCol}"></div>`
        }
      })
      html += '</div>'
    }
    html += '</div>'
  }
  // 事件历史
  html += '<div class="isk-card">'
  html += '<div class="isk-card-tt">' + esc(t('event_history')) + '</div>'
  html += '<table class="isk-evtable"><thead><tr>'
  html += `<th>${esc(t('ev_col_node'))}</th>`
  html += `<th>${esc(t('ev_col_time'))}</th>`
  html += `<th>${esc(t('ev_col_event'))}</th>`
  html += '</tr></thead><tbody>'
  // 系统留痕行折叠：能定位到原事件的就整条隐藏（信息并到原事件行尾的「已重派」徽标），
  // 原事件不在本次窗口内时降级成一条可跳转到原事件的紧凑行。
  const _visibleSeq = {}
  events.forEach(function (e) {
    if (!isSystemTraceEvent(e)) _visibleSeq[String(e.seq)] = true
  })
  const _rows = []
  events.forEach(function (e) {
    if (isSystemTraceEvent(e)) {
      // 回执（失败/挂起）是用户要读的结论本身，不折叠进原事件（Issue #7421 并集移植）
      if (eventDisplay(e).isReceipt) {
        _rows.push({ e: e, trace: true })
        return
      }
      const origin = e.origin_event_seq ? String(e.origin_event_seq) : ''
      if (origin && _visibleSeq[origin]) return
      _rows.push({ e: e, trace: true })
      return
    }
    _rows.push({ e: e })
  })
  _rows.forEach(function (row) {
    const e = row.e
    const isTrace = !!row.trace
    // Issue #7421：回执行按业务结论着色，不把留痕写入完成的 status 当成功；
    // 非回执行沿用表格原 status 色阶。
    const ds = eventDisplay(e)
    const statusCol = ds.isReceipt ? ds.color : (e.status === 'completed'
        ? 'var(--g)'
        : e.status === 'failed'
          ? '#ef4444'
          : e.status === 'cancelled'
            ? 'var(--t3)'
            : '#3b82f6')
    const statusIcon = ds.isReceipt ? ds.icon : (e.status === 'completed'
        ? '✓'
        : e.status === 'failed'
          ? '✕'
          : e.status === 'cancelled'
            ? '○'
            : '●')
    const isCrossScene =
      e.event_type === 'cross_scene_handoff' || e.event_type === 'assignee_changed'
    const crossIcon = isCrossScene ? '⇄ ' : ''
    const crossBadge =
      isCrossScene && e.scene_id
        ? ' <span class="isk-cross-badge">' + esc(e.scene_id) + '</span>'
        : ''
    const retryBadge = traceBadges(e)
    // 留痕行点击落到它指向的原事件（那里才有引擎与执行日志）；
    // 回执的跳转目标是失败原事件（failed_event_seq）——处置留痕的 failed_event_seq 不是原事件。
    const originSeq = isTrace
      ? (ds.isReceipt ? receiptOriginSeq(e) : Number(e.origin_event_seq) || 0)
      : 0
    const evSeq = originSeq > 0 ? originSeq : e.seq || ''
    const evAttr = evSeq ? ` data-isk-jump="${evSeq}"` : ''
    // 回执按业务结论（receipt_failed/…）显示，不能回落成 trace_kind 的「执行阻塞」
    const typeLabel = isTrace
      ? (ds.isReceipt ? receiptLabel(ds.labelKey) : traceKindLabel(e.trace_kind)) +
        (originSeq > 0 ? ' → #' + originSeq : '')
      : eventNodeLabel(e, nodes)
    html += `<tr class="isk-evtr"${evAttr}>`
    html +=
      '<td class="isk-evt-node">' +
      `<span class="isk-evt-tag" style="color:${statusCol}">${statusIcon} ${crossIcon}${esc(typeLabel)}</span>` +
      crossBadge +
      retryBadge +
      '</td>'
    html += `<td class="isk-evt-time">${esc(fmtEventTime(e.created_at))}</td>`
    html += '<td class="isk-evt-desc">'
    if (e.title) html += `<div class="isk-evt-title">${esc(e.title)}</div>`
    if (e.summary) html += `<div class="isk-evt-sum">${esc(e.summary)}</div>`
    html += '</td></tr>'
  })
  if (_rows.length === 0) {
    html += `<tr><td class="isk-evt-none" colspan="3">${esc(t('ev_no_events'))}</td></tr>`
  }
  html += '</tbody></table></div>'
  return html
})
// 区块保留：首帧在途/失败且没有可续显的旧帧时，Agent 节点状态与事件历史仍以卡片
// 占位（加载/失败/空态），不让两个区块随一次请求失败整体消失。
const detailPipelineError = computed(() => {
  const tk = detailTarget.value
  return (
    !!tk &&
    pipeline.error &&
    pipeline.errorTaskId !== null &&
    String(pipeline.errorTaskId) === String(tk.id)
  )
})
const detailPipelineLoading = computed(() => {
  const tk = detailTarget.value
  return (
    !!tk &&
    pipeline.loading &&
    pipeline.loadingTaskId !== null &&
    String(pipeline.loadingTaskId) === String(tk.id)
  )
})
const agentFallback = computed(() => {
  const tk = detailTarget.value
  if (!tk || tk.is_pr_event || agentStatusCardHtml.value) return ''
  const frameForTask =
    pipeline.frame && String(pipeline.frame.taskId) === String(tk.id)
  if (
    pipeline.loading &&
    pipeline.loadingTaskId !== null &&
    String(pipeline.loadingTaskId) === String(tk.id) &&
    !frameForTask
  ) {
    return 'loading'
  }
  if (detailPipelineError.value && !frameForTask) return 'error'
  return ''
})
const pipelineFallback = computed(() => {
  const tk = detailTarget.value
  if (!tk || tk.is_pr_event || pipelineCardHtml.value) return ''
  if (detailPipelineError.value) return 'error'
  if (
    pipeline.data &&
    pipeline.taskId !== null &&
    String(pipeline.taskId) === String(tk.id)
  ) {
    return 'empty'
  }
  return ''
})
// 流水线卡片内点击：委托分发（v-html 坑，批8同款）
function onPipelineClick(ev) {
  if (ev.target.closest('[data-isk-noop]')) {
    ev.stopPropagation()
    return
  }
  const jump = ev.target.closest('[data-isk-jump]')
  if (jump) {
    ev.stopPropagation()
    jumpToNodeEvent(Number(jump.dataset.iskJump))
  }
}
function jumpToNodeEvent(seq) {
  if (!seq) return
  G.window._taskDetailFromScene = null
  const tk = currentDetailTask()
  G.window._eventFromTask = tk && tk.id ? { taskId: tk.id } : null
  G.window._eventNavFromTask = true
  G.window._taskReturnView = { taskView: taskView.value, viewMode: viewMode.value }
  if (tk && tk.repo_key) setRepoFromKey(tk.repo_key)
  const navOpts = { taskView: taskView.value, viewMode: viewMode.value }
  const issueNum = tk && !tk.is_pr_event && tk.issue_number ? String(tk.issue_number) : ''
  if (issueNum) navOpts.issue = issueNum
  app().nav('event', seq, navOpts)
}
function jumpToPipePage() {
  const tk = currentDetailTask()
  if (!tk) return
  const rk = tk.repo_key || currentRepoKey()
  if (rk) setRepoFromKey(rk)
  const issueNum = tk.issue_number || tk.number || ''
  app().nav('pipe', issueNum ? String(issueNum) : undefined)
}
function setRepoFromKey(repoKeyRaw) {
  const rk = stripRepoPrefix(repoKeyRaw)
  const parts = rk.split('/')
  if (parts.length < 2) return
  G.sessionStorage.setItem(
    'currentRepo',
    JSON.stringify({
      owner: parts[0],
      name: parts[1],
      fullName: parts[0] + '/' + parts[1],
      repoKey: repoKeyRaw,
    })
  )
}
function currentDetailTask() {
  return detailView.value
}

// ═══════════ 任务派发详情（组织需求 → 目标仓库 / 场景 / 子 Issue） ═══════════
const dispatchDetails = ref([])
const dispatchLoading = ref(false)
// Issue #6879：当前需求是否属于可展示派发详情的组织需求（组织归属 + 本仓 issue 编号）。
// 可展示但查不到批次时渲染「暂无派发记录」，不回退上一条/其它仓库批次。
const dispatchEligible = ref(false)
// Issue #4237：当前组织的 is_personal 标记——个人空间下短路派发请求并渲染静态说明
const dispatchPersonal = ref(false)
let dispatchReqSeq = 0
const DISPATCH_STATUS_LABELS = {
  planning: '计划中',
  dispatching: '派发中',
  running: '执行中',
  completed: '已完成',
  partial_failed: '部分失败',
  failed: '失败',
  needs_review: '待审核',
  cancelled: '已取消',
  pending: '待派发',
  creating: '创建中',
}
function dispatchStatusLabel(status) {
  const code = String(status || '')
  const full = 'tasks.dispatch.status_' + code
  const v = G.I18N.t(full)
  return (v && v !== full ? v : DISPATCH_STATUS_LABELS[code]) || (code || '—')
}
function dispatchTaskOrgId(tk) {
  // 只认 Issue 自己的组织归属；不回退 localStorage，避免跨组织同号议题误读批次。
  return tk && tk.org_id ? String(tk.org_id) : ''
}
// profile/orgs 接口的 is_personal 标记缓存（短 TTL，组织切换后重新拉取）
let personalOrgMapPromise = null
let personalOrgMapAt = 0
const PERSONAL_ORG_TTL_MS = 30000
// Policy bound (arch gate B2, Issue #4237): cache window for the profile/orgs
// is_personal map. Not a measured value — bounds the staleness of org personal
// flags after an org switch. <undecided: needs A/B measurement of org-switch
// latency vs /orgs request rate to tighten; override via env not applicable,
// keep in-memory only. Tracked in MR "Pending decisions".
function fetchPersonalOrgMap() {
  const now = Date.now()
  if (personalOrgMapPromise && now - personalOrgMapAt < PERSONAL_ORG_TTL_MS) {
    return personalOrgMapPromise
  }
  personalOrgMapAt = now
  personalOrgMapPromise = G.API.get('/orgs')
    .then(function (orgs) {
      return buildPersonalOrgMap(orgs)
    })
    .catch(function () {
      // Issue #4237（架构 I-2）：失败结果不缓存——清掉缓存让下次调用重试，
      // 避免 30s 窗口内个人组织短路失效、退回必现 400
      personalOrgMapPromise = null
      personalOrgMapAt = 0
      return {}
    })
  return personalOrgMapPromise
}
function loadDispatchDetails(tk) {
  const seq = ++dispatchReqSeq
  dispatchDetails.value = []
  const orgId = dispatchTaskOrgId(tk)
  // 派发批次归属由「需求所在仓库 + 需求编号」共同确定：同一组织下不同关联仓库
  // 常有相同 issue_number，只用编号查询会把别仓批次当成本需求的派发。
  const repoKey = String((tk && tk.repo_key) || '')
  // 只有「组织需求本身」（组织仓库里的父需求）才展示下派详情。
  // 关联仓库里的子 Issue 带 parent_issue_id / parent_issue_number，不展示父需求的下派卡片。
  let _parentRaw = ''
  for (const _cand of [tk && tk.parent_issue_id, tk && tk.parent_issue_number]) {
    const _v = String(_cand || '').replace(/^#/, '')
    if (_v && _v !== '0') {
      _parentRaw = _v
      break
    }
  }
  const _ownRaw = String((tk && tk.issue_number) || '').replace(/^#/, '')
  const issueNumber = Number(_ownRaw) || 0
  if (!tk || tk.is_pr_event || !orgId || !issueNumber || _parentRaw) {
    dispatchEligible.value = false
    dispatchPersonal.value = false
    dispatchLoading.value = false
    return
  }
  // 无仓库标识就无法把批次绑定到本需求：宁可不展示，也不回退到同号其它仓库。
  if (!repoKey) {
    dispatchEligible.value = false
    dispatchPersonal.value = false
    dispatchLoading.value = false
    return
  }
  dispatchEligible.value = true
  dispatchLoading.value = true
  // Issue #4237：个人组织不支持组织派发（后端 /orgs/{id}/dispatches 一律 400
  // INVALID_ORG_CONTEXT），先按 is_personal 短路请求，区块渲染静态说明。
  fetchPersonalOrgMap().then(function (map) {
    if (seq !== dispatchReqSeq) return
    if (isPersonalOrg(orgId, map)) {
      dispatchPersonal.value = true
      dispatchDetails.value = []
      dispatchLoading.value = false
      return
    }
    dispatchPersonal.value = false
    G.API.get(
      '/orgs/' +
        encodeURIComponent(orgId) +
        '/dispatches?org_issue_number=' +
        encodeURIComponent(String(issueNumber)) +
        '&org_repo_key=' +
        encodeURIComponent(repoKey) +
        // 五源注释：1.来源=issue 派发历史拉取条数 2.约束=后端 /dispatches 分页上限 3.影响=关联事件展示数量 4.回退=后端分页可调 5.定案=<undecided: 需确认后端上限>
        '&limit=' + (Number(import.meta.env.VITE_ISSUE_DISPATCH_HISTORY_LIMIT) || '')  // null=不传limit，后端默认 // <undecided: pending-values>
    )
      .then(function (d) {
        const items = (d && (d.items || d.dispatches)) || []
        // 服务端已按仓库过滤；此处再校验一次，防止旧后端/缓存把别仓批次带回。
        return Promise.all(
          items
            .filter(function (it) {
              if (!it || !it.id) return false
              const itRepo = String(it.org_repo_key || '')
              return !itRepo || sameRepo(itRepo, repoKey)
            })
            .map(function (it) {
              return G.API.get('/orgs/' + encodeURIComponent(orgId) + '/dispatches/' + it.id).catch(
                function () {
                  return it
                }
              )
            })
        )
      })
      .then(function (list) {
        if (seq !== dispatchReqSeq) return
        dispatchDetails.value = (list || []).filter(function (it) {
          if (!it) return false
          const itRepo = String(it.org_repo_key || '')
          const itNum = String(it.org_issue_number || '').replace(/^#/, '')
          return (!itRepo || sameRepo(itRepo, repoKey)) && (!itNum || Number(itNum) === issueNumber)
        })
      })
      .catch(function () {
        if (seq === dispatchReqSeq) dispatchDetails.value = []
      })
      .then(function () {
        if (seq === dispatchReqSeq) dispatchLoading.value = false
      })
  })
}
function openDispatchRepo(t) {
  const repoKey = String((t && t.repo_key) || '')
  const fullName = bareRepo(repoKey)
  const parts = fullName.split('/')
  if (parts.length < 2) return
  const tk = currentDetailTask() || {}
  let orgId = String((tk && tk.org_id) || '').trim()
  if (!orgId) {
    try {
      orgId = String(localStorage.getItem('current_org_id') || '').trim()
    } catch (e) {
      orgId = ''
    }
  }
  try {
    // 关联仓库跳转必须保留当前组织上下文，不能落回个人空间。
    if (orgId) localStorage.setItem('current_org_id', orgId)
  } catch (e) {
    /* ignore */
  }
  const issueNumber = String((t && t.child_issue_number) || '')
  // 目标仓有子 Issue：切仓库上下文后直接进该仓的需求详情，不先落 Dashboard。
  // setRepoContext 只改上下文不 nav，保证 history 只多一条；返回时按 history.repo
  // 恢复来源组织仓库，回到组织需求详情。
  if (issueNumber && G.app && typeof G.app.setRepoContext === 'function') {
    G.app.setRepoContext({
      fullName: fullName,
      owner: parts[0],
      name: parts[1],
      repoKey: repoKey,
      orgId: orgId,
    })
    // 同步侧边栏仓库/顶栏组织上下文，避免目标仓页面显示成个人空间。
    if (typeof G.app.initSidebarRepos === 'function') G.app.initSidebarRepos()
    if (typeof G.app.nav === 'function') G.app.nav('tasks', issueNumber)
    return
  }
  if (typeof G.selectRepo === 'function') {
    G.selectRepo(fullName, parts[0], parts[1], repoKey)
    if (G.app && typeof G.app.initSidebarRepos === 'function') G.app.initSidebarRepos()
  } else if (G.app && typeof G.app.switchRepo === 'function') {
    G.app.switchRepo(repoKey)
  }
}
watch(
  function () {
    const tk = currentDetailTask()
    return tk
      ? [
          tk.id,
          tk.org_id,
          tk.repo_key,
          tk.issue_number,
          tk.parent_issue_number,
          tk.parent_issue_id,
          tk.is_pr_event,
        ].join('|')
      : ''
  },
  function () {
    loadDispatchDetails(currentDetailTask())
  },
  { immediate: true }
)

// ═══════════ PR 详情 ═══════════
const prLink = computed(() => {
  const tk = detailView.value
  if (!tk || !tk.repo_key) return ''
  return vcsUrl(tk.repo_key, '/pull/' + tk.issue_number)
})
const prStatus = computed(() => {
  const st = detailView.value ? detailView.value.status : ''
  return {
    color:
      st === 'completed'
        ? 'var(--g)'
        : st === 'failed' || st === 'cancelled'
          ? 'var(--r)'
          : st === 'processing'
            ? '#3b82f6'
            : 'var(--t3)',
    text:
      st === 'completed'
        ? td('review_status.pr_completed')
        : st === 'failed'
          ? td('review_status.pr_failed')
          : st === 'cancelled'
            ? td('review_status.pr_cancelled')
            : st === 'processing'
              ? td('review_status.pr_processing')
              : td('review_status.pr_pending'),
  }
})
// QA 审查历史（等价老 qa_history 渲染）
const prQaHtml = ref('')
function qaBadgeHtml(info) {
  if (info.state === 'completed') {
    if (info.verdict === 'pass') return '<span class="isk-verdict pass">✓ ' + esc(td('review_status.qa_pass')) + '</span>'
    if (info.verdict === 'fail') return '<span class="isk-verdict fail">✕ ' + esc(td('review_status.qa_fail')) + '</span>'
    return '<span class="isk-verdict neutral">— ' + esc(td('review_status.qa_no_verdict')) + '</span>'
  }
  const labelCode = qaStatusLabel(info.state)
  const conclusionCode = qaConclusionLabel(info.state)
  const label = labelCode ? td('review_status.qa_state_' + labelCode) : ''
  const suffix = conclusionCode ? ' · ' + td('review_status.qa_' + conclusionCode) : ''
  if (info.state === 'running') return '<span class="isk-qa-running">⚡ ' + esc(label) + '</span>'
  if (info.state === 'failed' || info.state === 'cancelled')
    return '<span class="isk-verdict fail">✕ ' + esc(label) + esc(suffix) + '</span>'
  return '<span class="isk-verdict neutral">— ' + esc(label) + esc(suffix) + '</span>'
}
function qaStructuredBodyHtml(structured) {
  return (
    '<div class="isk-qa-body"><b>' + esc(td('review_status.qa_conclusion_label')) + '</b>' +
    esc(structured.conclusion) +
    '</div>' +
    (structured.actions
      ? '<div class="isk-qa-body"><b>' + esc(td('review_status.qa_actions_label')) + '</b>' +
        structured.actions.map((a) => '<div>• ' + esc(a) + '</div>').join('') +
        '</div>'
      : '') +
    (structured.artifacts
      ? '<div class="isk-qa-body"><b>' + esc(td('review_status.qa_artifacts_label')) + '</b> ' +
        structured.artifacts.map(esc).join(', ') +
        '</div>'
      : '')
  )
}
function qaResultTextHtml(result) {
  const text = result.substring(0, 800) + (result.length > 800 ? '...' : '')
  return '<div class="isk-qa-pre">' + esc(text) + '</div>'
}
function renderQaHistory(qaHistory) {
  const valid = (qaHistory || []).filter(
    (qa) => (qa.result && qa.result.length) || (qa.scene_id && qa.scene_id.length)
  )
  if (!valid.length) return ''
  return (
    valid
      .map(function (qa, idx) {
        const result = qa.result || ''
        const sceneName = qa.scene_name || qa.scene_id || ''
        const createdAt = (qa.created_at || '').substring(0, 16)
        const info = qaVerdict(qa)
        const sceneBadge = sceneName
          ? '<span class="isk-scene-badge">' + esc(sceneName) + '</span>'
          : ''
        let body
        if (info.structured) {
          body = qaStructuredBodyHtml(info.structured)
        } else if (result) {
          body = qaResultTextHtml(result)
        } else {
          body = '<div class="isk-muted isk-qa-small">' + esc(td('qa_no_content')) + '</div>'
        }
        return (
          '<div class="isk-qa-item' +
          (idx > 0 ? ' isk-qa-sep' : '') +
          '">' +
          '<div class="isk-qa-head">' +
          qaBadgeHtml(info) +
          sceneBadge +
          '<span class="isk-qa-time">' +
          esc(createdAt) +
          '</span></div>' +
          body +
          '</div>'
        )
      })
      .join('') || ''
  )
}
function loadPrQa() {
  const tk = detailView.value
  if (!tk || !tk.is_pr_event) return
  const hist = tk.qa_history || []
  if (hist.length > 0) {
    prQaHtml.value =
      renderQaHistory(hist) ||
      '<div class="isk-muted isk-qa-small">' + esc(td('qa_no_result')) + '</div>'
    return
  }
  API()
    .get('/events/detail/' + tk.pr_seq)
    .then(function (data) {
      const result = data.result || data.summary || ''
      if (!result) {
        prQaHtml.value =
          '<div class="isk-muted isk-qa-small">' + esc(td('qa_no_result')) + '</div>'
        return
      }
      const info = qaVerdict({ status: data.status, result: result })
      const body = info.structured
        ? qaStructuredBodyHtml(info.structured)
        : qaResultTextHtml(result)
      prQaHtml.value = qaBadgeHtml(info) + body
    })
    .catch(function () {
      prQaHtml.value =
        '<div class="isk-muted isk-qa-small">' + esc(td('load_failed')) + '</div>'
    })
}

// ═══════════ 详情打开/关闭 ═══════════
function openDetailFromBoard(tk, ev, fromRoute) {
  if (ev && (ev.type === 'auxclick' || ev.ctrlKey || ev.metaKey || ev.shiftKey)) {
    ev.preventDefault()
    openDetailInNewTab(tk)
    return
  }
  detailView.value = tk
  stopPoll() // 老代码进详情停轮询防覆盖
  loadDetailExtras(tk)
  if (fromRoute === true) return
  if (G.window._taskDetailFromScene) return
  pushDetailHistory(tk)
}
function openDetailInNewTab(tk) {
  const num = tk && !tk.is_pr_event && tk.issue_number ? String(tk.issue_number) : ''
  if (!num) return
  const curRk = stripRepoPrefix(currentRepoKey())
  const tkRk = stripRepoPrefix(tk.repo_key || '')
  let base = G.window.location.pathname
  if (tkRk && tkRk !== curRk) {
    const parts = tkRk.split('/')
    if (parts.length === 2) {
      const m = String(base).match(/^(.*?)\/app\//)
      base = (m ? m[1] : '') + '/app/' + parts[0] + '/' + parts[1] + '/'
    }
  }
  G.window.open(base + '#tasks/' + encodeURIComponent(num), '_blank')
}
function pushDetailHistory(tk) {
  const num = tk && !tk.is_pr_event && tk.issue_number ? String(tk.issue_number) : ''
  if (!num) return
  const hash = '#tasks/' + encodeURIComponent(num)
  if (G.window.location.hash === hash) return
  const cur = G.window.history.state
  const curTrail = cur && Array.isArray(cur.trail) ? cur.trail : []
  const trail = (cur && cur.view
    ? curTrail.concat([{
        view: cur.view,
        param: cur.param !== undefined && cur.param !== null ? cur.param : null,
        seq: cur.seq || null,
      }])
    : curTrail).slice(-6)
  try {
    G.window.history.pushState({
      view: 'tasks',
      param: num,
      seq: null,
      repo: app().currentRepo ? app().currentRepo() : (cur && cur.repo) || null,
      trail: trail,
      taskView: taskView.value,
      viewMode: viewMode.value,
    }, '', hash)
    detailHistoryPushed = true
    G.window._currentParam = num
  } catch (e) {
    if (G.window.console && G.window.console.warn) G.window.console.warn('[tasks] push detail history failed', hash, e)
  }
}
function syncDetailUrlOnClose() {
  const cur = G.window.history && G.window.history.state
  const inDetailEntry = !!(cur && cur.view === 'tasks' && cur.param && /^\d+$/.test(String(cur.param)))
  if (!inDetailEntry) return
  if (detailHistoryPushed) {
    detailHistoryPushed = false
    G.window.history.back()
    return
  }
  try {
    G.window.history.replaceState({
      view: 'tasks',
      param: null,
      seq: null,
      repo: cur.repo || null,
      trail: Array.isArray(cur.trail) ? cur.trail.slice(0, -1) : [],
      taskView: taskView.value,
      viewMode: viewMode.value,
    }, '', '#tasks')
    G.window._currentParam = null
  } catch (e) {
    if (G.window.console && G.window.console.warn) G.window.console.warn('[tasks] sync detail close history failed', e)
  }
}
function closeDetail(opts) {
  detailView.value = null
  prQaHtml.value = ''
  descLoadFailed.value = false
  if (!(opts && opts.silent === true)) syncDetailUrlOnClose()
}
function applyTasksRouteFromHistory(param) {
  const pin = param !== undefined && param !== null && /^\d+$/.test(String(param)) ? String(param) : ''
  detailHistoryPushed = false
  if (!pin) {
    if (detailView.value) closeDetail({ silent: true })
    return
  }
  const cur = detailView.value
  if (cur && !cur.is_pr_event && String(cur.issue_number) === pin) return
  const match = tasks.value.find(function (tk) { return String(tk.issue_number) === pin })
  if (match) {
    G.window._deeplinkIssueNumber = null
    openDetailFromBoard(match, null, true)
    return
  }
  const repo = repoOf()
  if (!repo) return
  G.window._taskDetailFromScene = null
  G.window._deeplinkIssueNumber = null
  openDeeplinkDetailViaApi(repo, pin)
}
function backFromDetail() {
  const fromScene = G.window._taskDetailFromScene
  if (fromScene) {
    G.window._taskDetailFromScene = null
    G.window.history.back()
    return
  }
  closeDetail()
}
function leaveSceneDetailToLoop() {
  G.window._taskDetailFromScene = null
  app().nav('dash')
}
const detailCrumbs = computed(function () {
  if (!detailView.value) return []
  if (G.window._taskDetailFromScene) {
    return [
      { label: 'Loop', onClick: leaveSceneDetailToLoop },
      { label: G.I18N.t('dashboard.scene_detail'), onClick: backFromDetail },
      { label: td('detail_title') },
    ]
  }
  return [
    { label: G.I18N.t('app.crumb.requirements'), onClick: closeDetail },
    { label: td('detail_title') },
  ]
})
const prDetailCrumbs = computed(function () {
  const dv = detailView.value || {}
  const num = dv.issue_number || ''
  return [
    { label: G.I18N.t('app.crumb.requirements'), onClick: closeDetail },
    { label: num ? 'PR #' + num : td('detail_title') },
  ]
})
function hydrateDetailDescription(tk) {
  descLoadFailed.value = false
  if (!tk || tk.task_description || tk.is_pr_event) return
  const parts = stripRepoPrefix(tk.repo_key || '').split('/')
  if (parts.length < 2 || !tk.issue_number) return
  const taskId = tk.id
  API()
    .get(
      '/issues/' +
        encodeURIComponent(parts[0]) +
        '/' +
        encodeURIComponent(parts[1]) +
        '/' +
        tk.issue_number
    )
    .then(function (d) {
      if (!d || !detailView.value || String(detailView.value.id) !== String(taskId)) return
      const desc = d.task_description || d.body || ''
      if (desc) detailView.value.task_description = desc
      if (d.body && !detailView.value.body) detailView.value.body = d.body
    })
    .catch(function (err) {
      if (!detailView.value || String(detailView.value.id) !== String(taskId)) return
      descLoadFailed.value = true
      console.warn('[IssuesView] hydrateDetailDescription failed:', err && (err.message || err))
    })
}
function retryDetailDescription() {
  const tk = detailView.value
  if (tk) hydrateDetailDescription(tk)
}
function loadDetailExtras(tk) {
  hydrateDetailDescription(tk)
  // 附件
  attachments.state = 'loading'
  attachments.list = []
  API()
    .get('/issues/' + tk.id + '/attachments')
    .then(function (data) {
      attachments.state = 'ok'
      attachments.list = data.attachments || []
    })
    .catch(function () {
      attachments.state = 'error'
    })
  // 流水线
  // Issue #4707：刷新只置 loading，不清空 pipeline.data —— 节点卡与「流水线场景」卡共用该帧，
  // 置空会让两张卡随视图/入口闪烁甚至整段消失；请求失败保留旧帧（骨架退场后照常续显）。
  pipeline.loading = true
  pipeline.loadingTaskId = tk.id
  pipeline.error = false
  pipeline.errorTaskId = null
  const reqTaskId = tk.id
  API()
    .get('/issues/' + tk.id + '/pipeline')
    .then(function (data) {
      pipeline.loading = false
      pipeline.loadingTaskId = null
      pipeline.data = data
      pipeline.taskId = reqTaskId
      if (data && (data.nodes || []).length) {
        // 上一帧节点集合：pipeline.data 未就绪时按它过滤 agent_statuses 兜底（Issue #4707）
        pipeline.frame = { taskId: reqTaskId, nodes: data.nodes }
      }
    })
    .catch(function () {
      // 失败保留旧帧：pipeline.data / pipeline.frame 都不动；错误归属单独记录，
      // 供当前需求详情渲染失败空态（旧帧仍在时卡片照常续显，不落到空态）。
      pipeline.loading = false
      pipeline.loadingTaskId = null
      pipeline.error = true
      pipeline.errorTaskId = reqTaskId
    })
  // PR QA
  if (tk.is_pr_event) loadPrQa()
}
function retryDetailPipeline() {
  const tk = detailTarget.value
  if (tk) loadDetailExtras(tk)
}
function onDetailCardClick(e) {
  const btn = e.target && e.target.closest && e.target.closest('[data-isk-desc-toggle]')
  if (!btn) return
  descExpanded.value = !descExpanded.value
  btn.setAttribute('aria-expanded', descExpanded.value ? 'true' : 'false')
}
function syncDescOverflow() {
  const root = detailCardEl.value
  const desc = root && root.querySelector('.isk-desc')
  if (!desc || descExpanded.value) return
  descOverflow.value = desc.scrollHeight > desc.clientHeight + 1
}
watch(
  detailCardHtml,
  async function () {
    descExpanded.value = false
    descOverflow.value = false
    await nextTick()
    syncDescOverflow()
  },
  { flush: 'post' }
)
// 详情目标变化时刷新异步区
watch(detailTarget, function (tk) {
  if (tk && !detailView.value) loadDetailExtras(tk) // 列表模式切换选中
})

// ═══════════ 附件上传/删除 ═══════════
function onAttachSelect(e) {
  const file = e.target.files && e.target.files[0]
  if (!file) return
  const tk = detailTarget.value
  if (!tk) return
  const formData = new FormData()
  formData.append('file', file)
  attachments.state = 'loading'
  API()
    .upload('/issues/' + tk.id + '/attachments', formData)
    .then(function () {
      loadDetailExtras(tk)
    })
    .catch(function (err) {
      if (err && err.name === 'AbortError' && err.silent) return
      app().showToast(td('upload_failed', { msg: err.message }))
      loadDetailExtras(tk)
    })
  e.target.value = ''
}
function deleteAttach(filename) {
  const tk = detailTarget.value
  if (!tk) return
  app().showConfirm(
    td('confirm_delete_attach'),
    function () {
      API()
        .del('/issues/' + tk.id + '/attachments/' + filename)
        .then(function () {
          loadDetailExtras(tk)
        })
        .catch(function (err) {
          if (err && err.name === 'AbortError' && err.silent) return
          app().showToast(
            t('operation_failed', { msg: (err && err.detail && err.detail.message) || err.message })
          )
        })
    },
    { danger: true }
  )
}

// ═══════════ 任务操作（确认/管理员确认/取消/恢复，_withTaskLoading 等价） ═══════════
const actionBusy = ref(false)
function withTaskLoading(apiCall, successMsg, errorFn) {
  actionBusy.value = true
  apiCall()
    .then(function () {
      if (G.window._currentView !== 'tasks') {
        actionBusy.value = false
        return
      }
      actionBusy.value = false
      app().showToast(successMsg)
      loadTasks()
    })
    .catch(function (e) {
      if (e && e.name === 'AbortError' && e.silent) {
        actionBusy.value = false
        return
      }
      if (G.window._currentView !== 'tasks') {
        actionBusy.value = false
        return
      }
      actionBusy.value = false
      app().showToast(errorFn(e))
      loadTasks()
    })
}
// Issue #393: 仓库管理员判定（repo_member_cache）
const isRepoAdmin = computed(function () {
  const tk = detailTarget.value
  if (!tk) return false
  try {
    const cached = JSON.parse(G.localStorage.getItem('repo_member_cache') || 'null')
    const repos = (cached && cached.repos) || []
    const rk = String(tk.repo_key || '')
    const bare = stripRepoPrefix(rk)
    const hit = repos.find(function (r) {
      return r.repo_key === rk || r.repo_key === bare || r.full_name === bare
    })
    return !!(hit && (hit.role === 'Admin' || hit.can_host))
  } catch (e) {
    return false
  }
})
// 后端 confirm-done 对不可确认项返回 reason（row_missing/not_owner/already_done/
// cancelled/failed），据此给出可操作提示；withTaskLoading 已在失败分支刷新列表，
// 陈旧卡片随之消失或按可见口径纠正。
function confirmDoneError(e) {
  const det = (e && e.detail) || {}
  const reason = det.reason || ''
  if (reason) {
    const key = 'confirm_done_failed_' + reason
    const msg = t(key)
    if (msg && msg !== key) return msg
  }
  return t('operation_failed', { msg: det.message || (e && e.message) })
}
function confirmTaskDone(tk, event) {
  grapeConfirm(
    {
      title: t('confirm_done'),
      message: t('confirm_done_message'),
      confirmText: t('confirm_done'),
      onConfirm: function () {
        withTaskLoading(
          function () {
            return API().post('/issues/' + tk.id + '/confirm-done', {
              confirmation: 'user_confirmed',
            })
          },
          t('task_done_toast'),
          confirmDoneError
        )
      },
    },
    event
  )
}
function adminConfirmTaskDone(tk, event) {
  grapeConfirm(
    {
      title: t('admin_confirm_done'),
      message: t('admin_confirm_done_message'),
      confirmText: t('admin_confirm_done'),
      onConfirm: function () {
        withTaskLoading(
          function () {
            return API().post('/issues/' + tk.id + '/admin-confirm-done')
          },
          t('task_done_toast'),
          function (e) {
            return t('operation_failed', { msg: (e.detail && e.detail.message) || e.message })
          }
        )
      },
    },
    event
  )
}
function cancelTask(tk, event) {
  grapeConfirm(
    {
      title: t('cancel_task'),
      message: t('cancel_task_message'),
      confirmText: t('cancel_task'),
      danger: true,
      onConfirm: function () {
        withTaskLoading(
          function () {
            return API().post('/issues/' + tk.id + '/cancel')
          },
          t('task_cancelled_toast'),
          function (e) {
            return t('operation_failed', { msg: (e.detail && e.detail.message) || e.message })
          }
        )
      },
    },
    event
  )
}
function resumeTask(tk) {
  if (actionBusy.value) return
  withTaskLoading(
    function () {
      return API().post('/issues/' + tk.id + '/resume')
    },
    t('task_resumed_toast'),
    function (e) {
      return t('operation_failed', { msg: (e.detail && e.detail.message) || e.message })
    }
  )
}

function reopenTask(tk, event) {
  // 2026-11-20：误触「确认完成」后的回退（主人口径 B：只回处理中，不自动重派）
  grapeConfirm(
    {
      title: t('reopen_task'),
      message: t('reopen_task_message'),
      confirmText: t('reopen_task'),
      onConfirm: function () {
        withTaskLoading(
          function () {
            return API().post('/issues/' + tk.id + '/reopen')
          },
          t('task_reopened_toast'),
          function (e) {
            return t('operation_failed', { msg: (e.detail && e.detail.message) || e.message })
          }
        )
      },
    },
    event
  )
}

// ═══════════ grapeConfirm 等价（repos.js 跨模块引用 window._grapeConfirm！保留契约） ═══════════
window._grapeConfirm = function (opts, event) {
  const { title, message, confirmText, cancelText, onConfirm, danger } = opts
  let posX = G.window.innerWidth / 2
  let posY = G.window.innerHeight / 2
  if (event && event.clientX) {
    posX = event.clientX
    posY = event.clientY
  }
  const overlay = document.createElement('div')
  overlay.style.cssText =
    'position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,.2);backdrop-filter:blur(3px);z-index:1001;opacity:0;transition:opacity .2s'
  const dlg = document.createElement('div')
  const dlgW = 260
  let dlgX = posX - dlgW / 2
  let dlgY = posY - 50
  if (dlgX < 12) dlgX = 12
  if (dlgX + dlgW > G.window.innerWidth - 12) dlgX = G.window.innerWidth - dlgW - 12
  if (dlgY < 12) dlgY = 12
  if (dlgY > G.window.innerHeight - 160) dlgY = G.window.innerHeight - 160
  dlg.style.cssText =
    'position:fixed;left:' +
    dlgX +
    'px;top:' +
    dlgY +
    'px;background:var(--c,#fff);border-radius:12px;padding:14px 18px;max-width:' +
    dlgW +
    'px;width:90%;box-shadow:0 6px 30px rgba(0,0,0,.12);transform:scale(1.05);transition:transform .2s cubic-bezier(.4,0,.2,1)'
  dlg.innerHTML =
    '<div style="font-size:13px;font-weight:600;color:var(--t,#1d1d1f);margin-bottom:4px;text-align:center">' +
    (title || t('confirm') || '确认') +
    '</div>' +
    '<div style="font-size:11px;color:var(--t2,#3a3a3c);line-height:1.35;text-align:center;margin-bottom:12px;white-space:pre-line">' +
    (message || '') +
    '</div>' +
    '<div style="display:flex;gap:6px">' +
    '<button id="_grapeCancel" style="flex:1;padding:6px 0;border-radius:10px;border:1px solid var(--b,#e3e3e7);background:var(--c,#fff);font-size:11px;font-weight:600;color:var(--t,#1d1d1f);cursor:pointer;font-family:inherit">' +
    (cancelText || t('cancel') || '取消') +
    '</button>' +
    '<button id="_grapeOK" style="flex:1;padding:6px 0;border-radius:10px;border:none;background:' +
    (danger ? 'var(--r)' : 'var(--t,#1d1d1f)') +
    ';font-size:11px;font-weight:600;color:' +
    (danger ? 'var(--on-accent)' : 'var(--c,#fff)') +
    ';cursor:pointer;font-family:inherit">' +
    (confirmText || t('confirm') || '确认') +
    '</button></div>'
  overlay.appendChild(dlg)
  document.body.appendChild(overlay)
  G.window.requestAnimationFrame(function () {
    overlay.style.opacity = '1'
    dlg.style.transform = 'scale(1)'
  })
  function _close() {
    overlay.style.opacity = '0'
    dlg.style.transform = 'scale(1.05)'
    setTimeout(function () {
      overlay.remove()
    }, 200)
  }
  document.getElementById('_grapeCancel').onclick = _close
  document.getElementById('_grapeOK').onclick = function () {
    _close()
    if (onConfirm) setTimeout(onConfirm, 100)
  }
  overlay.onclick = function (e) {
    if (e.target === overlay) _close()
  }
}
function grapeConfirm(opts, event) {
  G.window._grapeConfirm(opts, event)
}

// ═══════════ 进入对话（openTaskConversation 等价） ═══════════
function openTaskConversation(tk) {
  const issueNum = tk && tk.issue_number ? String(tk.issue_number) : ''
  const repoKey = tk && tk.repo_key ? tk.repo_key : ''
  const param =
    issueNum && repoKey
      ? 'issue:' + issueNum + ':' + repoKey
      : (tk && tk.conversation_id) || undefined
  const go = () => app().nav('chat', param)
  if (tk && tk.id && tk.status === 'active') {
    API()
      .post('/issues/' + tk.id + '/start')
      .then(function (d) {
        if (tasksById.value[tk.id] && d && d.status) tasksById.value[tk.id].status = d.status
        go()
      })
      .catch(function () {
        go()
      })
  } else {
    go()
  }
}
function openIssueLink(tk) {
  // Issue #290：查看 Issue 入口统一 /issues/（PR 专属入口走 openPrLink）
  G.window.open(vcsUrl(tk.repo_key, '/issues/' + tk.issue_number), '_blank')
}
function openPrLink(tk) {
  G.window.open(vcsUrl(tk.repo_key, '/pull/' + tk.issue_number), '_blank')
}

// ═══════════ 弹窗（通用：创建/复制/PR介入/跨流水线移交） ═══════════
const modal = reactive({
  open: false,
  mode: 'create', // 'create' | 'copy' | 'pr' | 'cross'
  task: null,
  title: '',
  desc: '',
  sceneId: '',
  assignee: '',
  members: [],
  scenes: [],
  sceneWarn: null, // {reason, sceneId}（Issue #3508：由 engine-status 按需探测生成）
  sceneHealth: { loading: false, error: '' }, // Issue #3508：健康探测请求态（可重试）
  error: '',
  submitting: false,
  crossTargets: [],
  crossHint: false,
  // Issue #6789：PR 介入三态流程——诊断 → 动作选择 → 建单/处置确认。
  prStage: 'diagnose', // 'diagnose' | 'actions' | 'create' | 'dispose'
  prDiag: null,
  prDiagLoading: false,
  prDiagError: '',
  prAction: null,
  prEventSeq: 0,
  linkIssue: '',
  linkIssueError: '',
  disposeReason: '',
  disposeEvidence: '',
})
// Issue #5486：选中未就绪场景时在下方常驻展示替代路径提示（option 的 title 仅悬停可见）
const selectedSceneHint = computed(function () {
  const s = modal.scenes.find(function (x) {
    return x.id === modal.sceneId
  })
  return (s && s.hint) || ''
})
const createAttachments = ref([])
function currentUsername() {
  try {
    return JSON.parse(G.localStorage.getItem('user') || '{}').username || ''
  } catch (e) {
    return ''
  }
}
function loadAssignees() {
  let orgId = ''
  try {
    orgId = String(G.localStorage.getItem('current_org_id') || '').trim()
  } catch (e) {
    orgId = ''
  }
  if (!orgId) return
  API()
    .get('/orgs/' + encodeURIComponent(orgId) + '/members')
    .then(function (rows) {
      modal.members = (rows || [])
        .filter(function (m) {
          return m && m.username
        })
        .map(function (m) {
          return { value: m.username, label: m.nickname || m.username }
        })
    })
    .catch(function () {
      modal.members = []
    })
}
function modalTitle() {
  if (modal.mode === 'copy') return t('copy.modal_title')
  if (modal.mode === 'pr')
    return td('pr_intervention.modal_title', { n: modal.task ? modal.task.issue_number : '' })
  if (modal.mode === 'cross') return '⇄ ' + (td('cross_pipeline.modal_title') || '跨流水线移交')
  return t('create.modal_title')
}
function submitBtnLabel() {
  if (modal.mode === 'pr') {
    if (modal.prStage === 'dispose') return td('pr_intervention.confirm_disposition')
    if (modal.prStage === 'create') return td('pr_intervention.create_and_assign')
    return td('pr_intervention.close')
  }
  if (modal.submitting) {
    if (modal.mode === 'cross') return td('cross_pipeline.btn_submitting') || '移交中...'
    return t(modal.mode === 'copy' ? 'copy.btn_copying' : 'create.btn_creating')
  }
  if (modal.mode === 'cross') return td('cross_pipeline.btn_submit') || '确认移交'
  if (modal.mode === 'copy') return t('copy.btn_copy')
  return t('create.btn_create')
}
function defaultRepoName() {
  const repo = currentRepo()
  if (repo) return repo.fullName
  if (modal.task) return bareRepo(modal.task.repo_key)
  return ''
}
function openCreateModal() {
  modal.open = true
  modal.mode = 'create'
  modal.task = null
  modal.title = ''
  modal.desc = ''
  modal.sceneId = ''
  modal.assignee = ''
  modal.members = []
  modal.error = ''
  modal.submitting = false
  modal.sceneWarn = null
  createAttachments.value = []
  loadScenes(defaultRepoName(), true)
  loadAssignees()
}
function openCopyModal(tk) {
  modal.open = true
  modal.mode = 'copy'
  modal.task = tk
  modal.title = (tk.title || '') + (t('copy.title_suffix') || '')
  const issueUrl = vcsUrl(tk.repo_key, '/issues/' + tk.issue_number)
  let desc = tk.task_description || ''
  if (desc) desc += '\n\n'
  desc += (t('copy.issue_link_label') || 'Issue 链接') + ': ' + issueUrl
  modal.desc = desc
  modal.sceneId = ''
  modal.error = ''
  modal.submitting = false
  modal.sceneWarn = null
  createAttachments.value = []
  loadScenes(defaultRepoName(), false)
}
function openPrInterveneModal(tk) {
  if (!tk || !tk.is_pr_event) return
  // qa_history 提取去重场景
  const scenes = {}
  ;(tk.qa_history || []).forEach(function (qa) {
    const sid = qa.scene_id || ''
    if (sid && !scenes[sid]) scenes[sid] = qa.scene_name || qa.scene_id || ''
  })
  const sceneList = Object.keys(scenes)
  // 诊断可先于场景渲染：只要有失败诊断就进入，不以 qa_history 缺场景阻断只读诊断。
  if (sceneList.length === 0 && !tk.diagnosis) {
    app().showToast(td('no_scene_for_pr'))
    return
  }
  modal.open = true
  modal.mode = 'pr'
  modal.task = tk
  modal.title = ''
  modal.desc = ''
  modal.scenes = sceneList.map(function (sid) {
    return { id: sid, label: scenes[sid] }
  })
  modal.sceneId = sceneList[0]
  modal.error = ''
  modal.submitting = false
  modal.sceneWarn = null
  modal.prStage = 'diagnose'
  modal.prDiag = tk.diagnosis || null
  modal.prDiagError = ''
  modal.prAction = null
  modal.prEventSeq = 0
  modal.linkIssue = ''
  modal.linkIssueError = ''
  modal.disposeReason = ''
  modal.disposeEvidence = ''
  createAttachments.value = []
  // 进入即只读诊断：只读端点不产生任何写入（验收：仅查看时新增需求/派工为 0）。
  loadPrDiagnosis(tk)
}
function prRepoParts(tk) {
  const bare = bareRepo((tk && tk.repo_key) || '')
  const parts = bare.split('/')
  return { owner: parts[0] || '', repo: parts[1] || '', bare: bare }
}
function loadPrDiagnosis(tk, opts) {
  if (!tk) return
  opts = opts || {}
  const parts = prRepoParts(tk)
  if (!parts.owner || !parts.repo) {
    modal.prDiagError = td('pr_intervention.err_repo_unresolved')
    modal.prStage = 'diagnose'
    return
  }
  const params = []
  // 当前所选失败轮的场景/事件一并下发，后端按所选轮次返回事实，而非恒取默认事件。
  const sid = opts.sceneId != null ? opts.sceneId : prDiagSceneId()
  if (sid) params.push('scene_id=' + encodeURIComponent(sid))
  const seq = Number(opts.eventSeq || modal.prEventSeq || 0) || 0
  if (seq) params.push('event_seq=' + encodeURIComponent(seq))
  // 处置阶段手填的补关联介入单号一并下发，后端校验后带出其结论/证据供确认前核实。
  const linkIssue =
    opts.linkIssue != null
      ? String(opts.linkIssue || '')
      : modal.prStage === 'dispose'
        ? String(modal.linkIssue || '')
        : ''
  const linkNum = linkIssue.replace(/^#/, '').trim()
  if (linkNum) params.push('intervention_issue=' + encodeURIComponent(linkNum))
  const qs = params.length ? '?' + params.join('&') : ''
  const keepStage = !!opts.keepStage
  modal.prDiagLoading = true
  modal.prDiagError = ''
  return API()
    .get(
      '/issues/' +
        encodeURIComponent(parts.owner) +
        '/' +
        encodeURIComponent(parts.repo) +
        '/pr/' +
        encodeURIComponent(tk.issue_number) +
        '/diagnosis' +
        qs
    )
    .then(function (d) {
      modal.prDiagLoading = false
      modal.prDiag = d
      const f = d && d.facts
      if (f && f.event_seq) modal.prEventSeq = Number(f.event_seq) || 0
      if (keepStage) {
        // 切换失败轮次：保留当前阶段，但预填随所选事件刷新（失败原因/场景/介入结论）。
        syncPrStageFromFacts(f)
      } else {
        modal.prStage = 'actions'
      }
      // 手填介入单的结论/证据：确认前回填，供负责人核实后一键确认。
      const linked = d && d.linked_intervention
      if (linked) {
        if (linked.error) {
          modal.linkIssueError = linked.error
        } else {
          modal.linkIssueError = ''
          if (linked.conclusion) modal.disposeReason = linked.conclusion
          if (linked.evidence) modal.disposeEvidence = linked.evidence
        }
      }
    })
    .catch(function (e) {
      modal.prDiagLoading = false
      modal.prDiagError =
        (e && e.detail && e.detail.message) || (e && e.message) || td('pr_intervention.err_diag_failed')
      if (!keepStage) modal.prStage = 'diagnose'
    })
}
function prDiagSceneId() {
  const f = (modal.prDiag && modal.prDiag.facts) || {}
  return f.scene_id || modal.sceneId || ''
}
function syncPrStageFromFacts(f) {
  f = f || {}
  if (f.scene_id) modal.sceneId = f.scene_id
  if (modal.prStage === 'create' && modal.prAction) {
    modal.desc = buildPrInterventionDesc(modal.task, modal.prAction, f)
  } else if (modal.prStage === 'dispose') {
    const existing = f.existing_disposition || null
    modal.disposeReason =
      (existing && existing.reason) || f.existing_intervention_conclusion || ''
    modal.disposeEvidence =
      (existing && existing.evidence) || f.existing_intervention_evidence || ''
  }
}
function onPrEventChange() {
  const seq = Number(modal.prEventSeq) || 0
  if (!seq) return
  // 换轮次后按所选事件重取诊断事实；create/dispose 阶段保持不变并同步预填。
  loadPrDiagnosis(modal.task, { eventSeq: seq, keepStage: true })
}
// 手填补关联介入单后取该单结论/证据，确认前即可核实（后端校验归属/办结）。
function onLinkIssueChange() {
  const n = String(modal.linkIssue || '').replace(/^#/, '').trim()
  modal.linkIssueError = ''
  if (!n) return
  loadPrDiagnosis(modal.task, { keepStage: true, linkIssue: n })
}
function prFailureRound(seq) {
  const list = (modal.prDiag && modal.prDiag.failure_events) || []
  const idx = list.findIndex(function (e) {
    return Number(e.seq) === Number(seq)
  })
  if (idx >= 0) return idx + 1
  return Number(seq) ? 1 : 0
}
function prVersionText(v) {
  return String(v || '').trim() || td('pr_intervention.unknown')
}
function buildPrInterventionDesc(tk, action, f) {
  tk = tk || {}
  action = action || {}
  f = f || {}
  const seq = Number(modal.prEventSeq) || Number(f.event_seq) || 0
  return [
    td('pr_intervention.desc_pr_link') + (vcsUrl(tk.repo_key, '/pull/' + tk.issue_number) || ''),
    td('pr_intervention.desc_failure_event_seq') + (seq || ''),
    td('pr_intervention.desc_failure_round', { n: prFailureRound(seq) }),
    td('pr_intervention.desc_failed_version') + prVersionText(f.failed_version),
    td('pr_intervention.desc_current_version') + prVersionText(f.current_version),
    td('pr_intervention.desc_failure_reason') + (f.failure_reason || td('pr_intervention.unknown')),
    td('pr_intervention.desc_action') + prActionLabel(action),
    td('pr_intervention.desc_target') + prActionTarget(action),
    td('pr_intervention.desc_acceptance', { action: prActionLabel(action) }),
  ].join('\n')
}
function prStatusLabel(st) {
  return { merged: td('pr_intervention.pr_merged'), open: td('pr_intervention.pr_open'), closed: td('pr_intervention.pr_closed'), unknown: td('pr_intervention.unknown') }[st] || td('pr_intervention.unknown')
}
// 诊断里无法核实的原始键映射为产品词；未覆盖的键统一归为「其他信息」，不直出内部字段名。
function unknownLabel(k) {
  const m = {
    pr_status: td('pr_intervention.unknown_pr_status'),
    related_issue_number: td('pr_intervention.unknown_related_issue'),
    task_started: td('pr_intervention.unknown_task_started'),
    failure: td('pr_intervention.unknown_failure'),
    failed_version: td('pr_intervention.unknown_failed_version'),
    current_version: td('pr_intervention.unknown_current_version'),
  }
  return m[k] || td('pr_intervention.unknown_other')
}
function prDiagFactSummary() {
  const d = modal.prDiag
  if (!d || !d.facts) return ''
  const f = d.facts
  const started =
    f.task_started === false ? td('pr_intervention.task_not_started') : f.task_started === true ? td('pr_intervention.task_started') : td('pr_intervention.task_start_unknown')
  return td('pr_intervention.fact_summary', {
    status: prStatusLabel(f.pr_status),
    started: started,
    rounds: f.failure_rounds || 0,
  })
}
function prDiagSuggestion() {
  const d = modal.prDiag
  if (!d || !d.summary) return '—'
  const s = d.summary
  if (s.code === 'no_failures') return td('pr_intervention.summary_no_failures')
  const started =
    s.task_started === false ? td('pr_intervention.task_not_started') : s.task_started === true ? td('pr_intervention.task_started') : td('pr_intervention.task_start_unknown')
  return td('pr_intervention.fact_summary', {
    status: prStatusLabel(s.pr_status),
    started: started,
    rounds: s.failure_rounds || 0,
  }) + td(s.has_undisposed ? 'pr_intervention.summary_undisposed' : 'pr_intervention.summary_all_disposed')
}
function prActionLabel(action) {
  return action && action.action ? td('pr_intervention.action_' + action.action) : ''
}
function prActionTarget(action) {
  return action && action.target ? td('pr_intervention.target_' + action.target) : ''
}
function openPrDiagEvidence() {
  const d = modal.prDiag
  const seq = d && d.facts && d.facts.event_seq
  if (seq) G.app.nav('event', seq)
}
// 已有同事件的介入单：优先打开原单继续处理。
function openExistingIntervention() {
  const n =
    modal.prDiag && modal.prDiag.facts && modal.prDiag.facts.existing_intervention_issue
  if (!n) return
  modal.open = false
  app().nav('pipe', String(n))
}
function choosePrAction(action) {
  if (!action || action.blocked) return
  modal.error = ''
  modal.prAction = action
  const f = (modal.prDiag && modal.prDiag.facts) || {}
  if (!modal.prEventSeq && f.event_seq) modal.prEventSeq = Number(f.event_seq) || 0
  if (action.creates_issue) {
    const tk = modal.task || {}
    modal.prStage = 'create'
    modal.title = prActionLabel(action) + td('pr_intervention.title_suffix', { n: tk.issue_number || '' })
    modal.desc = buildPrInterventionDesc(tk, action, f)
    if (f.scene_id) modal.sceneId = f.scene_id
  } else {
    modal.prStage = 'dispose'
    modal.linkIssue = ''
    modal.linkIssueError = ''
    syncPrStageFromFacts(f)
  }
}
function submitPrIntervention() {
  const tk = modal.task
  const parts = prRepoParts(tk)
  if (!tk || !modal.title.trim() || !modal.desc.trim()) {
    modal.error = td('pr_intervention.err_missing_fields')
    return
  }
  const f = (modal.prDiag && modal.prDiag.facts) || {}
  const action = modal.prAction || {}
  const evSeq = Number(modal.prEventSeq) || Number(f.event_seq) || 0
  modal.submitting = true
  modal.error = ''
  API()
    .post('/issues/' + encodeURIComponent(parts.owner) + '/' + encodeURIComponent(parts.repo), {
      title: modal.title.trim(),
      description: modal.desc.trim(),
      scene_id: modal.sceneId,
      pr_intervention: {
        pr_number: Number(tk.issue_number) || 0,
        event_seq: evSeq,
        round: prFailureRound(evSeq),
        failed_version: prVersionText(f.failed_version),
        current_version: prVersionText(f.current_version),
        action: action.action || '',
        target: action.target || '',
        acceptance: td('pr_intervention.acceptance_text', { action: prActionLabel(action) }),
      },
    })
    .then(function (d) {
      modal.submitting = false
      modal.open = false
      if (d && d.existing && d.issue_number) {
        // 已有同事件的介入单：打开原单继续处理，而不是只弹提示。
        app().showToast(td('pr_intervention.toast_existing_issue', { n: d.issue_number }))
        app().nav('pipe', String(d.issue_number))
      } else {
        app().showToast(td('pr_intervention.toast_created', { action: prActionLabel(action) }))
      }
      loadTasks()
    })
    .catch(function (e) {
      modal.submitting = false
      modal.error = (e && e.detail && e.detail.message) || (e && e.message) || td('pr_intervention.err_create_failed')
    })
}
function submitPrDisposition() {
  const tk = modal.task
  const parts = prRepoParts(tk)
  const f = (modal.prDiag && modal.prDiag.facts) || {}
  const evSeq = Number(modal.prEventSeq) || Number(f.event_seq) || 0
  if (!modal.disposeReason.trim()) {
    modal.error = td('pr_intervention.err_missing_dispose_reason')
    return
  }
  if (!evSeq) {
    modal.error = td('pr_intervention.err_missing_event_seq')
    return
  }
  modal.submitting = true
  modal.error = ''
  API()
    .post(
      '/issues/' +
        encodeURIComponent(parts.owner) +
        '/' +
        encodeURIComponent(parts.repo) +
        '/pr/' +
        encodeURIComponent(tk.issue_number) +
        '/disposition',
      {
        event_seq: evSeq,
        action: 'mark_disposed',
        reason: modal.disposeReason.trim(),
        evidence: modal.disposeEvidence.trim(),
        scene_id: f.scene_id || modal.sceneId || '',
        intervention_issue: (modal.linkIssue || '').trim(),
      }
    )
    .then(function () {
      modal.submitting = false
      modal.open = false
      app().showToast(td('pr_intervention.toast_disposed'))
      loadTasks()
    })
    .catch(function (e) {
      modal.submitting = false
      // 写入失败保留待办：不关弹窗、不提示完成，只展示原因。
      modal.error =
        (e && e.detail && e.detail.message) || (e && e.message) || td('pr_intervention.err_dispose_failed')
    })
}
function openCrossPipelineModal(tk) {
  if (!tk) return
  modal.open = true
  modal.mode = 'cross'
  modal.task = tk
  modal.error = ''
  modal.submitting = true // targets 加载完前禁用提交
  modal.crossHint = false
  modal.crossTargets = []
  API()
    .get('/issues/' + tk.id + '/handoff/targets')
    .then(function (d) {
      modal.submitting = false
      modal.crossTargets = d.targets || []
    })
    .catch(function (e) {
      modal.submitting = false
      const msg = (e && e.detail && e.detail.message) || (e && e.message) || String(e)
      modal.error = (td('cross_pipeline.err_failed') || '移交失败: ') + msg
    })
}
function loadScenes(repoName, withOfflineWarn) {
  modal.scenes = []
  API()
    .get('/scenes/with-pipeline?repo=' + encodeURIComponent(repoName))
    .then(function (d) {
      modal.scenes = (d.scenes || []).map(function (s) {
        // Issue #5486：组织场景技能未就绪时置灰不可选，并标注替代路径。
        const notReady = s.ready === false
        return {
          id: s.id,
          ready: !notReady,
          label:
            (s.display_name || s.name || s.id) +
            (s.scope === 'repo' ? ' ' + td('repo_scope_tag') : '') +
            (notReady ? ' ' + t('create.scene_not_ready_suffix') : ''),
          hint: notReady ? t('create.scene_not_ready_hint') : '',
        }
      })
      updateSceneWarn()
    })
    .catch(function () {
      /* ignore */
    })
}
// ═══ Issue #3508：引擎健康按需探测（双指标 + 错误兜底可重试）═══
// with-pipeline 自 Issue #501 起不再返回 all_offline——旧实现读不到字段导致
// 健康告警永远不显示（用户反馈「不好查看」）。这里改为选中场景后按需
// 调用 /scenes/{id}/engine-status，区分「物理不可达」与「健康分不足」双指标。
function buildSceneWarn(sceneId, d) {
  if (d && d.degraded) {
    modal.sceneHealth.error = d.error || td('engine_health_error')
    return null
  }
  const offline = (d && d.offline_nodes) || []
  const lowScore = (d && d.low_score_nodes) || []
  // Issue #3396：SRE 空绑定 = 广播模式，不再作为告警条件（sre_unbound 恒 False）。
  if (!offline.length && !lowScore.length) return null
  const parts = []
  if (offline.length) parts.push(td('engine_unreachable_nodes', { nodes: offline.join('、') }))
  if (lowScore.length) parts.push(td('engine_low_score_nodes', { nodes: lowScore.join('、') }))
  const reasons = ((d && d.engines) || [])
    .filter(function (e) {
      return e.reason || e.health_reason
    })
    .map(function (e) {
      // Issue #5208：后端 reason 已含实际值/阈值/差距（与派发错误体同口径），
      // 无 reason 时回退结构化 reason_code 词条。
      if (e.reason) return e.name + ': ' + e.reason
      const code = e.health_reason
      return e.name + ': ' + (code ? td('engine_reason_' + code) : '')
    })
  const reason =
    td('scene_engine_warning_prefix') +
    parts.join('；') +
    td('scene_engine_warning_suffix') +
    (reasons.length ? td('scene_engine_reason_prefix') + reasons.join('；') : '。')
  return { sceneId: sceneId, reason: reason }
}
function fetchSceneEngineWarn(sceneId) {
  const repo = currentRepo()
  const repoName = repo ? repo.fullName || (repo.owner || '') + '/' + (repo.name || '') : ''
  modal.sceneHealth.loading = true
  modal.sceneHealth.error = ''
  API()
    .get(
      '/scenes/' +
        encodeURIComponent(sceneId) +
        '/engine-status?repo=' +
        encodeURIComponent(repoName)
    )
    .then(function (d) {
      // Issue #3508：快速切换场景时丢弃过期响应，避免告警挂到错误场景
      if (modal.sceneId !== sceneId) return
      modal.sceneHealth.loading = false
      const warn = buildSceneWarn(sceneId, d)
      modal.sceneWarn = warn // 无异常时为 null（探测失败不阻塞创建）
    })
    .catch(function (e) {
      // Issue #3508：过期请求（已切换到别的场景）不覆盖当前场景的告警/错误
      if (modal.sceneId !== sceneId) return
      // 接口错误兜底：可读错误 + 重试入口，不白屏、不静默
      modal.sceneHealth.loading = false
      modal.sceneHealth.error =
        td('engine_health_error_prefix') +
        ((e && e.detail && e.detail.message) || (e && e.message) || td('retry_later'))
      modal.sceneWarn = null
    })
}
function retrySceneWarn() {
  if (modal.sceneId) fetchSceneEngineWarn(modal.sceneId)
}
function updateSceneWarn() {
  modal.sceneWarn = null
  modal.sceneHealth.error = ''
  if (modal.mode !== 'create') return
  const s = modal.scenes.find((x) => x.id === modal.sceneId)
if (!s) return
  fetchSceneEngineWarn(s.id)
}
function goSceneRebind() {
  modal.open = false
  app().nav('scene-detail-local', modal.sceneWarn ? modal.sceneWarn.sceneId : '')
}
// 创建弹窗附件
function onModalAttachSelect(e) {
  const files = e.target.files ? Array.from(e.target.files) : []
  if (!files.length) return
  const repo = currentRepo()
  const repoKey = repo ? repo.repoKey || repo.fullName || '' : ''
  files.forEach(function (file) {
    uploadModalAttach(file, repoKey)
  })
  e.target.value = ''
}
function uploadModalAttach(file, repoKey) {
  const formData = new FormData()
  formData.append('file', file)
  const loadingItem = { filename: file.name, safe_name: '', size: 0, url: '', loading: true }
  createAttachments.value.push(loadingItem)
  API()
    .upload('/issues/attachments/pre-upload?repo_key=' + encodeURIComponent(repoKey), formData)
    .then(function (d) {
      const i = createAttachments.value.indexOf(loadingItem)
      if (i >= 0) {
        if (d.error) {
          createAttachments.value.splice(i, 1)
          app().showToast(td('upload_failed', { msg: d.error }), null, 6000)
        } else {
          createAttachments.value[i] = {
            filename: d.filename,
            safe_name: d.safe_name,
            size: d.size,
            url: d.url,
            loading: false,
          }
        }
      }
    })
    .catch(function (err) {
      const i = createAttachments.value.indexOf(loadingItem)
      if (i >= 0) createAttachments.value.splice(i, 1)
      if (err && err.name === 'AbortError' && err.silent) return
      app().showToast(td('upload_failed', { msg: err.message }), null, 6000)
    })
}
function removeModalAttach(idx) {
  const a = createAttachments.value[idx]
  if (!a) return
  const repo = currentRepo()
  const repoKey = repo ? repo.repoKey || repo.fullName || '' : ''
  API()
    .del(
      '/issues/attachments/pre-upload/' + a.safe_name + '?repo_key=' + encodeURIComponent(repoKey)
    )
    .then(function () {
      createAttachments.value.splice(idx, 1)
    })
    .catch(function () {
      createAttachments.value.splice(idx, 1)
    })
}
// 提交
function submitModal() {
  if (modal.mode === 'pr') {
    if (modal.prStage === 'dispose') return submitPrDisposition()
    if (modal.prStage === 'create') return submitPrIntervention()
    // 诊断/动作选择阶段：底部按钮只作关闭，不产生写入。
    modal.open = false
    return
  }
  const repo = currentRepo()
  const repoKey = repo ? repo.repoKey || repo.fullName || '' : ''
  if (modal.mode === 'cross') {
    submitCrossPipeline()
    return
  }
  const isCopy = modal.mode === 'copy'
  if (!repoKey.trim()) {
    modal.error = t('create.err_no_repo')
    return
  }
  if (!modal.title.trim()) {
    modal.error = isCopy ? t('copy.err_no_title') : t('create.err_no_title')
    return
  }
  if (!modal.desc.trim()) {
    modal.error = isCopy ? t('copy.err_no_desc') : t('create.err_no_desc')
    return
  }
  modal.submitting = true
  let owner = repo ? repo.owner || '' : ''
  let rname = repo ? repo.name || '' : ''
  if (!owner || !rname) {
    const p = String(repoKey).split('/')
    owner = p[0] || ''
    rname = p[1] || ''
  }
  const payload = {
    repo_key: repoKey.trim(),
    title: modal.title.trim(),
    description: modal.desc.trim(),
    scene_id: modal.sceneId,
  }
  if (modal.mode === 'create' || modal.mode === 'pr') {
    payload.attachments = createAttachments.value.filter((a) => !a.loading).map((a) => a.safe_name)
  }
  if (modal.mode === 'create' && modal.assignee) payload.assignee = modal.assignee
  API()
    .post('/issues/' + encodeURIComponent(owner) + '/' + encodeURIComponent(rname), payload)
    .then(function (d) {
      modal.open = false
      if (modal.mode === 'copy') app().showToast(t('copy.success_toast'))
      else if (d && d.message) app().showToast(t('create.success_prefix') + d.message)
      loadTasks()
    })
    .catch(function (e) {
      modal.submitting = false
      const msg = (e && e.detail && e.detail.message) || (e && e.message) || String(e)
      modal.error = t((isCopy ? 'copy' : 'create') + '.err_create_failed', { msg: msg })
    })
}
function submitCrossPipeline() {
  const tk = modal.task
  if (!tk) return
  if (!modal.sceneId) {
    modal.error = td('cross_pipeline.err_no_scene') || '请选择目标 Loop'
    return
  }
  const scene = modal.crossTargets.find((s) => s.id === modal.sceneId)
  const sceneName = (scene && (scene.display_name || scene.name)) || modal.sceneId
  const confirmMsg = (
    td('cross_pipeline.confirm_message') ||
    '即将把需求 #{issue} 移交到「{scene}」流水线。\n移交后由目标流水线接续处理，原流水线停止流转（历史记录保留）。\n确定继续吗？'
  )
    .replace('{issue}', tk.issue_number)
    .replace('{scene}', sceneName)
  grapeConfirm({
    title: td('cross_pipeline.confirm_title') || '确认移交',
    message: confirmMsg,
    confirmText: td('cross_pipeline.btn_submit') || '确认移交',
    onConfirm: function () {
      doCrossPipelineSubmit(tk, modal.sceneId, sceneName)
    },
  })
}
function doCrossPipelineSubmit(tk, targetSceneId, sceneName) {
  modal.submitting = true
  API()
    .post('/issues/' + tk.id + '/handoff', { target_scene_id: targetSceneId })
    .then(function (d) {
      modal.open = false
      if (d.skipped) {
        let skipMsg = td('cross_pipeline.skipped') || '移交已跳过'
        if (d.skipped === 'duplicate_handoff')
          skipMsg =
            td('cross_pipeline.skipped_dup') || '该需求已在此 Loop 有未完成事件，已拦截重复移交'
        else if (d.skipped === 'target_scene_missing_node')
          skipMsg = td('cross_pipeline.skipped_no_vod') || '目标 Loop 不含 vod 节点'
        app().showToast(skipMsg)
      } else if (d.seq > 0) {
        app().showToast(
          (td('cross_pipeline.success_toast') || '已移交至 {scene} 流水线').replace(
            '{scene}',
            sceneName
          )
        )
      } else {
        app().showToast(td('cross_pipeline.result_unknown') || '移交结果未知')
      }
      loadTasks()
    })
    .catch(function (e) {
      modal.submitting = false
      const msg = (e && e.detail && e.detail.message) || (e && e.message) || String(e)
      app().showToast((td('cross_pipeline.err_failed') || '移交失败: ') + msg)
      loadTasks()
    })
}

// ═══════════ 部署 URL ═══════════
function loadDeployLink() {
  const repo = currentRepo()
  if (!repo) return
  API()
    .get('/repos/deploy-url/' + repo.owner + '/' + repo.name)
    .then(function (d) {
      deployUrl.value = (d && d.deploy_url) || ''
    })
    .catch(function () {
      deployUrl.value = ''
    })
}
function startDeployEdit() {
  deployEditing.value = true
  deployDraft.value = deployUrl.value
}
function saveDeployUrl() {
  const repo = currentRepo()
  if (!repo) return
  const url = deployDraft.value.trim()
  if (url && !url.startsWith('http://') && !url.startsWith('https://')) {
    app().showToast(td('save_failed', { msg: G.I18N.t('dashboard.deploy_url_invalid') }))
    return
  }
  API()
    .put('/repos/deploy-url', { full_name: repo.fullName, deploy_url: url })
    .then(function () {
      deployUrl.value = url
      deployEditing.value = false
      app().showToast(td('deploy_url_saved'))
    })
    .catch(function (e) {
      app().showToast(td('save_failed', { msg: (e.detail && e.detail.message) || e.message }))
    })
}
function deployLongPressStart() {
  if (deployLongPressTimer) clearTimeout(deployLongPressTimer)
  deployLongPressTimer = setTimeout(function () {
    startDeployEdit()
  }, 600)
}
function deployLongPressEnd() {
  if (deployLongPressTimer) {
    clearTimeout(deployLongPressTimer)
    deployLongPressTimer = null
  }
}

// ═══════════ 数据加载（loadTasks 等价，含深链/场景跳转链路） ═══════════
// 列表按页取数（page/pageSize）；看板走列游标；opts.merge 仅轮询对账当前页，不切页。
// 重置类请求由 taskReqSeq 让最新一发胜出，避免重复进页被 abort 后永久卡加载。
// 状态 → 服务端 issue.status 多值映射（statuses= 参数）：Issue #4234 起由 STATUS_VIEW_MAP
// 统一派生（见上方 mapStatusL 区块），此处不再重复定义；in_progress 下发 active+processing，
//   服务端粗筛后仍由 filtered 按 stage 精筛（保持旧口径）。
// 重置回第 1 页（筛选/搜索/板↔列表切换/换模式）：看板走列游标，列表走全局分页
function resetAndLoad() {
  page.value = 1
  gotoDraft.value = '1'
  tasksHasMore.value = false
  tasksTotal.value = null
  return loadTasks()
}
function loadTasks(opts) {
  // Issue #6879：取数前先对齐仓库上下文，别用旧仓库的快照打新仓库的请求。
  syncRepoContext()
  const repo = repoOf()
  const repoKey = repoKeyOf(repo)
  loadSortPref()
  const merge = !!(opts && opts.merge)
  // 看板按列分屏：整体刷新一律走列游标重拉（各列各拉下一页）
  if (!merge && boardPagedView.value) {
    resetBoardCursors()
    return loadBoardAll()
  }
  const seq = ++taskReqSeq
  // 分屏列表按当前页请求；无仓库上下文时退回一次取一页客户端切页
  const reqPage = serverPagedView.value ? page.value : 1
  const perPage = serverPagedView.value ? pageSize.value : 100
  // 「仓库全部」视图：服务端分页 + q/statuses 过滤；「我的需求」同走服务端分页
  // （需求量大的账号全量拉取要 4MB/3.6s —— _batch_* 富化 2935 条 + 巨型 JSON）。
  // URL 按 viewMode 分支；分页响应处理共用。
  const repoAll = viewMode.value === 'repo_all' && !!repo
  let apiUrl
  if (repoAll) {
    const apiStatuses = [
      ...new Set(
        filterStatuses.value.reduce(function (acc, k) {
          return acc.concat(TASK_STATUS_TO_API[k] || [])
        }, [])
      ),
    ].join(',')
    apiUrl =
      '/issues/' +
      repo.owner +
      '/' +
      repo.name +
      '?sort_order=' +
      sortOrder.value +
      '&mode=time&per_page=' +
      perPage +
      '&page=' +
      reqPage
    if (query.value) apiUrl += '&q=' + encodeURIComponent(query.value)
    if (apiStatuses) apiUrl += '&statuses=' + encodeURIComponent(apiStatuses)
    if (filterAssignees.value.length)
      apiUrl += '&creators=' + encodeURIComponent(filterAssignees.value.join(','))
    if (filterScene.value) apiUrl += '&scene_id=' + encodeURIComponent(filterScene.value)
  } else {
    // 状态过滤必须下推服务端：本地 filtered 只作用于当前页，
    // 否则当前页里没有该状态时显示成空列表（曾出现「只显示处理中，其余列全空」）
    const mineStatuses = [
      ...new Set(
        filterStatuses.value.reduce(function (acc, k) {
          return acc.concat(TASK_STATUS_TO_API[k] || [])
        }, [])
      ),
    ].join(',')
    apiUrl =
      '/issues/mine?status=&repo_key=' +
      encodeURIComponent(repoKey) +
      '&sort_order=' +
      sortOrder.value +
      '&mode=time&per_page=' +
      perPage +
      '&page=' +
      reqPage +
      (query.value ? '&q=' + encodeURIComponent(query.value) : '') +
      (mineStatuses ? '&statuses=' + encodeURIComponent(mineStatuses) : '') +
      (filterAssignees.value.length
        ? '&creators=' + encodeURIComponent(filterAssignees.value.join(','))
        : '')
  }
  tasksLoading.value = true
  return API()
    .get(apiUrl)
    .then(function (d) {
      if (seq !== taskReqSeq) return // 已被更新的请求取代：loading 旗标归最新请求所有
      if (repoKey !== currentRepoKey()) {
        // 在途期间仓库已切换：丢弃旧仓库响应，由仓库变更链重建当前视图。
        syncRepoContext()
        return
      }
      if (G.window._currentView !== 'tasks') {
        tasksLoading.value = false
        return // stale guard
      }
      notePollSuccess() // Issue #3734：成功即复位失败计数与 30s 节奏
      tasksLoading.value = false
      syncSceneOptions(d.scene_options)
      const items = scopeTasks(d.issues || d.tasks || [], repoKey)
      if (merge) {
        // 轮询对账当前页：已有项原地更新（不整表重排），当前页已删除项随之移除
        const prevById = {}
        tasks.value.forEach(function (t) {
          prevById[t.id] = t
        })
        tasks.value = items.map(function (t) {
          const prev = prevById[t.id]
          if (prev) {
            Object.assign(prev, t)
            return prev
          }
          return t
        })
      } else {
        tasks.value = items
      }
      if (d.page !== undefined) {
        tasksTotal.value = d.total === null || d.total === undefined ? null : d.total
        tasksHasMore.value = !!d.has_more
      } else {
        // 旧后端无分页元数据：按当前页返回量兜底
        tasksTotal.value = d.total !== undefined ? d.total : items.length
        tasksHasMore.value = d.has_more !== undefined ? !!d.has_more : false
      }
      // 删除后末页可能越界：回退到仍有数据的最后一页重拉
      if (items.length === 0 && page.value > 1) {
        const lastPage =
          tasksTotal.value !== null
            ? Math.max(1, Math.ceil(tasksTotal.value / pageSize.value))
            : Math.max(1, page.value - 1)
        if (lastPage < page.value) {
          page.value = lastPage
          loadTasks()
          return
        }
      }
      loaded.value = true
      loadError.value = ''
      reconcileRestoredFilters()
      if (detailView.value) {
        const updatedD = tasks.value.find((tk) => tk.id === detailView.value.id)
        if (updatedD) detailView.value = updatedD
      }
      // Issue #166/#341: pendingIssueNumber 深链匹配（从 window 实时读）
      const pendingIssueNumber = G.window._pendingIssueNumber
      const deeplinkIssueNumber = G.window._deeplinkIssueNumber
      const fromScene = G.window._taskDetailFromScene
      if (pendingIssueNumber) {
        const pinNum = pendingIssueNumber
        G.window._pendingIssueNumber = null
        const match = tasks.value.find(function (tk) {
          return String(tk.issue_number) === pinNum
        })
        if (match) {
          G.window._deeplinkIssueNumber = null
          openDetailFromBoard(match)
        } else if (repo && (serverPagedView.value || viewMode.value === 'repo_all')) {
          // Issue #926：分页后深链不再依赖全量已加载页 → 走详情接口直达
          G.window._taskDetailFromScene = null
          openDeeplinkDetailViaApi(repo, pinNum)
        } else if (fromScene && fromScene.latestSeq) {
          G.window._taskDetailFromScene = null
          app().nav('event', fromScene.latestSeq)
        } else {
          G.window._taskDetailFromScene = null
          if (deeplinkIssueNumber && G.window._deeplinkIssueNumber) {
            G.window._deeplinkIssueNumber = null
            app().showToast(t('deeplink_not_found', { n: deeplinkIssueNumber }))
          }
        }
      }
      // 事件页返回：_pendingTaskDetailId（批8 EventView 的 _backToTaskDetail 契约）
      if (G.window._pendingTaskDetailId) {
        const pid = G.window._pendingTaskDetailId
        G.window._pendingTaskDetailId = null
        if (tasksById.value[pid]) openDetailFromBoard(tasksById.value[pid])
      }
    })
    .catch(function (e) {
      if (seq !== taskReqSeq) return // 已被更新的请求取代，静默丢弃
      tasksLoading.value = false
      // silent abort 只允许一种含义：用户确实离开了这个视图。
      // 之前这里无条件 return，于是「视图还在、但请求被 nav signal 取消」也被当成
      // 静默丢弃 —— 而那一刻已经没有别的请求会来置 loaded，页面就永久停在「加载中」，
      // 直到 18s 后看门狗兜底报「加载失败: request aborted or timed out」。
      // 实测证据：请求已返回 200、signal 却已 abort（st=200 且 ab=1），then 不执行、
      // catch 静默 return，加载终态无人写。
      if (e.name === 'AbortError' && e.silent) {
        if (G.window._currentView !== 'tasks') return   // 真离开了：静默丢弃
        if (loaded.value) return                        // 已有数据：保留旧帧，不打扰
        // 视图还在且首屏仍空 → 先自动重拉一次（此刻导航已结束，新 signal 是活的）
        if (!_silentAbortRetried) {
          _silentAbortRetried = true
          // 3s 窗口内只自动重拉一次：既让「被取消的首屏」有机会落地，
          // 又不会在确实反复被取消时打成死循环。
          setTimeout(function () { _silentAbortRetried = false }, 3000)
          loadTasks()
          return
        }
        // 重拉仍被取消 → 给可重试的终态，绝不让 loading 成为终态
        loadError.value = t('load_failed', { msg: 'request aborted or timed out' })
        loaded.value = true
        return
      }
      // Issue #3734：401/会话失效 → 停轮询 + 会话失效横幅（不再裸发下个周期）。
      // 置于 left-view 守卫之前：api.js 先 showLogin 再广播，_currentView 已清空。
      if (isAuthError(e) || sessionExpired.value) {
        G.window._pendingTaskDetailId = null
        G.window._deeplinkIssueNumber = null
        markSessionExpired()
        return
      }
      if (G.window._currentView !== 'tasks') return
      G.window._pendingTaskDetailId = null
      G.window._deeplinkIssueNumber = null
      notePollFailure(e) // Issue #3734：非 401 连续失败达 3 次 → 降频 60s
      loadError.value = t('load_failed', { msg: e.message })
      loaded.value = true
    })
}

// Issue #926：深链/待打开编号不在已加载分屏内 → 按详情接口构造卡片直达详情
function openDeeplinkDetailViaApi(repo, issueNum) {
  const dn = G.window._deeplinkIssueNumber
  G.window._deeplinkIssueNumber = null
  function giveUp() {
    if (dn) app().showToast(t('deeplink_not_found', { n: dn }))
  }
  API()
    .get('/issues/' + repo.owner + '/' + repo.name + '/' + issueNum)
    .then(function (d) {
      const card = {
        id: d.issue_id,
        issue_number: d.number,
        number: d.number,
        org_id: d.org_id || '',
        title: d.title || '',
        task_description: d.task_description || d.body || '',
        body: d.body || d.task_description || '',
        status: d.task_status || 'active',
        task_status: d.task_status || '',
        stage: d.stage || '',
        owner_agent: d.owner_agent || 'vod',
        scene_id: d.scene_id || '',
        assignee: d.assignee || '',
        creator: d.creator || '',
        creator_nickname: d.creator_nickname || '',
        assignee_nickname: d.assignee_nickname || '',
        is_subtask_mode: d.is_subtask_mode || 0,
        parent_issue_id: d.parent_issue_id || '',
        repo_key: d.repo_key || repo.repoKey || repo.fullName || '',
        created_at: '',
        events_count: d.events_count || 0,
        is_running: false,
      }
      if (card.id === null || card.id === undefined) {
        // 详情无内部卡片行（纯 VCS 兜底）→ 无法进详情交互，回退列表 + 提示
        giveUp()
        return
      }
      G.window._tasksById = G.window._tasksById || {}
      G.window._tasksById[card.id] = card
      G.window._pendingTaskDetailId = null
      openDetailFromBoard(card)
    })
    .catch(giveUp)
}

// ═══════════ 轮询（场景识别，30s） ═══════════
// 加载看门狗：首屏数据若因「请求被静默取消」而永远不落地（loaded=false），
// 页面会永久停在「加载中」。8s 兜底重拉一次；再 10s 仍空则显示错误+重试按钮。
let _loadWatchdog = null
function armLoadWatchdog() {
  if (_loadWatchdog) clearTimeout(_loadWatchdog)
  _loadWatchdog = setTimeout(function () {
    _loadWatchdog = null
    if (loaded.value || G.window._currentView !== 'tasks') return
    try {
      loadTasks()
    } catch (e) {}
    _loadWatchdog = setTimeout(function () {
      _loadWatchdog = null
      if (loaded.value || G.window._currentView !== 'tasks') return
      loadError.value = t('load_failed', { msg: 'request aborted or timed out' })
      loaded.value = true
    }, 10000)
  }, 8000)
}
function disarmLoadWatchdog() {
  if (_loadWatchdog) { clearTimeout(_loadWatchdog); _loadWatchdog = null }
}
// Issue #3734：401 判定（API 层把 401 挂在 e.status 上）
function isAuthError(e) {
  return !!e && (e.status === 401 || e.status === '401')
}
// Issue #3734：会话失效收敛——停机 + 收敛在途回合 + 展示重新登录横幅（幂等）
function markSessionExpired() {
  stopPoll()
  if (sessionExpired.value) return
  sessionExpired.value = true
  loadError.value = ''
  loaded.value = true
  if (boardRound.value) abandonBoardRound(boardRound.value)
}
// Issue #3734：成功即复位失败计数；若已降频，恢复 30s 节奏（清旧 timer 防双跑）
function notePollSuccess() {
  pollFailures = 0
  if (pollIntervalMs !== POLL_INTERVAL_MS) {
    pollIntervalMs = POLL_INTERVAL_MS
    if (pollTimer) armPollTimer()
  }
}
// Issue #3734：失败计数 → 401 停机 / 连续 3 次降频 60s
function notePollFailure(e) {
  if (isAuthError(e) || sessionExpired.value) {
    markSessionExpired()
    return
  }
  pollFailures += 1
  const action = nextPollAction({
    status: e && e.status,
    failures: pollFailures,
    sessionExpired: sessionExpired.value,
  })
  if (action === 'stop') {
    markSessionExpired()
    return
  }
  if (action === 'degrade') {
    pollIntervalMs = pollIntervalFor(action)
    if (pollTimer) armPollTimer()
  }
}
// Issue #3734：按当前节奏挂表（先清旧 timer，确保任何路径都不会双定时器）
function armPollTimer() {
  if (pollTimer) clearInterval(pollTimer)
  pollTimer = null
  if (!sessionExpired.value) pollTimer = setInterval(pollTick, pollIntervalMs)
}
function pollTick() {
  if (sessionExpired.value) {
    stopPoll()
    return
  }
  // Issue #6879：轮询先识别仓库上下文漂移，命中即整表重建，绝不把新仓库行 merge 进旧仓库帧。
  if (syncRepoContext()) {
    loadTasks()
    loadTakeovers()
    return
  }
  const needRefresh = tasks.value.some(function (tk) {
    return (
      ((tk.status === 'active' || tk.status === 'processing') && tk.scene_source !== 'vod') ||
      tk.status === 'processing'
    )
  })
  if (needRefresh) {
    if (boardPagedView.value) loadBoardAll({ merge: true })
    else if (serverPagedView.value) loadTasks({ merge: true })
    else loadTasks()
  } else {
    stopPoll()
  }
}
function startPoll() {
  // Issue #3734：开场复位（重新登录后重启轮询不该继承旧的失效态/失败计数）
  pollFailures = 0
  pollIntervalMs = POLL_INTERVAL_MS
  sessionExpired.value = false
  armPollTimer()
}
function stopPoll() {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}
// app.js 离开 tasks 时调用（typeof 判空安全，保持函数名契约）
G.window._stopScenePoll = stopPoll
// Issue #3734：与 _stopScenePoll 对称——重新登录后 app.js 无需重挂 Vue 组件即可回启轮询
G.window._startScenePoll = startPoll

// ═══════════ 跨模块桥接（window 契约） ═══════════
// 批8 EventView「返回需求详情」按钮引用（legacy 从未定义——本批补齐）
// Issue 事件返回：按事件携带的 Issue 号直达该需求详情（列表命中或 API 深链）。
// 无 Issue 号 / 无仓库 / 任务不在列表时给出可见提示再回列表，不静默回落。
G.window._backToTaskDetail = function (taskId, issueNum, repoKey) {
  G.window._eventFromTask = null
  G.window._eventNavFromTask = false
  const restore =
    G.window._taskReturnView ||
    taskViewRestoreFromState(G.window.history && G.window.history.state) ||
    null
  G.window._taskReturnView = null
  const target = resolveBackTarget(issueNum, repoKey, !!tasksById.value[taskId])
  if (target.action === 'issue') {
    G.window._pendingTaskViewRestore = restore
    setRepoFromKey(repoKey)
    app().nav('tasks', target.num, restore && (restore.taskView || restore.viewMode) ? { taskView: restore.taskView, viewMode: restore.viewMode } : undefined)
    return
  }
  if (target.action === 'task') {
    G.window._pendingTaskDetailId = taskId
    if (G.window._currentView !== 'tasks') {
      G.window._pendingTaskViewRestore = restore
      app().nav('tasks')
    } else {
      applyTaskReturnView(restore)
      loadTasks()
    }
    return
  }
  G.window._pendingTaskViewRestore = restore
  app().showToast(t('back_target_unavailable'))
  app().nav('tasks')
}
// 事件页跳流水线节点（老代码 _jumpToNodeEvent/_jumpToPipeline 全局契约）
G.window._jumpToNodeEvent = jumpToNodeEvent
G.window._jumpToPipeline = jumpToPipePage

// Issue #3734：api.js 401 清 token 后广播；看板收到即停机并给出重新登录入口
function onSessionExpired() {
  // 不按 _currentView 过滤：api.js 先 showLogin（会清空 _currentView）再广播，
  // 过滤会导致看板永远进不了失效态、横幅丢失；停机本身幂等且组件重挂会复位。
  markSessionExpired()
}
function relogin() {
  if (app() && app().showLogin) app().showLogin()
}
// Issue #6879：仓库上下文变化（关联仓库跳转 / 前进后退回放）广播到工作台，
// 挂载期间即丢弃上一仓库的列表、看板列游标与详情派发查询，无需等下次轮询。
function onRepoContextChanged() {
  if (syncRepoContext()) {
    loadTasks()
    loadTakeovers()
  }
}
function applyTaskReturnView(restore) {
  if (!restore) return
  const normalized = normalizeTaskViewState(restore)
  if (normalized.taskView) taskView.value = normalized.taskView
  if (normalized.viewMode) viewMode.value = normalized.viewMode
}
onMounted(function () {
  G.window._currentView = 'tasks' // renderTasks 入口契约（app.js 已设，防御性再设）
  G.window.addEventListener('grape:session-expired', onSessionExpired)
  G.window.addEventListener('grape:repo-context-changed', onRepoContextChanged)
  G.window.addEventListener('resize', syncDescOverflow)
  // Issue #341: 纯数字 param 视为深链 issue_number
  const numericParam =
    props.initialParam !== undefined &&
    props.initialParam !== null &&
    /^\d+$/.test(String(props.initialParam))
  const hs = G.window.history && G.window.history.state
  const hsNorm = numericParam && hs && hs.view === 'tasks' && hs.param && String(hs.param) === String(props.initialParam)
    ? normalizeTaskViewState(hs) : null
  const stateCtx = hsNorm && (hsNorm.taskView || hsNorm.viewMode) ? hsNorm : null
  if (numericParam) {
    const pin = String(props.initialParam)
    const restore = G.window._pendingTaskViewRestore || stateCtx
    G.window._pendingTaskViewRestore = null
    G.window._taskReturnView = null
    const restoreNorm = normalizeTaskViewState(restore)
    const restoreView = restoreNorm.taskView || 'board'
    const restoreVm = restoreNorm.viewMode || ''
    G.window._deeplinkIssueNumber = pin
    if (restoreVm) viewMode.value = restoreVm
    if (restore && restoreView === 'list') {
      taskView.value = 'list'
      G.window._pendingIssueNumber = pin
    } else if (repoOf()) {
      taskView.value = 'board'
      openDeeplinkDetailViaApi(repoOf(), pin)
    } else {
      G.window._pendingIssueNumber = pin
      viewMode.value = 'repo_all'
      taskView.value = 'list'
      try { localStorage.setItem(VIEW_MODE_KEY, 'repo_all') } catch (e) { /* 存储失败不阻断 */ }
    }
  } else {
    G.window._deeplinkIssueNumber = null
    applyTaskReturnView(G.window._pendingTaskViewRestore)
    G.window._pendingTaskViewRestore = null
    G.window._taskReturnView = null
  }
  G.window._pendingTaskDetailId = null
  G.window._applyTasksRoute = applyTasksRouteFromHistory
  // Issue #6832：首屏请求前恢复上次筛选，保证 statuses=/creators= 口径与上次一致
  loadFilters()
  loadTasks()
  loadTakeovers()
  startPoll()
  loadDeployLink()
  armLoadWatchdog()
})
onBeforeUnmount(function () {
  G.window.removeEventListener('grape:session-expired', onSessionExpired)
  G.window.removeEventListener('grape:repo-context-changed', onRepoContextChanged)
  G.window.removeEventListener('resize', syncDescOverflow)
  if (G.window._applyTasksRoute === applyTasksRouteFromHistory) G.window._applyTasksRoute = null
  disarmLoadWatchdog()
  stopPoll()
  if (deployLongPressTimer) clearTimeout(deployLongPressTimer)
})
</script>

<style scoped>
/* ═══ IssuesView 局部样式（复用 legacy tsk-* 存量类 + 本视图增量） ═══ */
.isk {
  max-width: none;
  height: calc(100vh - 52px);
  display: flex;
  flex-direction: column;
}
.isk .loading,
.isk .error {
  padding: 40px;
  text-align: center;
}
/* 部署 URL：标题旁的仓库级链接，编辑态在行内展开 */
.isk-deploy {
  display: flex;
  align-items: center;
  gap: 6px;
}
.isk-deploy-label {
  font-size: 12px;
  color: var(--t3, #86868b);
}
.isk-deploy-input {
  flex: none;
  width: min(320px, 40vw);
  padding: 5px 8px;
  border: 0.5px solid var(--b, #ccc);
  border-radius: 8px;
  font-size: 12px;
  background: var(--c, #fff);
  color: var(--t, #1d1d1f);
}
.isk-deploy-btn {
  padding: 4px 14px;
  font-size: 12px;
}
.isk-deploy-link,
.isk-deploy-empty {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border-radius: 8px;
  font-size: 15px;
  text-decoration: none;
}
.isk-deploy-link:hover,
.isk-deploy-empty:hover {
  background: var(--wb-hover, #0000000d);
}
.isk-deploy-empty {
  cursor: pointer;
  color: var(--t3, #86868b);
  opacity: 0.7;
}
.isk-deploy-empty:hover {
  opacity: 1;
}
/* 视图 Tab（我的需求/仓库全部） */
.isk-viewtabs {
  display: inline-flex;
  gap: 2px;
  margin-top: 8px;
  padding: 2px;
  border-radius: 999px;
  background: var(--chip-bg);
  border-bottom: none;
}
.isk-viewtabs button {
  border: none;
  border-radius: 999px;
  padding: 6px 16px;
  font-size: 13px;
  font-weight: 600;
  color: var(--t2, #3a3a3c);
  background: transparent;
  cursor: pointer;
  font-family: inherit;
}
.isk-viewtabs button.on {
  color: #fff;
  background: var(--a, #0071e3);
}
.isk-viewtabs button:not(.on):hover {
  color: var(--t);
  background: var(--hover-row);
}
/* 筛选 popover */
.isk-pop-wrap {
  position: relative;
  display: inline-flex;
  align-items: center;
  flex-shrink: 0;
}
.isk-filter-btn {
  border: 1px solid var(--b);
  border-radius: 10px;
  padding: 4px 14px;
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
  background: var(--c);
  color: var(--t);
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.isk-filter-btn:hover {
  background: var(--hover-row);
  border-color: var(--t3);
}
.isk-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #3b82f6;
}
.isk-filter-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  max-width: 320px;
  padding: 4px 6px 4px 10px;
  border: 1px solid var(--b);
  border-radius: 999px;
  font-size: 11px;
  color: var(--t3);
  background: var(--chip-bg);
  flex-shrink: 0;
}
.isk-filter-chip-txt {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.isk-filter-chip-x {
  border: none;
  background: none;
  padding: 0 4px;
  font-size: 11px;
  line-height: 1;
  cursor: pointer;
  color: var(--t3);
}
.isk-filter-chip-x:hover {
  color: var(--t);
}
.isk-popover {
  position: absolute;
  top: calc(100% + 4px);
  left: 0;
  background: var(--c, #fff);
  border: 0.5px solid var(--b, #e5e5ea);
  border-radius: 12px;
  box-shadow: 0 4px 20px rgba(0, 0, 0, 0.1);
  padding: 12px;
  min-width: 220px;
  max-height: 440px;
  overflow-y: auto;
  z-index: 50;
}
.isk-pop-right {
  left: auto;
  right: 0;
  min-width: 140px;
  padding: 8px;
}
.isk-pop-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
  padding-bottom: 6px;
  border-bottom: 0.5px solid var(--b, #e8e8ed);
  font-size: 11px;
  font-weight: 600;
  color: var(--t, #1d1d1f);
}
.isk-pop-head button {
  border: none;
  background: none;
  cursor: pointer;
  font-size: 14px;
  color: var(--t3, #86868b);
  padding: 2px 6px;
  border-radius: 6px;
  line-height: 1;
}
.isk-pop-sec {
  font-size: 10px;
  font-weight: 600;
  color: var(--t3, #86868b);
  text-transform: uppercase;
  letter-spacing: 0.5px;
  margin-bottom: 6px;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.isk-pop-body {
  display: flex;
  flex-direction: column;
  gap: 3px;
  margin-bottom: 12px;
}
/* 场景筛选等长选项列表：超出可视高度改为内部滚动，替代旧的条数阈值（SCENE_SEARCH_MIN） */
.isk-pop-scroll {
  max-height: 40vh;
  overflow-y: auto;
}
.isk-scene-search {
  width: 100%;
  box-sizing: border-box;
  padding: 5px 8px;
  margin-bottom: 3px;
  border: 0.5px solid var(--b, #e5e5ea);
  border-radius: 8px;
  font-size: 12px;
  background: var(--bg, #f5f5f7);
  color: var(--t, #1d1d1f);
}
.isk-chk {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 6px;
  border-radius: 6px;
  cursor: pointer;
  font-size: 12px;
  color: var(--t3, #86868b);
}
.isk-chk.on {
  background: rgba(59, 130, 246, 0.06);
}
.isk-box {
  width: 14px;
  height: 14px;
  border-radius: 4px;
  border: 1.5px solid var(--b, #d0d7de);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 9px;
  color: var(--on-accent);
  flex-shrink: 0;
}
.isk-box.on {
  border-color: #3b82f6;
  background: #3b82f6;
}
.isk-cnt {
  font-size: 11px;
  margin-left: auto;
}
.isk-sort-btn {
  width: 100%;
  padding: 6px 8px;
  border: 0.5px solid var(--b, #e5e5ea);
  border-radius: 10px;
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
  background: var(--c);
  color: var(--t, #1d1d1f);
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
}
.isk-vopt {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 8px;
  border-radius: 8px;
  cursor: pointer;
  font-size: 12px;
  color: var(--t, #1d1d1f);
}
.isk-vopt.on {
  background: rgba(59, 130, 246, 0.06);
}
.isk-vcheck {
  margin-left: auto;
  color: #3b82f6;
  font-size: 12px;
}
.isk-caret {
  font-size: 9px;
  color: var(--t3, #86868b);
}
/* 搜索 */
.isk-searchwrap {
  display: flex;
  justify-content: center;
  margin: 8px 0 4px;
  flex-shrink: 0;
}
.isk-searchbox {
  position: relative;
  width: 100%;
  max-width: 400px;
}
.isk-search-ic {
  position: absolute;
  left: 14px;
  top: 50%;
  transform: translateY(-50%);
  font-size: 13px;
  color: var(--t3, #86868b);
  pointer-events: none;
}
.isk-searchbox input {
  width: 100%;
  padding: 9px 14px 9px 36px;
  border: 0.5px solid var(--b, #e5e5ea);
  border-radius: 12px;
  font-size: 13px;
  background: var(--c, #fff);
  color: var(--t, #1d1d1f);
  outline: none;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
}
.isk-searchbox input:focus {
  border-color: rgba(59, 130, 246, 0.4);
  box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.08);
}
/* 布局 */
.isk-layout {
  flex: 1;
  min-height: 0;
}
.isk-list {
  display: flex;
  flex-direction: column;
  overflow: hidden;
  height: 100%;
  padding: 12px 12px 0;
  box-sizing: border-box;
}
#pageContent .isk .isk-list {
  border: none;
  box-shadow: none;
}
.isk:has(> .isk-layout > .isk-list > .wb-table-scroll) {
  height: auto;
}
.isk:has(> .isk-layout > .isk-list > .wb-table-scroll) > .isk-layout {
  flex: 0 0 auto;
}
.isk:has(> .isk-layout > .isk-list > .wb-table-scroll) > .isk-layout > .isk-list {
  height: auto;
  overflow: visible;
}
.isk-list > .wb-table-scroll {
  flex: 0 0 auto;
  min-height: 0;
  width: 100%;
  overflow-x: auto;
  overflow-y: visible;
}
.isk-list > .isk-list-emp {
  flex: 1 1 auto;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
}
.isk-list > .tiny-pager {
  flex: 0 0 auto;
}
/* ═══ 列表分页（对齐工作台原型 TinyVUE pager 样式） ═══ */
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
.tiny-pager__pages li.is-active {
  background: #f0f0f0;
  color: #1d1d1f;
  font-weight: 700;
}
.tiny-pager__pages li.is-active:hover {
  background: #f0f0f0;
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
    padding: 12px 0 4px;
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
/* PR 药丸 */
.isk-pr-pill {
  font-size: 10px;
  font-weight: 500;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(175, 82, 222, 0.1);
  color: #af52de;
  border: 1px solid rgba(175, 82, 222, 0.2);
}
/* 详情卡（v-html 内容） */
.isk :deep(.isk-card) {
  background: var(--c);
  border-radius: 14px;
  border: none;
  box-shadow:
    0 1px 2px rgba(0, 0, 0, 0.04),
    0 3px 10px rgba(0, 0, 0, 0.03);
  padding: 14px 16px;
  margin-bottom: 12px;
}
.isk :deep(.isk-card-rel) {
  position: relative;
}
.isk :deep(.isk-card-tt) {
  font-size: 12px;
  font-weight: 600;
  color: var(--t3, #86868b);
  text-transform: uppercase;
  letter-spacing: 0.5px;
  margin-bottom: 10px;
}
.isk :deep(.isk-card-tt[data-isk-noop]) {
  cursor: default;
}
.isk :deep(.isk-row) {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 6px 0;
  border-bottom: 0.5px solid rgba(0, 0, 0, 0.04);
  font-size: 12px;
}
.isk :deep(.isk-row span) {
  color: var(--t3, #86868b);
  font-weight: 400;
}
.isk :deep(.isk-row b) {
  font-size: 13px;
  color: var(--t, #1d1d1f);
  font-weight: 500;
  text-align: right;
  max-width: 60%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.isk :deep(.isk-row-col) {
  flex-direction: column;
  align-items: flex-start;
}
.isk :deep(.isk-row-last) {
  border-bottom: none;
}
.isk :deep(.isk-desc) {
  font-size: 13px;
  color: var(--t2, #3a3a3c);
  line-height: 1.5;
  white-space: pre-wrap;
  width: 100%;
}
.isk-detail-card :deep(.isk-desc-toggle) {
  display: none;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--a, #0071e3);
  font-size: 12px;
  font-weight: 500;
  line-height: 1.5;
  cursor: pointer;
}
.isk-detail-card.isk-desc-overflow :deep(.isk-desc-toggle) {
  display: inline-flex;
}
.isk-detail-card :deep(.isk-desc-toggle):hover {
  text-decoration: underline;
}
.isk-detail-card :deep(.isk-desc-toggle-less) {
  display: none;
}
.isk-detail-card.isk-desc-open :deep(.isk-desc-toggle-more) {
  display: none;
}
.isk-detail-card.isk-desc-open :deep(.isk-desc-toggle-less) {
  display: inline;
}
.isk :deep(.isk-link) {
  color: var(--a, #0071e3);
  text-decoration: none;
  font-weight: 500;
}
.isk-muted {
  font-size: 12px;
  color: var(--t3, #86868b);
}
/* 附件 */
.isk-attach-card {
  background: var(--c);
  border-radius: 14px;
  border: none;
  box-shadow:
    0 1px 2px rgba(0, 0, 0, 0.04),
    0 3px 10px rgba(0, 0, 0, 0.03);
  padding: 14px 16px;
  margin-bottom: 12px;
}
.isk-attach-card .isk-card-tt {
  font-size: 12px;
  font-weight: 600;
  color: var(--t3, #86868b);
  text-transform: uppercase;
  letter-spacing: 0.5px;
  margin-bottom: 10px;
}
.isk-attach-list {
  min-height: 30px;
}
.isk-attach-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 0;
  border-bottom: 0.5px solid rgba(0, 0, 0, 0.04);
  font-size: 12px;
}
.isk-attach-item a {
  color: var(--a, #0071e3);
  text-decoration: none;
  flex: 1;
}
.isk-attach-thumb {
  width: 32px;
  height: 32px;
  object-fit: cover;
  border-radius: 6px;
}
.isk-attach-clip {
  margin-right: 0;
}
.isk-attach-del {
  margin-left: 6px;
  font-size: 11px;
  color: var(--r, #ff3b30);
  background: none;
  border: none;
  cursor: pointer;
  padding: 2px 4px;
}
.isk-upload-label {
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 4px 10px;
  border-radius: 8px;
  border: 0.5px solid rgba(0, 113, 227, 0.3);
  font-size: 12px;
  color: var(--a, #0071e3);
  width: fit-content;
  margin-top: 10px;
}
.isk-upload-label:hover {
  background: rgba(0, 113, 227, 0.06);
}
/* 操作按钮行 */
.isk-actions {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  justify-content: flex-start;
  margin-top: 12px;
}
.isk-actions .tsk-btn {
  padding: 4px 14px;
  font-size: 12px;
}
/* 全局皮肤把 .tsk-btn-ghost 固定为白底墨字、把 .tsk-btn-primary 固定为墨色实底，
   这里要压过它，才保得住管理员的绿灯与删除的红灯 */
.tsk-btn.tsk-btn-primary.isk-admin-btn {
  background: var(--g-fill) !important;
  border-color: transparent !important;
  color: var(--on-accent) !important;
}
.tsk-btn.tsk-btn-primary.isk-admin-btn:hover {
  background: var(--g-fill) !important;
  border-color: transparent !important;
  color: var(--on-accent) !important;
}
.tsk-btn.tsk-btn-ghost.isk-danger {
  background: var(--c, #fff) !important;
  border-color: var(--r) !important;
  color: var(--r) !important;
}
.tsk-btn.tsk-btn-ghost.isk-danger:hover {
  background: var(--r) !important;
  border-color: var(--r) !important;
  color: var(--on-accent) !important;
}
/* 流水线卡片内部 */
.isk-pipeline-card {
  margin-top: 12px;
}
.isk-state-loading {
  text-align: center;
  padding: 20px;
}
.isk-state-card .isk-state-body {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.isk-state-retry {
  height: 26px;
  padding: 0 12px;
  font-size: 12px;
}

/* Issue #539：需求级待审横幅（阶段执行完成 ≠ 需求/生产发布完成） */
.isk :deep(.isk-review-banner) {
  font-size: 11px;
  color: #ff9f0a;
  background: rgba(255, 159, 10, 0.08);
  border-radius: 10px;
  padding: 8px 12px;
  margin-bottom: 10px;
  display: flex;
  align-items: center;
  gap: 6px;
  line-height: 1.5;
}
.isk :deep(.isk-review-ic) {
  font-size: 13px;
}
/* Issue #539：SRE 验收结论引用块 */
.isk :deep(.isk-sre-summary) {
  font-size: 12px;
  color: var(--t2, #3a3a3c);
  line-height: 1.6;
  background: rgba(0, 0, 0, 0.02);
  border-radius: 8px;
  padding: 10px 12px;
  white-space: pre-wrap;
}
.isk :deep(.isk-sre-muted) {
  font-size: 11px;
  color: var(--t3, #86868b);
}
.isk :deep(.isk-sre-tref) {
  font-size: 10px;
  color: var(--t3, #86868b);
  margin-top: 6px;
}
.isk :deep(.isk-flowbar) {
  display: flex;
  align-items: center;
  margin-bottom: 16px;
  padding: 10px;
  background: rgba(0, 0, 0, 0.02);
  border-radius: 10px;
}
.isk :deep(.isk-fnode) {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
  flex: 1;
  min-width: 0;
}
.isk :deep(.isk-fdot) {
  width: 24px;
  height: 24px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--on-accent);
  font-size: 11px;
  font-weight: 600;
  flex-shrink: 0;
  position: relative;
}
.isk :deep(.isk-flbl) {
  font-size: 9px;
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 100%;
}
.isk :deep(.isk-fline) {
  height: 2px;
  flex: 0 0 14px;
  border-radius: 1px;
  margin-top: -12px;
}
/* 事件历史表：节点 / 时间 / 事件 */
.isk :deep(.isk-evtable) {
  width: 100%;
  border-collapse: collapse;
}
.isk :deep(.isk-evtable th) {
  padding: 4px 8px 6px;
  font-size: 10px;
  font-weight: 500;
  color: var(--t3, #86868b);
  text-align: left;
  border-bottom: 1px solid rgba(0, 0, 0, 0.06);
}
.isk :deep(.isk-evtable td) {
  padding: 8px;
  border-bottom: 1px solid rgba(0, 0, 0, 0.04);
  vertical-align: top;
}
.isk :deep(.isk-evtr:last-child td) {
  border-bottom: none;
}
.isk :deep(.isk-evtr[data-isk-jump]) {
  cursor: pointer;
}
.isk :deep(.isk-evtr[data-isk-jump]:hover) {
  background: rgba(0, 0, 0, 0.03);
}
.isk :deep(.isk-evt-node) {
  white-space: nowrap;
}
.isk :deep(.isk-evt-none) {
  padding: 16px 8px;
  text-align: center;
  color: var(--t3, #86868b);
}
.isk :deep(.isk-evt-tag) {
  font-size: 11px;
  font-weight: 600;
}
.isk :deep(.isk-evt-time) {
  font-size: 10px;
  color: var(--t3, #86868b);
  white-space: nowrap;
}
.isk :deep(.isk-evt-title) {
  font-size: 11px;
  color: var(--t2, #3a3a3c);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.isk :deep(.isk-evt-sum) {
  font-size: 10px;
  color: var(--t3, #86868b);
  margin-top: 2px;
  overflow: hidden;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}
/* 列表「任务」列：编号与标题同格（编号弱化，标题为主） */
.isk-cell-task {
  display: flex;
  align-items: baseline;
  gap: 8px;
  min-width: 0;
}
.isk-task-code {
  flex: none;
  font-size: 11px;
  color: var(--t3, #86868b);
  font-variant-numeric: tabular-nums;
}
.isk :deep(.isk-cross-badge) {
  font-size: 9px;
  color: var(--a, #0071e3);
  background: rgba(0, 113, 227, 0.08);
  border-radius: 999px;
  padding: 1px 6px;
}
/* 系统留痕折叠后在原事件行留下的「已重派 N 次」徽标（与跨场景徽标同量级） */
.isk :deep(.isk-retry-badge) {
  font-size: 9px;
  color: var(--t3, #86868b);
  /* 用既有灰阶令牌派生底色：暗色档与卡片同色，硬编码 rgba(0,0,0,.05) 会看不见 */
  background: color-mix(in srgb, var(--t3, #86868b) 12%, transparent);
  border-radius: 999px;
  padding: 1px 6px;
}
/* Agent 节点状态卡 */
.isk :deep(.isk-nodebar) {
  display: flex;
  align-items: center;
  padding: 10px;
  background: rgba(0, 0, 0, 0.02);
  border-radius: 10px;
}
.isk :deep(.isk-node) {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
  flex: 1;
  min-width: 0;
}
.isk :deep(.isk-node-dot) {
  width: 24px;
  height: 24px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--on-accent);
  font-size: 11px;
  font-weight: 600;
  flex-shrink: 0;
}
.isk :deep(.isk-node-lbl) {
  font-size: 9px;
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 100%;
}
.isk :deep(.isk-node-line) {
  height: 2px;
  flex: 0 0 14px;
  border-radius: 1px;
  margin-top: -12px;
}
/* 看板 */
.isk-boardwrap {
  position: relative;
  flex: 1;
  display: flex;
  gap: 10px;
  overflow-x: auto;
  padding-bottom: 4px;
  flex-shrink: 0;
  min-height: 0;
}
/* Issue #3734：会话失效横幅（顶部居中的可点击重新登录入口） */
.isk-session-banner {
  position: relative;
  z-index: 6;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 6px 12px;
  background: color-mix(in srgb, var(--c-issue) 14%, transparent);
  color: var(--c-issue);
  font-size: 12px;
}
.isk-session-banner .tsk-btn {
  padding: 1px 10px;
  font-size: 12px;
}
/* Issue #2649：整刷失败的软横幅（绝对定位于看板顶部，不挤占列宽） */
.isk-board-banner {
  position: absolute;
  z-index: 5;
  top: 2px;
  left: 50%;
  transform: translateX(-50%);
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 3px 12px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--c-issue) 14%, transparent);
  color: var(--c-issue);
  font-size: 12px;
  white-space: nowrap;
  backdrop-filter: blur(16px);
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.06);
}
.isk-board-banner .tsk-btn {
  padding: 1px 10px;
  font-size: 12px;
}
.isk-board-col {
  /* Issue #5539: 7 status columns x min 240px = 1740px, while a 1440 viewport
     gives the board ~1138px -- the last column is clipped in half with no
     scroll hint, which reads as "broken layout". Narrow the base to 168px
     (7 cols ~ 1124px) so 1440 fits on one screen; <=1280 still falls back
     to horizontal scrolling. */
  min-width: 152px;
  max-width: 300px;
  flex: 1 1 152px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  background: transparent;
  border-radius: 14px;
  border: 0.5px solid var(--b, #e8e8ed);
  height: 100%;
  overflow: hidden;
}
.isk-board-col.dim {
  opacity: 0.65;
}
.isk-board-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px 14px 10px;
  flex-shrink: 0;
}
.isk-board-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
}
.isk-board-name {
  font-weight: 600;
  font-size: 13px;
  color: var(--t, #1d1d1f);
  letter-spacing: -0.2px;
}
.isk-board-cnt {
  font-size: 11px;
  color: var(--t3, #86868b);
  font-weight: 500;
  background: rgba(0, 0, 0, 0.05);
  border-radius: 999px;
  padding: 1px 8px;
}
.isk-board-body {
  flex: 1;
  overflow-y: auto;
  min-height: 0;
  padding: 0 8px 8px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
/* Issue #1077-F：列底分屏提示 */
.isk-board-foot {
  padding: 8px 4px 4px;
  text-align: center;
  font-size: 11px;
  color: var(--t3, #86868b);
}
.isk-board-empty {
  padding: 24px 12px;
  text-align: center;
  color: var(--t3, #86868b);
  font-size: 12px;
}
.isk-bcard {
  position: relative;
  flex: 0 0 auto;
  min-height: 76px;
  background: var(--c, #fff);
  border: 0.5px solid var(--b, #e5e5ea);
  border-radius: 10px;
  padding: 10px 12px;
  cursor: pointer;
  transition: all 0.2s cubic-bezier(0.4, 0, 0.2, 1);
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
}
.isk-bcard:hover {
  border-color: rgba(59, 130, 246, 0.3);
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.06);
}
.isk-bcard.tsk-card-radar {
  overflow: hidden;
}
.isk-bcard-in {
  position: relative;
  z-index: 1;
}
.isk-bcard-top {
  /* Issue #5541: space-between pushed the open/closed badge to the middle of
     the card. Keep it left, next to the issue number; stage/PR/takeover pills
     stay right via the .isk-bcard-right wrapper (margin-left auto). */
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  margin-bottom: 4px;
}
.isk-bcard-left {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.isk-bcard-right {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.isk-bcard-top .isk-muted {
  font-size: 11px;
  font-weight: 500;
}
.isk-stage {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  font-size: 10px;
  font-weight: 600;
  border-radius: 4px;
  padding: 2px 6px;
}
.isk-bcard-title {
  margin: 0 0 6px;
  font-size: 13px;
  font-weight: 600;
  color: var(--t, #1d1d1f);
  line-height: 1.35;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.isk-bcard-meta {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 10px;
  color: var(--t3, #86868b);
}
.isk-bcard-meta .isk-ellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 120px;
}
.isk-bcard-meta span:last-child {
  margin-left: auto;
  white-space: nowrap;
}
/* 全屏详情页 */
.isk-detailpage {
  padding: 0;
  max-width: 720px;
  margin: 0 auto;
  flex: 1;
  overflow-y: auto;
}
/* 任务派发详情 */
.isk-dispatch-card {
  margin-top: 12px;
}
.isk-dispatch {
  padding-top: 10px;
  margin-top: 10px;
  border-top: 0.5px solid var(--b, #e3e6ee);
}
.isk-dispatch:first-of-type {
  border-top: none;
  margin-top: 0;
  padding-top: 0;
}
.isk-dispatch-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 12px;
  color: var(--t2, #3a3a3c);
}
.isk-dispatch-badge {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--bg2, #f2f3f7);
  color: var(--t2, #3a3a3c);
  font-size: 11px;
  font-weight: 600;
}
.isk-dispatch-target {
  margin-top: 8px;
  padding: 9px 11px;
  border: 0.5px solid var(--b, #e3e6ee);
  border-radius: 10px;
  background: var(--c, #fff);
}
.isk-dispatch-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 26px;
  font-size: 12px;
  line-height: 1.6;
}
.isk-dispatch-row > span:first-child {
  flex: 0 0 42px;
  color: var(--t3, #86868b);
}
.isk-dispatch-row b {
  font-weight: 500;
  color: var(--t, #1d1d1f);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.isk-dispatch-target .isk-link {
  cursor: pointer;
}
.isk-dispatch-target .isk-link:hover {
  text-decoration: underline;
}
.isk-dispatch-error {
  color: var(--r, #d93025);
  font-size: 11px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.isk-tko-pill {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 999px;
  background: #6d43c9;
  color: #fff;
  font-size: 11px;
  font-weight: 600;
  line-height: 1.4;
  white-space: nowrap;
  cursor: pointer;
}
.isk-tko-pill:hover {
  filter: brightness(1.1);
}
.isk-dp-head {
  display: flex;
  align-items: center;
  gap: 12px;
  padding-bottom: 6px;
}
.isk-dp-head .tsk-btn {
  padding: 6px 14px;
}
.isk-dp-title {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.isk-dp-actions {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  justify-content: flex-end;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--b, #e5e5ea);
  margin-bottom: 12px;
}
.isk-dp-actions .tsk-btn {
  padding: 4px 14px;
  font-size: 12px;
}
.isk-dp-actions .isk-act-ic {
  width: 14px;
  height: 14px;
  flex: none;
  fill: none;
  stroke: currentColor;
  stroke-width: 2;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.isk-dp-sep {
  align-self: center;
  width: 1px;
  height: 18px;
  margin: 0 2px;
  background: var(--b, #e5e5ea);
}
/* QA 审查 */
.isk :deep(.isk-verdict) {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 10px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
}
.isk :deep(.isk-verdict.pass) {
  background: rgba(52, 199, 89, 0.1);
  color: var(--g);
}
.isk :deep(.isk-verdict.fail) {
  background: rgba(255, 59, 48, 0.1);
  color: var(--r);
}
.isk :deep(.isk-verdict.neutral) {
  background: rgba(142, 142, 147, 0.1);
  color: #8e8e93;
}
.isk :deep(.isk-verdict.lg) {
  padding: 4px 10px;
  font-size: 12px;
  margin-bottom: 10px;
}
.isk :deep(.isk-scene-badge) {
  display: inline-flex;
  align-items: center;
  padding: 3px 10px;
  border-radius: 999px;
  background: rgba(0, 113, 227, 0.08);
  color: var(--a, #0071e3);
  font-size: 11px;
  margin-left: 6px;
}
.isk :deep(.isk-qa-running) {
  font-size: 10px;
  color: #ff9f0a;
  margin-left: 6px;
}
.isk :deep(.isk-qa-item) {
  line-height: 1.5;
}
.isk :deep(.isk-qa-sep) {
  margin-top: 14px;
  padding-top: 14px;
  border-top: 1px solid #f2f2f7;
}
.isk :deep(.isk-qa-head) {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  margin-bottom: 8px;
}
.isk :deep(.isk-qa-time) {
  font-size: 10px;
  color: var(--t3, #86868b);
  margin-left: auto;
}
.isk :deep(.isk-qa-body) {
  font-size: 12px;
  color: var(--t2, #3a3a3c);
  margin-bottom: 4px;
}
.isk :deep(.isk-qa-pre) {
  font-size: 12px;
  color: var(--t2, #3a3a3c);
  line-height: 1.6;
  background: rgba(0, 0, 0, 0.02);
  border-radius: 8px;
  padding: 10px 12px;
  white-space: pre-wrap;
}
.isk :deep(.isk-qa-small) {
  font-size: 12px;
}
/* 通用弹窗（创建/复制/PR介入/跨流水线） */
.isk-modal-ov {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.55);
  z-index: 1001;
  display: flex;
  align-items: center;
  justify-content: center;
}
.isk-modal {
  width: min(520px, 92vw);
  /* 2026-11-16：原来是 §23 统一玻璃（--glass-strong 85% 半透），跟输入框的实心白
     撞在一起显得脏；按主人要求把两者对调 —— 弹窗改实心亮面（--c），输入框改浅底（--bg）。 */
  background: var(--c, #fff);
  border: 0.5px solid var(--b, #d2d2d7);
  border-radius: 18px;
  padding: 18px 20px;
  box-shadow:
    0 18px 48px rgba(0, 0, 0, 0.28),
    0 2px 6px rgba(0, 0, 0, 0.1);
}
.isk-modal-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin: 0 0 14px;
}
.isk-modal-head h3 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--t, #1d1d1f);
}
.isk-modal-close {
  background: none;
  border: none;
  font-size: 18px;
  color: var(--t3, #86868b);
  cursor: pointer;
  padding: 0;
  line-height: 1;
}
.isk-modal-close:hover {
  color: var(--t, #1d1d1f);
}
.isk-modal-body {
  display: flex;
  flex-direction: column;
  gap: 10px;
  font-size: 13px;
}
.isk-modal-meta {
  font-size: 11px;
  color: var(--t3, #555);
}
.isk-modal-meta b {
  color: var(--t, #1d1d1f);
}
.isk-fld label {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 13px;
  color: var(--t2, #333);
}
/* label 是 column flex：标题文字与红色 * 必须包在同一行（.isk-fld-lbl）里，
   否则每个子节点各占一行，* 会另起一行（老页用 <div>13px</div> 包住这一行）。 */
.isk-fld-lbl {
  display: flex;
  align-items: center;
  gap: 2px;
  font-size: 13px;
}
.isk-fld-hint {
  font-size: 11px;
  color: var(--t3, #888);
}
.isk-fld input,
.isk-fld textarea,
.isk-fld select {
  padding: 7px 10px;
  border: 1px solid var(--b, #ccc);
  border-radius: 6px;
  /* 与弹窗对调：弹窗实心亮面(--c)、输入框浅底(--bg)，避免两块同色糊成一片 */
  background: var(--bg, #f5f5f7);
  color: var(--t, #111);
  font-size: 13px;
  font-family: inherit;
}
.isk-fld textarea {
  resize: vertical;
}
.isk-required {
  color: var(--r);
}
.isk-attach-row {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  min-height: 30px;
}
.isk-attach-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 8px;
  background: rgba(0, 113, 227, 0.06);
  border-radius: 6px;
  font-size: 11px;
}
.isk-attach-chip button {
  margin-left: 2px;
  color: var(--r, #ff3b30);
  background: none;
  border: none;
  cursor: pointer;
  font-size: 11px;
  padding: 0 2px;
}
.isk-modal-err {
  color: var(--r);
  font-size: 12px;
  background: rgba(255, 59, 48, 0.06);
  border: 0.5px solid rgba(255, 59, 48, 0.2);
  border-radius: 8px;
  padding: 8px 12px;
}
.isk-scene-warn {
  margin-top: 4px;
  padding: 8px 12px;
  border-radius: 8px;
  background: color-mix(in srgb, var(--c-warning) 8%, transparent);
  border: 1px solid color-mix(in srgb, var(--c-warning) 30%, transparent);
  font-size: 12px;
  color: var(--c-warning);
  line-height: 1.6;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.isk-scene-warn a {
  color: var(--a, #0071e3);
  text-decoration: none;
  cursor: pointer;
  font-weight: 600;
  white-space: nowrap;
}
.isk-modal-foot {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 18px;
}
.isk-cross-hint {
  font-size: 11px;
  color: var(--t3, #86868b);
  background: rgba(0, 113, 227, 0.04);
  border-radius: 8px;
  padding: 8px 12px;
}
/* 脉冲动画（老 _grapePulse 等价） */
@keyframes iskPulse {
  0%,
  100% {
    transform: scale(1);
    box-shadow: 0 0 0 0 rgba(59, 130, 246, 0.3);
  }
  50% {
    transform: scale(1.1);
    box-shadow: 0 0 0 6px rgba(59, 130, 246, 0);
  }
}
/* Running-node pulse. The animation declaration must live in this scoped
   block so the compiler renames it together with the @keyframes above; an
   inline style would keep the unhashed name and match nothing. */
.isk :deep(.isk-fdot.isk-pulse),
.isk :deep(.isk-node-dot.isk-pulse) {
  animation: iskPulse 1.2s ease-in-out infinite;
}
/* Issue #6789：PR 介入弹窗——诊断事实卡 + 动作卡片 + 处置表单 */
.isk-pr-diag {
  margin-bottom: 12px;
}
.isk-pr-wrap {
  white-space: pre-wrap;
  word-break: break-word;
  font-weight: 500;
}
.isk-pr-actions {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 12px;
}
.isk-pr-action {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 3px;
  text-align: left;
  padding: 10px 12px;
  border: 0.5px solid var(--b, #e3e6ee);
  border-radius: 10px;
  background: var(--c, #fff);
  cursor: pointer;
}
.isk-pr-action:hover {
  border-color: var(--a, #0071e3);
}
.isk-pr-action.is-blocked {
  opacity: 0.55;
  cursor: not-allowed;
}
.isk-pr-action-why {
  font-size: 11px;
  color: var(--t3, #86868b);
}
</style>
