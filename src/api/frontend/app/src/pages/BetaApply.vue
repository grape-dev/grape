<template>
  <div class="beta">
    <AGCard v-if="ready" class="beta__card">
      <div class="beta__logo">
        <img :src="logoSrc" alt="Grape" />
        <h1>{{ t('title') }}</h1>
        <p>{{ t('subtitle') }}</p>
      </div>

      <div class="beta__step-title">{{ t('step_basic') }}</div>
      <div class="beta__field">
        <label>{{ t('lbl_platform') }} <span class="beta__req">*</span></label>
        <select v-model="form.fAccountType" :disabled="verifyLocked">
          <option v-if="!platformOptions.length" value="" disabled>…</option>
          <option v-for="p in platformOptions" :key="p.provider" :value="p.provider">{{ p.name }}</option>
        </select>
      </div>
      <div class="beta__field">
        <label>{{ t('lbl_username') }} <span class="beta__req">*</span></label>
        <div class="beta__code-row">
          <input v-model="form.fAccountName" type="text" :placeholder="t('ph_username')"
                 :disabled="verifyLocked" />
          <!-- Issue #6300 A 档：用我的渠道账号验证——走一次 OAuth 只取身份，
               回调后服务端签发核验凭据，页面自动填渠道与账号名并锁定。
               按钮与邮箱验证码按钮同款小按钮（beta__code-btn），放输入框右侧。 -->
          <button v-if="!verifyLocked" type="button" class="beta__code-btn"
                  :disabled="verifying || !form.fAccountType"
                  @click="startVerify">{{ t('btn_verify_short') }}</button>
        </div>
        <p v-if="verifyLocked" class="beta__hint beta__hint--ok">
          {{ t('verify_locked', { platform: accountPlatformName }) }}
        </p>
        <p v-if="accountCheckStatus === 'not_found'" class="beta__hint beta__hint--error">
          {{ t('err_account_not_found', { platform: accountPlatformName }) }}
        </p>
        <p v-else-if="accountCheckStatus === 'unknown'" class="beta__hint">
          {{ t('account_check_unknown') }}
        </p>
        <p v-else-if="accountCheckStatus === 'checking'" class="beta__hint">
          {{ t('account_checking') }}
        </p>
      </div>
      <div class="beta__field">
        <label>{{ t('lbl_email') }} <span class="beta__req">*</span></label>
        <input v-model="form.fEmail" type="email" placeholder="user@example.com" />
      </div>
      <!-- Issue #4481：系统邮件已配置时，申请邮箱必须先通过验证码；未配置时整块隐藏 -->
      <div v-if="emailConfigured !== false" class="beta__field">
        <label>{{ t('lbl_email_code') }} <span class="beta__req">*</span></label>
        <div class="beta__code-row">
          <input
            v-model="form.fEmailCode"
            type="text"
            inputmode="numeric"
            maxlength="6"
            autocomplete="one-time-code"
            :placeholder="t('ph_email_code')"
          />
          <button
            type="button"
            class="beta__code-btn"
            :disabled="codeSending || codeCooldown > 0"
            @click="sendEmailCode"
          >
            {{ codeCooldown > 0 ? t('resend_in', { n: codeCooldown }) : t('send_code') }}
          </button>
        </div>
        <p class="beta__hint">{{ t('email_verify_hint') }}</p>
      </div>
      <p v-else class="beta__hint beta__hint--field">
        {{ t('email_verify_skipped') }}
      </p>
      <div class="beta__field">
        <label>{{ t('lbl_phone') }}</label>
        <input v-model="form.fPhone" type="text" :placeholder="t('ph_phone_optional')" />
      </div>

      <div class="beta__step-title">{{ t('step_identity') }}</div>
      <div class="beta__field">
        <label>{{ t('lbl_identity') }} <span class="beta__req">*</span></label>
        <div class="beta__id-grid">
          <div
            v-for="id in identities"
            :key="id.type"
            :class="['beta__id-card', { selected: identity === id.type }]"
            @click="identity = id.type"
          >
            <span class="icon">{{ id.icon }}</span>
            <div class="info">
              <div class="title">{{ t(id.key) }}</div>
              <div class="desc">{{ t(id.descKey) }}</div>
            </div>
          </div>
        </div>
      </div>

      <!-- student branch -->
      <div v-if="identity === 'student'" class="beta__branch">
        <div class="beta__field">
          <label>{{ t('lbl_education') }} <span class="beta__req">*</span></label>
          <div class="beta__radio-group">
            <label
              v-for="opt in educationOpts"
              :key="opt"
              :class="['beta__radio-item', { selected: radio.education === v(opt) }]"
            >
              <input v-model="radio.education" type="radio" :value="v(opt)" style="display: none" />
              {{ t(opt) }}
              <input
                v-if="opt === 'opt_other'"
                v-model="other.education"
                type="text"
                :placeholder="t('ph_enter')"
                class="beta__other-text"
              />
            </label>
          </div>
        </div>
        <div class="beta__field">
          <label>{{ t('lbl_major') }} <span class="beta__req">*</span></label>
          <div class="beta__radio-group">
            <label
              v-for="opt in majorOpts"
              :key="opt"
              :class="['beta__radio-item', { selected: radio.major === v(opt) }]"
            >
              <input v-model="radio.major" type="radio" :value="v(opt)" style="display: none" />
              {{ t(opt) }}
              <input
                v-if="opt === 'opt_other'"
                v-model="other.major"
                type="text"
                :placeholder="t('ph_enter')"
                class="beta__other-text"
              />
            </label>
          </div>
        </div>
      </div>

      <!-- enterprise branch -->
      <div v-if="identity === 'enterprise'" class="beta__branch">
        <div class="beta__field">
          <label>{{ t('lbl_company_size') }} <span class="beta__req">*</span></label>
          <div class="beta__radio-group">
            <label
              v-for="opt in companySizeOpts"
              :key="opt"
              :class="['beta__radio-item', { selected: radio.companySize === v(opt) }]"
            >
              <input v-model="radio.companySize" type="radio" :value="v(opt)" style="display: none" />
              {{ t(opt) }}
            </label>
          </div>
        </div>
        <div class="beta__field">
          <label>{{ t('lbl_role') }} <span class="beta__req">*</span></label>
          <div class="beta__radio-group">
            <label
              v-for="opt in roleOpts"
              :key="opt"
              :class="['beta__radio-item', { selected: radio.role === v(opt) }]"
            >
              <input v-model="radio.role" type="radio" :value="v(opt)" style="display: none" />
              {{ t(opt) }}
              <input
                v-if="opt === 'opt_other'"
                v-model="other.role"
                type="text"
                :placeholder="t('ph_enter')"
                class="beta__other-text"
              />
            </label>
          </div>
        </div>
        <div class="beta__field">
          <label>{{ t('lbl_use_case') }} <span class="beta__req">*</span>{{ t('multiselect_suffix') }}</label>
          <div class="beta__checkbox-group">
            <label
              v-for="opt in entUseCaseOpts"
              :key="opt"
              :class="[
                'beta__checkbox-item',
                { selected: checks.entUseCases.some((c) => c.v === v(opt)) },
              ]"
            >
              <input
                type="checkbox"
                ::value="v(opt)"
                :checked="checks.entUseCases.some((c) => c.v === v(opt))"
                style="display: none"
                @change="toggleCheck('entUseCases', v(opt), $event)"
              />
              {{ t(opt) }}
              <input
                v-if="opt === 'opt_other'"
                v-model="other.entUseCases"
                type="text"
                :placeholder="t('ph_enter')"
                class="beta__other-text"
              />
            </label>
          </div>
        </div>
      </div>

      <!-- opc branch -->
      <div v-if="identity === 'opc'" class="beta__branch">
        <div class="beta__field">
          <label>{{ t('lbl_occupation') }} <span class="beta__req">*</span></label>
          <div class="beta__radio-group">
            <label
              v-for="opt in occupationOpts"
              :key="opt"
              :class="['beta__radio-item', { selected: radio.occupation === v(opt) }]"
            >
              <input v-model="radio.occupation" type="radio" :value="v(opt)" style="display: none" />
              {{ t(opt) }}
              <input
                v-if="opt === 'opt_other'"
                v-model="other.occupation"
                type="text"
                :placeholder="t('ph_enter')"
                class="beta__other-text"
              />
            </label>
          </div>
        </div>
        <div class="beta__field">
          <label>{{ t('lbl_opc_use_case') }} <span class="beta__req">*</span>{{ t('multiselect_suffix') }}</label>
          <div class="beta__checkbox-group">
            <label
              v-for="opt in opcUseCaseOpts"
              :key="opt"
              :class="[
                'beta__checkbox-item',
                { selected: checks.opcUseCases.some((c) => c.v === v(opt)) },
              ]"
            >
              <input
                type="checkbox"
                ::value="v(opt)"
                :checked="checks.opcUseCases.some((c) => c.v === v(opt))"
                style="display: none"
                @change="toggleCheck('opcUseCases', v(opt), $event)"
              />
              {{ t(opt) }}
              <input
                v-if="opt === 'opt_other'"
                v-model="other.opcUseCases"
                type="text"
                :placeholder="t('ph_enter')"
                class="beta__other-text"
              />
            </label>
          </div>
        </div>
      </div>

      <!-- other branch -->
      <div v-if="identity === 'other'" class="beta__branch">
        <div class="beta__field">
          <label>{{ t('lbl_other_desc') }} <span class="beta__req">*</span></label>
          <input v-model="form.fOtherDesc" type="text" :placeholder="t('ph_other_desc')" />
        </div>
        <div class="beta__field">
          <label
            >{{ t('lbl_other_use_case') }} <span class="beta__req">*</span>{{ t('multiselect_suffix') }}</label
          >
          <div class="beta__checkbox-group">
            <label
              v-for="opt in otherUseCaseOpts"
              :key="opt"
              :class="[
                'beta__checkbox-item',
                { selected: checks.otherUseCases.some((c) => c.v === v(opt)) },
              ]"
            >
              <input
                type="checkbox"
                ::value="v(opt)"
                :checked="checks.otherUseCases.some((c) => c.v === v(opt))"
                style="display: none"
                @change="toggleCheck('otherUseCases', v(opt), $event)"
              />
              {{ t(opt) }}
              <input
                v-if="opt === 'opt_other'"
                v-model="other.otherUseCases"
                type="text"
                :placeholder="t('ph_enter')"
                class="beta__other-text"
              />
            </label>
          </div>
        </div>
      </div>

      <div class="beta__step-title">{{ t('step_reason') }} <span class="beta__req">*</span></div>
      <div class="beta__field">
        <textarea
          v-model="form.fReason"
          rows="3"
          :placeholder="t('ph_reason')"
        ></textarea>
      </div>

      <AGButton
        block
        size="lg"
        :disabled="submitting || accountCheckStatus === 'checking' || accountCheckStatus === 'not_found'"
        class="beta__submit"
        @click="submitForm"
      >
        {{ submitting ? t('submitting') : t('submit') }}
      </AGButton>
    </AGCard>

    <div v-if="toastMsg" class="beta__toast">{{ toastMsg }}</div>

    <div v-if="success" class="beta__success-overlay">
      <div class="beta__success-box">
        <div class="check">✓</div>
        <h2>{{ t('success_title') }}</h2>
        <p>{{ t('success_body') }}</p>
        <p v-if="emailVerifyMessage" class="beta__success-note">{{ emailVerifyMessage }}</p>
        <p class="countdown">{{ t('countdown_suffix', { n: countdown }) }}</p>
      </div>
    </div>
  </div>
