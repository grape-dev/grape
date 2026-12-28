<template>
  <div class="project-page">
    <TinyLoadingTip v-if="!loaded" :text="t('templates.loading')" />
    <template v-else-if="error">
      <div class="error">{{ t('templates.load_failed', { msg: error }) }}</div>
    </template>
    <template v-else-if="categories.length === 0">
      <div class="lobby-empty tv-empty">
        <div class="lobby-empty-ic">📦</div>
        <h3>{{ t('templates.no_templates_title') }}</h3>
        <p>{{ t('templates.no_templates_desc') }}</p>
      </div>
    </template>
    <template v-else>
      <div class="tmpl-search-wide">
        <h2>{{ t('templates.gallery_title') }}</h2>
        <div class="tmpl-search-bar-inline">
          <label class="tmpl-search-field">
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <circle cx="11" cy="11" r="7" />
              <path d="M21 21l-4.3-4.3" />
            </svg>
            <input
              v-model="searchInput"
              type="text"
              :placeholder="t('templates.search_placeholder')"
              @keydown.enter="doSearch"
            />
          </label>
          <button @click="doSearch">{{ t('templates.search_btn') }}</button>
        </div>
      </div>
      <div class="template-layout">
        <div class="template-layout-main">
          <div class="tmpl-tabs">
            <button
              v-for="(x, i) in categories"
              :key="x.id"
              class="tmpl-tab"
              :class="{ 'tmpl-tab-act': i === activeCat, 'tmpl-tab-fav': x.id === '_fav' }"
              :title="catName(x.name)"
              @click="switchCat(i)"
            >
              <span class="tmpl-tab-name">{{ catName(x.name) }}</span>
              <span class="tmpl-tab-cnt">{{ (x.templates || []).length }}</span>
            </button>
          </div>
          <div class="template-list">
            <div
              v-for="tp in pageTemplates"
              :key="tp.id"
              class="template-card-item"
              @click="openCreate(tp)"
            >
              <span class="template-card-item-ic">{{ tp.icon || '📦' }}</span>
              <div class="template-card-item-info">
                <div class="template-card-item-name">
                  <span class="template-card-item-title" :title="tp.name || ''">{{
                    tp.name || tp.id || ''
                  }}</span>
                  <span v-if="platformLabel(tp)" class="tg tg-d tmpl-platform-tag">{{
                    platformLabel(tp)
                  }}</span>
                  <span
                    class="tmpl-fav-btn"
                    :class="{ 'tmpl-fav-act': isFav(tp.id) }"
                    @click.stop="toggleFav(tp.id)"
                    >{{ isFav(tp.id) ? '★' : '☆' }}</span
                  >
                </div>
                <div class="template-card-item-cat">
                  {{ catName(tp._cat_name || activeCategory.name || '') }}
                </div>
                <div
                  class="template-card-item-desc"
                  :title="tp.description || t('templates.no_description')"
                >
                  {{ tp.description || t('templates.no_description') }}
                </div>
                <div
                  v-if="tp.recommend_reason"
                  class="template-card-item-reason"
                  :title="tp.recommend_reason"
                >
                  💡 {{ tp.recommend_reason }}
                </div>
              </div>
              <div class="template-card-item-act">
                <button class="template-card-item-btn" @click.stop="openCreate(tp)">
                  {{ t('templates.create_from_template_arrow') }}
                </button>
              </div>
            </div>
          </div>
          <div
            v-if="pagerVisible"
            class="tiny-pager tiny-pager__number"
            role="navigation"
            :aria-label="t('tasks.pager.nav')"
          >
            <div class="tiny-pager__group tiny-pager__pull-left">
              <div class="tiny-pager__total">
                <span>{{ t('tasks.pager.total') }}</span>
                <span class="tiny-pager__total-num">{{ pagerTotal }}</span>
              </div>
            </div>
            <div class="tiny-pager__group tiny-pager__sizes">
              <select
                class="tiny-pager__size-select"
                :value="pageSize"
                :aria-label="t('tasks.pager.size')"
                :title="t('tasks.pager.size')"
                @change="onPageSizeChange"
              >
                <option v-for="s in PAGE_SIZES" :key="s" :value="s">{{ s }}</option>
              </select>
            </div>
            <button
              type="button"
              class="tiny-pager__btn-prev"
              :title="t('tasks.pager.prev')"
              :aria-label="t('tasks.pager.prev')"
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
                    :aria-label="t('tasks.pager.page_label', { page: pn })"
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
              :title="t('tasks.pager.next')"
              :aria-label="t('tasks.pager.next')"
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
                <span class="tiny-pager__goto-text">{{ t('tasks.pager.goto') }}</span>
                <input
                  v-model="gotoDraft"
                  type="text"
                  inputmode="numeric"
                  :aria-label="t('tasks.pager.goto_page')"
                  @change="applyGoto"
                  @keydown.enter.prevent="applyGoto"
                />
                <span class="tiny-pager__goto-text tiny-pager__goto-text-sufix">{{
                  t('tasks.pager.unit')
                }}</span>
              </div>
            </div>
          </div>
        </div>
        <div class="template-layout-side">
          <div class="feat-single">
            <div class="feat-single-h">{{ t('templates.featured_title') }}</div>
            <div class="feat-single-body">
              <div
                v-for="(x, si) in featuredCats"
                :key="x.id"
                class="feat-item"
                @click="onFeaturedClick(si)"
              >
                <template v-if="x.templates && x.templates.length > 0">
                  <span class="feat-item-ic" v-html="sideIcon(x)"></span>
                  <div class="feat-item-info">
                    <span class="feat-item-name">{{
                      x.templates[0].name || x.templates[0].display_name || x.templates[0].id || ''
                    }}</span>
                    <span class="feat-item-cat">{{ catName(x.name) }}</span>
                  </div>
                </template>
                <template v-else>
                  <span class="feat-item-ic" v-html="sideIcon(x)"></span>
                  <div class="feat-item-info">
                    <span class="feat-item-name" style="color: var(--t3); font-size: 12px">{{
                      t('templates.loading')
                    }}</span>
                    <span class="feat-item-cat">{{ catName(x.name) }}</span>
                  </div>
                </template>
              </div>
            </div>
          </div>
        </div>
      </div>
    </template>

    <!-- 弹窗 Teleport 到 body：祖先 .lobby-main 带 z-index:2 形成独立层叠上下文，
         留在原地时 overlay 的 z-index 再高也只能在该上下文内排序，压不过
         .lobby-head 的 z-index:3（顶栏按钮会浮在遮罩上） -->
    <Teleport to="body">
    <!-- fork modal -->
    <div v-if="forkModal.open" class="tv-modal-overlay">
      <div class="cd tv-fork-modal">
        <div class="tv-modal-head">
          <div class="tv-modal-head-inner">
            <span class="tv-modal-ic" style="font-size: 28px">{{ forkModal.t.icon || '📦' }}</span>
            <div class="tv-modal-title">
              <div class="tv-modal-name-row">
                <span class="tv-modal-name" style="font-size: 16px">{{
                  forkModal.t.name || forkModal.t.id
                }}</span>
                <span class="tg tg-d tmpl-platform-tag">{{
                  platformName(forkModal.t.source_platform)
                }}</span>
              </div>
              <div style="font-size: 12px; color: var(--t3); margin-top: 4px">
                {{ t('templates.forking') }}
              </div>
            </div>
          </div>
        </div>
        <div style="flex: 1; min-height: 0; overflow-y: auto; padding: 20px 28px">
          <div class="tv-progress" style="margin: 0; padding: 0">
            <div class="tv-progress-txt">{{ forkModal.progress.text }}</div>
            <div class="tv-progress-bar">
              <div class="tv-progress-fill" :style="{ width: forkModal.progress.pct + '%' }"></div>
            </div>
            <div class="tv-progress-pct">{{ forkModal.progress.pct }}%</div>
          </div>
        </div>
      </div>
    </div>

    <!-- create-from-template modal (same structure as legacy, one template at a time) -->
    <div v-if="modal.open" class="tv-modal-overlay">
      <div class="cd tv-modal">
        <div class="tv-modal-head">
          <div class="tv-modal-head-inner">
            <span class="tv-modal-ic">{{ modal.t.icon || '📦' }}</span>
            <div class="tv-modal-title">
              <div class="tv-modal-name-row">
                <span class="tv-modal-name">{{ modal.t.name || modal.t.id }}</span>
                <span v-if="platformLabel(modal.t)" class="tg tg-d tmpl-platform-tag">{{
                  platformLabel(modal.t)
                }}</span>
              </div>
              <div class="tv-modal-meta">
                <span v-if="modal.t.source === 'local'" class="tv-badge tv-badge-local"
                  >{{ t('templates.local_badge') }}</span
                >
                <span v-else-if="modal.t.source === 'git'" class="tv-badge tv-badge-git"
                  >{{ t('templates.cloud_badge') }}</span
                >
                <span
                  v-if="modal.t.stats && modal.t.stats.show && modal.t.stats.stars"
                  class="tv-stars"
                  >⭐ {{ fmtStars(modal.t.stats.stars) }}</span
                >
                <span v-if="modal.t.stats && modal.t.stats.language" class="tv-lang-txt">{{
                  modal.t.stats.language
                }}</span>
                <a
                  v-if="tplUrl(modal.t)"
                  :href="tplUrl(modal.t)"
                  target="_blank"
                  class="tv-external"
                  >{{ t('templates.view_origin') }}</a
                >
              </div>
            </div>
          </div>
          <span class="tv-close" @click="closeModal">×</span>
        </div>
        <div class="tv-modal-body">
          <div class="tv-preview-wrap">
            <div v-if="localPreview(modal.t.id)" v-html="localPreview(modal.t.id)"></div>
            <div v-else-if="modal.fetchedPreview" v-html="modal.fetchedPreview"></div>
            <div v-else class="tv-preview-fallback">
              <span style="font-size: 40px; opacity: 0.3">{{ modal.t.icon || '📦' }}</span>
            </div>
          </div>
          <div class="tv-sec">
            <div class="tv-section-title">{{ t('templates.section_desc') }}</div>
            <p class="tv-desc">{{ modal.t.description || '' }}</p>
          </div>
          <div v-if="modal.highlights.length" class="tv-sec">
            <div class="tv-section-title">{{ t('templates.section_highlights') }}</div>
            <div class="tv-highlights">
              <div v-for="h in modal.highlights" :key="h" class="tv-highlight">
                <span class="tv-hi-dot"></span><span>{{ h }}</span>
              </div>
            </div>
          </div>
          <div class="tv-sec tv-readme-wrap">
            <div class="tv-section-title">{{ t('templates.section_readme') }}</div>
            <div class="tv-readme">{{ modal.readme || t('templates.readme_loading') }}</div>
          </div>
          <div class="tv-sec">
            <div class="tv-section-title">
              {{ t('templates.section_pipeline', { id: modal.t.scene_id || 'default' }) }}
            </div>
            <div class="tv-stages">
              <template v-for="(s, i) in pipelineStages(modal.t)" :key="i">
                <span class="tv-stage"
                  ><span class="tv-stage-num">{{ i + 1 }}</span
                  ><span class="tv-stage-txt">{{ s }}</span></span
                >
                <span v-if="i < pipelineStages(modal.t).length - 1" class="tv-stage-arrow">→</span>
              </template>
            </div>
            <div v-if="(modal.t.tags || []).length" class="tv-tags">
              <span v-for="tg in modal.t.tags" :key="tg" class="tg tg-d">#{{ tg }}</span>
            </div>
          </div>
          <div v-if="modal.t.recommend_reason" class="tv-reason">
            {{ modal.t.recommend_reason }}
          </div>
        </div>
        <div class="tv-modal-foot">
          <div class="tv-create-form">
            <div v-if="bindings.length > 1" class="tv-field">
              <label class="tv-field-label" for="tvProvider">{{ t('repos.create.platform_label') }}</label>
              <select id="tvProvider" v-model="modal.provider" class="tv-field-input" @change="onProviderChange">
                <option v-for="b in bindings" :key="b" :value="b">
                  {{ platformName(b) }}
                </option>
              </select>
            </div>
            <div class="tv-field">
              <label class="tv-field-label" for="tvSpace">
                {{ t('repos.create.space_label') }}
                <span
                  class="tv-help"
                  role="note"
                  :title="t('repos.create.space_hint')"
                  :aria-label="t('repos.create.space_hint')"
                  >?</span
                >
              </label>
              <select
                id="tvSpace"
                v-model="modal.space"
                class="tv-field-input"
                :disabled="modal.spaceLoading"
              >
                <option value="">{{ t('repos.create.space_personal') }}</option>
                <option v-for="sp in modal.spaces" :key="sp.path" :value="sp.path">
                  {{ sp.name && sp.name !== sp.path ? `${sp.name}（${sp.path}）` : sp.path }}
                </option>
              </select>
            </div>
          </div>
          <div class="tv-create-row">
            <div class="tv-field tv-field-grow">
              <label class="tv-field-label" for="tvRepoName">{{ t('templates.repo_name') }}</label>
              <input
                id="tvRepoName"
                v-model="modal.repoName"
                class="tv-field-input"
                autocomplete="off"
                maxlength="64"
              />
            </div>
            <div class="tv-field tv-field-vis">
              <label class="tv-field-label" for="tvPrivate">{{ t('repos.create.vis_label') }}</label>
              <select id="tvPrivate" v-model="modal.private" class="tv-field-input">
                <option :value="false">{{ t('repos.create.vis_public') }}</option>
                <option :value="true">{{ t('repos.create.vis_private') }}</option>
              </select>
            </div>
            <div class="tv-foot-right">
              <button v-if="tplUrl(modal.t)" class="bt bt-o bt-s" @click="openUrl(tplUrl(modal.t))">
                {{ t('templates.view_source') }}
              </button>
              <button class="bt bt-o bt-s" @click="closeModal">{{ t('templates.cancel') }}</button>
              <button v-if="modal.t.source === 'git'" class="bt bt-o bt-s" @click="forkOne">
                {{ t('templates.fork_one_click') }}
              </button>
              <button
                class="bt bt-p bt-s tv-create-btn"
                :disabled="modal.submitting"
                @click="doCreate"
              >
                {{
                  modal.submitting
                    ? t('templates.creating')
                    : t('templates.create_from_template_arrow')
                }}
              </button>
            </div>
          </div>
        </div>
        <div v-if="modal.progress.pct !== null" class="tv-progress">
          <div class="tv-progress-txt">{{ modal.progress.text }}</div>
          <div class="tv-progress-bar">
            <div class="tv-progress-fill" :style="{ width: modal.progress.pct + '%' }"></div>
          </div>
          <div class="tv-progress-pct">{{ modal.progress.pct }}%</div>
        </div>
      </div>
    </div>
    </Teleport>
  </div>
