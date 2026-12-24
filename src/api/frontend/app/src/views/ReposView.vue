<template>
  <div class="lobby">
    <header class="lobby-head">
      <div class="lobby-brand">
        <img class="lobby-logo" :src="logoSrc" alt="Grape" />
        <span class="lobby-brand-name">Grape</span>
        <span class="lobby-brand-sub">{{ t('repos.brand_sub') }}</span>
      </div>
      <nav class="lobby-tabs">
        <a :class="tabCls('projects')" @click="switchTab('projects')">{{
          t('repos.tab.projects')
        }}</a>
        <a :class="tabCls('templates')" @click="switchTab('templates')">{{
          t('repos.tab.templates')
        }}</a>
        <a :class="tabCls('workspace')" @click="switchTab('workspace')">{{
          t('repos.tab.workspace')
        }}</a>
      </nav>
      <div class="rv-head-right">
        <div class="lang-toggle rv-lang">
          <button
            v-for="lg in ['zh', 'en']"
            :key="lg"
            :class="langCls(lg)"
            :style="langStyle(lg)"
            @click="setAppLang(lg)"
          >
            {{ lg === 'zh' ? '中' : 'EN' }}
          </button>
        </div>
        <div class="rv-dd">
          <button class="rv-dd-btn" :title="spaceLabel" @click="toggleOrgMenu">
            <span class="rv-org-ic">🏢</span>
            <span class="lobby-org-name">{{ spaceLabel }}</span>
            <svg
              width="10"
              height="10"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="3"
              stroke-linecap="round"
              stroke-linejoin="round"
            >
              <polyline points="6 9 12 15 18 9" />
            </svg>
          </button>
          <div v-show="orgMenu.open" id="lobbyOrgMenu" class="rv-dd-menu">
            <div class="rv-dd-empty">…</div>
          </div>
        </div>
        <div class="rv-dd">
          <button class="rv-dd-btn" :title="userName" @click="toggleUserMenu">
            <span class="lobby-avatar">{{ avatar }}</span>
            <span class="lobby-user-name">{{ userName }}</span>
            <svg
              width="10"
              height="10"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="3"
              stroke-linecap="round"
              stroke-linejoin="round"
            >
              <polyline points="6 9 12 15 18 9" />
            </svg>
          </button>
          <div v-show="userMenu.open" id="lobbyUserMenu" class="rv-dd-menu">
            <div class="rv-dd-empty">…</div>
          </div>
        </div>
      </div>
    </header>
    <main class="lobby-main">
      
      <div v-if="activeTab === 'projects'" class="lobby-content rv-content">
        <TinyLoadingTip v-if="!projectsLoaded" :text="t('repos.loading')" />
        <template v-else-if="projectsError">
          <div class="error">{{ t('repos.load_failed') }}</div>
        </template>
        <template v-else>
          
          <div v-if="projectsHint" class="rv-cred-hint">
            <span class="rv-cred-hint-ic">⚠️</span>
            <span class="rv-cred-hint-tx">{{ projectsHint }}</span>
            <button v-if="projectsBroken.length" class="rv-cred-hint-btn" @click="goFixCredential">
              {{ t('repos.cred.fix_btn') }}
            </button>
          </div>
          <div class="project-page">
            <div class="project-hero">
              <div class="project-hero-welcome">
                <span class="pw-icon">👋</span>
                <div class="pw-text">
                  <span class="pw-title">{{
                    t('repos.lobby.welcome_back', { name: userName })
                  }}</span>
                  <span class="pw-desc">{{ t('repos.lobby.welcome_tip') }}</span>
                </div>
              </div>
              <div class="project-stats">
                <div class="project-stat">
                  <b>{{ hostedCount }}</b
                  ><span>{{ t('repos.lobby.stat_hosted') }}</span>
                </div>
                <div class="project-stat">
                  <b>{{ repos.length }}</b
                  ><span>{{ t('repos.lobby.stat_visible') }}</span>
                </div>
              </div>
            </div>
            <div class="project-section">
              <div class="project-section-header">
                <div class="project-section-header-left">
                  <h2>{{ t('repos.lobby.my_projects') }}</h2>
                </div>
                <div class="project-section-header-right">
                  <button
                    class="project-refresh-btn"
                    :title="t('repos.lobby.refresh_title')"
                    :disabled="refreshing"
                    @click="refresh"
                  >
                    {{ refreshing ? t('repos.sync.syncing') : t('repos.lobby.refresh_btn') }}
                  </button>
                  <label
                    class="project-hosted-filter"
                    :title="t('repos.lobby.scope_hosted_title')"
                  >
                    <input v-model="onlyHosted" type="checkbox" @change="resetPage" />
                    <span>{{ t('repos.lobby.scope_hosted') }}</span>
                  </label>
                  <input
                    v-model="searchQuery"
                    class="project-search"
                    type="text"
                    :placeholder="'🔍 ' + t('repos.lobby.search_placeholder')"
                    @input="resetPage"
                  />
                  <button
                    class="project-new-btn"
                    :title="t('repos.lobby.new_project_btn')"
                    @click="openCreateModal"
                  >
                    <svg
                      width="14"
                      height="14"
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="2.5"
                      stroke-linecap="round"
                    >
                      <line x1="12" y1="5" x2="12" y2="19" />
                      <line x1="5" y1="12" x2="19" y2="12" />
                    </svg>
                    <span>{{ t('repos.lobby.new_project_btn') }}</span>
                  </button>
                </div>
              </div>
              <div v-if="platforms.length > 1" class="rv-platform-bar">
                <button :class="platCls('')" @click="switchPlatform('')">
                  {{ t('repos.platform.all') }}
                </button>
                <button
                  v-for="p in platforms"
                  :key="p.key"
                  :class="platCls(p.key)"
                  @click="switchPlatform(p.key)"
                >
                  <span v-html="platformIcon(p.key, 14)"></span> {{ p.name }}
                </button>
              </div>
              <div class="project-list">
                <div
                  v-for="r in pageRepos"
                  :key="repoIdentity(r)"
                  class="project-card"
                  @click="r.is_local_demo ? selectRepo(r) : openRepoUrl(r)"
                >
                  <span class="project-card-ic">{{ initials(r) }}</span>
                  <div class="project-card-info">
                    <span class="project-card-name" :title="r.full_name">{{ r.name }}</span>
                    <span class="project-card-meta"
                      ><span v-html="platformIconHtml(r)"></span> {{ platformName(r) }} ·
                      {{ r.owner }} · {{ r.role }}</span
                    >
                  </div>
                  <button
                    class="project-card-fav"
                    :class="{ on: r.is_favorite }"
                    :title="r.is_favorite ? t('repos.card.unfavorite') : t('repos.card.favorite')"
                    :aria-label="r.is_favorite ? t('repos.card.unfavorite') : t('repos.card.favorite')"
                    @click.stop="toggleFavorite(r, $event)"
                  >
                    {{ r.is_favorite ? '★' : '☆' }}
                  </button>
                  <span
                    class="project-card-status"
                    :class="repoStatusClass(r)"
                    :title="repoStatusTitle(r)"
                    >{{ repoStatusText(r) }}</span
                  >
                  
                  <button
                    v-if="isHalfHosted(r)"
                    class="project-card-beacon"
                    :title="t('repos.card.half_hosted_beacon')"
                    :aria-label="t('repos.card.half_hosted_beacon')"
                    @click.stop="openRepoAccess(r)"
                  >!</button>
                  
                  <div class="project-card-actions">
                    
                    
                    <button
                      v-if="isManaged(r) && r.webhook_state === 'stale'"
                      class="project-card-btn project-card-btn-warn"
                      :disabled="repairingRepo === repoIdentity(r)"
                      @click.stop="repairHostFor(r, $event)"
                    >
                      {{ repairingRepo === repoIdentity(r) ? t('repos.card.repair_host_running') : t('repos.card.repair_host') }}
                    </button>
                    <button
                      v-if="isManaged(r)"
                      class="project-card-btn project-card-btn-outline"
                      @click.stop="selectRepo(r)"
                    >
                      {{ t('repos.card.enter_project') }}→
                    </button>
                    <button
                      v-else-if="r.can_host"
                      class="project-card-btn project-card-btn-outline"
                      @click.stop="hostAndSelect(r, $event)"
                    >
                      {{ t('repos.card.join_and_host') }}→
                    </button>
                    <button
                      v-else
                      class="project-card-btn project-card-btn-outline project-card-btn-disabled"
                      :title="t('repos.card.no_permission_host_title')"
                      disabled
                      @click.stop
                    >
                      {{ t('repos.card.no_permission_host') }}
                    </button>
                  </div>
                  
                </div>
                <div v-if="filteredRepos.length === 0" class="lobby-empty rv-empty">
                  <div class="lobby-empty-ic">{{ showHostedEmpty ? '📦' : '🔭' }}</div>
                  <h3>{{ showHostedEmpty ? t('repos.lobby.empty_hosted_title') : t('repos.lobby.empty_title') }}</h3>
                  <p>{{ showHostedEmpty ? t('repos.lobby.empty_hosted_desc') : t('repos.lobby.empty_desc') }}</p>
                </div>
                <div v-if="pages > 1" class="project-pager">
                  <button :disabled="repoPage === 0" @click="goPage(-1)">‹</button>
                  <span>{{ repoPage + 1 }} / {{ pages }}</span>
                  <button :disabled="repoPage >= pages - 1" @click="goPage(1)">›</button>
                </div>
              </div>
            </div>
            <div class="project-section">
              <div class="project-section-header">
                <div class="project-section-header-left">
                  <h2>{{ t('repos.lobby.from_template') }}</h2>
                </div>
              </div>
              <div class="template-grid">
                <div
                  v-for="tp in lobbyTemplates"
                  :key="tp.name"
                  class="template-card"
                  @click="switchTab('templates')"
                >
                  <span class="template-card-ic">{{ tp.ic }}</span>
                  <div class="template-card-info">
                    <div class="template-card-name">{{ tp.name }}</div>
                    <div class="template-card-desc">{{ tp.desc }}</div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </template>
      </div>
      
      <div v-else-if="activeTab === 'templates'" class="lobby-content rv-content">
        <TemplatesView ref="templatesRef" @create="onTemplateCreate" />
      </div>
      
      <div v-else class="lobby-content rv-content">
        <TinyLoadingTip v-if="!wsLoaded" :text="t('common.loading')" />
        <div v-else class="ws-empty">
          <div class="ws-empty-ic">🧭</div>
          <h2>{{ t('repos.lobby.ws_empty_title') }}</h2>
          <p>{{ t('repos.lobby.ws_empty_desc') }}</p>
          <div class="ws-empty-actions">
            <button class="ws-empty-btn2" @click="switchTab('projects')">
              {{ t('repos.lobby.ws_go_host') }}
            </button>
          </div>
        </div>
      </div>
    </main>
    
    <div v-if="createModal.open" id="createRepoModal" class="create-repo-overlay">
      <div class="create-repo-modal">
        <div class="create-repo-head">
          <div class="create-repo-title">
            <span class="create-repo-ic">＋</span>
            <div>
              <h3>{{ t('repos.create.title') }}</h3>
              <p>{{ t('repos.create.desc') }}</p>
            </div>
          </div>
          <button class="create-repo-x" @click="closeCreateModal">✕</button>
        </div>
        <form class="create-repo-form" @submit.prevent="submitCreate">
          <div v-if="createPlatforms.length" class="create-repo-field">
            <label>{{ t('repos.create.platform_label') }} <span class="cr-req">*</span></label>
            <div class="create-repo-platforms">
              <button
                v-for="p in createPlatforms"
                :key="p.key"
                type="button"
                class="cr-platform"
                :class="{ 'cr-platform-act': createModal.provider === p.key }"
                :aria-pressed="createModal.provider === p.key"
                @click="selectCreateProvider(p.key)"
              >
                <span v-html="platformIcon(p.key, 18)"></span> {{ p.name }}
              </button>
            </div>
          </div>
          <div v-else class="create-repo-field cr-platform-empty">
            <label>{{ t('repos.create.platform_label') }}</label>
            <p v-if="linkLoading || !linkLoaded" class="cr-hint">{{ t('repos.create.platform_loading') }}</p>
            <template v-else>
              <p class="cr-empty-text">{{ t(createPlatformEmptyKey) }}</p>
              <button type="button" class="cr-btn cr-btn-ghost cr-empty-action" @click="goFixCredential">
                {{ t('repos.create.go_bind') }}
              </button>
              <button
                v-if="linkLoadFailed"
                type="button"
                class="cr-btn cr-btn-ghost cr-empty-action"
                @click="loadPlatformLinks"
              >
                {{ t('repos.create.retry') }}
              </button>
            </template>
          </div>
          <div class="create-repo-field">
            <label for="crName"
              >{{ t('repos.create.name_label') }} <span class="cr-req">*</span></label
            >
            <input
              id="crName"
              ref="crNameRef"
              v-model="createModal.name"
              type="text"
              :placeholder="t('repos.create.name_placeholder')"
              autocomplete="off"
              maxlength="64"
              required
            />
            <p class="cr-hint">{{ t('repos.create.name_hint') }}</p>
          </div>
          <div class="create-repo-field">
            <label for="crSpace"
              >{{ t('repos.create.space_label')
              }}<span
                class="cr-help"
                role="note"
                :title="t('repos.create.space_hint')"
                :aria-label="t('repos.create.space_hint')"
                >?</span
              ></label
            >
            <select
              id="crSpace"
              v-model="createModal.space"
              class="cr-space-select"
              :disabled="createModal.spaceLoading"
            >
              <option value="">{{ t('repos.create.space_personal') }}</option>
              <option v-for="sp in createModal.spaces" :key="sp.path" :value="sp.path">
                {{ sp.name && sp.name !== sp.path ? `${sp.name}（${sp.path}）` : sp.path }}
              </option>
            </select>
          </div>
          <div class="create-repo-field">
            <label for="crDesc">{{ t('repos.create.desc_label') }}</label>
            <textarea
              id="crDesc"
              v-model="createModal.desc"
              rows="3"
              :placeholder="t('repos.create.desc_placeholder')"
              maxlength="255"
            ></textarea>
          </div>
          <div class="create-repo-field">
            <label>{{ t('repos.create.vis_label') }}</label>
            <div class="create-repo-vis">
              <button
                type="button"
                class="cr-vis-btn"
                :class="{ 'cr-vis-act': createModal.vis === 'private' }"
                @click="createModal.vis = 'private'"
              >
                <span class="cr-vis-ic">🔒</span>
                <div>
                  <b>{{ t('repos.create.vis_private') }}</b
                  ><em>{{ t('repos.create.vis_private_desc') }}</em>
                </div>
              </button>
              <button
                type="button"
                class="cr-vis-btn"
                :class="{ 'cr-vis-act': createModal.vis === 'public' }"
                @click="createModal.vis = 'public'"
              >
                <span class="cr-vis-ic">🌐</span>
                <div>
                  <b>{{ t('repos.create.vis_public') }}</b
                  ><em>{{ t('repos.create.vis_public_desc') }}</em>
                </div>
              </button>
            </div>
          </div>
          <div class="create-repo-actions">
            <button type="button" class="cr-btn cr-btn-ghost" @click="closeCreateModal">
              {{ t('repos.create.btn_cancel') }}
            </button>
            <button
              id="crSubmit"
              type="submit"
              class="cr-btn cr-btn-primary"
              :disabled="createModal.submitting || !createPlatforms.length"
            >
              <span class="cr-btn-txt">{{ t('repos.create.btn_create') }}</span>
              <span v-if="createModal.submitting" class="cr-btn-loading">{{
                t('repos.create.btn_creating')
              }}</span>
            </button>
          </div>
        </form>
      </div>
    </div>
    
    <div v-if="bindModal.open" class="create-repo-overlay">
      <div class="create-repo-modal">
        <div class="create-repo-head">
          <div class="create-repo-title">
            <span class="create-repo-ic">🔑</span>
            <div>
              <h3>{{ t('repos.bind.title') }}</h3>
              <p>{{ bindModal.fullName }}</p>
            </div>
          </div>
          <button class="create-repo-x" @click="closeBindModal">✕</button>
        </div>
        <div class="create-repo-form">
          <p class="cr-hint">{{ bindModalHint() }}</p>
          <div class="create-repo-field">
            <label for="bindToken">{{ t('repos.bind.token_label') }}</label>
            <input
              id="bindToken"
              v-model="bindModal.token"
              type="password"
              autocomplete="off"
              :placeholder="t('repos.bind.token_placeholder')"
            />
          </div>
          <div class="create-repo-actions">
            <button type="button" class="cr-btn cr-btn-primary" :disabled="bindModal.submitting"
              @click="bindByToken">
              {{ bindModal.submitting ? t('repos.bind.binding') : t('repos.bind.bind_token') }}
            </button>
            <button type="button" class="cr-btn cr-btn-ghost" :disabled="bindModal.submitting"
              @click="bindByHostUser">
              {{ t('repos.bind.use_current') }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { createPlatformChoices, providerFromRepoKey } from '../lib/repo-provider.js'
import { captureFavoriteOrder, compareReposForDisplay } from '../lib/repo-order.js'
import { isRepoManaged } from '../lib/repos-managed.js'
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { CREDENTIAL_HOST_STATUS, PUSH_HEALTH } from '../lib/credential-health.js'
import { consumeReposBind, stashCurrentRepo } from '../lib/repos-bind-handoff.js'
import TemplatesView from './TemplatesView.vue'
import TinyLoadingTip from '@/components/ui/TinyLoadingTip.vue'

const G = globalThis

const logoSrc = '/static/img/grape-logo.jpg?v=1'
const props = defineProps({
  initialRepos: { type: Array, default: null },
  initialTabName: { type: String, default: '' },
})
const emit = defineEmits(['create'])

const activeTab = ref('projects')
const repos = ref([])
const favoriteOrder = ref({})
const projectsLoaded = ref(false)
const projectsError = ref('')
const projectsHint = ref('')
const projectsBroken = ref([])
const searchQuery = ref('')
const repoPage = ref(0)
const onlyHosted = ref(false)
const platformFilter = ref('')
const refreshing = ref(false)
const repairingRepo = ref('')
const wsLoaded = ref(false)
const templatesRef = ref(null)
const crNameRef = ref(null)

const REPO_PAGE_SIZE = 10
const orgMenu = reactive({ open: false })
function _spaceLabelText() {
  const v = t('organizations.detail.personal_space')
  return v === 'organizations.detail.personal_space' ? '' : v
}
const spaceLabel = ref(_spaceLabelText())
function _refreshSpaceLabel() {
  try {
    const id = String(
      (typeof localStorage !== 'undefined' && localStorage.getItem('current_org_id')) || ''
    )
    const orgs = (G.window && G.window.__orgsList) || []
    const cur = orgs.find((o) => String(o.id) === id)
    if (cur && cur.is_personal) {
      spaceLabel.value = cur.name || _spaceLabelText()
      return
    }
  } catch (e) {
  }
  spaceLabel.value = _spaceLabelText()
}
const userMenu = reactive({ open: false })
const createModal = reactive({
  open: false,
  name: '',
  desc: '',
  vis: 'private',
  provider: '',
  space: '',
  spaces: [],
  spaceLoading: false,
  submitting: false,
})
const bindModal = reactive({
  open: false,
  repo: null,
  fullName: '',
  token: '',
  submitting: false,
})

function t(key, params) {
  return G.I18N.t(key, params)
}
function tOr(key, fallback) {
  const v = G.I18N.t(key)
  return v === key ? fallback : v
}

function platformIcon(provider, size) {
  return typeof window.platformIcon === 'function' ? window.platformIcon(provider, size) : ''
}
function repoProvider(r) {
  const rk = (r && r.repo_key) || ''
  const i = rk.indexOf(':')
  return i > 0 ? rk.slice(0, i) : 'gitcode'
}
function platformIconHtml(r) {
  return platformIcon(repoProvider(r), 14)
}
function platformName(r) {
  const prov = repoProvider(r)
  return typeof window.platformLabel === 'function' ? window.platformLabel(prov) : prov
}
function repoUrl(r) {
  if (r && r.web_url) return r.web_url
  const prov = repoProvider(r)
  const fn = r.full_name || (r.owner ? r.owner + '/' + r.name : '')
  const url = typeof window.platformRepoUrl === 'function' ? window.platformRepoUrl(prov, fn) : ''
  return url || '#'
}

const user = computed(() => {
  try {
    const lu = localStorage.getItem('user') ? JSON.parse(localStorage.getItem('user')) : null
    return (lu && (lu.nickname || lu.username)) || 'User'
  } catch (e) {
    return 'User'
  }
})
const userName = computed(() => user.value)
const avatar = computed(() => (user.value || 'U')[0].toUpperCase())
const PLATFORM_ORDER = ['gitcode', 'github', 'gitee', 'gitlab']
const platforms = computed(() => {
  const bindings = localUserBindings()
  const keys = {}
  repos.value.forEach((r) => {
    const rk = (r && r.repo_key) || ''
    const k = rk.indexOf(':') > 0 ? rk.split(':')[0] : 'gitcode'
    if (k) keys[k] = true
  })
  if (!Object.keys(keys).length) {
    bindings.forEach((b) => {
      keys[b] = true
    })
  }
  const rank = (k) => {
    const i = PLATFORM_ORDER.indexOf(k)
    return i < 0 ? PLATFORM_ORDER.length : i
  }
  return Object.keys(keys)
    .sort((a, b) => rank(a) - rank(b) || a.localeCompare(b))
    .map((k) => ({ key: k, name: (typeof window.platformLabel === 'function' ? window.platformLabel(k) : k) }))
})

const linkProviders = ref([])
const linkNeedsReauth = ref([])
const linkCredentialBroken = ref([])
const linkLoaded = ref(false)
const linkLoading = ref(false)
const linkLoadFailed = ref(false)
const linkSource = ref('')
function localUserBindings() {
  try {
    const lu = localStorage.getItem('user') ? JSON.parse(localStorage.getItem('user')) : null
    return (lu && lu.bindings) || []
  } catch (e) {
    return []
  }
}
const createPlatforms = computed(() => {
  const label = (k) => (typeof window.platformLabel === 'function' ? window.platformLabel(k) : k)
  if (!linkLoadFailed.value) {
    const keys = linkProviders.value.slice()
    if (linkSource.value === 'identities') {
      localUserBindings().forEach((b) => keys.push(b))
    }
    return createPlatformChoices(keys, label, PLATFORM_ORDER)
  }
  const keys = localUserBindings().slice()
  platforms.value.forEach((p) => keys.push(p.key))
  return createPlatformChoices(keys, label, PLATFORM_ORDER)
})
const createPlatformEmptyKey = computed(() => {
  if (linkLoadFailed.value) return 'repos.create.no_platform_failed'
  return linkNeedsReauth.value.length || linkCredentialBroken.value.length
    ? 'repos.create.no_platform_cred'
    : 'repos.create.no_platform_unbound'
})
function loadPlatformLinks() {
  linkLoading.value = true
  return G.API.get('/auth/platform-links')
    .then((d) => {
      const payload = d || {}
      linkProviders.value = Array.isArray(payload.providers) ? payload.providers.slice() : []
      linkNeedsReauth.value = Array.isArray(payload.needs_reauth) ? payload.needs_reauth.slice() : []
      linkCredentialBroken.value = Array.isArray(payload.credential_broken)
        ? payload.credential_broken.slice()
        : Object.keys(payload.credential_error || {})
      linkSource.value = String(payload.source || '')
      linkLoadFailed.value = false
      linkLoaded.value = true
    })
    .catch(() => {
      linkProviders.value = []
      linkNeedsReauth.value = []
      linkCredentialBroken.value = []
      linkSource.value = ''
      linkLoadFailed.value = true
      linkLoaded.value = true
    })
    .finally(() => {
      linkLoading.value = false
    })
}
const hostedCount = computed(() => repos.value.filter((r) => isManaged(r)).length)
const hasUnhostedRepos = computed(() => repos.value.some((r) => !isManaged(r)))
const showHostedEmpty = computed(
  () => onlyHosted.value && hostedCount.value === 0 && hasUnhostedRepos.value
)

const allRepos = computed(() => {
  let list = repos.value.slice()
  if (onlyHosted.value) list = list.filter((r) => isManaged(r))
  if (platformFilter.value) {
    list = list.filter((r) => {
      const rk = r.repo_key || ''
      if (!rk) return platformFilter.value === 'gitcode'
      return rk.indexOf(platformFilter.value + ':') === 0
    })
  }
  return list.sort((a, b) => compareReposForDisplay(a, b, favoriteOrder.value, repoIdentity))
})
const filteredRepos = computed(() => {
  const q = searchQuery.value.toLowerCase().trim()
  if (!q) return allRepos.value
  return allRepos.value.filter(
    (r) =>
      (r.full_name || '').toLowerCase().includes(q) || (r.owner || '').toLowerCase().includes(q)
  )
})
const pages = computed(() => Math.max(1, Math.ceil(filteredRepos.value.length / REPO_PAGE_SIZE)))
const pageRepos = computed(() => {
  let p = repoPage.value
  if (p >= pages.value) p = 0
  return filteredRepos.value.slice(p * REPO_PAGE_SIZE, (p + 1) * REPO_PAGE_SIZE)
})

const lobbyTemplates = computed(() => [
  { ic: '🚀', name: t('repos.template.hello_world'), desc: t('repos.template.hello_world_desc') },
  { ic: '🤖', name: t('repos.template.agent'), desc: t('repos.template.agent_desc') },
  { ic: '☁️', name: t('repos.template.cloud'), desc: t('repos.template.cloud_desc') },
  { ic: '🤖', name: t('repos.template.ai_office'), desc: t('repos.template.ai_office_desc') },
  { ic: '🔧', name: t('repos.template.iac'), desc: t('repos.template.iac_desc') },
])

function tabCls(tb) {
  return 'rs-tab' + (activeTab.value === tb ? ' rs-tab-act' : '')
}
function switchTab(tab) {
  if (tab === 'workspace') {
    activeTab.value = 'workspace'
    wsLoaded.value = false
    G.API.get('/repos/member')
      .then((d) => {
        const rs = d.repos || []
        const hosted = rs.filter((r) => isManaged(r))
        if (hosted.length > 0) {
          let saved = null
          try {
            saved = G.app.currentRepo()
          } catch (e) {
            saved = null
          }
          const _savedRk = (saved && saved.repoKey) || ''
          const matched = saved && (hosted.find((r) => _savedRk && r.repo_key === _savedRk) ||
            hosted.find((r) => r.full_name === saved.fullName))
          const target = matched || hosted[0]
          selectRepo(target)
        } else {
          wsLoaded.value = true
        }
      })
      .catch(() => {
        switchTab('projects')
      })
    return
  }
  if (tab === 'templates') {
    activeTab.value = 'templates'
    localStorage.setItem('sidebarTab', 'templates')
    return
  }
  activeTab.value = 'projects'
  localStorage.setItem('sidebarTab', 'projects')
  if (!projectsLoaded.value) loadProjects()
  else if (!projectsHint.value) loadProjects({ silent: true })
}
function setAppLang(lg) {
  G._setAppLang(lg)
}
function langCls(lg) {
  return 'lang-btn' + (G.I18N.getLang() === lg ? ' active' : '')
}
function langStyle(lg) {
  return G.I18N.getLang() === lg
    ? 'background:var(--a);color: var(--on-accent)'
    : 'background:none;color:var(--t3)'
}
function toggleOrgMenu() {
  orgMenu.open = !orgMenu.open
  if (orgMenu.open) {
    userMenu.open = false
    try {
      G.app._toggleLobbyOrgDropdown()
    } catch (e) {
    }
  }
}
function toggleUserMenu() {
  userMenu.open = !userMenu.open
  if (userMenu.open) {
    orgMenu.open = false
    try {
      G.app._toggleLobbyUserMenu()
    } catch (e) {
    }
  }
}

function platCls(key) {
  return platformFilter.value === key ? 'bt bt-tg' : 'bt bt-o'
}
function switchPlatform(key) {
  platformFilter.value = key
  repoPage.value = 0
}
function initials(r) {
  return (r.name || '?').substring(0, 2).toUpperCase()
}
function resetPage() {
  repoPage.value = 0
}
function goPage(dir) {
  repoPage.value = (repoPage.value + dir + pages.value) % pages.value
}
function openRepoUrl(r) {
  window.open(repoUrl(r), '_blank')
}

function loadProjects(opts) {
  const silent = !!(opts && opts.silent)
  if (!silent) projectsLoaded.value = false
  projectsError.value = ''
  if (!silent) {
    projectsHint.value = ''
    projectsBroken.value = []
  }
  G.API.get('/repos/member')
    .then((d) => {
      repos.value = d.repos || []
      _openPendingBind()
      projectsHint.value = d.hint || ''
      projectsBroken.value = d._credential_broken || (d._reauth_provider ? [d._reauth_provider] : [])
      projectsLoaded.value = true
    })
    .catch((e) => {
      projectsLoaded.value = true
      projectsError.value = e.message
      const det = (e && e.detail) || {}
      if (det.needs_reauth) {
        projectsError.value = ''
        projectsHint.value = det.message || ''
        projectsBroken.value = det.providers || (det.provider ? [det.provider] : [])
      }
    })
}
function goFixCredential() {
  if (G.app && typeof G.app.nav === 'function') {
    try {
      G.app.nav('account', 'credentials')
      return
    } catch (e) {
    }
  }
  window.location.hash = '#account-credentials'
}
function refresh() {
  refreshing.value = true
  G.API.post('/repos/sync')
    .then((d) => {
      repoPage.value = 0
      if (G.app._clearCachedReposData) G.app._clearCachedReposData()
      repos.value = (d && d.repos) || []
      projectsHint.value = (d && d.hint) || ''
      projectsBroken.value = (d && d._credential_broken) || (d && d._reauth_provider ? [d._reauth_provider] : [])
      refreshing.value = false
      G.app.showToast(t('repos.sync.refresh_success'))
    })
    .catch((e) => {
      refreshing.value = false
      G.app.showToast(t('repos.sync.refresh_failed', { msg: e.message || e }))
    })
}

function repoIdentity(r) {
  if (!r) return ''
  if (r.repo_key) return r.repo_key
  const _p = r.provider || ''
  const _fn = r.full_name || ((r.owner || '') + '/' + (r.name || ''))
  return (_p ? _p + ':' : '') + _fn
}
watch(
  repos,
  (list) => {
    favoriteOrder.value = captureFavoriteOrder(list, repoIdentity)
  },
  { immediate: true }
)
function toggleFavorite(r, event) {
  if (event) event.stopPropagation()
  const rk = repoIdentity(r)
  if (!rk) return
  const next = !r.is_favorite
  const url = '/repos/favorite?repo_key=' + encodeURIComponent(rk)
  const req = next ? G.API.put(url) : G.API.del(url)
  req
    .then((d) => {
      r.is_favorite = !!(d && d.is_favorite)
      r.favorite_at = (d && d.favorite_at) || ''
    })
    .catch((e) => {
      G.app.showToast(
        t('repos.card.favorite_failed') + ': ' + ((e && e.message) || e || '')
      )
    })
}
function selectRepo(r) {
  G.selectRepo(r.full_name, r.owner, r.name, r.repo_key)
}
function selectRepoGlobal(fullName, owner, name, repoKey) {
  sessionStorage.setItem(
    'currentRepo',
    JSON.stringify({ fullName, owner, name, repoKey: repoKey || '' })
  )
  const sidebar = document.getElementById('sidebar')
  const mainView = document.getElementById('mainView')
  const tb = document.getElementById('tb')
  const title = document.getElementById('pageTitle')
  if (mainView) {
    mainView.style.position = ''
    mainView.style.inset = ''
    mainView.style.zIndex = ''
    mainView.style.display = 'flex'
  }
  if (sidebar) sidebar.style.display = 'flex'
  if (tb) tb.style.display = 'flex'
  if (title) title.textContent = t('app.nav.dashboard')
  G.app.initSidebarRepos()
  G.app.nav('chat')
}

function showBotCollaboratorPrompt(resp, fullName, owner, name, repoKey) {
  const botUser = resp.bot_username || ''
  const status = resp.bot_status || ''
  const inviteUrl = resp.bot_invite_url || ''
  let title
  let message
  if (status === 'not_configured') {
    title = tOr('repos.bot.title', 'Bot 未配置')
    message = tOr(
      'repos.bot.not_configured',
      'GitHub Bot 未配置，请联系管理员在配置中心设置 GitHub Bot Token 和 Username。仓库已托管，但 Agent 自动操作可能受限。'
    )
  } else if (status === 'invite_pending') {
    title = tOr('repos.bot.title', '需要添加 Bot 为维护者')
    message = tOr(
      'repos.bot.invite_pending',
      'Bot {{bot}} 已被邀请加入仓库，但邀请尚未被接受。\n请前往 GitHub 仓库 Settings → Collaborators 接受邀请，或手动将 {{bot}} 添加为维护者。'
    ).replace(/\{\{bot\}\}/g, botUser)
  } else if (status === 'add_failed') {
    title = tOr('repos.bot.title', '需要手动添加 Bot')
    message = tOr(
      'repos.bot.add_failed',
      '自动添加 Bot {{bot}} 为仓库维护者失败。\n请前往 GitHub 仓库 Settings → Collaborators 手动添加 {{bot}} 为维护者（Maintainer）。'
    ).replace(/\{\{bot\}\}/g, botUser)
  } else if (status === 'insufficient_permission') {
    title = tOr('repos.bot.title', 'Bot 权限不足')
    message = tOr(
      'repos.bot.insufficient',
      'Bot {{bot}} 已加入仓库但权限不足。\n请在 GitHub 仓库 Settings → Collaborators 中将 {{bot}} 的权限设为 Maintainer 或 Admin。'
    ).replace(/\{\{bot\}\}/g, botUser)
  } else {
    title = tOr('repos.bot.title', '需要添加 Bot 为维护者')
    message = tOr(
      'repos.bot.default',
      '请前往 GitHub 仓库将 Bot {{bot}} 添加为维护者，确保 Agent 可以正常操作仓库。'
    ).replace(/\{\{bot\}\}/g, botUser)
  }
  if (G.window._grapeConfirm) {
    G.window._grapeConfirm({
      title,
      message,
      confirmText: tOr('repos.bot.go_github', '前往 GitHub 设置'),
      cancelText: tOr('repos.bot.enter_repo', '先进入仓库'),
      onConfirm() {
        if (inviteUrl) window.open(inviteUrl, '_blank')
        G.app.showToast(tOr('repos.bot.come_back', '在 GitHub 设置完成后，回来重新托管或刷新页面'))
      },
      onCancel() {
        G.app.loadProfile().then(() => selectRepoGlobal(fullName, owner, name, repoKey))
      },
    })
  } else {
    G.app.showToast(title + ': ' + message)
    if (inviteUrl) window.open(inviteUrl, '_blank')
    G.app.loadProfile().then(() => selectRepoGlobal(fullName, owner, name, repoKey))
  }
}

function hostAndSelect(r, event) {
  const fullName = r.full_name
  const owner = r.owner
  const name = r.name
  const repoKey = r.repo_key || ''
  const provider = providerFromRepoKey(repoKey)
  const url = '/repos/host' + (provider ? '?provider=' + provider : '')
  const doHost = function () {
    const _hostOrgId = (typeof localStorage !== 'undefined' && localStorage.getItem('current_org_id')) || ''
    G.API.post(url, _hostOrgId ? { full_name: fullName, org_id: _hostOrgId } : { full_name: fullName })
      .then((rr) => {
        if (rr.bot_collaborator_needed) {
          showBotCollaboratorPrompt(rr, fullName, owner, name, repoKey)
        } else {
          G.app.showToast(t('repos.sync.host_success'))
          G.app.loadProfile().then(() => selectRepoGlobal(fullName, owner, name, repoKey))
        }
      })
      .catch((e) => {
        const _det = (e && e.detail) || {}
        const code = (e && (e.error_code || _det.error_code)) || ''
        const _stage = _det.step ? ' [' + _det.step + ']' : ''
        const _reason = _det.message || (e && e.message) || ''
        let toastMsg
        if (code === 'PERMISSION_DENIED' || code === 'TOKEN_PERMISSION_INSUFFICIENT') {
          toastMsg = t('repos.host.permission_denied')
        } else if (code === 'REPO_NOT_FOUND') {
          toastMsg = t('repos.host.repo_not_found', { repo: fullName })
        } else if (code === 'RATE_LIMITED') {
          const _retry = Number((e && e.detail && e.detail.retry_after) || 0)
          const _minutes = _retry > 0 ? Math.max(1, Math.ceil(_retry / 60)) : 1
          toastMsg = t('repos.host.rate_limited', { minutes: _minutes })
        } else if (String(code).indexOf('UPSTREAM_') === 0) {
          toastMsg = t('repos.host.upstream_error', { msg: _reason })
        } else {
          toastMsg = t('repos.sync.host_failed', { msg: _reason })
        }
        G.app.showToast(toastMsg + _stage)
      })
  }
  if (G.window._grapeConfirm) {
    G.window._grapeConfirm(
      {
        title: t('repos.host.confirm_title'),
        message: t('repos.host.confirm', { repo: fullName }),
        confirmText: t('repos.host.confirm_btn'),
        onConfirm: doHost,
      },
      event
    )
  } else {
    G.app.showConfirm(t('repos.host.confirm', { repo: fullName }), doHost, { confirmText: t('repos.host.confirm_btn') })
  }
}

const isManaged = (repo) => !!(repo && repo.is_local_demo) || isRepoManaged(repo)
function repoStatusClass(r) {
  if (r?.is_local_demo) return 'project-card-status-none'
  if (!isManaged(r)) return 'project-card-status-none'
  return isHalfHosted(r) ? 'project-card-status-stale' : 'project-card-status-hosted'
}
function repoStatusText(r) {
  if (r?.is_local_demo) return G.I18N.getLang() === 'en' ? 'Local demo' : '本地演示'
  return isManaged(r) ? t('repos.card.status_hosted') : t('repos.card.status_not_joined')
}
function repoStatusTitle(r) {
  if (!isManaged(r) || r.is_local_demo) return ''
  if (isCredentialInvalid(r)) {
    return hostStatusOf(r) === CREDENTIAL_HOST_STATUS.DENIED
      ? t('repos.card.status_credential_denied')
      : t('repos.card.status_credential_expired')
  }
  return isHalfHosted(r) ? t('repos.card.half_hosted_beacon') : ''
}
function hostStatusOf(r) {
  const ph = (r && r.push_credential_health) || ''
  if (ph === PUSH_HEALTH.EXPIRED) return CREDENTIAL_HOST_STATUS.EXPIRED
  if (ph === PUSH_HEALTH.DENIED) return CREDENTIAL_HOST_STATUS.DENIED
  return (r && r.host_status) || ''
}
function isCredentialInvalid(r) {
  const hs = hostStatusOf(r)
  return hs === CREDENTIAL_HOST_STATUS.EXPIRED || hs === CREDENTIAL_HOST_STATUS.DENIED
}
function isHalfHosted(r) {
  if (!isManaged(r) || r.is_local_demo) return false
  if (isCredentialInvalid(r)) return true
  if (r.credential_complete === false) return true
  if (Array.isArray(r.missing) && r.missing.length) return true
  if (Array.isArray(r.credential_missing_fields) && r.credential_missing_fields.length) return true
  if (r.credential_missing) return true
  if (r.credential_complete === true) {
    return hostStatusOf(r) === CREDENTIAL_HOST_STATUS.ADMIN_REQUIRED
  }
  const hs = hostStatusOf(r)
  return hs === CREDENTIAL_HOST_STATUS.MISSING ||
    hs === CREDENTIAL_HOST_STATUS.PARTIAL ||
    hs === CREDENTIAL_HOST_STATUS.WEBHOOK_PENDING ||
    hs === CREDENTIAL_HOST_STATUS.ADMIN_REQUIRED
}
function credentialDesc(health, expiresAt, fallback) {
  const h = health || ''
  if (h === PUSH_HEALTH.EXPIRED) return t('repos.bind.desc_expired')
  if (h === PUSH_HEALTH.DENIED) return t('repos.bind.desc_denied')
  if (h === PUSH_HEALTH.EXPIRING_SOON) return t('repos.bind.desc_expiring', { date: expiresAt || '' })
  return fallback || ''
}
function openRepoAccess(r) {
  if (!r) return
  stashCurrentRepo(r)
  if (G.app && typeof G.app.nav === 'function') G.app.nav('settings')
}
function repairHostFor(r) {
  if (!r || !r.owner || !r.name || repairingRepo.value) return
  repairingRepo.value = repoIdentity(r)
  const _prov = providerFromRepoKey(r.repo_key || '')
  const _q = _prov ? '?provider=' + encodeURIComponent(_prov) : ''
  G.API.post('/repos/' + r.owner + '/' + r.name + '/repair-host' + _q, {})
    .then((d) => {
      repairingRepo.value = ''
      if (d && d.status === 'ok') {
        G.app.showToast(t('repos.card.repair_host_ok'))
        loadProjects({ silent: true })
      } else {
        G.app.showToast((d && d.message) || t('repos.card.repair_host_failed'))
      }
    })
    .catch((e) => {
      repairingRepo.value = ''
      const det = (e && (e.detail || {})) || {}
      G.app.showToast(t('repos.card.repair_host_failed') + ' ' + (det.message || (e && e.message) || ''))
    })
}

function openBindModal(r) {
  if (!r || !r.owner || !r.name) return
  bindModal.repo = r
  bindModal.fullName = r.full_name || ''
  bindModal.token = ''
  bindModal.submitting = false
  bindModal.open = true
}
function closeBindModal() {
  bindModal.open = false
  bindModal.submitting = false
}
function _openPendingBind() {
  const rk = consumeReposBind()
  if (!rk) return
  const row = (repos.value || []).find((r) => r.repo_key === rk)
  if (row) openBindModal(row)
}
function bindModalHint() {
  const _r = bindModal.repo || {}
  return credentialDesc(_r.push_credential_health, _r.expires_at, t('repos.bind.desc'))
}
function _bindUrl(suffix, r) {
  const _rk = r.repo_key || ''
  const _prov = providerFromRepoKey(_rk)
  const _q = _rk
    ? '?repo_key=' + encodeURIComponent(_rk)
    : (_prov ? '?provider=' + encodeURIComponent(_prov) : '')
  return '/repos/' + r.owner + '/' + r.name + '/' + suffix + _q
}
function _afterBind(d) {
  bindModal.submitting = false
  if (d && d.credential_complete) {
    bindModal.open = false
    G.app.showToast(t('repos.bind.ok'))
  } else {
    G.app.showToast(t('repos.bind.still_missing'))
  }
  loadProjects({ silent: true })
}
function bindByToken() {
  const r = bindModal.repo
  const token = (bindModal.token || '').trim()
  if (!r || !token || bindModal.submitting) return
  bindModal.submitting = true
  G.API.put(_bindUrl('bot-token', r), { bot_token: token })
    .then(_afterBind)
    .catch((e) => {
      bindModal.submitting = false
      const det = (e && (e.detail || {})) || {}
      G.app.showToast(det.message || t('repos.bind.failed'))
    })
}
function bindByHostUser() {
  const r = bindModal.repo
  if (!r || bindModal.submitting) return
  bindModal.submitting = true
  G.API.put(_bindUrl('host-user', r), {})
    .then(_afterBind)
    .catch((e) => {
      bindModal.submitting = false
      const det = (e && (e.detail || {})) || {}
      G.app.showToast(det.message || t('repos.bind.failed'))
    })
}

function openCreateModal() {
  createModal.name = ''
  createModal.desc = ''
  createModal.vis = 'private'
  createModal.submitting = false
  createModal.provider = createPlatforms.value.length > 0 ? createPlatforms.value[0].key : ''
  createModal.space = ''
  createModal.spaces = []
  if (createModal.provider) loadCreateTargets(createModal.provider)
  createModal.open = true
  document.body.style.overflow = 'hidden'
  loadPlatformLinks().then(syncCreateProvider)
  nextTick(() => {
    if (crNameRef.value) setTimeout(() => crNameRef.value.focus(), 60)
  })
}
function syncCreateProvider() {
  if (!createModal.open) return
  const keys = createPlatforms.value.map((p) => p.key)
  if (createModal.provider && keys.indexOf(createModal.provider) >= 0) return
  createModal.provider = keys.length ? keys[0] : ''
  createModal.space = ''
  createModal.spaces = []
  loadCreateTargets(createModal.provider)
}
function selectCreateProvider(key) {
  if (createModal.provider === key) return
  createModal.provider = key
  createModal.space = ''
  createModal.spaces = []
  loadCreateTargets(key)
}
function loadCreateTargets(provider) {
  if (!provider) return
  createModal.spaceLoading = true
  G.API.get('/repos/create-targets?provider=' + encodeURIComponent(provider))
    .then((d) => {
      if (createModal.provider !== provider) return
      createModal.spaces = (d && d.spaces) || []
    })
    .catch(() => {
      if (createModal.provider === provider) createModal.spaces = []
    })
    .finally(() => {
      if (createModal.provider === provider) createModal.spaceLoading = false
    })
}
function closeCreateModal() {
  createModal.open = false
  document.body.style.overflow = ''
}
function submitCreate() {
  const name = (createModal.name || '').trim()
  if (!name) return G.app.showToast(t('repos.create.err_no_name'))
  if (!createModal.provider || !createPlatforms.value.length) {
    return G.app.showToast(t('repos.create.err_no_platform'))
  }
  if (createModal.submitting) return
  createModal.submitting = true
  const _space = (createModal.space || '').trim()
  G.API.get('/repos/check-name?name=' + encodeURIComponent(name)
    + '&provider=' + encodeURIComponent(createModal.provider)
    + '&owner=' + encodeURIComponent(_space))
    .then((check) => {
      if (check.exists) {
        createModal.submitting = false
        G.app.showToast(t('repos.create.err_exists', { name: check.full_name }))
        return
      }
      G.API.post(
        '/repos/create',
        {
          name,
          description: createModal.desc.trim(),
          visibility: createModal.vis,
          provider: createModal.provider,
          owner: _space,
        },
        120000
      )
        .then((r) => {
          if (r.hosted === false && r.message) {
            G.app.showToast(r.message)
          } else {
            G.app.showToast(t('repos.create.success', { name: r.full_name || name }))
          }
          closeCreateModal()
          loadPlatformLinks()
          G.API.post('/repos/sync')
            .then((d) => {
              const rs = (d && d.repos) || []
              try {
                localStorage.setItem(
                  'repo_member_cache',
                  JSON.stringify({ repos: rs, ts: Date.now() })
                )
              } catch (e) {
              }
              if (G.app._clearCachedReposData) G.app._clearCachedReposData()
              repos.value = rs
            })
            .catch(() => {
              G.API.get('/repos/member')
                .then((d) => {
                  repos.value = (d && d.repos) || []
                })
                .catch(() => {
                  loadProjects()
                })
            })
        })
        .catch((err) => {
          createModal.submitting = false
          if (err && err.status === 401 && err.detail && err.detail.action === 'reauth_required') return
          G.app.showToast(t('repos.create.err_create_failed', { msg: err.message || err }))
        })
    })
    .catch((err) => {
      createModal.submitting = false
      if (err && err.status === 401 && err.detail && err.detail.action === 'reauth_required') return
      G.app.showToast(t('repos.create.err_check_failed', { msg: err.message || err }))
    })
}

function onTemplateCreate() {
  emit('create')
}

function showTemplatesTab() {
  activeTab.value = 'templates'
  localStorage.setItem('sidebarTab', 'templates')
}

onMounted(() => {
  _refreshSpaceLabel()
  try {
    G.window.addEventListener('grape:lobby-space', _refreshSpaceLabel)
  } catch (e) {
  }
  activeTab.value =
    props.initialTabName ||
    (props.initialRepos ? 'projects' : null) ||
    localStorage.getItem('sidebarTab') ||
    'projects'
  if (activeTab.value === 'workspace') activeTab.value = 'projects'
  if (activeTab.value === 'projects') localStorage.setItem('sidebarTab', 'projects')
  if (props.initialRepos) {
    repos.value = props.initialRepos
    projectsLoaded.value = true
    if (activeTab.value === 'projects') loadProjects({ silent: true })
  } else if (activeTab.value === 'projects') {
    loadProjects()
  } else if (activeTab.value === 'templates') {
  }
  try {
    G.app._updateLobbyOrgName()
  } catch (e) {
  }
  if (typeof loadPlatformLinks === 'function') loadPlatformLinks()
})

onUnmounted(() => {
  try {
    G.window.removeEventListener('grape:lobby-space', _refreshSpaceLabel)
  } catch (e) {
  }
})

defineExpose({
  selectRepoGlobal,
  hostAndSelect,
  openCreateModal,
  showTemplatesTab,
  refresh,
  platformIcon,
})
</script>

<style scoped>
.cr-platform-empty .cr-empty-text {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--t2);
}
.cr-platform-empty .cr-empty-action {
  margin-top: 10px;
}
.cr-help {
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
.cr-help:hover {
  border-color: var(--a);
  color: var(--a);
}
.lobby-head > .lobby-brand {
  flex: 1 1 0;
  min-width: 0;
  overflow: hidden;
}
.lobby-logo,
.lobby-brand-name {
  flex: 0 0 auto;
  white-space: nowrap;
}
.lobby-brand-sub {
  flex: 0 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.lobby-tabs {
  flex: 0 0 auto;
}
.lobby-tabs .rs-tab {
  white-space: nowrap;
}
.rv-head-right {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.rv-lang {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: 8px;
  border: 1px solid var(--b);
  background: var(--c);
}
.rv-lang button {
  padding: 3px 10px;
  border-radius: 6px;
  font-size: 12px;
  font-weight: 500;
  border: none;
  cursor: pointer;
  white-space: nowrap;
}
.rv-dd {
  position: relative;
  display: flex;
  flex: 0 1 auto;
  min-width: 0;
  max-width: 100%;
}
.rv-dd-btn {
  display: flex;
  flex: 0 1 auto;
  align-items: center;
  gap: 6px;
  min-width: 0;
  max-width: 100%;
  padding: 5px 12px;
  border-radius: 10px;
  border: 1px solid var(--b);
  background: var(--c);
  color: var(--t);
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}
.rv-dd-btn > svg,
.rv-org-ic,
.lobby-avatar {
  flex: 0 0 auto;
}
.lobby-org-name,
.lobby-user-name {
  flex: 0 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rv-dd-btn:hover {
  background: var(--hover-row);
  border-color: var(--t3);
}
.rv-dd-menu {
  position: absolute;
  top: 100%;
  right: 0;
  margin-top: 4px;
  min-width: 260px;
  max-height: 480px;
  overflow-y: auto;
  background: var(--c);
  border: 1px solid var(--b);
  border-radius: 10px;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.12);
  z-index: 9999;
  padding: 4px;
}
.rv-dd-empty {
  color: var(--t3);
  font-size: 12px;
  padding: 6px 10px;
}
.rv-org-ic {
  font-size: 14px;
}
@media (max-width: 1280px) {
  .lobby-head {
    gap: 14px;
    padding: 14px 24px;
  }
  .lobby-brand-sub {
    display: none;
  }
  .lobby-tabs .rs-tab {
    padding: 7px 14px;
  }
  .rv-head-right {
    gap: 8px;
  }
  :global(#pageContent .lobby-head .rv-lang button) {
    padding: 3px 8px;
  }
  :global(#pageContent .lobby-head .rv-dd-btn) {
    padding: 5px 10px;
  }
}
@media (max-width: 1024px) {
  .lobby-tabs .rs-tab {
    padding: 7px 12px;
  }
  .lobby-user-name {
    display: none;
  }
}
@media (max-width: 900px) {
  .lobby-head {
    flex-wrap: wrap;
    justify-content: space-between;
    row-gap: 10px;
  }
  .lobby-head > .lobby-brand,
  .lobby-head > .rv-head-right {
    flex: 0 1 auto;
  }
  .lobby-tabs {
    order: 3;
    flex: 1 1 100%;
    margin: 0;
  }
  .lobby-tabs .rs-tab {
    flex: 1 1 0;
    text-align: center;
  }
}
@media (max-width: 600px) {
  .lobby-head {
    gap: 10px;
    padding: 12px 14px;
  }
  .lobby-brand {
    gap: 8px;
  }
  .lobby-tabs .rs-tab {
    padding: 6px 8px;
    font-size: 12px;
  }
  :global(#pageContent .lobby-head .rv-lang button) {
    padding: 3px 7px;
  }
  :global(#pageContent .lobby-head .rv-dd-btn) {
    padding: 4px 8px;
  }
}
@media (max-width: 520px) {
  .lobby-org-name {
    display: none;
  }
}
@media (max-width: 420px) {
  .lobby-head {
    gap: 8px;
    padding: 10px 12px;
  }
  .lobby-logo {
    width: 26px;
    height: 26px;
    border-radius: 8px;
  }
  .lobby-brand {
    gap: 7px;
  }
  .lobby-brand-name {
    font-size: 15px;
  }
  .lobby-avatar {
    width: 26px;
    height: 26px;
    border-radius: 8px;
  }
  .rv-head-right {
    gap: 6px;
  }
  .rv-lang {
    padding: 2px;
  }
  :global(#pageContent .lobby-head .rv-lang button) {
    padding: 2px 6px;
  }
  :global(#pageContent .lobby-head .rv-dd-btn) {
    gap: 5px;
    padding: 4px 7px;
  }
}
.rv-platform-bar {
  display: flex;
  gap: 6px;
  margin-bottom: 14px;
}
.rv-platform-bar button {
  font-size: 12px;
}
.rv-empty {
  grid-column: 1/-1;
  margin: 0;
  border: none;
  background: none;
}
.rv-cred-hint {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 0 0 14px;
  padding: 10px 14px;
  border-radius: 10px;
  background: color-mix(in srgb, var(--y) 10%, transparent);
  border: 1px solid color-mix(in srgb, var(--y) 35%, transparent);
  color: var(--t1);
  font-size: 13px;
  line-height: 1.5;
}
.rv-cred-hint-ic {
  flex: none;
}
.rv-cred-hint-tx {
  flex: 1 1 auto;
}
.rv-cred-hint-btn {
  flex: none;
  padding: 5px 12px;
  border-radius: 8px;
  border: 1px solid color-mix(in srgb, var(--y) 60%, transparent);
  background: transparent;
  color: var(--a);
  font-size: 12px;
  cursor: pointer;
}
.rv-cred-hint-btn:hover {
  background: color-mix(in srgb, var(--y) 16%, transparent);
}
.rv-content :deep(.template-card-item-name) {
  display: flex;
  align-items: center;
  gap: 4px;
}
.project-card-btn-disabled,
.project-card-btn-disabled:hover {
  border-color: var(--hairline);
  background: transparent;
  color: var(--t3);
  opacity: 0.65;
  cursor: not-allowed;
}
.project-card-beacon {
  flex: none;
  width: 20px;
  height: 20px;
  border-radius: 50%;
  border: 1px solid color-mix(in srgb, var(--c-warning) 65%, transparent);
  background: color-mix(in srgb, var(--c-warning) 14%, transparent);
  color: var(--c-text);
  font-size: 12px;
  font-weight: 700;
  line-height: 1;
  cursor: pointer;
}
.project-card-beacon:hover {
  background: color-mix(in srgb, var(--c-warning) 26%, transparent);
}
</style>