</template>

<script setup>
import { reactive, ref, computed, watch, onMounted, onBeforeUnmount } from 'vue'

const G = globalThis
import AGCard from '@/components/ui/AGCard.vue'
const logoSrc = '/static/img/grape-logo.jpg?v=1'
import AGButton from '@/components/ui/AGButton.vue'

const _FORM_KEY = 'beta_apply_form'

// 选项一律存 i18n key：显示走当前语言包，提交值仍取 zh 规范文本（后端契约不变）
const identities = [
  { type: 'student', icon: '🎓', key: 'id_student', descKey: 'id_student_desc' },
  { type: 'enterprise', icon: '🏢', key: 'id_enterprise', descKey: 'id_enterprise_desc' },
  { type: 'opc', icon: '💼', key: 'id_opc', descKey: 'id_opc_desc' },
  { type: 'other', icon: '📋', key: 'id_other', descKey: 'id_other_desc' },
]
const educationOpts = ['edu_bachelor', 'edu_master', 'edu_phd', 'edu_teacher', 'opt_other']
const majorOpts = ['major_cs', 'major_ai', 'major_ds', 'major_ee', 'major_stem', 'major_business', 'opt_other']
const companySizeOpts = ['size_1_10', 'size_11_50', 'size_51_200', 'size_201_1000', 'size_1000_plus']
const roleOpts = ['role_dev', 'role_architect', 'role_pm', 'role_pjm', 'role_mgmt', 'opt_other']
const entUseCaseOpts = [
  'ent_uc_software',
  'ent_uc_agent',
  'ent_uc_office',
  'ent_uc_internal',
  'ent_uc_data',
  'ent_uc_ops',
  'opt_other',
]
const occupationOpts = ['occ_software', 'occ_ai', 'occ_ecommerce', 'occ_content', 'occ_saas', 'occ_consulting', 'opt_other']
const opcUseCaseOpts = [
  'opc_uc_product',
  'opc_uc_coding',
  'opc_uc_agent',
  'opc_uc_automation',
  'opc_uc_content',
  'opc_uc_data',
  'opc_uc_ops',
  'opt_other',
]
const otherUseCaseOpts = [
  'other_uc_study',
  'other_uc_work',
  'other_uc_coding',
  'other_uc_startup',
  'other_uc_content',
  'other_uc_data',
  'other_uc_automation',
  'opt_other',
]

