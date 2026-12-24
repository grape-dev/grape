<template>
  <div class="sv">
    
    <div class="stabs sv__subtabs">
      <a :class="{ ac: curTab === 'gitcode' }" @click="curTab = 'gitcode'">{{ t('settings.host.title') }}</a>
      <a :class="{ ac: curTab === 'llm' }" @click="curTab = 'llm'">{{ t('settings.host.llm_tab') }}</a>
    </div>
    
    <div v-if="curTab === 'llm'" class="cd">
      <template v-if="!repo">
        <EmptyState
          :title="t('settings.host.select_repo_first')"
          :desc="t('settings.host.select_repo_desc')"
        />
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
        <EmptyState
          :title="t('settings.host.select_repo_first')"
          :desc="t('settings.host.select_repo_desc')"
        />
      </template>
      <template v-else-if="!loaded">
        <TinyLoadingTip :text="t('settings.common.loading')" />
      </template>
      <template v-else-if="error">
        <div class="error">{{ t('settings.common.load_failed', { msg: error }) }}</div>
      </template>
      <template v-else>
        
        <div class="cd sv__connect">
          <h3 class="sv__bot-title">{{ t('settings.host.repo_access_title') }}</h3>
          <div v-if="adminRequired" class="sv__health sv__health--warn">
            {{ t('settings.host.admin_required') }}
          </div>
          <p v-if="!missingFields.length && !adminRequired" class="ts t2">
            {{ t('settings.host.repo_access_ok') }}
          </p>
          <template v-if="missingFields.length">
            <p class="ts t2 sv__missing-title">{{ t('settings.host.missing_title') }}</p>
            <ul class="sv__missing">
              <li v-for="f in missingFields" :key="f">{{ missingLabel(f) }}</li>
            </ul>
          </template>
          <div v-if="missingFields.length || adminRequired" class="sv__actions">
            
            <button class="bt bt-p" :disabled="actionRunning" @click="repairHosting">
              {{ actionRunning ? t('settings.host.action_running')
                               : t('settings.host.action_repair_all') }}
            </button>
            <p class="ts t2 sv__repair-hint">{{ t('settings.host.action_repair_hint') }}</p>
          </div>
        </div>
        <div class="cd">
          <h3 class="sv__bot-title">{{ t('settings.credentials.devops_bot_title') }}</h3>
          
          <div class="sv__health" :class="healthClass">
            {{ healthText }}
            <span v-if="healthExpires" class="ts"> {{ healthExpires }}</span>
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
          
          <div v-if="verifyNote" class="sv__verify" :class="verifyClass">{{ verifyNote }}</div>
          <button class="bt bt-p mt8" :disabled="saving" @click="save">
            {{ saving ? t('settings.credentials.verify_in_progress')
                      : t('settings.credentials.save_and_verify') }}
          </button>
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
import { repoKeyOf, providerFromRepoKey } from '../lib/repo-provider.js'
import { computed, onMounted, ref } from 'vue'
import LlmCredManager from './LlmCredManager.vue'
import TinyLoadingTip from '@/components/ui/TinyLoadingTip.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import { BROKEN_PUSH_HEALTH, CREDENTIAL_HOST_STATUS, PUSH_HEALTH } from '../lib/credential-health.js'

const G = globalThis

const props = defineProps({ initialTab: { type: String, default: 'gitcode' } })
const repo = ref(null)
const curTab = ref(props.initialTab === 'llm' ? 'llm' : 'gitcode')
const repoKey = computed(() => {
  const r = repo.value
  if (!r) return ''
  return r.repoKey || repoKeyOf(r)
})
const loaded = ref(false)
const error = ref('')
const data = ref({})
const botToken = ref('')
const saving = ref(false)
const verifyOk = ref(null)
const verifyNote = ref('')

function t(key, params) {
  return G.I18N.t(key, params)
}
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

const health = computed(() => {
  const h = (data.value && data.value.credential_health) || {}
  return {
    state: h.state || '',
    hasCredential: h.has_credential !== false,
    days: h.expires_in_days,
  }
})
const pushHealth = computed(() => String((data.value && data.value.push_credential_health) || ''))
const healthClass = computed(() => {
  const p = pushHealth.value
  if (BROKEN_PUSH_HEALTH.includes(p)) return 'sv__health--danger'
  const s = health.value.state
  if (s === PUSH_HEALTH.EXPIRED || s === PUSH_HEALTH.DENIED) return 'sv__health--danger'
  if (s === 'soon') return 'sv__health--warn'
  if (s === 'ok') return 'sv__health--ok'
  return 'sv__health--muted'
})
const healthText = computed(() => {
  const h = health.value
  const p = pushHealth.value
  if (p === PUSH_HEALTH.EXPIRED) return '⚠️ ' + t('settings.credentials.health_expired')
  if (p === PUSH_HEALTH.DENIED) return '⚠️ ' + t('settings.credentials.health_denied')
  if (h.state === PUSH_HEALTH.EXPIRED) return '⚠️ ' + t('settings.credentials.health_expired')
  if (h.state === PUSH_HEALTH.DENIED) return '⚠️ ' + t('settings.credentials.health_denied')
  if (h.state === 'soon')
    return '⚠️ ' + t('settings.credentials.health_soon', { days: h.days })
  if (h.state === 'ok') return t('settings.credentials.health_ok')
  if (h.state === 'unknown') return t('settings.credentials.health_unknown')
  if (!h.hasCredential) return t('settings.credentials.health_missing')
  return t('settings.credentials.health_none')
})
const healthExpires = computed(() => {
  const at = String((data.value && data.value.expires_at) || '')
  return at ? t('settings.credentials.health_expires_at', { date: at }) : ''
})
const verifyClass = computed(() => (verifyOk.value === false ? 'sv__verify--danger' : 'sv__verify--ok'))

