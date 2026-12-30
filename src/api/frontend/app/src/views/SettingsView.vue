<template>
  <div class="sv">
    <!-- B4：子 Tab 栏（仓库接入 / LLM 凭据——仓库级沙箱平台模型凭据；#settings/llm 深链） -->
    <div class="stabs sv__subtabs">
      <a :class="{ ac: curTab === 'gitcode' }" @click="curTab = 'gitcode'">{{ t('settings.host.title') }}</a>
      <a :class="{ ac: curTab === 'llm' }" @click="curTab = 'llm'">{{ t('settings.host.llm_tab') }}</a>
      <a :class="{ ac: curTab === 'notify' }" @click="openNotifyTab">{{ t('settings.notify_pref.tab') }}</a>
    </div>
    <!-- llm 子页签 -->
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
    <div v-if="curTab === 'notify'" class="cd sv__notify">
      <div class="cd-h">
        <h2>{{ t('settings.notify_pref.title') }}</h2>
      </div>
      <TinyLoadingTip v-if="prefLoading" :text="t('settings.common.loading')" />
      <template v-else>
        <div class="sv__pref-block">
          <h3 class="sv__bot-title">{{ t('settings.notify_pref.scope_global') }}</h3>
          <div v-for="f in PREF_FIELD_DEFS" :key="f.key" class="srow">
            <label>{{ t(f.labelKey) }}</label>
            <select
              :disabled="prefSaving || (f.key !== 'master' && masterMuted)"
              :class="{ 'sv__pref-mute': f.key !== 'master' && masterMuted }"
              :value="triToSelect(globalPref[f.key])"
              @change="onGlobalPrefChange(f.key, $event)"
            >
              <option value="">{{ t('settings.notify_pref.inherit') }}</option>
              <option value="1">{{ t('settings.notify_pref.on') }}</option>
              <option value="0">{{ t('settings.notify_pref.off') }}</option>
            </select>
            <span class="ts sv__pref-eff">{{ effectiveLabel(prefData && prefData.effective, f.key) }}</span>
          </div>
        </div>
        <div class="sv__pref-block mt16">
          <h3 class="sv__bot-title">{{ t('settings.notify_pref.repos_title') }}</h3>
          <div class="srow">
            <input
              v-model="newRepoKey"
              type="text"
              :disabled="prefSaving"
              :placeholder="t('settings.notify_pref.repo_placeholder')"
            />
            <button class="bt bt-p" :disabled="prefSaving" @click="addRepoOverride">
              {{ t('settings.notify_pref.add_repo') }}
            </button>
          </div>
          <p v-if="!repoOverrides.length" class="ts t2">{{ t('settings.notify_pref.empty_repos') }}</p>
          <div v-for="row in repoOverrides" :key="row.repo_key" class="sv__pref-repo">
            <div class="sv__pref-repo-head">
              <strong>{{ row.repo_key }}</strong>
              <button class="bt bt-r" :disabled="prefSaving" @click="removeRepoOverride(row.repo_key)">
                {{ t('settings.notify_pref.remove') }}
              </button>
            </div>
            <div v-for="f in PREF_FIELD_DEFS" :key="f.key" class="srow">
              <label>{{ t(f.labelKey) }}</label>
              <select
                :disabled="prefSaving"
                :value="triToSelect(row[f.key])"
                @change="onRepoPrefChange(row, f.key, $event)"
              >
                <option value="">{{ t('settings.notify_pref.inherit') }}</option>
                <option value="1">{{ t('settings.notify_pref.on') }}</option>
                <option value="0">{{ t('settings.notify_pref.off') }}</option>
              </select>
              <span class="ts sv__pref-eff">{{ effectiveLabel(row.effective, f.key) }}</span>
            </div>
          </div>
        </div>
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
        <!-- Issue #7037：「仓库接入」是凭据唯一入口——按后端缺失清单渲染，并给出
             重建 webhook / 生成验签密钥 / 用我的账号重新托管三个动作。 -->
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
            <!-- Issue #7037：用户只点一次。重建 webhook / 生成验签密钥 / 用我的账号托管
                 都是中间步骤，由前端按顺序自动走完，不再摊成三个按钮让人选。 -->
            <button class="bt bt-p" :disabled="actionRunning" @click="repairHosting">
              {{ actionRunning ? t('settings.host.action_running')
                               : t('settings.host.action_repair_all') }}
            </button>
            <p class="ts t2 sv__repair-hint">{{ t('settings.host.action_repair_hint') }}</p>
          </div>
        </div>
        <div class="cd">
          <h3 class="sv__bot-title">{{ t('settings.credentials.devops_bot_title') }}</h3>
          <!-- Issue #4411：仓库维度凭据健康状态（state 由后端 credential_expiry 判定，
               前端只渲染——ok / soon / expired / unknown / none） -->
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
          <!-- Issue #4411「保存并验证」：验证结果（成功登录名 / 失败可行动文案）就地回显，
               不再把失败折叠成一句「更新失败」——用户必须知道是凭据失效还是通道异常 -->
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
import TinyLoadingTip from '@/components/ui/TinyLoadingTip.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import { BROKEN_PUSH_HEALTH, CREDENTIAL_HOST_STATUS, PUSH_HEALTH } from '../lib/credential-health.js'

