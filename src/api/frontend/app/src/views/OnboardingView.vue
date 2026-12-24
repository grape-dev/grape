
<template>
  <div class="lobby">
    <header class="lobby-head">
      <div class="lobby-brand">
        <img class="lobby-logo" :src="logoUrl" alt="Grape" />
        <span class="lobby-brand-name">Grape</span>
        <span class="lobby-brand-sub">{{ tGlobal('repos.brand_sub') }}</span>
      </div>
      <div class="lv-head-right">
        <div class="lang-toggle lv-lang">
          <button class="lang-btn" :class="lang === 'zh' ? 'active' : ''" @click="setLang('zh')">中</button>
          <button class="lang-btn" :class="lang === 'en' ? 'active' : ''" @click="setLang('en')">EN</button>
        </div>
        <div id="lobbyOrgDropdown" class="lv-drop">
          <button id="lobbyOrgBtn" class="lv-btn" @click="toggleOrg()">
            <span class="lv-emoji">🏢</span>
            <span class="lobby-org-name" id="lobbyOrgName">{{ tGlobal('organizations.my_orgs') }}</span>
          </button>
          <div id="lobbyOrgMenu" class="lv-menu" style="display: none"></div>
        </div>
        <div id="lobbyUserDropdown" class="lv-drop">
          <button class="lv-btn" @click="toggleUser()">
            <span class="lobby-avatar">{{ avatar }}</span>
            <span class="lobby-user-name">{{ name }}</span>
          </button>
          <div id="lobbyUserMenu" class="lv-menu" style="display: none"></div>
        </div>
      </div>
    </header>
    <main class="lobby-main">
      <div class="lobby-content ob-content">
        <section class="ob-hero" :class="heroDone ? 'ob-bound-done' : ''">
          <div class="ob-hero-logo">
            <img :src="logoUrl" alt="Grape" />
          </div>
          <h1 class="ob-hero-title">{{ tGlobal('app.login.ob_cta_title') }}</h1>
          <p class="ob-hero-sub">{{ tGlobal('app.login.ob_cta_sub') }}</p>
          <div class="ob-hero-bind" :data-guide="tGlobal('app.login.ob_bind_guide')">
            <div
              v-for="p in providers"
              :key="p.provider"
              class="ob-bind-card"
              :class="[cardState(p.provider)]"
              :style="'--brand:' + brandColor(p)"
              @click="openBind(p.provider)"
            >
              <div class="ob-bind-icon" v-html="platformIcon(p.provider, 28)"></div>
              <div class="ob-bind-name">{{ pLabel(p) }}</div>
              <button class="bt bt-p ob-bind-btn">{{ tGlobal('app.login.ob_bind_btn') }}</button>
              <div v-if="justBound === p.provider" class="ob-bound-check">
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="3" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M20 6L9 17l-5-5" />
                </svg>
              </div>
            </div>
          </div>
          <p class="ob-hero-hint">{{ tGlobal('app.login.ob_hero_hint') }}</p>
        </section>
      </div>
    </main>

    <BindDialog
      :open="bindOpen"
      :provider="bindProvider"
      :allow-pat="true"
      :already-bound="bindAlreadyBound"
      :providers="providers"
      chrome="shell"
      @close="bindOpen = false"
      @bound="onBound"
    />
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import BindDialog from '../components/BindDialog.vue'

const G = globalThis
const logoUrl = '/static/img/grape-logo.jpg?v=1'

const props = defineProps({
  providers: { type: Array, default: () => [] },
  name: { type: String, default: '' },
  avatar: { type: String, default: '' },
  lang: { type: String, default: 'zh' },
})
const emit = defineEmits(['bound'])

const langVer = ref(0)
function tGlobal(key, vars) {
  void langVer.value
  const got = G.I18N && G.I18N.t ? G.I18N.t(key, vars) : key
  return got && got !== key ? got : key
}
try {
  G.window.addEventListener('grape:langchange', () => { langVer.value += 1 })
} catch (e) {  }
function platformIcon(provider, size) {
  return typeof G.window.platformIcon === 'function' ? G.window.platformIcon(provider, size) : ''
}
function pLabel(p) {
  const label = typeof G.window.platformLabel === 'function' ? G.window.platformLabel(p.provider) : ''
  return label || p.name || p.provider
}

const bindOpen = ref(false)
const bindProvider = ref('')
const bindAlreadyBound = ref(false)
const justBound = ref('')
const heroDone = ref(false)
const boundCards = ref([])

const lang = computed(function () {
  return (G.I18N && G.I18N.getLang ? G.I18N.getLang() : props.lang) || 'zh'
})