</template>

<script setup>
// Batch 14 (templates): legacy templates.js gallery — rendered inside the ReposView lobby shell
// (templates is a sub-tab of the repos lobby, one component so one vite chunk keeps the contract simple).
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { platformChoices, repoKeyOf } from '../lib/repo-provider.js'
import { uiConfig } from '../lib/features.js'
import TinyLoadingTip from '@/components/ui/TinyLoadingTip.vue'

const G = globalThis
const emit = defineEmits(['create'])

const loaded = ref(false)
const error = ref('')
const rawCats = ref([])
const activeCat = ref(0)
const _UI = uiConfig()
const PAGE_SIZES = _UI.templatePageSizes
const page = ref(1)
const pageSize = ref(_UI.templatePageSizeDefault)
const gotoDraft = ref('1')
const search = ref('')
const searchInput = ref('')
const featuredIdx = ref(null)

function t(key, params) {
  return G.I18N.t(key, params)
}
function tOr(key, fallback) {
  const v = G.I18N.t(key)
  return v === key ? fallback : v
}

const favState = reactive(
  (() => {
    try {
      return JSON.parse(localStorage.getItem('grape_template_favs') || '{}')
    } catch (e) {
      return {}
    }
  })()
)

const SIDE_ICON_SVGS = {
  tracker:
    '<svg viewBox="0 0 24 24"><path d="M3 12h4l2.5-7 4 14 2.5-7h5"/></svg>',
  infra:
    '<svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="6" rx="1.5"/><rect x="3" y="14" width="18" height="6" rx="1.5"/><path d="M7 7h.01M7 17h.01"/></svg>',
  mobile:
    '<svg viewBox="0 0 24 24"><rect x="7" y="2" width="10" height="20" rx="2"/><path d="M11 19h2"/></svg>',
  cloud:
    '<svg viewBox="0 0 24 24"><path d="M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9z"/></svg>',
  iac:
    '<svg viewBox="0 0 24 24"><circle cx="6" cy="6" r="2"/><circle cx="6" cy="18" r="2"/><circle cx="18" cy="8" r="2"/><path d="M6 8v8"/><path d="M18 10c0 4-5 4-9 5.5"/></svg>',
  skill:
    '<svg viewBox="0 0 24 24"><path d="M12 3l2.2 4.6 5 .7-3.6 3.5.9 5-4.5-2.4-4.5 2.4.9-5L4.8 8.3l5-.7z"/></svg>',
  agent:
    '<svg viewBox="0 0 24 24"><rect x="4" y="8" width="16" height="12" rx="2"/><path d="M12 8V4"/><circle cx="12" cy="3" r="1"/><path d="M9 14h.01M15 14h.01"/><path d="M9 17h6"/></svg>',
  pdf:
    '<svg viewBox="0 0 24 24"><path d="M14 2H7a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V7z"/><path d="M14 2v5h5"/><path d="M9 17v-4h1.5a1.5 1.5 0 0 1 0 3H9"/></svg>',
  office:
    '<svg viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M9 21V9"/></svg>',
}

function catName(name) {
  if (!name) return ''
  const v = t('templates.cat.' + name)
  return v !== 'templates.cat.' + name ? v : name
}

function sideIcon(cat) {
  const tp = cat && cat.templates && cat.templates[0]
  const name = tp ? tp.name || tp.display_name || tp.id || '' : ''
  const s = `${name} ${catName(cat && cat.name)}`.toLowerCase()
  if (s.includes('mood') || s.includes('hello world')) return SIDE_ICON_SVGS.tracker
  if (s.includes('traefik')) return SIDE_ICON_SVGS.infra
  if (s.includes('harmony') || s.includes('移动')) return SIDE_ICON_SVGS.mobile
  if (s.includes('micro service')) return SIDE_ICON_SVGS.cloud
  if (s.includes('terraform') || s.includes('iac')) return SIDE_ICON_SVGS.iac
  if (s.includes('skill') || s.includes('技能')) return SIDE_ICON_SVGS.skill
  if (s.includes('小红书') || s.includes('ai')) return SIDE_ICON_SVGS.agent
  if (s.includes('stirling') || s.includes('pdf') || s.includes('内容创作')) {
    return SIDE_ICON_SVGS.pdf
  }
  return SIDE_ICON_SVGS.office
}