// 登录渠道目录（/auth/providers）：内测申请的「平台」不再写死 gitcode/github，
// 选项 = 运行时登录渠道（含 gitee / 华为 等纯登录渠道），名字用目录 name。
// 目录不可用时 = 空列表（不写死双平台兜底；与引导页 T4 同口径），submit 前要求已选
const platformOptions = ref([])

const form = reactive({
  fAccountType: '',
  fAccountName: '',
  fEmail: '',
  fEmailCode: '',
  fPhone: '',
  fReason: '',
  fOtherDesc: '',
})
const identity = ref('')

// Issue #5297：账号存在性探测状态（'' 未探测 / checking / found / not_found / unknown）。
// 仅 not_found 禁用「申请」；unknown（超时/429/无匿名端点，如华为）fail-open 不禁用。
const accountCheckStatus = ref('')
const accountPlatformName = computed(() => {
  const hit = platformOptions.value.find((p) => p.provider === form.fAccountType)
  return hit ? hit.name : form.fAccountType
})
let accountCheckTimer = null
let accountCheckSeq = 0
let accountCheckAbort = null

// Issue #4481：邮箱验证码（系统邮件已配置时提交前必须先验；未配置时整块隐藏）。
// emailConfigured=null 表示尚未取到：验证码框照常展示，但**不在前端拦截**——
// 是否必需由后端按实际邮件配置判定（缺码回 400 CODE_INVALID），避免状态未取到时
// 把用户卡在无法提交、也无法发码的死角。
const emailConfigured = ref(null)
const codeSending = ref(false)
const codeCooldown = ref(0)
const emailVerifyMessage = ref('')
// Issue #6300 A 档：归属核验态
const verifying = ref(false)
const verifyLocked = ref(false)
const verifyToken = ref('')
// B 档多绑定时保持手填（不替用户猜），不引入未渲染的选择状态
let codeTimer = null

