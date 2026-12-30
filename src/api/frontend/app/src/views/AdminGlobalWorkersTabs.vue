<template>
  <div class="gw">
    <div v-if="pview !== 'overview'" class="gw-tabs" role="tablist" :aria-label="tr('tabs_aria')">
      <button :class="['gw-tab', { on: tab === 'providers' }]" role="tab" :aria-selected="tab === 'providers'" :title="tr('tab_provider_help')" @click="switchTab('providers')">
        <span class="gw-tab-icon"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-cloud"/></svg></span><span>{{ tr('tab_provider') }}</span>
        <span class="gw-help-icon" :title="tr('tab_provider_pop')" @click.stop="toggleHelp('providers')">?</span>
        <span v-if="helpOpen === 'providers'" class="gw-help-pop">{{ tr('tab_provider_pop') }}</span>
      </button>
      <button :class="['gw-tab', { on: tab === 'workers' }]" role="tab" :aria-selected="tab === 'workers'" :title="tr('tab_worker_help')" @click="switchTab('workers')">
        <span class="gw-tab-icon"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-worker"/></svg></span><span>{{ tr('tab_worker') }}</span>
        <span class="gw-help-icon" :title="tr('tab_worker_pop')" @click.stop="toggleHelp('workers')">?</span>
        <span v-if="helpOpen === 'workers'" class="gw-help-pop">{{ tr('tab_worker_pop') }}</span>
      </button>
    </div>
    <div v-if="authError" class="gw-auth-banner" role="alert" data-testid="gw-auth-error">
      <div class="gw-auth-copy">
        <b>{{ tr('auth_expired_title') }}</b>
        <span>{{ tr('auth_expired_hint') }} ({{ authError }})</span>
      </div>
      <button class="btn btn-o btn-sm" @click="reloginAdmin">{{ tr('relogin') }}</button>
    </div>
    <div v-if="notice.text" :class="['gw-toast', 'is-' + notice.type]" :role="notice.type === 'error' ? 'alert' : 'status'" aria-live="polite">
      <div class="gw-toast-title">{{ notice.text }}</div>
      <button class="gw-toast-x" :aria-label="tr('close')" @click="setNotice('', '')">×</button>
    </div>

    <!-- 统一确认弹层：替代 window.confirm（仓库统一 AGModal + AGButton，危险动作走 danger）。 -->
    <AGModal
      :open="confirmDlg.open"
      :title="confirmDlg.title"
      :close-on-mask="false"
      @close="answerConfirm(false)"
    >
      <p class="gw-confirm-msg">{{ confirmDlg.message }}</p>
      <p v-if="confirmDlg.detail" class="gw-confirm-detail">{{ confirmDlg.detail }}</p>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="answerConfirm(false)">{{ tr('cancel') }}</AGButton>
        <AGButton size="sm" variant="danger" @click="answerConfirm(true)">{{ tr('confirm_ok') }}</AGButton>
      </template>
    </AGModal>

    <OverviewLanding
      v-if="pview === 'overview'"
      :auth-error="authError"       :load-error="loadError"       :loading="loading"
      :online-workers="onlineWorkers"       :providers="providers"       :relogin="reloginAdmin"
      :retry-list="retryList"       :switch-tab="switchTab"       :workers="workers"
    />

    <template v-else-if="tab === 'providers'">
      <ProviderList
        v-if="pview === 'list'"
        :applied-q="appliedQ"         :apply-search="applySearch"         :auth-error="authError"
        :clear-provider-filters="clearProviderFilters"
        :filtered-providers="filteredProviders"         :gw-table-helpers="gwTableHelpers"         :load-error="loadError"
        :loading="loading"         :on-provider-row-menu="onProviderRowMenu"         :open-create-provider="openCreateProvider"
        :open-provider-detail="openProviderDetail"         :paged-providers="pagedProviders"         :platforms="platforms"         :provider-filters="providerFilters"
        :provider-page="providerPage"         :provider-pages="providerPages"         :provider-querying="providerQuerying"
        :retry-list="retryList"         :select-provider="selectProvider"         :selected="selected"
        v-model:search-input="searchInput"         v-model:provider-platform-filter="providerPlatformFilter"         v-model:provider-status-filter="providerStatusFilter"
      />
      <ProviderForm
        v-else-if="pview === 'create' || pview === 'edit'"
        :busy="busy"         :can-create-provider="canCreateProvider"         :create-provider="createProvider"
        :edit-form="editForm"         :go-provider-list="goProviderList"         :infer-cube-proxy="inferCubeProxy"
        :on-platform-change="onPlatformChange"         :pform="pform"         :platforms="platforms"         :pview="pview"
        :save-provider-edit="saveProviderEdit"         :show-api-key="showApiKey"         :toggle-api-key="toggleApiKey"
      />
      <ProviderDetail
        v-else-if="(pview === 'detail' || pview === 'templates') && selected"
        :active-detail-tab="activeDetailTab"         :attach-to="attachTo"         :back-to-provider-list="backToProviderList"
        :bound-workers="boundWorkers"         :busy="busy"         :executor-metric-label="executorMetricLabel"
        :executor-state="executorState"         :open-edit-provider="openEditProvider"         :selected="selected"
        :set-detail-tab="setDetailTab"         :templates="templates"         :toggle-row-menu="toggleRowMenu"
      >
        <ProviderOverview
          v-if="activeDetailTab === 'overview'"
          :bound-workers="boundWorkers"           :copied="copied"           :copied-field="copiedField"
          :copy="copy"           :executor-alert-body="executorAlertBody"           :executor-alert-title="executorAlertTitle"
          :executor-alert-tone="executorAlertTone"           :executor-blocked-reason="executorBlockedReason"           :executor-metric-label="executorMetricLabel"
          :executor-state="executorState"           :executor-title="executorTitle"           :proxy-label="proxyLabel"
          :risk-pop="riskPop"           :sandbox-domain-label="sandboxDomainLabel"           :selected="selected"
          :toggle-risk-pop="toggleRiskPop"           :worker-status-tip="workerStatusTip"           :worker-status-view="workerStatusView"
          :worker-version-label="workerVersionLabel"           :worker-version-title="workerVersionTitle"
        />
        <TemplatePanel
          v-else-if="activeDetailTab === 'templates'"
          :applied-template-q="appliedTemplateQ"           :apply-template-search="applyTemplateSearch"           :attach-to="attachTo"
          :busy="busy"           :cleanup-missing="cleanupMissing"           :clear-template-search="clearTemplateSearch"
          :close-scan="closeScan"           :delete-template="deleteTemplate"           :delete-title="deleteTitle"
          :disable-template="disableTemplate"           :engine-choices="engineChoices"           :engine-drafts="engineDrafts"
          :engine-name="engineName"           :executor-alert-body="executorAlertBody"           :executor-alert-title="executorAlertTitle"
          :executor-alert-tone="executorAlertTone"           :executor-blocked-reason="executorBlockedReason"           :executor-count="executorCount"
          :executor-label="executorLabel"           :executor-state="executorState"           :executor-title="executorTitle"
          :filtered-templates="filteredTemplates"           :humanize-error-text="humanizeErrorText"           :is-busy="isBusy"
          :job="job"           :legacy-template-count="legacyTemplateCount"           :open-edit-provider="openEditProvider"
          :open-sandboxes="openSandboxes"           :paged-templates="pagedTemplates"           :probe="probe"
          :probe-blocked-tip="probeBlockedTip"           :probe-executor-ready="probeExecutorReady"           :probe-job-active="probeJobActive"
          :probe-job-error="probeJobError"           :probe-job-label="probeJobLabel"           :probe-job-title="probeJobTitle"
          :provider-action-ready="providerActionReady"           :provider-action-tip="providerActionTip"           :publish="publish"
          :publish-title="publishTitle"           :retry-templates="retryTemplates"           :review-label="reviewLabel"
          :risk-pop="riskPop"           :row-locked="rowLocked"           :scan="scan"
          :scan-active="scanActive"           :scan-partial="scanPartial"           :scan-status-label="scanStatusLabel"
          :scan-status-text="scanStatusText"           :selected="selected"           :template-page="templatePage"
          :template-pages="templatePages"           :template-querying="templateQuerying"           :template-unavailable="templateUnavailable"
          :templates="templates"           :templates-error="templatesError"           :templates-loading="templatesLoading"
          :toggle-risk-pop="toggleRiskPop"           v-model:template-search="templateSearch"
        />
        <div v-else class="gw-detail-body">
          <WorkerTable
            :tr="tr"
            mode="detail"
            :helpers="gwWorkerTableHelpers"
            :rows="boundWorkers"
            :busy="busy"
            :provider-ready="providerActionReady(selected)"
            :provider-tip="providerActionTip(selected)"
            @edit="openEditWorker"
            @sandboxes="openWorkerSandboxes"
          />
          <div v-if="!boundWorkers.length" class="gw-empty">
            <b>{{ tr('empty_worker') }}</b>
            <p>{{ tr('empty_worker_hint') }}</p>
          </div>
        </div>
      </ProviderDetail>
    </template>

    <template v-else>
      <WorkerList
        v-if="wview === 'list'"
        :applied-worker-q="appliedWorkerQ"         :apply-worker-search="applyWorkerSearch"         :auth-error="authError"
        :busy="busy"
        :clear-worker-filters="clearWorkerFilters"         :filtered-workers="filteredWorkers"         :gw-worker-table-helpers="gwWorkerTableHelpers"
        :load-error="loadError"         :loading="loading"         :on-worker-row-menu="onWorkerRowMenu"
        :open-create-worker="openCreateWorker"         :open-edit-worker="openEditWorker"         :paged-workers="pagedWorkers"
        :retry-list="retryList"         :platforms="platforms"         :worker-filters="workerFilters"         :worker-page="workerPage"
        :worker-pages="workerPages"         :worker-querying="workerQuerying"         v-model:worker-platform="workerPlatform"
        v-model:worker-status-filter="workerStatusFilter"         v-model:worker-search="workerSearch"
      />
      <WorkerForm
        v-else-if="wview === 'create' || wview === 'edit'"
        :attach-worker="attachWorker"         :busy="busy"         :create-provider-options="createProviderOptions"
        :go-worker-list="goWorkerList"         :on-worker-platform-change="onWorkerPlatformChange"         :platforms="platforms"         :provider-label="providerLabel"
        :save-worker-edit="saveWorkerEdit"         :w-edit="wEdit"         :wform="wform"
        :worker-edit-target="workerEditTarget"         :worker-status-tip="workerStatusTip"         :worker-status-view="workerStatusView"
        :worker-version-label="workerVersionLabel"         :worker-version-title="workerVersionTitle"         :wview="wview"
      />
    </template>

    <CommandModal
      v-if="installResult"
      :close-command="closeCommand"       :copied="copied"       :copy="copy"
      :install-result="installResult"
    />

    <SandboxPanel
      v-if="sandboxOpen && sandboxProvider"
      :apply-sandbox-search="applySandboxSearch"       :back-from-sandboxes="backFromSandboxes"       :clear-sandbox-search="clearSandboxSearch"
      :humanize-error-text="humanizeErrorText"       :is-sandbox-residual="isSandboxResidual"       :is-terminal-sandbox="isTerminalSandbox"
      :load-sandboxes="loadSandboxes"       :next-sandbox-page="nextSandboxPage"       :observe-sandboxes="observeSandboxes"
      :prev-sandbox-page="prevSandboxPage"       :provider-action-ready="providerActionReady"       :provider-action-tip="providerActionTip"
      :risk-pop="riskPop"       :sandbox-applied-q="sandboxAppliedQ"       :sandbox-error="sandboxError"
      :sandbox-grand-total="sandboxGrandTotal"       :sandbox-loading="sandboxLoading"       :sandbox-page="sandboxPage"
      :sandbox-page-size="sandboxPageSize"       :sandbox-pages="sandboxPages"       :sandbox-provider="sandboxProvider"
      :sandbox-querying="sandboxQuerying"       :sandbox-rows="sandboxRows"       :sandbox-state-class="sandboxStateClass"
      :sandbox-state-filter="sandboxStateFilter"       :sandbox-state-label="sandboxStateLabel"       :sandbox-stats="sandboxStats"
      :sandbox-status-title="sandboxStatusTitle"       :sandbox-task-display="sandboxTaskDisplay"       :sandbox-total="sandboxTotal"
      :set-sandbox-state="setSandboxState"       :short-id="shortId"       :show-sandbox-error="showSandboxError"
      :toggle-risk-pop="toggleRiskPop"       v-model:sandbox-search="sandboxSearch"
    />

    <RowMenu
      :attach-to="attachTo"       :busy="busy"       :close-row-menu="closeRowMenu"
      :delete-provider="deleteProvider"       :disable-worker="disableWorker"       :enable-worker="enableWorker"
      :open-edit-provider="openEditProvider"       :open-sandboxes="openSandboxes"       :open-worker-sandboxes="openWorkerSandboxes"
      :provider-action-ready="providerActionReady"       :provider-action-tip="providerActionTip"       :provider-of-worker="providerOfWorker"
      :reissue="reissue"       :reset-device="resetDevice"       :revoke-worker="revokeWorker"
      :row-menu="rowMenu"       :set-row-menu-el="setRowMenuEl"       :worker-busy="workerBusy"
      :worker-locked="workerLocked"
    />
    <RiskPopover
      :risk-pop="riskPop"
    />
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import AGModal from '../components/ui/AGModal.vue'
import AGButton from '../components/ui/AGButton.vue'
import ProviderTable from './components/ProviderTable.vue'
import WorkerTable from './components/WorkerTable.vue'
import OverviewLanding from './components/AdminGlobalWorkers/OverviewLanding.vue'
import ProviderList from './components/AdminGlobalWorkers/ProviderList.vue'
import ProviderForm from './components/AdminGlobalWorkers/ProviderForm.vue'
import ProviderDetail from './components/AdminGlobalWorkers/ProviderDetail.vue'
import ProviderOverview from './components/AdminGlobalWorkers/ProviderOverview.vue'
import TemplatePanel from './components/AdminGlobalWorkers/TemplatePanel.vue'
import WorkerList from './components/AdminGlobalWorkers/WorkerList.vue'
import WorkerForm from './components/AdminGlobalWorkers/WorkerForm.vue'
import SandboxPanel from './components/AdminGlobalWorkers/SandboxPanel.vue'
import CommandModal from './components/AdminGlobalWorkers/CommandModal.vue'
import RowMenu from './components/AdminGlobalWorkers/RowMenu.vue'
import RiskPopover from './components/AdminGlobalWorkers/RiskPopover.vue'
import { useGlobalWorkersApi } from '../composables/useGlobalWorkersApi.js'
import { useGlobalWorkersState } from '../composables/useGlobalWorkersState.js'
import { useGlobalWorkersData } from '../composables/useGlobalWorkersData.js'
import { useGlobalWorkersActions } from '../composables/useGlobalWorkersActions.js'
import { createGlobalWorkersDisplay } from './components/AdminGlobalWorkers/display.js'
import { useI18n } from '../composables/useI18n.js'
import { reloginAdmin } from '../composables/useAdminApi.js'

