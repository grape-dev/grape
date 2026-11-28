<template>
  <div class="sv">
    <!-- B4：子 Tab 栏（仓库接入 / LLM 凭据——仓库级沙箱平台模型凭据；#settings/llm 深链） -->
    <div class="stabs sv__subtabs">
      <a :class="{ ac: curTab === 'gitcode' }" @click="curTab = 'gitcode'">{{ t('settings.host.title') }}</a>
      <a :class="{ ac: curTab === 'llm' }" @click="curTab = 'llm'">LLM 凭据</a>
    </div>
    <!-- llm 子页签 -->
    <div v-if="curTab === 'llm'" class="cd">
      <template v-if="!repo">
        <div class="ts t2">{{ t('settings.host.select_repo_first') }}</div>
      </template>
      <template v-else>
        <LlmCredManager mode="repo" :repo-key="repoKey" />
      </template>
    </div>
    <div v-show="curTab === 'gitcode'" class="cd">
      <div class="cd-h">
        <h2>{{ t('settings.host.title') }}</h2>
      </div>
      <template v-if="!repo">
        <div class="ts t2">{{ t('settings.host.select_repo_first') }}</div>
      </template>
      <template v-else-if="!loaded">
        <div class="loading">{{ t('settings.common.loading') }}</div>
      </template>
      <template v-else-if="error">
        <div class="error">{{ t('settings.common.load_failed', { msg: error }) }}</div>
      </template>
      <template v-else>
        <div class="cd">
          <h3 class="sv__bot-title">{{ t('settings.credentials.devops_bot_title') }}</h3>
          <div v-if="data.bot_token_status === 'expired'" class="sv__expired">
            ⚠️ {{ t('app.error.REPO_TOKEN_EXPIRED') }}
          </div>
          <div class="srow">
            <label>{{ t('settings.credentials.bot_token') }}</label>
            <input v-model="botToken" type="password" :placeholder="botPlaceholder" />
            <span v-if="tokenBadge" class="ts sv__badge" :style="{ color: tokenBadge.color }">{{
              tokenBadge.text
            }}</span>
          </div>
          <div class="srow">
            <label>{{ t('settings.credentials.scope') }}</label>
            <input
              type="text"
              value="read_repo, write_repo, manage_webhook"
              disabled
              class="sv__scope"
            />
          </div>
          <button class="bt bt-p mt8" @click="save">{{ t('settings.common.save') }}</button>
        </div>
        <div class="cd mt16 sv__unhost">
          <div class="cd-h">
            <h2 class="sv__unhost-title">{{ t('settings.host.unhost_title') }}</h2>
          </div>
          <p class="tx t2 sv__unhost-warn">{{ t('settings.host.unhost_warning') }}</p>
          <button class="bt bt-r sv__unhost-btn" @click="unhost">
            {{ t('settings.host.unhost_title') }}
          </button>
        </div>
        <!-- Issue #543：仓库迁移到其他组织（repo_key 及各关联数据原子改写） -->
        <div class="cd mt16">
          <div class="cd-h">
            <h2>{{ t('settings.host.migrate_title') }}</h2>
          </div>
          <p class="tx t2 sv__migrate-desc">{{ t('settings.host.migrate_desc') }}</p>
          <div class="srow">
            <label>{{ t('settings.host.migrate_target_repo') }}</label>
            <input
              type="text"
              :value="repo.name"
              readonly
              class="sv__migrate-repo"
              :title="t('settings.host.migrate_repo_readonly_hint')"
            />
          </div>
          <div class="srow">
            <label>{{ t('settings.host.migrate_target_owner') }}</label>
            <select v-model="migrateOwner" class="sv__migrate-owner">
              <option value="">{{ migratePlaceholder }}</option>
              <option v-for="o in migrateOptions" :key="o.value" :value="o.value">
                {{ o.label }}
              </option>
            </select>
          </div>
          <button class="bt bt-p mt8" @click="migrateRepo">
            {{ t('settings.host.migrate_btn') }}
          </button>
        </div>
      </template>
    </div>
  </div>