// 语言包：zh 永远装载（提供提交用规范文本），当前语言用于显示
const ready = ref(false)
const pack = ref({})
const zhPack = ref({})
function t(key, vars) {
  let out = pack.value[key] || zhPack.value[key] || key
  if (vars) {
    for (const [k, v] of Object.entries(vars)) out = out.split('{' + k + '}').join(String(v))
  }
  return out
}
function v(key) {
  return zhPack.value[key] || key
}
async function loadPacks() {
  const lang = G.localStorage.getItem('grapeLang') || 'zh'
  const fetchPack = async (l) => {
    const r = await fetch('/static/locales/' + l + '/beta_apply.json')
    return r.ok ? await r.json() : {}
  }
  zhPack.value = await fetchPack('zh')
  pack.value = lang === 'zh' ? zhPack.value : await fetchPack(lang)
  ready.value = true
}
const radio = reactive({ education: '', major: '', companySize: '', role: '', occupation: '' })
const other = reactive({
  education: '',
  major: '',
  role: '',
  occupation: '',
  entUseCases: '',
  opcUseCases: '',
  otherUseCases: '',
})
const checks = reactive({ entUseCases: [], opcUseCases: [], otherUseCases: [] })
const submitting = ref(false)
const toastMsg = ref('')
const success = ref(false)
const countdown = ref(3)

function toggleCheck(group, value, ev) {
  const list = checks[group]
  const idx = list.findIndex((c) => c.v === value)
  if (ev.target.checked && idx === -1) list.push({ v: value, o: '' })
  if (!ev.target.checked && idx !== -1) list.splice(idx, 1)
}

function showToast(msg) {
  toastMsg.value = msg
  setTimeout(() => (toastMsg.value = ''), 3000)
}

// Issue #205 parity: persist to sessionStorage on every input/change
function collectFormData() {
  return {
    fAccountType: form.fAccountType,
    fAccountName: form.fAccountName,
    fEmail: form.fEmail,
    fPhone: form.fPhone,
    fReason: form.fReason,
    fOtherDesc: form.fOtherDesc,
    _identity: identity.value,
    r_education: radio.education,
    r_major: radio.major,
    r_companySize: radio.companySize,
    r_role: radio.role,
    r_occupation: radio.occupation,
    ro_education: other.education,
    ro_major: other.major,
    ro_role: other.role,
    ro_occupation: other.occupation,
    c_entUseCases: checks.entUseCases.map((c) => ({
      v: c.v,
      ...(c.v === v('opt_other') ? { o: other.entUseCases } : {}),
    })),
    c_opcUseCases: checks.opcUseCases.map((c) => ({
      v: c.v,
      ...(c.v === v('opt_other') ? { o: other.opcUseCases } : {}),
    })),
    c_otherUseCases: checks.otherUseCases.map((c) => ({
      v: c.v,
      ...(c.v === v('opt_other') ? { o: other.otherUseCases } : {}),
    })),
  }
}
function saveForm() {
  try {
    sessionStorage.setItem(_FORM_KEY, JSON.stringify(collectFormData()))
  } catch (e) {
    /* ignore */
  }
}
watch([form, identity, radio, other, checks], () => saveForm(), { deep: true })

// Issue #205 parity: restore from sessionStorage, then URL params override platform/username
async function loadPlatformOptions() {
  try {
    const r = await fetch('/api/auth/providers')
    if (!r.ok) return
    const d = await r.json()
    // Issue #4481：与登录渠道同源判定「系统邮件是否可用」，决定是否要求申请邮箱验证码
    if (d && typeof d.email_configured === 'boolean') emailConfigured.value = d.email_configured
    const list = (d && d.providers) || []
    // Issue #5297：只列已配置渠道（configured=true），未配置渠道不可选；保持服务端展示序
    const opts = list
      .filter((p) => p && p.provider && p.configured !== false)
      .map((p) => ({ provider: p.provider, name: p.name || p.provider }))
    if (opts.length) {
      platformOptions.value = opts
      // 当前值不在目录里（例如目录新增/移除）→ 落到第一个渠道，避免提交一个不存在的平台
      if (!opts.some((p) => p.provider === form.fAccountType)) form.fAccountType = opts[0].provider
    }
  } catch (e) {
    /* 目录不可用：保留兜底两项，不阻断申请 */
  }
}

// Issue #5297 探测契约常量：与老壳 shell/js/app.js 的 _BA_ACCOUNT_CHECK_* 同名同值。
// 两套前端运行时不同（Vue ESM / 老壳 IIFE）无法共享模块，靠同名常量 + 契约测试锁死。
const ACCOUNT_CHECK_DEBOUNCE_MS = 600
const ACCOUNT_CHECK_TIMEOUT_MS = 5000
const ACCOUNT_CHECK_ENDPOINT = '/api/settings/beta-apply/check-account'