// Global Workers 页面 = tab 容器 + 组合：列表状态在 useGlobalWorkersState，
// 模板/沙箱/轮询在 useGlobalWorkersData，写动作/确认层在 useGlobalWorkersActions，
// 只读推导在 createGlobalWorkersDisplay；页面只保留路由/选中态与 tab 切换。
// 文案统一走 shell 语言包 admin.global_workers.*：命名空间交给 useI18n，模板与
// 子组件继续用短键，由 composable 接管 grape:langchange 后的重渲染。
const { t } = useI18n('admin.global_workers')
const tr = (key, params) => t(key, params)

const tab = ref('providers')
const pview = ref('list')
const detailTab = ref('overview')
const wview = ref('list')
const helpOpen = ref('')
const selected = ref(null)
const sandboxProvider = ref(null)
const sandboxWorker = ref(null)
const sandboxBack = ref('list')
const sandboxOpen = computed(() => pview.value === 'sandboxes' || wview.value === 'sandboxes')
// Provider 详情：/templates 直链固定显示 Templates，其余由 detailTab 决定。
const activeDetailTab = computed(() => pview.value === 'templates' ? 'templates' : detailTab.value)

// ---- 列表 / API / 分页状态（composables） ---------------------------------
const { api, humanizeErrorText, endpoints } = useGlobalWorkersApi({ tr })
let actionsRef = null
const {
  providers, workers, loading, error, loadError, authError, pageSize, providerPage, workerPage, providerPages,
  workerPages, pagedProviders, pagedWorkers, filteredProviders, filteredWorkers,
  providerFilters, workerFilters, searchInput, appliedQ, providerPlatformFilter,
  providerStatusFilter, providerQuerying, workerSearch, appliedWorkerQ, workerPlatform,
  workerStatusFilter, workerQuerying, boundWorkers,
  load, refresh: refreshProviders, resetListPages,
  clearProviderFilters, clearWorkerFilters, applySearch, applyWorkerSearch,
  providerWorkerCount,
} = useGlobalWorkersState({
  api,
  endpoints,
  tr,
  selected,
  sandboxProvider,
  onSearchMiss: () => { selected.value = null; if (actionsRef) actionsRef.clearScanTimer() },
})