const categories = computed(() => {
  const allT = rawCats.value.flatMap((cat) =>
    (cat.templates || []).map((x) => ({ ...x, _cat_name: cat.name, _cat_icon: cat.icon || '📦' }))
  )
  const favT = allT.filter((x) => favState[x.id])
  return [
    {
      id: 'all',
      name: t('templates.all'),
      icon: '📋',
      description: t('templates.all_desc'),
      scene_id: 'default',
      page_size: 10,
      templates: allT,
    },
    {
      id: '_fav',
      name: t('templates.fav_cat'),
      icon: '⭐',
      description: t('templates.fav_cat_desc'),
      scene_id: 'default',
      page_size: 10,
      templates: favT,
    },
    ...rawCats.value,
  ]
})
const activeCategory = computed(() => categories.value[activeCat.value] || categories.value[0])
const featuredCats = computed(() =>
  categories.value.filter((x) => x.id !== 'all' && x.id !== '_fav')
)

const filteredTemplates = computed(() => {
  const allT = activeCategory.value.templates || []
  if (!search.value) return allT
  const kw = search.value.toLowerCase()
  return allT.filter(
    (x) =>
      (x.name || '').toLowerCase().includes(kw) || (x.description || '').toLowerCase().includes(kw)
  )
})
const totalPages = computed(() => {
  if (!pageSize.value) return 1
  return Math.max(1, Math.ceil(filteredTemplates.value.length / pageSize.value))
})
const pagerVisible = computed(
  () => filteredTemplates.value.length > 0 && PAGE_SIZES.length > 0 && pageSize.value != null
)
const pagerTotal = computed(() => filteredTemplates.value.length)
const pageNums = computed(() => {
  const tp = totalPages.value
  if (tp <= 7) return Array.from({ length: tp }, (_, i) => i + 1)
  const cur = Math.min(Math.max(1, page.value), tp)
  const wanted = new Set([1, tp, cur, cur - 1, cur + 1])
  const sorted = [...wanted].filter((n) => n >= 1 && n <= tp).sort((a, b) => a - b)
  const out = []
  sorted.forEach((n, i) => {
    if (i > 0 && n - sorted[i - 1] > 1) out.push('…')
    out.push(n)
  })
  return out
})
watch(page, (p) => {
  gotoDraft.value = String(p)
})
const pageTemplates = computed(() => {
  if (!pageSize.value) return filteredTemplates.value
  const p = Math.min(Math.max(1, page.value), totalPages.value)
  const start = (p - 1) * pageSize.value
  return filteredTemplates.value.slice(start, start + pageSize.value)
})

function changePage(n) {
  const tp = totalPages.value
  const target = Math.min(Math.max(1, Number(n) || 1), tp)
  page.value = target
  gotoDraft.value = String(target)
}
function switchCat(idx) {
  activeCat.value = idx
  changePage(1)
  const cat = categories.value[idx]
  if (cat.id === '_fav' || cat.id === 'all') featuredIdx.value = null
  else featuredIdx.value = idx - 2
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
  gotoDraft.value = '1'
}
function doSearch() {
  search.value = searchInput.value.trim()
  changePage(1)
}
function onFeaturedClick(idx) {
  if (featuredIdx.value === idx) {
    featuredIdx.value = null
    switchCat(0)
  } else {
    featuredIdx.value = idx
    switchCat(idx + 2)
  }
}
function isFav(id) {
  return !!favState[id]
}
function toggleFav(id) {
  if (favState[id]) delete favState[id]
  else favState[id] = 1
  try {
    localStorage.setItem('grape_template_favs', JSON.stringify(favState))
  } catch (e) {
    /* ignore */
  }
}
function platformLabel(x) {
  // 模板来源平台名走平台目录（含 gitee/gitlab/未来平台），不再二分
  const p = x.source_platform || ''
  return (typeof window.platformLabel === 'function' && window.platformLabel(p)) || p || ''
}
function fmtStars(n) {
  return n >= 1000 ? (n / 1000).toFixed(1) + 'k' : n
}

// ── pipeline stages / tag highlights / local previews (data copied verbatim from legacy) ──
const PIPELINE_STAGES = {
  default: ['require', 'issue_ops', 'coding', 'pr_review', 'deploy'],
  'hello-demo': ['require', 'issue_classify', 'coding', 'pr_review', 'deploy'],
  'cloud-native': ['require', 'issue_ops', 'coding', 'pr_review', 'deploy'],
  iac: ['iac_require', 'iac_issue', 'iac_coding', 'iac_review', 'iac_deploy'],
  'agent-dev': ['require', 'issue_ops', 'coding', 'pr_review', 'deploy'],
  'skill-dev': ['require', 'skill_issue', 'skill_create', 'skill_test', 'skill_publish'],
  'api-skill-dev': ['require', 'skill_issue', 'api_skill_create', 'api_skill_test', 'skill_publish'],
  'blog-publish': ['blog_require', 'issue_ops', 'blog_generate', 'blog_publish'],
  harmony: ['require', 'issue_ops', 'coding', 'pr_review', 'deploy'],
}
function pipelineStages(x) {
  const keys = PIPELINE_STAGES[x.scene_id || 'default'] || PIPELINE_STAGES.default
  return keys.map((k) => G.I18N.t('templates.stage.' + k))
}

const TAG_HIGHLIGHTS = {
  python: 'templates.tag.python',
  flask: 'templates.tag.flask',
  fastapi: 'templates.tag.fastapi',
  web: 'templates.tag.web',
  api: 'templates.tag.api',
  cli: 'templates.tag.cli',
  game: 'templates.tag.game',
  pygame: 'templates.tag.pygame',
  starter: 'templates.tag.starter',
  test: 'templates.tag.test',
  html: 'templates.tag.html',
  css: 'templates.tag.css',
  js: 'templates.tag.js',
  frontend: 'templates.tag.frontend',
  blog: 'templates.tag.blog',
  docker: 'templates.tag.docker',
  k8s: 'templates.tag.k8s',
  terraform: 'templates.tag.terraform',
  ai: 'templates.tag.ai',
  agent: 'templates.tag.agent',
  automation: 'templates.tag.automation',
  skill: 'templates.tag.skill',
  harmonyos: 'templates.tag.harmonyos',
  arkts: 'templates.tag.arkts',
  ecommerce: 'templates.tag.ecommerce',
  mcp: 'templates.tag.mcp',
  vue: 'templates.tag.vue',
  golang: 'templates.tag.golang',
  gateway: 'templates.tag.gateway',
  iac: 'templates.tag.iac',
  spider: 'templates.tag.spider',
  crawler: 'templates.tag.crawler',
  markdown: 'templates.tag.markdown',
  tool: 'templates.tag.tool',
  helm: 'templates.tag.helm',
  cncf: 'templates.tag.cncf',
}
function highlightsOf(x) {
  const out = []
  ;(x.tags || []).forEach((tg) => {
    const key = TAG_HIGHLIGHTS[tg.toLowerCase()]
    const desc = key ? G.I18N.t(key) : ''
    if (desc && out.indexOf(desc) < 0) out.push(desc)
  })
  const st = x.stats || {}
  if (st.language && !out.some((h) => h.indexOf(st.language) >= 0)) {
    const lkey = TAG_HIGHLIGHTS[(st.language || '').toLowerCase()]
    if (lkey) out.push(G.I18N.t(lkey))
  }
  return out
}

