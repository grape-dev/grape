<template>
  <div class="obv">
    <!-- ═══ 头部：标题 + 刷新控制 ═══ -->
    <div class="cd obv-shell">
      <div class="obv-head">
        <div class="obv-headleft">
          <h2 class="obv-title">{{ t('workbench_title') }}</h2>
          <button
            v-if="fbLoggedIn"
            type="button"
            class="bt bt-o bt-s obv-fb-entry"
            :title="t('fb.entry')"
            :aria-label="t('fb.entry')"
            @click="openFeedback()"
          >
            <span class="obv-fb-ico" aria-hidden="true">💭</span>
            <span class="obv-fb-full">
              <span class="obv-fb-main">{{ t('fb.entry') }}</span>
              <span class="obv-fb-sub">{{ t('fb.entry_sub') }}</span>
            </span>
          </button>
        </div>
        <div v-if="section === 'overview'" class="obv-headtools">
          <span class="ts t3">{{ lastUpdate }}</span>
          <span v-if="ovStale" class="ts t3 obv-stale">{{ ovStaleText }}</span>
          <span class="stabs obv-rangbar">
            <a
              v-for="r in ['1h', '6h', '24h', '7d']"
              :key="r"
              :class="{ ac: ovRange === r }"
              @click="switchOvRange(r)"
              >{{ r }}</a
            >
          </span>
          <button class="bt bt-o bt-s" @click="loadOverview()">{{ t('refresh') }}</button>
        </div>
        <div v-else class="obv-headtools">
          <span class="ts t3">{{ lastUpdate }}</span>
          <button class="bt bt-o bt-s" @click="headerRefresh()">{{ t('refresh') }}</button>
          <label v-if="section !== 'plugins'" class="ts t3 obv-autolbl"
            ><input v-model="autoOn" type="checkbox" style="margin: 0" @change="toggleAuto" />{{
              t('auto_refresh')
            }}</label
          >
        </div>
      </div>

      <!-- ═══ 页内大 Tab（三视图） ═══ -->
      <div class="obv-bigtabs">
        <a
          v-for="v in ['overview', 'devices', 'inspect', 'plugins']"
          :key="v"
          :class="{ on: section === v }"
          @click="switchSection(v)"
        >
          <div class="obv-tab-ic">
            <svg v-if="v === 'overview'" viewBox="0 0 24 24">
              <rect x="3" y="3" width="18" height="18" rx="2" />
              <path d="M3 9h18M9 21V9" />
            </svg>
            <svg v-else-if="v === 'devices'" viewBox="0 0 24 24">
              <rect x="3" y="4" width="18" height="12" rx="1.5" />
              <path d="M8 21h8M12 16v5" />
            </svg>
            <svg v-else-if="v === 'inspect'" viewBox="0 0 24 24">
              <path d="M9 6h11M9 12h11M9 18h11" />
              <path d="M4 6h.01M4 12h.01M4 18h.01" />
            </svg>
            <svg v-else viewBox="0 0 24 24">
              <path d="M9 3v4M15 3v4M7 7h10v5a5 5 0 01-10 0z" />
              <path d="M12 17v4" />
            </svg>
          </div>
          <div class="obv-tab-txt">
            <b class="obv-tab-t">{{ t('section.' + v) }}</b>
            <small class="obv-tab-h">{{ t('view_hint.' + v) }}</small>
          </div>
        </a>
      </div>

      <!-- ═══ 子 Tab（仅 inspect 有） ═══ -->
      <div v-if="subTabs.length > 1" class="stabs obv-subtabs">
        <a v-for="tb in subTabs" :key="tb" :class="{ ac: tab === tb }" @click="switchTab(tb)">{{
          t('tab.' + tb)
        }}</a>
      </div>

      <!-- ═══ 内容区 ═══ -->
      <div class="obv-content">
        <!-- 总览 -->
        <template v-if="section === 'overview'">
          <TinyLoadingTip v-if="ovLoading" :text="t('loading')" />
          <div v-else-if="ovError" class="error">{{ ovError }}</div>
          <template v-else>
            <!-- SLO 卡 -->
            <div v-html="sloCardHtml"></div>
            <div v-if="!ovLoading && !ovError" class="wb-obv-alertbar" v-html="bannerHtml"></div>
            <!-- KPI -->
            <div class="obv-kpigrid">
              <div class="cd obv-kpi">
                <div class="ts t3">{{ t('ov.kpi_queue') }}</div>
                <div class="obv-kpi-v">{{ ovKpiQueue }}</div>
              </div>
              <div class="cd obv-kpi">
                <div class="ts t3">{{ t('ov.kpi_success') }}</div>
                <div class="obv-kpi-v">{{ ovKpiSuccess }}</div>
              </div>
              <div class="cd obv-kpi">
                <div class="ts t3">{{ t('ov.kpi_p95') }}</div>
                <div class="obv-kpi-v">{{ ovKpiP95 }}</div>
              </div>
              <div class="cd obv-kpi">
                <div class="ts t3">{{ t('ov.kpi_engines') }}</div>
                <div class="obv-kpi-v">{{ ovKpiEngines }}</div>
              </div>
              <div class="cd obv-kpi">
                <div class="ts t3">{{ t('ov.kpi_tokens') }}</div>
                <div class="obv-kpi-v">{{ ovKpiTokens }}</div>
                <div class="ts t3">{{ t('ov.scope') }}{{ ovScopeRepos }}</div>
              </div>
            </div>
            <!-- 图表 -->
            <div class="obv-chartgrid">
              <div class="cd obv-chartbox">
                <div class="ts t3 obv-chart-lbl">{{ t('ov.chart_outcome') }}</div>
                <div v-if="ovChartEmpty('task_outcome')" class="obv-empty">{{ t('no_data') }}</div>
                <div v-else :ref="(el) => setChartEl('chartOutcome', el)" class="obv-chart240"></div>
              </div>
              <div class="cd obv-chartbox">
                <div class="ts t3 obv-chart-lbl">{{ t('ov.chart_model') }}</div>
                <div v-if="ovChartEmpty('model_share')" class="obv-empty">{{ t('no_data') }}</div>
                <div v-else :ref="(el) => setChartEl('chartModel', el)" class="obv-chart240"></div>
              </div>
              <div class="cd obv-chartbox">
                <div class="ts t3 obv-chart-lbl">{{ t('ov.chart_token') }}</div>
                <div v-if="ovChartEmpty('token_trend')" class="obv-empty">{{ t('no_data') }}</div>
                <div v-else :ref="(el) => setChartEl('chartToken', el)" class="obv-chart220"></div>
              </div>
            </div>
            <div class="obv-sec">
              <h2>{{ t('ov.issue_tokens') }}</h2>
              <span class="obv-sec-sub">{{ t('ov.issue_tokens_sub', { n: ovIssueTokens.length }) }}</span>
            </div>
            <div class="cd obv-itwrap">
              <div v-if="!ovIssueTokens.length" class="obv-empty">{{ t('no_data') }}</div>
              <table v-else class="obv-evtable obv-ittable">
                <thead>
                  <tr>
                    <th></th>
                    <th>{{ t('ov.col_issue') }}</th>
                    <th>{{ t('ov.col_repo') }}</th>
                    <th>{{ t('ov.col_tasks') }}</th>
                    <th>{{ t('ov.col_total') }}</th>
                    <th>{{ t('ov.col_input') }}</th>
                    <th>{{ t('ov.col_output') }}</th>
                    <th>{{ t('ov.col_cache_read') }}</th>
                    <th>{{ t('ov.col_cache_write') }}</th>
                    <th>{{ t('ov.col_cost') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <template v-for="it in ovIssueTokens" :key="it.issue_id">
                    <tr class="obv-itrow" @click="toggleOvIssue(it.issue_id)">
                      <td class="ts t3">{{ ovIssueOpen.has(it.issue_id) ? '▾' : '▸' }}</td>
                      <td>
                        <a
                          v-if="issueTokenUrl(it)"
                          :href="issueTokenUrl(it)"
                          target="_blank"
                          class="obv-issue-link"
                          @click.stop
                          >{{ it.issue_id || '—' }} ↗</a
                        >
                        <b v-else>{{ it.issue_id || '—' }}</b>
                        <span v-if="it.title" class="obv-issue-title">{{ it.title }}</span>
                      </td>
                      <td class="ts t3">{{ it.repo_key ? shortRepo(it.repo_key) : '—' }}</td>
                      <td class="ts t2">{{ it.tasks != null ? it.tasks : '—' }}</td>
                      <td class="ts t2">{{ tokNum(it.total) }}</td>
                      <td class="ts t2">{{ tokNum(it.input) }}</td>
                      <td class="ts t2">{{ tokNum(it.output) }}</td>
                      <td class="ts t2">{{ tokNum(it.cache_read) }}</td>
                      <td class="ts t2">{{ tokNum(it.cache_write) }}</td>
                      <td class="ts t2">{{ fmtCost(it.cost_usd) }}</td>
                    </tr>
                    <tr v-if="ovIssueOpen.has(it.issue_id)" class="obv-itdetail">
                      <td colspan="10">
                        <table class="obv-evtable">
                          <thead>
                            <tr>
                              <th>{{ t('ov.col_stage') }}</th>
                              <th>{{ t('ov.col_tasks') }}</th>
                              <th>{{ t('ov.col_total') }}</th>
                              <th>{{ t('ov.col_input') }}</th>
                              <th>{{ t('ov.col_output') }}</th>
                              <th>{{ t('ov.col_cache_read') }}</th>
                              <th>{{ t('ov.col_cache_write') }}</th>
                              <th>{{ t('ov.col_cost') }}</th>
                            </tr>
                          </thead>
                          <tbody>
                            <tr v-for="st in ovIssueStages(it.issue_id)" :key="st.stage">
                              <td>{{ st.stage || '—' }}</td>
                              <td class="ts t2">{{ st.tasks != null ? st.tasks : 0 }}</td>
                              <td class="ts t2">{{ tokNum(st.total) }}</td>
                              <td class="ts t2">{{ tokNum(st.input) }}</td>
                              <td class="ts t2">{{ tokNum(st.output) }}</td>
                              <td class="ts t2">{{ tokNum(st.cache_read) }}</td>
                              <td class="ts t2">{{ tokNum(st.cache_write) }}</td>
                              <td class="ts t2">{{ fmtCost(st.cost_usd) }}</td>
                            </tr>
                          </tbody>
                        </table>
                        <button class="bt bt-o bt-s obv-itopen" @click.stop="openIssueTasks(it)">
                          {{ t('ov.open_tasks') }}
                        </button>
                      </td>
                    </tr>
                  </template>
                </tbody>
              </table>
            </div>
          </template>
        </template>

        <!-- 设备与引擎 -->
        <template v-else-if="section === 'devices'">
<template v-if="tab === 'overview'">
          <TinyLoadingTip v-if="!obsLoaded" :text="t('loading')" />
          <template v-else>
            <div class="obv-sec">
              <h2>{{ t('worker_monitor') }}</h2>
              <span class="obv-sec-sub">{{
                t('online_count', {
                  count: (opsWorkers.online === null ? '—' : opsWorkers.online) +
                    '/' + (opsWorkers.total === null ? '—' : opsWorkers.total),
                })
              }}</span>
              <span v-if="opsStale" class="ts t3" style="margin-left: 8px; color: var(--o)">
                {{ opsFailedAt ? t('obs_stale_since', { time: opsFailedAt }) : t('obs_partial') }}
              </span>
            </div>
            <div class="obv-kpirow">
              <div class="obv-kpicell">
                <div class="obv-kpil">{{ t('worker_total') }}</div>
                <div class="obv-kpiv" style="obv-kpiv">{{ kpiVal(opsWorkers.total) }}</div>
              </div>
              <div class="obv-kpicell">
                <div class="obv-kpil">{{ t('online') }}</div>
                <div class="obv-kpiv" style="obv-kpiv">{{ kpiVal(opsWorkers.online) }}</div>
              </div>
              <div class="obv-kpicell">
                <div class="obv-kpil">{{ t('offline') }}</div>
                <div class="obv-kpiv" style="obv-kpiv">{{ kpiVal(opsWorkers.offline) }}</div>
              </div>
              <div class="obv-kpicell">
                <div class="obv-kpil">{{ t('engine_total') }}</div>
                <div class="obv-kpiv" style="color: var(--pu)">{{ kpiVal(opsRuntimes.total) }}</div>
              </div>
            </div>
            <div class="obv-wkgrid">
              <EmptyState
                v-if="!sortedWorkers.length"
                :title="
                  opsWorkers.total === null ? t('empty_worker_unavailable_title') : t('empty_worker_title')
                "
                :desc="
                  opsWorkers.total === null ? t('empty_worker_unavailable_desc') : t('empty_worker_desc')
                "
              />
              <div
                v-else-if="!pageWorkers.length"
                class="ts t2"
                style="padding: 12px"
                @click="workerPage = 0"
              >
                {{ t('page_empty_hint') }}
              </div>
              <div v-for="wk in pageWorkers" :key="wkKey(wk)" class="obv-wkcard">
                <div class="obv-wk-head">
                  <span class="obv-wk-dot">{{ healthDot(wk.health) }}</span>
                  <b class="obv-wk-name">{{ workerDisplayName(wk) }}</b>
                  <span class="obv-wk-health" :style="{ color: healthColor(wk.health) }">{{
                    t(wk.health || 'offline')
                  }}</span>
                </div>
                <div class="obv-wk-meta">
                  <div>IP: {{ wk.last_ip || '-' }}</div>
                  <div>
                    {{ t('heartbeat') }}: {{ fmtLocal(wk.last_seen_at || '').substring(11, 19) }}
                  </div>
                </div>
                <div
                  v-if="wk.metrics_stale"
                  class="ts t3"
                  style="margin: 2px 0 4px; color: var(--y)"
                >
                  {{ staleHint(wk) }}
                </div>
                <div v-for="b in workerBars(wk)" :key="b.label" class="obv-bar-row">
                  <span class="obv-bar-lbl">{{ b.label }}</span>
                  <div class="obv-bar-track">
                    <div
                      class="obv-bar-fill"
                      :style="{ width: Math.min(b.pct, 100) + '%', background: barColor(b.pct) }"
                    ></div>
                  </div>
                  <span class="obv-bar-val" :style="{ color: barColor(b.pct) }">{{ b.text }}</span>
                </div>
              </div>
            </div>
            <div v-if="sortedWorkers.length" class="tiny-pager tiny-pager__number" role="navigation" :aria-label="t('pager.nav')">
              <div class="tiny-pager__group tiny-pager__pull-left">
                <div class="tiny-pager__total"><span>{{ t('pager.total') }}</span><span class="tiny-pager__total-num">{{ sortedWorkers.length }}</span></div>
              </div>
              <div class="tiny-pager__group tiny-pager__sizes">
                <select :value="workerPageSize" class="tiny-pager__size-select" :aria-label="t('pager.size')" @change="setWorkerPageSize">
                  <option v-for="n in [10, 20, 50, 100]" :key="n" :value="n">{{ n }}</option>
                </select>
              </div>
              <button type="button" class="tiny-pager__btn-prev" :title="t('pager.prev')" :aria-label="t('pager.prev')" :disabled="workerPage === 0" @click="workerPage--">
                <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M5.42 7.42c-.31.32-.31.83 0 1.14l4.1 4.1c.23.23.62.23.85 0a.61.61 0 0 0 0-.85L6.56 8l3.81-3.83c.21-.2.23-.53.06-.76-.23-.24-.67-.3-.91-.08l-4.1 4.09Z"></path></svg>
              </button>
              <div class="tiny-pager__group">
                <ul class="tiny-pager__pages">
                  <li
                    v-for="n in workerPageButtons"
                    :key="n"
                    role="button"
                    tabindex="0"
                    :class="{ 'is-active': n === workerPage + 1, 'is-ellipsis': n === '...' }"
                    :aria-current="n === workerPage + 1 ? 'page' : undefined"
                    @click="n !== '...' && (workerPage = n - 1)"
                  >
                    {{ n }}
                  </li>
                </ul>
              </div>
              <button type="button" class="tiny-pager__btn-next" :title="t('pager.next')" :aria-label="t('pager.next')" :disabled="workerPage >= workerTotalPages - 1" @click="workerPage++">
                <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M10.56 7.43c.32.31.32.82 0 1.13l-4.1 4.1c-.23.24-.61.24-.85 0a.61.61 0 0 1 0-.85L9.43 8 5.61 4.18a.607.607 0 0 1-.06-.78l.06-.07c.24-.24.62-.24.85 0l4.1 4.1Z"></path></svg>
              </button>
              <div class="tiny-pager__group">
                <div class="tiny-pager__goto">
                  <span class="tiny-pager__goto-text">{{ t('pager.goto') }}</span>
                  <input v-model="workerGotoDraft" type="text" inputmode="numeric" :aria-label="t('pager.goto_page')" @change="applyWorkerGoto" @keydown.enter.prevent="applyWorkerGoto" />
                  <span class="tiny-pager__goto-text tiny-pager__goto-text-sufix">{{ t('pager.unit') }}</span>
                </div>
              </div>
            </div>
            <!-- Runtime 引擎表 -->
            <div class="obv-sec">
              <h2>{{ t('runtime_engine') }}</h2>
              <span class="obv-sec-sub">{{
                t('runtime_subtitle', {
                  online: opsRuntimes.online || 0,
                  total: opsRuntimes.total || 0,
                })
              }}</span>
            </div>
            <template v-if="sortedRuntimes.length">
              <div class="obv-rtfilter">
                <input
                  v-model="rtSearch"
                  type="text"
                  class="obv-rtsearch"
                  :placeholder="t('search_engine_placeholder')"
                  @input="runtimePage = 0"
                />
                <select v-model="rtDeviceFilter" class="obv-rtsel" @change="runtimePage = 0">
                  <option value="">{{ t('all_devices') }}</option>
                  <option v-for="d in availDevices" :key="d" :value="d">{{ d }}</option>
                </select>
                <span class="ts t3">{{ filteredRuntimes.length }}/{{ sortedRuntimes.length }}</span>
              </div>
              <div v-if="pageRuntimes.length" class="tw">
                <table>
                  <thead>
                    <tr>
                      <th>{{ t('col_engine') }}</th>
                      <th>{{ t('col_version') }}</th>
                      <th>{{ t('col_health') }}</th>
                      <th>{{ t('col_health_score') }}</th>
                      <th>{{ t('col_busy') }}</th>
                      <th>{{ t('col_avg_duration') }}</th>
                      <th>{{ t('col_token') }}</th>
                      <th>{{ t('col_probe') }}</th>
                      <th>{{ t('col_mode') }}</th>
                      <th>{{ t('col_device') }}</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr
                      v-for="rti in pageRuntimes"
                      :key="rti.id"
                      class="obv-rtrow"
                      @click="openSessionModal(rti)"
                    >
                      <td>
                        <span class="obv-eng">
                          <span class="dot" :class="healthDotClass(rti.health)"></span>
                          <span>{{ rti.name }}</span>
                        </span>
                      </td>
                      <td class="mono">{{ rti.version || '-' }}</td>
                      <td>{{ t(rti.health || 'offline') }}</td>
                      <td class="ts t3" v-html="healthScoreHtml(rti)"></td>
                      <td :style="{ color: loadColor(rti) }">
                        {{ rti.running || 0 }}/{{ rti.max_concurrent || 0 }}
                      </td>
                      <td :style="{ color: avgDurColor(rti) }">{{ avgDurStr(rti) }}</td>
                      <td class="ts t2">{{ tokForEngine(rti.id) }}</td>
                      <td :title="rti.probe_error || ''">
                        <span class="tag" :class="probeTagClass(rti.probe_status)">
                          {{ probeIcon(rti.probe_status) }}
                          {{ probeStr(rti.probe_status, rti.probe_latency) }}
                        </span>
                      </td>
                      <td>{{ rti.mode === 'local' ? t('mode_local') : t('mode_remote') }}</td>
                      <td class="mono">
                        {{ rti.device_name ? workerDisplayName({ name: rti.device_name }) : '-' }}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <EmptyState
                v-else
                kind="search"
                :title="t('empty_search_title')"
                :desc="t('empty_search_desc')"
              >
                <button class="bt bt-o" @click="clearRuntimeFilters">{{ t('empty_clear') }}</button>
              </EmptyState>
              <div
                v-if="filteredRuntimes.length"
                class="tiny-pager tiny-pager__number"
                role="navigation"
                :aria-label="t('pager.nav')"
              >
                <div class="tiny-pager__group tiny-pager__pull-left">
                  <div class="tiny-pager__total"><span>{{ t('pager.total') }}</span><span class="tiny-pager__total-num">{{ filteredRuntimes.length }}</span></div>
                </div>
                <div class="tiny-pager__group tiny-pager__sizes">
                  <select :value="runtimePageSize" class="tiny-pager__size-select" :aria-label="t('pager.size')" @change="setRuntimePageSize">
                    <option v-for="n in [10, 20, 50, 100]" :key="n" :value="n">{{ n }}</option>
                  </select>
                </div>
                <button type="button" class="tiny-pager__btn-prev" :title="t('pager.prev')" :aria-label="t('pager.prev')" :disabled="runtimePage === 0" @click="runtimePage--">
                  <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M5.42 7.42c-.31.32-.31.83 0 1.14l4.1 4.1c.23.23.62.23.85 0a.61.61 0 0 0 0-.85L6.56 8l3.81-3.83c.21-.2.23-.53.06-.76-.23-.24-.67-.3-.91-.08l-4.1 4.09Z"></path></svg>
                </button>
                <div class="tiny-pager__group">
                  <ul class="tiny-pager__pages">
                    <li
                      v-for="n in runtimePageButtons"
                      :key="n"
                      role="button"
                      tabindex="0"
                      :class="{ 'is-active': n === runtimePage + 1, 'is-ellipsis': n === '...' }"
                      :aria-current="n === runtimePage + 1 ? 'page' : undefined"
                      @click="n !== '...' && (runtimePage = n - 1)"
                    >
                      {{ n }}
                    </li>
                  </ul>
                </div>
                <button type="button" class="tiny-pager__btn-next" :title="t('pager.next')" :aria-label="t('pager.next')" :disabled="runtimePage >= runtimeTotalPages - 1" @click="runtimePage++">
                  <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M10.56 7.43c.32.31.32.82 0 1.13l-4.1 4.1c-.23.24-.61.24-.85 0a.61.61 0 0 1 0-.85L9.43 8 5.61 4.18a.607.607 0 0 1-.06-.78l.06-.07c.24-.24.62-.24.85 0l4.1 4.1Z"></path></svg>
                </button>
                <div class="tiny-pager__group">
                  <div class="tiny-pager__goto">
                    <span class="tiny-pager__goto-text">{{ t('pager.goto') }}</span>
                    <input v-model="runtimeGotoDraft" type="text" inputmode="numeric" :aria-label="t('pager.goto_page')" @change="applyRuntimeGoto" @keydown.enter.prevent="applyRuntimeGoto" />
                    <span class="tiny-pager__goto-text tiny-pager__goto-text-sufix">{{ t('pager.unit') }}</span>
                  </div>
                </div>
              </div>
            </template>
            <EmptyState v-else :title="t('no_engine')" :desc="t('empty_engine_desc')" />
          </template>
</template>
      <template v-else>
        <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 12px">
          <input
            v-model="sbx.searchQ"
            class="obv-sbxsearch"
            :placeholder="t('sbx.sbx_search_ph')"
            :title="t('sbx.sbx_search_tip')"
            @keyup.enter="sbxFilter()"
          />
          <select v-model="sbx.providerFilter" class="obv-sbxsel" @change="sbxFilter()">
            <option :value="0">{{ t('sbx.sbx_all_platforms') }}</option>
            <option v-for="p in sbx.providers" :key="p.id" :value="p.id">{{ p.name }}</option>
          </select>
          <select v-model="sbx.stateFilter" class="obv-sbxsel" @change="sbxFilter()">
            <option value="">{{ t('sbx.sbx_all_states') }}</option>
            <option v-for="st in ['running', 'killed', 'kill_failed', 'stale', 'creating', 'setup_failed']" :key="st" :value="st">{{ sbxStateLabel(st) }}</option>
          </select>
          <button class="bt bt-o bt-s" @click="sbxFilter()">{{ t('sbx.sbx_search_btn') }}</button>
          <button class="bt bt-o bt-s" @click="sbxLoad()">{{ t('sbx.sbx_refresh') }}</button>
        </div>
        <EmptyState
          v-if="!sbx.rows.length"
          :kind="sbxFilterActive ? 'search' : 'empty'"
          :title="sbxFilterActive ? t('empty_search_title') : t('sbx.sbx_empty')"
          :desc="sbxFilterActive ? t('empty_search_desc') : t('sbx.sbx_empty_desc')"
        >
          <button v-if="sbxFilterActive" class="bt bt-o" @click="clearSbxFilters">
            {{ t('empty_clear') }}
          </button>
        </EmptyState>
        <div v-else class="tw">
          <table>
            <thead>
              <tr>
                <th>Sandbox ID</th>
                <th>Event</th>
                <th>{{ t('sbx.sbx_col_platform') }}</th>
                <th>{{ t('sbx.sbx_col_template') }}</th>
                <th>{{ t('sbx.sbx_col_engine') }}</th>
                <th>State</th>
                <th :title="t('sbx.sbx_init_tip')">{{ t('sbx.sbx_col_init') }}</th>
                <th>{{ t('sbx.sbx_col_created_by') }}</th>
                <th>{{ t('sbx.sbx_col_created_at') }}</th>
                <th>{{ t('sbx.sbx_col_last_refresh') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="s in sbx.rows" :key="s.sandbox_id">
                <td class="mono" :title="s.sandbox_id">{{ sbxTruncate(s.sandbox_id, 12) }}</td>
                <td>
                  <a
                    v-if="s.event_seq"
                    :href="'#event/' + s.event_seq"
                    style="color: var(--a); text-decoration: none; font-weight: 600"
                    >#{{ s.event_seq }}</a
                  >
                  <template v-else>{{ s.task_id ? sbxTruncate(s.task_id, 10) : '—' }}</template>
                </td>
                <td :title="s.provider">{{ s.provider }}</td>
                <td :title="s.template_id || s.template_name || ''">
                  {{ s.template_name || sbxTruncate(s.template_id, 14) || '—' }}
                </td>
                <td class="mono" :title="s.engine || ''">{{ s.engine || '—' }}</td>
                <td :style="{ color: sbxStateColor(s.state) }">
                  {{ sbxStateLabel(s.state)
                  }}<span
                    v-if="s.state === 'setup_failed' && s.last_error"
                    style="cursor: pointer; margin-left: 4px"
                    :title="t('sbx.sbx_view_error_tip')"
                    @click="sbxError.open = true; sbxError.id = s.sandbox_id; sbxError.text = s.last_error"
                    >⚠️</span>
                </td>
                <td>{{ s.agent_installed ? '✅' : '❌' }}</td>
                <td>{{ s.username || '—' }}</td>
                <td class="ts t3">{{ sbxFmtTime(s.created_at) }}</td>
                <td class="ts t3">{{ sbxFmtTime(s.last_refresh_at) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div
          v-if="sbx.rows.length"
          class="tiny-pager tiny-pager__number"
          role="navigation"
          :aria-label="t('pager.nav')"
        >
          <div class="tiny-pager__group tiny-pager__pull-left">
            <div class="tiny-pager__total">
              <span>{{ t('pager.total') }}</span><span class="tiny-pager__total-num">{{ sbx.total }}</span>
            </div>
          </div>
          <div class="tiny-pager__group tiny-pager__sizes">
            <select
              :value="sbx.pageSize"
              class="tiny-pager__size-select"
              :aria-label="t('pager.size')"
              @change="sbxSetPageSize"
            >
              <option v-for="n in [10, 20, 50, 100]" :key="n" :value="n">{{ n }}</option>
            </select>
          </div>
          <button
            type="button"
            class="tiny-pager__btn-prev"
            :title="t('pager.prev')"
            :aria-label="t('pager.prev')"
            :disabled="sbx.page <= 1"
            @click="sbxGoto(sbx.page - 1)"
          >
            <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M5.42 7.42c-.31.32-.31.83 0 1.14l4.1 4.1c.23.23.62.23.85 0a.61.61 0 0 0 0-.85L6.56 8l3.81-3.83c.21-.2.23-.53.06-.76-.23-.24-.67-.3-.91-.08l-4.1 4.09Z"></path></svg>
          </button>
          <div class="tiny-pager__group">
            <ul class="tiny-pager__pages">
              <li
                v-for="n in sbxPageButtons"
                :key="n"
                role="button"
                tabindex="0"
                :class="{ 'is-active': n === sbx.page, 'is-ellipsis': n === '...' }"
                :aria-current="n === sbx.page ? 'page' : undefined"
                @click="n !== '...' && sbxGoto(n)"
              >
                {{ n }}
              </li>
            </ul>
          </div>
          <button
            type="button"
            class="tiny-pager__btn-next"
            :title="t('pager.next')"
            :aria-label="t('pager.next')"
            :disabled="sbx.page >= sbxTotalPages"
            @click="sbxGoto(sbx.page + 1)"
          >
            <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M10.56 7.43c.32.31.32.82 0 1.13l-4.1 4.1c-.23.24-.61.24-.85 0a.61.61 0 0 1 0-.85L9.43 8 5.61 4.18a.607.607 0 0 1-.06-.78l.06-.07c.24-.24.62-.24.85 0l4.1 4.1Z"></path></svg>
          </button>
          <div class="tiny-pager__group">
            <div class="tiny-pager__goto">
              <span class="tiny-pager__goto-text">{{ t('pager.goto') }}</span>
              <input
                v-model="sbxGotoDraft"
                type="text"
                inputmode="numeric"
                :aria-label="t('pager.goto_page')"
                @change="sbxApplyGoto"
                @keydown.enter.prevent="sbxApplyGoto"
              />
              <span class="tiny-pager__goto-text tiny-pager__goto-text-sufix">{{ t('pager.unit') }}</span>
            </div>
          </div>
        </div>
      </template>
        </template>

        <!-- 插件观测（Issue #5516：趋势 + 明细分页 + 全引擎覆盖矩阵） -->
        <template v-else-if="section === 'plugins'">
          <TinyLoadingTip v-if="pgLoading" :text="t('loading')" />
          <div v-else-if="pgError" class="error">{{ pgError }}</div>
          <template v-else>
            <!-- 顶部工具行：覆盖矩阵开关 -->
            <div class="obv-pgtopbar">
              <label class="ts t3 obv-autolbl"
                ><input
                  v-model="pgIncludeDisabled"
                  type="checkbox"
                  style="margin: 0"
                  @change="loadPgCoverage()"
                />{{ t('pg.cov_show_disabled') }}</label
              >
            </div>
            <!-- KPI -->
            <div class="obv-kpigrid">
              <div class="cd obv-kpi">
                <div class="ts t3">{{ t('pg.kpi_calls') }}</div>
                <div class="obv-kpi-v">{{ (pgSummary.total_calls || 0).toLocaleString() }}</div>
              </div>
              <div class="cd obv-kpi">
                <div class="ts t3">{{ t('pg.kpi_failed') }}</div>
                <div class="obv-kpi-v">{{ (pgSummary.total_failed || 0).toLocaleString() }}</div>
              </div>
              <div class="cd obv-kpi">
                <div class="ts t3">{{ t('pg.kpi_plugins') }}</div>
                <div class="obv-kpi-v">{{ (pgSummary.plugins || []).length }}</div>
              </div>
              <div class="cd obv-kpi">
                <div class="ts t3">{{ t('pg.kpi_fail_rate') }}</div>
                <div class="obv-kpi-v">{{ pgFailRateText }}</div>
              </div>
            </div>
            <!-- 调用趋势（叠柱：调用/失败） -->
            <div class="cd obv-chartbox">
              <div class="obv-chart-head">
                <span class="ts t3 obv-chart-lbl">{{ t('pg.chart_trend') }}</span>
                <span class="stabs obv-rangbar">
                  <a
                    v-for="r in ['24h', '72h', '7d', '30d']"
                    :key="r"
                    :class="{ ac: pgRange === r }"
                    @click="setPgRange(r)"
                    >{{ r }}</a
                  >
                </span>
              </div>
              <div :ref="(el) => setChartEl('chartPgTrend', el)" class="obv-chart220"></div>
            </div>
            <!-- 按插件统计 -->
            <div class="cd">
              <div class="cd-h">
                <h2 class="ts t2">{{ t('pg.stats_title') }}</h2>
              </div>
              <EmptyState v-if="!pgStatsRows.length" :title="t('pg.empty')" :desc="t('pg.empty_desc')" />
              <div v-else class="tw">
                <table>
                  <thead>
                    <tr>
                      <th>{{ t('pg.stats_plugin') }}</th>
                      <th>{{ t('pg.stats_calls') }}</th>
                      <th>{{ t('pg.stats_failed') }}</th>
                      <th>{{ t('pg.stats_rate') }}</th>
                      <th>{{ t('pg.stats_avg') }}</th>
                      <th>{{ t('pg.stats_last') }}</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="p in pgStatsRows" :key="p.plugin">
                      <td style="font-weight: 600">{{ p.plugin }}</td>
                      <td>{{ p.calls }}</td>
                      <td :style="{ color: p.failed ? 'var(--r)' : 'var(--t2)' }">{{ p.failed }}</td>
                      <td>{{ pgRateText(p) }}</td>
                      <td class="ts t2">{{ p.avg_duration_ms }}</td>
                      <td class="ts t2">{{ pgFmtTime(p.last_called_at) }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
            <!-- 调用明细（分页 + 组合筛选） -->
            <div class="cd">
              <div class="cd-h">
                <h2 class="ts t2">{{ t('pg.detail_title') }}</h2>
                <span class="ts t3">{{ t('pg.detail_hint') }}</span>
              </div>
              <div class="obv-logfilter">
                <select v-model="pgFacetPlugin" class="obv-logsel" @change="pgApplyFilters()">
                  <option value="">{{ t('pg.filter_plugin') }}</option>
                  <option v-for="p in pgFacetPlugins" :key="p" :value="p">{{ p }}</option>
                </select>
                <select v-model="pgOutcome" class="obv-logsel" @change="pgApplyFilters()">
                  <option value="">{{ t('pg.filter_outcome') }}</option>
                  <option
                    v-for="oc in ['success', 'failed', 'timeout']"
                    :key="oc"
                    :value="oc"
                    >{{ t('pg.outcome_' + oc) }}</option
                  >
                </select>
                <input
                  v-model="pgQ"
                  type="text"
                  class="obv-logq"
                  :placeholder="t('pg.search_ph')"
                  @keydown.enter.exact.prevent="pgApplyFilters()"
                />
                <button class="bt bt-o bt-s" @click="pgApplyFilters()">{{ t('search') }}</button>
                <span class="ts t3">{{
                  t('pg.count_text', {
                    page: pgPage + 1,
                    pages: pgTotalPages,
                    total: pgTotal,
                  })
                }}</span>
              </div>
              <TinyLoadingTip v-if="pgDetailLoading" :text="t('loading')" />
              <EmptyState
                v-else-if="!pgItems.length"
                :kind="pgFilterActive ? 'search' : 'empty'"
                :title="pgFilterActive ? t('empty_search_title') : t('pg.empty')"
                :desc="pgFilterActive ? t('empty_search_desc') : t('pg.empty_desc')"
              >
                <button v-if="pgFilterActive" class="bt bt-o" @click="clearPgFilters">
                  {{ t('empty_clear') }}
                </button>
              </EmptyState>
              <div v-else class="tw">
                <table>
                  <thead>
                    <tr>
                      <th>{{ t('pg.col_time') }}</th>
                      <th>{{ t('pg.col_plugin') }}</th>
                      <th>{{ t('pg.col_command') }}</th>
                      <th>{{ t('pg.col_adapter') }}</th>
                      <th>{{ t('pg.col_outcome') }}</th>
                      <th>{{ t('pg.col_duration') }}</th>
                      <th>{{ t('pg.col_exit') }}</th>
                      <th>{{ t('pg.col_task') }}</th>
                      <th>{{ t('pg.col_engine') }}</th>
                      <th>{{ t('pg.col_repo') }}</th>
                    </tr>
                  </thead>
                  <tbody>
                    <template v-for="it in pgItems" :key="it.id">
                      <tr @click="pgToggleRow(it.id)" style="cursor: pointer">
                        <td class="ts t2">{{ pgFmtTime(it.ts) }}</td>
                        <td style="font-weight: 600">{{ it.plugin }}</td>
                        <td>{{ it.command || '—' }}</td>
                        <td class="ts t2">{{ it.adapter || '—' }}</td>
                        <td :style="{ color: pgOutcomeColor(it.outcome), fontWeight: 'bold' }">
                          {{ t('pg.outcome_' + (it.outcome || 'success')) }}
                        </td>
                        <td>{{ it.duration_ms }}</td>
                        <td :style="{ color: it.exit_code ? 'var(--r)' : 'var(--t2)' }">
                          {{ it.exit_code }}
                        </td>
                        <td class="ts t2">{{ it.task_id || '—' }}</td>
                        <td class="ts t2">{{ it.runtime_id || '—' }}</td>
                        <td class="ts t2" :title="it.repo_key">{{ shortRepo(it.repo_key) }}</td>
                      </tr>
                      <tr v-if="pgOpenRows.has(it.id)">
                        <td :colspan="10" style="background: var(--bg)">
                          <div class="obv-logbox">
                            <div class="obv-logline">
                              <span class="obv-logsrc">[{{ it.plugin }}]</span>
                              <span class="obv-logmsg">{{ it.error_json || '—' }}</span>
                            </div>
                          </div>
                        </td>
                      </tr>
                    </template>
                  </tbody>
                </table>
              </div>
            </div>
            <div
              v-if="pgItems.length"
              class="tiny-pager tiny-pager__number"
              role="navigation"
              :aria-label="t('pager.nav')"
            >
              <div class="tiny-pager__group tiny-pager__pull-left">
                <div class="tiny-pager__total">
                  <span>{{ t('pager.total') }}</span><span class="tiny-pager__total-num">{{ pgTotal }}</span>
                </div>
              </div>
              <div class="tiny-pager__group tiny-pager__sizes">
                <select
                  :value="pgPageSize"
                  class="tiny-pager__size-select"
                  :aria-label="t('pager.size')"
                  @change="pgSetPageSize"
                >
                  <option v-for="n in [10, 20, 50, 100]" :key="n" :value="n">{{ n }}</option>
                </select>
              </div>
              <button
                type="button"
                class="tiny-pager__btn-prev"
                :title="t('pager.prev')"
                :aria-label="t('pager.prev')"
                :disabled="pgPage <= 0"
                @click="pgGoPage(-1)"
              >
                <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M5.42 7.42c-.31.32-.31.83 0 1.14l4.1 4.1c.23.23.62.23.85 0a.61.61 0 0 0 0-.85L6.56 8l3.81-3.83c.21-.2.23-.53.06-.76-.23-.24-.67-.3-.91-.08l-4.1 4.09Z"></path></svg>
              </button>
              <div class="tiny-pager__group">
                <ul class="tiny-pager__pages">
                  <li
                    v-for="n in pgPageButtons"
                    :key="n"
                    role="button"
                    tabindex="0"
                    :class="{ 'is-active': n === pgPage + 1, 'is-ellipsis': n === '...' }"
                    :aria-current="n === pgPage + 1 ? 'page' : undefined"
                    @click="n !== '...' && pgGoto(n)"
                  >
                    {{ n }}
                  </li>
                </ul>
              </div>
              <button
                type="button"
                class="tiny-pager__btn-next"
                :title="t('pager.next')"
                :aria-label="t('pager.next')"
                :disabled="pgPage >= pgTotalPages - 1"
                @click="pgGoPage(1)"
              >
                <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M10.56 7.43c.32.31.32.82 0 1.13l-4.1 4.1c-.23.24-.61.24-.85 0a.61.61 0 0 1 0-.85L9.43 8 5.61 4.18a.607.607 0 0 1-.06-.78l.06-.07c.24-.24.62-.24.85 0l4.1 4.1Z"></path></svg>
              </button>
              <div class="tiny-pager__group">
                <div class="tiny-pager__goto">
                  <span class="tiny-pager__goto-text">{{ t('pager.goto') }}</span>
                  <input
                    v-model="pgGotoDraft"
                    type="text"
                    inputmode="numeric"
                    :aria-label="t('pager.goto_page')"
                    @change="pgApplyGoto"
                    @keydown.enter.prevent="pgApplyGoto"
                  />
                  <span class="tiny-pager__goto-text tiny-pager__goto-text-sufix">{{ t('pager.unit') }}</span>
                </div>
              </div>
            </div>
            <!-- 覆盖矩阵 -->
            <div class="cd">
              <div class="cd-h">
                <h2 class="ts t2">{{ t('pg.cov_title') }}</h2>
                <span class="ts t3">{{ t('pg.cov_hint') }}</span>
              </div>
              <EmptyState v-if="!pgCovRows.length" :title="t('pg.cov_empty')" :desc="t('pg.cov_empty_desc')" />
              <EmptyState
                v-else-if="!pgCovEngines.length"
                :title="t('pg.cov_no_engines_title')"
                :desc="t('pg.cov_no_engines')"
              />
              <div v-else class="tw">
                <table>
                  <thead>
                    <tr>
                      <th>{{ t('pg.cov_col_plugin') }}</th>
                      <th>{{ t('pg.cov_col_version') }}</th>
                      <th>{{ t('pg.cov_col_status') }}</th>
                      <th
                        v-for="e in pgCovEngines"
                        :key="e.runtime_id"
                        :title="pgEngineTitle(e)"
                      >
                        <span :style="{ color: e.status === 'online' ? 'var(--g)' : 'var(--t3)' }"
                          >●</span
                        >
                        {{ e.engine_name || '#' + e.runtime_id }}
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr
                      v-for="row in pgCovRows"
                      :key="row.plugin"
                      :style="{ opacity: row.status === 'disabled' ? 0.55 : 1 }"
                    >
                      <td style="font-weight: 600">
                        {{ row.display_name || row.plugin
                        }}<span v-if="row.status === 'disabled'" class="ts t3"> · {{ t('off') }}</span>
                      </td>
                      <td class="ts t2">{{ row.version || '—' }}</td>
                      <td>
                        <span
                          :style="{
                            color: row.status === 'disabled' ? 'var(--y)' : 'var(--g)',
                            fontWeight: 500,
                          }"
                          >{{ row.status }}</span
                        >
                      </td>
                      <td
                        v-for="e in pgCovEngines"
                        :key="e.runtime_id"
                        :title="pgCellTitle(row, e.runtime_id)"
                        style="text-align: center"
                      >
                        <span
                          v-if="pgCell(row, e.runtime_id) === 'present'"
                          style="color: var(--g); font-weight: 600"
                          >✓</span
                        >
                        <span v-else style="color: var(--r); font-weight: 600">✗</span>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </template>
        </template>

        <!-- 任务与日志 -->
        <template v-else>
          <!-- tasks 子 Tab -->
          <template v-if="tab === 'tasks'">
            <div class="obv-anomalybar">
              <button class="bt bt-o bt-s" @click="openAnomaly">
                {{ t('tab.anomaly') }}
              </button>
              <span class="ts t3">{{ t('anomaly_open_hint') }}</span>
            </div>
            <div class="obv-sec">
              <h2>{{ t('task_status_dist') }}</h2>
            </div>
            <div class="obv-kpirow obv-statgrid">
              <div class="obv-kpicell lead-b">
                <div class="obv-kpil">{{ t('task_total') }}</div>
                <div class="obv-kpiv">{{ kpiVal(taskStats.total) }}</div>
              </div>
              <div class="obv-kpicell lead-g">
                <div class="obv-kpil">{{ t('completed') }}</div>
                <div class="obv-kpiv">{{ kpiVal(taskStats.completed) }}</div>
              </div>
              <div class="obv-kpicell lead-p">
                <div class="obv-kpil">{{ t('in_progress') }}</div>
                <div class="obv-kpiv">{{ kpiVal(taskStats.in_progress) }}</div>
              </div>
              <div class="obv-kpicell lead-r">
                <div class="obv-kpil">{{ t('failed') }}</div>
                <div class="obv-kpiv">{{ kpiVal(taskStats.failed) }}</div>
              </div>
            </div>
            <!-- Token 卡 -->
            <div v-html="tokCardHtml"></div>
            <!-- Issue 任务列表 -->
            <TinyLoadingTip v-if="timelineLoading" :text="t('loading_tasks')" />
            <div v-else-if="timelineError" class="error">{{ timelineError }}</div>
            <template v-else>
              <div class="obv-sec">
                <h2>{{ t('task_list') }}</h2>
                <span class="obv-sec-sub">{{
                  t('task_list_subtitle', { count: timelineIssues.length })
                }}</span>
              </div>
              <input
                v-model="timelineSearch"
                type="text"
                class="obv-tlsearch"
                :placeholder="t('search_tasks_placeholder')"
              />
              <EmptyState
                v-if="!filteredIssues.length"
                :kind="timelineSearch.trim() ? 'search' : 'empty'"
                :title="timelineSearch.trim() ? t('empty_search_title') : t('no_tasks')"
                :desc="timelineSearch.trim() ? t('empty_search_desc') : t('empty_tasks_desc')"
              >
                <button v-if="timelineSearch.trim()" class="bt bt-o" @click="timelineSearch = ''">
                  {{ t('empty_clear') }}
                </button>
              </EmptyState>
              <template v-else>
                <div v-for="iss in pageIssues" :key="iss.issueId" class="obv-issuecard">
                  <div class="obv-issue-head" @click="toggleIssue(iss.issueId)">
                    <span class="obv-issue-arrow">{{
                      expandedIssues.has(iss.issueId) ? '▾' : '▸'
                    }}</span>
                    <a
                      v-if="issueUrl(iss)"
                      :href="issueUrl(iss)"
                      target="_blank"
                      class="obv-issue-link"
                      @click.stop
                      >{{ iss.issueId }} ↗</a
                    >
                    <b v-else class="obv-issue-id">{{ iss.issueId }}</b>
                    <span v-if="iss.title" class="obv-issue-title">{{ iss.title }}</span>
                    <span v-else style="flex: 1"></span>
                    <span class="ts t3">{{ t('events_count', { count: iss.eventCount }) }}</span>
                    <span
                      :class="
                        issueHasFailed(iss)
                          ? 'obv-issue-badge is-fail'
                          : 'obv-issue-badge is-ok'
                      "
                      >{{ issueHasFailed(iss) ? t('has_failure') : t('normal') }}</span
                    >
                    <span class="ts t3" style="color: var(--a)"
                      >{{ t('total_duration') }}: {{ totalDurStr(iss) }}</span
                    >
                    <span class="ts t3">{{ fmtLocal(iss.lastAt || '').substring(0, 16) }}</span>
                  </div>
                  <div v-if="expandedIssues.has(iss.issueId)" class="obv-issue-body">
                    <div class="obv-viewmode">
                      <button
                        :class="[
                          'bt bt-s',
                          issueViewMode(iss.issueId) !== 'events' ? 'bt-p' : 'bt-o',
                        ]"
                        @click="setIssueView(iss.issueId, 'diagram')"
                      >
                        {{ t('sequence_diagram') }}
                      </button>
                      <button
                        :class="[
                          'bt bt-s',
                          issueViewMode(iss.issueId) === 'events' ? 'bt-p' : 'bt-o',
                        ]"
                        @click="setIssueView(iss.issueId, 'events')"
                      >
                        {{ t('event_list') }}
                      </button>
                    </div>
                    <div
                      v-show="issueViewMode(iss.issueId) !== 'events'"
                      :ref="(el) => setDiagramRef(iss.issueId, el)"
                      class="obv-mmdbox"
                    ></div>
                    <div v-show="issueViewMode(iss.issueId) === 'events'" class="obv-evtable-wrap">
                      <table class="obv-evtable">
                        <thead>
                          <tr>
                            <th>{{ t('col_seq') }}</th>
                            <th>{{ t('col_event') }}</th>
                            <th>{{ t('col_agent') }}</th>
                            <th>{{ t('col_engine') }}</th>
                            <th>{{ t('col_skill') }}</th>
                            <th>{{ t('col_status') }}</th>
                            <th>{{ t('col_duration') }}</th>
                            <th>{{ t('col_token') }}</th>
                            <th>{{ t('col_time') }}</th>
                          </tr>
                        </thead>
                        <tbody>
                          <tr
                            v-for="ev in iss.events"
                            :key="ev.seq"
                            :style="ev.taskId ? { cursor: 'pointer' } : {}"
                            @click="onEvRowClick(ev, iss)"
                          >
                            <td class="ts">{{ ev.seq }}</td>
                            <td>{{ actionText(ev.eventType) }}</td>
                            <td>
                              <b>{{ ev.agentType || '-' }}</b>
                            </td>
                            <td class="ts t3">{{ engineWithIp(ev.engine) }}</td>
                            <td class="ts t3">{{ ev.skill || '-' }}</td>
                            <td
                              :style="{
                                color:
                                  ev.status === 'failed'
                                    ? 'var(--r)'
                                    : ev.status === 'completed'
                                      ? 'var(--g)'
                                      : 'var(--t3)',
                              }"
                            >
                              {{ ev.status || '-' }}
                            </td>
                            <td class="ts t3">{{ ev.duration || '-' }}s</td>
                            <td class="ts t2">{{ tokForTask(ev.taskId) }}</td>
                            <td class="ts t3">
                              {{ fmtLocal(ev.createdAt || '').substring(0, 19) }}
                            </td>
                          </tr>
                        </tbody>
                      </table>
                    </div>
                  </div>
                </div>
                <div class="tiny-pager tiny-pager__number" role="navigation" :aria-label="t('pager.nav')">
                  <div class="tiny-pager__group tiny-pager__pull-left">
                    <div class="tiny-pager__total"><span>{{ t('pager.total') }}</span><span class="tiny-pager__total-num">{{ filteredIssues.length }}</span></div>
                  </div>
                  <div class="tiny-pager__group tiny-pager__sizes">
                    <select :value="timelinePageSize" class="tiny-pager__size-select" :aria-label="t('pager.size')" @change="setTimelinePageSize">
                      <option v-for="n in [10, 20, 50, 100]" :key="n" :value="n">{{ n }}</option>
                    </select>
                  </div>
                  <button type="button" class="tiny-pager__btn-prev" :title="t('pager.prev')" :aria-label="t('pager.prev')" :disabled="timelinePage === 0" @click="timelinePage--">
                    <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M5.42 7.42c-.31.32-.31.83 0 1.14l4.1 4.1c.23.23.62.23.85 0a.61.61 0 0 0 0-.85L6.56 8l3.81-3.83c.21-.2.23-.53.06-.76-.23-.24-.67-.3-.91-.08l-4.1 4.09Z"></path></svg>
                  </button>
                  <div class="tiny-pager__group">
                    <ul class="tiny-pager__pages">
                      <li
                        v-for="n in timelinePageButtons"
                        :key="n"
                        role="button"
                        tabindex="0"
                        :class="{ 'is-active': n === timelinePage + 1, 'is-ellipsis': n === '...' }"
                        :aria-current="n === timelinePage + 1 ? 'page' : undefined"
                        @click="n !== '...' && (timelinePage = n - 1)"
                      >
                        {{ n }}
                      </li>
                    </ul>
                  </div>
                  <button type="button" class="tiny-pager__btn-next" :title="t('pager.next')" :aria-label="t('pager.next')" :disabled="timelinePage >= timelineTotalPages - 1" @click="timelinePage++">
                    <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M10.56 7.43c.32.31.32.82 0 1.13l-4.1 4.1c-.23.24-.61.24-.85 0a.61.61 0 0 1 0-.85L9.43 8 5.61 4.18a.607.607 0 0 1-.06-.78l.06-.07c.24-.24.62-.24.85 0l4.1 4.1Z"></path></svg>
                  </button>
                  <div class="tiny-pager__group">
                    <div class="tiny-pager__goto">
                      <span class="tiny-pager__goto-text">{{ t('pager.goto') }}</span>
                      <input v-model="timelineGotoDraft" type="text" inputmode="numeric" :aria-label="t('pager.goto_page')" @change="applyTimelineGoto" @keydown.enter.prevent="applyTimelineGoto" />
                      <span class="tiny-pager__goto-text tiny-pager__goto-text-sufix">{{ t('pager.unit') }}</span>
                    </div>
                  </div>
                </div>
              </template>
            </template>
          </template>

          <!-- efficiency 子 Tab（Issue #1229 能效看板 2.0，flow efficiency） -->
          <template v-else-if="tab === 'efficiency'">
            <EmptyState v-if="!effRepoLabel" :title="t('eff2.no_repo_title')" :desc="t('eff2.no_repo')" />
            <TinyLoadingTip v-else-if="effLoading" :text="t('loading')" />
            <div v-else-if="effError" class="error">{{ effError }}</div>
            <template v-else-if="effState.data">
              <div v-if="effDq.stale" class="eff-warn">
                ⚠
                {{
                  t('eff2.stale_warn', {
                    days: effDq.stale_days,
                    last: effDq.issue_last_sync || '-',
                  })
                }}
              </div>
              <div class="eff-h">
                <div class="eff-scope">
                  {{
                    t('eff2.scope', {
                      total: Number(effSm.created_total || 0).toLocaleString(),
                      closed: Number(effSm.completed_total || 0).toLocaleString(),
                      open: Number(effSm.open_total || 0).toLocaleString(),
                    })
                  }}
                </div>
                <div class="eff-scope">{{ t('eff2.week_label', { week: effRg.week || '-' }) }}</div>
                <div class="eff-spacer"></div>
                <select v-model.number="effState.weeks" class="eff-wksel" @change="loadEff()">
                  <option v-for="w in [4, 8, 12, 24]" :key="w" :value="w">
                    {{ t('eff2.last_n_weeks', { n: w }) }}
                  </option>
                </select>
              </div>

              <div class="eff-stats">
                <div class="eff-stat">
                  <div class="eff-stat-v eff-stat-net">
                    {{ t('eff2.kpi_net') }} {{ (effNet > 0 ? '+' : '') + effNet }}{{ t('eff2.unit_card') }}
                  </div>
                  <div class="eff-stat-k">
                    {{ t('eff2.headline') }}{{ effNf.week_created || 0 }} {{ t('eff2.created') }} − {{ effNf.week_completed || 0 }} {{ t('eff2.closed_word') }}
                  </div>
                </div>
                <div class="eff-stat">
                  <div class="eff-stat-v">{{ Number(effSm.created_total || 0).toLocaleString() }}</div>
                  <div class="eff-stat-k">{{ t('eff2.kpi_total') }}</div>
                </div>
                <div class="eff-stat">
                  <div class="eff-stat-v">{{ Number(effSm.open_total || 0).toLocaleString() }}</div>
                  <div class="eff-stat-k">{{ t('eff2.kpi_wip') }}（{{ t('eff2.unassigned') }}：{{ effSm.unassigned || 0 }}）</div>
                </div>
                <div class="eff-stat">
                  <div class="eff-stat-v">{{ Number(effNf.week_completed || 0).toLocaleString() }}</div>
                  <div class="eff-stat-k">{{ t('eff2.kpi_done_week') }}</div>
                </div>
                <div class="eff-stat eff-stat-clk" @click="openEffIssues('overdue', '')">
                  <div class="eff-stat-v">{{ Number(effAg.over_threshold || 0).toLocaleString() }}</div>
                  <div class="eff-stat-k">{{ t('eff2.kpi_overdue') }}</div>
                </div>
              </div>

              <div class="eff-chart-sec">
                <div class="eff-chart-head">
                  {{ t('eff2.kpi_throughput') }}<span class="eff-cnt">{{ t('eff2.throughput_sub') }}</span>
                </div>
                <div :ref="(el) => setChartEl('effTp', el)" class="eff-chart"></div>
              </div>

              <div class="eff-cards">
                <div class="eff-card">
                  <div class="eff-card-head">
                    {{ t('eff2.kpi_cycle') }}<span class="eff-cnt">{{ t('eff2.sample_n', { n: effCt.sample || 0 }) }}</span>
                  </div>
                  <div class="eff-card-body">
                    P50 {{ effCt.p50 == null ? '—' : effCt.p50 }} · P75 {{ effCt.p75 == null ? '—' : effCt.p75 }} · P90 {{ effCt.p90 == null ? '—' : effCt.p90 }} {{ effCycleUnit }}
                    <div class="eff-bars" style="margin-top: 8px">
                      <div
                        v-for="b in effCycleBars"
                        :key="'cy-' + b.label"
                        class="eff-brow eff-brow-clk"
                        :class="{ zero: b.count === 0 }"
                        :title="b.label + ': ' + b.count"
                        @click="openEffIssues('cycle', b.label)"
                      >
                        <div class="eff-lb">{{ b.label }}</div>
                        <div class="eff-track"><div class="eff-l" :style="{ width: b.pct + '%' }"></div></div>
                        <div class="eff-num">{{ b.count }}</div>
                      </div>
                    </div>
                  </div>
                </div>
                <div class="eff-card">
                  <div class="eff-card-head">
                    {{ t('eff2.kpi_aging') }}<span class="eff-cnt">{{ t('eff2.open_n', { n: effAg.open || 0 }) }}</span>
                  </div>
                  <div class="eff-card-body">
                    P50 {{ fmtDays(effAg.p50_days) }} · P90 {{ fmtDays(effAg.p90_days) }}
                    <div class="eff-bars" style="margin-top: 8px">
                      <div
                        v-for="b in effAgingBars"
                        :key="'ag-' + b.label"
                        class="eff-brow eff-brow-clk"
                        :class="{ zero: b.count === 0 }"
                        :title="b.label + ': ' + b.count"
                        @click="openEffIssues('aging', b.label)"
                      >
                        <div class="eff-lb">{{ b.label }}</div>
                        <div class="eff-track"><div class="eff-l" :style="{ width: b.pct + '%' }"></div></div>
                        <div class="eff-num">{{ b.count }}</div>
                      </div>
                    </div>
                  </div>
                </div>
                <div class="eff-card">
                  <div class="eff-card-head">
                    {{ t('eff2.kpi_wip_dist') }}<span class="eff-cnt">{{ t('eff2.wip_dist_sub') }}</span>
                  </div>
                  <div class="eff-card-body">
                    <template v-if="effWipItems.length">
                      <div class="eff-bhead">
                        <div class="eff-lb"></div>
                        <div class="eff-barwrap"></div>
                        <div class="eff-num">{{ t('eff2.wip_open') }}</div>
                        <div class="eff-num2">{{ t('eff2.wip_done') }}</div>
                      </div>
                      <div class="eff-bars">
                        <div
                          v-for="i in effWipItems"
                          :key="'wip-' + i.label"
                          class="eff-brow eff-brow-wip"
                          :class="[i.kind === 'bot' ? 'bot' : '', i.open === 0 ? 'zero' : '']"
                          :title="i.label + ': ' + t('eff2.wip_total') + ' ' + i.total + ' · ' + t('eff2.wip_open') + ' ' + i.open + ' · ' + t('eff2.wip_done') + ' ' + i.completed"
                        >
                          <div class="eff-lb">{{ i.label }}</div>
                          <div class="eff-barwrap">
                            <div class="eff-track" :style="{ width: i.tw + '%' }">
                              <div class="eff-l" :style="{ width: i.openPct + '%' }"></div>
                              <div class="eff-lg" :style="{ width: 100 - i.openPct + '%' }"></div>
                            </div>
                          </div>
                          <div class="eff-num">{{ i.open }}</div>
                          <div class="eff-num2" :class="{ has: i.completed > 0 }">{{ i.completed }}</div>
                        </div>
                      </div>
                    </template>
                    <div v-else class="ts t3" style="padding: 12px 0">{{ t('eff2.no_data') }}</div>
                  </div>
                </div>
                <div class="eff-card">
                  <div class="eff-card-head">
                    {{ t('eff2.kpi_delivery') }}
                    <span class="eff-cnt">{{ t('eff2.sample_total', { n: effGData.sample || 0, t: effTd.total_tasks || 0 }) }}</span>
                  </div>
                  <div class="eff-card-body">
                    <span class="eff-seg">
                      <button
                        v-for="g in [['all', t('eff2.grp_all')], ['completed', t('eff2.grp_completed')], ['failed', t('eff2.grp_failed')], ['cancelled', t('eff2.grp_cancelled')]]"
                        :key="g[0]"
                        :class="{ on: effState.group === g[0] }"
                        @click="effState.group = g[0]"
                      >
                        {{ g[1] }}
                      </button>
                    </span>
                    <div class="eff-deliv-v">P50 {{ effTriple[0] }} · P90 {{ effTriple[1] }} · P99 {{ effTriple[2] }}</div>
                    <div class="eff-bars" style="margin-top: 8px">
                      <div
                        v-for="b in effDeliveryBars"
                        :key="'dl-' + b.label"
                        class="eff-brow"
                        :class="{ zero: b.count === 0 }"
                        :title="b.label + ': ' + b.count"
                      >
                        <div class="eff-lb">{{ b.label }}</div>
                        <div class="eff-track"><div class="eff-l" :style="{ width: b.pct + '%' }"></div></div>
                        <div class="eff-num">{{ b.count }}</div>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </template>
          </template>

          <!-- events 子 Tab（统一事件视图） -->
          <template v-else-if="tab === 'events'">
            <div v-if="evGap && evGap.total_failed" class="obv-evalert">
              {{ t('ev_failed_gap_title') }} Failed {{ evGap.total_failed }} ·
              {{ (evGap.empty_ratio * 100).toFixed(1) }}% {{ t('ev_failed_empty') }} ·
              {{ evGap.legacy }} {{ t('ev_failed_empty_unit') }} legacy ·
              {{ evGap.with_diag }} {{ t('ev_failed_with_diag') }}
            </div>

            <div class="obv-evtoolbar">
              <div class="obv-evseg">
                <button
                  v-for="sc in eventSources"
                  :key="'s' + sc.k"
                  :class="{ on: evSource === sc.k }"
                  @click="pickEvSource(sc.k)"
                >
                  {{ sc.l }}
                </button>
              </div>
              <div class="obv-evseg">
                <button
                  v-for="st in eventStates"
                  :key="'t' + st.k"
                  :class="{ on: evState === st.k }"
                  @click="pickEvState(st.k)"
                >
                  {{ st.l }}
                </button>
              </div>
              <div class="obv-evsearch">
                <svg viewBox="0 0 24 24" class="obv-evsearch-ic">
                  <circle cx="11" cy="11" r="7"></circle>
                  <path d="M21 21l-4.3-4.3"></path>
                </svg>
                <input
                  v-model="evQ"
                  type="text"
                  :placeholder="t('ev_filter_keyword')"
                  @keydown.enter.exact.prevent="eventReload()"
                />
              </div>
              <button class="bt bt-o bt-s" @click="eventReload()">{{ t('ev_search') }}</button>
            </div>

            <div v-if="evNew.length" class="obv-evnew">
              <a @click="applyNewEvents()">{{ t('ev_new_events', { n: evNew.length }) }}</a>
            </div>
            <div
              v-if="(eventsData.truncated_sources || []).length"
              class="ts t3"
              style="margin: 8px 0"
            >
              {{
                t('ev_truncated', {
                  sources: eventsData.truncated_sources.map((s) => t('source.' + s)).join('、'),
                })
              }}
            </div>

            <TinyLoadingTip v-if="eventsLoading" :text="t('loading')" />
            <EmptyState
              v-else-if="!(eventsData.events || []).length"
              :kind="evFilterActive ? 'search' : 'empty'"
              :title="evFilterActive ? t('empty_search_title') : t('no_events')"
              :desc="evFilterActive ? t('empty_search_desc') : t('empty_events_desc')"
            >
              <button v-if="evFilterActive" class="bt bt-o" @click="clearEvFilters">
                {{ t('empty_clear') }}
              </button>
            </EmptyState>
            <div v-else class="obv-evtablewrap">
              <table class="obv-evtable">
                <thead>
                  <tr>
                    <th class="obv-th-time">{{ t('event_view_col.started') }}</th>
                    <th>{{ t('event_view_col.source') }}</th>
                    <th>{{ t('event_view_col.severity') }}</th>
                    <th>{{ t('event_view_col.event') }}</th>
                    <th>{{ t('event_view_col.state') }}</th>
                    <th>{{ t('event_view_col.target') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="e in evPagedEvents" :key="e.key">
                    <td class="obv-evtime mono">{{ alertTime(e.started_at) }}</td>
                    <td><span class="tag" :class="{ b: e.source === 'task' }">{{ sourceLabel(e) }}</span></td>
                    <td><span v-html="eventBadge(e)"></span></td>
                    <td class="mono">{{ eventTitle(e) }}</td>
                    <td>
                      <span :class="{ 'obv-evstmuted': e.state === 'resolved' }">{{
                        eventStateLabel(e)
                      }}</span>
                      <span v-if="e.ts_kind !== 'point'" class="obv-evstatedur">
                        {{ durHuman(e.duration_sec) }}{{ e.ongoing ? ' …' : '' }}
                      </span>
                    </td>
                    <td class="obv-evtgt">
                      <span>{{ eventTargetLabel(e) }}</span>
                      <span class="obv-evact" v-html="eventActions(e)"></span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div
              v-if="(eventsData.events || []).length"
              class="tiny-pager tiny-pager__number"
              role="navigation"
              :aria-label="t('pager.nav')"
            >
              <div class="tiny-pager__group tiny-pager__pull-left">
                <div class="tiny-pager__total">
                  <span>{{ t('pager.total') }}</span><span class="tiny-pager__total-num">{{ evTotal }}</span>
                </div>
              </div>
              <div class="tiny-pager__group tiny-pager__sizes">
                <select
                  :value="evPageSize"
                  class="tiny-pager__size-select"
                  :aria-label="t('pager.size')"
                  @change="evSetPageSize"
                >
                  <option v-for="n in [10, 20, 50, 100]" :key="n" :value="n">{{ n }}</option>
                </select>
              </div>
              <button
                type="button"
                class="tiny-pager__btn-prev"
                :title="t('pager.prev')"
                :aria-label="t('pager.prev')"
                :disabled="evPage <= 0"
                @click="evGoPage(-1)"
              >
                <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M5.42 7.42c-.31.32-.31.83 0 1.14l4.1 4.1c.23.23.62.23.85 0a.61.61 0 0 0 0-.85L6.56 8l3.81-3.83c.21-.2.23-.53.06-.76-.23-.24-.67-.3-.91-.08l-4.1 4.09Z"></path></svg>
              </button>
              <div class="tiny-pager__group">
                <ul class="tiny-pager__pages">
                  <li
                    v-for="n in evPageButtons"
                    :key="n"
                    role="button"
                    tabindex="0"
                    :class="{ 'is-active': n === evPage + 1, 'is-ellipsis': n === '...' }"
                    :aria-current="n === evPage + 1 ? 'page' : undefined"
                    @click="n !== '...' && evGoto(n)"
                  >
                    {{ n }}
                  </li>
                </ul>
              </div>
              <button
                type="button"
                class="tiny-pager__btn-next"
                :title="t('pager.next')"
                :aria-label="t('pager.next')"
                :disabled="evPage >= evTotalPages - 1"
                @click="evGoPage(1)"
              >
                <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M10.56 7.43c.32.31.32.82 0 1.13l-4.1 4.1c-.23.24-.61.24-.85 0a.61.61 0 0 1 0-.85L9.43 8 5.61 4.18a.607.607 0 0 1-.06-.78l.06-.07c.24-.24.62-.24.85 0l4.1 4.1Z"></path></svg>
              </button>
              <div class="tiny-pager__group">
                <div class="tiny-pager__goto">
                  <span class="tiny-pager__goto-text">{{ t('pager.goto') }}</span>
                  <input
                    v-model="evGotoDraft"
                    type="text"
                    inputmode="numeric"
                    :aria-label="t('pager.goto_page')"
                    @change="evApplyGoto"
                    @keydown.enter.prevent="evApplyGoto"
                  />
                  <span class="tiny-pager__goto-text tiny-pager__goto-text-sufix">{{ t('pager.unit') }}</span>
                </div>
              </div>
            </div>

            <div v-if="evMore" class="obv-evmore">
              <button class="bt bt-o bt-s" @click="loadEvents(true)">
                {{ t('ev_load_more') }}
              </button>
            </div>
          </template>

          <!-- errorlogs 子 Tab -->
          <template v-else-if="tab === 'errorlogs'">
            <div class="obv-logfilter">
              <div class="obv-logbtns">
                <button
                  :class="['bt bt-s', logLevel === '' ? 'bt-p' : 'bt-o']"
                  @click="setLogLevel('')"
                >
                  {{ t('log_all') }}
                </button>
                <button
                  :class="['bt bt-s', logLevel === 'ERROR' ? 'bt-p' : 'bt-o']"
                  @click="setLogLevel('ERROR')"
                >
                  {{ t('log_only_error') }}
                </button>
                <button
                  :class="['bt bt-s', logLevel === 'WARNING' ? 'bt-p' : 'bt-o']"
                  @click="setLogLevel('WARNING')"
                >
                  {{ t('log_only_warning') }}
                </button>
              </div>
              <select v-model="logSource" class="obv-logsel" @change="loadLogs()">
                <option value="">{{ t('log_all_sources') }}</option>
                <option v-for="s in logSources" :key="s" :value="s">{{ s }}</option>
              </select>
              <input
                v-model="logQ"
                type="text"
                class="obv-logq"
                :placeholder="t('log_search_placeholder')"
                @keydown.enter.exact.prevent="loadLogs()"
              />
              <button class="bt bt-o bt-s" @click="loadLogs()">{{ t('search') }}</button>
              <span class="ts t3">{{ logCountText }}</span>
              <span v-if="logTask" class="ts t2 obv-logtask">
                {{ t('log_task_filter') }}: {{ logTask }}
                <a style="cursor: pointer; color: var(--a)" @click="clearLogTask">✕</a>
              </span>
            </div>
            <div class="ts t3" style="margin-bottom: 10px">{{ t('log_scope_hint') }}</div>
            <TinyLoadingTip v-if="logsLoading" :text="t('loading')" />
            <EmptyState
              v-else-if="!logItems.length"
              :kind="logFilterActive ? 'search' : 'empty'"
              :title="logFilterActive ? t('empty_search_title') : t('no_logs_title')"
              :desc="logFilterActive ? t('empty_search_desc') : t('empty_logs_desc')"
            >
              <button v-if="logFilterActive" class="bt bt-o" @click="clearLogFilters">
                {{ t('empty_clear') }}
              </button>
            </EmptyState>
            <div v-else class="obv-logbox">
              <div v-for="(e, i) in logItems" :key="i" class="obv-logline">
                <span class="obv-logtime">{{
                  String(e.ts || '')
                    .replace('T', ' ')
                    .substring(0, 19)
                }}</span>
                <span v-if="e.source" class="obv-logsrc">[{{ e.source }}]</span>
                <span v-if="e.component" class="obv-logcomp">{{ e.component }}</span>
                <span v-if="shortRepo(e.repo_key)" class="obv-logctx" :title="e.repo_key">{{
                  shortRepo(e.repo_key)
                }}</span>
                <span v-if="e.task_id" class="obv-logctx">{{ e.task_id }}</span>
                <span :style="{ color: logLevelColor(e.level), fontWeight: 'bold' }">{{
                  e.level
                }}</span>
                <span class="obv-logmsg">{{ e.msg || e.message || '' }}</span>
              </div>
            </div>
          </template>
        </template>
      </div>

      <!-- ═══ 设备分区底部：资源曲线 ═══ -->
      <div v-if="section === 'devices'" class="obv-ressection">
        <div class="obv-reshead">
          <h2 class="obv-res-title">{{ t('res.title') }}</h2>
          <div class="obv-restools">
            <select v-model="resRt" class="ip ip-s obv-ressel">
              <option value="">{{ t('res.all') }}</option>
              <option v-for="r in resRuntimes" :key="r.id" :value="String(r.id)">
                {{ workerDisplayName(r) }}
              </option>
            </select>
            <span class="stabs obv-rangbar">
              <a
                v-for="r in ['1h', '6h', '24h', '7d']"
                :key="r"
                :class="{ ac: resRange === r }"
                @click="pickResRange(r)"
                >{{ r }}</a
              >
            </span>
          </div>
        </div>
        <div :ref="(el) => setChartEl('chartRes', el)" class="obv-reschart"></div>
      </div>
    </div>

    <div v-if="fbOpen" class="obv-fb-overlay" @click.self="closeFeedback()">
      <div class="obv-fb-panel">
        <div class="obv-fb-title">{{ t('fb.title') }}</div>
        <div class="obv-fb-kinds">
          <button
            v-for="k in fbKinds"
            :key="k.key"
            type="button"
            class="obv-fb-kind-btn"
            :class="{ active: fbKind === k.key }"
            @click="fbKind = k.key"
          >
            <span class="obv-fb-kind-ico" aria-hidden="true">{{ k.icon }}</span>
            <span>{{ k.label }}</span>
          </button>
        </div>
        <textarea
          ref="fbTextarea"
          v-model="fbText"
          class="obv-fb-text"
          rows="4"
          :maxlength="FB_MAX_LEN"
          :placeholder="t('fb.placeholder')"
        ></textarea>
        <div class="obv-fb-meta">
          <span class="ts t3">{{ t('fb.count', { n: fbText.length, max: FB_MAX_LEN }) }}</span>
        </div>
        <div class="obv-fb-actions">
          <button type="button" class="bt bt-o bt-s" @click="closeFeedback()">
            {{ t('fb.cancel') }}
          </button>
          <button
            type="button"
            class="obv-fb-submit"
            :disabled="!canSubmitFeedback(fbText, fbPending)"
            @click="submitFeedback()"
          >
            {{ fbPending ? t('fb.submitting') : t('fb.submit') }}
          </button>
        </div>
      </div>
    </div>

    <!-- ═══ 任务日志弹窗 ═══ -->
    <div v-if="taskLog.open" class="rtv-modal-ov" @click.self="closeTaskLog()">
      <div class="obv-logmodal">
        <div class="obv-lm-head">
          <h3 class="obv-lm-title">
            <template v-if="taskLog.info"
              ><span v-if="taskLog.info.repo" class="ts t3">{{ taskLog.info.repo }}</span>
              <b v-if="taskLog.info.issue">{{ taskLog.info.issue }}</b>
              <span v-if="taskLog.info.seq" class="ts">#{{ taskLog.info.seq }}</span></template
            >
            <template v-else>{{ t('task_log') }}</template>
          </h3>
          <div class="obv-lm-tools">
            <span v-if="taskLog.live" class="obv-lm-live">{{ t('live') }}</span>
            <button class="bt bt-o bt-s" @click="openTimeline(taskLog.taskId)">
              {{ t('timeline') }}
            </button>
            <button class="bt bt-o bt-s" @click="closeTaskLog()">{{ t('close') }}</button>
          </div>
        </div>
        <div
          v-if="taskLog.timelineHtml"
          class="obv-lm-timeline"
          v-html="taskLog.timelineHtml"
        ></div>
        <div class="obv-lm-body">
          <TinyLoadingTip v-if="taskLog.loading" :text="t('loading_logs')" />
          <div v-else class="obv-logbox">
            <div v-for="(m, i) in taskLog.msgs" :key="i" class="obv-logline">
              <span class="obv-logtime">{{ fmtLocal(m.created_at || '').substring(11, 19) }}</span>
              <span :style="{ color: msgTypeColor(m.type) }">{{ msgTypeIcon(m.type) }}</span>
              <span v-if="m.type === 'tool_use'"
                ><b :style="{ color: msgTypeColor(m.type) }">{{ m.tool || 'tool' }}</b>
                <span class="obv-logsub">{{ (m.content || '').substring(0, 300) }}</span></span
              >
              <span v-else :style="{ color: msgTypeColor(m.type) }">{{
                (m.content || '').substring(0, 800)
              }}</span>
            </div>
            <div v-if="!taskLog.msgs.length" class="obv-logempty">{{ t('no_exec_log') }}</div>
          </div>
        </div>
      </div>
    </div>

    <!-- ═══ 追踪时间线弹窗 ═══ -->
    <div v-if="traceModal.open" class="rtv-modal-ov" @click.self="traceModal.open = false">
      <div class="obv-tracemodal">
        <div class="obv-lm-head">
          <h3 class="obv-lm-title">{{ t('timeline_title') }}</h3>
          <button class="bt bt-o bt-s" @click="traceModal.open = false">{{ t('close') }}</button>
        </div>
        <div class="obv-lm-body">
          <TinyLoadingTip v-if="traceModal.loading" :text="t('loading')" />
          <div v-else-if="traceModal.error" class="error">{{ traceModal.error }}</div>
          <template v-else>
            <div class="ts t3 obv-tracemeta">{{ traceMeta }}</div>
            <div
              v-if="!traceModal.tasks.length"
              class="ts t2"
              style="padding: 24px; text-align: center"
            >
              {{ t('timeline_empty') }}
            </div>
            <div
              v-for="(tk, i) in traceModal.tasks"
              :key="i"
              class="cd obv-tracecard"
              :style="{ borderLeftColor: traceColor(tk) }"
            >
              <div class="obv-trace-head">
                <b>{{ tk.agent_type || '-' }}</b>
                <span class="ts t3">{{ tk.engine || '#' + tk.runtime_id }}</span>
                <span class="ts" :style="{ color: traceColor(tk) }">{{ tk.status }}</span>
                <span class="ts t3"
                  >{{ t('timeline_queue_wait') }} {{ fmtDur(tk.queue_wait_s) }} ·
                  {{ t('timeline_duration') }} {{ fmtDur(tk.duration_s) }}</span
                >
                <span v-if="tk.tokens && tk.tokens.total" class="ts t3"
                  >tokens {{ tk.tokens.total.toLocaleString() }}</span
                >
                <a class="obv-trace-loglink" @click="openTaskLog(tk.id, {})">{{
                  t('view_logs')
                }}</a>
              </div>
              <div class="ts t3 obv-trace-track">
                {{ (tk.enqueue_at || '').replace('T', ' ').substring(0, 19) }} →
                {{ (tk.dispatch_at || '').replace('T', ' ').substring(0, 19) }} →
                {{ (tk.terminal_at || '…').replace('T', ' ').substring(0, 19) }}
              </div>
              <div v-if="isTraceBad(tk) && tk.failure_reason" class="obv-trace-fail">
                {{ t('timeline_failed') }}: {{ tk.failure_reason }}
              </div>
              <details v-if="(tk.steps || []).length" class="obv-trace-steps">
                <summary class="ts t2">{{ t('timeline_steps') }} ({{ tk.steps.length }})</summary>
                <div class="obv-logbox obv-trace-stepbox">
                  <div v-for="(st, j) in tk.steps" :key="j" class="obv-logline">
                    <span class="obv-logtime">#{{ st.seq }}</span>
                    <span :style="{ color: stepColor(st.type) }"
                      >{{ st.type }}{{ st.tool ? ' ' + st.tool : '' }}</span
                    >
                    <span class="obv-logmsg">{{ st.content || st.output || '' }}</span>
                  </div>
                </div>
              </details>
            </div>
          </template>
        </div>
      </div>
    </div>

    <!-- ═══ 异常任务弹窗 ═══ -->
    <div v-if="anomalyModal.open" class="rtv-modal-ov" @click.self="anomalyModal.open = false">
      <div class="obv-anomalymodal">
        <div class="obv-lm-head">
          <h3 class="obv-lm-title">{{ t('tab.anomaly') }}</h3>
          <button class="bt bt-o bt-s" @click="anomalyModal.open = false">{{ t('close') }}</button>
        </div>
        <div class="obv-lm-body">
          <TinyLoadingTip v-if="anomalyModal.loading" :text="t('loading_task')" />
          <div
            v-else-if="!anomalyModal.stuck.length && !anomalyModal.failed.length"
            class="ts t2"
            style="padding: 40px; text-align: center"
          >
            {{ t('no_anomaly') }}
          </div>
          <template v-else>
            <div v-if="anomalyModal.stuck.length" class="obv-sec">
              <h2>{{ t('stuck_tasks') }}</h2>
              <span class="obv-sec-sub">{{
                t('stuck_tasks_subtitle', { count: anomalyModal.stuck.length })
              }}</span>
            </div>
            <div v-if="anomalyModal.stuck.length" class="tw">
              <table>
                <thead>
                  <tr>
                    <th>Issue/Seq</th>
                    <th>Agent</th>
                    <th>Repo</th>
                    <th>Started</th>
                    <th>{{ t('col_status') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr
                    v-for="s in anomalyModal.stuck"
                    :key="s.id"
                    class="obv-rtrow"
                    @click="
                      openTaskLog(s.id, {
                        issue: s.issue_id,
                        seq: s.event_seq,
                        created: s.started_at || '',
                      })
                    "
                  >
                    <td>
                      <b>{{ anomalyIdStr(s) }}</b>
                    </td>
                    <td>{{ s.agent_type || '-' }}</td>
                    <td class="ts t3">{{ shortRepo(s.repo_key).substring(0, 20) }}</td>
                    <td class="ts t3">{{ fmtLocal(s.started_at || '').substring(0, 19) }}</td>
                    <td><span style="color: var(--r)">🔴 STUCK</span></td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div class="obv-sec">
              <h2>{{ t('failed_tasks') }}</h2>
              <span class="obv-sec-sub">{{
                t('failed_tasks_subtitle', {
                  total: anomalyModal.failed.length,
                  page: anomalyPage + 1,
                  pages: anomalyTotalPages,
                })
              }}</span>
            </div>
            <div v-if="anomalyPageItems.length" class="tw">
              <table>
                <thead>
                  <tr>
                    <th>{{ t('col_issue_seq') }}</th>
                    <th>{{ t('col_agent') }}</th>
                    <th>{{ t('col_repo') }}</th>
                    <th>{{ t('col_failed_short') }}</th>
                    <th>{{ t('col_result') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr
                    v-for="s in anomalyPageItems"
                    :key="s.id"
                    class="obv-rtrow"
                    @click="
                      openTaskLog(s.id, {
                        issue: s.issue_id,
                        seq: s.event_seq,
                        created: s.completed_at || s.started_at || '',
                      })
                    "
                  >
                    <td>
                      <b>{{ anomalyIdStr(s) }}</b>
                    </td>
                    <td>{{ s.agent_type || '-' }}</td>
                    <td class="ts t3">{{ shortRepo(s.repo_key).substring(0, 20) }}</td>
                    <td class="ts t3">
                      {{ fmtLocal(s.completed_at || s.started_at || '').substring(0, 19) }}
                    </td>
                    <td>
                      <span class="ts t3" style="color: var(--r)"
                        >{{ (s.result_text || (s.errors || [])[0] || '' || '').substring(0, 80)
                        }}{{ s.exit_code != null ? ' [exit:' + s.exit_code + ']' : '' }}</span
                      >
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div class="obv-pager">
              <select class="bt bt-o bt-s" :value="anomalyPageSize" @change="setAnomalyPageSize">
                <option v-for="n in ANOMALY_PAGE_SIZES" :key="'aps' + n" :value="n">{{ n }}</option>
              </select>
              <button class="bt bt-o bt-s" :disabled="anomalyPage === 0" @click="anomalyPage--">
                {{ t('prev_page') }}
              </button>
              <span class="ts t3">{{ anomalyPage + 1 }} / {{ anomalyTotalPages }}</span>
              <button
                class="bt bt-o bt-s"
                :disabled="anomalyPage >= anomalyTotalPages - 1"
                @click="anomalyPage++"
              >
                {{ t('next_page') }}
              </button>
            </div>
          </template>
        </div>
      </div>
    </div>

    <!-- ═══ Session 列表弹窗 ═══ -->
    <div v-if="sessionModal.open" class="rtv-modal-ov" @click.self="sessionModal.open = false">
      <div class="obv-sessionmodal">
        <div class="obv-lm-head">
          <h3 class="obv-lm-title">{{ sessionModal.name }} · {{ t('session_list') }}</h3>
          <button class="bt bt-o bt-s" @click="sessionModal.open = false">{{ t('close') }}</button>
        </div>
        <div class="obv-lm-body">
          <TinyLoadingTip v-if="sessionModal.loading" :text="t('loading_session')" />
          <div
            v-else-if="!sessionModal.sessions.length"
            class="ts t2"
            style="padding: 20px; text-align: center"
          >
            {{ t('no_session') }}
          </div>
          <template v-else>
            <div class="obv-sessiongrp">
              <div class="obv-sessiongrp-head" @click="sessionRunningOpen = !sessionRunningOpen">
                <span class="obv-issue-arrow">{{ sessionRunningOpen ? '▾' : '▸' }}</span>
                <b>{{ t('running') }}</b>
                <span class="ts t3" style="margin-left: auto">{{
                  t('session_count', { count: sessionRunning.length })
                }}</span>
              </div>
              <div v-if="sessionRunningOpen" class="obv-sessiongrp-body">
                <div v-if="!sessionRunning.length" class="ts t3" style="padding: 8px">
                  {{ t('no_running_session') }}
                </div>
                <div v-else class="tw">
                  <table>
                    <thead>
                      <tr>
                        <th>Agent</th>
                        <th>Issue / Seq</th>
                        <th>Skill</th>
                        <th>{{ t('col_status') }}</th>
                        <th>{{ t('col_start_time') }}</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr
                        v-for="s in sessionRunning"
                        :key="s.id"
                        class="obv-rtrow"
                        @click="
                          openTaskLog(s.current_task.id, {
                            issue: s.current_task.issue_id || '',
                            seq: s.current_task.event_seq || 0,
                          })
                        "
                      >
                        <td>
                          <b>{{ s.agent_type || '-' }}</b>
                        </td>
                        <td class="ts">
                          <b>{{ sessionTaskIdStr(s.current_task) }}</b>
                        </td>
                        <td class="ts t3">{{ s.skill || '-' }}</td>
                        <td>
                          <span :style="{ color: sessionStatusColor(s.current_task.status) }"
                            >{{ sessionStatusIcon(s.current_task.status) }}
                            {{ s.current_task.status }}</span
                          >
                        </td>
                        <td class="ts t3">
                          {{ fmtLocal(s.current_task.started_at || '').substring(0, 16) }}
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
            <div class="obv-sessiongrp">
              <div class="obv-sessiongrp-head" @click="sessionIdleOpen = !sessionIdleOpen">
                <span class="obv-issue-arrow">{{ sessionIdleOpen ? '▾' : '▸' }}</span>
                <b>{{ t('completed_tasks') }}</b>
                <span class="ts t3" style="margin-left: auto">{{
                  t('task_count', { count: sessionCompletedCount })
                }}</span>
              </div>
              <div v-if="sessionIdleOpen" class="obv-sessiongrp-body">
                <div v-if="!sessionCompletedTasks.length" class="ts t3" style="padding: 8px">
                  {{ t('no_completed_tasks') }}
                </div>
                <div v-else class="tw">
                  <table>
                    <thead>
                      <tr>
                        <th>{{ t('col_issue_seq') }}</th>
                        <th>{{ t('col_agent') }}</th>
                        <th>{{ t('col_status') }}</th>
                        <th>{{ t('col_token') }}</th>
                        <th>{{ t('col_complete_time') }}</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr
                        v-for="tk in sessionCompletedTasks"
                        :key="tk.id"
                        class="obv-rtrow"
                        @click="
                          openTaskLog(tk.id, { issue: tk.issue_id || '', seq: tk.event_seq || 0 })
                        "
                      >
                        <td class="ts">
                          <b>{{ sessionTaskIdStr(tk) }}</b>
                        </td>
                        <td>
                          <b>{{ tk.agent_type || '-' }}</b>
                        </td>
                        <td>
                          <span :style="{ color: sessionStatusColor(tk.status) }"
                            >{{ sessionStatusIcon(tk.status) }} {{ tk.status }}</span
                          >
                        </td>
                        <td class="ts t2">{{ tokForTask(tk.id) }}</td>
                        <td class="ts t3">
                          {{ fmtLocal(tk.completed_at || '').substring(0, 16) }}
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
          </template>
        </div>
      </div>
    </div>

    <!-- ═══ 告警面板弹窗 ═══ -->
    <div v-if="alertPanel.open" class="rtv-modal-ov" @click.self="alertPanel.open = false">
      <div class="obv-alertmodal">
        <div class="obv-lm-head">
          <h3 class="obv-lm-title">{{ t('alert_panel') }}</h3>
          <div class="obv-lm-tools">
            <span class="ts t3">{{ alertNotifyResult }}</span>
            <button class="bt bt-o bt-s" @click="testNotify()">{{ t('test_notify') }}</button>
            <button class="bt bt-o bt-s" @click="alertPanel.open = false">{{ t('close') }}</button>
          </div>
        </div>
        <div class="stabs obv-subtabs">
          <a
            v-for="v in ['events', 'rules', 'silences']"
            :key="v"
            :class="{ ac: alertPanelView === v }"
            @click="alertPanelView = v"
            >{{ t('alert_tab.' + v) }}</a
          >
        </div>
        <div class="obv-lm-body">
          <div v-if="alertPanelView === 'rules'">
            <div v-if="!alertRules.length" class="ts t2" style="padding: 20px; text-align: center">
              {{ t('no_data') }}
            </div>
            <div v-else class="tw">
              <table>
                <thead>
                  <tr>
                    <th>{{ t('rule_col.name') }}</th>
                    <th>{{ t('rule_col.metric') }}</th>
                    <th>{{ t('rule_col.threshold') }}</th>
                    <th>{{ t('rule_col.for_sec') }}</th>
                    <th>{{ t('rule_col.severity') }}</th>
                    <th>{{ t('rule_col.enabled') }}</th>
                    <th>{{ t('rule_col.notify') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="r in alertRules" :key="r.id">
                    <td>{{ t('rule.' + r.name) }}</td>
                    <td class="ts t2">{{ r.metric }}</td>
                    <td>
                      {{ r.threshold }}
                      <a class="obv-linka" @click="setThreshold(r)">{{ t('edit') }}</a>
                    </td>
                    <td class="ts t2">{{ r.for_sec }}s</td>
                    <td class="ts t2">{{ severityText(r) }}</td>
                    <td>
                      <a class="obv-linka" @click="toggleRule(r)">{{
                        Number(r.enabled) ? t('on') : t('off')
                      }}</a>
                    </td>
                    <td>
                      {{ chanLabel(r.notify_channels) }}
                      <a class="obv-linka" @click="setNotify(r)">{{ t('edit') }}</a>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div class="ts t3" style="margin-top: 10px">{{ t('alert_rules_hint') }}</div>
          </div>
          <div v-else-if="alertPanelView === 'silences'">
            <div
              v-if="!alertSilences.length"
              class="ts t2"
              style="padding: 20px; text-align: center"
            >
              {{ t('no_silence') }}
            </div>
            <div v-else class="tw">
              <table>
                <thead>
                  <tr>
                    <th>{{ t('silence_col.rule') }}</th>
                    <th>{{ t('silence_col.repo') }}</th>
                    <th>{{ t('silence_col.until') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="e in alertSilences" :key="e.id">
                    <td>{{ t('rule.' + e.rule_name) }}</td>
                    <td class="ts t2">{{ shortRepo(e.repo_key) }}</td>
                    <td class="ts t2">{{ alertTime(e.silenced_until) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
          <div v-else>
            <div v-if="!alertEvents.length" class="ts t2" style="padding: 20px; text-align: center">
              {{ t('no_alerts') }}
            </div>
            <div v-else class="tw">
              <table>
                <thead>
                  <tr>
                    <th>{{ t('event_col.rule') }}</th>
                    <th>{{ t('event_col.severity') }}</th>
                    <th>{{ t('event_col.source') }}</th>
                    <th>{{ t('event_col.repo') }}</th>
                    <th>{{ t('event_col.value') }}</th>
                    <th>{{ t('event_col.status') }}</th>
                    <th>{{ t('event_col.last_seen') }}</th>
                    <th>{{ t('event_col.op') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="e in alertEvents" :key="e.id">
                    <td>
                      {{ t('rule.' + e.rule_name)
                      }}<span v-if="isSilenced(e)" class="ts t3">({{ t('silenced') }})</span>
                    </td>
                    <td class="ts t2">{{ severityText(e) }}</td>
                    <td class="ts t3">{{ sourceLabel(e) }}</td>
                    <td class="ts t2">{{ shortRepo(e.repo_key) || eventDimTarget(e)
                      }}<span v-if="e.scope_kind === 'device'" class="obv-devbadge">{{ t('section.devices') }}</span></td>
                    <td>
                      {{ metricVal(e)
                      }}<span v-if="!String(e.metric || '').startsWith('gap_')" class="ts t3">
                        / {{ e.threshold }}</span
                      >
                    </td>
                    <td class="ts t2">{{ t('status.' + (e.status || '')) }}</td>
                    <td class="ts t2">{{ alertTime(e.last_seen_at) }}</td>
                    <td>
                      <a v-if="e.status === 'firing'" class="obv-linka" @click="silence(e)">{{
                        t('silence')
                      }}</a
                      ><span v-else>—</span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>
      </div>
    </div>
    <!-- ═══ 能效看板下钻弹窗（周→每日 / 桶→issue） ═══ -->
    <div v-if="effModal.open" class="eff-mask" @click.self="closeEffModal">
      <div class="eff-modal">
        <button class="eff-x" :title="t('eff2.close')" @click="closeEffModal">×</button>
        <h3 class="eff-mtitle">
          {{ effModal.title }}<span class="eff-fin">{{ effModal.sub }}</span>
        </h3>
        <!-- 周 → 每日拆解 -->
        <div v-if="effModal.kind === 'daily'" class="eff-msec">
          <TinyLoadingTip v-if="effDaysLoading" :text="t('loading')" />
          <div v-else-if="effDaysError" class="error">{{ effDaysError }}</div>
          <div v-else-if="!effDays.length" class="eff-empty">{{ t('eff2.no_data') }}</div>
          <template v-else>
            <div :ref="(el) => setChartEl('effDaily', el)" class="eff-chart eff-chart-modal"></div>
            <div class="eff-tblwrap">
              <table class="eff-tbl">
                <colgroup>
                  <col style="width: 84px" />
                  <col style="width: 56px" />
                  <col style="width: 80px" />
                  <col style="width: 80px" />
                  <col style="width: 96px" />
                </colgroup>
                <thead>
                  <tr>
                    <th>{{ t('eff2.d_date') }}</th>
                    <th>{{ t('eff2.d_weekday') }}</th>
                    <th>{{ t('eff2.leg_created') }}</th>
                    <th>{{ t('eff2.leg_completed') }}</th>
                    <th>{{ t('eff2.leg_backlog') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(x, i) in effDays" :key="i">
                    <td class="num">{{ x.label }}</td>
                    <td>{{ x.weekday }}</td>
                    <td class="num">{{ x.created }}</td>
                    <td class="num">{{ x.completed }}</td>
                    <td class="num">{{ x.backlog }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </template>
        </div>
        <!-- 桶 → issue 列表（分页懒加载） -->
        <div v-else class="eff-msec">
          <div class="eff-fin eff-count">{{ t('eff2.issues_count', { n: effIss.total }) }}</div>
          <TinyLoadingTip v-if="effIss.loading" :text="t('loading')" />
          <div v-else-if="effIss.error" class="error">{{ effIss.error }}</div>
          <div v-else-if="!effIss.items.length" class="eff-empty">{{ t('eff2.no_data') }}</div>
          <div v-else class="eff-tblwrap">
            <table class="eff-tbl">
              <colgroup>
                <col style="width: 56px" />
                <col />
                <col style="width: 76px" />
                <col style="width: 62px" />
                <col style="width: 126px" />
                <col style="width: 76px" />
                <col style="width: 88px" />
                <col style="width: 104px" />
              </colgroup>
              <thead>
                <tr>
                  <th>#</th>
                  <th>{{ t('eff2.i_title') }}</th>
                  <th>{{ t('eff2.i_status') }}</th>
                  <th>{{ t('eff2.i_stage') }}</th>
                  <th>{{ t('eff2.i_scene') }}</th>
                  <th>{{ t('eff2.i_metric') }}</th>
                  <th>{{ t('eff2.i_owner') }}</th>
                  <th>{{ t('eff2.i_created') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="x in effIss.items" :key="x.number">
                  <td class="num">#{{ x.number }}</td>
                  <td class="eff-tdtl" :title="x.title">{{ x.title }}</td>
                  <td>{{ x.status }}</td>
                  <td>{{ x.stage || '—' }}</td>
                  <td class="eff-tdtl" :title="x.scene || ''">{{ x.scene || '—' }}</td>
                  <td class="num">{{ effMetricText(x) }}</td>
                  <td>{{ x.created_by || '—' }}</td>
                  <td class="num">{{ x.created_at || '' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="eff-pager">
            <span class="eff-fin">
              {{
                t('eff2.page_range', {
                  from: effIss.total === 0 ? 0 : effIss.page * effIss.pageSize + 1,
                  to: Math.min(effIss.total, (effIss.page + 1) * effIss.pageSize),
                  n: effIss.total,
                })
              }}
            </span>
            <span class="eff-spacer"></span>
            <select class="eff-psize" :value="effIss.pageSize" @change="effIssSetSize">
              <option v-for="n in [20, 50, 100]" :key="n" :value="n">
                {{ t('eff2.per_page', { n: n }) }}
              </option>
            </select>
            <button class="bt bt-o bt-s" :disabled="effIss.page <= 0" @click="effIssGo('prev')">
              {{ t('eff2.prev_page') }}
            </button>
            <span class="eff-fin">{{
              t('eff2.page_of', { p: effIss.page + 1, t: effIssPages })
            }}</span>
            <button
              class="bt bt-o bt-s"
              :disabled="effIss.page >= effIssPages - 1"
              @click="effIssGo('next')"
            >
              {{ t('eff2.next_page') }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- ═══ 沙箱失败原因弹窗（B3 移植，legacy openSbxError）═══ -->
    <div
      v-if="sbxError.open"
      style="position: fixed; top: 0; left: 0; right: 0; bottom: 0; background: rgba(0, 0, 0, 0.4); display: flex; align-items: center; justify-content: center; z-index: 9999"
      @click.self="sbxError.open = false"
    >
      <div style="background: var(--c); border-radius: 14px; padding: 20px; max-width: 560px; width: 90%; box-shadow: 0 8px 32px rgba(0, 0, 0, 0.15)">
        <h3 style="font-size: 14px; font-weight: 600; margin-bottom: 4px">{{ t('sbx.sbx_error_title') }}</h3>
        <div style="font-size: 10px; color: var(--t3); font-family: monospace; margin-bottom: 10px; word-break: break-all" :title="sbxError.id">{{ sbxError.id }}</div>
        <div style="background: #fef2f2; border: 1px solid #fecaca; border-radius: 8px; padding: 10px 12px; font-size: 12px; color: #b91c1c; line-height: 1.6; max-height: 260px; overflow-y: auto; white-space: pre-wrap; word-break: break-all; user-select: text">{{ sbxError.text || (t('sbx.sbx_no_error')) }}</div>
        <div style="display: flex; gap: 8px; justify-content: flex-end; margin-top: 12px">
          <button class="bt bt-o bt-s" @click="sbxCopyError()">📋 {{ t('sbx.sbx_copy') }}</button>
          <button class="bt bt-p bt-s" @click="sbxError.open = false">✕ {{ t('sbx.sbx_close') }}</button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
// D2（PR #3058 架构守护 round-3）：ECharts 系列色改读主题令牌（tokens.css
// --chart-*，浅深两套随 data-theme 切换）；旧裸 hex 色板废弃。
function cssToken(name, fallback) {
  try {
    const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
    return v || fallback
  } catch (e) {
    return fallback
  }
}
const CHART_DANGER = () => cssToken('--chart-danger', '#d64545')
const CHART_INFO = () => cssToken('--chart-info', '#4a7fd1')
const CHART_WARN = () => cssToken('--chart-warn', '#b45309')

// ECharts 性能基线（2026-11-12）：dirtyRect 只重绘脏区；像素比封顶 1.5，
// 否则 2x/3x 屏上每次鼠标移动要把整张 canvas 按 4~9 倍像素重画 → 肉眼「不跟鼠标」。
const ECHARTS_INIT_OPTS = {
  useDirtyRect: true,
  devicePixelRatio: Math.min(typeof window !== 'undefined' ? window.devicePixelRatio || 1 : 1, 1.5),
}

import { ref, reactive, computed, onMounted, onBeforeUnmount, watch, nextTick } from 'vue'
import TinyLoadingTip from '@/components/ui/TinyLoadingTip.vue'
import EmptyState from '@/components/ui/EmptyState.vue'

const G = globalThis

// ═══ 常量 ═══
const HEALTH_DOT = {
  online: '🟢',
  idle: '🟢',
  normal: '🟢',
  busy: '🟡',
  overload: '🔴',
  recently_lost: '🟡',
  offline: '⚫',
  about_to_gc: '🔴',
}
const HEALTH_COLOR = {
  online: 'var(--g)',
  idle: 'var(--g)',
  normal: 'var(--g)',
  busy: 'var(--y)',
  overload: 'var(--r)',
  recently_lost: 'var(--y)',
  offline: 'var(--t3)',
  about_to_gc: 'var(--r)',
}
const SESSION_ICON = {
  completed: '✅',
  failed: '❌',
  cancelled: '⛔',
  running: '🔄',
  queued: '⏳',
  dispatched: '🔄',
}
const SESSION_COLOR = {
  completed: 'var(--g)',
  failed: 'var(--r)',
  cancelled: 'var(--t3)',
  running: 'var(--a)',
  queued: 'var(--y)',
  dispatched: 'var(--a)',
}
const MSG_ICON = {
  step_start: '▶',
  step_finish: '✓',
  text: '💬',
  reasoning: '🤔',
  tool_use: '🔧',
  error: '❌',
  done: '✅',
}
const MSG_COLOR = {
  step_start: '#5b9eff',
  step_finish: '#1ca44c',
  text: '#e0e6f0',
  reasoning: '#b388ff',
  tool_use: '#ea5a0c',
  error: '#dc2828',
  done: '#1ca44c',
}
const EVENT_SOURCES = [
  ['', 'ev_all'],
  ['monitor', 'source.monitor'],
  ['gap', 'source.gap'],
  ['mutation', 'source.mutation'],
  ['task', 'source.task'],
  ['change', 'source.change'],
]
const EVENT_STATES = [
  ['', 'ev_all_state'],
  ['firing', 'state.firing'],
  ['resolved', 'state.resolved'],
  ['failed', 'state.failed'],
  ['stuck', 'state.stuck'],
  ['done', 'state.done'],
]

// ═══ props / 状态 ═══
const props = defineProps({ initialSection: { type: String, default: 'overview' } })
const section = ref('overview')
const tab = ref('')
const lastUpdate = ref('-')
const autoOn = ref(true)
let obsTimer = null
// 总览
const ovRange = ref('24h')
const ovLoading = ref(false)
const ovError = ref('')
const ovKpis = ref({})
const ovScope = ref(null)
const ovCharts = ref({})
const ovData = ref(null)
let chartRefs = {}
// 设备
const opsData = ref(null)
const obsLoaded = ref(false)
const workerPage = ref(0)
const workerPageSize = ref(10)
const runtimePage = ref(0)
const runtimePageSize = ref(10)
const rtSearch = ref('')
const rtDeviceFilter = ref('')
function clearRuntimeFilters() {
  rtSearch.value = ''
  rtDeviceFilter.value = ''
  runtimePage.value = 0
}
// 资源曲线
const resRange = ref('6h')
const resRt = ref('')
const resData = ref(null)
// Token 列
const tokEngines = ref({})
const tokTasks = ref({})
let tokColAt = 0
const ovIssueTokens = ref([])
const ovIssueStagesAll = ref([])
const ovIssueOpen = reactive(new Set())
// 任务列表
const timelineLoading = ref(false)
const timelineError = ref('')
const timelineIssues = ref([])
const timelineSearch = ref('')
const timelinePage = ref(0)
const timelinePageSize = ref(10)
const expandedIssues = reactive(new Set())
const issueViewModes = reactive({})
let timelineCache = null
let diagramRefs = {}
const mermaidRendered = reactive({})
// 事件视图
const eventsData = ref({})
const eventsLoading = ref(false)
const evSource = ref('')
const evState = ref('')
const evQ = ref('')
const evCursor = ref(null)
const evMore = ref(false)
const evNew = ref([])
const evPage = ref(0)
const evPageSize = ref(10)
const evGotoDraft = ref('')
const evTotal = computed(() => (eventsData.value.events || []).length)
const evTotalPages = computed(() => Math.max(1, Math.ceil(evTotal.value / evPageSize.value)))
const evPagedEvents = computed(() => {
  const start = evPage.value * evPageSize.value
  return (eventsData.value.events || []).slice(start, start + evPageSize.value)
})
const evPageButtons = computed(() => {
  const pages = evTotalPages.value
  if (pages <= 1) return [1]
  const cur = evPage.value + 1
  let start = Math.max(1, cur - 3)
  let end = Math.min(pages, start + 6)
  if (end - start < 6) start = Math.max(1, end - 6)
  const out = []
  if (start > 1) {
    out.push(1)
    if (start > 2) out.push('...')
  }
  for (let i = start; i <= end; i++) out.push(i)
  if (end < pages) {
    if (end < pages - 1) out.push('...')
    out.push(pages)
  }
  return out
})
const openEventKeys = reactive(new Set())
let evLastSoft = 0
// 错误日志
const logLevel = ref('')
const logSource = ref('')
const logQ = ref('')
const logTask = ref('')
const logItems = ref([])
const logSources = ref([])
const logsLoading = ref(false)
const logCountText = ref('')
// 弹窗
const taskLog = reactive({
  open: false,
  taskId: '',
  info: null,
  msgs: [],
  loading: false,
  live: false,
  timelineHtml: '',
})
let taskLogTimer = null
const traceModal = reactive({ open: false, loading: false, error: '', tasks: [], meta: '' })
const anomalyModal = reactive({ open: false, loading: false, stuck: [], failed: [] })
const anomalyPage = ref(0)
// Issue #123：每页条数选择器（默认 10）
const anomalyPageSize = ref(10)
const ANOMALY_PAGE_SIZES = [10, 20, 50]
function setAnomalyPageSize(ev) {
  anomalyPageSize.value = Number(ev.target.value) || 10
  anomalyPage.value = 0
}
const sessionModal = reactive({ open: false, loading: false, name: '', rtId: 0, sessions: [] })
const sessionRunningOpen = ref(true)
const sessionIdleOpen = ref(false)
const alertPanel = reactive({ open: false })
const alertPanelView = ref('events')
const alertNotifyResult = ref('')
// SLO
const sloData = ref(null)

// ═══ 工具 ═══
const API = () => G.API
const app = () => G.app
function t(key, vars) {
  const v = G.I18N.t('observability.' + key, vars)
  return v && v !== 'observability.' + key ? v : key
}
function sbxStateLabel(state) {
  const st = String(state || '').trim().toLowerCase()
  if (!st) return '—'
  const key = 'sbx.sbx_state_' + st
  const v = t(key)
  return v === key ? t('sbx.sbx_state_unknown') : v
}
const isZh = computed(function () {
  return !!(G.I18N && G.I18N.getLang && G.I18N.getLang() === 'zh')
})
// Issue #701：worker/设备显示名唯一来源 runtime_credentials.name，空名统一占位「未命名设备」
function workerDisplayName(wk) {
  const n = String((wk && wk.name) || '').trim()
  if (n) return n
  const v = G.I18N.t('common.unnamed_worker')
  return v && v !== 'common.unnamed_worker' ? v : '未命名设备'
}
// t() 缺键回退（老代码 _obsTOr 同款语义：值===key 视为未命中）
function tOr(key, fallback) {
  const v = G.I18N.t(key, {})
  return typeof v === 'string' && v !== key ? v : fallback
}
function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}
function fmtLocal(s) {
  return G.fmtLocalTime ? G.fmtLocalTime(s) : String(s || '')
}
function shortRepo(rk) {
  const s = String(rk || '')
  const i = s.indexOf(':')
  return i >= 0 ? s.slice(i + 1) : s
}
function vcsIssueUrl(repoKey, issueRef) {
  const num = String(issueRef || '').replace(/^#/, '')
  if (!num) return ''
  const rk = String(repoKey || '')
  const ci = rk.indexOf(':')
  const prov = ci > 0 ? rk.slice(0, ci) : 'gitcode'
  const repoPath = (ci > 0 ? rk.slice(ci + 1) : rk).replace(/^\/+/, '')
  if (!repoPath) return ''
  if (typeof window.platformVcsUrl === 'function') {
    return window.platformVcsUrl(prov, repoPath, '/issues/' + num) || ''
  }
  return ''
}
function currentRepo() {
  return app().currentRepo ? app().currentRepo() : null
}
function repoFull() {
  const r = currentRepo()
  return r && r.fullName ? String(r.fullName) : ''
}
const FB_MAX_LEN = 500
const fbLoggedIn = ref(false)
const fbOpen = ref(false)
const fbPending = ref(false)
const fbKind = ref('missing_metric')
const fbText = ref('')
const fbTextarea = ref(null)
const FB_KINDS = [
  { key: 'missing_metric', icon: '📉' },
  { key: 'want_content', icon: '🔍' },
  { key: 'other', icon: '📝' },
]
const fbKinds = computed(function () {
  return FB_KINDS.map(function (k) {
    return { key: k.key, icon: k.icon, label: t('fb.kind_' + k.key) }
  })
})
function isFbLoggedIn() {
  try {
    return !!G.localStorage.getItem('token')
  } catch (e) {
    return false
  }
}
function trackFeedback(name, attrs) {
  try {
    const faro = G.__faro || (G.window && G.window.__faro)
    if (faro && faro.api && typeof faro.api.pushEvent === 'function') {
      faro.api.pushEvent('obs_feedback', Object.assign({ action: name }, attrs || {}))
    } else {
      console.info('[obs_feedback]', name, attrs || {})
    }
  } catch (e) {}
}
function buildObsFeedbackPageUrl(ctx) {
  ctx = ctx || {}
  const max = ctx.maxLen || FB_MAX_LEN
  const q = ['view=observability']
  if (ctx.section) q.push('section=' + encodeURIComponent(ctx.section))
  if (ctx.tab) q.push('tab=' + encodeURIComponent(ctx.tab))
  if (ctx.range) q.push('range=' + encodeURIComponent(ctx.range))
  if (ctx.repo) q.push('repo=' + encodeURIComponent(ctx.repo))
  if (ctx.user) q.push('user=' + encodeURIComponent(ctx.user))
  let url = (ctx.hash || '') + '?' + q.join('&')
  if (url.length > max) {
    url = url.substring(0, max)
    let m
    while ((m = url.match(/%[0-9a-fA-F]{0,2}$/)) && m[0].length < 3) {
      url = url.substring(0, url.length - m[0].length)
    }
  }
  return url
}
function buildObsFeedbackPayload(description, kind, pageUrl, repoKey) {
  return {
    category: 'suggestion',
    title: t('fb.title'),
    description: description,
    page_url: pageUrl,
    repo_key: repoKey,
    feedback_kind: kind,
  }
}
function canSubmitFeedback(text, pending) {
  const desc = String(text || '').trim()
  return !pending && desc.length > 0 && desc.length <= FB_MAX_LEN
}
function feedbackPageUrl() {
  let hash = ''
  let repo = ''
  let user = ''
  try {
    hash = G.location.hash || ''
  } catch (e) {}
  try {
    const r = currentRepo()
    if (r && r.fullName) repo = r.fullName
  } catch (e) {}
  try {
    const u = JSON.parse(G.localStorage.getItem('user') || '{}')
    if (u && u.username) user = u.username
  } catch (e) {}
  let range = ''
  if (section.value === 'overview') range = ovRange.value
  else if (section.value === 'devices') range = resRange.value
  return buildObsFeedbackPageUrl({
    hash: hash,
    section: section.value,
    tab: tab.value,
    range: range,
    repo: repo,
    user: user,
  })
}
function trackFbExposeOnce() {
  if (!G.__obsFbExposed) {
    G.__obsFbExposed = true
    trackFeedback('expose', { section: section.value })
  }
}
function openFeedback() {
  if (!isFbLoggedIn()) {
    if (G.app && G.app.showToast) G.app.showToast(t('fb.login_required'))
    return
  }
  trackFeedback('click', { section: section.value })
  fbKind.value = 'missing_metric'
  fbText.value = ''
  fbOpen.value = true
  nextTick(function () {
    const el = fbTextarea.value
    if (el && typeof el.focus === 'function') el.focus()
  })
}
function closeFeedback() {
  fbOpen.value = false
}
function submitFeedback() {
  if (fbPending.value) return Promise.resolve()
  const desc = String(fbText.value || '').trim()
  if (!desc) return Promise.resolve()
  if (desc.length > FB_MAX_LEN) {
    if (G.app && G.app.showToast) G.app.showToast(t('fb.failed'))
    return Promise.resolve()
  }
  let repoKey = ''
  try {
    const r = currentRepo()
    if (r) repoKey = (r.owner || '') + '/' + (r.name || '')
  } catch (e) {}
  fbPending.value = true
  return API()
    .post('/feedback', buildObsFeedbackPayload(desc, fbKind.value, feedbackPageUrl(), repoKey))
    .then(function (resp) {
      fbPending.value = false
      if (resp && resp.error) {
        if (G.app && G.app.showToast) G.app.showToast(resp.error)
        trackFeedback('submit_fail', {
          section: section.value,
          kind: fbKind.value,
          reason: String(resp.error),
        })
        console.error('[obs_feedback] submit failed:', resp.error)
        return
      }
      fbOpen.value = false
      if (G.app && G.app.showToast) G.app.showToast(t('fb.success'))
      trackFeedback('submit_ok', { section: section.value, kind: fbKind.value })
    })
    .catch(function (err) {
      fbPending.value = false
      const msg = (err && err.message) || t('fb.failed')
      if (G.app && G.app.showToast) G.app.showToast(msg)
      trackFeedback('submit_fail', {
        section: section.value,
        kind: fbKind.value,
        reason: msg,
      })
      console.error('[obs_feedback] submit failed:', msg)
    })
}
function alertTime(iso) {
  if (!iso) return '—'
  const d = new Date(iso)
  return isNaN(d.getTime()) ? String(iso) : d.toLocaleString('zh-CN', { hour12: false })
}
function durHuman(sec) {
  const s = Number(sec)
  if (!isFinite(s) || s <= 0) return '—'
  if (s < 60) return s + 's'
  if (s < 3600) return Math.round(s / 60) + t('dur_unit_min')
  if (s < 86400) return Math.round(s / 360) / 10 + t('dur_unit_hour')
  return Math.round(s / 8640) / 10 + t('dur_unit_day')
}
function fmtDur(v) {
  if (v === null || v === undefined) return '—'
  return v >= 60
    ? Math.floor(v / 60) + 'm' + Math.round(v % 60) + 's'
    : Math.round(v * 10) / 10 + 's'
}
function tokNum(v) {
  const n = Number(v || 0)
  if (!isFinite(n) || n <= 0) return '—'
  if (n >= 1e6) return (n / 1e6).toFixed(2) + 'M'
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'k'
  return String(Math.round(n))
}
function healthDot(h) {
  return HEALTH_DOT[h] || '⚫'
}
// Runtime 表引擎列：状态用圆点表达，颜色沿用 HEALTH_COLOR 的健康/告警/离线语义
function healthDotClass(h) {
  return (
    {
      online: 'g',
      idle: 'g',
      normal: 'g',
      busy: 'a',
      overload: 'r',
      recently_lost: 'a',
      offline: 'n',
      about_to_gc: 'r',
    }[h] || 'n'
  )
}
function healthColor(h) {
  return HEALTH_COLOR[h] || 'var(--t3)'
}
function barColor(pct) {
  return pct > 80 ? 'var(--r)' : pct > 60 ? 'var(--y)' : 'var(--g)'
}

// ═══ Tab 结构 ═══
const subTabs = computed(() =>
  section.value === 'inspect'
    ? ['tasks', 'efficiency', 'events', 'errorlogs']
    : section.value === 'devices'
      ? ['overview', 'sandboxes']
      : []
)
function switchSection(v) {
  if (v === section.value) return
  section.value = v
  tab.value = subTabs.value[0] || ''
  workerPage.value = 0
  runtimePage.value = 0
  timelinePage.value = 0
  stopAuto()
  if (v === 'overview') {
    loadOverview()
  } else if (v === 'plugins') {
    // 插件观测：一次性拉三端点；手动刷新（与总览一致，不进 10s 轮询）
    loadPluginAll()
  } else {
    refreshObs()
    if (autoOn.value) startAuto()
    if (v === 'devices') loadResHistory()
    if (tab.value === 'errorlogs') loadLogs()
    else if (tab.value === 'events') eventReload()
    else if (tab.value === 'tasks') loadTimeline()
  }
}
function switchTab(tb) {
  tab.value = tb
  timelinePage.value = 0
  // 用缓存数据渲染（不重新 fetch）——Vue 里 computed 自动联动，只需触发 tab 专属异步加载
  if (tb === 'errorlogs') loadLogs()
  else if (tb === 'efficiency') loadEff()
  else if (tb === 'events') {
    eventReload()
    loadEventGap()
  } else if (tb === 'tasks' && !timelineIssues.value.length) loadTimeline()
  else if (tb === 'sandboxes') sbxLoad()
}

// ═══ 沙箱实例列表（迁自云沙箱页 sandboxes tab——B3 移植，legacy _sbx* 族）═══
const sbx = reactive({
  page: 1,
  total: 0,
  pageSize: 10,
  searchQ: '',
  stateFilter: '',
  providerFilter: 0,
  providers: [],
  rows: [],
})
const sbxError = reactive({ open: false, id: '', text: '' })
const sbxTotalPages = computed(() => Math.max(1, Math.ceil(sbx.total / sbx.pageSize)))
const sbxPageButtons = computed(() => {
  const pages = sbxTotalPages.value
  if (pages <= 1) return [1]
  let start = Math.max(1, sbx.page - 3)
  let end = Math.min(pages, start + 6)
  if (end - start < 6) start = Math.max(1, end - 6)
  const out = []
  if (start > 1) {
    out.push(1)
    if (start > 2) out.push('...')
  }
  for (let i = start; i <= end; i++) out.push(i)
  if (end < pages) {
    if (end < pages - 1) out.push('...')
    out.push(pages)
  }
  return out
})
const sbxGotoDraft = ref('')
function sbxApplyGoto() {
  const n = parseInt(sbxGotoDraft.value, 10)
  if (!Number.isFinite(n)) return
  sbx.page = Math.min(Math.max(1, n), sbxTotalPages.value)
  sbxGotoDraft.value = ''
  sbxLoad()
}
function sbxStateColor(st) {
  return (
    { running: '#16a34a', killed: '#6b7280', kill_failed: '#dc2626', stale: '#d97706', creating: '#2563eb', setup_failed: '#dc2626' }[st] || '#6b7280'
  )
}
function sbxTruncate(id, len) {
  return id && String(id).length > len ? String(id).substring(0, len) + '...' : id || '—'
}
function sbxFmtTime(ts) {
  if (!ts) return '—'
  try {
    return new Date(ts).toLocaleString()
  } catch (e) {
    return ts
  }
}
async function sbxLoadProviders() {
  if (sbx.providers.length) return
  try {
    const d = await G.API.get('/settings/sandbox-providers?page=1&page_size=100')
    sbx.providers = (d.providers || []).map((p) => ({ id: p.id, name: p.name }))
  } catch (e) {
    sbx.providers = []
  }
}
async function sbxLoad() {
  await sbxLoadProviders()
  let url = '/runtime/cloud-sandboxes?page=' + sbx.page + '&page_size=' + sbx.pageSize
  if (sbx.providerFilter) url += '&provider_id=' + sbx.providerFilter
  if (sbx.stateFilter) url += '&state=' + encodeURIComponent(sbx.stateFilter)
  if (sbx.searchQ) url += '&q=' + encodeURIComponent(sbx.searchQ)
  try {
    const d = await G.API.get(url)
    sbx.total = d.total || 0
    sbx.rows = d.sandboxes || []
  } catch (e) {
    sbx.total = 0
    sbx.rows = []
  }
}
function sbxFilter() {
  sbx.page = 1
  sbxLoad()
}
const sbxFilterActive = computed(
  () => !!sbx.searchQ.trim() || sbx.providerFilter !== 0 || !!sbx.stateFilter
)
function clearSbxFilters() {
  sbx.searchQ = ''
  sbx.providerFilter = 0
  sbx.stateFilter = ''
  sbxFilter()
}
function sbxGoto(n) {
  if (n < 1 || n > sbxTotalPages.value || n === sbx.page) return
  sbx.page = n
  sbxLoad()
}
function sbxSetPageSize(e) {
  sbx.pageSize = Number(e.target.value) || 10
  sbx.page = 1
  sbxLoad()
}
function sbxCopyError() {
  const text = sbxError.text || ''
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(function () {
      G.app.showToast(t('sbx.sbx_error_copied'))
    })
  }
}
// ── Issue #476：跨仓失败空结果占比（异步摘要卡，失败静默） ──
const evGap = ref(null)
function loadEventGap() {
  G.API.get('/obs/events/failed-result-gap?limit=5')
    .then((d) => {
      evGap.value = d && d.total_failed ? d : null
    })
    .catch(() => {
      evGap.value = null
    })
}
function switchOvRange(r) {
  ovRange.value = r
  loadOverview()
  // 表格里的「按引擎/按任务」Token 列也要跟当前时间窗联动（原先写死 24h / 7d，
  // 切 1h 或 7d 时这两列与卡片口径不一致）；缓存按 range 失效，同窗内仍 60s 一次。
  tokColAt = 0
  loadTokCols(true)
}
function toggleAuto() {
  if (autoOn.value) startAuto()
  else stopAuto()
}
function startAuto() {
  stopAuto()
  obsTimer = setInterval(() => refreshObs(true), 10000)
}
function setWorkerPageSize(e) {
  workerPageSize.value = Number(e.target.value) || 10
  workerPage.value = 0
}
function setRuntimePageSize(e) {
  runtimePageSize.value = Number(e.target.value) || 10
  runtimePage.value = 0
}
function setTimelinePageSize(e) {
  timelinePageSize.value = Number(e.target.value) || 10
  timelinePage.value = 0
}
function stopAuto() {
  if (obsTimer) {
    clearInterval(obsTimer)
    obsTimer = null
  }
  G.window._stopObsAutoRan = true
}
// Issue #2132 A3：页面不可见时停止 10s 轮询，切回前台立即刷新一次并恢复轮询。
// 只在用户开着 autoOn 时生效；后台标签页不再空耗服务端采样与配额。
function _obsVisibilityHandler() {
  if (G.document.visibilityState === 'hidden') {
    if (obsTimer) {
      clearInterval(obsTimer)
      obsTimer = null
    }
  } else if (autoOn.value && !obsTimer) {
    refreshObs(true)
    startAuto()
  }
}
// app.js 离开 observability 时调（typeof 守卫契约）
G.window.stopObsAuto = stopAuto

// ═══ 总览 ═══
const ovStaleAt = ref('')
const ovDegraded = computed(() => {
  const d = (ovData.value || {}).degraded
  return Array.isArray(d) ? d : []
})
const ovStale = computed(() => !!ovStaleAt.value || ovDegraded.value.length > 0)
const ovStaleText = computed(() =>
  ovStaleAt.value ? t('obs_stale_since', { time: ovStaleAt.value }) : t('obs_partial')
)
const ovSectionDegraded = (name) => ovDegraded.value.indexOf(name) >= 0
const ovKpiQueue = computed(() =>
  ovSectionDegraded('tasks') ? '—' : kpiVal(ovKpis.value.queue_depth)
)
const ovKpiTokens = computed(() =>
  ovSectionDegraded('tokens')
    ? '—'
    : kpiVal(ovKpis.value.tokens, (v) => Number(v).toLocaleString())
)
const ovScopeRepos = computed(() => kpiVal((ovScope.value || {}).repos))
function ovChartEmpty(name) {
  const chartSource = (ovCharts.value || {}).source
  if (name === 'task_outcome' && ovSectionDegraded('tasks') && chartSource !== 'rollup') return true
  if (name === 'token_trend' && ovSectionDegraded('tokens') && chartSource !== 'rollup') return true
  if (name === 'model_share' && ovSectionDegraded('tokens')) return true
  const v = (ovCharts.value || {})[name]
  return v === null || v === undefined || (Array.isArray(v) && !v.length)
}
function loadOverview() {
  ovLoading.value = true
  ovError.value = ''
  const full = repoFull()
  const qs =
    (full ? 'repo=' + encodeURIComponent(full) + '&' : '') +
    'range=' +
    encodeURIComponent(ovRange.value)
  Promise.all([
    API()
      .get('/obs/overview?' + qs)
      .catch(() => null),
    API()
      .get('/obs/alerts?' + qs)
      .catch(() => null),
    API()
      .get('/obs/tokens/stages?' + qs)
      .catch(() => null),
  ])
    .then(function (results) {
      if (G.window._currentView !== 'observability' || section.value !== 'overview') return
      const d = results[0]
      setOvIssueTokens(results[2])
      ovLoading.value = false
      if (!d) {
        ovStaleAt.value = new Date().toLocaleTimeString('zh-CN')
        if (!ovData.value) ovError.value = t('load_failed', { msg: 'overview' })
        return
      }
      // 横幅读 `ovData.alerts`：必须把第二份响应（/obs/alerts）接进来，
      // 否则首屏与定时刷新恒走"当前无告警"分支，只有点开面板后才正确（T1）。
      alertsCache = results[1] || null
      ovStaleAt.value = ''
      ovData.value = Object.assign({}, d, { alerts: alertsCache })
      ovKpis.value = d.kpis || {}
      ovScope.value = d.scope || null
      ovCharts.value = d.charts || {}
      lastUpdate.value = new Date().toLocaleTimeString('zh-CN')
      loadSlo()
      // 图表渲染（nextTick 等 DOM 就位）
      nextTick(function () {
        renderOverviewCharts()
      })
    })
    .catch(function (e) {
      ovLoading.value = false
      ovStaleAt.value = new Date().toLocaleTimeString('zh-CN')
      if (!ovData.value) ovError.value = t('load_failed', { msg: e.message || e })
    })
}
function renderOverviewCharts() {
  const C = ovCharts.value || {}
  const echarts = G.echarts
  const mkChart = function (el, option) {
    if (!el) return
    if (!echarts) {
      el.innerHTML =
        '<div class="ts t3" style="padding: 20px 0">' + t('ov.charts_unavailable') + '</div>'
      return
    }
    try {
          // 1) 同一容器只留一个实例（原来每次刷新都 init 一个新的，key 还带 Math.random）
    const prevInst = echarts.getInstanceByDom && echarts.getInstanceByDom(el)
    if (prevInst) prevInst.dispose()
    const ch = echarts.init(el, null, ECHARTS_INIT_OPTS)
    // 2) 关掉动画 + 工具框过渡：鼠标在图上滑时 ECharts 每帧重绘 canvas，
    //    再叠加卡片的 backdrop-filter 会被迫重采样 → 掉帧
    if (option.tooltip) {
      // richText = 工具框画在 canvas 里，不再每帧改 DOM 触发整页 layout（鼠标跟手的关键）
      option.tooltip.renderMode = 'richText'
      option.tooltip.confine = true
      option.tooltip.transitionDuration = 0
      option.tooltip.animation = false
      if (option.tooltip.axisPointer) option.tooltip.axisPointer.animation = false
    }
    ch.setOption(Object.assign({ animation: false }, option))
    chartRefs[el.className + Math.random()] = ch
    } catch (e) {
      el.innerHTML = '<div class="ts t3" style="padding: 20px 0">' + t('ov.chart_failed') + '</div>'
    }
  }
  const fmtAxis = function (iso) {
    const d = new Date(iso)
    if (isNaN(d.getTime())) return ''
    const hm = String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0')
    return ovRange.value === '7d' ? d.getMonth() + 1 + '/' + d.getDate() + ' ' + hm : hm
  }
  // 图表配色与原型观测页 cloud-light 主题保持一致
  const C_BLUE = '#1476FF'
  const C_MINT = '#0BB8B2'
  const C_INDIGO = '#6E51E0'
  const C_KELLY = '#5CB300'
  const C_ORANGE = '#FF7500'
  const C_RED = '#FA2A2D'
  const PALETTE = [C_BLUE, C_MINT, C_INDIGO, C_KELLY, '#FFB700', '#33BCF2', '#BA53E6', '#F24998']
  const AXIS_TXT = { fontSize: 10, color: '#86868b' }
  const AXIS_NAME = { fontSize: 10, color: '#86868b' }
  const SPLIT_LINE = { show: true, lineStyle: { color: '#eee', type: 'dashed' } }
  const catAxis = function (data) {
    return {
      type: 'category',
      data: data,
      axisLine: { lineStyle: { color: '#e3e3e7' } },
      axisTick: { show: false },
      axisLabel: AXIS_TXT,
      splitLine: { show: false },
    }
  }
  const valAxis = function (extra) {
    return Object.assign(
      {
        type: 'value',
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: AXIS_TXT,
        splitLine: SPLIT_LINE,
      },
      extra || {}
    )
  }
  // 横向滚动图例固定占一行：窄卡片里普通图例换行会向上顶进横坐标
  const legendBase = {
    type: 'scroll',
    bottom: 0,
    left: 'center',
    width: '94%',
    icon: 'circle',
    itemWidth: 8,
    itemHeight: 8,
    itemGap: 16,
    pageIconSize: 8,
    pageIconColor: '#86868b',
    pageIconInactiveColor: '#c7c7cc',
    pageTextStyle: { fontSize: 10, color: '#86868b' },
    textStyle: { fontSize: 11, color: '#6e6e73' },
  }
  const to = C.task_outcome || {}
  const labels = (to.buckets || []).map(fmtAxis)
  mkChart(chartRefsEl('chartOutcome'), {
    tooltip: { trigger: 'axis' },
    legend: Object.assign(
      { data: [t('ov.s_completed'), t('ov.s_cancelled'), t('ov.s_failed'), t('ov.s_rate')] },
      legendBase
    ),
    grid: { left: 38, right: 46, top: 34, bottom: 54 },
    xAxis: catAxis(labels),
    yAxis: [
      valAxis({
        name: t('ov.s_task_count'),
        minInterval: 1,
        nameTextStyle: AXIS_NAME,
        nameGap: 10,
      }),
      valAxis({
        name: t('ov.s_rate'),
        min: 0,
        max: 100,
        splitLine: { show: false },
        nameTextStyle: AXIS_NAME,
        nameGap: 10,
      }),
    ],
    series: [
      {
        name: t('ov.s_completed'),
        type: 'bar',
        stack: 'o',
        barMaxWidth: 8,
        itemStyle: { color: C_BLUE },
        data: to.completed || [],
      },
      {
        name: t('ov.s_cancelled'),
        type: 'bar',
        stack: 'o',
        barMaxWidth: 8,
        itemStyle: { color: C_ORANGE },
        data: to.cancelled || [],
      },
      {
        name: t('ov.s_failed'),
        type: 'bar',
        stack: 'o',
        barMaxWidth: 8,
        itemStyle: { color: C_RED },
        data: to.failed || [],
      },
      {
        name: t('ov.s_rate'),
        type: 'line',
        yAxisIndex: 1,
        smooth: true,
        connectNulls: true,
        symbol: 'circle',
        symbolSize: 5,
        itemStyle: { color: C_KELLY },
        lineStyle: { width: 2, color: C_KELLY },
        data: to.rate || [],
      },
    ],
  })
  const tt = C.token_trend || {}
  mkChart(chartRefsEl('chartToken'), {
    tooltip: { trigger: 'axis' },
    legend: Object.assign({ data: [t('ov.s_input'), t('ov.s_output'), t('ov.s_cache')] }, legendBase),
    grid: { left: 46, right: 18, top: 30, bottom: 52 },
    xAxis: catAxis((tt.buckets || []).map(fmtAxis)),
    yAxis: [valAxis({ name: 'Tokens', nameTextStyle: AXIS_NAME, nameGap: 10 })],
    series: [
      {
        name: t('ov.s_input'),
        type: 'bar',
        barMaxWidth: 8,
        barGap: '25%',
        itemStyle: { color: C_BLUE },
        data: tt.input || [],
      },
      {
        name: t('ov.s_output'),
        type: 'bar',
        barMaxWidth: 8,
        itemStyle: { color: C_MINT },
        data: tt.output || [],
      },
      {
        name: t('ov.s_cache'),
        type: 'bar',
        barMaxWidth: 8,
        itemStyle: { color: C_INDIGO },
        data: tt.cache || [],
      },
    ],
  })
  const ms = (C.model_share || []).filter(function (m) {
    return m && (Number(m.share) > 0 || Number(m.tokens) > 0)
  })
  const tokenTotal = ms.reduce(function (s, m) {
    return s + (Number(m.tokens) || 0)
  }, 0)
  const shares = ms.map(function (m) {
    const n = Number(m.share)
    if (isFinite(n) && n > 0) return n
    return tokenTotal > 0 ? Math.round(((Number(m.tokens) || 0) / tokenTotal) * 100) : 0
  })
  const modelNames = ms.map(function (m, i) {
    return m.model || '#' + (i + 1)
  })
  mkChart(chartRefsEl('chartModel'), {
    tooltip: {
      trigger: 'item',
      formatter: function (p) {
        const m = ms[p.seriesIndex] || {}
        return (
          (m.model || p.seriesName) +
          '<br/>' +
          (Number(m.tokens) || 0).toLocaleString() +
          ' tokens · ' +
          (shares[p.seriesIndex] || 0) +
          '%'
        )
      },
    },
    legend: Object.assign(
      {
        data: modelNames,
        itemGap: 8,
        formatter: function (n) {
          const s = String(n || '')
          return s.length > 10 ? s.slice(0, 9) + '…' : s
        },
      },
      legendBase,
      { textStyle: { fontSize: 10, color: '#6e6e73' } }
    ),
    grid: { left: 76, right: 20, top: 12, bottom: 52 },
    xAxis: valAxis({ min: 0, max: 100, interval: 20 }),
    yAxis: {
      type: 'category',
      data: [t('ov.s_call_share')],
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: AXIS_TXT,
    },
    series: ms.map(function (m, i) {
      return {
        name: modelNames[i],
        type: 'bar',
        stack: 'share',
        barWidth: 12,
        itemStyle: { color: PALETTE[i % PALETTE.length] },
        label: {
          show: true,
          position: 'inside',
          fontSize: 10,
          color: '#fff',
          formatter: function (p) {
            return Number(p.value) >= 6 ? String(Math.round(Number(p.value))) : ''
          },
        },
        data: [shares[i]],
      }
    }),
  })
}
// 模板 ref 收集（图表容器）
const chartEls = {}
function cssVar(name, fallback) {
  try {
    const cs = G.getComputedStyle(G.document.documentElement)
    const v = cs.getPropertyValue(name).trim()
    return v || fallback
  } catch (e) {
    return fallback
  }
}
function chartRefsEl(name) {
  return chartEls[name]
}
function setChartEl(name, el) {
  if (el) chartEls[name] = el
}
// SLO 卡
function loadSlo() {
  const full = repoFull()
  API()
    .get('/obs/slo' + (full ? '?repo=' + encodeURIComponent(full) : ''))
    .then(function (d) {
      sloData.value = d || { slos: [] }
    })
    .catch(function () {})
}
const sloCardHtml = computed(() => {
  const list = (sloData.value || {}).slos || []
  if (!list.length) return ''
  const cards = list
    .map(function (s) {
      const st = String(s.state || '')
      const color =
        st === 'breached'
          ? '#f23030'
          : st === 'warning'
            ? '#d97706'
            : st === 'no_data'
              ? '#a1a1a6'
              : '#5cb300'
      const cardCls =
        st === 'breached'
          ? 'slo-bad'
          : st === 'warning'
            ? 'slo-warn'
            : st === 'no_data'
              ? 'slo-none'
              : 'slo-ok'
      const tagCls = st === 'breached' ? 'r' : st === 'warning' ? 'a' : st === 'ok' ? 'g' : ''
      const show = function (v, suffix) {
        return v === null || v === undefined ? '—' : Math.round(Number(v) * 10) / 10 + suffix
      }
      const valuePct = s.value === null || s.value === undefined ? null : Number(s.value) * 100
      const targetPct = Number(s.target || 0) * 100
      const barW = valuePct === null || !isFinite(valuePct) ? 0 : Math.max(0, Math.min(100, valuePct))
      const targetX = isFinite(targetPct) ? Math.max(0, Math.min(100, targetPct)) : 0
      const valTxt = show(valuePct, '%')
      const targetTxt = show(targetPct, '%')
      return (
        '<div class="obv-slocard ' +
        cardCls +
        '" style="border-left:3px solid ' +
        color +
        '">' +
        '<div class="slo-hd"><div class="k">' +
        esc(tOr('observability.slo_name.' + s.name, s.name)) +
        '</div><span class="tag ' +
        tagCls +
        '">' +
        esc(tOr('observability.slo_state.' + st, st || '—')) +
        '</span></div>' +
        '<div class="v-row"><div class="v" style="color:' +
        color +
        '">' +
        valTxt +
        ' <small>/ ' +
        t('slo_target') +
        ' ' +
        targetTxt +
        '</small></div><div class="sub">' +
        t('slo_budget_left') +
        ' ' +
        show(s.budget_remaining_pct, '%') +
        '</div></div>' +
        '<div class="slo-bar" title="' +
        esc(valTxt + ' · ' + t('slo_target') + ' ' + targetTxt) +
        '"><i style="width:' +
        barW +
        '%;background:' +
        color +
        '"></i><b style="left:' +
        targetX +
        '%"></b></div>' +
        '</div>'
      )
    })
    .join('')
  return (
    '<div class="obv-slowrap"><div class="obv-slogrid">' +
    cards +
    '</div><p class="obv-slohint">' +
    t('slo_title') +
    ' · ' +
    t('slo_hint') +
    '</p></div>'
  )
})
// 告警横幅
const bannerHtml = computed(() => {
  const a = (ovData.value || {}).alerts || alertsCache
  const s = (a && a.summary) || {}
  const n = s.firing || 0
  if (!n) {
    return (
      '<div class="obv-banner-ok"><span class="obv-banner-ico">✔</span><span class="ts t2">' +
      t('banner.ok') +
      '</span></div>'
    )
  }
  const lt = s.latest || {}
  const detail = lt.rule_name
    ? t('rule.' + lt.rule_name) + ' · ' + shortRepo(lt.repo_key) + ' · ' + metricVal(lt)
    : ''
  return (
    '<div class="obv-banner-warn">' +
    '<svg class="obv-alert-ico" viewBox="0 0 24 24"><path d="M10.3 3.9L1.8 18a2 2 0 001.7 3h17a2 2 0 001.7-3L13.7 3.9a2 2 0 00-3.4 0z"/><path d="M12 9v4M12 17h.01"/></svg>' +
    '<span class="obv-banner-text">' +
    esc(t('banner.firing', { n: n })) +
    (detail ? ' — ' + esc(detail) : '') +
    ' <a class="alert-link" href="javascript:void(0)" onclick="window.__obvOpenAlerts()">' +
    esc(t('banner.view')) +
    '</a></span></div>'
  )
})
let alertsCache = null
G.window.__obvOpenAlerts = function () {
  openAlertPanel()      // 只走一个入口：原来这里还写过 `alertPanel.value_open = true`（无效属性，纯噪音）
}

// ═══ 设备分区数据 ═══
let lastOpsRepoKey = null
function refreshObs(isAuto) {
  const repo = currentRepo()
  const repoParam = repo && repo.fullName ? '?repo=' + encodeURIComponent(repo.fullName) : ''
  // 换仓库=换 worker 可见集，页码必须归零，否则沿用上个仓库的页码会切到空页
  const _repoKey = (repo && repo.fullName) || ''
  if (_repoKey !== lastOpsRepoKey) {
    lastOpsRepoKey = _repoKey
    workerPage.value = 0
  }
  if (!isAuto) {
    API()
      .get('/dashboard/ops/probe-now')
      .catch(() => null)
  }
  API()
    .get('/dashboard/ops/overview' + repoParam)
    .catch(() => null)
    .then(function (ops) {
      // 失败不要覆盖上一份有效快照：旧实现在这里直接赋值 null/error，于是
      // realOps 退回 fallbackOps，而 fallback 的数值是硬编码 0 —— 表现为
      // worker 卡片「一会儿全 0、一会儿正常」。现在保留旧值并标记失败时间。
      if (ops && !ops.error) {
        // workers 段降级时不要把整块清空：保留上一份有效列表并沿用 stale 标记，
        // 否则页面会在「有卡片」和「空列表」之间来回跳（用户报的「有时候是空的」）。
        const _deg = Array.isArray(ops.degraded) ? ops.degraded : []
        const _prev = opsData.value && !opsData.value.error ? opsData.value : null
        if (_prev && _deg.indexOf('workers') >= 0 &&
            ((_prev.workers || {}).list || []).length) {
          ops = Object.assign({}, ops, { workers: _prev.workers })
        }
        opsData.value = ops
        opsFailedAt.value = ''
      } else {
        opsFailedAt.value = new Date().toLocaleTimeString('zh-CN')
      }
      obsLoaded.value = true
      lastUpdate.value = new Date().toLocaleTimeString('zh-CN')
      if (section.value === 'devices' || tab.value === 'tasks') loadTokCols()
      if (isAuto && section.value === 'inspect' && tab.value === 'events') eventSoftRefresh()
      if (isAuto && section.value === 'inspect' && tab.value === 'efficiency') loadEff(true)
    })
}
const realOps = computed(() => {
  const ops = opsData.value
  if (ops && !ops.error) return ops
  return fallbackOps()
})
function fallbackOps() {
  // 未知（不是「0」）：拿不到 overview 时卡片显示 —，不再画成 0。
  return {
    tasks: null,
    runtimes: null,
    workers: null,
    degraded: [],
  }
}
const opsDegraded = computed(() => {
  const d = (realOps.value || {}).degraded
  return Array.isArray(d) ? d : []
})
// null 表示「这一块没拿到数据」，与「真的 0 台」区分开（后端 degraded 段同理）
const opsWorkers = computed(() => {
  const cur = realOps.value || {}
  const w = cur.workers
  if (!w || opsDegraded.value.indexOf('workers') >= 0) {
    return { total: null, online: null, offline: null, list: [] }
  }
  return w
})
const opsRuntimes = computed(() => {
  const cur = realOps.value || {}
  const r = cur.runtimes
  if (!r || opsDegraded.value.indexOf('runtimes') >= 0) {
    return { total: null, online: null, offline: null, list: [], by_mode: {} }
  }
  return r
})
const opsFailedAt = ref('')
const opsStale = computed(() => !!opsFailedAt.value || opsDegraded.value.length > 0)
function kpiVal(v, fmt) {
  if (v === null || v === undefined) return '—'
  return fmt ? fmt(v) : v
}
const taskStats = computed(() => {
  if (opsDegraded.value.indexOf('tasks') >= 0) {
    return { total: null, completed: null, in_progress: null, failed: null, blocked: null }
  }
  return ((realOps.value || {}).tasks || {}).issue_stats || {}
})
const sortedWorkers = computed(() =>
  (opsWorkers.value.list || [] || []).slice().sort((a, b) => {
    const na = workerDisplayName(a).toLowerCase()
    const nb = workerDisplayName(b).toLowerCase()
    return na < nb ? -1 : na > nb ? 1 : 0
  })
)
const workerTotalPages = computed(() =>
  Math.max(1, Math.ceil(sortedWorkers.value.length / workerPageSize.value))
)
// 页码夹取：worker 数会随心跳/过期变化，停在第 2 页而列表变短时旧实现会切出空数组，
// 于是整块卡片区域空白（既没有卡片也没有"无远端 Worker"提示）。这里按当前总页数夹取，
// 并在总页数缩小时把页码拉回最后一页。
const pageWorkers = computed(() => {
  const total = workerTotalPages.value
  const p = Math.min(Math.max(0, workerPage.value), total - 1)
  return sortedWorkers.value.slice(p * workerPageSize.value, (p + 1) * workerPageSize.value)
})
watch(workerTotalPages, function (n) {
  if (workerPage.value > n - 1) workerPage.value = Math.max(0, n - 1)
})
const workerPageButtons = computed(() => {
  const pages = workerTotalPages.value
  if (pages <= 1) return [1]
  let start = Math.max(1, workerPage.value + 1 - 3)
  let end = Math.min(pages, start + 6)
  if (end - start < 6) start = Math.max(1, end - 6)
  const out = []
  if (start > 1) { out.push(1); if (start > 2) out.push('...') }
  for (let i = start; i <= end; i++) out.push(i)
  if (end < pages) { if (end < pages - 1) out.push('...'); out.push(pages) }
  return out
})
const workerGotoDraft = ref('')
function applyWorkerGoto() {
  const n = parseInt(workerGotoDraft.value, 10)
  if (!Number.isFinite(n)) return
  workerPage.value = Math.min(Math.max(0, n - 1), workerTotalPages.value - 1)
  workerGotoDraft.value = ''
}
function wkKey(wk) {
  return wk.id != null ? wk.id : (wk.device_name || wk.name || '').replace(/[^a-zA-Z0-9_-]/g, '_')
}
// 指标格式化：没有采样（null/空/NaN）一律显 '—'，不画成长度为 NaN 的空条。
function numOrNull(v) {
  if (v === null || v === undefined || v === '') return null
  const n = Number(v)
  return isFinite(n) ? n : null
}
function pctText(v) {
  const n = numOrNull(v)
  return n === null ? '—' : n.toFixed(1) + '%'
}
function sizeText(mb) {
  const n = numOrNull(mb)
  if (n === null || n <= 0) return ''
  return n >= 1024 ? (n / 1024).toFixed(1) + 'G' : Math.round(n) + 'M'
}
// 内存显示「已用 / 总量」（心跳只上报百分比，分母来自机型 spec；解析不出就退回百分比）
function memText(wk) {
  const used = numOrNull(wk.memory_used_mb)
  const total = numOrNull(wk.memory_total_mb)
  if (used !== null && total) {
    const u = sizeText(used)
    const tot = sizeText(total)
    if (u && tot) return u + ' / ' + tot
  }
  return pctText(wk.memory_percent)
}
// 心跳断了（或从来没采到过）的 worker，库里存的是最后一次采样值，很多是 0.0。
// 这种卡片的 0% 是假数据，统一显示 —，避免把「没数据」看成「机器很闲/空载」。
function workerBars(wk) {
  const stale = !!wk.metrics_stale
  const cpu = numOrNull(wk.cpu_percent)
  const mem = numOrNull(wk.memory_percent)
  const tmp = numOrNull(wk.tmp_percent)
  const disk = numOrNull(wk.disk_percent)
  const bw = numOrNull(wk.bandwidth_percent)
  return [
    {
      label: t('cpu'),
      pct: stale || cpu === null ? 0 : cpu,
      text: stale ? '—' : pctText(wk.cpu_percent),
    },
    {
      label: t('mem'),
      pct: stale || mem === null ? 0 : mem,
      text: stale ? '—' : memText(wk),
    },
    {
      label: t('tmp'),
      pct: stale || tmp === null ? 0 : tmp,
      text: stale ? '—' : pctText(wk.tmp_percent),
    },
    {
      label: t('disk'),
      pct: stale || disk === null ? 0 : disk,
      text: stale ? '—' : pctText(wk.disk_percent),
    },
    {
      label: t('bandwidth'),
      pct: stale || bw === null ? 0 : bw,
      text: stale ? '—' : (numOrNull(wk.bandwidth_mbps) || 0).toFixed(1) + ' Mbps',
    },
  ]
}
// 指标过期提示（分钟数；未知则不显示数字）
function staleHint(wk) {
  const age = numOrNull(wk.metrics_age_seconds)
  const mins = age === null ? null : Math.floor(age / 60)
  return mins === null ? t('metrics_stale') : t('metrics_stale_min', { n: mins })
}
const sortedRuntimes = computed(() =>
  (opsRuntimes.value.list || [] || [])
    .slice()
    .sort((a, b) => (a.device_name || '').localeCompare(b.device_name || ''))
)
const availDevices = computed(() => [
  ...new Set(sortedRuntimes.value.map((r) => r.device_name || '-').filter((d) => d && d !== '-')),
])
const filteredRuntimes = computed(() => {
  const devSet = rtDeviceFilter.value
    ? new Set(sortedRuntimes.value.map((rt) => rt.device_name || ''))
    : null
  return sortedRuntimes.value.filter(function (rt) {
    const dev = rt.device_name || ''
    if (rtDeviceFilter.value && devSet.has(rtDeviceFilter.value) && dev !== rtDeviceFilter.value)
      return false
    if (rtSearch.value) {
      const q = rtSearch.value.trim().toLowerCase()
      if (
        q &&
        !(rt.name || '').toLowerCase().includes(q) &&
        !(rt.device_name || '').toLowerCase().includes(q) &&
        !(rt.version || '').toLowerCase().includes(q) &&
        !(rt.mode || '').toLowerCase().includes(q)
      )
        return false
    }
    return true
  })
})
const runtimeTotalPages = computed(() =>
  Math.max(1, Math.ceil(filteredRuntimes.value.length / runtimePageSize.value))
)
const pageRuntimes = computed(() =>
  filteredRuntimes.value.slice(
    runtimePage.value * runtimePageSize.value,
    (runtimePage.value + 1) * runtimePageSize.value
  )
)
const runtimePageButtons = computed(() => {
  const pages = runtimeTotalPages.value
  if (pages <= 1) return [1]
  let start = Math.max(1, runtimePage.value + 1 - 3)
  let end = Math.min(pages, start + 6)
  if (end - start < 6) start = Math.max(1, end - 6)
  const out = []
  if (start > 1) { out.push(1); if (start > 2) out.push('...') }
  for (let i = start; i <= end; i++) out.push(i)
  if (end < pages) { if (end < pages - 1) out.push('...'); out.push(pages) }
  return out
})
const runtimeGotoDraft = ref('')
function applyRuntimeGoto() {
  const n = parseInt(runtimeGotoDraft.value, 10)
  if (!Number.isFinite(n)) return
  runtimePage.value = Math.min(Math.max(0, n - 1), runtimeTotalPages.value - 1)
  runtimeGotoDraft.value = ''
}
function loadColor(rti) {
  const running = rti.running || 0
  const maxC = rti.max_concurrent || 0
  return running >= maxC * 2
    ? 'var(--r)'
    : running >= maxC
      ? 'var(--y)'
      : running > 0
        ? 'var(--g)'
        : 'var(--t3)'
}
function avgDurStr(rti) {
  const d = rti.avg_duration || 0
  return d ? (d > 60 ? Math.round(d / 60) + 'm' + Math.round(d % 60) + 's' : d + 's') : '-'
}
function avgDurColor(rti) {
  const d = rti.avg_duration || 0
  return d > 300 ? 'var(--r)' : d > 60 ? 'var(--y)' : 'var(--g)'
}
function healthScoreHtml(rti) {
  const s = rti.health_score
  if (s === null || s === undefined) return '-'
  const c = s === 0 ? 'var(--r)' : s < 50 ? 'var(--y)' : 'var(--g)'
  const cf =
    rti.health_consecutive_failures > 0
      ? ' <span style="font-size:9px;opacity:.7">' + esc(t('health_failures', { n: rti.health_consecutive_failures })) + '</span>'
      : ''
  const hb = rti.health_heartbeat_alive === false ? esc(t('health_lost')) : ''
  return (
    '<span style="color:' +
    c +
    ';font-weight:600">' +
    s +
    '</span>' +
    cf +
    (hb ? '<span style="font-size:9px;opacity:.7">' + hb + '</span>' : '')
  )
}
function probeIcon(ps) {
  // Issue #4219：degraded = 本机探活软失败未达阈值（可认领但降权）
  return { ok: '✅', fail: '❌', skip: '⏭', pending: '⏳', degraded: '⚠️' }[ps || 'pending'] || '⏳'
}
// 探活列胶囊：成功/失败/降级带色，其余用默认灰胶囊
function probeTagClass(ps) {
  return ps === 'ok' ? 'g' : ps === 'fail' ? 'r' : ps === 'degraded' ? 'a' : ''
}
function probeStr(ps, pl) {
  return ps === 'ok'
    ? pl + 's'
    : ps === 'pending'
      ? t('probe_pending')
      : ps === 'skip'
        ? t('probe_skip')
        : ps === 'degraded'
          ? t('probe_degraded')
          : t('probe_fail')
}
// Token 列
function loadTokCols(force) {
  const now = Date.now()
  if (!force && now - tokColAt < 60000) return
  tokColAt = now
  const full = repoFull()
  const repoQ = full ? '&repo=' + encodeURIComponent(full) : ''
  API()
    .get('/obs/tokens/engines?range=' + ovRange.value + repoQ)
    .then(function (d) {
      const m = {}
      ;((d || {}).engines || []).forEach((e) => {
        m[String(e.engine_id)] = e.total
      })
      tokEngines.value = m
    })
    .catch(() => {})
  API()
    .get('/obs/tokens/tasks?range=' + ovRange.value + '&limit=500' + repoQ)
    .then(function (d) {
      const m = {}
      ;((d || {}).tasks || []).forEach((tk) => {
        m[String(tk.task_id)] = tk.total
      })
      tokTasks.value = m
    })
    .catch(() => {})
}
function tokForEngine(id) {
  return tokNum(tokEngines.value[String(id)])
}
function tokForTask(id) {
  return id ? tokNum(tokTasks.value[String(id)]) : '—'
}
function fmtCost(v) {
  const n = Number(v || 0)
  if (!isFinite(n) || n <= 0) return '—'
  return '$' + (n >= 1 ? n.toFixed(2) : n.toFixed(4))
}
function setOvIssueTokens(d) {
  const raw = d || {}
  const stages = Array.isArray(raw.stages) ? raw.stages : []
  let issues = Array.isArray(raw.issues) ? raw.issues : []
  if (!issues.length && stages.length) {
    const map = {}
    stages.forEach(function (s) {
      const id = String((s && s.issue_id) || '')
      if (!id) return
      let it = map[id]
      if (!it) {
        it = map[id] = {
          issue_id: id,
          repo_key: '',
          title: '',
          tasks: 0,
          input: 0,
          output: 0,
          cache_read: 0,
          cache_write: 0,
          total: 0,
          cost_usd: 0,
        }
      }
      if (!it.repo_key && s.repo_key) it.repo_key = s.repo_key
      it.tasks += Number(s.tasks || 0)
      it.input += Number(s.input || 0)
      it.output += Number(s.output || 0)
      it.cache_read += Number(s.cache_read || 0)
      it.cache_write += Number(s.cache_write || 0)
      it.total += Number(s.total || 0)
      it.cost_usd += Number(s.cost_usd || 0)
    })
    issues = Object.keys(map).map(function (k) {
      return map[k]
    })
  }
  ovIssueTokens.value = issues
    .slice()
    .sort(function (a, b) {
      return Number(b.total || 0) - Number(a.total || 0)
    })
    .slice(0, 100)
  ovIssueStagesAll.value = stages
}
function ovIssueStages(issueId) {
  return ovIssueStagesAll.value.filter(function (s) {
    return String((s && s.issue_id) || '') === String(issueId || '')
  })
}
function issueTokenUrl(it) {
  return vcsIssueUrl((it && it.repo_key) || repoFull(), (it && it.issue_id) || '')
}
function toggleOvIssue(issueId) {
  if (ovIssueOpen.has(issueId)) ovIssueOpen.delete(issueId)
  else ovIssueOpen.add(issueId)
}
function openIssueTasks(it) {
  timelineSearch.value = String((it && it.issue_id) || '').replace(/^#/, '')
  timelinePage.value = 0
  switchSection('inspect')
}
// 资源曲线
function loadResHistory() {
  const repo = currentRepo()
  const qp = ['range=' + encodeURIComponent(resRange.value)]
  if (repo && repo.fullName) qp.push('repo=' + encodeURIComponent(repo.fullName))
  API()
    .get('/obs/runtimes/history?' + qp.join('&'))
    .then(function (d) {
      if (G.window._currentView !== 'observability' || section.value !== 'devices') return
      resData.value = d || null
      nextTick(renderResChart)
    })
    .catch(function (e) {
      const el = chartEls.chartRes
      if (el)
        el.innerHTML =
          '<div class="ts t3" style="padding:14px 0">' +
          t('load_failed', { msg: (e && e.message) || e }) +
          '</div>'
    })
}
const resRuntimes = computed(() => (resData.value || {}).runtimes || [])
function resSeries(key) {
  const d = resData.value || {}
  const series = d.series || {}
  const ids = Object.keys(series)
  if (!ids.length) return []
  if (resRt.value) return (series[resRt.value] || {})[key] || []
  const n = ((series[ids[0]] || {})[key] || []).length
  const out = new Array(n).fill(null)
  for (let i = 0; i < n; i++) {
    let sum = 0
    let cnt = 0
    for (const id of ids) {
      const v = ((series[id] || {})[key] || [])[i]
      if (v !== null && v !== undefined) {
        sum += Number(v)
        cnt++
      }
    }
    out[i] = cnt ? Math.round((sum / cnt) * 10) / 10 : null
  }
  return out
}
function renderResChart() {
  const el = chartEls.chartRes
  if (!el) return
  const d = resData.value || {}
  const labels = (d.buckets || []).map(function (iso) {
    const dt = new Date(iso)
    if (isNaN(dt.getTime())) return ''
    const hm =
      String(dt.getHours()).padStart(2, '0') + ':' + String(dt.getMinutes()).padStart(2, '0')
    return resRange.value === '7d' ? dt.getMonth() + 1 + '/' + dt.getDate() + ' ' + hm : hm
  })
  if (!resSeries('cpu').some((v) => v !== null && v !== undefined)) {
    el.innerHTML =
      '<div class="ts t3" style="padding: 20px 0; text-align: center">' + t('res.empty') + '</div>'
    return
  }
  const echarts = G.echarts
  if (!echarts) {
    el.innerHTML =
      '<div class="ts t3" style="padding: 20px 0">' + t('ov.charts_unavailable') + '</div>'
    return
  }
  const mk = function (name, key, color) {
    return {
      name: name,
      type: 'line',
      smooth: true,
      showSymbol: false,
      connectNulls: true,
      itemStyle: { color: color },
      lineStyle: { width: 2 },
      data: resSeries(key),
    }
  }
  try {
    const ch = echarts.init(el, null, ECHARTS_INIT_OPTS)
    ch.setOption({
      tooltip: { trigger: 'axis' },
      legend: { top: 0, right: 0, itemWidth: 10, itemHeight: 8, textStyle: { fontSize: 11 } },
      grid: { left: 40, right: 16, top: 26, bottom: 22 },
      xAxis: { type: 'category', boundaryGap: false, data: labels, axisLabel: { fontSize: 10 } },
      yAxis: {
        type: 'value',
        min: 0,
        max: 100,
        axisLabel: { fontSize: 10, formatter: '{value}%' },
      },
      series: [
        mk(t('res.cpu'), 'cpu', CHART_INFO()),
        mk(t('res.mem'), 'mem', '#22a06b'),
        mk(t('res.disk'), 'disk', '#8b8b8b'),
      ],
    })
  } catch (e) {
    el.innerHTML = '<div class="ts t3" style="padding: 20px 0">' + t('ov.chart_failed') + '</div>'
  }
}
// watch resRt 变化重绘
watch(resRt, function () {
  nextTick(renderResChart)
})

// ═══ 任务列表（inspect/tasks） ═══
function loadTimeline() {
  timelineLoading.value = true
  timelineError.value = ''
  const full = repoFull()
  if (timelineCache && timelineCache.repo === full && Date.now() - timelineCache.ts < 30000) {
    timelineIssues.value = timelineCache.issues
    timelineLoading.value = false
    return
  }
  const repoParam = full ? '?repo=' + encodeURIComponent(full) : ''
  API()
    .get('/dashboard/ops/timeline' + repoParam)
    .then(function (d) {
      timelineCache = { repo: full, ts: Date.now(), issues: d.issues || [] }
      timelineIssues.value = d.issues || []
      timelineLoading.value = false
    })
    .catch(function (e) {
      timelineLoading.value = false
      timelineError.value = t('load_failed', { msg: e.message || e })
    })
}
const sortedIssues = computed(() =>
  timelineIssues.value.slice().sort((a, b) => {
    const na = parseInt((a.issueId || '').replace(/^#/, '')) || 0
    const nb = parseInt((b.issueId || '').replace(/^#/, '')) || 0
    return nb - na
  })
)
const filteredIssues = computed(() => {
  const q = timelineSearch.value.trim()
  if (!q) return sortedIssues.value
  if (q.startsWith('#')) {
    const num = q.substring(1)
    if (num)
      return sortedIssues.value.filter((iss) => (iss.issueId || '').replace(/^#/, '').includes(num))
    return sortedIssues.value
  }
  const ql = q.toLowerCase()
  return sortedIssues.value.filter(function (iss) {
    return (
      (iss.issueId || '').toLowerCase().includes(ql) || (iss.title || '').toLowerCase().includes(ql)
    )
  })
})
const timelineTotalPages = computed(() =>
  Math.max(1, Math.ceil(filteredIssues.value.length / timelinePageSize.value))
)
const timelinePageButtons = computed(() => {
  const pages = timelineTotalPages.value
  if (pages <= 1) return [1]
  let start = Math.max(1, timelinePage.value + 1 - 3)
  let end = Math.min(pages, start + 6)
  if (end - start < 6) start = Math.max(1, end - 6)
  const out = []
  if (start > 1) {
    out.push(1)
    if (start > 2) out.push('...')
  }
  for (let i = start; i <= end; i++) out.push(i)
  if (end < pages) {
    if (end < pages - 1) out.push('...')
    out.push(pages)
  }
  return out
})
const timelineGotoDraft = ref('')
function applyTimelineGoto() {
  const n = parseInt(timelineGotoDraft.value, 10)
  if (!Number.isFinite(n)) return
  timelinePage.value = Math.min(Math.max(0, n - 1), timelineTotalPages.value - 1)
  timelineGotoDraft.value = ''
}
const pageIssues = computed(() =>
  filteredIssues.value.slice(
    timelinePage.value * timelinePageSize.value,
    (timelinePage.value + 1) * timelinePageSize.value
  )
)
function issueHasFailed(iss) {
  return (iss.events || []).some((e) => e.status === 'failed')
}
function totalDurStr(iss) {
  const s = (iss.events || []).reduce((sum, e) => sum + (e.duration || 0), 0)
  if (!s || s <= 0) return '0s'
  if (s < 60) return Math.round(s) + 's'
  if (s < 3600) return Math.floor(s / 60) + 'm' + (s % 60 > 0 ? Math.round(s % 60) + 's' : '')
  return Math.floor(s / 3600) + 'h' + Math.floor((s % 3600) / 60) + 'm'
}
function issueUrl(iss) {
  return vcsIssueUrl(iss.repoKey || '', iss.issueId || '')
}
function engineWithIp(engine) {
  if (!engine) return '-'
  const devName = engine.split('-').slice(1).join('-')
  const workers = ((realOps.value || {}).workers || {}).list || []
  const w = workers.find((x) => x.device_name === devName)
  return w && w.last_ip ? engine + ' (' + w.last_ip + ')' : engine
}
function actionText(at) {
  if (at === 'a2a_event') return t('action_a2a_event')
  const map = {
    issue_opened: 'action_issue_opened',
    issue_comment: 'action_issue_comment',
    issue_updated: 'action_issue_updated',
    pull_request_opened: 'action_pull_request_opened',
    note_hook_pr: 'action_note_hook_pr',
    issue_closed: 'action_issue_closed',
    push: 'action_push',
  }
  return map[at] ? t(map[at]) : at
}
function toggleIssue(issueId) {
  if (expandedIssues.has(issueId)) expandedIssues.delete(issueId)
  else {
    expandedIssues.add(issueId)
    if (!issueViewModes[issueId]) issueViewModes[issueId] = 'diagram'
  }
}
function issueViewMode(issueId) {
  return issueViewModes[issueId] || 'diagram'
}
function setIssueView(issueId, mode) {
  issueViewModes[issueId] = mode
  if (mode === 'diagram') nextTick(() => renderMermaidFor(issueId))
}
function setDiagramRef(issueId, el) {
  if (el) {
    diagramRefs[issueId] = el
    if (
      expandedIssues.has(issueId) &&
      issueViewMode(issueId) === 'diagram' &&
      !mermaidRendered[issueId]
    ) {
      nextTick(() => renderMermaidFor(issueId))
    }
  }
}
// Mermaid 动态加载 + 时序图渲染
let mermaidEngine = null
async function getMermaid() {
  if (!mermaidEngine) {
    await new Promise(function (resolve, reject) {
      const s = document.createElement('script')
      s.src = 'https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js'
      s.onload = resolve
      s.onerror = reject
      document.head.appendChild(s)
    })
    mermaidEngine = G.window.mermaid
    mermaidEngine.initialize({
      startOnLoad: false,
      securityLevel: 'loose',
      theme: 'base',
      fontFamily: 'inherit',
      sequence: {
        mirrorActors: false,
        actorMargin: 60,
        messageMargin: 40,
        noteMargin: 10,
        boxMargin: 8,
      },
    })
  }
  return mermaidEngine
}
function mermaidId(a) {
  return (a || 'agent').replace(/[^a-zA-Z0-9_-]/g, '_')
}
function buildSequence(iss) {
  const agents = []
  for (const ev of iss.events) {
    const a = ev.agentType || '—'
    if (!agents.includes(a)) agents.push(a)
  }
  const lines = ['sequenceDiagram', 'autonumber']
  for (const a of agents) lines.push('    participant ' + mermaidId(a) + ' as ' + a)
  let prev = null
  for (const ev of iss.events) {
    const a = mermaidId(ev.agentType || '—')
    const tm = ev.createdAt ? fmtLocal(ev.createdAt).slice(11, 19) : ''
    const label = tm ? tm + ' ' + actionText(ev.eventType) : actionText(ev.eventType)
    if (prev && a !== prev) lines.push('    ' + prev + '->>' + a + ': ' + label)
    else lines.push('    Note over ' + a + ': ' + label)
    prev = a
  }
  return lines.join('\n')
}
async function renderMermaidFor(issueId) {
  const box = diagramRefs[issueId]
  if (!box || mermaidRendered[issueId]) return
  mermaidRendered[issueId] = true
  box.innerHTML = '<span class="ts t3">' + t('rendering') + '</span>'
  const iss = timelineIssues.value.find((i) => i.issueId === issueId)
  if (!iss) return
  let text = ''
  try {
    const mmd = await getMermaid()
    const uid = 'mmd-' + Math.random().toString(36).slice(2, 10)
    text = buildSequence(iss)
    try {
      await mmd.parse(text)
    } catch (pe) {
      /* parse 失败也尝试 render */
    }
    const result = await mmd.render(uid, text)
    box.innerHTML = result.svg || result
  } catch (err) {
    box.innerHTML =
      '<div style="padding:12px;color:var(--r);font-size:12px">' +
      t('sequence_render_failed', { msg: err.message || err }) +
      '</div>'
    box.innerHTML += '<pre class="obv-mmderr">' + text.replace(/</g, '&lt;') + '</pre>'
  }
}
// ═══ 事件视图（inspect/events） ═══
const eventSources = EVENT_SOURCES.map(([k, l]) => ({ k, l: t(l) }))
const eventStates = EVENT_STATES.map(([k, l]) => ({ k, l: t(l) }))
function pickEvSource(k) {
  evSource.value = evSource.value === k ? '' : k
  eventReload()
}
function pickEvState(k) {
  evState.value = evState.value === k ? '' : k
  eventReload()
}
function onEvRowClick(ev, iss) {
  if (ev.taskId)
    openTaskLog(ev.taskId, { issue: iss.issueId, seq: ev.seq, created: ev.createdAt || '' })
}
function setLogLevel(l) {
  logLevel.value = l
  loadLogs()
}
function clearLogTask() {
  logTask.value = ''
  loadLogs()
}
const logFilterActive = computed(
  () => !!logLevel.value || !!logSource.value || !!logQ.value.trim() || !!logTask.value
)
function clearLogFilters() {
  logLevel.value = ''
  logSource.value = ''
  logQ.value = ''
  logTask.value = ''
  loadLogs()
}
function pickResRange(r) {
  resRange.value = r
  loadResHistory()
}
function eventQStr() {
  const full = repoFull()
  return (
    (full ? '&repo=' + encodeURIComponent(full) : '') +
    (evSource.value ? '&sources=' + encodeURIComponent(evSource.value) : '') +
    (evState.value ? '&state=' + encodeURIComponent(evState.value) : '') +
    (evQ.value ? '&q=' + encodeURIComponent(evQ.value) : '')
  )
}
function eventReload() {
  evCursor.value = null
  evMore.value = false
  evNew.value = []
  evPage.value = 0
  evGotoDraft.value = ''
  loadEvents(false)
}
const evFilterActive = computed(() => !!evSource.value || !!evState.value || !!evQ.value.trim())
function clearEvFilters() {
  evSource.value = ''
  evState.value = ''
  evQ.value = ''
  eventReload()
}
function evGoPage(delta) {
  const np = evPage.value + delta
  if (np < 0 || np >= evTotalPages.value) return
  evPage.value = np
}
function evGoto(n) {
  if (n < 1 || n > evTotalPages.value || n === evPage.value + 1) return
  evPage.value = n - 1
}
function evSetPageSize(e) {
  evPageSize.value = Number(e.target.value) || 10
  evPage.value = 0
}
function evApplyGoto() {
  const n = parseInt(evGotoDraft.value, 10)
  if (!Number.isFinite(n)) return
  evPage.value = Math.min(Math.max(1, n), evTotalPages.value) - 1
  evGotoDraft.value = ''
}
function loadEvents(append) {
  eventsLoading.value = !append
  const qs = eventQStr()
  const curQ = append && evCursor.value ? '&before=' + encodeURIComponent(evCursor.value) : ''
  API()
    .get('/obs/events?limit=50' + qs + curQ)
    .then(function (d) {
      d = d || {}
      if (append) {
        const cur = eventsData.value.events || []
        eventsData.value = d
        eventsData.value.events = cur.concat(d.events)
      } else {
        eventsData.value = d
        eventsData.value.events = d.events
      }
      evCursor.value = d.next_cursor || null
      evMore.value = !!d.next_cursor
      eventsLoading.value = false
    })
    .catch(function () {
      eventsLoading.value = false
      eventsData.value = { events: [] }
    })
}
// 软刷新（30s 一次，只攒新事件不打断阅读）
function eventSoftRefresh() {
  const now = Date.now()
  if (now - evLastSoft < 30000) return
  evLastSoft = now
  API()
    .get('/obs/events?limit=50' + eventQStr())
    .then(function (d) {
      const known = eventsData.value.events || []
      const seen = {}
      known.forEach((x) => {
        seen[x.key] = 1
      })
      evNew.value = (d || {}).events.filter((x) => !seen[x.key])
    })
    .catch(() => {})
}
function applyNewEvents() {
  const list = evNew.value || []
  if (!list.length) return
  eventsData.value.events = list.concat(eventsData.value.events || [])
  evNew.value = []
  evPage.value = 0
}
function sourceLabel(e) {
  const s = String((e && e.source) || 'monitor')
  return tOr('observability.source.' + s, s)
}
function eventDimTarget(e) {
  const dim = String((e && e.dim_key) || '')
  if (dim.indexOf('runtime:') === 0) return t('device_short') + dim.slice(8)
  return ''
}
function eventTargetLabel(e) {
  const tg = e.target || {}
  const dev =
    tg.device_id ||
    (String(e.dim_key || '').indexOf('runtime:') === 0 ? String(e.dim_key).slice(8) : '')
  if (dev) return t('device_short') + dev
  const r = shortRepo(tg.repo_key || e.repo_key) || ''
  const num = String(tg.issue_id || e.issue_id || '').replace(/^#/, '')
  return r + (num ? ' #' + num : '') || '—'
}
function eventTitle(e) {
  if (e.source === 'change') return e.title || '' || t('kind.change')
  if (e.source === 'audit') return e.title || e.kind
  if (e.source === 'task') return tOr('observability.task_state.' + e.kind, e.kind || '')
  return tOr('observability.rule.' + e.kind, e.kind || '')
}
function eventStateLabel(e) {
  const key = e.state_label_key || 'observability.state.' + e.state
  return tOr(key, tOr('observability.ev_state.' + e.state, e.state || '—'))
}
function eventBadge(e) {
  if (e.outcome) {
    const label = tOr('observability.outcome.' + e.outcome, e.outcome)
    const bad = e.outcome === 'failed' || e.outcome === 'stuck'
    return '<span class="tag ' + (bad ? 'r' : 'b') + '">' + esc(label) + '</span>'
  }
  const sev = String(e.level || 'warning')
  const bad = sev === 'critical' || sev === 'severe' || sev === 'important' || sev === 'error'
  return (
    '<span class="tag ' +
    (bad ? 'r' : 'a') +
    '">' +
    severityText({ severity: e.level }) +
    '</span>'
  )
}
function eventActions(e) {
  const steps = Array.isArray(e.next_step) ? e.next_step : e.next_step ? [e.next_step] : []
  const tid = e.task_id || ''
  const dev =
    (e.target || {}).device_id ||
    (String(e.dim_key || '').indexOf('runtime:') === 0 ? String(e.dim_key).slice(8) : '')
  const num = String(e.issue_id || '').replace(/^#/, '')
  const url = vcsIssueUrl(e.repo_key || '', num)
  const btns = []
  steps.forEach(function (s) {
    if (s === 'timeline' && tid)
      btns.push(
        '<a class="obv-linka" onclick="window.__obvTimeline(\'' +
          tid +
          '\')">' +
          t('timeline') +
          '</a>'
      )
    else if (s === 'logs' && tid)
      btns.push(
        '<a class="obv-linka" onclick="window.__obvTaskLogFor(\'' +
          tid +
          '\')">' +
          t('logs_short') +
          '</a>'
      )
    else if (s === 'issue' && url)
      btns.push(
        '<a class="obv-linka" href="' +
          url +
          '" target="_blank" rel="noopener">' +
          t('issue_short') +
          '</a>'
      )
    else if (s === 'device' && dev)
      btns.push(
        '<a class="obv-linka" onclick="window.__obvDeviceTasks(' +
          dev +
          ')">' +
          t('device_short') +
          dev +
          '</a>'
      )
  })
  if (!btns.length && url)
    btns.push(
      '<a class="obv-linka" href="' +
        url +
        '" target="_blank" rel="noopener">' +
        t('issue_short') +
        '</a>'
    )
  return btns.join(' · ')
}
G.window.__obvTimeline = function (tid) {
  openTimeline(tid)
}
G.window.__obvTaskLogFor = function (tid) {
  openTaskLogModal(tid, '')
}
G.window.__obvDeviceTasks = function (dev) {
  openSessionModal({ id: Number(dev), name: t('device_short') + dev })
}
function toggleEventDetail(key) {
  if (openEventKeys.has(key)) openEventKeys.delete(key)
  else openEventKeys.add(key)
}
function eventDetailHtml(e) {
  if (!e) return t('no_data')
  const rows = []
  const add = function (label, val) {
    if (val !== '' && val !== null && val !== undefined && val !== '—')
      rows.push(
        '<span class="ts t2 obv-evd-l">' + label + '</span><span class="ts t2">' + val + '</span>'
      )
  }
  add(t('ev_metric'), e.metric || '')
  add(t('ev_value'), e.value === null || e.value === undefined ? '' : e.value)
  add(t('ev_threshold'), e.threshold === null || e.threshold === undefined ? '' : e.threshold)
  add(t('ev_detail'), e.detail ? String(e.detail) : '')
  add(t('event_view_col.started'), e.started_at ? alertTime(e.started_at) : '')
  add(t('event_view_col.duration'), durHuman(e.duration_sec))
  return rows.length ? rows.join('') : '<span class="ts t3">' + t('no_data') + '</span>'
}

// ═══ 错误日志（inspect/errorlogs） ═══
function loadLogs() {
  logsLoading.value = true
  logItems.value = []
  G.fetch('/api/obs/logs/sources', {
    signal: G.AbortSignal ? G.AbortSignal.timeout(10000) : undefined,
  })
    .then((r) => r.json())
    .then(function (d) {
      logSources.value = d.sources || []
    })
    .catch(() => {})
  const qp = ['limit=200']
  if (logLevel.value) qp.push('level=' + logLevel.value)
  if (logSource.value) qp.push('source=' + encodeURIComponent(logSource.value))
  if (logQ.value) qp.push('q=' + encodeURIComponent(logQ.value))
  if (logTask.value) qp.push('task_id=' + encodeURIComponent(logTask.value))
  const full = repoFull()
  if (full) qp.push('repo=' + encodeURIComponent(full))
  API()
    .get('/obs/logs?' + qp.join('&'))
    .then(function (d) {
      const items = d.items || []
      logItems.value = items
      logCountText.value = t('log_count_db', { count: items.length, total: d.total || 0 })
      logsLoading.value = false
    })
    .catch(function () {
      G.fetch(
        '/api/dashboard/ops/error-logs?limit=100' +
          (logLevel.value ? '&level=' + logLevel.value : '') +
          (logSource.value ? '&source=' + encodeURIComponent(logSource.value) : ''),
        { signal: G.AbortSignal ? G.AbortSignal.timeout(15000) : undefined }
      )
        .then((r) => r.json())
        .then(function (d) {
          const entries = d.entries || []
          logItems.value = entries.map(function (e) {
            return { ts: e.ts, source: e.source, msg: e.message || '', level: e.level }
          })
          logCountText.value =
            t('log_count', { count: entries.length, files: (d.files || []).length || 1 }) +
            ' ' +
            t('log_file_fallback')
          logsLoading.value = false
        })
        .catch(function (e) {
          logsLoading.value = false
          logCountText.value = t('load_failed', { msg: e.message })
        })
    })
}
function logLevelColor(level) {
  return level === 'ERROR' || level === 'CRITICAL' ? '#dc2828' : '#d49c0f'
}

// ═══ 插件观测（Issue #5516：/obs/plugin-calls summary + detail + coverage）═══
const pgRange = ref('24h')
const PG_RANGE_HOURS = { '24h': 24, '72h': 72, '7d': 168, '30d': 720 }
const pgSummary = ref({})
const pgLoading = ref(false)
const pgError = ref('')
const pgDetail = ref({})
const pgDetailLoading = ref(false)
const pgFacetPlugin = ref('')
const pgOutcome = ref('')
const pgQ = ref('')
const pgPage = ref(0)
const pgPageSize = ref(10)
const pgOpenRows = reactive(new Set())
const pgCoverage = ref({})
const pgIncludeDisabled = ref(false)

const pgStatsRows = computed(() => (pgSummary.value || {}).plugins || [])
const pgItems = computed(() => (pgDetail.value || {}).items || [])
const pgTotal = computed(() => (pgDetail.value || {}).total || 0)
const pgFacetPlugins = computed(
  () => ((pgDetail.value || {}).facets || {}).plugins || []
)
const pgTotalPages = computed(() => Math.max(1, Math.ceil(pgTotal.value / pgPageSize.value)))
const pgCovRows = computed(() => (pgCoverage.value || {}).rows || [])
const pgCovEngines = computed(() => (pgCoverage.value || {}).engines || [])
const pgFailRateText = computed(() => {
  const s = pgSummary.value || {}
  if (!s.total_calls) return '—'
  return Math.round((s.total_failed / s.total_calls) * 1000) / 10 + '%'
})

function headerRefresh() {
  if (section.value === 'plugins') {
    loadPluginAll()
    return
  }
  refreshObs()
}
function setPgRange(r) {
  if (pgRange.value === r) return
  pgRange.value = r
  loadPgSummary()
}
function pgRepoParam() {
  const full = repoFull()
  return full ? 'repo=' + encodeURIComponent(full) : ''
}
function loadPluginAll() {
  loadPgSummary()
  loadPgDetail()
  loadPgCoverage()
  lastUpdate.value = new Date().toLocaleTimeString('zh-CN')
}
function loadPgSummary() {
  const qp = ['range_hours=' + (PG_RANGE_HOURS[pgRange.value] || 24), 'buckets=24']
  const rp = pgRepoParam()
  if (rp) qp.push(rp)
  pgLoading.value = true
  API()
    .get('/obs/plugin-calls/summary?' + qp.join('&'))
    .then(function (d) {
      pgSummary.value = d || {}
      pgLoading.value = false
      pgError.value = ''
      nextTick(function () {
        renderPgTrend()
      })
    })
    .catch(function (e) {
      pgLoading.value = false
      pgError.value = t('load_failed', { msg: e.message || e })
    })
}
function loadPgDetail() {
  const qp = ['limit=' + pgPageSize.value, 'offset=' + pgPage.value * pgPageSize.value]
  if (pgFacetPlugin.value) qp.push('plugin=' + encodeURIComponent(pgFacetPlugin.value))
  if (pgOutcome.value) qp.push('outcome=' + encodeURIComponent(pgOutcome.value))
  if (pgQ.value) qp.push('q=' + encodeURIComponent(pgQ.value))
  const rp = pgRepoParam()
  if (rp) qp.push(rp)
  pgDetailLoading.value = true
  API()
    .get('/obs/plugin-calls?' + qp.join('&'))
    .then(function (d) {
      pgDetail.value = d || {}
      pgDetailLoading.value = false
    })
    .catch(function () {
      pgDetailLoading.value = false
    })
}
function loadPgCoverage() {
  const qp = []
  if (pgIncludeDisabled.value) qp.push('include_disabled=true')
  const rp = pgRepoParam()
  if (rp) qp.push(rp)
  API()
    .get('/obs/plugin-coverage' + (qp.length ? '?' + qp.join('&') : ''))
    .then(function (d) {
      pgCoverage.value = d || {}
    })
    .catch(function () {})
}
function pgApplyFilters() {
  pgPage.value = 0
  loadPgDetail()
}
const pgFilterActive = computed(
  () => !!pgFacetPlugin.value || !!pgOutcome.value || !!pgQ.value.trim()
)
function clearPgFilters() {
  pgFacetPlugin.value = ''
  pgOutcome.value = ''
  pgQ.value = ''
  pgApplyFilters()
}
function pgGoPage(delta) {
  const np = pgPage.value + delta
  if (np < 0 || np >= pgTotalPages.value) return
  pgPage.value = np
  loadPgDetail()
}
const pgPageButtons = computed(() => {
  const pages = pgTotalPages.value
  if (pages <= 1) return [1]
  const cur = pgPage.value + 1
  let start = Math.max(1, cur - 3)
  let end = Math.min(pages, start + 6)
  if (end - start < 6) start = Math.max(1, end - 6)
  const out = []
  if (start > 1) {
    out.push(1)
    if (start > 2) out.push('...')
  }
  for (let i = start; i <= end; i++) out.push(i)
  if (end < pages) {
    if (end < pages - 1) out.push('...')
    out.push(pages)
  }
  return out
})
const pgGotoDraft = ref('')
function pgGoto(n) {
  if (n < 1 || n > pgTotalPages.value || n === pgPage.value + 1) return
  pgPage.value = n - 1
  loadPgDetail()
}
function pgSetPageSize(e) {
  pgPageSize.value = Number(e.target.value) || 10
  pgPage.value = 0
  loadPgDetail()
}
function pgApplyGoto() {
  const n = parseInt(pgGotoDraft.value, 10)
  if (!Number.isFinite(n)) return
  pgPage.value = Math.min(Math.max(1, n), pgTotalPages.value) - 1
  pgGotoDraft.value = ''
  loadPgDetail()
}
function pgToggleRow(id) {
  if (pgOpenRows.has(id)) pgOpenRows.delete(id)
  else pgOpenRows.add(id)
}
function pgRateText(p) {
  const n = Number(p && p.failure_rate)
  if (!isFinite(n)) return '—'
  return Math.round(n * 1000) / 10 + '%'
}
function pgOutcomeColor(oc) {
  return oc === 'success' ? 'var(--g)' : 'var(--r)'
}
function pgFmtTime(s) {
  return String(s || '').replace('T', ' ').substring(0, 19) || '—'
}
function pgCell(row, rid) {
  const c = (row.cells || {})[String(rid)]
  return c ? String(c.presence) : ''
}
function pgCellTitle(row, rid) {
  const c = (row.cells || {})[String(rid)]
  if (!c) return ''
  if (c.presence === 'present') {
    return t('pg.cov_present') + (c.version ? ' · v' + c.version : '')
  }
  return t('pg.cov_missing')
}
function pgEngineTitle(e) {
  if (!e) return ''
  const st = e.status === 'online' ? '🟢' : '⚫ ' + t('pg.cov_offline')
  return st + ' · ' + (e.engine_name || '#' + e.runtime_id)
}
function pgFmtAxis(iso) {
  const d = new Date(iso)
  if (isNaN(d.getTime())) return ''
  const hm = String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0')
  return pgRange.value === '24h' || pgRange.value === '72h' ? hm : d.getMonth() + 1 + '/' + d.getDate() + ' ' + hm
}
function renderPgTrend() {
  const echarts = G.echarts
  const el = chartRefsEl('chartPgTrend')
  if (!el) return
  if (!echarts) {
    el.innerHTML = '<div class="ts t3" style="padding: 20px 0">' + t('ov.charts_unavailable') + '</div>'
    return
  }
  const plugins = pgStatsRows.value
  const first = plugins.length ? plugins[0].series || [] : []
  const buckets = first.map(function (b) {
    return b.bucket
  })
  const calls = []
  const failed = []
  for (let i = 0; i < first.length; i++) {
    let c = 0
    let f = 0
    plugins.forEach(function (p) {
      const s = p.series || []
      if (s[i]) {
        c += Number(s[i].calls || 0)
        f += Number(s[i].failed || 0)
      }
    })
    calls.push(c)
    failed.push(f)
  }
  let ch
  try {
    const prevInst = echarts.getInstanceByDom && echarts.getInstanceByDom(el)
    if (prevInst) prevInst.dispose()
    ch = echarts.init(el, null, ECHARTS_INIT_OPTS)
    const option = {
      animation: false,
      tooltip: {
        trigger: 'axis',
        renderMode: 'richText',
        confine: true,
        transitionDuration: 0,
        animation: false,
      },
      legend: {
        top: 0,
        right: 0,
        itemWidth: 10,
        itemHeight: 8,
        textStyle: { fontSize: 11 },
        data: [t('pg.chart_calls'), t('pg.chart_failed')],
      },
      grid: { left: 42, right: 20, top: 28, bottom: 24 },
      xAxis: {
        type: 'category',
        data: buckets.map(pgFmtAxis),
        axisLabel: { fontSize: 10 },
        axisLine: { lineStyle: { color: '#888' } },
      },
      yAxis: [{ type: 'value', minInterval: 1, axisLabel: { fontSize: 10 } }],
      series: [
        {
          name: t('pg.chart_calls'),
          type: 'bar',
          stack: 'pg',
          barMaxWidth: 18,
          itemStyle: { color: CHART_INFO() },
          data: calls,
        },
        {
          name: t('pg.chart_failed'),
          type: 'bar',
          stack: 'pg',
          barMaxWidth: 18,
          itemStyle: { color: CHART_DANGER() },
          data: failed,
        },
      ],
    }
    ch.setOption(option)
    chartRefs['pgTrend' + Math.random()] = ch
  } catch (e) {
    el.innerHTML = '<div class="ts t3" style="padding: 20px 0">' + t('ov.chart_failed') + '</div>'
  }
}

// ═══ Token 卡（tasks Tab） ═══
const tokCardHtml = computed(() => {
  const items = Object.keys(tokEngines.value).map(function (id) {
    return { id: id, total: tokEngines.value[id] }
  })
  if (!items.length) return ''
  const rows = items
    .map(function (it) {
      return (
        '<tr><td>engine #' +
        esc(it.id) +
        '</td><td class="ts t2">' +
        tokNum(it.total) +
        '</td></tr>'
      )
    })
    .join('')
  return (
    '<div class="cd obv-tokcard"><div class="obv-tokhead"><span style="font-weight:600">' +
    t('tok_title') +
    '</span><span class="ts t3">' +
    t('tok_hint', { n: tokNum(items.reduce((s, i) => s + Number(i.total || 0), 0)) }) +
    '</span></div><div class="tw"><table><tbody>' +
    rows +
    '</tbody></table></div></div>'
  )
})

// ═══ 弹窗：任务日志 ═══
function openTaskLogModal(taskId, info) {
  closeTaskLog()
  taskLog.open = true
  taskLog.taskId = taskId
  taskLog.info = typeof info === 'string' ? safeParseInfo(info) : info || null
  taskLog.msgs = []
  taskLog.loading = true
  taskLog.live = false
  taskLog.timelineHtml = ''
  let lastSeq = 0
  API()
    .get('/task-logs/' + taskId + '/messages?since=0')
    .then(function (msgs) {
      taskLog.msgs = msgs || []
      lastSeq = taskLog.msgs.length ? taskLog.msgs[taskLog.msgs.length - 1].seq : 0
      taskLog.loading = false
      API()
        .get('/task-logs/' + taskId + '/info')
        .then(function (infoData) {
          taskLog.timelineHtml = taskTimelineHtml(infoData)
          if (infoData && ['running', 'queued', 'dispatched'].includes(infoData.status)) {
            taskLog.live = true
            startTaskLogPoll(taskId, lastSeq)
          }
        })
        .catch(() => {})
    })
    .catch(function (e) {
      taskLog.loading = false
      taskLog.msgs = [{ type: 'error', content: t('load_failed', { msg: e.message }) }]
    })
}
function openTaskLog(taskId, info) {
  openTaskLogModal(taskId, info)
}
function safeParseInfo(enc) {
  try {
    return JSON.parse(decodeURIComponent(enc))
  } catch (e) {
    return null
  }
}
function startTaskLogPoll(taskId, lastSeq) {
  stopTaskLogPoll()
  taskLogTimer = setInterval(function () {
    if (!taskLog.open) {
      stopTaskLogPoll()
      return
    }
    API()
      .get('/task-logs/' + taskId + '/messages?since=' + lastSeq)
      .then(function (newMsgs) {
        if (newMsgs && newMsgs.length) {
          taskLog.msgs = taskLog.msgs.concat(newMsgs)
          lastSeq = newMsgs[newMsgs.length - 1].seq
        }
      })
      .catch(() => {})
    API()
      .get('/task-logs/' + taskId + '/info')
      .then(function (infoData) {
        if (
          infoData &&
          infoData.status &&
          !['running', 'queued', 'dispatched'].includes(infoData.status)
        ) {
          stopTaskLogPoll()
          taskLog.live = false
          taskLog.timelineHtml = taskTimelineHtml(infoData)
        }
      })
      .catch(() => {})
  }, 3000)
}
function stopTaskLogPoll() {
  if (taskLogTimer) {
    clearInterval(taskLogTimer)
    taskLogTimer = null
  }
}
function closeTaskLog() {
  stopTaskLogPoll()
  taskLog.open = false
}
function taskTimelineHtml(info) {
  if (!info) return ''
  const stages = []
  if (info.created_at)
    stages.push({ label: t('stage_queued'), time: info.created_at, color: 'var(--y)' })
  if (info.started_at)
    stages.push({ label: t('stage_start'), time: info.started_at, color: 'var(--a)' })
  if (info.completed_at)
    stages.push({
      label: t('stage_complete'),
      time: info.completed_at,
      color: info.status === 'failed' ? 'var(--r)' : 'var(--g)',
    })
  if (!stages.length) return ''
  const statusColor = {
    queued: 'var(--y)',
    dispatched: 'var(--a)',
    running: 'var(--a)',
    completed: 'var(--g)',
    failed: 'var(--r)',
    cancelled: 'var(--t3)',
  }
  let html = '<div class="obv-tlstages">'
  stages.forEach(function (s, i) {
    html +=
      '<div class="obv-tlstage"><span class="obv-tldot" style="background:' +
      s.color +
      '"></span><span class="ts t2">' +
      s.label +
      '</span><span class="ts t3">' +
      String(s.time).substring(11, 19) +
      '</span></div>'
    if (i < stages.length - 1) html += '<span class="obv-tlarrow">→</span>'
  })
  if (info.status)
    html +=
      '<span class="obv-tlstatus" style="background:' +
      (statusColor[info.status] || 'var(--t3)') +
      '">' +
      info.status.toUpperCase() +
      '</span>'
  html += '</div>'
  return html
}
function msgTypeIcon(ty) {
  return MSG_ICON[ty] || '•'
}
function msgTypeColor(ty) {
  return MSG_COLOR[ty] || '#c2cad6'
}

// ═══ 弹窗：追踪时间线 ═══
function openTimeline(traceOrTaskId) {
  traceModal.open = true
  traceModal.loading = true
  traceModal.error = ''
  traceModal.tasks = []
  traceModal.meta = ''
  API()
    .get('/obs/trace/' + encodeURIComponent(traceOrTaskId))
    .then(function (d) {
      d = d || {}
      traceModal.loading = false
      traceModal.tasks = d.tasks || []
      const rk = d.repo_key ? String(d.repo_key).split(':').slice(1).join(':') : ''
      traceModal.meta = [rk, d.issue_id, d.kind === 'pipeline' ? t('timeline_pipeline') : '']
        .filter(Boolean)
        .join(' · ')
    })
    .catch(function (e) {
      traceModal.loading = false
      traceModal.error = t('load_failed', { msg: (e && e.message) || e })
    })
}
const traceMeta = computed(() => traceModal.meta)
function traceColor(tk) {
  const bad = tk.status === 'failed' || tk.status === 'cancelled'
  return bad ? CHART_DANGER() : tk.status === 'completed' ? cssToken('--chart-success', '#22a06b') : CHART_WARN()
}
function isTraceBad(tk) {
  return tk.status === 'failed' || tk.status === 'cancelled'
}
function stepColor(ty) {
  return ty === 'error' ? '#dc2828' : ty === 'tool_use' ? '#5b9eff' : '#8d97a8'
}

// ═══ 弹窗：异常任务 ═══
function openAnomaly() {
  anomalyModal.open = true
  loadAnomaly()
}
function loadAnomaly() {
  anomalyModal.loading = true
  const repo = currentRepo()
  const repoParam = repo && repo.fullName ? '?repo=' + encodeURIComponent(repo.fullName) : ''
  API()
    .get('/dashboard/ops/overview' + repoParam)
    .then(function (ops) {
      anomalyModal.loading = false
      const tasks = (ops || {}).tasks || {}
      anomalyModal.stuck = tasks.stuck_tasks || []
      anomalyModal.failed = tasks.failed_tasks || []
    })
    .catch(function () {
      anomalyModal.loading = false
      anomalyModal.stuck = []
      anomalyModal.failed = []
    })
}
const anomalyTotalPages = computed(() =>
  Math.max(1, Math.ceil(anomalyModal.failed.length / anomalyPageSize.value))
)
const anomalyPageItems = computed(() =>
  anomalyModal.failed.slice(
    anomalyPage.value * anomalyPageSize.value,
    (anomalyPage.value + 1) * anomalyPageSize.value
  )
)
function anomalyIdStr(s) {
  return s.issue_id && s.event_seq
    ? s.issue_id + ' #' + s.event_seq
    : String(s.id || '').substring(0, 12)
}

// ═══ 弹窗：Session 列表 ═══
function openSessionModal(rti) {
  sessionModal.open = true
  sessionModal.loading = true
  sessionModal.name = rti.name || '#' + rti.id
  sessionModal.rtId = rti.id
  sessionModal.sessions = []
  const repo = currentRepo()
  const repoParam = repo && repo.fullName ? '?repo=' + encodeURIComponent(repo.fullName) : ''
  API()
    .get('/runtime/runtimes/' + rti.id + '/sessions' + repoParam)
    .then(function (d) {
      sessionModal.loading = false
      sessionModal.sessions = d.sessions || []
    })
    .catch(function () {
      sessionModal.loading = false
    })
}
const sessionRunning = computed(() => sessionModal.sessions.filter((s) => s.current_task))
const sessionCompletedTasks = computed(() => {
  const seen = new Set()
  const all = []
  sessionModal.sessions.forEach(function (s) {
    ;(s.tasks || []).forEach(function (tk) {
      if (!seen.has(tk.id)) {
        seen.add(tk.id)
        all.push(tk)
      }
    })
  })
  return all.sort((a, b) => (b.event_seq || 0) - (a.event_seq || 0))
})
const sessionCompletedCount = computed(() =>
  sessionModal.sessions.reduce((sum, s) => sum + (s.tasks ? s.tasks.length : 0), 0)
)
function sessionTaskIdStr(tk) {
  return tk.issue_id && tk.event_seq
    ? tk.issue_id + ' #' + tk.event_seq
    : tk.event_seq
      ? '#' + tk.event_seq
      : String(tk.id || '').substring(0, 12)
}
function sessionStatusIcon(st) {
  return SESSION_ICON[st] || '🔄'
}
function sessionStatusColor(st) {
  return SESSION_COLOR[st] || 'var(--a)'
}

// ═══ 弹窗：告警面板 ═══
function openAlertPanel() {
  alertPanel.open = true
  refreshAlerts()
}
const alertEvents = computed(() => ((ovData.value || {}).alerts || {}).events || [])
const alertRules = computed(() => ((ovData.value || {}).alerts || {}).rules || [])
const alertSilences = computed(() => {
  const now = Date.now()
  return alertEvents.value.filter(
    (e) => e.silenced_until && new Date(e.silenced_until).getTime() > now
  )
})
function refreshAlerts() {
  const full = repoFull()
  API()
    .get('/obs/alerts' + (full ? '?repo=' + encodeURIComponent(full) : ''))
    .then(function (a) {
      alertsCache = a || null
      if (ovData.value) ovData.value = Object.assign({}, ovData.value, { alerts: a })
    })
    .catch(() => null)
}
function isSilenced(e) {
  return e.silenced_until && new Date(e.silenced_until).getTime() > Date.now()
}
function metricVal(ev) {
  const m = String((ev && ev.metric) || '')
  const v = ev && ev.value
  if (v === null || v === undefined) return '—'
  if (m.indexOf('gap_') === 0) {
    const s = Number(v)
    if (!isFinite(s)) return '—'
    if (s < 3600) return Math.round(s / 60) + t('dur_min')
    if (s < 86400) return Math.round(s / 360) / 10 + t('dur_hour')
    return Math.round(s / 8640) / 10 + t('dur_day')
  }
  if (m.indexOf('_mutation') >= 0) {
    const n2 = Math.round(Number(v) * 1000) / 10
    return (n2 > 0 ? '+' : '') + n2 + 'pp'
  }
  if (m.indexOf('rate') >= 0 || m.indexOf('usage') >= 0)
    return Math.round(Number(v) * 1000) / 10 + '%'
  return Number(v).toLocaleString()
}
function severityText(r) {
  const sev = String((r && r.severity) || 'warning')
  const label = tOr('observability.sev.' + sev, sev)
  const tags = []
  if (r && r.aggregate_mode && r.aggregate_mode !== 'none') tags.push(t('tag_aggregate'))
  if (r && r.escalate_json) tags.push(t('tag_escalate'))
  if (r && r.escalated_at) tags.push(t('tag_escalated'))
  if (r && Number(r.notify_deferred) === 1) tags.push(t('tag_deferred'))
  return label + (tags.length ? ' ' + tags.map((x) => '·' + x).join(' ') : '')
}
function chanLabel(chans) {
  const s = String(chans || '').trim()
  if (!s) return t('notify_none')
  return s
    .split(',')
    .map((c) =>
      c.trim() === 'feishu'
        ? t('notify_feishu')
        : c.trim() === 'webhook'
          ? t('notify_webhook')
          : c.trim()
    )
    .join(' + ')
}
function silence(e) {
  app().showPrompt({
    title: t('silence_prompt'),
    value: '60',
    onConfirm: function (m) {
      if (m === null) return
      const minutes = parseInt(m, 10)
      if (!minutes || minutes < 1) return
      API()
        .post('/obs/alerts/' + e.id + '/silence?minutes=' + minutes, {})
        .then(() => refreshAlerts())
        .catch(() => null)
    },
  })
}
function toggleRule(r) {
  const enabled = !Number(r.enabled)
  API()
    .post('/obs/alerts/rules/' + r.id + '/toggle?enabled=' + enabled, {})
    .then(() => refreshAlerts())
    .catch(() => null)
}
function setThreshold(r) {
  app().showPrompt({
    title: t('threshold_prompt'),
    value: String(r.threshold),
    onConfirm: function (v) {
      if (v === null) return
      const f = parseFloat(v)
      if (isNaN(f)) return
      API()
        .post(
          '/obs/alerts/rules/' + r.id + '/threshold?threshold=' + encodeURIComponent(String(f)),
          {}
        )
        .then(() => refreshAlerts())
        .catch(() => null)
    },
  })
}
function setNotify(r) {
  const now = String(r.notify_channels || '').trim()
  const curIdx = now === 'feishu' ? '1' : now.indexOf('webhook') >= 0 ? '2' : '0'
  app().showPrompt({
    title: t('notify_prompt'),
    value: curIdx,
    onConfirm: function (v) {
      if (v === null) return
      const map = { 0: '', 1: 'feishu', 2: 'feishu,webhook' }
      if (map[v] === undefined) return
      API()
        .post('/obs/alerts/rules/' + r.id + '/notify?channels=' + encodeURIComponent(map[v]), {})
        .then(() => refreshAlerts())
        .catch(() => null)
    },
  })
}
function testNotify() {
  alertNotifyResult.value = t('test_notify_sending')
  API()
    .post('/obs/alerts/test-notify', {})
    .then(function (r) {
      const ok = r && r.ok
      alertNotifyResult.value = ok
        ? t('test_notify_ok', { id: (r && r.message_id) || '' })
        : (r && r.message) || t('test_notify_fail')
    })
    .catch(function (e) {
      alertNotifyResult.value = t('test_notify_fail') + ': ' + ((e && e.message) || e)
    })
}

// ═══ 总览 KPI 格式化 ═══
const ovKpiSuccess = computed(() => {
  if (ovSectionDegraded('tasks')) return '—'
  const k = ovKpis.value
  return k.success_rate === null || k.success_rate === undefined ? '—' : k.success_rate + '%'
})
const ovKpiP95 = computed(() => {
  if (ovSectionDegraded('tasks')) return '—'
  const k = ovKpis.value
  if (k.p95_duration_s === null || k.p95_duration_s === undefined) return '—'
  return k.p95_duration_s >= 60
    ? Math.floor(k.p95_duration_s / 60) + 'm' + Math.round(k.p95_duration_s % 60) + 's'
    : Math.round(k.p95_duration_s) + 's'
})
const ovKpiEngines = computed(() => {
  if (ovSectionDegraded('engines')) return '—'
  const k = ovKpis.value
  if (k.engines_total === null || k.engines_total === undefined) return '—'
  return k.engines_online + ' / ' + k.engines_total
})

// ═══ 生命周期 ═══
onMounted(function () {
  G.window._currentView = 'observability'
  fbLoggedIn.value = isFbLoggedIn()
  if (fbLoggedIn.value) trackFbExposeOnce()
  // Issue #2132 A3：可见性启停（后台停表、回前台立即刷一次）
  G.document.addEventListener('visibilitychange', _obsVisibilityHandler)
  // [B3 深链] #observability/sandboxes?provider_id=<id> —— SandboxView「查看沙箱实例」入口
  // Provider id 已从数字迁移到 UUID，不能再 parseInt，否则筛选被清成 0。
  let deepSbxProvider = ''
  let deepSbx = false
  if (props.initialSection && String(props.initialSection).split('?')[0] === 'sandboxes') {
    deepSbx = true
    const q = String(props.initialSection).split('?')[1] || ''
    const m = q.match(/(?:^|&)provider_id=([^&]*)/) || q.match(/(?:^|&)provider=([^&]*)/)
    deepSbxProvider = m ? decodeURIComponent(m[1]) : ''
  }
  const sec = deepSbx
    ? 'devices'
    : props.initialSection && ['overview', 'devices', 'inspect', 'plugins'].includes(props.initialSection)
      ? props.initialSection
      : 'overview'
  section.value = sec
  tab.value = subTabs.value[0] || ''
  if (deepSbx) {
    // 沙箱深链：进 devices + sandboxes 子 Tab，预置平台筛选（等价 legacy _sbxDeepTarget）
    tab.value = 'sandboxes'
    if (deepSbxProvider) {
      sbx.providerFilter = deepSbxProvider
      sbx.page = 1
    }
    refreshObs()
    if (autoOn.value) startAuto()
    loadResHistory()
    sbxLoad()
    return
  }
  if (sec === 'overview') {
    loadOverview()
  } else if (sec === 'plugins') {
    loadPluginAll()
  } else {
    refreshObs()
    if (autoOn.value) startAuto()
    if (sec === 'devices') loadResHistory()
    if (tab.value === 'errorlogs') loadLogs()
    else if (tab.value === 'events') eventReload()
    else if (tab.value === 'tasks') loadTimeline()
  }
})
// ═══ 能效看板（Issue #1229：flow efficiency 10 段 + 下钻）═══
// 数据源 /dashboard/efficiency/{board,daily,issues}；口径见
// docs/weekly-10/efficiency-board-redesign-2026-11-09.md
const effState = reactive({ weeks: 12, group: 'all', data: null, thresholdDays: 7 })
const effLoading = ref(false)
const effError = ref('')
const effCharts = {}
// 下钻弹窗：kind = 'daily'（某周每日拆解）| 'issues'（某桶 issue 列表）
const effModal = reactive({ open: false, kind: '', title: '', sub: '' })
const effDays = ref([])
const effDaysLoading = ref(false)
const effDaysError = ref('')
const effIss = reactive({
  kind: '',
  bucket: '',
  page: 0,
  pageSize: 20,
  total: 0,
  items: [],
  loading: false,
  error: '',
  reqId: 0,
})
const effIssCache = new Map()

const effData = computed(() => effState.data || {})
const effSm = computed(() => effData.value.summary || {})
const effNf = computed(() => effData.value.net_flow || {})
const effRg = computed(() => effData.value.range || {})
const effAg = computed(() => effData.value.aging || {})
const effCt = computed(() => effData.value.cycle_time || {})
const effWip = computed(() => effData.value.wip_by_assignee || {})
const effTd = computed(() => effData.value.task_delivery || {})
const effDq = computed(() => effData.value.data_quality || {})
const effRepoLabel = computed(() => {
  const r = currentRepo()
  return (r && r.fullName) || effData.value.repo || ''
})
const effNet = computed(() => Number(effNf.value.week_net || 0))
const effTrendTxt = computed(() => {
  const tr = effNf.value.backlog_trend
  if (tr === 'up') return t('eff2.trend_up')
  if (tr === 'down') return t('eff2.trend_down')
  return t('eff2.trend_flat')
})
const effCycleUnit = computed(() => {
  const u = effCt.value.unit
  if (u === 'days') return t('eff2.unit_d')
  if (u === 'hours') return t('eff2.unit_h')
  return t('eff2.unit_m')
})
// ④ 完成火花柱：最近 6 周（点柱→该周每日拆解）
const effLast6 = computed(() => {
  const tp = effData.value.throughput || {}
  const weeks = tp.weeks || []
  const done = tp.completed || []
  const full = tp.week_labels_full || []
  return weeks
    .map((w, i) => ({
      l: String(w).replace(/^W0*/, 'W'),
      v: Number(done[i] || 0),
      week: full[i] || w,
    }))
    .slice(-6)
})
const effSparkMax = computed(() => Math.max(1, ...effLast6.value.map((b) => b.v)))
// ⑨ 分组切换：客户端切 by_status，不重新请求
const effGData = computed(() => {
  const td = effTd.value
  return effState.group === 'all' ? td : (td.by_status || {})[effState.group] || {}
})
const effTriple = computed(() =>
  fmtTriple(effGData.value.p50_min, effGData.value.p90_min, effGData.value.p99_min)
)
// ⑧ 在办分布：整条 = 该人合计，蓝=未关闭、绿=已完成
const effWipItems = computed(() => {
  const items = (effWip.value.items || []).map((i) => ({
    label: i.name,
    open: Number(i.open || i.count || 0),
    completed: Number(i.completed || 0),
    kind: i.kind,
  }))
  const tmax = Math.max(1, ...items.map((i) => i.open + i.completed))
  return items.map((i) => {
    const total = i.open + i.completed
    return Object.assign(i, {
      total,
      tw: total > 0 ? Math.max(3, Math.round((total / tmax) * 100)) : 0,
      openPct: total > 0 ? (i.open / total) * 100 : 0,
    })
  })
})
function effBarRows(list) {
  const max = Math.max(1, ...list.map((b) => Number(b.count || 0)))
  return list.map((b) => {
    const n = Number(b.count || 0)
    return { label: b.label, count: n, pct: n > 0 ? Math.max(2, Math.round((n / max) * 100)) : 0 }
  })
}
const effAgingBars = computed(() => effBarRows(effAg.value.buckets || []))
const effCycleBars = computed(() => effBarRows(effCt.value.buckets || []))
const effDeliveryBars = computed(() => effBarRows(effGData.value.buckets || []))
// 三个分位同单位（按 P90 量级定单位），避免「P50 11 秒 / P90 2.3 分钟」混排
function fmtTriple(p50, p90, p99) {
  const vals = [p50, p90, p99].map(Number).filter((v) => isFinite(v))
  if (!vals.length) return ['—', '—', '—']
  const ref = Number(p90)
  let unit = 'unit_m'
  let scale = 1
  if (isFinite(ref) && ref < 1) {
    unit = 'unit_s'
    scale = 60
  } else if (isFinite(ref) && ref >= 60) {
    unit = 'unit_h'
    scale = 1 / 60
  }
  return [p50, p90, p99].map((v) => {
    if (v === null || v === undefined || v === '') return '—'
    const n = Number(v) * scale
    if (!isFinite(n)) return '—'
    return (n < 10 ? n.toFixed(1) : String(Math.round(n))) + ' ' + t('eff2.' + unit)
  })
}
function fmtDays(d) {
  if (d === null || d === undefined || d === '') return '—'
  const v = Number(d)
  if (!isFinite(v)) return '—'
  if (v < 1) return Math.round(v * 24) + ' ' + t('eff2.unit_h')
  return (v < 10 ? v.toFixed(1) : String(Math.round(v))) + ' ' + t('eff2.unit_d')
}
function effRepoParam() {
  const r = currentRepo()
  return r && r.fullName ? 'repo=' + encodeURIComponent(r.fullName) : ''
}
function loadEff(isAuto) {
  if (!effRepoParam()) {
    effState.data = null
    effLoading.value = false
    return
  }
  if (!isAuto) {
    effLoading.value = true
    effError.value = ''
  }
  API()
    .get(
      '/dashboard/efficiency/board?' +
        effRepoParam() +
        '&weeks=' +
        encodeURIComponent(effState.weeks) +
        '&group_by=' +
        encodeURIComponent(effState.group)
    )
    .then((d) => {
      effState.data = d || {}
      effState.thresholdDays = (d && d.aging && d.aging.threshold_days) || 7
      effLoading.value = false
      lastUpdate.value = new Date().toLocaleTimeString('zh-CN')
      if (tab.value !== 'efficiency') return
      nextTick(renderEffChart)
    })
    .catch((e) => {
      effLoading.value = false
      if (!isAuto) effError.value = t('eff2.load_failed', { msg: e.message || e })
    })
}
function effThroughputOption(tp) {
  const weeks = (tp.weeks || []).map((w) => String(w).replace(/^W0*/, 'W'))
  return {
    grid: { left: 34, right: 34, top: 26, bottom: 22 },
    tooltip: { trigger: 'axis' },
    legend: { top: 0, right: 0, itemWidth: 8, itemHeight: 8, textStyle: { fontSize: 10 } },
    xAxis: {
      type: 'category',
      data: weeks,
      axisLabel: { fontSize: 10 },
      axisTick: { show: false },
    },
    yAxis: [
      {
        type: 'value',
        name: t('eff2.leg_items'),
        nameTextStyle: { fontSize: 9 },
        axisLabel: { fontSize: 10 },
        splitLine: { lineStyle: { color: cssVar('--hairline', '#eef0f4') } },
      },
      {
        type: 'value',
        name: t('eff2.leg_backlog'),
        nameTextStyle: { fontSize: 9 },
        axisLabel: { fontSize: 10 },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: t('eff2.leg_created'),
        type: 'bar',
        data: tp.created || [],
        itemStyle: { color: CHART_INFO() },
        barMaxWidth: 14,
      },
      {
        name: t('eff2.leg_completed'),
        type: 'bar',
        data: tp.completed || [],
        itemStyle: { color: '#22a06b' },
        barMaxWidth: 14,
      },
      {
        name: t('eff2.leg_backlog'),
        type: 'line',
        yAxisIndex: 1,
        data: tp.backlog || [],
        symbolSize: 5,
        itemStyle: { color: '#e0a02a' },
        lineStyle: { color: '#e0a02a', width: 2 },
      },
    ],
  }
}
function effInitChart(name, option) {
  const el = chartEls[name]
  const echarts = G.echarts
  if (!el) return null
  if (!echarts) {
    el.innerHTML =
      '<div class="ts t3" style="padding: 20px 0">' + t('ov.charts_unavailable') + '</div>'
    return null
  }
  try {
    const prev = echarts.getInstanceByDom && echarts.getInstanceByDom(el)
    if (prev) prev.dispose()
    if (effCharts[name]) {
      effCharts[name].dispose()
      effCharts[name] = null
    }
    const ch = echarts.init(el, null, ECHARTS_INIT_OPTS)
    ch.setOption(option)
    effCharts[name] = ch
    return ch
  } catch (e) {
    el.innerHTML = '<div class="ts t3" style="padding: 20px 0">' + t('ov.chart_failed') + '</div>'
    return null
  }
}
function renderEffChart() {
  const ch = effInitChart('effTp', effThroughputOption(effData.value.throughput || {}))
  if (!ch) return
  // ⑥ 点击某周 → 该周每日拆解
  ch.on('click', (params) => {
    const full = ((effData.value.throughput || {}).week_labels_full || [])[params.dataIndex]
    if (full) openEffDaily(full)
  })
}
// ④/⑥ 下钻：某周 → 每日拆解
function openEffDaily(weekLabel) {
  if (!effRepoParam()) return
  effModal.open = true
  effModal.kind = 'daily'
  effModal.title = t('eff2.daily_title', { week: weekLabel })
  effModal.sub = t('eff2.daily_sub')
  effDays.value = []
  effDaysError.value = ''
  effDaysLoading.value = true
  API()
    .get('/dashboard/efficiency/daily?' + effRepoParam() + '&week=' + encodeURIComponent(weekLabel))
    .then((d) => {
      if (effModal.kind !== 'daily' || !effModal.open) return
      effDays.value = (d && d.days) || []
      effDaysLoading.value = false
      nextTick(renderEffDailyChart)
    })
    .catch((e) => {
      effDaysLoading.value = false
      effDaysError.value = t('eff2.load_failed', { msg: e.message || e })
    })
}
function renderEffDailyChart() {
  const days = effDays.value || []
  if (!days.length) return
  effInitChart('effDaily', {
    grid: { left: 34, right: 34, top: 26, bottom: 22 },
    tooltip: { trigger: 'axis' },
    legend: { top: 0, right: 0, itemWidth: 8, itemHeight: 8, textStyle: { fontSize: 10 } },
    xAxis: {
      type: 'category',
      data: days.map((x) => x.label),
      axisLabel: { fontSize: 10 },
      axisTick: { show: false },
    },
    yAxis: [
      {
        type: 'value',
        axisLabel: { fontSize: 10 },
        splitLine: { lineStyle: { color: cssVar('--hairline', '#eef0f4') } },
      },
      { type: 'value', axisLabel: { fontSize: 10 }, splitLine: { show: false } },
    ],
    series: [
      {
        name: t('eff2.leg_created'),
        type: 'bar',
        data: days.map((x) => x.created),
        itemStyle: { color: CHART_INFO() },
        barMaxWidth: 16,
      },
      {
        name: t('eff2.leg_completed'),
        type: 'bar',
        data: days.map((x) => x.completed),
        itemStyle: { color: '#22a06b' },
        barMaxWidth: 16,
      },
      {
        name: t('eff2.leg_backlog'),
        type: 'line',
        yAxisIndex: 1,
        data: days.map((x) => x.backlog),
        itemStyle: { color: '#e0a02a' },
        lineStyle: { color: '#e0a02a', width: 2 },
        symbolSize: 5,
      },
    ],
  })
}
// ⑤⑦⑧ 下钻：某个桶 → 该桶 issue 列表（分页 + 懒加载缓存，翻回已看过的页不重取）
function effIssKey(page, size) {
  return effIss.kind + '|' + effIss.bucket + '|' + page + '|' + size
}
function effIssUrl(page) {
  return (
    '/dashboard/efficiency/issues?' +
    effRepoParam() +
    '&kind=' +
    encodeURIComponent(effIss.kind) +
    '&bucket=' +
    encodeURIComponent(effIss.bucket || '') +
    '&threshold_days=' +
    encodeURIComponent(effState.thresholdDays || 7) +
    '&limit=' +
    encodeURIComponent(effIss.pageSize) +
    '&offset=' +
    encodeURIComponent(page * effIss.pageSize)
  )
}
function openEffIssues(kind, bucket) {
  if (!effRepoParam()) return
  effModal.open = true
  effModal.kind = 'issues'
  effModal.title = t('eff2.issues_title', { bucket: bucket || '—' })
  effModal.sub = t('eff2.issues_sub')
  effIss.kind = kind
  effIss.bucket = bucket || ''
  effIss.page = 0
  effIss.total = 0
  effIss.items = []
  effIss.error = ''
  effIss.reqId = 0
  effIssCache.clear()
  loadEffIssPage()
}
function loadEffIssPage() {
  const key = effIssKey(effIss.page, effIss.pageSize)
  const cached = effIssCache.get(key)
  if (cached) {
    effIss.items = cached
    effIss.loading = false
    effIss.error = ''
    return
  }
  const reqId = ++effIss.reqId
  effIss.loading = true
  effIss.error = ''
  API()
    .get(effIssUrl(effIss.page))
    .then((d) => {
      if (reqId !== effIss.reqId) return // 快速翻页：丢弃过期响应
      effIss.total = (d && d.total) || 0
      effIss.items = (d && d.items) || []
      effIssCache.set(key, effIss.items)
      effIss.loading = false
    })
    .catch((e) => {
      if (reqId !== effIss.reqId) return
      effIss.loading = false
      effIss.error = t('eff2.load_failed', { msg: e.message || e })
    })
}
const effIssPages = computed(() => Math.max(1, Math.ceil(effIss.total / effIss.pageSize)))
function effIssGo(dir) {
  const next =
    dir === 'prev' ? Math.max(0, effIss.page - 1) : Math.min(effIssPages.value - 1, effIss.page + 1)
  if (next === effIss.page) return
  effIss.page = next
  loadEffIssPage()
}
function effIssSetSize(ev) {
  effIss.pageSize = Number(ev.target.value) || 20
  effIss.page = 0
  effIssCache.clear()
  loadEffIssPage()
}
function closeEffModal() {
  effModal.open = false
  effDays.value = []
  effIss.items = []
  effIss.reqId = 0
  if (effCharts.effDaily) {
    effCharts.effDaily.dispose()
    effCharts.effDaily = null
  }
}
function effEscKey(e) {
  if (e.key === 'Escape') closeEffModal()
}
watch(
  () => effModal.open,
  (open) => {
    if (open) G.document.addEventListener('keydown', effEscKey)
    else G.document.removeEventListener('keydown', effEscKey)
  }
)
function effMetricText(x) {
  if (x.metric === null || x.metric === undefined || x.metric === '') return '—'
  return x.metric + ' ' + (x.metric_unit === 'days' ? t('eff2.unit_d') : t('eff2.unit_h'))
}

onBeforeUnmount(function () {
  stopAuto()
  G.document.removeEventListener('visibilitychange', _obsVisibilityHandler)
  stopTaskLogPoll()
  G.document.removeEventListener('keydown', effEscKey)
  Object.keys(effCharts).forEach(function (k) {
    if (effCharts[k]) {
      effCharts[k].dispose()
      effCharts[k] = null
    }
  })
})
</script>
<style scoped>
.obv {
  min-height: 100%;
}
.obv .loading,
.obv .error {
  padding: 40px;
  text-align: center;
}
.obv-shell {
  padding: 0;
  overflow: hidden;
}
.obv-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 14px 20px;
  border-bottom: 1px solid var(--b);
}
.obv-title {
  font-size: 14px;
  font-weight: 600;
  display: flex;
  align-items: center;
  gap: 7px;
  margin: 0;
}
.obv-headtools {
  display: flex;
  align-items: center;
  gap: 10px;
}
.obv-headleft {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}
.obv-fb-entry {
  white-space: nowrap;
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.obv-fb-ico {
  font-size: 14px;
  line-height: 1;
}
.obv-fb-full {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  line-height: 1.25;
}
.obv-fb-main {
  display: block;
  text-align: left;
}
.obv-fb-sub {
  display: block;
  text-align: left;
  font-weight: 400;
  opacity: 0.65;
  font-size: 10px;
}
.obv-fb-overlay {
  position: fixed;
  inset: 0;
  z-index: 1001;
  background: rgba(0, 0, 0, 0.25);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 16px;
}
.obv-fb-panel {
  width: 440px;
  max-width: 92vw;
  max-height: 90vh;
  overflow-y: auto;
  background: var(--c, #fff);
  border-radius: 16px;
  padding: 20px 24px;
  box-shadow: 0 12px 50px rgba(0, 0, 0, 0.18);
}
.obv-fb-title {
  font-size: 16px;
  font-weight: 600;
  color: var(--t1, #1d1d1f);
  margin-bottom: 12px;
}
.obv-fb-kinds {
  display: flex;
  gap: 8px;
  margin-bottom: 12px;
}
.obv-fb-kind-btn {
  flex: 1;
  padding: 8px 4px;
  border-radius: 10px;
  border: 1.5px solid var(--b, rgba(0, 0, 0, 0.1));
  background: var(--c, #fff);
  color: var(--t2, #3a3a3c);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  font-family: inherit;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 3px;
  transition: all 0.15s;
}
.obv-fb-kind-btn.active {
  border-color: var(--a-text, var(--a, #0071e3));
  background: rgba(0, 113, 227, 0.06);
  color: var(--a-text, var(--a, #0071e3));
}
.obv-fb-kind-ico {
  font-size: 16px;
}
.obv-fb-text {
  width: 100%;
  box-sizing: border-box;
  padding: 10px 14px;
  border-radius: 10px;
  border: 1.5px solid var(--b, rgba(0, 0, 0, 0.12));
  background: var(--c, #fff);
  font-size: 13px;
  color: var(--t1, #1d1d1f);
  font-family: inherit;
  outline: none;
  resize: vertical;
  line-height: 1.5;
}
.obv-fb-meta {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin: 6px 0 12px;
  gap: 8px;
}

.obv-fb-actions {
  display: flex;
  gap: 10px;
  justify-content: flex-end;
}
.obv-fb-submit {
  padding: 8px 22px;
  border-radius: 10px;
  border: none;
  background: var(--a, #0071e3);
  font-size: 13px;
  font-weight: 600;
  color: #fff;
  cursor: pointer;
  font-family: inherit;
}
.obv-fb-submit:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
@media (max-width: 768px) {
  .obv-fb-entry .obv-fb-full {
    display: none;
  }
  .obv-fb-entry {
    padding: 4px 8px;
  }
}
.obv-autolbl {
  display: flex;
  align-items: center;
  gap: 4px;
  cursor: pointer;
}
.obv-rangbar {
  border: none;
  padding: 0;
}
/* 大 Tab */
.obv-bigtabs {
  display: flex;
  gap: 10px;
  padding: 14px 20px;
  border-bottom: 1px solid var(--b);
}
.obv-bigtabs a {
  flex: 1;
  cursor: pointer;
  text-align: center;
  padding: 12px 10px;
  border-radius: 14px;
  border: 1px solid var(--b);
  background: transparent;
  color: inherit;
  transition: opacity 0.15s;
}
.obv-bigtabs a:hover {
  opacity: 0.88;
}
.obv-bigtabs a.on {
  border-color: var(--a);
  background: var(--a);
  color: var(--on-accent);
}
.obv-tab-ic {
  font-size: 20px;
  line-height: 1.1;
}
.obv-tab-t {
  font-size: 15px;
  font-weight: 600;
  margin-top: 5px;
}
.obv-tab-h {
  font-size: 11px;
  opacity: 0.75;
  margin-top: 3px;
}
/* 子 Tab */
.obv-subtabs {
  padding: 0 20px;
  border-bottom: 1px solid var(--b);
}
.obv-content {
  padding: 20px;
}
/* 总览 */
.obv-kpigrid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 12px;
}
.obv-kpi {
  padding: 12px 14px;
}
.obv-kpi-v {
  font-size: 22px;
  font-weight: 600;
  line-height: 1.3;
}
.obv-chartgrid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
  margin-top: 12px;
}
.obv-chartbox {
  padding: 12px 14px;
  margin-top: 12px;
}
.obv-chartgrid .obv-chartbox {
  margin-top: 0;
}
.obv-chart-lbl {
  margin-bottom: 4px;
}
.obv-pgtopbar {
  display: flex;
  justify-content: flex-end;
  margin-bottom: 14px;
}
.obv-chart-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 4px;
}
.obv-chart240 {
  height: 200px;
}
.obv-chart220 {
  height: 200px;
}
/* SLO */
.obv-slowrap {
  padding: 10px 14px;
  margin-bottom: 12px;
}
.obv-slohead {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.obv-slogrid {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}
.obv-slocard {
  cursor: pointer;
  min-width: 210px;
  flex: 1;
  padding: 4px 10px;
}
.obv-slov {
  font-size: 18px;
  font-weight: 600;
}
.obv-slotgt {
  font-size: 11px;
}
/* 告警横幅 */
.obv-banner-ok {
  padding: 10px 14px;
  margin-bottom: 12px;
  display: flex;
  align-items: center;
  gap: 8px;
  border-left: 3px solid #22a06b;
}
.obv-banner-warn {
  padding: 10px 14px;
  margin-bottom: 12px;
  display: flex;
  align-items: center;
  gap: 10px;
}
.obv-banner-detail {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.obv-banner-btn {
  margin-left: auto;
  white-space: nowrap;
  padding: 4px 12px;
}
/* 设备分区 */
.obv-sec {
  margin-bottom: 8px;
  margin-top: 16px;
}
.obv-sec h2 {
  font-size: 13px;
  font-weight: 600;
  display: inline;
  margin: 0;
}
.obv-sec-sub {
  font-size: 10px;
  color: var(--t3);
  margin-left: 8px;
}
.obv-kpirow {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
  gap: 0;
  border: 1px solid var(--b);
  border-radius: 10px;
  overflow: hidden;
  margin-bottom: 16px;
  background: var(--c);
}
.obv-kpicell {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 16px 18px;
  border-right: 1px solid var(--b);
  border-bottom: 1px solid var(--b);
}
.obv-kpil {
  font-size: 10px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 1px;
  color: var(--t3);
}
.obv-kpiv {
  font-size: 22px;
  font-weight: 700;
  line-height: 1.2;
  font-variant-numeric: tabular-nums;
}
.obv-wkgrid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 10px;
  margin-bottom: 16px;
}
.obv-wkcard {
  background: var(--c);
  border: 1px solid var(--b);
  border-radius: var(--r2);
  padding: 12px 14px;
  box-shadow: var(--sh);
}
.obv-wk-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.obv-wk-dot {
  font-size: 14px;
}
.obv-wk-name {
  font-size: 13px;
}
.obv-wk-health {
  margin-left: auto;
  font-size: 10px;
  font-weight: 600;
}
.obv-wk-meta {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 2px 12px;
  font-size: 10px;
  color: var(--t3);
  margin-bottom: 8px;
}
.obv-bar-row {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 10px;
  margin-bottom: 3px;
}
.obv-bar-lbl {
  color: var(--t3);
  min-width: 32px;
}
.obv-bar-track {
  flex: 1;
  height: 8px;
  background: var(--bg);
  border-radius: 4px;
  overflow: hidden;
  min-width: 60px;
}
.obv-bar-fill {
  height: 100%;
  border-radius: 4px;
  transition: width 0.3s;
}
.obv-bar-val {
  font-weight: 600;
  min-width: 50px;
  text-align: right;
}
/* Runtime 表 */
.obv-rtfilter {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-bottom: 8px;
  flex-wrap: wrap;
}
.obv-rtsearch {
  flex: 1;
  min-width: 200px;
  padding: 6px 10px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 12px;
  background: var(--c);
  color: var(--t);
  font-family: inherit;
}
.obv-rtsel {
  padding: 6px 10px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 12px;
  background: var(--c);
  color: var(--t);
  font-family: inherit;
}
.obv-rtrow {
  cursor: pointer;
}
/* Runtime 引擎表：圆点状态 + 等宽版本/设备，对齐原型引擎表 */
.obv-eng {
  display: inline-flex;
  align-items: center;
  gap: 7px;
}
.dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  display: inline-block;
  flex: none;
}
.dot.g { background: var(--g); }
.dot.a { background: var(--y); }
.dot.n { background: #a1a1a6; }
.dot.r { background: var(--r); }
.mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
/* 分页 */
.obv-pager {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 12px 0;
  flex-wrap: wrap;
}
.obv-pagesz {
  display: flex;
  align-items: center;
  gap: 4px;
  margin-left: 8px;
}
.obv-pagesz select {
  padding: 4px 8px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 12px;
  background: var(--c);
}
/* 分页器（tiny-pager） */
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
/* 资源曲线 */
/* ── B3 沙箱实例列表 ── */
/* 表单控件基线字色（2026-11-18）：这些输入框/下拉只设了背景，字色走 UA 默认黑，
   暗色下等于深底黑字。统一钉到 --t，浅色不变（--t 浅色即 #1d1d1f）。 */
.obv input,
.obv select,
.obv textarea {
  color: var(--t);
}
.obv-sbxsearch {
  padding: 6px 12px;
  border: 1px solid var(--b);
  border-radius: 8px;
  font-size: 12px;
  background: var(--c);
  color: var(--t);
  width: 180px;
}
.obv-sbxsel {
  padding: 6px 12px;
  border: 1px solid var(--b);
  border-radius: 8px;
  font-size: 12px;
  background: var(--c);
  color: var(--t);
}

.obv-ressection {
  margin-top: 12px;
  padding: 16px 0 20px;
  border-radius: var(--r2);
  background: var(--c);
}
.obv-reshead {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 8px;
  flex-wrap: nowrap !important;
}
.obv-res-title {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
}
.obv-restools {
  display: flex;
  align-items: center;
  gap: 10px;
}
.obv-ressel {
  max-width: 220px;
}
.obv-reschart {
  height: 200px;
}
/* 任务列表 */
.obv-anomalybar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
}
.obv-tlsearch {
  width: 100%;
  margin-bottom: 10px;
  padding: 6px 10px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 12px;
  background: var(--c);
  font-family: inherit;
}
.obv-issuecard {
  border: 1px solid var(--b);
  border-radius: 8px;
  overflow: hidden;
  margin-bottom: 8px;
}
.obv-issue-head {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 14px;
  cursor: pointer;
  background: var(--c);
  flex-wrap: wrap;
}
.obv-issue-arrow {
  font-size: 12px;
}
.obv-issue-link {
  font-size: 13px;
  font-weight: 700;
  color: var(--a);
  text-decoration: none;
}
.obv-issue-id {
  font-size: 13px;
}
.obv-issue-title {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
  color: var(--t3);
  min-width: 0;
}
.obv-issue-body {
  padding: 10px 14px;
  border-top: 1px solid var(--b);
}
.obv-viewmode {
  display: flex;
  gap: 0;
  margin-bottom: 10px;
}
.obv-mmdbox {
  overflow-x: auto;
}
.obv-mmderr {
  padding: 8px;
  background: #0c1222;
  color: #e0e6f0;
  font-size: 10px;
  border-radius: 6px;
  overflow-x: auto;
  white-space: pre-wrap;
}
.obv-evtable-wrap {
  overflow-x: auto;
}
.obv-evtable {
  width: 100%;
  font-size: 11px;
  border-collapse: collapse;
}
.obv-evtable th {
  text-align: left;
  padding: 6px 8px;
  font-weight: 500;
  color: var(--t3);
  border-bottom: 1px solid var(--b);
}
.obv-evtable td {
  padding: 6px 8px;
  border-bottom: 1px solid var(--hairline);
}
/* Token 卡 */
.obv-tokcard {
  padding: 10px 14px;
  margin-bottom: 12px;
}
.obv-itwrap {
  padding: 10px 14px;
  margin-top: 8px;
  overflow-x: auto;
}
.obv-itrow {
  cursor: pointer;
}
.obv-it-title {
  margin-left: 6px;
  color: var(--t3);
  font-size: 11px;
}
.obv-itdetail td {
  padding: 8px 10px;
  background: rgba(127, 127, 127, 0.04);
}
.obv-itopen {
  margin-top: 8px;
}
.obv-tokhead {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
  flex-wrap: wrap;
}
/* 事件视图 */
.obv-evfilter {
  padding: 12px 14px;
}
/* Issue #476：失败空结果占比摘要条 */
.obv-gap {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  font-size: 11px;
  background: rgba(255, 59, 48, 0.05);
  border: 1px solid rgba(255, 59, 48, 0.12);
  border-radius: 6px;
  padding: 6px 10px;
  margin-bottom: 8px;
}
.obv-gap-t {
  font-weight: 600;
}
/* 事件视图：告警条 + 分段工具栏 + 表格 */
.obv-evalert {
  padding: 8px 12px;
  border-radius: 4px;
  background: #feeaea;
  color: #f23030;
  font-size: 14px;
  line-height: 22px;
  margin-bottom: 12px;
}
.obv-evtoolbar {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: nowrap;
  margin-bottom: 10px;
}
.obv-evseg {
  display: inline-flex;
  flex: none;
  align-items: center;
  gap: 2px;
  height: 36px;
  box-sizing: border-box;
  padding: 2px;
  border: 0;
  border-radius: 8px;
  background: var(--wb-side);
  box-shadow: none;
}
.obv-evseg button {
  border: none;
  background: transparent;
  color: var(--wb-muted);
  font-size: 13px;
  font-weight: 400;
  line-height: 1;
  height: 32px;
  padding: 0 15px;
  border-radius: 8px;
  cursor: pointer;
  font-family: inherit;
  white-space: nowrap;
}
.obv-evseg button:hover {
  color: var(--wb-ink);
}
.obv-evseg button.on {
  background: var(--c);
  color: var(--wb-ink);
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.08);
}
.obv-evsearch {
  flex: none;
  width: 160px;
  height: 34px;
  box-sizing: border-box;
  display: flex;
  align-items: center;
  margin-left: auto;
  border: 1px solid var(--wb-line);
  border-radius: 8px;
  background: var(--c);
  padding: 0 14px;
}
.obv-evsearch-ic {
  width: 12px;
  height: 12px;
  flex: none;
  margin-right: 6px;
  fill: none;
  stroke: var(--wb-subtle);
  stroke-width: 1.8;
  stroke-linecap: round;
}
.obv-evsearch input {
  flex: 1;
  min-width: 0;
  height: 32px;
  border: none;
  outline: none;
  background: transparent;
  font-size: 13px;
  padding: 0;
  color: var(--wb-ink);
  font-family: inherit;
}
.obv-evsearch input::placeholder {
  color: var(--wb-subtle);
}
.obv-evtoolbar > .bt {
  flex: none;
  white-space: nowrap;
}
@media (max-width: 1100px) {
  .obv-evtoolbar {
    flex-wrap: wrap;
  }
}
.obv-evtablewrap {
  border: 1px solid var(--wb-card-line);
  border-radius: 12px;
  overflow: hidden;
  background: var(--c);
}
.obv-evtable {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
}
.obv-evtable th,
.obv-evtable td {
  text-align: left;
  padding: 9px 12px;
  border-bottom: 1px solid var(--b);
  vertical-align: top;
}
.obv-evtable thead th {
  background: var(--bg);
  color: var(--t2);
  font-weight: 600;
  font-size: 11px;
  white-space: nowrap;
}
.obv-evtable tbody tr:last-child td {
  border-bottom: none;
}
.obv-evtable tbody tr:hover {
  background: var(--hover-row);
}
.obv-th-time {
  width: 140px;
}
.obv-evtime {
  color: var(--wb-ink);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.obv-evstatedur {
  margin-left: 4px;
}
.obv-evstmuted {
  color: var(--wb-muted);
}
.obv-evtgt {
  color: var(--wb-ink);
}
.obv-evact {
  margin-left: 6px;
}
.obv-evact :deep(.obv-linka) {
  color: inherit;
  text-decoration: none;
}
.obv-evact :deep(.obv-linka:hover) {
  color: var(--wb-blue);
  text-decoration: underline;
}
.obv-evfilter-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.obv-chip {
  cursor: pointer;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 12px;
  color: var(--a);
}
.obv-chip.on {
  background: var(--a);
  color: var(--on-accent);
}
.obv-evq {
  flex: 1;
  min-width: 180px;
  padding: 4px 8px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 12px;
  background: var(--c);
  font-family: inherit;
  color: var(--t);
}
.obv-evsearchbtn {
  white-space: nowrap;
  padding: 4px 12px;
}
.obv-evnew {
  margin-top: 8px;
}
.obv-evnew a {
  cursor: pointer;
  color: var(--a);
  font-size: 12px;
}
.obv-evbody {
  margin-top: 8px;
}
.obv-evrow {
  padding: 8px 10px;
  margin-bottom: 6px;
  border: 1px solid var(--b);
  border-radius: 6px;
  cursor: pointer;
}
.obv-evrow-main {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.obv-evtime {
  min-width: 92px;
}
.obv-evdur {
  min-width: 60px;
  text-align: right;
}
.obv-evrow-sub {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 4px;
}
.obv-evdetail {
  margin-top: 6px;
  border-top: 1px dashed var(--b);
  padding-top: 6px;
}
.obv-evdetail-grid {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 2px 10px;
}
.obv-evd-l {
  display: inline-block;
  min-width: 80px;
}
.obv-evmore {
  text-align: center;
  margin-top: 10px;
}
.obv-linka {
  cursor: pointer;
  color: var(--a);
}
/* 错误日志 */
.obv-logfilter {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 8px;
  flex-wrap: wrap;
}
.obv-logbtns {
  display: flex;
  gap: 0;
}
.obv-logsel {
  padding: 4px 8px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 12px;
  background: var(--c);
  font-family: inherit;
}
.obv-logq {
  max-width: 200px;
  padding: 4px 8px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 12px;
  background: var(--c);
  font-family: inherit;
}
.obv-logtask {
  background: rgba(74, 127, 209, 0.12);
  padding: 2px 8px;
  border-radius: 10px;
}
.obv-logbox {
  background: #0c1222;
  color: #e0e6f0;
  font-family: Menlo, Monaco, Consolas, monospace;
  font-size: 11px;
  line-height: 1.5;
  border-radius: 8px;
  overflow: hidden;
  max-height: 70vh;
  overflow-y: auto;
}
.obv-logline {
  padding: 4px 12px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.06);
}
.obv-logtime {
  color: var(--t2);
}
.obv-logsrc {
  color: #5b9eff;
}
.obv-logcomp {
  color: var(--t3);
}
.obv-logctx {
  color: #7f8ea3;
}
.obv-logmsg {
  color: #e0e6f0;
}
.obv-logsub {
  color: var(--t3);
}
.obv-logempty {
  padding: 12px 14px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.06);
  color: var(--t3);
}
/* 弹窗通用 */
.rtv-modal-ov {
  position: fixed;
  inset: 0;
  z-index: 1001;
  background: rgba(0, 0, 0, 0.5);
  display: flex;
  align-items: center;
  justify-content: center;
}
.obv-logmodal,
.obv-tracemodal,
.obv-anomalymodal,
.obv-sessionmodal,
.obv-alertmodal {
  background: var(--c);
  width: 860px;
  max-width: 94vw;
  max-height: 85vh;
  display: flex;
  flex-direction: column;
  padding: 0;
  overflow: hidden;
  border-radius: var(--r2);
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.15);
}
.obv-anomalymodal {
  width: 960px;
  max-height: 84vh;
}
.obv-sessionmodal {
  width: 760px;
  max-width: 92vw;
  max-height: 80vh;
}
.obv-alertmodal {
  width: 820px;
  max-height: 82vh;
}
.obv-lm-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 14px 18px;
  border-bottom: 1px solid var(--b);
}
.obv-lm-title {
  font-size: 13px;
  font-weight: 600;
  margin: 0;
}
.obv-lm-tools {
  display: flex;
  align-items: center;
  gap: 8px;
}
.obv-lm-live {
  font-size: 10px;
  color: var(--g);
}
.obv-lm-timeline {
  padding: 10px 18px;
  border-bottom: 1px solid var(--b);
}
.obv-lm-body {
  overflow-y: auto;
  flex: 1;
  padding: 14px 18px;
}
/* 任务时间线（弹窗内） */
.obv-tlstages {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 11px;
}
.obv-tlstage {
  display: flex;
  align-items: center;
  gap: 4px;
}
.obv-tldot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
}
.obv-tlarrow {
  color: var(--t3);
  font-size: 10px;
}
.obv-tlstatus {
  margin-left: auto;
  padding: 2px 8px;
  border-radius: 4px;
  color: var(--on-accent);
  font-size: 10px;
  font-weight: 600;
}
/* 追踪时间线弹窗 */
.obv-tracemeta {
  margin-bottom: 10px;
}
.obv-tracecard {
  padding: 12px 14px;
  margin-bottom: 12px;
  border-left: 3px solid var(--t3);
}
.obv-trace-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.obv-trace-loglink {
  cursor: pointer;
  color: var(--a);
  margin-left: auto;
  white-space: nowrap;
}
.obv-trace-track {
  margin: 6px 0;
}
.obv-trace-fail {
  color: var(--chart-danger, #d64545);
  font-size: 12px;
  margin-bottom: 6px;
}
.obv-trace-steps {
  margin-top: 4px;
}
.obv-trace-steps summary {
  cursor: pointer;
  font-size: 12px;
}
.obv-trace-stepbox {
  margin-top: 6px;
  border-radius: 6px;
  padding: 6px 0;
  max-height: 260px;
}
/* Session 弹窗 */
.obv-sessiongrp {
  border: 1px solid var(--b);
  border-radius: 8px;
  overflow: hidden;
  margin-bottom: 10px;
}
.obv-sessiongrp-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  cursor: pointer;
  background: var(--c);
}
.obv-sessiongrp-body {
  padding: 8px 12px;
  border-top: 1px solid var(--b);
}
/* ═══ 能效看板（Issue #1229） ═══ */
.eff-norepo {
  text-align: center;
  padding: 40px 0;
}
.eff-warn {
  margin-bottom: 12px;
  padding: 8px 12px;
  border-radius: 8px;
  background: var(--warn-bg);
  border: 1px solid var(--warn-border);
  font-size: 11px;
  color: var(--t2);
  line-height: 1.6;
}
.eff-h {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.eff-scope {
  font-size: 11px;
  color: var(--t2);
}
.eff-spacer {
  flex: 1;
}
.eff-wksel {
  padding: 4px 8px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 11px;
  background: var(--c);
  color: var(--t);
  outline: none;
}
.eff-stats {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 12px;
  margin-bottom: 14px;
}
.eff-stat {
  background: var(--c);
  border: 1px solid var(--wb-card-line);
  border-radius: var(--wb-card-radius);
  padding: 14px 16px;
  box-shadow: none;
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.eff-stat-clk,
.eff-card-clk {
  cursor: pointer;
}
.eff-stat-clk:hover,
.eff-card-clk:hover {
  background: var(--hover-row);
}
.eff-stat-v {
  font-size: 22px;
  font-weight: 700;
  letter-spacing: -0.4px;
  line-height: 1.55;
  font-variant-numeric: tabular-nums;
  color: var(--t);
}
.eff-stat-v.eff-stat-net {
  font-size: 16px;
}
.eff-stat-k {
  font-size: 12px;
  color: var(--wb-subtle);
  line-height: 1.55;
  margin-top: 3px;
  display: flex;
  align-items: center;
  gap: 5px;
}
.eff-chart-sec {
  background: var(--c);
  border: 1px solid var(--wb-card-line);
  border-radius: var(--wb-card-radius);
  padding: 12px 14px;
  box-shadow: none;
  margin-bottom: 14px;
}
.eff-chart-head {
  font-size: 14px;
  font-weight: 600;
  color: var(--t);
  margin-bottom: 10px;
  display: flex;
  align-items: baseline;
  gap: 6px;
}
.eff-chart-head .eff-cnt {
  font-size: 14px;
  color: var(--wb-subtle);
}
.eff-cards {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
}
.eff-card-head {
  font-size: 11px;
  font-weight: 600;
  color: var(--t2);
  letter-spacing: 0.3px;
  margin-bottom: 8px;
  display: flex;
  align-items: baseline;
  gap: 6px;
  flex-wrap: wrap;
}
.eff-card-body {
  font-size: 13px;
  color: var(--t2);
  line-height: 1.6;
}
.eff-deliv-v {
  margin-top: 10px;
}
.eff-card {
  background: var(--c);
  border: 1px solid var(--b);
  border-radius: var(--r2);
  padding: 14px 16px;
  box-shadow: var(--sh);
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.eff-card.wide {
  grid-column: 1 / -1;
}
.eff-card h3 {
  font-size: 11px;
  font-weight: 600;
  color: var(--t2);
  letter-spacing: 0.3px;
  margin-bottom: 6px;
  display: flex;
  align-items: baseline;
  gap: 6px;
  flex-wrap: wrap;
}
.eff-cnt {
  font-weight: 400;
  color: var(--t3);
  font-size: 13px;
}
.eff-big {
  font-size: 26px;
  font-weight: 700;
  line-height: 1.2;
  font-variant-numeric: tabular-nums;
  color: var(--t);
}
.eff-pair {
  display: flex;
  gap: 18px;
  flex-wrap: wrap;
  margin: 2px 0 8px;
}
.eff-cell {
  min-width: 64px;
}
.eff-cell .eff-v {
  font-size: 17px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  line-height: 1.3;
  color: var(--t);
}
.eff-cell .eff-l {
  font-size: 12px;
  color: var(--t3);
}
.eff-sub {
  font-size: 12px;
  color: var(--t2);
  line-height: 1.5;
  margin-top: 4px;
}
.eff-foot {
  font-size: 12px;
  color: var(--t3);
  line-height: 1.5;
  margin-top: auto;
  padding-top: 6px;
  border-top: 1px dashed var(--b);
}
.eff-bars {
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin-top: 2px;
}
.eff-brow {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 11px;
  line-height: 1.35;
}
.eff-brow .eff-lb {
  width: 64px;
  flex-shrink: 0;
  color: var(--t2);
  text-align: right;
}
.eff-brow .eff-track {
  flex: 1;
  height: 7px;
  background: var(--bg);
  border-radius: 4px;
  overflow: hidden;
  min-width: 40px;
  display: flex;
}
.eff-brow .eff-track .eff-l {
  height: 100%;
  border-radius: 5px;
  background: var(--a);
}
.eff-brow .eff-num {
  width: 40px;
  text-align: right;
  color: var(--t3);
  font-variant-numeric: tabular-nums;
  flex-shrink: 0;
}
.eff-brow.bot .eff-lb {
  color: var(--t3);
}
.eff-brow.bot .eff-track .eff-l {
  background: #a9b1bd;
}
.eff-brow.zero .eff-num {
  color: var(--t3);
}
.eff-brow-clk {
  cursor: pointer;
  border-radius: 4px;
}
.eff-brow-clk:hover {
  background: var(--bg);
}
.eff-bhead {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 9px;
  color: var(--t3);
  margin-bottom: 1px;
}
.eff-bhead .eff-lb {
  width: 64px;
  flex-shrink: 0;
}
.eff-bhead .eff-barwrap {
  flex: 1;
}
.eff-bhead .eff-num {
  width: 40px;
  text-align: right;
  flex-shrink: 0;
}
.eff-bhead .eff-num2 {
  width: 46px;
  text-align: right;
  flex-shrink: 0;
}
.eff-brow .eff-num2 {
  width: 46px;
  text-align: right;
  color: var(--t3);
  font-variant-numeric: tabular-nums;
  flex-shrink: 0;
}
.eff-brow .eff-num2.has {
  color: var(--g);
}
.eff-barwrap {
  flex: 1;
  min-width: 40px;
  display: flex;
  align-items: center;
}
/* 必须 flex:0 1 auto 并尊重内联 width，否则每行都会被拉满 */
.eff-brow .eff-barwrap .eff-track {
  flex: 0 1 auto;
  display: flex;
  height: 7px;
  border-radius: 4px;
  overflow: hidden;
  background: var(--bg);
}
.eff-barwrap .eff-l {
  height: 100%;
  background: var(--a);
}
.eff-barwrap .eff-lg {
  height: 100%;
  background: var(--g);
}
.eff-leg {
  display: flex;
  gap: 10px;
  font-size: 9px;
  color: var(--t3);
  margin-top: 4px;
}
.eff-leg i {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 2px;
  margin-right: 3px;
  vertical-align: -1px;
}
.eff-seg {
  display: inline-flex;
  gap: 2px;
  padding: 2px;
  border: none;
  border-radius: 999px;
  background: var(--chip-bg);
  margin-left: auto;
}
.eff-seg button {
  background: transparent;
  border: none;
  border-radius: 999px;
  padding: 3px 12px;
  font-size: 11px;
  color: var(--t2);
  cursor: pointer;
  white-space: nowrap;
}
.eff-seg button + button {
  border-left: none;
}
.eff-seg button.on {
  background: var(--a);
  color: #fff;
}
.eff-spark {
  display: flex;
  align-items: flex-end;
  gap: 6px;
  height: 64px;
  margin: 6px 0 2px;
}
.eff-sp {
  flex: 1;
  display: flex;
  flex-direction: column;
  justify-content: flex-end;
  align-items: center;
  height: 100%;
  min-width: 0;
}
.eff-sb {
  width: 100%;
  max-width: 22px;
  border-radius: 3px 3px 0 0;
  min-height: 2px;
  opacity: 0.85;
  background: var(--g);
}
.eff-sl {
  font-size: 9px;
  color: var(--t3);
  margin-top: 3px;
  white-space: nowrap;
}
.eff-sp-clk {
  cursor: pointer;
  border-radius: 3px;
}
.eff-sp-clk:hover {
  background: var(--bg);
}
.eff-chart {
  height: 220px;
  min-width: 0;
}
/* 弹窗 */
.eff-mask {
  position: fixed;
  inset: 0;
  background: rgba(12, 18, 34, 0.45);
  z-index: 900;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px 16px;
  overflow: auto;
}
.eff-modal {
  background: var(--c);
  border-radius: var(--r2);
  box-shadow: 0 12px 40px rgba(0, 0, 0, 0.18);
  width: min(920px, 100%);
  max-height: min(62vh, 560px);
  display: flex;
  flex-direction: column;
  overflow: hidden;
  padding: 16px 20px 14px;
  position: relative;
  margin: auto;
}
.eff-mtitle {
  font-size: 14px;
  font-weight: 600;
  margin-bottom: 2px;
  display: flex;
  align-items: center;
  gap: 8px;
  flex: 0 0 auto;
  color: var(--t);
}
.eff-fin {
  font-size: 10px;
  color: var(--t3);
  font-weight: 400;
}
.eff-count {
  margin-bottom: 6px;
}
.eff-x {
  position: absolute;
  right: 14px;
  top: 12px;
  border: none;
  background: var(--bg);
  color: var(--t2);
  width: 24px;
  height: 24px;
  border-radius: 6px;
  cursor: pointer;
  font-size: 14px;
  line-height: 1;
}
.eff-x:hover {
  background: var(--b);
}
.eff-msec {
  margin-top: 10px;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.eff-msec .eff-chart-modal {
  height: 200px;
  flex: 0 0 auto;
}
.eff-tblwrap {
  overflow: auto;
  min-height: 0;
  flex: 1 1 auto;
}
.eff-tbl {
  width: 100%;
  table-layout: fixed;
  border-collapse: collapse;
  font-size: 11px;
}
.eff-tbl th {
  font-size: 9px;
  color: var(--t3);
  font-weight: 500;
  text-align: left;
  padding: 5px 8px;
  border-bottom: 1px solid var(--b);
  white-space: nowrap;
  position: sticky;
  top: 0;
  background: var(--c);
  z-index: 2;
}
.eff-tbl td {
  padding: 5px 8px;
  border-bottom: 1px solid var(--b);
  color: var(--t2);
  vertical-align: top;
  word-break: break-word;
  overflow-wrap: anywhere;
}
.eff-tbl td.num {
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  color: var(--t);
}
.eff-tbl tr:hover td {
  background: var(--bg);
}
.eff-tdtl {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--t);
}
.eff-empty {
  text-align: center;
  color: var(--t3);
  font-size: 12px;
  padding: 28px 0;
}
.eff-pager {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px solid var(--b);
  flex: 0 0 auto;
}
.eff-psize {
  padding: 3px 6px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 10px;
  background: var(--c);
  color: var(--t2);
  outline: none;
}
.obv-empty {
  padding: 24px 8px;
  text-align: center;
  color: var(--t3);
  font-size: 12px;
}
.obv-stale {
  color: var(--o);
}
@media (max-width: 1440px) {
  .obv-kpigrid {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
@media (max-width: 1280px) {
  .obv-chartgrid {
    grid-template-columns: 1fr;
  }
  .obv-kpirow {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .obv-wkgrid {
    grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  }
}
@media (max-width: 960px) {
  .obv-head {
    flex-wrap: wrap;
    gap: 8px;
  }
  .obv-headtools {
    flex-wrap: wrap;
  }
  .obv-bigtabs {
    flex-wrap: wrap;
  }
  .obv-bigtabs a {
    flex: 1 1 45%;
  }
  .obv-kpigrid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .obv-kpirow {
    grid-template-columns: 1fr;
  }
  .obv-wkgrid {
    grid-template-columns: 1fr;
  }
  .obv-content {
    padding: 12px;
  }
}
@media (max-width: 640px) {
  .obv-kpigrid {
    grid-template-columns: 1fr;
  }
  .obv-bigtabs a {
    flex: 1 1 100%;
  }
}
@media (max-width: 1100px) {
  .eff-stats {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .eff-cards {
    grid-template-columns: 1fr;
  }
}
@media (max-width: 640px) {
  .eff-stats {
    grid-template-columns: 1fr;
  }
  .eff-stat {
    padding: 12px 14px;
  }
  .eff-stat-v {
    font-size: 19px;
  }
}
</style>

<style>
/* v-html 片段样式（非 scoped）：这些块由 JS 拼 HTML 注入，没有 data-v 属性，
   写在 <style scoped> 里完全不生效 —— 这正是「健康结论 SLO 卡片竖排」的原因。 */
.obv-slohead { display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }
.obv-slogrid { display: flex; gap: 10px; flex-wrap: wrap; }
.obv-slocard { cursor: pointer; flex: 1 1 240px; min-width: 210px; padding: 4px 10px; border-radius: 10px; }
.obv-slocard:hover { background: var(--hover-row); }
.obv-slov { font-size: 18px; font-weight: 600; }
.obv-slotgt { font-size: 11px; }
.obv-banner-ok { display: flex; align-items: center; gap: 8px; border-left: 3px solid var(--g); }
.obv-banner-warn { display: flex; align-items: center; gap: 10px; }
.obv-banner-detail { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.obv-banner-btn { margin-left: auto; white-space: nowrap; padding: 4px 12px; }
.obv-alerts-entry { display: flex; justify-content: flex-end; margin: 6px 0 2px; }
.obv-devbadge { margin-left: 6px; padding: 0 6px; border-radius: 999px; font-size: 10px;
  border: 1px solid var(--b); color: var(--t3); }
.obv-tokhead { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; }
</style>

<style>
/* 驾驶舱是数据密集页：卡片全部实心，不做玻璃/大投影。
 * 理由：canvas 每次重绘都会让上层的 backdrop-filter 重新采样，HiDPI 屏上直接掉帧；
 * 这里只保留 1px 内描边（视觉上仍是卡片，但合成成本接近普通表格页）。 */
#pageContent .obv-shell .cd {
  background: var(--c) !important;
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
  box-shadow: inset 0 0 0 1px var(--glass-border) !important;
}
#pageContent .obv-shell canvas { will-change: auto; }
</style>