// Overview 只做聚合展示；counts 全部来自已加载的列表，不额外发请求。
const onlineWorkers = computed(() =>
  workers.value.filter((w) => String((w && w.status) || '') === 'active'),
)

// ---- 只读推导（display）---------------------------------------------------
const display = createGlobalWorkersDisplay({ tr, selected, sandboxProvider, providers, workers })
const {
  shortId, providerLabel, extraOf, proxyLabel, sandboxDomainLabel, findProvider, findWorker,
  providerIdOf, providerOfWorker,
  validationChipVisible, validationState, validationLabel, validationTitle,
  executorTitle, executorState, executorLabel, executorCount, executorMetricLabel,
  executorBlockedReason, executorAlertTone, executorAlertTitle, executorAlertBody,
  llmChipVisible, llmState, llmLabel, llmTitle,
  effectiveState, effectiveLabel, effectiveTitle,
  workerCapabilitySummary, workerCapabilityItems, capabilityItemTitle, capabilityName,
  capabilityTitle, workerCapabilityStatus, workerCapabilityLabel,
  workerVersionTitle, workerVersionLabel, workerVersionBuild, workerVersionStale,
  workerVersionStaleTip, expectedWorkerVersion,
  workerStatusView, workerStatusTone, workerStatusLabel, workerStatusBadge, workerStatusTip,
  credStatusLabel, providerActionReady, providerActionTip,
  sandboxStateLabel, isSandboxResidual, isTerminalSandbox, sandboxStateClass,
  sandboxStatusTitle, sandboxTaskDisplay, showSandboxError, reviewLabel,
  templateUnavailable, probeExecutorReady, probeBlockedTip,
} = display