</template>

<script setup>
// Batch 14 (settings): equivalent of legacy settings.js renderSettings('gitcode') — the only live path.
// Theme/lang/pipeline/api-keys code in settings.js was dead (UI moved to AccountView in batch 7);
// i18n lang-switch rerender for 'settings' view calls renderSettings via the entry global.
import { repoKeyOf, providerFromRepoKey } from '../lib/repo-provider.js'
// initialTab prop: 'gitcode'(默认) | 'llm'（仓库级 LLM 凭据子页签，#settings/llm 深链入口）。
import { computed, onMounted, ref } from 'vue'
import LlmCredManager from './LlmCredManager.vue'

const G = globalThis

const props = defineProps({ initialTab: { type: String, default: 'gitcode' } })
const repo = ref(null)
// B4：子 Tab（gitcode 默认；#settings/llm 深链由 app.js renderSettings('llm') 注入）
const curTab = ref(props.initialTab === 'llm' ? 'llm' : 'gitcode')
const repoKey = computed(() => {
  const r = repo.value
  if (!r) return ''
  return r.repoKey || r.repo_key || (r.fullName ? 'gitcode:' + r.fullName : '')
})
const loaded = ref(false)
const error = ref('')
const data = ref({})
const botToken = ref('')

function t(key, params) {
  return G.I18N.t(key, params)
}
// tOr pattern (batch 13): t() returns the key itself on miss — never use || fallback
function tOr(key, fallback) {
  const v = G.I18N.t(key)
  return v === key ? fallback : v
}

const botPlaceholder = computed(() => {
  const d = data.value || {}
  const lv = d.resolved_token_level || ''
  if (d.has_repo_bot_token || lv === 'repo_bot')
    return t('settings.credentials.bot_token_placeholder_configured')
  if (lv === 'user')
    return tOr(
      'settings.credentials.user_token_placeholder',
      t('settings.credentials.bot_token_placeholder_configured')
    )
  if (lv === 'global_bot')
    return tOr(
      'settings.credentials.global_bot_placeholder',
      t('settings.credentials.bot_token_placeholder_configured')
    )
  return t('settings.credentials.bot_token_placeholder_empty')
})

const tokenBadge = computed(() => {
  const d = data.value || {}
  const lv = d.resolved_token_level || ''
  if (d.has_repo_bot_token)
    return { text: t('settings.credentials.bot_configured'), color: 'var(--g)' }
  if (lv === 'user')
    return {
      text: tOr('settings.credentials.user_token_active', 'User token active'),
      color: 'var(--a)',
    }
  if (lv === 'global_bot')
    return {
      text: tOr('settings.credentials.global_bot_active', 'Global bot token active'),
      color: 'var(--a)',
    }
  if (lv === 'session')
    return {
      text: tOr('settings.credentials.session_token_active', 'Session token active'),
      color: 'var(--a)',
    }
  return null
})

// placeholder constants kept in sync with backend _is_placeholder (double guard, as in legacy)
const CRED_PLACEHOLDERS = [
  'AK-demo-access-key-xxxx',
  'SK-demo-secret-key-xxxx',
  'ghp_devopsbot_xxxxxxxxxxxxxxxxxxxx',
]
function isCredPlaceholder(v) {
  v = (v || '').trim()
  if (!v) return true
  if (CRED_PLACEHOLDERS.indexOf(v) >= 0) return true
  return /^(AK-demo-|SK-demo-|ghp_devopsbot_)/.test(v)
}

// 同名仓跨平台隔离小工具：currentRepo 的带前缀 repo_key / 平台，供仓库级接口精确定位
function _repoKey() {
  const r = repo.value || {}
  return r.repoKey || r.repo_key || ''
}
function _repoProvider() {
  return providerFromRepoKey(_repoKey()) || (repo.value && repo.value.provider) || ''
}
function _repoProviderQuery(r) {
  const p = (_repoProvider() || (r && r.provider) || '').toString()
  return p ? '?provider=' + encodeURIComponent(p) : ''
}

