<template>
        <section class="gw-card">
          <div class="gw-head">
            <h3>{{ tr('provider_list') }}</h3>
          </div>
          <div class="gw-toolbar">
            <input v-model.trim="searchInput" class="ipt gw-search" :placeholder="tr('search_provider')"
                   @keyup.enter="applySearch" />
            <select v-model="providerPlatformFilter" class="ipt gw-platform-filter">
              <option value="">{{ tr('all_platforms') }}</option>
              <option v-for="p in platforms" :key="p.platform" :value="p.platform">{{ p.display_name || p.platform }}</option>
            </select>
            <select v-model="providerStatusFilter" class="ipt gw-status-filter">
              <option value="">{{ tr('all_status') }}</option>
              <option value="enabled">{{ tr('enabled') }}</option>
              <option value="disabled">{{ tr('disabled') }}</option>
              <option value="missing">{{ tr('credential_missing_filter') }}</option>
            </select>
            <button class="btn btn-o btn-sm" :disabled="providerQuerying" :title="providerQuerying ? tr('querying') : ''" @click="applySearch"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-search"/></svg>{{ tr('query') }}</button>
            <button class="btn btn-o btn-sm" @click="openCreateProvider"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-plus"/></svg>{{ tr('create_provider') }}</button>
          </div>
          <!-- 已选条件：文本搜索也算一条（否则只有搜索时既没有 chip 也没有「全部清除」入口）。 -->
          <div v-if="providerFilters.length || appliedQ" class="gw-active-filters" data-testid="provider-active-filters">
            <span>{{ tr('filter_selected') }}</span>
            <span v-for="f in providerFilters" :key="f.key" class="gw-filter-chip">{{ f.label }}</span>
            <span v-if="appliedQ" class="gw-filter-chip">{{ tr('filter_search_chip', { q: appliedQ }) }}</span>
            <button class="gw-clear-filters" @click="clearProviderFilters">{{ tr('clear_all') }}</button>
          </div>
          <div v-if="loadError && !loading && !authError" class="gw-error-state" role="alert" data-testid="providers-error">
            <b>{{ tr('list_error_title') }}</b>
            <p>{{ loadError }}</p>
            <button class="btn btn-o btn-sm" @click="retryList">{{ tr('retry') }}</button>
          </div>
          <div v-else class="gw-list-wrap">
          <div v-if="loading || providerQuerying" class="gw-list-mask" role="status" aria-live="polite"><span class="gw-loader"></span>{{ tr('querying') }}</div>
          <ProviderTable
            :tr="tr"
            :rows="pagedProviders"
            :selected-id="selected ? String(selected.provider_id) : ''"
            :helpers="gwTableHelpers"
            @open-detail="openProviderDetail"
            @select="selectProvider"
            @toggle-menu="onProviderRowMenu"
          />
          <div v-if="filteredProviders.length" class="gw-pager">
            <span class="gw-pager-info">{{ tr('total', { n: filteredProviders.length }) }}</span>
            <div class="gw-pager-btns">
              <button class="gw-pager-btn" :aria-label="tr('prev_page')" :disabled="providerPage <= 1" @click="providerPage--">‹</button>
              <span class="gw-pager-label">{{ providerPage }} / {{ providerPages }}</span>
              <button class="gw-pager-btn" :aria-label="tr('next_page')" :disabled="providerPage >= providerPages" @click="providerPage++">›</button>
            </div>
          </div>
          </div>
          <div v-if="!loadError && !authError && !loading && !filteredProviders.length" class="gw-empty">
            <b>{{ tr((appliedQ || providerFilters.length) ? 'empty_provider_filter' : 'empty_provider') }}</b>
            <p>{{ tr((appliedQ || providerFilters.length) ? 'empty_provider_filter_hint' : 'empty_provider_hint') }}</p>
          </div>
        </section>
</template>

<script setup>
import ProviderTable from '../ProviderTable.vue'
defineProps([
  'appliedQ',
  'applySearch',
  'authError',
  'clearProviderFilters',
  'filteredProviders',
  'gwTableHelpers',
  'loadError',
  'loading',
  'onProviderRowMenu',
  'openCreateProvider',
  'openProviderDetail',
  'pagedProviders',
  'platforms',
  'providerFilters',
  'providerPage',
  'providerPages',
  'providerQuerying',
  'retryList',
  'selectProvider',
  'selected',
])
const searchInput = defineModel('searchInput')
const providerPlatformFilter = defineModel('providerPlatformFilter')
const providerStatusFilter = defineModel('providerStatusFilter')
// 文案仍走 admin.global_workers 命名空间：组件内自取短键 tr()，
// 语言切换由 useI18n 统一驱动，不复制页面语言状态。
import { useI18n } from '../../../composables/useI18n.js'
const { t } = useI18n('admin.global_workers')
const tr = (key, params) => t(key, params)
</script>