// ---- 数据层（模板 / 沙箱 / 执行器刷新）------------------------------------
const data = useGlobalWorkersData({
  api, tr, error, pageSize, selected, sandboxProvider, pview, refreshProviders, display, authError,
})
const {
  templates, templatesError, templatePage, templateSearch, appliedTemplateQ,
  templatesLoading, templateQuerying, engineDrafts, filteredTemplates, templatePages,
  legacyTemplateCount, pagedTemplates,
  sandboxStateFilter, sandboxSearch, sandboxAppliedQ, sandboxRows, sandboxTotal,
  sandboxCounts, sandboxPage, sandboxPageSize, sandboxLoading, sandboxQuerying,
  sandboxError, sandboxPages, sandboxGrandTotal, sandboxStats,
  loadTemplates, retryTemplates, applyTemplateSearch, clearTemplateSearch,
  engineName, engineChoices, loadSandboxes, ensureExecutorRefresh, clearExecutorRefresh,
} = data

// ---- 动作层（写动作 / 扫描探测轮询 / 确认层 / 行菜单）---------------------
const actions = useGlobalWorkersActions({
  api, tr, humanizeErrorText, error, load, refreshProviders, providerWorkerCount,
  pview, wview, tab, selected, sandboxProvider, sandboxWorker, sandboxBack,
  providers, workers, enterWorkersContext, data, display, authError,
})
actionsRef = actions
data.setProbePollingEnsurer(actions.ensureProbePolling)
// 登录失效后收掉 15s 执行器刷新定时器，避免空转（refresh 里虽会提前 return，但没必要继续定时）。
watch(authError, (v) => { if (v) clearExecutorRefresh() })
const {
  busy, copied, copiedField, editForm, pform, platforms, loadPlatforms, showApiKey, canCreateProvider,
  wform, createProviderOptions, wEdit, workerEditTarget,
  rowMenu, rowMenuEl, riskPop, confirmDlg, jobId, job,
  scanActive, scanPartial, notice, installResult,
  toggleRowMenu, positionRowMenu, onViewportResize, closeRowMenu,
  onProviderRowMenu, onWorkerRowMenu, onRowDocClick,
  closeRiskPop, toggleRiskPop, onRiskDocClick, onRiskEsc,
  askConfirm, answerConfirm, rowLocked, isBusy, workerLocked, workerBusy,
  closeCommand, setNotice, onPlatformChange, copy,
  openEditWorker, saveWorkerEdit, openCreateWorker, onWorkerPlatformChange,
  resetProviderForm, inferCubeProxy, openCreateProvider, openEditProvider,
  saveProviderEdit, deleteProvider, createProvider, attachWorker,
  reissue, disableWorker, resetDevice, revokeWorker, enableWorker,
  clearScanTimer, clearProbePolling, probeJobActive, probeJobLabel, probeJobError,
  probeJobTitle, scanStatusLabel, scanStatusText, scan, probe, publishTitle,
  publish, disableTemplate, deleteTitle, deleteTemplate, cleanupMissing,
} = actions