const LOCAL_PREVIEW = {
  'hello-flask':
    '<div style="background:#f0f2f5;border-radius:8px;padding:12px;overflow:hidden;position:relative;height:140px"><div style="text-align:center;font-size:11px;color:#888;margin-bottom:6px">Mood Tracker 预览</div><div style="display:flex;justify-content:space-around;margin-bottom:6px"><span style="font-size:18px">😀</span><span style="font-size:18px">😊</span><span style="font-size:18px">😐</span><span style="font-size:18px">😟</span><span style="font-size:18px">😢</span></div><div style="background: var(--c);border-radius:6px;padding:6px 8px;margin-bottom:4px"><div style="font-size:9px;color:#4caf50;font-weight:600">开心 · 今天完成了一个有趣的功能</div></div><div style="display:flex;gap:6px;margin-top:4px"><div style="flex:1;background: var(--c);border-radius:4px;padding:4px;text-align:center"><div style="font-size:14px;font-weight:700;color:#3168e0">3</div><div style="font-size:7px;color:#888">记录</div></div><div style="flex:1;background: var(--c);border-radius:4px;padding:4px;text-align:center"><div style="font-size:14px;font-weight:700;color:#3168e0">4.3</div><div style="font-size:7px;color:#888">平均</div></div></div></div>',
  'hello-fastapi':
    '<div style="background:#0d1117;border-radius:8px;padding:12px;overflow:hidden;position:relative;height:140px;font-family:monospace"><div style="font-size:9px;color:#58a6ff;margin-bottom:4px">GET /</div><div style="font-size:9px;color:#7ee787;margin-bottom:6px">{ "message": "Hello, World!" }</div><div style="font-size:9px;color:#58a6ff;margin-bottom:4px">GET /health</div><div style="font-size:9px;color:#7ee787">{ "status": "ok", "service": "hello-fastapi" }</div><div style="position:absolute;bottom:8px;right:10px;font-size:8px;color:#8b949e">⚡ FastAPI</div></div>',
  'hello-todo':
    '<div style="background: var(--c);border-radius:8px;padding:12px;overflow:hidden;position:relative;height:140px;font-family:monospace"><div style="font-size:10px;color:var(--t2);font-weight:600;margin-bottom:6px">TODO CLI</div><div style="font-size:9px;color:#888;margin-bottom:3px">> add 学习 Flask</div><div style="font-size:9px;color:#888;margin-bottom:3px">> add 写单元测试</div><div style="font-size:9px;color:#4caf50;margin-bottom:3px">✓ 学习 Flask</div><div style="font-size:9px;color:#888;margin-bottom:3px">> list</div><div style="font-size:9px;color:#888">1. [✓] 学习 Flask</div><div style="font-size:9px;color:#888">2. [ ] 写单元测试</div></div>',
  'hello-calculator':
    '<div style="background:#1a1a2e;border-radius:8px;padding:12px;overflow:hidden;position:relative;height:140px"><div style="text-align:center;font-size:10px;color:#888;margin-bottom:6px">简单计算器</div><div style="background:#16213e;border-radius:6px;padding:8px;margin-bottom:6px;text-align:right"><span style="font-size:16px;color:#4caf50;font-family:monospace">3 + 4 = 7</span></div><div style="display:grid;grid-template-columns:repeat(4,1fr);gap:3px"><div style="background:#2a2a4e;border-radius:3px;padding:3px;text-align:center;font-size:10px;color:#ccc">7</div><div style="background:#2a2a4e;border-radius:3px;padding:3px;text-align:center;font-size:10px;color:#ccc">8</div><div style="background:#2a2a4e;border-radius:3px;padding:3px;text-align:center;font-size:10px;color:#ccc">9</div><div style="background:#4caf50;border-radius:3px;padding:3px;text-align:center;font-size:10px;color: var(--on-accent)">÷</div><div style="background:#2a2a4e;border-radius:3px;padding:3px;text-align:center;font-size:10px;color:#ccc">4</div><div style="background:#2a2a4e;border-radius:3px;padding:3px;text-align:center;font-size:10px;color:#ccc">5</div><div style="background:#2a2a4e;border-radius:3px;padding:3px;text-align:center;font-size:10px;color:#ccc">6</div><div style="background:#4caf50;border-radius:3px;padding:3px;text-align:center;font-size:10px;color: var(--on-accent)">×</div></div></div>',
  'hello-html':
    '<div style="background: var(--c);border-radius:8px;padding:0;overflow:hidden;position:relative;height:140px"><div style="background:#3168e0;padding:6px 10px"><span style="font-size:9px;color: var(--on-accent)">Hello Static Site</span></div><div style="padding:10px"><div style="font-size:14px;font-weight:700;color:#1a1a2e;margin-bottom:4px">Hello, World!</div><div style="font-size:9px;color:#666;margin-bottom:6px">静态网页模板，HTML + CSS + JavaScript</div><div style="display:inline-block;background:#3168e0;color: var(--on-accent);font-size:9px;padding:3px 10px;border-radius:4px;cursor:pointer">点击交互</div><div style="margin-top:6px;display:flex;gap:4px"><div style="width:24px;height:24px;background:#f0f4f8;border-radius:4px"></div><div style="width:24px;height:24px;background:#e8f5e9;border-radius:4px"></div><div style="width:24px;height:24px;background:#fff3e0;border-radius:4px"></div></div></div></div>',
  'hello-blog':
    '<div style="background: var(--c);border-radius:8px;padding:12px;overflow:hidden;position:relative;height:140px"><div style="font-size:12px;font-weight:700;color:var(--t2);margin-bottom:8px">🗏 Hello Mini Blog</div><div style="padding:4px 0;border-bottom:1px solid #eee"><div style="font-size:10px;color:#2563eb">我的第一篇博客</div></div><div style="padding:4px 0;border-bottom:1px solid #eee"><div style="font-size:10px;color:#2563eb">Hello World</div></div><div style="padding:4px 0"><div style="font-size:9px;color:#888">欢迎来到我的迷你博客！这是学习 Flask 的第一站。</div></div><div style="position:absolute;bottom:8px;right:10px;font-size:8px;color:#ccc">Flask</div></div>',
  'snake-game':
    '<div style="background:#16213e;border-radius:8px;padding:12px;overflow:hidden;position:relative;height:140px"><div style="display:flex;gap:12px;margin-bottom:6px"><span style="font-size:10px;color:#4caf50">得分: 30</span><span style="font-size:10px;color:#888">速度: 2</span></div><div style="position:relative;width:100%;height:90px;background:#0d1117;border-radius:4px;overflow:hidden"><div style="position:absolute;top:20px;left:40px;width:14px;height:14px;background:#4caf50;border-radius:2px"></div><div style="position:absolute;top:20px;left:26px;width:14px;height:14px;background:#388e3c;border-radius:2px"></div><div style="position:absolute;top:20px;left:12px;width:14px;height:14px;background:#388e3c;border-radius:2px"></div><div style="position:absolute;top:40px;left:120px;width:12px;height:12px;background:#f44336;border-radius:50%"></div></div><div style="position:absolute;bottom:8px;right:10px;font-size:8px;color:#4caf50">↑↓←→ 控制</div></div>',
  'alien-invasion':
    '<div style="background:#000;border-radius:8px;padding:12px;overflow:hidden;position:relative;height:140px;font-family:monospace"><div style="display:flex;justify-content:space-between;margin-bottom:6px"><span style="font-size:10px;color:#4caf50">SCORE: 1200</span><span style="font-size:10px;color:#f44336">LIVES: 3</span></div><div style="position:relative;width:100%;height:90px;background:#111;border-radius:4px;overflow:hidden"><div style="position:absolute;bottom:6px;left:40px;font-size:16px">🚀</div><div style="position:absolute;top:10px;left:30px;font-size:14px">🔥</div><div style="position:absolute;top:10px;left:60px;font-size:14px">🔥</div><div style="position:absolute;top:20px;right:30px;font-size:16px">🔥</div><div style="position:absolute;top:20px;right:60px;font-size:16px">🔥</div><div style="position:absolute;top:20px;right:90px;font-size:16px">🔥</div></div><div style="position:absolute;bottom:8px;left:12px;font-size:8px;color:#666">pygame · 方向键移动 · 空格射击</div></div>',
  'alien-game':
    '<div style="background:#0a0a23;border-radius:8px;padding:12px;overflow:hidden;position:relative;height:140px"><div style="text-align:center;font-size:10px;color:#4caf50;margin-bottom:4px">ALIEN GAME</div><div style="display:flex;justify-content:space-between;margin-bottom:4px"><span style="font-size:9px;color:#888">Score: 560</span><span style="font-size:9px;color:#888">High: 1200</span></div><div style="position:relative;width:100%;height:80px;background:#111827;border-radius:4px;overflow:hidden"><div style="position:absolute;bottom:4px;left:50%;transform:translateX(-50%);font-size:14px">🛳</div><div style="position:absolute;top:8px;left:20%;font-size:12px">👾</div><div style="position:absolute;top:8px;left:50%;font-size:12px">👾</div><div style="position:absolute;top:8px;left:80%;font-size:12px">👾</div><div style="position:absolute;top:24px;left:50%;width:2px;height:12px;background:#4caf50"></div></div><div style="position:absolute;bottom:8px;right:10px;font-size:8px;color:#555">pygame</div></div>',
  'hello-blog-sys':
    '<div style="background: var(--c);border-radius:8px;padding:0;overflow:hidden;position:relative;height:140px"><div style="background:#2c3e50;padding:6px 10px;display:flex;justify-content:space-between"><span style="font-size:9px;color: var(--on-accent);font-weight:600">BLOG-SYS API</span><span style="font-size:8px;color:#95a5a6">v1.0</span></div><div style="padding:8px;font-family:monospace"><div style="font-size:9px;color:#e74c3c;margin-bottom:3px">POST /api/posts</div><div style="font-size:8px;color:#888;margin-bottom:4px">{ "title": "Hello", "content": "..." }</div><div style="font-size:9px;color:#27ae60;margin-bottom:3px">GET /api/posts</div><div style="font-size:8px;color:#888;margin-bottom:4px">[ { "id": 1, ... }, { "id": 2, ... } ]</div><div style="font-size:9px;color:#f39c12;margin-bottom:3px">DELETE /api/posts/1</div><div style="font-size:8px;color:#888">{ "status": "deleted" }</div></div><div style="position:absolute;bottom:6px;right:10px;font-size:8px;color:#ccc">Flask REST</div></div>',
}
const LOCAL_PREVIEW_EN = {
  'hello-flask':
    '<div style="background:#f0f2f5;border-radius:8px;padding:12px;overflow:hidden;position:relative;height:140px"><div style="text-align:center;font-size:11px;color:#888;margin-bottom:6px">Mood Tracker preview</div><div style="display:flex;justify-content:space-around;margin-bottom:6px"><span style="font-size:18px">😀</span><span style="font-size:18px">😊</span><span style="font-size:18px">😐</span><span style="font-size:18px">😟</span><span style="font-size:18px">😢</span></div><div style="background: var(--c);border-radius:6px;padding:6px 8px;margin-bottom:4px"><div style="font-size:9px;color:#4caf50;font-weight:600">Happy · Finished a fun feature today</div></div><div style="display:flex;gap:6px;margin-top:4px"><div style="flex:1;background: var(--c);border-radius:4px;padding:4px;text-align:center"><div style="font-size:14px;font-weight:700;color:#3168e0">3</div><div style="font-size:7px;color:#888">Records</div></div><div style="flex:1;background: var(--c);border-radius:4px;padding:4px;text-align:center"><div style="font-size:14px;font-weight:700;color:#3168e0">4.3</div><div style="font-size:7px;color:#888">Avg</div></div></div></div>',
  'hello-todo':
    '<div style="background: var(--c);border-radius:8px;padding:12px;overflow:hidden;position:relative;height:140px;font-family:monospace"><div style="font-size:10px;color:var(--t2);font-weight:600;margin-bottom:6px">TODO CLI</div><div style="font-size:9px;color:#888;margin-bottom:3px">> add Learn Flask</div><div style="font-size:9px;color:#888;margin-bottom:3px">> add Write unit tests</div><div style="font-size:9px;color:#4caf50;margin-bottom:3px">✓ Learn Flask</div><div style="font-size:9px;color:#888;margin-bottom:3px">> list</div><div style="font-size:9px;color:#888">1. [✓] Learn Flask</div><div style="font-size:9px;color:#888">2. [ ] Write unit tests</div></div>',
  'hello-calculator':
    '<div style="background:#1a1a2e;border-radius:8px;padding:12px;overflow:hidden;position:relative;height:140px"><div style="text-align:center;font-size:10px;color:#888;margin-bottom:6px">Simple Calculator</div><div style="background:#16213e;border-radius:6px;padding:8px;margin-bottom:6px;text-align:right"><span style="font-size:16px;color:#4caf50;font-family:monospace">3 + 4 = 7</span></div><div style="display:grid;grid-template-columns:repeat(4,1fr);gap:3px"><div style="background:#2a2a4e;border-radius:3px;padding:3px;text-align:center;font-size:10px;color:#ccc">7</div><div style="background:#2a2a4e;border-radius:3px;padding:3px;text-align:center;font-size:10px;color:#ccc">8</div><div style="background:#2a2a4e;border-radius:3px;padding:3px;text-align:center;font-size:10px;color:#ccc">9</div><div style="background:#4caf50;border-radius:3px;padding:3px;text-align:center;font-size:10px;color: var(--on-accent)">÷</div><div style="background:#2a2a4e;border-radius:3px;padding:3px;text-align:center;font-size:10px;color:#ccc">4</div><div style="background:#2a2a4e;border-radius:3px;padding:3px;text-align:center;font-size:10px;color:#ccc">5</div><div style="background:#2a2a4e;border-radius:3px;padding:3px;text-align:center;font-size:10px;color:#ccc">6</div><div style="background:#4caf50;border-radius:3px;padding:3px;text-align:center;font-size:10px;color: var(--on-accent)">×</div></div></div>',
  'hello-html':
    '<div style="background: var(--c);border-radius:8px;padding:0;overflow:hidden;position:relative;height:140px"><div style="background:#3168e0;padding:6px 10px"><span style="font-size:9px;color: var(--on-accent)">Hello Static Site</span></div><div style="padding:10px"><div style="font-size:14px;font-weight:700;color:#1a1a2e;margin-bottom:4px">Hello, World!</div><div style="font-size:9px;color:#666;margin-bottom:6px">Static web template with HTML + CSS + JavaScript</div><div style="display:inline-block;background:#3168e0;color: var(--on-accent);font-size:9px;padding:3px 10px;border-radius:4px;cursor:pointer">Click me</div><div style="margin-top:6px;display:flex;gap:4px"><div style="width:24px;height:24px;background:#f0f4f8;border-radius:4px"></div><div style="width:24px;height:24px;background:#e8f5e9;border-radius:4px"></div><div style="width:24px;height:24px;background:#fff3e0;border-radius:4px"></div></div></div></div>',
  'hello-blog':
    '<div style="background: var(--c);border-radius:8px;padding:12px;overflow:hidden;position:relative;height:140px"><div style="font-size:12px;font-weight:700;color:var(--t2);margin-bottom:8px">🗏 Hello Mini Blog</div><div style="padding:4px 0;border-bottom:1px solid #eee"><div style="font-size:10px;color:#2563eb">My First Blog</div></div><div style="padding:4px 0;border-bottom:1px solid #eee"><div style="font-size:10px;color:#2563eb">Hello World</div></div><div style="padding:4px 0"><div style="font-size:9px;color:#888">Welcome to my mini blog! This is the first step in learning Flask.</div></div><div style="position:absolute;bottom:8px;right:10px;font-size:8px;color:#ccc">Flask</div></div>',
  'snake-game':
    '<div style="background:#16213e;border-radius:8px;padding:12px;overflow:hidden;position:relative;height:140px"><div style="display:flex;gap:12px;margin-bottom:6px"><span style="font-size:10px;color:#4caf50">Score: 30</span><span style="font-size:10px;color:#888">Speed: 2</span></div><div style="position:relative;width:100%;height:90px;background:#0d1117;border-radius:4px;overflow:hidden"><div style="position:absolute;top:20px;left:40px;width:14px;height:14px;background:#4caf50;border-radius:2px"></div><div style="position:absolute;top:20px;left:26px;width:14px;height:14px;background:#388e3c;border-radius:2px"></div><div style="position:absolute;top:20px;left:12px;width:14px;height:14px;background:#388e3c;border-radius:2px"></div><div style="position:absolute;top:40px;left:120px;width:12px;height:12px;background:#f44336;border-radius:50%"></div></div><div style="position:absolute;bottom:8px;right:10px;font-size:8px;color:#4caf50">↑↓←→ to control</div></div>',
  'alien-invasion':
    '<div style="background:#000;border-radius:8px;padding:12px;overflow:hidden;position:relative;height:140px;font-family:monospace"><div style="display:flex;justify-content:space-between;margin-bottom:6px"><span style="font-size:10px;color:#4caf50">SCORE: 1200</span><span style="font-size:10px;color:#f44336">LIVES: 3</span></div><div style="position:relative;width:100%;height:90px;background:#111;border-radius:4px;overflow:hidden"><div style="position:absolute;bottom:6px;left:40px;font-size:16px">🚀</div><div style="position:absolute;top:10px;left:30px;font-size:14px">🔥</div><div style="position:absolute;top:10px;left:60px;font-size:14px">🔥</div><div style="position:absolute;top:20px;right:30px;font-size:16px">🔥</div><div style="position:absolute;top:20px;right:60px;font-size:16px">🔥</div><div style="position:absolute;top:20px;right:90px;font-size:16px">🔥</div></div><div style="position:absolute;bottom:8px;left:12px;font-size:8px;color:#666">pygame · Arrow keys to move · Space to shoot</div></div>',
}
function localPreview(id) {
  if (G.I18N.getLang() === 'en' && LOCAL_PREVIEW_EN[id]) return LOCAL_PREVIEW_EN[id]
  return LOCAL_PREVIEW[id] || ''
}