const G = globalThis

const props = defineProps({ initialTab: { type: String, default: 'gitcode' } })
const repo = ref(null)
// B4：子 Tab（gitcode 默认；#settings/llm 深链由 app.js renderSettings('llm') 注入）
const curTab = ref(props.initialTab === 'llm' ? 'llm' : props.initialTab === 'notify' ? 'notify' : 'gitcode')
const repoKey = computed(() => {
  const r = repo.value
  if (!r) return ''
  return r.repoKey || repoKeyOf(r)
})
const loaded = ref(false)
const error = ref('')
const data = ref({})
const botToken = ref('')
// Issue #4411：保存并验证的进行中状态与结果回执
const saving = ref(false)
const verifyOk = ref(null) // null=未验证 / true=通过 / false=失败
const verifyNote = ref('')

const PREF_FIELD_DEFS = [
  { key: 'master', labelKey: 'settings.notify_pref.master' },
  { key: 'kind_task', labelKey: 'settings.notify_pref.kind_task' },
  { key: 'kind_awaiting', labelKey: 'settings.notify_pref.kind_awaiting' },
  { key: 'kind_pending_review', labelKey: 'settings.notify_pref.kind_pending_review' },
  { key: 'kind_done', labelKey: 'settings.notify_pref.kind_done' },
  { key: 'kind_error', labelKey: 'settings.notify_pref.kind_error' },
  { key: 'kind_handoff_alert', labelKey: 'settings.notify_pref.kind_handoff_alert' },
  { key: 'kind_pipeline_failed', labelKey: 'settings.notify_pref.kind_pipeline_failed' },
]
const PREF_FIELDS = PREF_FIELD_DEFS.map((f) => f.key)
const prefData = ref(null)
const prefLoading = ref(false)
const prefSaving = ref(false)
let prefLoadSeq = 0
const globalPref = ref(emptyPrefForm())
const repoOverrides = ref([])
const newRepoKey = ref('')