// 表格展示组件的纯展示辅助函数（不新增状态，只收敛调用点）。
const gwTableHelpers = {
  shortId,
  validationChipVisible, validationState, validationLabel, validationTitle,
  executorTitle, executorState, executorLabel, executorCount,
  llmChipVisible, llmState, llmLabel, llmTitle,
}
const gwWorkerTableHelpers = {
  validationChipVisible, validationState, validationLabel, validationTitle,
  effectiveState, effectiveLabel, effectiveTitle,
  // 能力：摘要 + 仅异常项；名称一律业务语言（不出现 job_type）。
  workerCapabilitySummary, workerCapabilityItems, capabilityItemTitle, capabilityName, capabilityTitle,
  workerCapabilityStatus, workerCapabilityLabel,
  // 版本：可读构建短标识；落后基线时给只读“有新版本”提示。
  workerVersionTitle, workerVersionLabel, workerVersionBuild, workerVersionStale,
  workerVersionStaleTip, expectedWorkerVersion,
  // 状态：单一主状态 + 原因 + 最多一枚副徽标；维度明细只在 tooltip。
  workerStatusView, workerStatusTone, workerStatusLabel, workerStatusBadge, workerStatusTip,
  credStatusLabel, providerLabel, workerLocked,
}

function selectProvider(p) { selected.value = p; jobId.value = ''; job.value = null; templatePage.value = 1; templateSearch.value = ''; appliedTemplateQ.value = ''; clearScanTimer(); clearProbePolling(); pview.value = 'templates'; ensureExecutorRefresh(); refreshProviders(); loadTemplates() }

function openProviderDetail(p) {
  selected.value = p
  jobId.value = ''
  job.value = null
  templatePage.value = 1
  templateSearch.value = ''
  appliedTemplateQ.value = ''
  clearScanTimer()
  clearProbePolling()
  clearExecutorRefresh()
  detailTab.value = 'overview'
  pview.value = 'detail'
  loadTemplates()
  refreshProviders()
}

function setDetailTab(next) {
  detailTab.value = next
  if (next === 'templates') {
    pview.value = 'templates'
    ensureExecutorRefresh()
    refreshProviders()
    loadTemplates()
  } else {
    pview.value = 'detail'
    clearExecutorRefresh()
  }
}

function backToProviderList() {
  pview.value = 'list'
  clearExecutorRefresh()
}

function backToDetail() {
  pview.value = 'detail'
  clearExecutorRefresh()
}

function attachTo(p) { wform.platform = p.platform || ''; wform.name = ''; wform.provider_id = p.provider_id; switchTab('workers'); wview.value = 'create' }

function toggleHelp(key) { helpOpen.value = helpOpen.value === key ? '' : key }

function resetPages() { resetListPages(); templatePage.value = 1 }

function enterWorkersContext() {
  if (tab.value === 'workers') return
  tab.value = 'workers'
  pview.value = 'list'
  detailTab.value = 'overview'
  error.value = ''
  clearScanTimer()
  clearProbePolling()
  clearExecutorRefresh()
}

async function openSandboxes(p) {
  if (!providerActionReady(p)) { setNotice('error', providerActionTip(p)); return }
  sandboxWorker.value = null
  sandboxBack.value = pview.value === 'templates' ? 'templates' : (pview.value === 'detail' ? 'detail' : 'list')
  sandboxProvider.value = p
  sandboxPage.value = 1
  sandboxStateFilter.value = ''
  sandboxSearch.value = ''
  sandboxAppliedQ.value = ''
  sandboxError.value = ''
  pview.value = 'sandboxes'
  await loadSandboxes()
}