function save() {
  const r = repo.value
  if (!r) return
  const body = {}
  const val = botToken.value ? botToken.value.trim() : ''
  if (val && !isCredPlaceholder(val)) body.bot_token = val
  // 同名仓跨平台隔离：带上当前仓库的平台，后端不再按候选集猜是哪一行的仓库级配置
  const _provQ = _repoProviderQuery(r)
  G.API.put('/settings/gitcode-repo/' + r.owner + '/' + r.name + _provQ, body)
    .then((r2) => {
      G.app.showToast(t('settings.credentials.repo_config_updated'))
      if (r2.warning) G.app.showToast(r2.warning, 'warning')
      if (r2.scope_warnings && r2.scope_warnings.length)
        r2.scope_warnings.forEach((w) => G.app.showToast(w, 'warning'))
    })
    .catch(() => {
      G.app.showToast(t('settings.common.update_failed'))
    })
}

function unhost() {
  const fullName = repo.value.fullName
  G.app.showConfirm(
    t('settings.host.confirm_remove', { name: fullName }),
    function () {
      G.API.post('/repos/remove', { full_name: fullName, repo_key: _repoKey(), provider: _repoProvider() })
        .then(() => {
          G.app.showToast(t('settings.host.unhost_done'))
          // R4: clear repo caches (same as legacy)
          try {
            localStorage.removeItem('repo_member_cache')
          } catch (e) {
            /* ignore */
          }
          const cur = G.app.currentRepo()
          const wasCurrent = cur && cur.fullName === fullName
          if (wasCurrent) sessionStorage.removeItem('currentRepo')
          G.app.initSidebarRepos()
          G.API.get('/repos/managed').then((md) => {
            const remaining = md.repos || []
            if (wasCurrent || remaining.length === 0) {
              G.API.get('/repos/member').then((d) => {
                const sidebar = document.getElementById('sidebar')
                const tb = document.getElementById('tb')
                const mv = document.getElementById('mainView')
                if (sidebar) sidebar.style.display = 'none'
                if (tb) tb.style.display = 'none'
                if (mv) {
                  mv.style.display = 'flex'
                  mv.style.position = 'fixed'
                  mv.style.inset = '0'
                  mv.style.zIndex = '100'
                }
                const title = document.getElementById('pageTitle')
                if (title) title.textContent = t('settings.host.select_repo')
                G.window.renderRepoSelection((d && d.repos) || [])
              })
            } else {
              G.app.nav('dash')
            }
          })
        })
        .catch((e) => G.app.showToast(t('settings.host.unhost_failed', { msg: e.message })))
    },
    { danger: true }
  )
}