function emptyPrefForm() {
  const out = {}
  PREF_FIELDS.forEach((k) => {
    out[k] = null
  })
  return out
}
function pickPrefFields(src) {
  const out = {}
  PREF_FIELDS.forEach((k) => {
    out[k] = src && src[k] !== undefined ? src[k] : null
  })
  return out
}
function triToSelect(v) {
  if (v === null || v === undefined) return ''
  return v ? '1' : '0'
}
// 总开关静音时细类不可操作（置灰禁用）——防止「改了细类却不见效」的疑问（2026-12-25 用户拍板）
const masterMuted = computed(() => globalPref.value.master === false)
function selectToTri(v) {
  if (v === '') return null
  return v === '1'
}
function effectiveLabel(effective, field) {
  const v = effective && effective[field] !== undefined ? effective[field] : true
  return v ? t('settings.notify_pref.effective_on') : t('settings.notify_pref.effective_off')
}
function applyPrefData(d) {
  prefData.value = d
  globalPref.value = pickPrefFields(d)
  repoOverrides.value = ((d && d.repos) || []).map((r) => ({
    repo_key: r.repo_key,
    ...pickPrefFields(r),
    effective: (r && r.effective) || {},
  }))
}
function loadNotifyPrefs() {
  prefLoading.value = true
  const seq = ++prefLoadSeq
  return G.API.get('/im/notify-prefs')
    .then((d) => {
      if (seq !== prefLoadSeq) return
      applyPrefData(d)
      prefLoading.value = false
    })
    .catch(() => {
      if (seq !== prefLoadSeq) return
      prefLoading.value = false
      G.app.showToast(t('settings.notify_pref.load_failed'), 'warning')
    })
}
function openNotifyTab() {
  curTab.value = 'notify'
  if (!prefData.value && !prefLoading.value) loadNotifyPrefs()
}
function saveGlobalPrefs() {
  if (prefSaving.value) return
  prefSaving.value = true
  const body = {}
  PREF_FIELDS.forEach((k) => {
    body[k] = globalPref.value[k]
  })
  G.API.put('/im/notify-prefs', body)
    .then((d) => {
      applyPrefData(d)
      G.app.showToast(t('settings.notify_pref.saved'))
    })
    .catch(() => {
      G.app.showToast(t('settings.notify_pref.save_failed'), 'warning')
      return loadNotifyPrefs()
    })
    .then(() => {
      prefSaving.value = false
    })
}
// 2026-12-25 用户拍板：切换即生效（免保存按钮）——每次下拉变更立即 PUT 全量字段，
// 后端响应带 effective 同步刷新；失败回显 + 重载，防止 UI 与库内不一致。
function onGlobalPrefChange(field, ev) {
  globalPref.value[field] = selectToTri(ev && ev.target ? ev.target.value : '')
  saveGlobalPrefs()
}
function bareRepoKey(value) {
  const s = String(value || '').trim()
  const i = s.indexOf(':')
  return i >= 0 ? s.slice(i + 1) : s
}
function addRepoOverride() {
  if (prefSaving.value) return
  const rk = String(newRepoKey.value || '').trim()
  if (!rk) {
    G.app.showToast(t('settings.notify_pref.repo_invalid'), 'warning')
    return
  }
  const target = bareRepoKey(rk).toLowerCase()
  const existing = repoOverrides.value.find(
    (r) => bareRepoKey(r.repo_key).toLowerCase() === target
  )
  if (existing) {
    newRepoKey.value = ''
    G.app.showToast(t('settings.notify_pref.repo_exists'), 'warning')
    return
  }
  prefSaving.value = true
  G.API.put('/im/notify-prefs/repos/' + encodeURIComponent(rk), emptyPrefForm())
    .then((d) => {
      newRepoKey.value = ''
      const rowKey = (d && d.repo_key) || rk
      const row = {
        repo_key: rowKey,
        ...pickPrefFields(d),
        effective: (d && d.effective) || {},
      }
      repoOverrides.value = repoOverrides.value.concat([row])
      G.app.showToast(t('settings.notify_pref.saved'))
    })
    .catch(() => {
      G.app.showToast(t('settings.notify_pref.save_failed'), 'warning')
      return loadNotifyPrefs()
    })
    .then(() => {
      prefSaving.value = false
    })
}
function saveRepoOverride(row) {
  if (prefSaving.value) return
  prefSaving.value = true
  const body = {}
  PREF_FIELDS.forEach((k) => {
    body[k] = row[k]
  })
  G.API.put('/im/notify-prefs/repos/' + encodeURIComponent(row.repo_key), body)
    .then((d) => {
      const rowKey = (d && d.repo_key) || row.repo_key
      const idx = repoOverrides.value.findIndex((r) => r.repo_key === rowKey)
      if (idx >= 0) {
        const next = repoOverrides.value.slice()
        next[idx] = {
          repo_key: rowKey,
          ...pickPrefFields(d),
          effective: (d && d.effective) || {},
        }
        repoOverrides.value = next
      }
      G.app.showToast(t('settings.notify_pref.saved'))
    })
    .catch(() => {
      G.app.showToast(t('settings.notify_pref.save_failed'), 'warning')
      return loadNotifyPrefs()
    })
    .then(() => {
      prefSaving.value = false
    })
}
// 2026-12-25 用户拍板：仓库覆盖行同样切换即生效（免保存按钮）。
function onRepoPrefChange(row, field, ev) {
  row[field] = selectToTri(ev && ev.target ? ev.target.value : '')
  saveRepoOverride(row)
}
function removeRepoOverride(repoKey) {
  if (prefSaving.value) return
  prefSaving.value = true
  G.API.del('/im/notify-prefs/repos/' + encodeURIComponent(repoKey))
    .then(() => {
      repoOverrides.value = repoOverrides.value.filter((r) => r.repo_key !== repoKey)
      G.app.showToast(t('settings.notify_pref.saved'))
    })
    .catch(() => {
      G.app.showToast(t('settings.notify_pref.remove_failed'), 'warning')
      return loadNotifyPrefs()
    })
    .then(() => {
      prefSaving.value = false
    })
}