function brandColor(p) {
  const fromCatalog = typeof window.platformColor === 'function' ? window.platformColor(p.provider) : ''
  return fromCatalog || p.brand_color || 'var(--a)'
}

function cardState(provider) {
  const out = []
  if (boundCards.value.indexOf(provider) >= 0 || bindingsOfUser().indexOf(provider) >= 0) out.push('bound')
  return out
}

function bindingsOfUser() {
  const out = []
  try {
    ;(JSON.parse(G.window.localStorage.getItem('user') || '{}').bindings || []).forEach((b) => out.push(b))
  } catch (e) {  }
  ;((window.__repoPlatformLinks && window.__repoPlatformLinks.providers) || []).forEach((b) => {
    if (out.indexOf(b) < 0) out.push(b)
  })
  return out
}

function setLang(l) {
  if (typeof G.window._setAppLang === 'function') G.window._setAppLang(l)
}

function toggleOrg() {
  if (G.app && typeof G.app._toggleLobbyOrgDropdown === 'function') G.app._toggleLobbyOrgDropdown()
}

function toggleUser() {
  if (G.app && typeof G.app._toggleLobbyUserMenu === 'function') G.app._toggleLobbyUserMenu()
}

function openBind(provider) {
  bindProvider.value = provider
  bindAlreadyBound.value = bindingsOfUser().indexOf(provider) >= 0
  bindOpen.value = true
}

function _leaveOnboarding() {
  if (G.app && typeof G.app.goToRepos === 'function') { G.app.goToRepos(); return }
  if (G.window._obExitMode) { try { G.window._obExitMode() } catch (e) {  } }
  if (G.app && typeof G.app.loadRepos === 'function') G.app.loadRepos()
}

function onBound(provider) {
  if (boundCards.value.indexOf(provider) < 0) boundCards.value.push(provider)
  emit('bound', provider)
  const links = (G.app && typeof G.app.refreshRepoLinks === 'function')
    ? G.app.refreshRepoLinks()
    : Promise.resolve(null)
  Promise.resolve(links)
    .then(function () { return G.API.get('/auth/profile').catch(function () { return null }) })
    .then(function (me) {
      try {
        const u = JSON.parse(G.window.localStorage.getItem('user') || '{}')
        if (me && me.bindings) {
          u.bindings = me.bindings
          G.window.localStorage.setItem('user', JSON.stringify(u))
        }
        if (me && me.repo_platform_links && me.repo_platform_links.source) {
          G.window.__repoPlatformLinks = me.repo_platform_links
          u.repo_platform_links = me.repo_platform_links
          G.window.localStorage.setItem('user', JSON.stringify(u))
        }
      } catch (e) {
      }
      setTimeout(_leaveOnboarding, 300)
    })
}

onMounted(function () {
  setTimeout(function () {
    document.querySelectorAll('.ob-bind-card').forEach(function (c) {
      c.classList.add('ob-shown')
    })
  }, 1500)
  try {
    const pending = G.window.sessionStorage.getItem('ob_pending_bind_success')
    if (pending) {
      G.window.sessionStorage.removeItem('ob_pending_bind_success')
      justBound.value = pending
      heroDone.value = true
      if (boundCards.value.indexOf(pending) < 0) boundCards.value.push(pending)
      setTimeout(_leaveOnboarding, 1600)
    }
  } catch (e) {
  }
  G.window.__grapeOnboardingOpenBind = function (provider) {
    openBind(provider)
  }
})
</script>

<style scoped>
.lv-head-right {
  display: flex;
  align-items: center;
  gap: 10px;
  flex: 1;
  justify-content: flex-end;
}
.lv-lang {
  display: flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: 8px;
  border: 1px solid var(--b);
  background: var(--c);
}
.lv-lang .lang-btn {
  padding: 3px 12px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  border: none;
  cursor: pointer;
  white-space: nowrap;
  background: none;
  color: var(--t3);
}
.lv-lang .lang-btn.active {
  background: var(--a);
  color: #fff;
}
.lv-drop {
  position: relative;
}
.lv-btn {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px 12px;
  border-radius: 10px;
  border: 1px solid var(--b);
  background: var(--c);
  color: var(--t1);
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}
.lv-btn:hover {
  background: var(--hover-row);
  border-color: var(--t3);
}
.lv-emoji {
  font-size: 14px;
}
.lv-menu {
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
.ob-bound-check {
  position: absolute;
  top: 12px;
  right: 12px;
  width: 26px;
  height: 26px;
  border-radius: 50%;
  background: linear-gradient(135deg, #34c759, #30d158);
  display: flex;
  align-items: center;
  justify-content: center;
  box-shadow: 0 2px 8px rgba(52, 199, 89, 0.4);
}
</style>