// 防抖后调匿名探测端点；返回三态（found / not_found / unknown）。
// 探测失败/网络异常一律按 unknown 处理（fail-open），不阻断申请。
function scheduleAccountCheck() {
  if (accountCheckTimer) clearTimeout(accountCheckTimer)
  if (accountCheckAbort) { accountCheckAbort.abort(); accountCheckAbort = null }
  const type = form.fAccountType
  const name = form.fAccountName.trim()
  const seq = ++accountCheckSeq
  if (!type || !name) {
    accountCheckStatus.value = ''
    return
  }
  accountCheckStatus.value = 'checking'
  accountCheckTimer = setTimeout(() => {
    // 网络挂起兜底：5s 未返回即 abort 并按 unknown 放行，避免 checking 永久禁用按钮。
    const controller = new AbortController()
    accountCheckAbort = controller
    const abortTimer = setTimeout(() => controller.abort(), ACCOUNT_CHECK_TIMEOUT_MS)
    fetch(ACCOUNT_CHECK_ENDPOINT, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ accountType: type, accountName: name }),
      signal: controller.signal,
    })
      .then(async (r) => ({ ok: r.ok, data: await r.json() }))
      .then(({ ok, data }) => {
        if (seq !== accountCheckSeq) return
        const st = ok && data && data.status ? data.status : 'unknown'
        accountCheckStatus.value = st === 'found' || st === 'not_found' ? st : 'unknown'
      })
      .catch(() => {
        if (seq === accountCheckSeq) accountCheckStatus.value = 'unknown'
      })
      .finally(() => {
        clearTimeout(abortTimer)
        if (accountCheckAbort === controller) accountCheckAbort = null
      })
  }, ACCOUNT_CHECK_DEBOUNCE_MS)
}
watch([() => form.fAccountType, () => form.fAccountName], () => scheduleAccountCheck())

onBeforeUnmount(() => {
  if (codeTimer) clearInterval(codeTimer)
  if (accountCheckTimer) clearTimeout(accountCheckTimer)
  if (accountCheckAbort) { accountCheckAbort.abort(); accountCheckAbort = null }
})

onMounted(async () => {
  await loadPacks()
  await loadPlatformOptions()
  try {
    const raw = sessionStorage.getItem(_FORM_KEY)
    if (raw) {
      const data = JSON.parse(raw)
      for (const k of [
        'fAccountType',
        'fAccountName',
        'fEmail',
        'fPhone',
        'fReason',
        'fOtherDesc',
      ]) {
        if (data[k] !== undefined && data[k] !== '') form[k] = data[k]
      }
      if (data._identity) identity.value = data._identity
      for (const name of ['education', 'major', 'companySize', 'role', 'occupation']) {
        if (data['r_' + name] !== undefined) radio[name] = data['r_' + name]
        if (data['ro_' + name] !== undefined) other[name] = data['ro_' + name]
      }
      for (const dn of ['entUseCases', 'opcUseCases', 'otherUseCases']) {
        if (Array.isArray(data['c_' + dn])) {
          checks[dn] = data['c_' + dn]
          const oth = data['c_' + dn].find((c) => c.v === v('opt_other'))
          if (oth && oth.o) other[dn] = oth.o
        }
      }
    }
  } catch (e) {
    /* ignore */
  }
  // B 档取已绑定身份：登录态走 shell 的 API 桥（ensureTokenValid 自动带
// Bearer——裸 fetch 无鉴权头恒 401，B 档整条不可达，审查观察 1）；无桥或
// 未登录（token 空 → 401）时静默走手填，语义不变。
async function _verifiedIdentities() {
  const api = (typeof window !== 'undefined' && window.API) || null
  if (api && typeof api.get === 'function') {
    // API.get(BASE='/api')：路径要相对形式
    return api.get('/auth/beta-apply/verified-identities')
  }
  return fetch('/api/auth/beta-apply/verified-identities', { credentials: 'include' })
}
const params = new URLSearchParams(window.location.search)
  const platform = params.get('platform')
  // Issue #6300 A 档：OAuth verify 回调带核验凭据（verify_token + verify_login）
  const vTok = params.get('verify_token')
  if (vTok) {
    pendingVerifyLogin.value = params.get('verify_login') || ''
    consumeVerifyToken(vTok, params.get('verify_provider') || platform || '')
    return   // 凭据路径短路：不再读 prefill/登录预填（互斥）
  }
  // Issue #6300 B 档：浏览器已有平台登录态 → 取该账号已绑定身份自动带入
  // （只在有登录态时成功；匿名/未登录静默跳过=手填路径）。
  try {
    const r = await _verifiedIdentities()
    if (r.ok) {
      const d = await r.json()
      const items = (d && d.identities) || []
      if (items.length === 1) {
        // 单一绑定：自动带入并锁定（多绑定不猜——保持手填，用户自己选）
        form.fAccountType = items[0].provider
        form.fAccountName = items[0].username
        verifyLocked.value = true
        // B 档无独立凭据：已登录事实即归属证据，提交按 prefill 标记走
        verifyToken.value = ''
      }
    }
  } catch (e) { /* 未登录/接口异常：静默走手填 */ }
  const prefillTicket = params.get('prefill_ticket')
  if (platform) form.fAccountType = platform
  // #3054 加固后用户名不再走 URL（XSS 面）；白名单拦截时服务端签发一次性
  // 票据，这里凭票换 platform/username 恢复自动填充（单次消费、10 分钟 TTL，
  // 失败静默降级为手动填写）。
  if (prefillTicket) {
    try {
      const resp = await fetch('/api/auth/beta-apply/prefill?ticket=' + encodeURIComponent(prefillTicket))
      const d = resp.ok ? await resp.json() : null
      if (d && d.platform) form.fAccountType = d.platform
      if (d && d.username) form.fAccountName = d.username
    } catch (e) { /* 票据无效/过期：手动填写 */ }
  }
})

