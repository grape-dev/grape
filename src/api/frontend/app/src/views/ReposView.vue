<template>
  <div class="lobby">
    <header class="lobby-head">
      <a class="lobby-brand" href="https://www.grapedev.cn/">
        <img class="lobby-logo" :src="logoSrc" alt="Grape" />
        <span class="lobby-brand-name">Grape</span>
        <span class="lobby-brand-sub">{{ t('repos.brand_sub') }}</span>
      </a>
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
            @click="setAppLang(lg)"
          >
            {{ lg === 'zh' ? '中' : 'EN' }}
          </button>
        </div>
        <div id="lobbyOrgDropdown" class="rv-dd">
          <button class="rv-dd-btn" :title="spaceLabel" @click="toggleOrgMenu">
            <span class="rv-org-ic">{{ spaceInitials }}</span>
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
          <div id="lobbyOrgMenu" class="rv-dd-menu" style="display: none">
            <div class="rv-dd-empty">…</div>
          </div>
        </div>
        <div id="lobbyUserDropdown" class="rv-dd">
          <button class="rv-dd-btn rv-user-btn" :title="userName" @click="toggleUserMenu">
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
          <div id="lobbyUserMenu" class="rv-dd-menu" style="display: none">
            <div class="rv-dd-empty">…</div>
          </div>
        </div>
      </div>
    </header>
    <main class="lobby-main">
      <!-- projects tab -->
      <div v-if="activeTab === 'projects'" class="lobby-content rv-content">
        <TinyLoadingTip v-if="!projectsLoaded" :text="t('repos.loading')" />
        <template v-else-if="projectsError">
          <div class="error">{{ t('repos.load_failed') }}</div>
        </template>
        <template v-else>
          <!-- 凭据坏了/过期时：后端按口径乙隐藏该平台仓库并回 hint（含"已隐藏其仓库"）；
               * 页面必须把原因和修法显示出来，否则用户看到的就是凭空少一个平台的仓库 -->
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
                    <div class="project-card-title">
                      <span class="project-card-name" :title="r.full_name">{{ r.name }}</span>
                      <button
                        class="project-card-fav"
                        :class="{ on: r.is_favorite }"
                        :title="r.is_favorite ? t('repos.card.unfavorite') : t('repos.card.favorite')"
                        :aria-label="r.is_favorite ? t('repos.card.unfavorite') : t('repos.card.favorite')"
                        @click.stop="toggleFavorite(r, $event)"
                      >
                        <svg viewBox="0 0 24 24" aria-hidden="true">
                          <path
                            d="M16 9V4h1c.55 0 1-.45 1-1s-.45-1-1-1H7c-.55 0-1 .45-1 1s.45 1 1 1h1v5c0 1.66-1.34 3-3 3v2h5.97v7l1 1 1-1v-7H19v-2c-1.66 0-3-1.34-3-3z"
                          />
                        </svg>
                      </button>
                    </div>
                    <span class="project-card-meta"
                      ><span v-html="platformIconHtml(r)"></span> {{ platformName(r) }} ·
                      {{ r.owner }} · {{ r.role }}</span
                    >
                  </div>
                  <span
                    class="project-card-status"
                    :class="repoStatusClass(r)"
                    :title="repoStatusTitle(r)"
                    >{{ repoStatusText(r) }}</span
                  >
                  <!-- Issue #7037：半截托管只留一个感叹号信标，点击直达设置页该仓
                       「仓库接入」补全凭据；不在卡片上并列凭据术语。 -->
                  <button
                    v-if="isHalfHosted(r)"
                    class="project-card-beacon"
                    :title="t('repos.card.half_hosted_beacon')"
                    :aria-label="t('repos.card.half_hosted_beacon')"
                    @click.stop="openRepoAccess(r)"
                  >!</button>
                  <!-- card-actions:start -->
                  <div class="project-card-actions">
                    <!-- 托管结论以「托管表里有没有这一行」为准（in_managed）：
                         已托管行只给「进入项目」；缺项由感叹号信标表达并跳设置页，
                         卡片不再出现「补绑凭据」这类第二个凭据入口。 -->
                    <!-- Issue #4241：webhook 地址漂移 → 一键修复托管（回写实际注册地址后自愈） -->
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
                      {{ t('repos.card.enter_project') }} →
                    </button>
                    <button
                      v-else-if="r.can_host"
                      class="project-card-btn project-card-btn-outline"
                      @click.stop="hostAndSelect(r, $event)"
                    >
                      {{ t('repos.card.join_and_host') }} →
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
                  <!-- card-actions:end -->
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
                <div class="project-section-header-right">
                  <button
                    type="button"
                    class="project-templates-link"
                    @click="switchTab('templates')"
                  >{{ t('repos.lobby.view_all_templates') }}</button>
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
      <!-- templates tab -->
      <div v-else-if="activeTab === 'templates'" class="lobby-content rv-content">
        <TemplatesView ref="templatesRef" @create="onTemplateCreate" />
      </div>
      <!-- workspace tab -->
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
    <!-- create repo modal -->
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
    <!-- Issue #6425：半截托管补绑弹窗（缺推送凭据：补仓库级 Token 或指定当前账号为托管人） -->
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
// Batch 14 (repos): legacy shell lobby — renderSelectionShell/renderRepoSelection/renderRepos equivalent.
// platformIcon SVG generator kept identical (brand color inline). selectRepo stays a window global
// (app.js/scene-market/templates cross-call). Templates tab renders the TemplatesView child.
import { createPlatformChoices, providerFromRepoKey } from '../lib/repo-provider.js'
import { captureFavoriteOrder, compareReposForDisplay } from '../lib/repo-order.js'
import { isRepoManaged } from '../lib/repos-managed.js'
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { CREDENTIAL_HOST_STATUS, PUSH_HEALTH } from '../lib/credential-health.js'
import { consumeReposBind, stashCurrentRepo } from '../lib/repos-bind-handoff.js'
import TemplatesView from './TemplatesView.vue'
import TinyLoadingTip from '@/components/ui/TinyLoadingTip.vue'