// ── Issue #543：仓库迁移到其他组织 ──
const migrateOwner = ref('')
const migrateState = ref({ loading: false, loaded: false, failed: false, orgs: [], personal: '' })
const migratePlaceholder = computed(() => {
  const s = migrateState.value
  if (s.loading) return t('settings.host.migrate_orgs_loading')
  if (s.failed) return t('settings.host.migrate_orgs_load_failed')
  if (!migrateOptions.value.length) return t('settings.host.migrate_orgs_empty')
  return t('settings.host.migrate_owner_placeholder')
})
// 排除当前仓库所属组织（迁到自身无意义）；个人号单独一项
const migrateOptions = computed(() => {
  const s = migrateState.value
  const curOwner = (repo.value && repo.value.owner) || ''
  const out = []
  if (s.personal && s.personal !== curOwner) {
    out.push({
      value: s.personal,
      label: s.personal + ' (' + t('settings.host.migrate_personal') + ')',
    })
  }
  ;(s.orgs || []).forEach(function (o) {
    if (!o || !o.login || o.login === curOwner) return
    out.push({
      value: o.login,
      label: o.name && o.name !== o.login ? o.login + ' (' + o.name + ')' : o.login,
    })
  })
  return out
})
function loadMigrateOrgs() {
  migrateState.value = { loading: true, loaded: false, failed: false, orgs: [], personal: '' }
  G.API.get('/repos/migrate-orgs')
    .then((d) => {
      migrateState.value = {
        loading: false,
        loaded: true,
        failed: false,
        orgs: (d && d.orgs) || [],
        personal: (d && d.personal) || '',
      }
    })
    .catch(() => {
      migrateState.value = { loading: false, loaded: true, failed: true, orgs: [], personal: '' }
      G.app.showToast(t('settings.host.migrate_orgs_load_failed'), 'warning')
    })
}
function migrateRepo() {
  const r = repo.value
  if (!r) return
  const target = (migrateOwner.value || '').trim()
  if (!target) {
    G.app.showToast(t('settings.host.migrate_owner_required'))
    return
  }
  G.app.showConfirm(
    t('settings.host.migrate_confirm', { target: target }),
    function () {
      G.API.post('/repos/migrate', {
        // 前缀跟着仓库实际平台走（写死 gitcode 会把 gitee/gitlab 仓迁到错平台）
        repo_key: r.repoKey || repoKeyOf({ full_name: r.fullName, provider: r.provider }),
        target_owner: target,
        target_repo: '',
      })
        .then((rr) => {
          G.app.showToast(
            t('settings.host.migrate_done', { newKey: (rr && rr.new_repo_key) || '' })
          )
          try {
            localStorage.removeItem('repo_member_cache')
          } catch (e) {
            /* ignore */
          }
          try {
            sessionStorage.removeItem('currentRepo')
          } catch (e) {
            /* ignore */
          }
          G.app.initSidebarRepos()
          G.app.nav('dash')
        })
        .catch((e) =>
          G.app.showToast(t('settings.host.migrate_failed', { msg: (e && e.message) || '' }))
        )
    },
    { danger: true, confirmText: t('settings.host.migrate_btn') }
  )
}

onMounted(() => {
  try {
    repo.value = G.app.currentRepo()
  } catch (e) {
    repo.value = null
  }
  const r = repo.value
  if (!r) return // no current repo → select_repo_first hint (legacy behavior)
  loadMigrateOrgs() // Issue #543：目标组织下拉数据
  G.API.get('/settings/gitcode-repo/' + r.owner + '/' + r.name + _repoProviderQuery(r))
    .then((d) => {
      data.value = d
      loaded.value = true
    })
    .catch((e) => {
      error.value = e.message
      loaded.value = true
    })
})
</script>

<style scoped>
.sv__bot-title {
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 12px;
}
.sv__expired {
  padding: 8px 12px;
  background: rgba(255, 59, 48, 0.1);
  border-radius: 6px;
  margin-bottom: 8px;
  color: var(--r);
  font-size: 12px;
}
.sv__badge {
  font-size: 10px;
}
.sv__scope {
  background: var(--chip-bg);
  font-size: 10px;
}
.sv__unhost {
  border-color: var(--r);
}
.sv__unhost-title {
  color: var(--r);
}
.sv__unhost-warn {
  margin-bottom: 8px;
  color: var(--r);
}
.sv__unhost-btn {
  background: var(--r);
  color: var(--on-accent);
  border: none;
  padding: 8px 16px;
}
/* Issue #543：迁移卡 */
.sv__migrate-desc {
  margin-bottom: 8px;
}
.sv__migrate-repo {
  background: var(--chip-bg);
  color: var(--t2);
}
.sv__migrate-owner {
  background: var(--c);
}
/* 解除托管 = 危险次要按钮：透明底 + 红描边 + 红字，hover 实心红 */
.sv__unhost-btn {
  background: transparent;
  color: var(--r);
  border: 1px solid color-mix(in srgb, var(--r) 55%, transparent);
  transition:
    background 0.18s,
    color 0.18s,
    border-color 0.18s;
}
.sv__unhost-btn:hover {
  background: var(--r);
  border-color: var(--r);
  color: var(--on-accent);
}
.sv__subtabs {
  margin-bottom: 12px;
}
</style>