function otherOr(value, otherValue, fallback) {
  if (value === v('opt_other')) return otherValue.trim() ? otherValue.trim() : fallback
  return value
}

function startCooldown(sec) {
  codeCooldown.value = sec
  if (codeTimer) clearInterval(codeTimer)
  codeTimer = setInterval(() => {
    codeCooldown.value--
    if (codeCooldown.value <= 0) {
      clearInterval(codeTimer)
      codeTimer = null
    }
  }, 1000)
}

// 提交失败的错误码 → i18n key（后端 error_code 是稳定契约，message 仅供兜底）
const _SUBMIT_ERROR_KEYS = {
  REASON_REQUIRED: 'err_reason',
  BETA_APPLY_USERNAME_NOT_FOUND: 'err_username_not_found',
}

// 发码失败的错误码 → i18n key（后端 error_code 是稳定契约，message 仅供兜底）
const _CODE_ERROR_KEYS = {
  EMAIL_INVALID: 'err_code_email_invalid',
  RATE_LIMITED: 'err_code_rate_limited',
  IP_LIMITED: 'err_code_rate_limited',
  CODE_SEND_FAILED: 'err_code_send_failed',
  CODE_STORE_FAILED: 'err_code_store_failed',
  CRYPTO_UNAVAILABLE: 'err_crypto_unavailable',
}

// Issue #4481：申请邮箱发码。未配置系统邮件时后端回 email_configured=false，
// 前端就地收起验证码要求并提示「可直接提交」，不再要求用户等一封永远不会来的信。
function sendEmailCode() {
  const email = form.fEmail.trim()
  if (!email) return showToast(t('err_email'))
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) return showToast(t('err_email_format'))
  codeSending.value = true
  fetch('/api/settings/beta-apply/send-code', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email }),
  })
    .then(async (r) => ({ ok: r.ok, data: await r.json() }))
    .then(({ ok, data }) => {
      codeSending.value = false
      if (data && data.email_configured === false) {
        emailConfigured.value = false
        showToast(data.message || t('email_verify_skipped'))
        return
      }
      if (ok && data && (data.success || data.email_configured)) {
        emailConfigured.value = true
        startCooldown(60)
        showToast(data.message || t('code_sent'))
        return
      }
      // 错误文案同样走 i18n：error_code → key，未登记的码才回落后端 message（中文）
      const code = (data && data.detail && data.detail.error_code) || ''
      const key = _CODE_ERROR_KEYS[code]
      const msg = (key && t(key)) || (data && data.detail && data.detail.message) || t('err_send_code')
      showToast(msg)
    })
    .catch((e) => {
      codeSending.value = false
      showToast(t('err_network', { msg: e }))
    })
}

function buildSurveyData() {
  if (identity.value === 'student') {
    const edu = otherOr(radio.education, other.education, '')
    const major = otherOr(radio.major, other.major, '')
    if (!radio.education || !radio.major || !edu || !major) return null
    return { identity: 'student', education: edu, major }
  }
  if (identity.value === 'enterprise') {
    const size = radio.companySize
    const role = otherOr(radio.role, other.role, '')
    const cases = checks.entUseCases.map((c) =>
      c.v === '其他' ? (other.entUseCases.trim() ? other.entUseCases.trim() : v('opt_other')) : c.v
    )
    if (!size || !radio.role || !role || cases.length === 0) return null
    return { identity: 'enterprise', companySize: size, role, useCases: cases }
  }
  if (identity.value === 'opc') {
    const occ = otherOr(radio.occupation, other.occupation, '')
    const cases = checks.opcUseCases.map((c) =>
      c.v === '其他' ? (other.opcUseCases.trim() ? other.opcUseCases.trim() : v('opt_other')) : c.v
    )
    if (!radio.occupation || !occ || cases.length === 0) return null
    return { identity: 'opc', occupation: occ, useCases: cases }
  }
  if (identity.value === 'other') {
    const desc = form.fOtherDesc.trim()
    const cases = checks.otherUseCases.map((c) =>
      c.v === '其他' ? (other.otherUseCases.trim() ? other.otherUseCases.trim() : v('opt_other')) : c.v
    )
    if (!desc || cases.length === 0) return null
    return { identity: 'other', description: desc, useCases: cases }
  }
  return null
}