const G = globalThis

// static asset must be runtime-bound — vite tries to resolve literal /static/... src as a module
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
// 项目大厅默认不勾选「只看已托管」：默认展示全部（含可托管候选），
// 需要收敛时再勾选只看已托管。
const onlyHosted = ref(false)
const platformFilter = ref('')
const refreshing = ref(false)
const repairingRepo = ref('')
const wsLoaded = ref(false)
const templatesRef = ref(null)
const crNameRef = ref(null)

// 需为 .project-list 栅格列数的整数倍，否则每页末行留孤卡半行空位。
const REPO_PAGE_SIZE = 10
// 仓库大厅是个人空间入口：头部只显示个人空间名，不挂上一个团队组织的名字。
// 词条未就绪（缓存旧包/首帧）时留空，不把原始 key 直接画到标题上。
function _spaceLabelText() {
  const v = t('organizations.detail.personal_space')
  return v === 'organizations.detail.personal_space' ? '' : v
}
function _spaceInitials(org) {
  const label = org.is_personal ? org.name : org.slug || org.name
  const words = String(label || '')
    .trim()
    .split(/[\s_-]+/)
    .filter(Boolean)
  const prefix =
    words.length > 1
      ? words
          .slice(0, 2)
          .map((word) => Array.from(word)[0])
          .join('')
      : Array.from(words[0] || '')
          .slice(0, 2)
          .join('')
  return prefix.toUpperCase() || 'G'
}
const spaceLabel = ref(_spaceLabelText())
const spaceInitials = ref('G')
function _refreshSpaceLabel() {
  spaceInitials.value = 'G'
  try {
    const id = String(
      (typeof localStorage !== 'undefined' && localStorage.getItem('current_org_id')) || ''
    )
    const orgs = (G.window && G.window.__orgsList) || []
    const cur = orgs.find((o) => String(o.id) === id)
    if (cur) spaceInitials.value = _spaceInitials(cur)
    if (cur && cur.is_personal) {
      spaceLabel.value = cur.name || _spaceLabelText()
      return
    }
  } catch (e) {
    /* ignore */
  }
  spaceLabel.value = _spaceLabelText()
}
const createModal = reactive({
  open: false,
  name: '',
  desc: '',
  vis: 'private',
  provider: '',
  space: '',              // 所属空间：'' = 个人空间；GitLab 组/子组填 full_path
  spaces: [],             // 该平台可建仓的空间（/repos/create-targets）
  spaceLoading: false,
  submitting: false,
})
// Issue #6425：半截托管补绑弹窗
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