const actionRunning = ref(false)
const hostStatus = computed(() => String((data.value && data.value.host_status) || ''))
const adminRequired = computed(
  () => hostStatus.value === CREDENTIAL_HOST_STATUS.ADMIN_REQUIRED)
const missingFields = computed(() => {
  const d = data.value || {}
  const arr = Array.isArray(d.missing) && d.missing.length
    ? d.missing
    : (d.credential_missing_fields || [])
  return Array.isArray(arr) ? arr.filter(Boolean) : []
})
function missingLabel(f) {
  const key = 'settings.host.missing_' + f
  const v = G.I18N.t(key)
  return v === key ? String(f) : v
}
function _actionUrl(suffix) {
  const r = repo.value || {}
  return '/repos/' + r.owner + '/' + r.name + '/' + suffix + _repoProviderQuery(r)
}
function _reloadRepoData() {
  const r = repo.value
  if (!r) return
  return G.API.get('/settings/gitcode-repo/' + r.owner + '/' + r.name + _repoProviderQuery(r))
    .then((d) => {
      data.value = d
      loaded.value = true
    })
    .catch((e) => {
      error.value = e.message
      loaded.value = true
    })
}
const _ERR_KEYS = {
  REPO_ADMIN_REQUIRED: 'settings.host.err_repo_admin_required',
  REPO_HOSTED_BY_OTHER: 'settings.host.err_hosted_by_other',
  REPO_OWNERSHIP_CHECK_UNAVAILABLE: 'settings.host.err_ownership_unavailable',
  REPO_CLAIM_FORBIDDEN: 'settings.host.err_claim_forbidden',
  WEBHOOK_SECRET_NOT_APPLICABLE: 'settings.host.err_secret_not_applicable',
  WEBHOOK_URL_NOT_CONFIGURED: 'settings.host.err_url_not_configured',
  REPO_CREDENTIAL_INCOMPLETE: 'settings.host.err_credential_incomplete',
  REHOST_REPAIR_FAILED: 'settings.host.err_rehost_repair_failed',
  REPO_NOT_FOUND: 'settings.host.err_repo_not_found',
  REPO_CREDENTIAL_REJECTED: 'settings.host.err_credential_rejected',
  WEBHOOK_ACTION_FAILED: 'settings.host.err_webhook_action_failed',
  REPO_KEY_INVALID: 'settings.host.err_repo_key_invalid',
  NOT_REPO_OWNER: 'settings.host.err_not_repo_owner',
  REPO_MOVED: 'settings.host.err_repo_moved',
  REPO_DELETED: 'settings.host.err_repo_deleted',
  CREDENTIAL_TOKEN_REJECTED_UPSTREAM: 'settings.host.err_credential_token_rejected',
  CREDENTIAL_PERMISSION_DENIED: 'settings.host.err_credential_permission_denied',
  CREDENTIAL_VERIFY_FAILED: 'settings.host.err_credential_verify_failed',
  ALREADY_REPO_HOST: 'settings.host.err_already_repo_host',
  NOT_REPO_VISIBLE: 'settings.host.err_not_repo_visible',
  REPO_NO_HOST: 'settings.host.err_repo_no_host',
  REPO_PLATFORM_AMBIGUOUS: 'settings.host.err_repo_platform_ambiguous',
}
function _errText(e) {
  const det = (e && (e.detail || {})) || {}
  const code = String(det.error_code || '')
  const key = det.message_key || _ERR_KEYS[code]
  if (key) {
    const text = tOr(key, '')
    if (text) return text
  }
  if (code) {
    const shared = tOr('error.' + code, '')
    if (shared) return shared
  }
  return det.message || det.error_message || (e && e.message) || ''
}
function repairHosting() {
  if (!repo.value || actionRunning.value) return
  actionRunning.value = true
  const errs = []
  G.API.post(_actionUrl('webhook/rebuild'), {})
    .catch((e) => { errs.push(_errText(e)); return null })
    .then((d) => {
      if (d && Array.isArray(d.missing) && !d.missing.length) return d
      return G.API.post(_actionUrl('rehost'), {}).catch((e) => { errs.push(_errText(e)); return null })
    })
    .then((d) => {
      if (d) return d
      return G.API.post(_actionUrl('repair-host'), {})
        .catch((e) => { errs.push(_errText(e)); return null })
    })
    .then((d) => {
      actionRunning.value = false
      _reloadRepoData()
      if (d && Array.isArray(d.missing) && d.missing.length) {
        G.app.showToast(t('settings.host.action_still_missing'), 'warning')
        return
      }
      if (!d) {
        G.app.showToast(errs[errs.length - 1] || t('settings.host.action_failed'), 'warning')
        return
      }
      G.app.showToast(t('settings.host.action_ok'))
    })
    .catch((e) => {
      actionRunning.value = false
      _reloadRepoData()
      G.app.showToast(_errText(e) || t('settings.host.action_failed'), 'warning')
    })
}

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
  if (!body.bot_token) {
    G.app.showToast(t('settings.credentials.bot_token_verify_requires_value'))
    return
  }
  saving.value = true
  verifyOk.value = null
  verifyNote.value = ''
  const _provQ = _repoProviderQuery(r)
  G.API.put('/settings/gitcode-repo/' + r.owner + '/' + r.name + _provQ, body)
    .then((r2) => {
      saving.value = false
      verifyOk.value = (r2 && r2.verified !== false) || null
      if (r2 && r2.verified)
        verifyNote.value = t('settings.credentials.verify_ok', {
          login: r2.verified_login || '',
        })
      if (r2 && r2.credential_health) {
        data.value = Object.assign({}, data.value, {
          credential_health: r2.credential_health,
          bot_token_status: r2.credential_health.state === 'expired' ? 'expired' : '',
          has_repo_bot_token: true,
        })
      }
      botToken.value = ''
      G.app.showToast(t('settings.credentials.repo_config_updated'))
      if (r2.warning) G.app.showToast(r2.warning, 'warning')
      if (r2.scope_warnings && r2.scope_warnings.length)
        r2.scope_warnings.forEach((w) => G.app.showToast(w, 'warning'))
    })
    .catch((e) => {
      saving.value = false
      verifyOk.value = false
      const msg = (e && (e.detail && e.detail.message ? e.detail.message : e.message)) || ''
      verifyNote.value = msg || t('settings.common.update_failed')
      G.app.showToast(verifyNote.value, 'warning')
    })
}