function t(key, params) {
  return G.I18N.t(key, params)
}
// tOr pattern (batch 13): t() returns the key itself on miss — never use || fallback
function tOr(key, fallback, params) {
  const v = G.I18N.t(key, params)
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

// ── Issue #4411：仓库维度凭据健康状态（后端已判定，前端只翻译 + 着色）──
const health = computed(() => {
  const h = (data.value && data.value.credential_health) || {}
  return {
    state: h.state || '',
    hasCredential: h.has_credential !== false,
    days: h.expires_in_days,
  }
})
// Issue #6677：推送凭据的实测结论先于到期推算——路径 B 用的是托管人 PAT，失效不体现
// 在仓库级 bot token 上，只认 credential_health 会把「已失效」显示成「无到期信息」。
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
// 到期登记只作提示（上游实测过期才是失效判据），有登记日才有这一句。
const healthExpires = computed(() => {
  const at = String((data.value && data.value.expires_at) || '')
  return at ? t('settings.credentials.health_expires_at', { date: at }) : ''
})
const verifyClass = computed(() => (verifyOk.value === false ? 'sv__verify--danger' : 'sv__verify--ok'))

// ── Issue #7037：仓库接入缺失清单 + 三个补全动作 ──
const actionRunning = ref(false)
const hostStatus = computed(() => String((data.value && data.value.host_status) || ''))
const adminRequired = computed(
  () => hostStatus.value === CREDENTIAL_HOST_STATUS.ADMIN_REQUIRED)
const missingFields = computed(() => {
  // Issue #7037：优先用全量 missing（webhook 未创建也算缺项）；老接口只回
  // credential_missing_fields（要求 webhook 已建），保留兜底。
  const d = data.value || {}
  const arr = Array.isArray(d.missing) && d.missing.length
    ? d.missing
    : (d.credential_missing_fields || [])
  return Array.isArray(arr) ? arr.filter(Boolean) : []
})
// 缺失项词条单一映射：未知字段显示原文，避免裸 key。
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
// Issue #7037：一键修复。用户只点一次：
//   ① webhook/rebuild —— 平台用已有令牌链（托管人 → 平台列 → rc → bot）重建 hook 并生成验签密钥；
//   ② repair-host —— ①仍缺项时修复凭据/状态；Issue #8322 起不再自动调用 rehost 换主。
// 失败文案由前端本地化（与 api.js 统一错误映射同约定）：后端 message 是中文单语，
// 直接上屏会让英文界面出现中文。命中顺序为 message_key（后端下发的本地化键）→
// _ERR_KEYS[error_code] → 全局 error.<code> 表 → 最后才回退后端原文。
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
  REHOST_FORBIDDEN: 'settings.host.err_rehost_forbidden',
  REPO_HOST_CLAIM_FAILED: 'settings.host.err_host_claim_failed',
  REPO_HOST_CONFLICT: 'settings.host.err_host_conflict',
  REPO_UNOWNED_REQUIRES_CLAIM: 'settings.host.err_unowned_requires_claim',
  WEBHOOK_VERIFY_FAILED: 'settings.host.err_webhook_verify_failed',
  // 下面这些码由「一键修复」两条腿（webhook/rebuild、repair-host）各自的上游失败抛出；
  // 漏登一个就会回退中文原文。覆盖关系由
  // tests/api/test_issue_7037_error_code_locale_coverage.py 从后端 raise 站点派生校验。
  REPO_CREDENTIAL_REJECTED: 'settings.host.err_credential_rejected',
  WEBHOOK_ACTION_FAILED: 'settings.host.err_webhook_action_failed',
  REPO_KEY_INVALID: 'settings.host.err_repo_key_invalid',
  NOT_REPO_OWNER: 'settings.host.err_not_repo_owner',
  REPO_MOVED: 'settings.host.err_repo_moved',
  REPO_DELETED: 'settings.host.err_repo_deleted',
  // rehost 复用补绑入口，上游校验失败时抛这三个码（凭据过期 / 无该仓权限 / 上游不可达）
  CREDENTIAL_TOKEN_REJECTED_UPSTREAM: 'settings.host.err_credential_token_rejected',
  CREDENTIAL_PERMISSION_DENIED: 'settings.host.err_credential_permission_denied',
  CREDENTIAL_VERIFY_FAILED: 'settings.host.err_credential_verify_failed',
  ALREADY_REPO_HOST: 'settings.host.err_already_repo_host',
  NOT_REPO_VISIBLE: 'settings.host.err_not_repo_visible',
  REPO_NO_HOST: 'settings.host.err_repo_no_host',
  REPO_PLATFORM_AMBIGUOUS: 'settings.host.err_repo_platform_ambiguous',
}
// 权限闸门错误两个修复入口（webhook/rebuild、repair-host）共用，命中后不再重复请求第二步。
const _REPAIR_GATE_CODES = new Set([
  'REPO_HOSTED_BY_OTHER', 'REPO_UNOWNED_REQUIRES_CLAIM', 'REPO_CLAIM_FORBIDDEN',
  'CAPABILITY_REQUIRED', 'TOKEN_NOT_BOUND', 'REPO_OWNERSHIP_CHECK_UNAVAILABLE',
  'REPO_ADMIN_REQUIRED', 'UPSTREAM_RATE_LIMITED', 'REHOST_FORBIDDEN',
])