// Issue #6300 A 档：「用我的渠道账号验证」——弹窗走 OAuth（mode=verify，
// 只取身份不建号不落会话）；回调重定向回本页并带 verify_token 参数。
function startVerify() {
  verifying.value = true
  // 当前页跳转（非弹窗）：授权完成后回调 302 回本页带 verify_token，
  // onMounted 读取并锁定——弹窗模式需要 postMessage 协议，申请页不做。
  fetch('/api/auth/login/' + encodeURIComponent(form.fAccountType) + '?mode=verify', {
    headers: { 'Content-Type': 'application/json' },
  })
    .then((r) => r.json())
    .then((d) => {
      if (d && d.redirect_url) window.location.href = d.redirect_url
      else {
        verifying.value = false
        showToast(t('err_verify_start'))
      }
    })
    .catch(() => {
      verifying.value = false
      showToast(t('err_verify_start'))
    })
}

// 回调带凭据回页：验签前的本地消费——锁定渠道与账号名（提交时随表单带凭据）。
function consumeVerifyToken(tok, provider) {
  verifyToken.value = tok
  if (provider) form.fAccountType = provider
    // #3054 口径由服务端凭据自证——这里用签发侧的附带回传）。
  form.fAccountName = pendingVerifyLogin.value || form.fAccountName
  verifyLocked.value = true
}

// OAuth 回调把 login 放进 URL hash（#6300 由服务端 redirect 的
// verify_login 参数携带，与 token 一起）——与 prefill 同读法。
let pendingVerifyLogin = ref('')

function submitForm() {
  const accountName = form.fAccountName.trim()
  const email = form.fEmail.trim()
  if (!accountName) return showToast(t('err_username'))
  // Issue #5297：探测明确判定账号不存在时不允许提交（服务端另有同口径闸兜底）
  if (accountCheckStatus.value === 'not_found') return showToast(t('err_username_not_found'))
  if (!email) return showToast(t('err_email'))
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) return showToast(t('err_email_format'))
  // 确认「系统邮件已配置」时才在前端拦；状态未知交给后端判定（后端缺码回 400）
  if (emailConfigured.value === true && !form.fEmailCode.trim()) {
    return showToast(t('err_email_code'))
  }
  if (!identity.value) return showToast(t('err_identity'))
  const surveyData = buildSurveyData()
  if (!surveyData) return showToast(t('err_required'))
  // Issue #4961：申请理由必填——空/纯空格在发请求前拦截；草稿恢复路径同样走这里，不豁免
  if (!form.fReason.trim()) return showToast(t('err_reason'))

  submitting.value = true
  const payload = {
    accountType: form.fAccountType,
    accountName,
    email,
    code: form.fEmailCode.trim(),
    identityType: identity.value,
    phone: form.fPhone.trim(),
    reason: form.fReason.trim(),
    surveyData,
    // Issue #6300：归属核验凭据（A 档签发）；B 档登录预填标记为空 token
    // 但 verified 判定在服务端按提交账号与登录预填一致性处理。
    verifyToken: verifyToken.value || '',
  }
  fetch('/api/settings/beta-apply/submit', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
    .then((r) => r.json())
    .then((d) => {
      if (d.success) {
        emailVerifyMessage.value = d.email_verified
          ? t('success_email_synced')
          : d.email_configured === false
            ? t('success_email_skipped')
            : ''
        try {
          sessionStorage.removeItem(_FORM_KEY)
        } catch (e) {
          /* ignore */
        }
        success.value = true
        const timer = setInterval(() => {
          countdown.value--
          if (countdown.value <= 0) {
            clearInterval(timer)
            window.location.href = '/'
          }
        }, 1000)
      } else if (d.error) {
        showToast(d.error)
        submitting.value = false
      } else if (d.detail) {
        // Issue #4961：稳定 error_code 优先映射 i18n key（英文界面不吃后端中文 message）
        const _key = _SUBMIT_ERROR_KEYS[d.detail.error_code]
        showToast((_key && t(_key)) || d.detail.message || t('err_submit'))
        submitting.value = false
      } else {
        showToast(t('err_submit'))
        submitting.value = false
      }
    })
    .catch((e) => {
      showToast(t('err_network', { msg: e }))
      submitting.value = false
    })
}
</script>