function unhost() {
  const fullName = repo.value.fullName
  G.app.showConfirm(
    t('settings.host.confirm_remove', {
      name: fullName,
      scope: t('settings.host.unhost_warning')
    }),
    function () {
      G.API.post('/repos/remove', { full_name: fullName, repo_key: _repoKey(), provider: _repoProvider() })
        .then(() => {
          G.app.showToast(t('settings.host.unhost_done'))
          try {
            localStorage.removeItem('repo_member_cache')
          } catch (e) {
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

const migrateOwner = ref('')
const migrateState = ref({ loading: false, loaded: false, failed: false, orgs: [], personal: '' })
const migratePlaceholder = computed(() => {
  const s = migrateState.value
  if (s.loading) return t('settings.host.migrate_orgs_loading')
  if (s.failed) return t('settings.host.migrate_orgs_load_failed')
  if (!migrateOptions.value.length) return t('settings.host.migrate_orgs_empty')
  return t('settings.host.migrate_owner_placeholder')
})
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
          }
          try {
            sessionStorage.removeItem('currentRepo')
          } catch (e) {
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
  if (!r) return
  loadMigrateOrgs()
  _reloadRepoData()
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
  background: color-mix(in srgb, var(--r) 10%, transparent);
  border-radius: 6px;
  margin-bottom: 8px;
  color: var(--r);
  font-size: 12px;
}
.sv__health {
  padding: 6px 10px;
  border-radius: 6px;
  margin-bottom: 8px;
  font-size: 12px;
  line-height: 1.45;
}
.sv__health--ok {
  background: color-mix(in srgb, var(--g) 12%, transparent);
  color: var(--g);
}
.sv__health--warn {
  background: color-mix(in srgb, var(--y) 14%, transparent);
  color: var(--y);
}
.sv__health--danger {
  background: color-mix(in srgb, var(--r) 10%, transparent);
  color: var(--r);
}
.sv__health--muted {
  background: var(--bg);
  color: var(--t3);
}
.sv__verify {
  margin-top: 8px;
  font-size: 12px;
  line-height: 1.45;
  word-break: break-word;
}
.sv__verify--ok {
  color: var(--g);
}
.sv__verify--danger {
  color: var(--r);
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
  padding: 8px 16px;
  transition:
    background 0.18s,
    color 0.18s,
    border-color 0.18s;
}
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
.sv__subtabs {
  margin-bottom: 12px;
}
.sv__missing-title {
  margin: 6px 0 4px;
}
.sv__missing {
  margin: 0 0 10px 18px;
  padding: 0;
  color: var(--t2);
  font-size: 12px;
  line-height: 1.6;
}
.sv__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
</style>