function _errText(e) {
  const det = (e && (e.detail || {})) || {}
  const code = String(det.error_code || '')
  // 三级命中：后端下发的本地化键 → 本视图词条 → 全局 error.<code> 表
  // （`shell/locales/*/app.json`，NOT_REPO_OWNER 等存量码在那里）。
  const key = det.message_key || _ERR_KEYS[code]
  if (code === 'REPO_HOSTED_BY_OTHER' || key === 'settings.host.err_hosted_by_other') {
    const host = String(det.host_user || '').trim()
    const hostedKey = host ? 'settings.host.err_hosted_by_other'
                           : 'settings.host.err_hosted_by_other_unknown'
    const hostedText = tOr(hostedKey, '', { host })
    if (hostedText) return hostedText
  }
  if (key) {
    // tOr：命中返回词条，未命中返回空串（t() 本身会把 key 原样返回，不能当命中）
    const text = tOr(key, '')
    if (text) return text
  }
  if (code) {
    const shared = tOr('error.' + code, '')
    if (shared) return shared
  }
  // 兜底：未登记的码不吞错，仍回后端原文（中文单语），并由上面的覆盖门禁拦住新增漏登。
  return det.message || det.error_message || (e && e.message) || ''
}
function repairHosting() {
  if (!repo.value || actionRunning.value) return
  actionRunning.value = true
  const errs = []
  let skipRepair = false
  G.API.post(_actionUrl('webhook/rebuild'), {})
    .catch((e) => {
      errs.push(_errText(e))
      const code = String(((e && e.detail) || {}).error_code || '')
      if (_REPAIR_GATE_CODES.has(code)) skipRepair = true
      return null
    })
    .then((d) => {
      if (d && Array.isArray(d.missing) && !d.missing.length) return d
      if (skipRepair) return null
      // Issue #8322：一键修复只做 webhook/凭据/状态自愈，不得自动调用 rehost 换主；
      // 换托管人必须走单独认领/转移流程。repair-host 不修改 host_user_id。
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
    // CS3-08：末端兜底。上面两步都各自 catch 了上游失败，但成功分支里的
    // _reloadRepoData / showToast 仍可能抛错——没有这一层，actionRunning 永远停在
    // true，按钮禁用直到刷新页面。任何末端失败都复位并给出人话提示。
    .catch((e) => {
      actionRunning.value = false
      _reloadRepoData()
      G.app.showToast(_errText(e) || t('settings.host.action_failed'), 'warning')
    })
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
  if (!body.bot_token) {
    // 未带新凭据 = 没有可验证对象，不要伪造「保存并验证」结论
    G.app.showToast(t('settings.credentials.bot_token_verify_requires_value'))
    return
  }
  saving.value = true
  verifyOk.value = null
  verifyNote.value = ''
  // 同名仓跨平台隔离：带上当前仓库的平台，后端不再按候选集猜是哪一行的仓库级配置
  const _provQ = _repoProviderQuery(r)
  G.API.put('/settings/gitcode-repo/' + r.owner + '/' + r.name + _provQ, body)
    .then((r2) => {
      saving.value = false
      verifyOk.value = (r2 && r2.verified !== false) || null
      // 后端 verification 回执：登录名来自上游 GET /user（不含令牌明文）
      if (r2 && r2.verified)
        verifyNote.value = t('settings.credentials.verify_ok', {
          login: r2.verified_login || '',
        })
      // 健康状态随保存刷新（后端按 credential_expiry 重算，前端不自己算）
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
      // 后端已给可行动文案（仓库凭据失效 / 校验通道不可用），原文照显——
      // 折叠成「更新失败」正是用户反馈里排障方向被带偏的原因
      const msg = (e && (e.detail && e.detail.message ? e.detail.message : e.message)) || ''
      verifyNote.value = msg || t('settings.common.update_failed')
      G.app.showToast(verifyNote.value, 'warning')
    })
}

function unhost() {
  const fullName = repo.value.fullName
  // 清理范围只有一个来源（settings.host.unhost_warning）：确认弹窗把区块警告整段带进来，
  // 避免弹窗与警告页各存一份清单后漂移（弹窗遮住区块警告，只按弹窗确认的人会漏项）。
  G.app.showConfirm(
    t('settings.host.confirm_remove', {
      name: fullName,
      scope: t('settings.host.unhost_warning')
    }),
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
  if (curTab.value === 'notify') loadNotifyPrefs()
  const r = repo.value
  if (!r) return // no current repo → select_repo_first hint (legacy behavior)
  loadMigrateOrgs() // Issue #543：目标组织下拉数据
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
/* Issue #4411：仓库维度凭据健康状态 / 保存并验证回执（状态色与 account 页同词汇） */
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
/* 皮肤由 .bt.bt-r 提供，这里只补这张卡片需要的尺寸 */
.sv__unhost-btn {
  padding: 8px 16px;
  transition:
    background 0.18s,
    color 0.18s,
    border-color 0.18s;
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
.sv__subtabs {
  margin-bottom: 12px;
}
/* Issue #7037：仓库接入缺失清单与动作区 */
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
.sv__pref-block {
  margin-top: 4px;
}
.sv__pref-repo {
  border: 1px solid var(--chip-bg);
  border-radius: 6px;
  padding: 10px 12px;
  margin-top: 10px;
}
.sv__pref-repo-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.sv__pref-eff {
  white-space: nowrap;
}
/* 总开关静音时细类置灰（2026-12-25 用户拍板） */
select.sv__pref-mute {
  opacity: 0.45;
  cursor: not-allowed;
}
</style>