function openWorkerSandboxes(w) {
  enterWorkersContext()
  const p = findProvider(w.provider_id)
  if (!p) { wview.value = 'list'; return }
  if (!providerActionReady(p)) { setNotice('error', providerActionTip(p)); return }
  sandboxProvider.value = p
  sandboxWorker.value = w
  sandboxBack.value = 'workers'
  sandboxPage.value = 1
  sandboxStateFilter.value = ''
  sandboxSearch.value = ''
  sandboxAppliedQ.value = ''
  sandboxError.value = ''
  wview.value = 'sandboxes'
  loadSandboxes()
}

function backFromSandboxes() {
  sandboxWorker.value = null
  if (sandboxBack.value === 'templates') pview.value = 'templates'
  else if (sandboxBack.value === 'detail') backToDetail()
  else if (sandboxBack.value === 'workers') wview.value = 'list'
  else pview.value = 'list'
}

async function observeSandboxes() {
  const pid = sandboxProvider.value && sandboxProvider.value.provider_id
  if (!pid) return
  if (!providerActionReady(sandboxProvider.value)) {
    const _tip = providerActionTip(sandboxProvider.value)
    sandboxError.value = _tip
    setNotice('error', _tip)
    return
  }
  try {
    await api(`/global-workers/${pid}/sandboxes/observe`, { method: 'POST', body: {} })
    setTimeout(loadSandboxes, 2500)
  } catch (e) {
    sandboxError.value = (e && e.message) || String(e)
  }
}

async function applySandboxSearch() {
  if (sandboxLoading.value || sandboxQuerying.value) return
  sandboxQuerying.value = true
  sandboxAppliedQ.value = (sandboxSearch.value || '').trim()
  sandboxPage.value = 1
  // Give the loading state a guaranteed paint window; a fast local API can
  // otherwise resolve before Vue paints, making the button look inert.
  const minVisible = new Promise((resolve) => setTimeout(resolve, 220))
  try { await Promise.all([loadSandboxes(), minVisible]) } finally { sandboxQuerying.value = false }
}

function clearSandboxSearch() {
  sandboxSearch.value = ''
  sandboxAppliedQ.value = ''
  sandboxPage.value = 1
  loadSandboxes()
}

function retryList() { return load() }

function switchTab(next) {
  tab.value = next
  pview.value = 'list'
  wview.value = 'list'
  error.value = ''
  clearScanTimer()
  clearProbePolling()
  resetPages()
}

function goProviderList() { pview.value = 'list' }
function goWorkerList() { wview.value = 'list' }
function toggleApiKey() { showApiKey.value = !showApiKey.value }
function closeScan() { job.value = null; jobId.value = '' }
function setRowMenuEl(el) { rowMenuEl.value = el }
function setSandboxState(key) {
  sandboxStateFilter.value = key
  sandboxPage.value = 1
  loadSandboxes()
}
function prevSandboxPage() { sandboxPage.value -= 1; loadSandboxes() }
function nextSandboxPage() { sandboxPage.value += 1; loadSandboxes() }


// ---- URL 路由镜像（行为与拆分前一致）--------------------------------------
const GW_BASE = '/admin/global-workers'
let routeApplying = false
function routeKey(value) { return encodeURIComponent(String(value || '')) }
function providerKey(p) { return routeKey((p && (p.provider_id || p.name)) || '') }
function workerKey(w) {
  const id = w && w.credential_id
  const key = (id !== undefined && id !== null && id !== '') ? id : (w && w.name)
  return routeKey(key || '')
}
function currentGwPath() {
  const path = GW_BASE
  if (pview.value === 'overview') return path
  if (tab.value === 'workers') {
    if (wview.value === 'sandboxes' && sandboxWorker.value) return path + '/workers/' + workerKey(sandboxWorker.value) + '/sandboxes'
    if (wview.value === 'edit' && wEdit.credential_id) { const _w = findWorker(wEdit.credential_id); return path + '/workers/' + workerKey(_w || { name: wEdit.name, credential_id: wEdit.credential_id }) + '/edit' }
    if (wview.value === 'create') return path + '/workers/new'
    return path + '/workers'
  }
  if (pview.value === 'edit' && editForm.provider_id) { const _p = findProvider(editForm.provider_id); return path + '/providers/' + providerKey(_p || { name: editForm.name, provider_id: editForm.provider_id }) + '/edit' }
  if (pview.value === 'create') return path + '/providers/new'
  if (pview.value === 'templates' && selected.value) return path + '/providers/' + providerKey(selected.value) + '/templates'
  if (pview.value === 'detail' && selected.value) {
    const base = path + '/providers/' + providerKey(selected.value)
    return detailTab.value === 'workers' ? base + '/workers' : base
  }
  if (pview.value === 'sandboxes' && sandboxProvider.value) return path + '/providers/' + providerKey(sandboxProvider.value) + '/sandboxes'
  return path + '/providers'
}
function syncUrl() {
  if (routeApplying) return
  const path = currentGwPath()
  if (globalThis.location.pathname !== path) globalThis.history.pushState({}, '', path)
}
watch(() => [tab.value, pview.value, detailTab.value, wview.value, editForm.provider_id,
  selected.value ? selected.value.provider_id : '',
  sandboxProvider.value ? sandboxProvider.value.provider_id : '',
  sandboxWorker.value ? sandboxWorker.value.credential_id : '',
  wEdit.credential_id].join('|'), syncUrl)