// ── platform icon (identical SVG output as legacy repos.js) ──
function platformIcon(provider, size) {
  // 单一真源：shell/js/platform-icons.js（不再本地维护只有 github/gitcode 的表）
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

// ── user / platforms ──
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
// 平台名册（与 arch-weekly-11 d2787875 同源：旧壳 _getAvailablePlatforms 的 cat 兜底）
const PLATFORM_ORDER = ['gitcode', 'github', 'gitee', 'gitlab']
const platforms = computed(() => {
  const bindings = localUserBindings()
  // 平台栏数据源 = 当前账号实际有仓库的平台（repo_key 前缀）∪ 身份绑定（无仓库时兜底）。
  // 不能用 bindings 当权威：PAT 是「仓库执行凭据」、不产生身份行（A2 对象模型），
  // 纯 PAT 平台永远不在 bindings 里 → 平台栏不渲染（platforms.length <= 1）→
  // 该平台的仓库只能靠翻页找（2026-11-13 实测：gitee 7 条落第 7/8 页、无页签）。
  const keys = {}
  repos.value.forEach((r) => {
    const rk = (r && r.repo_key) || ''
    const k = rk.indexOf(':') > 0 ? rk.split(':')[0] : 'gitcode' // 裸键归 gitcode
    if (k) keys[k] = true
  })
  if (!Object.keys(keys).length) {
    bindings.forEach((b) => {
      keys[b] = true // 尚无仓库（新账号/加载中）→ 回退身份绑定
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

// ── create-repo platform set (Issue #6004) ──
// 新建项目弹窗的可建仓平台来源 = /auth/platform-links.providers（身份绑定 ∪ PAT
// 可用，服务端已过滤不可用凭据），与仓库列表解耦——已绑定但 0 仓库的平台也能被
// 选中建首仓。仓库列表顶部筛选栏仍用上面的 `platforms`（Out of Scope，不改口径）。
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
    // 服务端关系表降级为 identities 快照时 providers 可能为空 → 补本地身份绑定，
    // 避免已绑定用户被误判「无可用平台」（与 /auth/platform-links 单一真源口径一致）。
    if (linkSource.value === 'identities') {
      localUserBindings().forEach((b) => keys.push(b))
    }
    return createPlatformChoices(keys, label, PLATFORM_ORDER)
  }
  // 接口失败：回退本地身份绑定 ∪ 仓库前缀，避免平台选择整块消失（保留可重试）。
  const keys = localUserBindings().slice()
  platforms.value.forEach((p) => keys.push(p.key))
  return createPlatformChoices(keys, label, PLATFORM_ORDER)
})
// 无可选平台原因：存在坏凭据 = 凭据失效；否则 = 尚未绑定 / 未配置 PAT。
// 「平台不支持建仓」属于服务端能力事实，空态文案一并提示（见 locale）。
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
      // 清空凭据状态，避免上次成功的结果驱动本次失败后的空态原因（陈旧状态）。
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
// 三态空态：仅当「只看已托管」选中、确实没有已托管仓库、且存在未托管候选时，
// 才引导用户取消勾选浏览全部；搜索/平台筛选命中 0 条时仍走通用「未找到匹配」空态。
const showHostedEmpty = computed(
  () => onlyHosted.value && hostedCount.value === 0 && hasUnhostedRepos.value
)

// ── list / search / pager (identical sort+filter logic) ──
const allRepos = computed(() => {
  let list = repos.value.slice()
  if (onlyHosted.value) list = list.filter((r) => isManaged(r))
  if (platformFilter.value) {
    list = list.filter((r) => {
      const rk = r.repo_key || ''
      if (!rk) return platformFilter.value === 'gitcode' // 裸键归 gitcode（与平台栏同口径，评审 I-2）
      return rk.indexOf(platformFilter.value + ':') === 0 // D102-F: 前缀精确匹配（原「非 github 即 gitcode」把 gitee 错归 gitcode 桶）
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

// ── tab / lang / dropdowns ──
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
function toggleOrgMenu() {
  try {
    G.app._toggleLobbyOrgDropdown()
  } catch (e) {
    /* ignore */
  }
}
function toggleUserMenu() {
  try {
    G.app._toggleLobbyUserMenu()
  } catch (e) {
    /* ignore */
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

// ── data load ──
function loadProjects(opts) {
  // silent：只补拉提示条/列表，不动已渲染的首屏（initialRepos 缓存种子路径用），避免闪烁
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
      // 后端在"凭据坏了/过期/只读到缓存"时会带 hint + _credential_broken——
      // 以前这里整块丢掉，用户只看到空列表或旧数据，没有任何解释（2026-11-18）。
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
// 「去修复凭据」：账号页的凭据 tab（resolveInitialTab 支持 #account-<tab> 形态）
function goFixCredential() {
  // shell 的 nav(view, param) 会把 hash 写成 '#account/<param>'；先设 hash 会被它覆盖，
  // 所以把 tab 作为 param 传进去（AccountView 的 resolveInitialTab 兼容该形态）。
  if (G.app && typeof G.app.nav === 'function') {
    try {
      G.app.nav('account', 'credentials')
      return
    } catch (e) {
      /* 老壳没有 nav 时靠 hash 也能进 */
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
      // 口径乙（2026-11-18）：/repos/sync 与 /repos/member 同口径——凭据失效平台的
      // 仓库不返回，但必须把 hint 显示出来，禁止"同步成功"后悄悄少一个平台的仓库。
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

// ── repo actions ──
// 同名仓跨平台隔离：卡片 key / 按钮 loading 指纹必须带平台。
// 两个同名卡片共用同一个 key（full_name）时 Vue 复用错节点，点 A 卡片会进 B 仓。
function repoIdentity(r) {
  if (!r) return ''
  if (r.repo_key) return r.repo_key
  const _p = r.provider || ''
  const _fn = r.full_name || ((r.owner || '') + '/' + (r.name || ''))
  return (_p ? _p + ':' : '') + _fn
}
// Issue #6477：关注优先次序只在列表数据载入时固化；点击星标不得即时重排。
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
      try {
        G.window.dispatchEvent(
          new CustomEvent('grape:repo-favorite', {
            detail: { repo_key: rk, is_favorite: r.is_favorite, favorite_at: r.favorite_at }
          })
        )
      } catch (e) {
        console.warn('grape:repo-favorite dispatch failed', e)
      }
    })
    .catch((e) => {
      G.app.showToast(
        t('repos.card.favorite_failed') + ': ' + ((e && e.message) || e || '')
      )
    })
}
function selectRepo(r) {
  // 这里必须走 window 全局（app.js 定义）；裸调用会命中自己 → 无限递归，点了没反应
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

const HOST_FAILURE_REASONS = [
  'invite_permission_denied',
  'invite_not_found',
  'invite_invalid',
  'invite_member_conflict',
  'invite_rate_limited',
  'invite_upstream_error',
  'invite_failed',
  'accept_failed',
  'insufficient_permission',
  'missing_credentials',
  'credentials_unavailable',
  'owner_token',
  'host_token_missing',
]

function hostFailureReasonKey(det) {
  const reason = String((det && det.reason) || '')
  if (!reason) return ''
  if (reason.indexOf('permission_probe_failed') === 0) {
    return 'repos.host.reason.permission_probe_failed'
  }
  if (HOST_FAILURE_REASONS.indexOf(reason) >= 0) {
    return 'repos.host.reason.' + reason
  }
  return 'repos.host.reason.default'
}

function hostFailureToast(det, reasonKey) {
  const _det = det || {}
  const prov = String(_det.provider || '')
  const provider = prov && typeof window.platformLabel === 'function' ? window.platformLabel(prov) : prov
  const bot = _det.bot_username || t('repos.host.reason.bot_default')
  if (reasonKey === 'repos.host.reason.default' && _det.retryable) {
    return t('repos.host.reason.default_retryable', { provider, bot })
  }
  return t(reasonKey, { provider, bot })
}

function hostAndSelect(r, event) {
  const fullName = r.full_name
  const owner = r.owner
  const name = r.name
  const repoKey = r.repo_key || ''
  // 前缀即平台（任何在册平台都成立，不再二分 github/gitcode）
  const provider = providerFromRepoKey(repoKey)
  const url = '/repos/host' + (provider ? '?provider=' + provider : '')
  const doHost = function () {
    // Issue #4962 联调：在组织上下文里托管，必须把目标组织显式带给 /repos/host，
    // 否则后端 _org_id 恒为空 → managed_repos.org_id=''，组织页永远看不到该仓库。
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
        // Issue #455：后端 error_code 明确映射——403 属权限/归属，502 类属上游可重试
        const _det = (e && e.detail) || {}
        const code = (e && (e.error_code || _det.error_code)) || ''
        // Issue #5472：失败阶段与原因必须可见（不再只给笼统「托管失败」）。
        const _stage = _det.step ? ' [' + _det.step + ']' : ''
        const _reason = _det.message || (e && e.message) || ''
        const _reasonKey = hostFailureReasonKey(_det)
        let toastMsg
        if (_reasonKey) {
          toastMsg = hostFailureToast(_det, _reasonKey)
        } else if (code === 'PERMISSION_DENIED' || code === 'TOKEN_PERMISSION_INSUFFICIENT') {
          toastMsg = t('repos.host.permission_denied')
        } else if (code === 'REPO_NOT_FOUND') {
          toastMsg = t('repos.host.repo_not_found', { repo: fullName })
        } else if (code === 'RATE_LIMITED') {
          // Issue #6160：等待分钟数只认后端 detail.retry_after（后端是唯一收窄点，默认按上游
          // Retry-After 原值），
          // 前端不再重复 60s 兜底——调整上限时两端不会分叉；字段缺失时按 1 分钟提示。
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
        // Issue #4232：确认框正文必须带目标仓库全名，避免多卡片浏览时点错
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

// ── Issue #4241：托管三态徽标 + webhook 地址漂移一键修复 ──
// 后端 /repos/member 每行带 webhook_state，值域固定为 ok/stale/absent/unknown
// （webhook_state_for_row 生成，纯本地比对）。注意与 host_status 的 'webhook_stale'
// 区分：本字段不含 webhook_ 前缀，stale = 实际注册地址与当前权威 webhook_url 不一致
// → 显示「需修复托管」。
// Issue #6825 + #7037：卡片只报一个结论 + 一个动作 + 一个信标——
//   托管行存在（in_managed）：徽标「已托管」，动作只有一个（进入项目 / 漂移时一键修复），
//     三项凭据不齐只亮感叹号并跳设置页，卡片上不出现「缺推送凭据」「补绑凭据」等术语或按钮。
//   托管行不存在（!in_managed）：徽标「未托管」，动作「加入并托管」。
// Issue #7037（口径修正）：卡片主结论以「托管表里有没有这一行」为准，读 in_managed。
// 后端 is_hosted 保持对外旧语义「三项凭据齐备」，不能用它判存在——缺 webhook 的
// 半截托管仓在它上面是 false，会被渲染成「未托管」。缺项由 credential_complete /
// missing 表达（感叹号信标跳设置页补）。
//   in_managed=true  → 徽标「已托管」
//   in_managed=false → 徽标「未托管」+ 主按钮「加入并托管」
// 判定本体在 lib/repos-managed.js（与排序、工作台提示同一实现），这里只做本地别名，
// 免得三处各写一份兜底又写岔。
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
// 徽标只说「已托管/未托管」；凭据失效、webhook 漂移等结论统一由感叹号信标承接。
// 失效（expired/denied）与缺项（missing/partial）都亮同一颗感叹号、跳同一个设置页入口，
// 但文案分开说：失效是「已绑但用不了」，缺项是「没绑全」，混用一句会指错修复动作。
function repoStatusTitle(r) {
  if (!isManaged(r) || r.is_local_demo) return ''
  if (isCredentialInvalid(r)) {
    return hostStatusOf(r) === CREDENTIAL_HOST_STATUS.DENIED
      ? t('repos.card.status_credential_denied')
      : t('repos.card.status_credential_expired')
  }
  return isHalfHosted(r) ? t('repos.card.half_hosted_beacon') : ''
}
// 凭据健康的实测失效两态（后端 _HOST_STATUS 投影或 push_credential_health 直读）。
// 上游 401/403 只在「真推一次」时才知道，host_status 未必被改写，两条路径都要认。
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
// 半截托管 = 托管行存在但三项不齐（webhook / 验签密钥 / 推送凭据），或凭据实测失效。
// 后端每行回 credential_complete + missing；老接口只有 host_status/credential_missing，
// 故两条口径都要认，避免刷新前后信标闪没。
function isHalfHosted(r) {
  if (!isManaged(r) || r.is_local_demo) return false
  if (isCredentialInvalid(r)) return true
  if (r.credential_complete === false) return true
  if (Array.isArray(r.missing) && r.missing.length) return true
  if (Array.isArray(r.credential_missing_fields) && r.credential_missing_fields.length) return true
  if (r.credential_missing) return true
  // 凭据事实齐备时以凭据为准：host_status 可能残留 'webhook_pending'/'partial'
  // 流程标记，但它们不表示缺项，信标不得点亮。真缺 webhook 的行 missing[] 非空，
  // 上面已返回 true，信号不丢；只剩需人工授权的终态仍靠信标引导补全，保留亮灯。
  if (r.credential_complete === true) {
    return hostStatusOf(r) === CREDENTIAL_HOST_STATUS.ADMIN_REQUIRED
  }
  const hs = hostStatusOf(r)
  return hs === CREDENTIAL_HOST_STATUS.MISSING ||
    hs === CREDENTIAL_HOST_STATUS.PARTIAL ||
    hs === CREDENTIAL_HOST_STATUS.WEBHOOK_PENDING ||
    hs === CREDENTIAL_HOST_STATUS.ADMIN_REQUIRED
}
// 凭据健康 → 说明文案（单一实现）：徽标 title 与补绑弹窗共用，避免同一结论两种说法。
// 词条复用补绑弹窗那批（repos.bind.desc_*），不新增状态词条。
function credentialDesc(health, expiresAt, fallback) {
  const h = health || ''
  if (h === PUSH_HEALTH.EXPIRED) return t('repos.bind.desc_expired')
  if (h === PUSH_HEALTH.DENIED) return t('repos.bind.desc_denied')
  if (h === PUSH_HEALTH.EXPIRING_SOON) return t('repos.bind.desc_expiring', { date: expiresAt || '' })
  return fallback || ''
}
// Issue #7037：感叹号信标 → 设置页该仓「仓库接入」；先写入当前仓库，设置页
// onMounted 读取同一份 sessionStorage。
function openRepoAccess(r) {
  if (!r) return
  // 交接形状与写库兜底收在 lib/repos-bind-handoff.js，与工作区顶部
  // 同一入口共用；这里不再自己拼 state / 自己 catch。
  stashCurrentRepo(r)
  if (G.app && typeof G.app.nav === 'function') G.app.nav('settings')
}
function repairHostFor(r) {
  if (!r || !r.owner || !r.name || repairingRepo.value) return
  repairingRepo.value = repoIdentity(r)
  // 同名仓跨平台隔离：带上平台，后端不再按候选集猜是哪一行的托管要修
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
      const reasonKey = hostFailureReasonKey(det)
      if (reasonKey) {
        G.app.showToast(hostFailureToast(det, reasonKey))
      } else {
        G.app.showToast(t('repos.card.repair_host_failed') + ' ' + (det.message || (e && e.message) || ''))
      }
    })
}

// Issue #6425：半截托管（webhook 已建但缺推送凭据）补绑 —— 补仓库级 Token 或指定当前账号为托管人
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
// Issue #6677：详情页「重新绑定」切到本页时由 lib/repos-bind-handoff 交接 repo_key
// （不再走 window 全局，键名单源，CS5-16）。行数据到齐才拿得到 owner/name/健康口径，
// 故在此消费；交接即刻清空，刷新列表不重复弹窗。
function _openPendingBind() {
  const rk = consumeReposBind()
  if (!rk) return
  const row = (repos.value || []).find((r) => r.repo_key === rk)
  if (row) openBindModal(row)
}
// Issue #6677：补绑弹窗文案按「已失效（上游拒绝）」与「预计到期（登记日期）」区分，
// 不把两个来源混成同一句话。
function bindModalHint() {
  const _r = bindModal.repo || {}
  return credentialDesc(_r.push_credential_health, _r.expires_at, t('repos.bind.desc'))
}
function _bindUrl(suffix, r) {
  // 同名仓跨平台隔离：带实际 repo_key，后端精确解析目标行，不再按候选集取首行
  const _rk = r.repo_key || ''
  const _prov = providerFromRepoKey(_rk)
  const _q = _rk
    ? '?repo_key=' + encodeURIComponent(_rk)
    : (_prov ? '?provider=' + encodeURIComponent(_prov) : '')
  return '/repos/' + r.owner + '/' + r.name + '/' + suffix + _q
}
function _afterBind(d) {
  bindModal.submitting = false
  // Issue #7037：is_hosted 是「三项凭据齐备」的对外兼容口径（补绑后可能仍 false），
  // 补齐与否读 credential_complete——webhook 仍缺时不能提示「补绑成功」。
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

// ── create repo modal ──
function openCreateModal() {
  createModal.name = ''
  createModal.desc = ''
  createModal.vis = 'private'
  createModal.submitting = false
  // 默认平台取「绑定 ∪ PAT 可用」集合的首位（固定优先级排序，与旧口径一致）；
  // 集合尚未加载时先留空，loadPlatformLinks 返回后校正（见 syncCreateProvider）。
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
// 链接数据刷新后：若当前 provider 已不在可建仓集合（首次打开/绑定变化），校正为首位；
// 仍在集合内（含单平台）则保持不动，避免覆盖用户已选平台。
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
  createModal.space = ''            // 换平台时空间必须重置（路径属于具体实例）
  createModal.spaces = []
  loadCreateTargets(key)
}
function loadCreateTargets(provider) {
  // Issue #3580：GitLab 实例可建仓在组/子组 → 空间下拉；其它平台返回空 = 只有个人空间
  if (!provider) return
  createModal.spaceLoading = true
  G.API.get('/repos/create-targets?provider=' + encodeURIComponent(provider))
    .then((d) => {
      if (createModal.provider !== provider) return      // 期间切了平台，丢弃迟到响应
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
  // 无可建仓平台时不发无效请求（空态已提示原因与动作）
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
          // 新仓库可能让平台集合同步（PAT/绑定状态刷新）——重拉链接，保持选择区准确
          loadPlatformLinks()
          // R13.1: partial refresh — force sync then re-render list (no full reload)
          G.API.post('/repos/sync')
            .then((d) => {
              const rs = (d && d.repos) || []
              try {
                localStorage.setItem(
                  'repo_member_cache',
                  JSON.stringify({ repos: rs, ts: Date.now() })
                )
              } catch (e) {
                /* ignore */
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
          // Issue #3563（Spec v2 B3）：401 reauth——全局重授权流程已由 api.js
          // 触发（provider 分流跳转/凭据页直达），不再透传「检查失败」文案
          if (err && err.status === 401 && err.detail && err.detail.action === 'reauth_required') return
          G.app.showToast(t('repos.create.err_create_failed', { msg: err.message || err }))
        })
    })
    .catch((err) => {
      createModal.submitting = false
      // Issue #3563（Spec v2 B3）：401 reauth——同上，走全局重授权流程
      if (err && err.status === 401 && err.detail && err.detail.action === 'reauth_required') return
      G.app.showToast(t('repos.create.err_check_failed', { msg: err.message || err }))
    })
}

// template tab child → create modal is owned by templates view itself; bubble up for list refresh
function onTemplateCreate() {
  emit('create')
}

// external contract: switch sidebar tab without full re-render (legacy switchSidebarTab('templates'))
function showTemplatesTab() {
  activeTab.value = 'templates'
  localStorage.setItem('sidebarTab', 'templates')
}

function _onRepoFavorite(ev) {
  const d = (ev && ev.detail) || {}
  const rk = String(d.repo_key || '')
  if (!rk) return
  const hit = repos.value.find((r) => repoIdentity(r) === rk)
  if (!hit) return
  hit.is_favorite = !!d.is_favorite
  hit.favorite_at = d.favorite_at || ''
}

onMounted(() => {
  _refreshSpaceLabel()
  try {
    G.window.addEventListener('grape:lobby-space', _refreshSpaceLabel)
    G.window.addEventListener('grape:repo-favorite', _onRepoFavorite)
  } catch (e) {
    /* ignore */
  }
  // renderRepoSelection contract (legacy): the projects list ALWAYS renders the projects tab,
  // regardless of the persisted sidebarTab — old code called renderSelectionShell('projects', ...) directly.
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
    // 2026-11-18：initialRepos 只是首屏种子；hint / _credential_broken 只存在于
    // /repos/member 响应里，不补拉一次，"已隐藏其仓库"提示条在缓存恢复路径上永远不出现。
    if (activeTab.value === 'projects') loadProjects({ silent: true })
  } else if (activeTab.value === 'projects') {
    loadProjects()
  } else if (activeTab.value === 'templates') {
    // templates view loads itself
  }
  try {
    G.app._updateLobbyOrgName()
  } catch (e) {
    /* ignore */
  }
  // Issue #6004：新建项目弹窗平台集合来源（绑定 ∪ PAT 可用），与仓库列表解耦
  if (typeof loadPlatformLinks === 'function') loadPlatformLinks()
})

onUnmounted(() => {
  try {
    G.window.removeEventListener('grape:lobby-space', _refreshSpaceLabel)
    G.window.removeEventListener('grape:repo-favorite', _onRepoFavorite)
  } catch (e) {
    /* ignore */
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
/* 无可建仓平台空态（Issue #6004）：给出原因 + 去绑定/更新凭据动作，禁止静默空白 */
.cr-platform-empty .cr-empty-text {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--t2);
}
.cr-platform-empty .cr-empty-action {
  margin-top: 10px;
}
/* 所属空间说明改为问号图标（title 提示），不再占一整行文案 */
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
.lobby-head {
  height: 56px;
  gap: 14px;
  padding: 0 24px;
  background: var(--c);
  border-bottom: 1px solid var(--hairline);
  box-shadow: none;
  -webkit-backdrop-filter: none;
  backdrop-filter: none;
}
.lobby-head > .lobby-brand {
  flex: 0 1 auto;
  min-width: 0;
  gap: 8px;
  overflow: hidden;
  color: inherit;
  text-decoration: none;
  cursor: pointer;
}
.lobby-head > .rv-head-right {
  flex: 0 0 auto;
}
.lobby-logo {
  width: 24px;
  height: 24px;
  border-radius: 6px;
  object-fit: contain;
  box-shadow: none;
}
.lobby-logo,
.lobby-brand-name {
  flex: 0 0 auto;
  white-space: nowrap;
}
.lobby-brand-name {
  font-size: 19px;
  font-weight: 700;
  letter-spacing: -0.2px;
  color: var(--t);
}
.lobby-brand-sub {
  flex: 0 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  margin-top: 1px;
  padding-left: 0;
  border-left: 0;
  color: var(--t3);
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 1.2px;
  text-transform: uppercase;
}
.lobby-tabs {
  flex: 0 0 auto;
  gap: 2px;
  margin: 0 auto;
  padding: 3px;
  border: 0;
  border-radius: 8px;
  background: var(--chip-bg);
  box-shadow: none;
}
.lobby-tabs .rs-tab {
  padding: 5px 14px;
  border-radius: 6px;
  color: var(--t2);
  font-size: 14px;
  font-weight: 500;
  line-height: 1.6;
  white-space: nowrap;
  transition: background 0.14s, color 0.14s;
}
.lobby-tabs .rs-tab:hover {
  color: var(--t);
  background: transparent;
}
.lobby-tabs .rs-tab-act {
  color: var(--t);
  font-weight: 500;
}
.lobby-tabs .rs-tab-act:hover {
  color: var(--t);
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
  padding: 2px;
  border: 0;
  border-radius: 8px;
  background: var(--wb-hover, var(--chip-bg));
}
:global(#pageContent .lobby-head .rv-lang button) {
  min-width: 0;
  padding: 6px 16px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--wb-muted, var(--t2));
  font-family: inherit;
  font-size: 13px;
  font-weight: 400;
  line-height: 18px;
  text-align: center;
  cursor: pointer;
  white-space: nowrap;
  box-shadow: none;
}
:global(#pageContent .lobby-head .rv-lang button:hover) {
  background: transparent;
  color: var(--wb-ink, var(--t));
}
:global(#pageContent .lobby-head .rv-lang button.active),
:global(#pageContent .lobby-head .rv-lang button.active:hover) {
  background: var(--c);
  color: var(--wb-ink, var(--t));
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.08);
}
:global([data-theme-mode="dark"] #pageContent .lobby-head .rv-lang button.active),
:global([data-theme-mode="dark"] #pageContent .lobby-head .rv-lang button.active:hover) {
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.24);
}
.rv-dd {
  position: relative;
  display: flex;
  flex: 0 1 auto;
  min-width: 0;
  max-width: 100%;
}
:global(#pageContent .lobby-head .rv-dd-btn) {
  display: flex;
  flex: 0 1 auto;
  align-items: center;
  gap: 6px;
  min-width: 0;
  max-width: 100%;
  padding: 5px 8px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: var(--t2);
  font-size: 14px;
  font-weight: 400;
  line-height: 1.6;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.14s, color 0.14s;
}
:global(#pageContent .lobby-head .rv-dd-btn:hover) {
  background: var(--chip-bg);
  color: var(--t);
}
.rv-dd-btn > svg,
.rv-org-ic,
.lobby-avatar {
  flex: 0 0 auto;
}
.rv-dd-btn > svg {
  width: 9px;
  height: 9px;
  stroke-width: 2.6;
}
.lobby-org-name,
.lobby-user-name {
  flex: 0 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
:global(#pageContent .lobby-head .lobby-org-name) {
  color: var(--t);
  font-weight: 600;
}
.lobby-avatar {
  width: 22px;
  height: 22px;
  border-radius: 6px;
  background: #8b5cf6;
  color: #fff;
  display: grid;
  place-items: center;
  font-size: 10px;
  font-weight: 700;
  line-height: 1;
  box-shadow: none;
}
:global(#pageContent .lobby-head .rv-head-right .rv-dd > .rv-dd-btn) {
  justify-content: flex-start;
  gap: 7px;
  max-width: 280px;
  height: 36px;
  padding: 0 12px;
  border: 1px solid var(--wb-line, var(--hairline));
  border-radius: 9px;
  background: var(--c);
  color: var(--wb-ink, var(--t));
  font-size: 13px;
  font-weight: 600;
  text-align: left;
}
:global(#pageContent .lobby-head .rv-head-right .rv-dd > .rv-dd-btn:hover) {
  background: var(--hover-row, var(--c));
  color: var(--wb-ink, var(--t));
}
:global(#pageContent .lobby-head .rv-head-right .rv-dd > .rv-dd-btn > svg) {
  width: 14px;
  height: 14px;
  flex: none;
  fill: none;
  stroke: currentColor;
  stroke-width: 2;
  color: var(--wb-subtle, var(--t3));
}
:global(#pageContent .lobby-head .rv-head-right .rv-dd > .rv-dd-btn.rv-user-btn) {
  gap: 6px;
  height: auto;
  min-height: 0;
  padding: 4px 8px 4px 5px;
  border: 0;
  border-radius: 8px;
  background: var(--a);
  color: var(--on-accent);
  font-size: 14px;
  font-weight: 600;
  line-height: 1.55;
  box-shadow: none;
  transition: background 0.14s;
}
:global(#pageContent .lobby-head .rv-head-right .rv-dd > .rv-dd-btn.rv-user-btn:hover) {
  background: var(--ah);
  color: var(--on-accent);
}
:global(#pageContent .lobby-head .rv-head-right .rv-dd > .rv-dd-btn.rv-user-btn > svg) {
  width: 9px;
  height: 9px;
  flex: none;
  fill: none;
  stroke: currentColor;
  stroke-width: 2.6;
  stroke-linecap: round;
  stroke-linejoin: round;
  color: var(--on-accent);
}
.rv-user-btn .lobby-avatar {
  width: 22px;
  height: 22px;
  border-radius: 6px;
  background: linear-gradient(135deg, var(--a), var(--pu));
  color: var(--on-accent);
  font-size: 14px;
  font-weight: 700;
  line-height: 1;
  box-shadow: none;
}
.rv-user-btn .lobby-user-name {
  color: var(--on-accent);
  font-size: 14px;
  font-weight: 600;
  line-height: inherit;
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
#lobbyOrgMenu {
  top: calc(100% + 8px);
  margin-top: 0;
  box-sizing: border-box;
  width: min(320px, calc(100vw - 32px));
  min-width: 0;
  max-height: calc(100dvh - 170px);
  padding: 5px 12px;
  border: 0;
  border-radius: 10px;
  background: var(--c);
  box-shadow: 0 6px 24px -10px rgba(0, 0, 0, 0.16), 0 0 0 1px rgba(0, 0, 0, 0.06);
}
.rv-dd-empty {
  color: var(--t3);
  font-size: 12px;
  padding: 6px 10px;
}
.rv-org-ic {
  display: grid;
  place-items: center;
  width: 22px;
  height: 22px;
  flex: 0 0 auto;
  border-radius: 6px;
  background: #8b5cf6;
  color: #fff;
  font-size: 10px;
  font-weight: 700;
  line-height: 1;
}
/* 顶栏随宽度收缩：压缩留白和次要文案，窄到放不下时把导航换行独占一行，避免控件互相覆盖 */
@media (max-width: 1280px) {
  .lobby-head {
    gap: 14px;
    padding: 0 24px;
  }
  .lobby-brand-sub {
    display: none;
  }
  .lobby-tabs .rs-tab {
    padding: 5px 12px;
  }
  .rv-head-right {
    gap: 8px;
  }
  :global(#pageContent .lobby-head .rv-lang button) {
    padding: 5px 12px;
  }
  :global(#pageContent .lobby-head .rv-dd-btn) {
    padding: 5px 8px;
  }
}
@media (max-width: 1024px) {
  .lobby-tabs .rs-tab {
    padding: 5px 10px;
  }
  .lobby-user-name {
    display: none;
  }
}
@media (max-width: 900px) {
  .lobby-head {
    flex-wrap: wrap;
    justify-content: space-between;
    height: auto;
    min-height: 56px;
    padding: 8px 24px;
    row-gap: 8px;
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
    padding: 5px 8px;
    text-align: center;
  }
}
@media (max-width: 600px) {
  .lobby-head {
    gap: 8px;
    padding: 8px 12px;
  }
  .lobby-brand {
    gap: 8px;
  }
  .lobby-tabs .rs-tab {
    padding: 5px 9px;
    font-size: 14px;
  }
  :global(#pageContent .lobby-head .rv-lang button) {
    padding: 4px 10px;
  }
  :global(#pageContent .lobby-head .rv-dd-btn) {
    padding: 5px 6px;
  }
}
@media (max-width: 520px) {
  .lobby-org-name {
    display: none;
  }
}
@media (max-width: 420px) {
  .lobby-head {
    gap: 6px;
    padding: 8px 10px;
  }
  .lobby-logo {
    width: 22px;
    height: 22px;
    border-radius: 5px;
  }
  .lobby-brand {
    gap: 6px;
  }
  .lobby-brand-name {
    font-size: 17px;
  }
  .rv-head-right {
    gap: 6px;
  }
  .rv-lang {
    padding: 2px;
  }
  :global(#pageContent .lobby-head .rv-lang button) {
    padding: 4px 8px;
  }
  :global(#pageContent .lobby-head .rv-dd-btn) {
    gap: 5px;
    padding: 4px 5px;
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
/* 凭据异常提示条：解释"为什么列表是空的/是旧的"，并提供一键去修复 */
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
/* 无托管权限（can_host=false）：禁用态与可点击态明确区分，hover 不出现实心高亮 */
.project-card-btn-disabled,
.project-card-btn-disabled:hover {
  border-color: var(--hairline);
  background: transparent;
  color: var(--t3);
  opacity: 0.65;
  cursor: not-allowed;
}
/* Issue #7037：半截托管感叹号信标（唯一入口，点击进入设置页补全凭据） */
.project-card-beacon {
  flex: none;
  width: 20px;
  height: 20px;
  border-radius: 50%;
  border: 1px solid color-mix(in srgb, var(--c-warning) 65%, transparent);
  background: color-mix(in srgb, var(--c-warning) 14%, transparent);
  /* D2：前景用主题令牌，不与固定纯黑混合——混合系数和纯黑都不随主题变化，
     暗色档下会把「!」压向底片（实测 2.05–2.64:1，低于 WCAG 4.5:1）。 */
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
