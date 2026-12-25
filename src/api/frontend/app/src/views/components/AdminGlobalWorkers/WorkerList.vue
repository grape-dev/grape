<template>
        <section class="gw-card gw-workers-page">
          <div class="gw-head">
            <h3>{{ tr('worker_list') }}</h3>
          </div>
          <div class="gw-toolbar">
            <select v-model="workerPlatform" class="ipt gw-platform-filter">
              <option value="">{{ tr('all_platforms') }}</option>
              <option value="cubesandbox">CubeSandbox</option>
              <option value="devbox">DevBox</option>
            </select>
            <select v-model="workerStatusFilter" class="ipt gw-status-filter">
              <option value="">{{ tr('all_status') }}</option>
              <option value="active">{{ tr('cred_active') }}</option>
              <option value="disabled">{{ tr('cred_disabled') }}</option>
            </select>
            <input v-model.trim="workerSearch" class="ipt gw-search"
                   :placeholder="tr('search_worker')" @keyup.enter="applyWorkerSearch" />
            <button class="btn btn-o btn-sm" :disabled="workerQuerying" :title="workerQuerying ? tr('querying') : ''" @click="applyWorkerSearch"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-search"/></svg>{{ tr('query') }}</button>
            <button class="btn btn-o btn-sm" @click="openCreateWorker"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-plug"/></svg>{{ tr('attach_worker') }}</button>
          </div>
          <div v-if="workerFilters.length || appliedWorkerQ" class="gw-active-filters" data-testid="worker-active-filters">
            <span>{{ tr('filter_selected') }}</span>
            <span v-for="f in workerFilters" :key="f.key" class="gw-filter-chip">{{ f.label }}</span>
            <span v-if="appliedWorkerQ" class="gw-filter-chip">{{ tr('filter_search_chip', { q: appliedWorkerQ }) }}</span>
            <button class="gw-clear-filters" @click="clearWorkerFilters">{{ tr('clear_all') }}</button>
          </div>
          <div v-if="loadError && !loading && !authError" class="gw-error-state" role="alert" data-testid="workers-error">
            <b>{{ tr('list_error_title') }}</b>
            <p>{{ loadError }}</p>
            <button class="btn btn-o btn-sm" @click="retryList">{{ tr('retry') }}</button>
          </div>
          <div v-else class="gw-list-wrap">
          <div v-if="loading || workerQuerying" class="gw-list-mask"><span class="gw-loader"></span>{{ tr('querying') }}</div>
          <WorkerTable
            :tr="tr"
            mode="list"
            :helpers="gwWorkerTableHelpers"
            :rows="pagedWorkers"
            :busy="busy"
            @edit="openEditWorker"
            @toggle-menu="onWorkerRowMenu"
          />
          <div v-if="filteredWorkers.length" class="gw-pager">
            <span class="gw-pager-info">{{ tr('total', { n: filteredWorkers.length }) }}</span>
            <div class="gw-pager-btns">
              <button class="gw-pager-btn" :aria-label="tr('prev_page')" :disabled="workerPage <= 1" @click="workerPage--">‹</button>
              <span class="gw-pager-label">{{ workerPage }} / {{ workerPages }}</span>
              <button class="gw-pager-btn" :aria-label="tr('next_page')" :disabled="workerPage >= workerPages" @click="workerPage++">›</button>
            </div>
          </div>
          </div>
          <div v-if="!loadError && !authError && !loading && !filteredWorkers.length" class="gw-empty">
            <b>{{ tr((appliedWorkerQ || workerFilters.length) ? 'empty_worker_filter' : 'empty_worker') }}</b>
            <p>{{ tr((appliedWorkerQ || workerFilters.length) ? 'empty_worker_filter_hint' : 'empty_worker_hint') }}</p>
          </div>
        </section>
</template>

<script setup>
import WorkerTable from '../WorkerTable.vue'
defineProps([
  'appliedWorkerQ',
  'applyWorkerSearch',
  'authError',
  'busy',
  'clearWorkerFilters',
  'filteredWorkers',
  'gwWorkerTableHelpers',
  'loadError',
  'loading',
  'onWorkerRowMenu',
  'openCreateWorker',
  'openEditWorker',
  'pagedWorkers',
  'retryList',
  'workerFilters',
  'workerPage',
  'workerPages',
  'workerQuerying',
])
const workerPlatform = defineModel('workerPlatform')
const workerStatusFilter = defineModel('workerStatusFilter')
const workerSearch = defineModel('workerSearch')
import { useI18n } from '../../../composables/useI18n.js'
const { t } = useI18n('admin.global_workers')
const tr = (key, params) => t(key, params)
</script>

<style scoped>
.gw-workers-page{padding:20px 24px 8px;border:1px solid var(--gw-line-5);border-radius:16px;box-shadow:0 10px 30px rgba(15,23,42,.045)}
</style>