function replaceCanonicalUrl() {
  if (routeApplying) return
  const path = currentGwPath()
  if (globalThis.location.pathname !== path) globalThis.history.replaceState({}, '', path)
}
function applyRoute() {
  const path = globalThis.location.pathname || ''
  if (!path.startsWith(GW_BASE)) return
  const seg = path.slice(GW_BASE.length).split('/').filter(Boolean).map(x => {
    try { return decodeURIComponent(x) } catch { return x }
  })
  routeApplying = true
  try {
    error.value = ''
    templatesError.value = ''
    if (!seg.length) {
      tab.value = 'providers'
      pview.value = 'overview'
      selected.value = null
      sandboxProvider.value = null
    } else {
    tab.value = seg[0] === 'workers' ? 'workers' : 'providers'
    if (tab.value === 'providers') {
      selected.value = null
      sandboxProvider.value = null
      if (seg[1] === 'new') { resetProviderForm(); pview.value = 'create' }
      else if (seg[1] && seg[2] === 'edit') {
        const p = findProvider(seg[1])
        if (p) openEditProvider(p); else pview.value = 'list'
      } else if (seg[1] && seg[2] === 'templates') {
        const p = findProvider(seg[1])
        if (p) { selected.value = p; detailTab.value = 'templates'; pview.value = 'templates'; loadTemplates() } else pview.value = 'list'
      } else if (seg[1] && seg[2] === 'sandboxes') {
        const p = findProvider(seg[1])
        if (p) openSandboxes(p); else pview.value = 'list'
      } else if (seg[1] && seg[2] === 'workers') {
        const p = findProvider(seg[1])
        if (p) { selected.value = p; detailTab.value = 'workers'; pview.value = 'detail'; loadTemplates() } else pview.value = 'list'
      } else if (seg[1]) {
        const p = findProvider(seg[1])
        if (p) { selected.value = p; detailTab.value = 'overview'; pview.value = 'detail'; loadTemplates() } else pview.value = 'list'
      } else { pview.value = 'list' }
    } else {
      if (seg[1] === 'new') openCreateWorker()
      else if (seg[1] && seg[2] === 'sandboxes') {
        const w = findWorker(seg[1])
        if (w) openWorkerSandboxes(w); else wview.value = 'list'
      } else if (seg[1] && seg[2] === 'edit') {
        const w = findWorker(seg[1])
        if (w) openEditWorker(w); else wview.value = 'list'
      } else wview.value = 'list'
    }
    }
  } finally {
    routeApplying = false
  }
  // [G2] 直链/前进后退进入 templates 也要刷新执行器字段；离开时清定时器防泄漏。
  if (pview.value === 'templates' && selected.value) {
    ensureExecutorRefresh()
    refreshProviders()
  } else {
    clearExecutorRefresh()
    // 详情 Overview/Workers 需要最新的 executor 字段；只拉一次，不进 15s 轮询。
    if (pview.value === 'detail' && selected.value) refreshProviders()
  }
  replaceCanonicalUrl()
}

// [G2] 离开 templates（返回列表/编辑/沙箱/切 tab）立即停掉 executor 周期刷新。
watch([pview, tab], ([v]) => { if (v !== 'templates') clearExecutorRefresh() })
onMounted(() => {
  globalThis.addEventListener('popstate', applyRoute)
  document.addEventListener('click', onRowDocClick)
  document.addEventListener('click', onRiskDocClick)
  document.addEventListener('keydown', onRiskEsc)
  globalThis.addEventListener('scroll', closeRowMenu, true)
  globalThis.addEventListener('scroll', closeRiskPop, true)
  globalThis.addEventListener('resize', onViewportResize)
  load().then(applyRoute)
  loadPlatforms()
})
onUnmounted(() => {
  globalThis.removeEventListener('popstate', applyRoute)
  document.removeEventListener('click', onRowDocClick)
  document.removeEventListener('click', onRiskDocClick)
  document.removeEventListener('keydown', onRiskEsc)
  globalThis.removeEventListener('scroll', closeRowMenu, true)
  globalThis.removeEventListener('scroll', closeRiskPop, true)
  globalThis.removeEventListener('resize', onViewportResize)
})
onUnmounted(() => { clearScanTimer(); clearProbePolling(); clearExecutorRefresh() })
</script>

<style>
/* 共享布局/原子样式：页面级非 scoped，供所有 tab 子组件共用（仅 .gw* 命名空间）。 */
@import './components/AdminGlobalWorkers/global-workers.css';
</style>