function tplUrl(x) {
  let u = x.html_url || x.web_url || ''
  if (!u && x.source_repo) {
    u =
      (typeof window.platformRepoUrl === 'function' &&
        window.platformRepoUrl(x.source_platform, x.source_repo)) ||
      ''
  } else if (!u && x.source === 'local') {
    u = 'https://gitcode.com/grape-dev/grape-template/tree/main/' + (x.id || '')
  }
  return u
}
function openUrl(u) {
  window.open(u, '_blank')
}

// 可一键创建的平台：不能只看 localStorage.user.bindings（那只有 OAuth 身份行，
// 纯 PAT 平台永不出现 → 多仓库权限的用户在创建页看不到平台选择；2026-11-14 实锤）。
// 口径 = 服务端 /auth/platform-links（关系 ∪ PAT）∪ 已加载仓库前缀。
const linkProviders = ref([])
const repos = ref([])
const bindings = computed(() =>
  platformChoices(
    linkProviders.value,
    repos.value || [],
    (k) => (typeof window.platformLabel === 'function' ? window.platformLabel(k) : k)
  ).map((p) => p.key)
)
const platformName = (k) => (typeof window.platformLabel === 'function' ? window.platformLabel(k) : k)

// ── create modal ──
const modal = reactive({
  open: false,
  t: {},
  repoName: '',
  provider: '',
  space: '',            // 所属空间：'' = 个人空间；GitLab 组/子组填 full path
  spaces: [],           // /repos/create-targets 返回的可建仓空间（仅 GitLab 类实例非空）
  spaceLoading: false,
  private: false,       // 可见性：false=公开 true=私有（与新建项目表单同语义）
  readme: '',
  fetchedPreview: '',
  highlights: [],
  submitting: false,
  progress: { pct: null, text: '' },
})

function findTemplateById(id) {
  for (const cat of categories.value) {
    for (const x of cat.templates || []) if (x.id === id) return x
  }
  return null
}

function openCreate(tp) {
  modal.t = tp
  modal.repoName = tp.default_repo_name || tp.id
  modal.provider = bindings.value.length > 0 ? bindings.value[0] : ''
  modal.space = ''
  modal.spaces = []
  modal.spaceLoading = false
  modal.private = false
  loadSpaces(modal.provider)
  modal.readme = ''
  modal.fetchedPreview = ''
  modal.highlights = highlightsOf(tp)
  modal.submitting = false
  modal.progress.pct = null
  modal.progress.text = ''
  modal.open = true
  G.API.get('/project-templates/' + encodeURIComponent(tp.id) + '/readme')
    .then((data) => {
      const c = (data.content || '').trim()
      modal.readme = c || t('templates.readme_empty')
    })
    .catch(() => {
      modal.readme = t('templates.readme_failed')
    })
  if (!localPreview(tp.id)) {
    G.API.get('/project-templates/' + encodeURIComponent(tp.id) + '/preview')
      .then((data) => {
        const c = (data.content || '').trim()
        if (c) modal.fetchedPreview = c
      })
      .catch(() => {
        /* ignore */
      })
  }
}
function closeModal() {
  modal.open = false
}

let progressTimer = null
const PROGRESS_STEPS = [
  { pct: 10, key: 'templates.progress_checking' },
  { pct: 25, key: 'templates.progress_creating_repo' },
  { pct: 45, key: 'templates.progress_downloading' },
  { pct: 65, key: 'templates.progress_pushing' },
  { pct: 80, key: 'templates.progress_hosting' },
  { pct: 95, key: 'templates.progress_applying_scene' },
]
function setProgress(pct, text) {
  modal.progress.pct = pct
  modal.progress.text = text
}
function stopProgressTimer() {
  if (progressTimer) {
    clearInterval(progressTimer)
    progressTimer = null
  }
}

function onProviderChange() {
  // 换平台时空间必须重置：路径属于具体实例（与 ReposView 同口径）
  modal.space = ''
  modal.spaces = []
  loadSpaces(modal.provider)
}