<style scoped>
/* Liquid Glass twin of the legacy beta-apply page: same structure, token-driven. */
.beta {
  min-height: 100vh;
  background: var(--c-bg);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--s-5);
  color: var(--c-text);
}
.beta__card {
  width: 480px;
  max-width: 100vw;
  max-height: 95vh;
  overflow-y: auto;
  padding: var(--s-6);
}
.beta__logo {
  text-align: center;
  margin-bottom: var(--s-5);
}
.beta__logo img {
  width: 64px;
  height: 64px;
  border-radius: var(--r-card);
  object-fit: cover;
}
.beta__logo h1 {
  font-size: var(--f-head-2);
  font-weight: 700;
  margin-top: var(--s-2);
}
.beta__logo p {
  color: var(--c-text-2);
  font-size: var(--f-caption);
  margin-top: var(--s-1);
}
.beta__step-title {
  font-size: var(--f-body);
  font-weight: 600;
  color: var(--c-text-2);
  margin: var(--s-4) 0 var(--s-2);
  padding-bottom: var(--s-1);
  border-bottom: 1px solid var(--glass-border);
}
.beta__field {
  margin-bottom: var(--s-3);
}
.beta__field label {
  display: block;
  font-size: var(--f-caption);
  color: var(--c-text-2);
  margin-bottom: var(--s-1);
  font-weight: 500;
}
.beta__req {
  color: var(--c-danger);
}
.beta__field input,
.beta__field select,
.beta__field textarea {
  width: 100%;
  padding: var(--s-2) var(--s-3);
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  font-size: var(--f-body);
  background: var(--glass-bg-strong);
  color: var(--c-text);
  outline: none;
  transition: border-color 0.2s;
  font-family: inherit;
}
.beta__field input:focus,
.beta__field select:focus,
.beta__field textarea:focus {
  border-color: var(--c-accent);
}
.beta__field textarea {
  resize: vertical;
  min-height: 60px;
}
.beta__code-row {
  display: flex;
  gap: var(--s-2);
  align-items: stretch;
}
.beta__code-row input {
  flex: 1;
  min-width: 0;
}
.beta__code-btn {
  flex-shrink: 0;
  white-space: nowrap;
  padding: 0 var(--s-3);
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  background: var(--glass-bg-strong);
  color: var(--c-accent);
  font-size: var(--f-caption);
  font-weight: 600;
  cursor: pointer;
  font-family: inherit;
}
.beta__code-btn:disabled {
  color: var(--c-text-3);
  cursor: not-allowed;
}
.beta__hint {
  margin-top: var(--s-1);
  font-size: var(--f-caption);
  color: var(--c-text-2);
}
.beta__hint--field {
  margin: 0 0 var(--s-3) 0;
}
.beta__hint--ok {
  color: var(--c-success);
}
.beta__hint--error {
  color: var(--c-danger);
}
.beta__success-note {
  margin-top: var(--s-2);
  font-size: var(--f-caption);
  color: var(--c-text-2);
}
.beta__id-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--s-2);
}
.beta__id-card {
  display: flex;
  align-items: center;
  gap: var(--s-2);
  padding: var(--s-3);
  border: 2px solid var(--glass-border);
  border-radius: var(--r-control);
  cursor: pointer;
  transition: all 0.15s;
  background: var(--glass-bg-strong);
}
.beta__id-card:hover {
  border-color: var(--c-accent-soft);
}
.beta__id-card.selected {
  border-color: var(--c-accent);
  background: var(--c-accent-soft);
}
.beta__id-card .icon {
  font-size: 22px;
  flex-shrink: 0;
}
.beta__id-card .title {
  font-size: var(--f-body);
  font-weight: 600;
}
.beta__id-card .desc {
  font-size: var(--f-caption);
  color: var(--c-text-2);
}
.beta__radio-group {
  display: flex;
  flex-direction: column;
  gap: var(--s-2);
}
.beta__radio-item,
.beta__checkbox-item {
  display: inline-flex;
  align-items: center;
  gap: var(--s-2);
  padding: var(--s-2) var(--s-3);
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  cursor: pointer;
  font-size: var(--f-body);
  transition: all 0.15s;
}
.beta__radio-item:hover,
.beta__checkbox-item:hover {
  border-color: var(--c-accent-soft);
}
.beta__radio-item.selected,
.beta__checkbox-item.selected {
  border-color: var(--c-accent);
  background: var(--c-accent-soft);
}
.beta__checkbox-group {
  display: flex;
  flex-wrap: wrap;
  gap: var(--s-2);
}
.beta__other-text {
  width: 180px !important;
  padding: var(--s-1) var(--s-2) !important;
  font-size: var(--f-body);
  margin-left: var(--s-1);
}
.beta__submit {
  margin-top: var(--s-3);
}
.beta__toast {
  position: fixed;
  bottom: var(--s-6);
  left: 50%;
  transform: translateX(-50%);
  background: var(--c-text);
  color: var(--c-bg);
  padding: var(--s-3) var(--s-5);
  border-radius: var(--r-control);
  font-size: var(--f-body);
  z-index: 9999;
  box-shadow: var(--shadow-2);
}
.beta__success-overlay {
  position: fixed;
  inset: 0;
  z-index: 10000;
  background: rgba(0, 0, 0, 0.35);
  backdrop-filter: blur(6px);
  -webkit-backdrop-filter: blur(6px);
  display: flex;
  align-items: center;
  justify-content: center;
}
.beta__success-box {
  background: var(--glass-bg-strong);
  backdrop-filter: blur(var(--glass-blur));
  -webkit-backdrop-filter: blur(var(--glass-blur));
  border-radius: var(--r-card);
  padding: var(--s-6);
  text-align: center;
  width: 360px;
  max-width: 90vw;
  box-shadow: var(--shadow-2);
}
.beta__success-box .check {
  width: 64px;
  height: 64px;
  border-radius: 50%;
  background: var(--c-success);
  margin: 0 auto var(--s-4);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 32px;
  color: #fff;
}
.beta__success-box h2 {
  font-size: var(--f-head-2);
  margin-bottom: var(--s-2);
}
.beta__success-box p {
  font-size: var(--f-body);
  color: var(--c-text-2);
  margin-bottom: var(--s-3);
}
.beta__success-box .countdown {
  font-size: var(--f-caption);
  color: var(--c-text-3);
}
</style>