<style scoped>
:global(:root) {
  --gw-line: var(--b, #d2d2d7);
  --gw-line2: var(--hairline, #f0f1f4);
  --gw-ink: var(--t, #1d1d1f);
  --gw-muted: var(--t2, #6e6e73);
  --gw-muted2: var(--t3, #86868b);
  --gw-blue: var(--a, #0071e3);
  --gw-bg: var(--bg, #f5f5f7);
  --gw-surface: var(--c, #fff);
  /* P1-6：浅色主题下健康绿文字必须达到 AA。原来的 #34c759 在白/浅绿底上只有
     1.9–2.3:1；#15803d 在 #fff / #f4fbf6 / #eaf7ee / #dcfce7 上均 ≥4.5:1。 */
  --gw-green: #15803d;
  --gw-amber: #b45309;
  --gw-red: var(--r, #ff3b30);
  --gw-soft: #f8fafc;
  --gw-soft-2: #f1f5f9;
  --gw-soft-hover: #f8fbff;
  --gw-soft-footer: #fbfdff;
  --gw-line-3: #e2e8f0;
  --gw-line-4: #dbe3ec;
  --gw-line-5: #eef2f7;
  --gw-line-6: #e6edf5;
  --gw-line-7: #d7dee8;
  --gw-line-8: #cfd8e3;
  --gw-line-9: #cbd5e1;
  --gw-line-10: #e5e7eb;
  --gw-strong: #0f172a;
  --gw-strong-2: #1f2937;
  --gw-ink-2: #334155;
  --gw-ink-3: #374151;
  --gw-ink-4: #475569;
  --gw-muted-2: #64748b;
  --gw-faint: #94a3b8;
  --gw-faint-2: #9ca3af;
  --gw-blue-2: #0b5cad;
  --gw-blue-3: #0058b0;
  --gw-blue-4: #075985;
  --gw-link: #2563eb;
  --gw-link-2: #1d4ed8;
  --gw-blue-bg: #eff6ff;
  --gw-blue-bg-2: #eaf3ff;
  --gw-blue-bg-3: #f0f6ff;
  --gw-blue-bg-4: #dbeafe;
  --gw-blue-bg-5: #e0f2fe;
  --gw-blue-line: #bfdbfe;
  --gw-blue-line-2: #93c5fd;
  --gw-indigo-bg: #eef2ff;
  --gw-indigo-line: #dbe4ff;
  --gw-indigo-fg: #3b5bdb;
  --gw-indigo-bg-2: #e0e7ff;
  --gw-indigo-fg-2: #3730a3;
  --gw-purple-bg: #f3e8ff;
  --gw-purple-fg: #6b21a8;
  --gw-bad-bg: #fef2f2;
  --gw-bad-bg-2: #fff1f0;
  --gw-bad-bg-3: #fee2e2;
  --gw-bad-line: #fecaca;
  --gw-bad-line-2: #fca5a5;
  --gw-bad-fg: #991b1b;
  --gw-bad-fg-2: #b91c1c;
  --gw-bad-fg-3: #dc2626;
  --gw-warn-bg: #fef3c7;
  --gw-warn-bg-2: #fef9c3;
  --gw-warn-bg-3: #fffbeb;
  --gw-warn-bg-4: #fff7e6;
  --gw-warn-bg-5: #fff7ed;
  --gw-warn-bg-6: #ffedd5;
  --gw-warn-line: #fde68a;
  --gw-warn-line-2: #fed7aa;
  --gw-warn-accent: #f59e0b;
  --gw-warn-accent-2: #fbbf24;
  --gw-warn-fg: #92400e;
  --gw-warn-fg-2: #a16207;
  --gw-warn-fg-4: #78350f;
  --gw-warn-fg-5: #9a3412;
  --gw-ok-bg: #ecfdf5;
  --gw-ok-bg-2: #dcfce7;
  --gw-ok-bg-3: #eaf7ee;
  --gw-ok-bg-4: #f4fbf6;
  --gw-ok-line: #a7f3d0;
  --gw-ok-line-2: #c7ebd1;
  --gw-ok-accent: #10b981;
  --gw-ok-fg: #047857;
  --gw-ok-fg-2: #166534;
  --gw-ok-fg-3: #15803d;
  /* AG* 共享组件（AGModal / AGButton）令牌桥接：admin.html 只加载 global tokens.css，
     不加载主壳的 bridge.css，而组件样式引用的是新引擎令牌名。这里映射到本页既有
     --gw-* / 主题令牌，颜色不落新字面量；深色档随 :root[data-theme-mode] 一起翻转。 */
  --c-text: var(--gw-ink);
  --c-text-2: var(--gw-muted);
  --c-text-3: var(--gw-muted2);
  --c-accent: var(--gw-blue);
  --c-danger: var(--gw-red);
  --c-success: var(--gw-green);
  --glass-bg-strong: var(--glass-strong, var(--gw-surface));
  --r-card: 14px;
  --r-pill: 999px;
  --r-control: 10px;
  --s-1: 4px;
  --s-2: 8px;
  --s-3: 12px;
  --s-4: 16px;
  --s-5: 24px;
  --s-6: 32px;
  --s-7: 48px;
  --f-caption: 12px;
  --f-body: 14px;
  --f-head-3: 16px;
  --f-head-2: 20px;
  --f-head-1: 28px;
  --f-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans SC", sans-serif;
  --shadow-2: var(--sh);
  --btn-outline: var(--gw-line-3);
}
</style>