function loadSpaces(provider) {
  if (!provider) return
  modal.spaceLoading = true
  const asked = provider
  G.API.get('/repos/create-targets?provider=' + encodeURIComponent(provider))
    .then((d) => {
      if (modal.provider !== asked) return   // 期间切了平台：丢弃迟到响应
      modal.spaces = (d && d.spaces) || []
    })
    .catch(() => {
      if (modal.provider === asked) modal.spaces = []
    })
    .finally(() => {
      if (modal.provider === asked) modal.spaceLoading = false
    })
}

function findAvailableRepoName(baseName, attempt, maxAttempt, onFound, onError) {
  const candidate = attempt === 0 ? baseName : baseName + '-' + (attempt + 1)
  const qs = '/repos/check-name?name=' + encodeURIComponent(candidate)
    + '&provider=' + encodeURIComponent(modal.provider || '')
    + '&owner=' + encodeURIComponent(modal.space || '')
  G.API.get(qs)
    .then((check) => {
      if (!check.exists) onFound(candidate)
      else if (attempt < maxAttempt)
        findAvailableRepoName(baseName, attempt + 1, maxAttempt, onFound, onError)
      else onError(t('templates.repo_auto_rename_exhausted', { base: baseName }))
    })
    .catch(onError)
}

function doCreate() {
  const tp = modal.t
  let repoName = (modal.repoName || '').trim()
  const provider = modal.provider
  if (modal.submitting) return
  modal.submitting = true
  let step = 0
  stopProgressTimer()
  progressTimer = setInterval(() => {
    if (step < PROGRESS_STEPS.length) {
      setProgress(PROGRESS_STEPS[step].pct, t(PROGRESS_STEPS[step].key))
      step++
    }
  }, 5000)
  setProgress(10, t('templates.progress_checking'))
  findAvailableRepoName(
    repoName,
    0,
    20,
    (finalName) => {
      if (finalName !== repoName) {
        repoName = finalName
        modal.repoName = finalName
        G.app.showToast(t('templates.repo_auto_renamed', { name: finalName }))
      }
      setProgress(25, tOr('templates.progress_creating', t('templates.progress_creating_repo')))
      G.API.post(
        '/project-templates/create',
        { template_id: tp.id, repo_name: repoName, provider, owner: (modal.space || '').trim(),
          private: !!modal.private },
        // 五源注释：1.来源=模板创建 API 超时 2.约束=后端 git push + hook 触发可达数分钟 3.影响=创建超时后用户重试 4.回退=无env覆盖 5.定案=<undecided: 需实测模板创建 p99>
        Number(import.meta.env.VITE_TEMPLATE_CREATE_TIMEOUT_MS) || null  // null=无超时 // <undecided: pending-values>
      )
        .then((r) => {
          stopProgressTimer()
          setProgress(100, t('templates.progress_done'))
          setTimeout(() => {
            modal.open = false
          }, 800)
          if (r.host_warning) {
            G.app.showToast(r.host_warning, 10000)
          } else {
            G.app.showToast(
              t('templates.create_success', {
                msg: r.message || t('templates.create_success_default'),
              })
            )
          }
          const parts = (r.full_name || '').split('/')
          const rk = repoKeyOf(r)
          if (G.app._forceSyncRepos) G.app._forceSyncRepos()
          setTimeout(() => {
            G.window.selectRepo(r.full_name, parts[0], parts[1], rk)
          }, 900)
          emit('create')
        })
        .catch((e) => {
          stopProgressTimer()
          modal.submitting = false
          setProgress(0, t('templates.progress_failed', { msg: e.message }))
          // Issue #3563（Spec v2 B3）：401 reauth——全局重授权流程已由 api.js
          // 触发（provider 分流跳转/凭据页直达），不再透传「创建失败」文案
          if (e && e.status === 401 && e.detail && e.detail.action === 'reauth_required') return
          G.app.showToast(t('templates.create_failed', { msg: e.message }))
        })
    },
    (err) => {
      stopProgressTimer()
      modal.submitting = false
      modal.progress.pct = null
      // Issue #3563（Spec v2 B3）：401 reauth（check-name 阶段）——同上走全局流程；
      // 其它错误保持「检查失败」提示（err 可为字符串——auto rename 耗尽场景）
      if (err && typeof err === 'object' && err.status === 401 && err.detail
        && err.detail.action === 'reauth_required') return
      // Issue #4231：后端 check-name 只回裸原因，这里统一补一次「检查失败」前缀；
      // err 可为字符串（auto rename 耗尽场景，已是完整文案，直接展示）
      G.app.showToast(
        err && typeof err === 'object'
          ? t('templates.check_failed', { msg: err.message || '' })
          : err || t('templates.check_failed', { msg: '' })
      )
    }
  )
}

// one-click fork (git-source templates only)
const forkModal = reactive({ open: false, t: {}, progress: { pct: null, text: '' } })
let forkTimer = null
function forkOne() {
  const tp = modal.t
  if (tp.source !== 'git') {
    G.app.showToast(tOr('templates.fork_not_git_template', '仅云端模板支持 Fork'))
    return
  }
  modal.open = false
  forkModal.open = true
  forkModal.t = tp
  forkModal.progress.pct = null
  const steps = [
    { pct: 15, text: tOr('templates.progress_forking', '正在 Fork 仓库...') },
    { pct: 50, text: tOr('templates.progress_hosting', '正在配置仓库托管...') },
    { pct: 80, text: tOr('templates.progress_applying_scene', '正在应用 Loop...') },
  ]
  let step = 0
  if (forkTimer) clearInterval(forkTimer)
  forkTimer = setInterval(() => {
    if (step < steps.length) {
      forkModal.progress.pct = steps[step].pct
      forkModal.progress.text = steps[step].text
      step++
    }
  }, 6000)
  forkModal.progress.pct = 15
  forkModal.progress.text = steps[0].text
  // 五源注释：1.来源=模板 fork API 超时 2.约束=后端 git fork + push 可达数分钟 3.影响=fork 超时后用户重试 4.回退=无env覆盖 5.定案=<undecided: 需实测 fork p99>
  G.API.post('/project-templates/fork', { template_id: tp.id }, Number(import.meta.env.VITE_TEMPLATE_FORK_TIMEOUT_MS) || null)  // null=无超时 // <undecided: pending-values>
    .then((r) => {
      if (forkTimer) clearInterval(forkTimer)
      forkModal.progress.pct = 100
      forkModal.progress.text = tOr('templates.progress_done', '✅ 完成！')
      setTimeout(() => {
        forkModal.open = false
      }, 800)
      if (r.host_warning) G.app.showToast(r.host_warning, 10000)
      else {
        let msg = t('templates.fork_success', {
          msg: r.message || tOr('templates.fork_success_default', 'Fork 成功'),
        })
        if (msg === 'templates.fork_success') msg = 'Fork 成功'
        G.app.showToast(msg)
      }
      const parts = (r.full_name || '').split('/')
      const rk = repoKeyOf(r)
      if (G.app._forceSyncRepos) G.app._forceSyncRepos()
      setTimeout(() => {
        G.window.selectRepo(r.full_name, parts[0], parts[1], rk)
      }, 900)
      emit('create')
    })
    .catch((e) => {
      if (forkTimer) clearInterval(forkTimer)
      const errMsg = e.message || ''
      let toastMsg = t('templates.fork_failed', { msg: errMsg })
      if (toastMsg === 'templates.fork_failed') toastMsg = 'Fork 失败: ' + errMsg
      if (errMsg.indexOf('已存在') >= 0 || errMsg.indexOf('already exists') >= 0) {
        toastMsg = tOr(
          'templates.fork_exists',
          '⚠️ 仓库已存在（可能已 Fork 过该模板），可直接在仓库管理中托管'
        )
      } else if (errMsg.indexOf('权限') >= 0 || errMsg.indexOf('403') >= 0) {
        toastMsg = tOr('templates.fork_no_permission', '⚠️ 无 Fork 权限，请检查 Token 权限设置')
      }
      forkModal.progress.pct = 0
      forkModal.progress.text =
        tOr('templates.progress_failed', '❌ ' + errMsg) === 'templates.progress_failed'
          ? '❌ ' + errMsg
          : t('templates.progress_failed', { msg: errMsg })
      G.app.showToast(toastMsg)
      setTimeout(() => {
        forkModal.open = false
      }, 2000)
    })
}

onMounted(() => {
  // 平台选择的数据源（两条都是轻量接口：platform-links 读关系表，repos/member 命中缓存）
  G.API.get('/auth/platform-links')
    .then((d) => { linkProviders.value = (d && d.providers) || [] })
    .catch(() => {})
  G.API.get('/repos/member')
    .then((d) => { repos.value = (d && d.repos) || [] })
    .catch(() => {})
  G.API.get('/project-templates')
    .then((data) => {
      rawCats.value = data.categories || []
      activeCat.value = 0
      page.value = 1
      search.value = ''
      searchInput.value = ''
      loaded.value = true
    })
    .catch((e) => {
      loaded.value = true
      error.value = e.message
    })
})

defineExpose({ findTemplateById, openCreate })
</script>

<style scoped>
.tmpl-search-wide {
  margin-bottom: 18px;
  gap: 14px;
}
.tmpl-search-wide h2 {
  white-space: nowrap;
}
.tmpl-search-wide .tmpl-search-bar-inline {
  gap: 14px;
}
.tmpl-search-wide .tmpl-search-field {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 280px;
  height: 34px;
  padding: 0 12px;
  border: 1px solid var(--hairline, #e3e3e7);
  border-radius: 8px;
  background: var(--c);
  color: var(--t3);
  font-size: 14px;
  transition:
    border-color 0.14s,
    box-shadow 0.14s,
    background 0.14s;
}
.tmpl-search-wide .tmpl-search-field:hover {
  border-color: color-mix(in srgb, var(--t, #1d1d1f) 16%, var(--hairline, #e3e3e7));
}
.tmpl-search-wide .tmpl-search-field:focus-within {
  border-color: #8b5cf6;
  background: var(--c);
  box-shadow: 0 0 0 2px rgba(139, 92, 246, 0.1);
}
.tmpl-search-wide .tmpl-search-field:focus-within svg {
  color: #8b5cf6;
}
.tmpl-search-wide .tmpl-search-field svg {
  width: 13px;
  height: 13px;
  flex: none;
  fill: none;
  stroke: currentColor;
  stroke-width: 2;
}
:root .tmpl-search-wide .tmpl-search-field input {
  flex: 1;
  min-width: 0;
  width: auto;
  height: auto;
  padding: 0 !important;
  border: 0 !important;
  border-radius: 0 !important;
  outline: none;
  background: none !important;
  box-shadow: none !important;
  color: var(--t);
  font-size: 14px !important;
}
:root .tmpl-search-wide .tmpl-search-field input:focus {
  border-color: transparent !important;
  box-shadow: none !important;
}
.tmpl-search-wide .tmpl-search-field input::placeholder {
  color: var(--t3);
}
.tmpl-tabs {
  display: flex;
  flex-direction: row;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 14px;
}
:root .tmpl-tabs .tmpl-tab {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 30px;
  padding: 0 13px !important;
  min-width: 0;
  max-width: 100%;
  flex: none;
  border-radius: 999px !important;
  border: 1px solid var(--hairline, #e3e3e7) !important;
  background: var(--c) !important;
  color: var(--t2) !important;
  font-size: 13px !important;
  font-weight: 400 !important;
  white-space: nowrap;
  cursor: pointer;
  transition:
    border-color 0.14s,
    color 0.14s,
    background 0.14s !important;
}
:root .tmpl-tabs .tmpl-tab:hover {
  border-color: color-mix(in srgb, var(--t, #1d1d1f) 22%, var(--hairline, #e3e3e7)) !important;
  color: var(--t) !important;
  background: var(--c) !important;
  transform: none !important;
}
:root .tmpl-tabs .tmpl-tab.tmpl-tab-act {
  background: var(--t) !important;
  border-color: var(--t) !important;
  color: var(--c) !important;
  font-weight: 600 !important;
  box-shadow: none !important;
}
:root .tmpl-tabs .tmpl-tab.tmpl-tab-act:hover {
  background: var(--t) !important;
  border-color: var(--t) !important;
  color: var(--c) !important;
  transform: none !important;
}
.tmpl-tabs .tmpl-tab .tmpl-tab-name {
  font-weight: inherit;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}
:root .tmpl-tabs .tmpl-tab .tmpl-tab-cnt {
  background: transparent !important;
  color: var(--t3) !important;
  font-size: 12px !important;
  font-style: normal;
  font-weight: inherit !important;
  padding: 0 !important;
  border-radius: 0 !important;
  line-height: inherit !important;
}
:root .tmpl-tabs .tmpl-tab.tmpl-tab-act .tmpl-tab-cnt {
  background: transparent !important;
  color: color-mix(in srgb, var(--c, #fff) 72%, transparent) !important;
}
.template-list .template-card-item {
  align-items: flex-start;
  gap: 10px;
  height: auto;
  padding: 11px 12px;
  text-align: left;
}
:root .template-list .template-card-item {
  border-radius: 10px !important;
  border: 1px solid var(--template-card-border, #ececee) !important;
  background: var(--template-card-bg, #fff) !important;
  box-shadow: none !important;
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
  transition:
    border-color 0.14s,
    box-shadow 0.14s !important;
}
:root .template-list .template-card-item:hover {
  border-color: var(--template-card-border-hover, #d5d5e2) !important;
  background: var(--template-card-bg, #fff) !important;
  box-shadow: var(--template-card-shadow-hover, 0 4px 14px -10px rgba(0, 0, 0, 0.18)) !important;
}
:root .template-list .template-card-item .template-card-item-ic {
  width: 30px !important;
  height: 30px !important;
  flex: none;
  display: grid !important;
  place-items: center;
  border-radius: 8px !important;
  background: var(--template-card-icon-bg, #f3eefb) !important;
  color: var(--template-card-icon-fg, #8145b5) !important;
  font-size: 16px;
  line-height: 1;
}
.template-list .template-card-item-info {
  display: block;
  flex: 1;
  min-width: 0;
  overflow: visible;
}
:root .template-list .template-card-item .template-card-item-name {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  overflow: visible;
  color: var(--template-card-name, #1d1d1f);
  font-size: 14px !important;
  font-weight: 700 !important;
  line-height: 1.35;
  letter-spacing: normal !important;
  text-overflow: clip;
  white-space: nowrap;
}
.template-list .template-card-item-title {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.template-list .template-card-item-cat {
  display: block;
  margin-top: 2px;
  color: var(--t3);
  font-size: 12.5px;
  line-height: 1.55;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.template-list .template-card-item-desc {
  display: block;
  margin-top: 3px;
  color: var(--t2);
  font-size: 12.5px;
  line-height: 1.55;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
:root .template-list .template-card-item .tmpl-fav-btn {
  position: static !important;
  display: grid;
  place-items: center;
  width: 15px;
  height: 15px;
  flex: none;
  padding: 0 !important;
  color: var(--project-card-star) !important;
  font-size: 15px !important;
  line-height: 1;
  cursor: pointer;
  transform: none !important;
  transition: color 0.14s !important;
}
:root .template-list .template-card-item .tmpl-fav-btn:hover {
  color: var(--project-card-star-on) !important;
  transform: none !important;
}
:root .template-list .template-card-item .tmpl-fav-btn.tmpl-fav-act {
  color: var(--project-card-star-on) !important;
}
.template-list .template-card-item-act {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: none;
  padding-top: 0;
}
:root #mainView #pageContent .template-list .template-card-item .template-card-item-btn {
  display: inline-flex !important;
  align-items: center;
  justify-content: flex-start;
  gap: 3px;
  height: 26px !important;
  min-height: 0 !important;
  padding: 0 9px !important;
  border-radius: 6px !important;
  border: 1px solid var(--template-card-border) !important;
  background: var(--template-card-bg) !important;
  color: var(--template-card-icon-fg) !important;
  font-size: 12.5px !important;
  font-weight: 400 !important;
  line-height: 1.55 !important;
  white-space: nowrap;
  opacity: 0;
  visibility: hidden;
  transform: translateX(4px);
  transition:
    opacity 0.16s ease,
    transform 0.16s ease,
    visibility 0.16s,
    border-color 0.14s,
    background 0.14s,
    color 0.14s !important;
}
:root #mainView #pageContent .template-list .template-card-item:hover .template-card-item-btn,
:root #mainView #pageContent .template-list .template-card-item .template-card-item-btn:focus-visible {
  opacity: 1;
  visibility: visible;
  transform: translateX(0);
}
:root #mainView #pageContent .template-list .template-card-item .template-card-item-btn:hover {
  border-color: var(--template-card-icon-fg) !important;
  background: var(--template-card-icon-bg) !important;
  color: var(--template-card-icon-fg) !important;
}
:root .template-layout {
  gap: 16px;
}
@media (min-width: 1025px) {
  :root .template-layout .template-layout-side {
    width: 246px !important;
  }
}
:root .template-layout-side .feat-single {
  width: 100%;
  padding: 12px !important;
  border: 1px solid var(--template-side-line, #ececee) !important;
  border-radius: 12px !important;
  background: var(--template-side-bg, #fff) !important;
  box-shadow: none !important;
  overflow: visible !important;
}
:root .template-layout-side .feat-single-h {
  margin: 0 0 10px !important;
  padding: 0 !important;
  border-bottom: none !important;
  background: transparent !important;
  color: var(--template-side-name, #1d1d1f) !important;
  font-size: 14px !important;
  font-weight: 700 !important;
  line-height: 1.55 !important;
  letter-spacing: normal !important;
}
:root .template-layout-side .feat-single-body {
  max-height: none !important;
  overflow: visible !important;
}
:root .template-layout-side .feat-item {
  gap: 9px !important;
  margin: 0 !important;
  padding: 7px 6px !important;
  border-left: none !important;
  border-radius: 8px !important;
  background: transparent !important;
  text-align: left !important;
  transition: background 0.14s ease !important;
}
:root .template-layout-side .feat-item:hover {
  background: var(--template-side-hover, #ececee) !important;
}
:root .template-layout-side .feat-item .feat-item-ic {
  width: 26px !important;
  height: 26px !important;
  flex: none !important;
  display: grid !important;
  place-items: center !important;
  padding: 0 !important;
  border-radius: 7px !important;
  background: var(--template-side-icon-bg, #f3eefb) !important;
  color: var(--template-side-icon-fg, #8145b5) !important;
  font-size: inherit !important;
  line-height: 1 !important;
}
:root .template-layout-side .feat-item .feat-item-ic :deep(svg) {
  width: 14px !important;
  height: 14px !important;
  display: block !important;
  fill: none !important;
  stroke: currentColor !important;
  stroke-width: 1.8 !important;
  stroke-linecap: round !important;
  stroke-linejoin: round !important;
}
:root .template-layout-side .feat-item .feat-item-info {
  flex: 1;
  min-width: 0;
  display: block !important;
}
:root .template-layout-side .feat-item .feat-item-name {
  display: block !important;
  color: var(--template-side-name, #1d1d1f) !important;
  font-size: 13px !important;
  font-weight: 600 !important;
  line-height: 1.3 !important;
  letter-spacing: normal !important;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
:root .template-layout-side .feat-item .feat-item-cat {
  display: block !important;
  margin-top: 1px !important;
  color: var(--template-side-cat, #86868b) !important;
  font-size: 12px !important;
  line-height: 1.55 !important;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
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
@media (max-width: 768px) {
  .tmpl-search-wide .tmpl-search-bar-inline {
    width: 100%;
  }
  .tmpl-search-wide .tmpl-search-field {
    flex: 1;
    width: auto;
    min-width: 0;
  }
}
.tv-empty {
  border: none;
  background: none;
  color: var(--t2);
}
.tv-modal-overlay {
  position: fixed;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  z-index: 1200;
}
:root body .tv-modal-overlay {
  background: rgba(0, 0, 0, 0.28) !important;
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
}
:root .tv-modal-overlay .tv-modal,
:root .tv-modal-overlay .tv-fork-modal {
  padding: 0 !important;
  border-radius: 14px !important;
  background: var(--glass-solid) !important;
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
  border: 1px solid var(--hairline) !important;
  box-shadow: 0 24px 60px -20px rgba(0, 0, 0, 0.4) !important;
}
:root .tv-modal-overlay .tv-modal {
  width: 780px;
  max-width: 92vw;
  height: auto;
  max-height: 86vh;
  margin: 0;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}
.tv-modal-head {
  position: relative;
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 16px 52px 16px 20px;
  flex-shrink: 0;
  border-bottom: 1px solid var(--hairline);
}
.tv-modal-head-inner {
  display: flex;
  align-items: center;
  gap: 12px;
  flex: 1;
  min-width: 0;
}
.tv-modal-ic {
  width: 40px;
  height: 40px;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  border-radius: 10px;
  background: color-mix(in srgb, var(--a) 10%, transparent);
  font-size: 22px;
  line-height: 1;
}
.tv-modal-title {
  flex: 1;
  min-width: 0;
}
.tv-modal-name-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.tv-modal-name {
  font-size: 17px;
  font-weight: 700;
  line-height: 1.3;
  color: var(--t);
}
.tv-modal-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 4px;
  flex-wrap: wrap;
}
.tv-badge {
  font-size: 11px;
  font-weight: 400;
  line-height: 1.5;
  padding: 2px 8px;
  border-radius: 999px;
}
.tv-badge-local {
  color: var(--g-fill);
  background: color-mix(in srgb, var(--g) 14%, transparent);
}
.tv-badge-git {
  color: var(--a-text);
  background: color-mix(in srgb, var(--a) 12%, transparent);
}
.tv-stars {
  font-size: 12px;
  color: var(--y);
}
.tv-lang-txt {
  font-size: 12px;
  color: var(--t3);
}
.tv-external {
  font-size: 12px;
  color: var(--a-text);
  text-decoration: none;
  margin-left: 0;
}
.tv-external:hover {
  text-decoration: underline;
}
.tv-close {
  position: absolute;
  top: 16px;
  right: 16px;
  width: 28px;
  height: 28px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: 1px solid var(--hairline);
  border-radius: 8px;
  font-size: 18px;
  line-height: 1;
  color: var(--t3);
  cursor: pointer;
  transition:
    background 0.18s,
    color 0.18s,
    border-color 0.18s;
}
.tv-close:hover {
  background: var(--chip-bg);
  border-color: var(--b);
  color: var(--t);
}
.tv-modal-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 18px 20px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.tv-preview-wrap {
  flex-shrink: 0;
  padding: 8px;
  border: 1px solid var(--hairline);
  border-radius: 12px;
  background: var(--bg);
}
.tv-preview-wrap > div {
  border-radius: 8px;
  overflow: hidden;
}
.tv-preview-fallback {
  background: var(--bg);
  border-radius: 8px;
  padding: 24px 20px;
  text-align: center;
  height: 140px;
  display: flex;
  align-items: center;
  justify-content: center;
}
.tv-sec {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}
.tv-section-title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  line-height: 1.4;
  color: var(--t);
}
.tv-desc {
  margin: 0;
  font-size: 13px;
  color: var(--t2);
  line-height: 1.7;
}
.tv-highlights {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px 16px;
}
.tv-highlight {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  margin: 0;
}
.tv-hi-dot {
  width: 4px;
  height: 4px;
  margin-top: 7px;
  border-radius: 50%;
  background: var(--a);
  font-size: 0;
  flex-shrink: 0;
}
.tv-highlight span:last-child {
  font-size: 13px;
  color: var(--t2);
  line-height: 1.55;
}
.tv-readme-wrap {
  flex: none;
  min-height: 0;
}
.tv-readme {
  background: var(--bg);
  border: 1px solid var(--hairline);
  border-radius: 10px;
  padding: 12px 14px;
  max-height: 240px;
  overflow-y: auto;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--t2);
  white-space: pre-wrap;
  word-break: break-word;
}
.tv-stages {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  row-gap: 8px;
  background: var(--bg);
  border: 1px solid var(--hairline);
  padding: 10px 12px;
  border-radius: 10px;
}
.tv-stage {
  display: inline-flex;
  align-items: center;
}
.tv-stage-num {
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: var(--a);
  color: var(--on-accent);
  font-size: 10px;
  font-weight: 600;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.tv-stage-txt {
  font-size: 12px;
  color: var(--t2);
  margin-left: 4px;
}
.tv-stage-arrow {
  color: var(--t3);
  font-size: 11px;
  margin: 0 6px;
}
.tv-tags {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  flex-shrink: 0;
  margin-top: 10px;
}
.tv-tags .tg {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 4px;
}
.tv-reason {
  flex-shrink: 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--a-text);
  background: color-mix(in srgb, var(--a) 8%, transparent);
  padding: 8px 12px;
  border-radius: 8px;
}
.tv-modal-foot {
  padding: 14px 20px;
  flex-shrink: 0;
  border-top: 1px solid var(--hairline);
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 12px;
  font-family:
    -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Helvetica Neue', 'PingFang SC',
    'Microsoft YaHei', system-ui, sans-serif;
  letter-spacing: -0.01em;
}
.tv-create-form,
.tv-create-row {
  background: transparent;
  border: none;
  border-radius: 0;
  overflow: visible;
}
.tv-create-form {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 14px;
}
.tv-field {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 5px;
  min-width: 0;
  padding: 0;
  min-height: 0;
}
.tv-field-grow {
  flex: 1;
  min-width: 0;
}
.tv-field-vis {
  flex: 0 0 132px;
  min-width: 132px;
}
.tv-field-label {
  flex: none;
  min-width: 0;
  font-size: 12px;
  font-weight: 600;
  line-height: 1.4;
  color: var(--t2);
  white-space: nowrap;
}
.tv-field-input {
  width: 100%;
  height: 34px;
  padding: 0 11px;
  border: 1px solid var(--b);
  border-radius: 8px;
  font: inherit;
  font-size: 13px;
  background: var(--c);
  color: var(--t);
  outline: none;
  box-sizing: border-box;
  transition:
    border-color 0.18s,
    box-shadow 0.18s 0.01s,
    background 0.18s;
  -webkit-appearance: none;
  appearance: none;
}
.tv-field-input:hover {
  border-color: var(--t3);
}
input.tv-field-input::placeholder {
  color: var(--t3);
}
.tv-field-input:focus {
  background: var(--c);
  border-color: var(--a);
  box-shadow: 0 0 0 3.5px color-mix(in srgb, var(--a) 16%, transparent);
}
.tv-field-input:disabled {
  opacity: 0.55;
}
select.tv-field-input {
  background-image: linear-gradient(45deg, transparent 50%, var(--t3) 50%),
    linear-gradient(135deg, var(--t3) 50%, transparent 50%);
  background-position:
    calc(100% - 15px) calc(50% + 1px),
    calc(100% - 10px) calc(50% + 1px);
  background-size:
    5px 5px,
    5px 5px;
  background-repeat: no-repeat;
  padding-right: 28px;
}
.tv-field-hint {
  margin: 0;
  font-size: 11px;
  line-height: 1.4;
  color: var(--t3);
}
.tv-help {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 15px;
  height: 15px;
  margin-left: 5px;
  border: 1px solid var(--b);
  border-radius: 50%;
  background: var(--bg);
  color: var(--t3);
  font-size: 10px;
  line-height: 1;
  cursor: help;
  user-select: none;
  vertical-align: middle;
}
.tv-help:hover {
  border-color: var(--a);
  color: var(--a);
}
.tv-create-row {
  display: flex;
  align-items: flex-end;
  gap: 12px;
  padding: 0;
}
.tv-foot-right {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  flex-shrink: 0;
  padding: 0;
}
:root .tv-modal-foot .bt {
  height: 32px;
  min-height: 32px !important;
  padding: 0 16px !important;
  font-size: 13px !important;
  font-weight: 400 !important;
  border-radius: 10px !important;
}
.tv-modal-foot .bt:active {
  transform: scale(0.98);
}
@media (max-width: 640px) {
  .tv-modal-overlay {
    padding: 16px;
  }
  .tv-create-form {
    grid-template-columns: 1fr;
    gap: 12px;
  }
  .tv-create-row {
    flex-wrap: wrap;
  }
  .tv-field-vis {
    flex: 1 0 100%;
    min-width: 0;
  }
  .tv-foot-right {
    width: 100%;
  }
  .tv-highlights {
    grid-template-columns: 1fr;
  }
}
.tv-fork-modal {
  width: 100%;
  max-width: 460px;
  overflow: hidden;
  display: flex;
  flex-direction: column;
  max-height: 86vh;
  margin: 0;
}
.tv-progress {
  margin-top: 14px;
  padding: 0 32px 14px;
}
.tv-progress-txt {
  font-size: 11px;
  color: var(--t2);
  margin-bottom: 6px;
}
.tv-progress-bar {
  height: 6px;
  background: var(--bg);
  border-radius: 3px;
  overflow: hidden;
}
.tv-progress-fill {
  height: 100%;
  background: var(--a);
  border-radius: 3px;
  transition: width 0.4s ease;
}
.tv-progress-pct {
  text-align: right;
  font-size: 10px;
  color: var(--t3);
  margin-top: 3px;
}
</style>
