<template>
  <div class="ac">
    <div class="cd">
      <div class="cd-h">
        <h2>权限设置</h2>
        <button class="bt bt-o ac__back" @click="goBack">← 返回工作台</button>
      </div>
      <div class="stabs">
        <a :class="{ ac: tab === 'org' }" @click="setTab('org')">组织</a>
        <a :class="{ ac: tab === 'personal' }" @click="setTab('personal')">个人</a>
      </div>

      <div v-if="error" class="perm-err">{{ error }}</div>

      <template v-if="tab === 'org'">
        <div class="cd" v-if="canRole">
          <div class="cd-h"><h2>角色与权限</h2></div>
          <p class="tx t2">系统角色只读；自定义角色只能从已有权限点中勾选。</p>

          <div class="cd">
            <div class="cd-h"><h2>新建 / 更新自定义角色</h2></div>
            <div class="srow">
              <label>角色编码</label>
              <input v-model.trim="roleCode" class="ipt" placeholder="例如 frontend-reader" />
            </div>
            <div class="srow">
              <label>权限点域</label>
              <select v-model="roleDomain" class="ipt">
                <option value="org">组织</option>
                <option value="repo">仓库</option>
              </select>
            </div>
            <div class="perm-caps">
              <template v-for="g in grouped(roleCaps)" :key="g.name">
                <div class="perm-cat">{{ g.name }}</div>
                <label v-for="c in g.items" :key="c.code" class="perm-cap">
                  <input type="checkbox" :value="c.code" v-model="picked" />
                  <span>{{ c.name_zh || c.code }}<small>{{ c.code }} · {{ c.mutating ? '写' : '读' }}</small></span>
                </label>
              </template>
            </div>
            <div class="perm-actions">
              <button class="bt bt-p" :disabled="!roleCode || !picked.length" @click="saveRole">保存角色</button>
              <button class="bt bt-o" :disabled="!roleCode" @click="previewRole">预览影响</button>
              <button class="bt bt-o" @click="selectAllRoleCaps">全部勾选</button>
              <button class="bt bt-o" @click="picked = []">清空勾选</button>
              <span class="tx t2">已选 {{ picked.length }}</span>
            </div>
            <p v-if="previewRoleResult" class="tx t2">
              受影响主体 {{ previewRoleResult.affected_subjects }} 个；新增 {{ previewRoleResult.added.length }} 项能力，移除 {{ previewRoleResult.removed.length }} 项。
            </p>
          </div>

          <div class="cd">
            <div class="cd-h"><h2>角色列表</h2></div>
            <table class="tbl">
              <thead><tr><th>角色</th><th>类型</th><th>操作</th></tr></thead>
              <tbody>
                <tr v-for="r in roles" :key="r.code">
                  <td>{{ r.name_zh || r.code }} <code>{{ r.code }}</code></td>
                  <td>{{ r.is_system ? '系统' : '自定义' }} · {{ r.role_domain === 'org' ? '组织级' : r.role_domain === 'repo' ? '仓库级' : '混合' }}</td>
                  <td>
                    <button class="bt bt-s bt-o" @click="showRole(r.code)">详情</button>
                    <button v-if="!r.is_system" class="bt bt-s bt-o" @click="editRole(r)">编辑</button>
                    <button class="bt bt-s bt-o" @click="copyRole(r.code)">复制</button>
                    <button v-if="!r.is_system" class="bt bt-s bt-o" @click="removeRole(r.code)">删除</button>
                  </td>
                </tr>
              </tbody>
            </table>
            <div v-if="roleDetail" class="perm-detail">
              <b>{{ roleDetail.name_zh || roleDetail.code }}</b>
              <span v-for="c in roleDetail.items" :key="c.code" class="perm-chip">{{ c.name_zh || c.code }}</span>
            </div>
          </div>
        </div>

        <div class="cd">
          <div class="cd-h"><h2>成员管理</h2></div>
          <p class="tx t2">{{ orgDesc }}</p>
          <div class="cd">
            <div class="cd-h"><h2>成员列表</h2></div>
            <table class="tbl">
              <thead><tr><th>成员</th><th>组织角色</th><th>仓库角色</th><th>操作</th></tr></thead>
              <tbody>
                <tr v-for="m in members" :key="m.user_id">
                  <td>{{ m.username || m.user_id }}</td>
                  <td>
                    <span class="perm-chip">{{ roleName(m.role) }}</span>
                    <span v-if="memberOrgConflicts(m).length" class="perm-chip perm-warn">角色绑定冲突</span>
                    <span v-for="b in memberOrgExtras(m)" :key="b.scope_ref + b.bundle_code" class="perm-chip">
                      {{ b.bundle_code }}
                      <a v-if="canMember" @click="revoke(m.user_id, b.bundle_code, b.scope_ref)">移除</a>
                    </span>
                  </td>
                  <td>
                    <span v-for="b in memberRepoGrants(m)" :key="b.scope_ref + b.bundle_code" class="perm-chip">
                      {{ b.bundle_code }}<small class="perm-scope"> · {{ scopeRepo(b.scope_ref) }}</small>
                      <a v-if="canMember" @click="revoke(m.user_id, b.bundle_code, b.scope_ref)">移除</a>
                    </span>
                    <span v-if="!memberRepoGrants(m).length" class="tx t2">无</span>
                  </td>
                  <td>
                    <button v-if="canMember" class="bt bt-s bt-o" @click="removeMemberGrants(m.user_id)">清空附加角色</button>
                    <button v-if="canChangeRole && m.role !== 'owner'" class="bt bt-s bt-o" @click="changeMemberRole(m)">
                      {{ m.role === 'admin' ? '设为成员' : '设为管理员' }}
                    </button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>

          <div class="cd" v-if="canMember">
            <div class="cd-h"><h2>授权角色</h2></div>
            <div class="srow">
              <label>成员</label>
              <select v-model="grantMember" class="ipt">
                <option value="">选择成员</option>
                <option v-for="m in members" :key="m.user_id" :value="m.user_id">{{ m.username || m.user_id }}</option>
              </select>
            </div>
            <div class="srow">
              <label>作用范围</label>
              <select v-model="grantKind" class="ipt" @change="onGrantKindChange">
                <option value="org">本组织</option>
                <option value="repo">指定仓库</option>
              </select>
              <select v-if="grantKind === 'repo'" v-model="grantRepo" class="ipt">
                <option value="__all__">全部仓库</option>
                <option v-for="repo in repos" :key="repo" :value="repo">{{ repo }}</option>
              </select>
            </div>
            <div class="srow">
              <label>角色</label>
              <select v-model="grantRoleCode" class="ipt">
                <option value="">选择角色</option>
                <option v-for="r in grantRoles" :key="r.code" :value="r.code">{{ r.name_zh || r.code }}</option>
              </select>
            </div>
            <div class="perm-actions">
              <button class="bt bt-o" :disabled="!grantMember || !grantRoleCode || (grantKind === 'repo' && (!grantRepo || grantRepo === '__all__')) || (grantRepo === '__all__' && !repos.length)" @click="previewGrant">预览影响</button>
              <button class="bt bt-p" :disabled="!grantMember || !grantRoleCode || (grantKind === 'repo' && !grantRepo) || (grantRepo === '__all__' && !repos.length)" @click="grantSelected">授权</button>
            </div>
            <p v-if="previewResult" class="tx t2">
              将获得 {{ previewResult.added.length }} 项能力，将失去 {{ previewResult.removed.length }} 项；库中绑定未改变。
            </p>
          </div>

          <div class="cd">
            <div class="cd-h"><h2>生效验证</h2></div>
            <p class="tx t2">只做判定解释，不改变任何权限。</p>
            <div class="srow">
              <label>成员</label>
              <select v-model="orgVerifyMember" class="ipt">
                <option value="">选择成员</option>
                <option v-for="m in members" :key="m.user_id" :value="m.user_id">{{ m.username || m.user_id }}</option>
              </select>
            </div>
            <div class="srow">
              <label>作用范围</label>
              <select v-model="orgVerifyKind" class="ipt" @change="onOrgVerifyKindChange">
                <option value="org">本组织</option>
                <option value="repo">指定仓库</option>
              </select>
              <input v-if="orgVerifyKind === 'repo'" v-model.trim="orgVerifyRepo" class="ipt" list="orgRepoList" placeholder="仓库名" />
            </div>
            <div class="srow">
              <label>权限点</label>
              <select v-model="orgVerifyCap" class="ipt">
                <option v-for="c in orgVerifyCaps" :key="c.code" :value="c.code">{{ c.name_zh || c.code }}（{{ c.code }}）</option>
              </select>
            </div>
            <div class="perm-actions">
              <button class="bt bt-p" :disabled="!orgVerifyMember || !orgVerifyCap" @click="verifyOrg">验证</button>
            </div>
            <div v-if="orgVerifyResult" class="perm-result">{{ orgVerifyResult }}</div>
            <datalist id="orgRepoList"><option v-for="r in repos" :key="r" :value="r" /></datalist>
          </div>
        </div>
      </template>

      <template v-else>
        <div class="cd">
          <div class="cd-h"><h2>API Key</h2></div>
          <p class="tx t2">API Key 在 auth 中是 service 主体（key:&lt;token_id&gt;），必须显式授权。</p>
          <div class="cd">
            <div class="cd-h"><h2>API Key 列表</h2></div>
            <table class="tbl">
              <thead><tr><th>名称</th><th>授权范围</th><th>创建时间</th><th>操作</th></tr></thead>
              <tbody>
                <tr v-for="k in tokens" :key="k.id">
                  <td>{{ k.name || '未命名' }}</td>
                  <td>
                    <span v-for="s in keyScopes[k.id] || []" :key="s" class="perm-chip">{{ scopeLabel(s) }}</span>
                    <span v-if="!(keyScopes[k.id] || []).length" class="tx t2">未授权</span>
                  </td>
                  <td class="tx t2">{{ k.created_at || '—' }}</td>
                  <td>
                    <button class="bt bt-s bt-o" @click="toggleKey(k.id)">查看</button>
                    <button v-if="canMember" class="bt bt-s bt-o" @click="editKey(k.id)">编辑</button>
                  </td>
                </tr>
              </tbody>
            </table>
            <div v-if="keyDetailId" class="perm-detail">
              <div v-for="g in keyDetail" :key="g.scope_ref + g.bundle_code" class="perm-kv">
                <span class="tx t2">{{ scopeLabel(g.scope_ref) }}</span>
                <span v-for="c in g.caps" :key="c.code" class="perm-chip">{{ c.name_zh || c.code }}</span>
              </div>
            </div>
          </div>

          <div class="cd" v-if="keyEditorOpen && canMember">
            <div class="cd-h"><h2>授权 API Key</h2></div>
            <div class="srow">
              <label>API Key</label>
              <select v-model="keyId" class="ipt" @change="loadKeySelection">
                <option v-for="k in tokens" :key="k.id" :value="String(k.id)">{{ k.name || '未命名' }}</option>
              </select>
            </div>

            <div v-for="row in keyRows" :key="row.uid" class="key-scope">
              <div class="srow">
                <label>组织</label>
                <select v-model="row.org_id" class="ipt" @change="loadKeyOrgRepos(row.org_id)">
                  <option v-for="o in orgs" :key="o.id" :value="o.id">{{ o.name || o.slug || o.id }}</option>
                </select>
              </div>
              <div class="srow">
                <label>范围</label>
                <select v-model="row.kind" class="ipt" @change="row.repo = ''">
                  <option value="org">组织级</option>
                  <option value="repo">仓库级</option>
                </select>
                <select v-if="row.kind === 'repo'" v-model="row.repo" class="ipt">
                  <option value="">选择仓库</option>
                  <option value="__all__">全部仓库</option>
                  <option v-for="repo in keyOrgRepos[row.org_id] || []" :key="repo" :value="repo">{{ repo }}</option>
                </select>
              </div>
              <p class="tx t2">{{ keyRowLabel(row) }}</p>
              <div class="perm-caps">
                <template v-for="g in grouped(keyCapsFor(row))" :key="g.name">
                  <div class="perm-cat">{{ g.name }}</div>
                  <label v-for="c in g.items" :key="c.code" class="perm-cap">
                    <input type="checkbox" :value="c.code" v-model="row.capabilities" />
                    <span>{{ c.name_zh || c.code }}<small>{{ c.code }} · {{ c.mutating ? '写' : '读' }}</small></span>
                  </label>
                </template>
              </div>
              <div class="perm-actions">
                <button class="bt bt-p" @click="saveKeyRow(row)">保存该范围</button>
                <button class="bt bt-o" @click="selectAllKeyRow(row)">全部勾选</button>
                <button class="bt bt-o" @click="row.capabilities = []">清空勾选</button>
                <button class="bt bt-o" @click="removeKeyRow(row)">移除该范围</button>
              </div>
            </div>

            <div class="perm-actions">
              <button class="bt bt-o" @click="addKeyRow">+ 添加授权范围</button>
            </div>
          </div>

          <div class="cd">
            <div class="cd-h"><h2>API Key 生效验证</h2></div>
            <div class="srow">
              <label>API Key</label>
              <select v-model="verifyKey" class="ipt"><option v-for="k in tokens" :key="k.id" :value="String(k.id)">{{ k.name || '未命名' }}</option></select>
            </div>
            <div class="srow">
              <label>作用范围</label>
              <select v-model="verifyKind" class="ipt" @change="onVerifyKindChange">
                <option value="org">本组织</option>
                <option value="repo">指定仓库</option>
              </select>
              <input v-if="verifyKind === 'repo'" v-model.trim="verifyRepo" class="ipt" list="keyVerifyRepoList" placeholder="仓库名" />
            </div>
            <div class="srow">
              <label>权限点</label>
              <select v-model="verifyCap" class="ipt">
                <option v-for="c in keyVerifyCaps" :key="c.code" :value="c.code">{{ c.name_zh || c.code }}（{{ c.code }}）</option>
              </select>
            </div>
            <div class="perm-actions">
              <button class="bt bt-p" @click="verify">验证</button>
            </div>
            <div v-if="verifyResult" class="perm-result">{{ verifyResult }}</div>
            <datalist id="keyVerifyRepoList"><option v-for="r in repos" :key="r" :value="r" /></datalist>
          </div>
          <datalist id="permRepoList"><option v-for="r in repos" :key="r" :value="r" /></datalist>
        </div>
      </template>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import {
  VISIBLE,
  projectionKey,
  projectEffective,
  fetchEffective,
  subjectRef,
} from '../lib/authzProjection.js'

const props = defineProps({ initialTab: { type: String, default: 'org' } })
const G = globalThis
const API = G.API

const tab = ref(props.initialTab === 'personal' ? 'personal' : 'org')
const orgs = ref([])
const orgId = ref(localStorage.getItem('current_org_id') || '')
const members = ref([])
const roles = ref([])
const caps = ref([])
const bindings = ref([])
const tokens = ref([])
const repos = ref([])
const error = ref('')
// 首帧一律不可见：effective 返回 allow=true 前，页面不渲染可操作态（fail-closed）。
const ACCESS_CAPABILITIES = ['org.role.grant', 'org.member.grant', 'org.member.read']
const accessStates = ref({})
const canRole = computed(() => accessStates.value['org.role.grant'] === VISIBLE)
const canMember = computed(() => accessStates.value['org.member.grant'] === VISIBLE)
const canRead = computed(() => accessStates.value['org.member.read'] === VISIBLE)
const roleCode = ref('')
const roleDomain = ref('org')
const picked = ref([])
const roleDetail = ref(null)
const grantRoleCode = ref('')
const previewResult = ref(null)
const previewRoleResult = ref(null)
const grantMember = ref('')
const grantKind = ref('org')
const grantRepo = ref('')
const keyEditorOpen = ref(false)
const orgVerifyMember = ref('')
const orgVerifyCap = ref('')
const orgVerifyKind = ref('org')
const orgVerifyRepo = ref('')
const orgVerifyResult = ref('')

const keyId = ref('')
const preselectKey = ref('')
const preselectMember = ref('')
const keyRows = ref([])
const keyOrgRepos = ref({})
let keyRowSeq = 0
const keyDetailId = ref('')
const keyDetail = ref([])
const keyScopes = ref({})
const verifyKey = ref('')
const verifyCap = ref('')
const verifyKind = ref('org')
const verifyRepo = ref('')
const verifyResult = ref('')

const currentOrg = computed(() => orgs.value.find((o) => o.id === orgId.value) || {})
const canChangeRole = computed(() => currentOrg.value.role === 'owner')
const isPersonal = computed(() => !!currentOrg.value.is_personal)
const orgDesc = computed(() => (currentOrg.value.name || currentOrg.value.slug || orgId.value) + (isPersonal.value ? ' · 个人空间' : ''))
function orgNameOf(orgId) {
  const org = orgs.value.find((o) => String(o.id) === String(orgId))
  return (org && (org.name || org.slug)) || String(orgId || '')
}
function scopeLabel(scope) {
  const s = String(scope || '')
  if (s.indexOf('/repo:') >= 0) {
    const left = s.split('/repo:')[0]
    const repo = s.split('/repo:')[1]
    const orgId = left.startsWith('org:') ? left.slice(4) : ''
    return '仓库：' + repo + ' · ' + orgNameOf(orgId)
  }
  if (s.startsWith('org:')) return '组织：' + orgNameOf(s.slice(4))
  if (s === 'platform') return '平台级'
  return s || '未知范围'
}
const roleCaps = computed(() => caps.value.filter((c) => c.domain === roleDomain.value))
const grantRoles = computed(() => roles.value.filter((r) => {
  if (!r.is_system) {
    return grantKind.value === 'org' ? r.role_domain !== 'repo' : r.role_domain !== 'org'
  }
  return grantKind.value === 'repo' && r.code.startsWith('repo-')
}))
function onGrantKindChange() {
  if (grantKind.value !== 'repo') grantRepo.value = ''
  else if (!grantRepo.value) grantRepo.value = '__all__'
  if (!grantRoles.value.some((r) => r.code === grantRoleCode.value)) grantRoleCode.value = ''
}
const orgVerifyCaps = computed(() => caps.value.filter((c) => c.domain === orgVerifyKind.value))
const keyVerifyCaps = computed(() => caps.value.filter((c) => c.domain === verifyKind.value))

function pickCap(list, current) {
  return list.some((c) => c.code === current) ? current : (list[0] ? list[0].code : '')
}
function onOrgVerifyKindChange() { orgVerifyCap.value = pickCap(orgVerifyCaps.value, orgVerifyCap.value) }
function onVerifyKindChange() { verifyCap.value = pickCap(keyVerifyCaps.value, verifyCap.value) }

function grouped(list) {
  const out = []
  const by = new Map()
  for (const c of list) {
    const name = c.category || c.resource || '其他'
    if (!by.has(name)) { by.set(name, []); out.push({ name, items: by.get(name) }) }
    by.get(name).push(c)
  }
  return out
}

function scopeOf(kind, repo) {
  if (kind === 'repo') return repo ? `org:${orgId.value}/repo:${repo}` : ''
  return `org:${orgId.value}`
}
function scopeRepo(scope) {
  const s = String(scope || '')
  return s.indexOf('/repo:') >= 0 ? s.split('/repo:')[1] : ''
}
const ORG_PRIMARY = { owner: 'org-owner', admin: 'org-admin', member: 'org-member' }
function roleName(role) {
  if (role === 'owner') return '组织所有者'
  if (role === 'admin') return '组织管理员'
  if (role === 'member') return '组织成员'
  return role || ''
}
const ORG_SYSTEM_BUNDLES = ['org-owner', 'org-admin', 'org-member']
function memberAdditionalGrants(m) {
  const primary = ORG_PRIMARY[m.role] || ''
  return bindings.value.filter((b) =>
    b.subject_ref === `grape:${m.user_id}` && b.status === 'active' && b.bundle_code !== primary
  )
}
function memberOrgExtras(m) {
  return memberAdditionalGrants(m).filter((b) =>
    !scopeRepo(b.scope_ref) && ORG_SYSTEM_BUNDLES.indexOf(b.bundle_code) < 0
  )
}
function memberOrgConflicts(m) {
  return memberAdditionalGrants(m).filter((b) =>
    !scopeRepo(b.scope_ref) && ORG_SYSTEM_BUNDLES.indexOf(b.bundle_code) >= 0
  )
}
function memberRepoGrants(m) {
  return memberAdditionalGrants(m).filter((b) => !!scopeRepo(b.scope_ref))
}
function setTab(name) {
  tab.value = name
  if (location.pathname.indexOf('/app/permissions/') >= 0) {
    const path = location.pathname.replace(/\/permissions\/(org|personal)$/, '/permissions/' + name)
    history.replaceState(null, '', path + location.search)
  } else {
    history.replaceState(null, '', location.pathname + location.search + '#permissions/' + name)
  }
}
function goBack() {
  // 与账号页同一返回语义：当前仓库 → 仓库首页；没有当前仓库才回大厅。
  if (G.app && typeof G.app._accountGoBack === 'function') {
    G.app._accountGoBack()
    return
  }
  if (G.app && G.app.nav) G.app.nav('repos')
  else location.href = '/'
}
function _apiErrorText(e) {
  const detail = e && e.detail
  if (detail && typeof detail === 'object') {
    return String(detail.message || detail.error_code || '') || '请求失败'
  }
  return String((e && (e.error_code || e.message)) || detail || '请求失败')
}
async function call(method, url, body) {
  try {
    if (method === 'GET') return await API.get(url)
    if (method === 'POST') return await API.post(url, body)
    if (method === 'PUT') return await API.put(url, body)
    if (method === 'PATCH') return await API.patch(url, body)
    if (method === 'DEL') return await API.del(url)
  } catch (e) {
    const msg = _apiErrorText(e)
    error.value = msg
    if (G.app && typeof G.app.showToast === 'function') G.app.showToast(msg)
    throw e
  }
}
function currentUid() {
  try {
    const token = localStorage.getItem('token') || ''
    const part = token.split('.')[1]
    if (!part) return ''
    const b64 = part.replace(/-/g, '+').replace(/_/g, '/')
    return String(JSON.parse(decodeURIComponent(escape(window.atob(b64)))).sub || '')
  } catch (e) { return '' }
}
const accessCache = new Map()
let accessGeneration = 0
async function loadAccess() {
  const uid = currentUid()
  const oid = orgId.value
  const generation = ++accessGeneration
  // 切 scope 先清空：新判定回来前保持隐藏，且上一 scope 的结果不得回填。
  accessStates.value = {}
  if (!uid || !oid) return
  const subject = subjectRef(uid)
  const scope = 'org:' + oid
  const states = {}
  await Promise.all(ACCESS_CAPABILITIES.map(async (capability) => {
    const key = projectionKey(subject, capability, scope)
    if (accessCache.has(key)) { states[capability] = accessCache.get(key); return }
    const decision = await fetchEffective((url) => API.get(url), { subject, capability, scope })
    const state = projectEffective(decision)
    // 失败结果不缓存：下次进入同一 scope 重新判定，避免一次抖动永久隐藏。
    if (!decision.error) accessCache.set(key, state)
    states[capability] = state
  }))
  if (generation !== accessGeneration) return
  accessStates.value = states
}
async function loadOrg() {
  error.value = ''
  if (!orgId.value) return
  const q = '?org_id=' + encodeURIComponent(orgId.value)
  const [m, c, rp, tk] = await Promise.all([
    call('GET', '/authz/members' + q),
    call('GET', '/authz/capabilities'),
    call('GET', '/authz/repos' + q),
    call('GET', '/authz/api-tokens'),
  ])
  members.value = m.items || []
  caps.value = c.items || []
  if (!orgVerifyCaps.value.some((x) => x.code === orgVerifyCap.value)) orgVerifyCap.value = orgVerifyCaps.value[0]?.code || ''
  repos.value = (rp.items || []).map((x) => x.repo_name || x.name || x.full_name || '').filter(Boolean)
  tokens.value = tk.items || []
  await loadKeyScopes(tokens.value)
  if (preselectKey.value && tokens.value.some((k) => String(k.id) === String(preselectKey.value))) {
    keyId.value = String(preselectKey.value)
    setTab('personal')
  }
  if (preselectMember.value && members.value.some((m) => String(m.user_id) === String(preselectMember.value))) {
    grantMember.value = String(preselectMember.value)
    setTab('org')
  }
  if (!keyId.value && tokens.value.length) keyId.value = String(tokens.value[0].id)
  if (keyId.value && preselectKey.value) await loadKeySelection()
  preselectKey.value = ''
  preselectMember.value = ''
  try {
    localStorage.removeItem('permission_preselect_key')
    localStorage.removeItem('permission_preselect_member')
  } catch (e) { /* ignore */ }
  if (!verifyKey.value && tokens.value.length) verifyKey.value = String(tokens.value[0].id)
  if (!keyVerifyCaps.value.some((x) => x.code === verifyCap.value)) verifyCap.value = keyVerifyCaps.value[0]?.code || ''
  if (canRole.value) roles.value = (await call('GET', '/authz/roles' + q)).items || []
  if (canRole.value || canMember.value) {
    bindings.value = (await call('GET', '/authz/bindings?scope_prefix=' + encodeURIComponent('org:' + orgId.value))).items || []
  }
}
function selectAllRoleCaps() {
  picked.value = roleCaps.value.map((c) => c.code)
}
async function previewRole() {
  if (!roleCode.value) return
  previewRoleResult.value = await call('POST', '/authz/simulate-role', {
    role_code: roleCode.value, org_id: orgId.value, capabilities: picked.value,
  })
}
async function saveRole() {
  const url = '/authz/roles/' + encodeURIComponent(roleCode.value)
  await call('PUT', url, { code: roleCode.value, org_id: orgId.value, selector: null, capabilities: picked.value })
  G.app.showToast('角色已保存：' + roleCode.value)
  picked.value = []
  previewRoleResult.value = null
  await loadOrg()
}
async function removeRole(code) {
  if (!window.confirm('删除角色 ' + code + '？')) return
  let failed = ''
  try {
    await call('DEL', '/authz/roles/' + encodeURIComponent(code) + '?org_id=' + encodeURIComponent(orgId.value))
  } catch (e) {
    failed = e && (e.error_code || e.message) || '删除失败'
  }
  await loadOrg()
  if (failed) error.value = failed
}
async function showRole(code) {
  roleDetail.value = await call('GET', '/authz/roles/' + encodeURIComponent(code) + '/capabilities?org_id=' + encodeURIComponent(orgId.value))
}
function editRole(r) {
  roleCode.value = r.code
  roleDomain.value = r.role_domain === 'repo' ? 'repo' : 'org'
  previewRoleResult.value = null
  call('GET', '/authz/roles/' + encodeURIComponent(r.code) + '/capabilities?org_id=' + encodeURIComponent(orgId.value))
    .then((d) => { picked.value = (d.items || []).map((x) => x.code) })
}
function copyRole(code) {
  roleCode.value = code + '-copy'
  roleDomain.value = 'org'
  call('GET', '/authz/roles/' + encodeURIComponent(code) + '/capabilities?org_id=' + encodeURIComponent(orgId.value))
    .then((d) => { picked.value = (d.items || []).map((x) => x.code) })
}
async function previewGrant() {
  if (!grantMember.value || !grantRoleCode.value) return
  const scope = scopeOf(grantKind.value, grantRepo.value)
  if (!scope) return
  previewResult.value = await call('POST', '/authz/simulate', {
    subject: `grape:${grantMember.value}`,
    scope,
    add_bundles: [grantRoleCode.value],
  })
}
async function grantSelected() {
  if (!grantMember.value || !grantRoleCode.value) return
  const allRepos = grantKind.value === 'repo' && grantRepo.value === '__all__'
  let scopes = []
  if (allRepos) {
    scopes = [...new Set(repos.value.map((r) => String(r || '').trim()).filter(Boolean))]
      .map((repo) => scopeOf('repo', repo)).filter(Boolean)
  } else {
    const scope = scopeOf(grantKind.value, grantRepo.value)
    if (scope) scopes = [scope]
  }
  if (!scopes.length) return
  let ok = 0
  const failed = []
  for (const scope of scopes) {
    try {
      await call('POST', '/authz/bindings', {
        op: 'grant', subject: `grape:${grantMember.value}`, bundle: grantRoleCode.value,
        scope, org_id: orgId.value,
      })
      ok += 1
    } catch (e) {
      failed.push((e && (e.error_code || e.message)) || scope)
    }
  }
  if (ok) {
    G.app.showToast(allRepos
      ? `授权成功：${grantRoleCode.value} → ${ok} 个仓库`
      : `授权成功：${grantRoleCode.value} → ${scopes[0]}`)
  }
  if (failed.length) G.app.showToast('部分仓库授权失败：' + failed.join(', '))
  previewResult.value = null
  await loadOrg()
}
async function changeMemberRole(m) {
  const next = m.role === 'admin' ? 'member' : 'admin'
  const label = next === 'admin' ? '管理员' : '成员'
  if (!window.confirm(`把 ${m.username || m.user_id} 设为组织${label}？`)) return
  await call('PATCH', '/orgs/' + encodeURIComponent(orgId.value) + '/members/' + encodeURIComponent(m.user_id), { role: next })
  G.app.showToast('成员角色已更新为' + label)
  await loadOrg()
}
async function removeMemberGrants(uid) {
  const member = members.value.find((x) => String(x.user_id) === String(uid))
  if (!member) return
  const rows = memberAdditionalGrants(member)
  for (const b of rows) {
    await call('POST', '/authz/bindings', {
      op: 'revoke', subject: `grape:${uid}`, bundle: b.bundle_code,
      scope: b.scope_ref || `org:${orgId.value}`, org_id: orgId.value,
    })
  }
  await loadOrg()
}
async function effectiveCall(url) {
  let last = null
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      return await API.get(url)
    } catch (e) {
      last = e
      const status = Number((e && (e.status || e.code)) || 0)
      const text = String((e && e.message) || '')
      const retryable = status === 502 || status === 503 || /\(502\)|\(503\)/.test(text)
      if (!retryable || attempt === 1) break
      await new Promise((resolve) => setTimeout(resolve, 300))
    }
  }
  const msg = _apiErrorText(last)
  error.value = msg
  if (G.app && typeof G.app.showToast === 'function') G.app.showToast(msg)
  throw last
}
async function verifyOrg() {
  if (!orgVerifyMember.value || !orgVerifyCap.value) return
  const member = orgVerifyMember.value
  const cap = orgVerifyCap.value
  const scope = scopeOf(orgVerifyKind.value, orgVerifyRepo.value)
  if (!scope) return
  const r = await effectiveCall('/authz/effective?subject=' + encodeURIComponent('grape:' + member)
    + '&capability=' + encodeURIComponent(cap) + '&scope=' + encodeURIComponent(scope))
  if (member !== orgVerifyMember.value || cap !== orgVerifyCap.value) return
  orgVerifyResult.value = cap + ': ' + (r.allow ? '允许' : '拒绝') + ' · ' + (r.reason_zh || r.reason || '')
    + (r.matched ? ' · 命中：' + r.matched : '')
}
async function revoke(uid, code, scope) {
  await call('POST', '/authz/bindings', {
    op: 'revoke', subject: `grape:${uid}`, bundle: code,
    scope: scope || `org:${orgId.value}`, org_id: orgId.value,
  })
  await loadOrg()
}
async function toggleKey(id) {
  keyEditorOpen.value = false
  if (keyDetailId.value === id) { keyDetailId.value = ''; return }
  keyDetailId.value = id
  const r = await call('GET', '/authz/bindings?subject_ref=' + encodeURIComponent('key:' + id))
  const active = (r.items || []).filter((b) => b.status === 'active')
  const uniq = [...new Set(active.map((b) => b.bundle_code))]
  const capMap = {}
  await Promise.all(uniq.map(async (item) => {
    const b = active.find((x) => x.bundle_code === item)
    const scope = String((b && b.scope_ref) || '')
    const left = scope.indexOf('/repo:') >= 0 ? scope.split('/repo:')[0] : scope
    const org = left.startsWith('org:') ? left.slice(4) : orgId.value
    try {
      const d = await call('GET', '/authz/roles/' + encodeURIComponent(item) + '/capabilities?org_id=' + encodeURIComponent(org))
      capMap[item] = d.items || []
    } catch (e) { capMap[item] = [] }
  }))
  keyDetail.value = active.map((b) => ({ ...b, caps: capMap[b.bundle_code] || [] }))
}
async function loadKeyScopes(list) {
  const out = {}
  await Promise.all((list || []).map(async (k) => {
    try {
      const r = await API.get('/authz/bindings?subject_ref=' + encodeURIComponent('key:' + k.id))
      const scopes = [...new Set((r.items || [])
        .filter((b) => b.status === 'active')
        .map((b) => String(b.scope_ref || '')))]
      out[k.id] = scopes.filter(Boolean)
    } catch (e) {
      out[k.id] = []
    }
  }))
  keyScopes.value = out
}
function keyNewRow(org, kind) {
  keyRowSeq += 1
  return { uid: 'kr' + keyRowSeq, org_id: org || orgId.value, kind: kind || 'org', repo: '', capabilities: [], bundle_code: '' }
}
function keyRowScope(row) {
  return row.kind === 'repo'
    ? `org:${row.org_id}/repo:${row.repo || ''}`
    : `org:${row.org_id}`
}
function keyRowLabel(row) {
  if (row.kind === 'repo' && row.repo === '__all__') {
    return '仓库级 · 全部仓库 · ' + orgNameOf(row.org_id)
  }
  return scopeLabel(keyRowScope(row))
}
function keyCapsFor(row) {
  return caps.value.filter((c) => c.domain === row.kind)
}
async function loadKeyOrgRepos(org) {
  if (!org || keyOrgRepos.value[org]) return
  try {
    const d = await API.get('/authz/repos?org_id=' + encodeURIComponent(org))
    keyOrgRepos.value = { ...keyOrgRepos.value, [org]: (d.items || []).map((x) => x.repo_name || x.name || x.full_name || '').filter(Boolean) }
  } catch (e) {
    keyOrgRepos.value = { ...keyOrgRepos.value, [org]: [] }
  }
}
function addKeyRow() {
  const row = keyNewRow(orgId.value, 'org')
  keyRows.value = [...keyRows.value, row]
  loadKeyOrgRepos(row.org_id)
}
function selectAllKeyRow(row) {
  row.capabilities = keyCapsFor(row).map((c) => c.code)
}
async function saveKeyRow(row) {
  if (!keyId.value || !row.org_id) return
  if (row.kind === 'repo' && !row.repo) return G.app.showToast('请选择仓库')
  let repos = [row.repo]
  if (row.kind === 'repo' && row.repo === '__all__') {
    repos = keyOrgRepos.value[row.org_id] || []
    if (!repos.length) return G.app.showToast('该空间没有可授权的仓库')
  }
  const scopes = row.kind === 'repo'
    ? repos.map((repo) => `org:${row.org_id}/repo:${repo}`)
    : [`org:${row.org_id}`]
  for (const scope of scopes) {
    await call('PUT', '/authz/api-keys/' + encodeURIComponent(keyId.value) + '/grants', {
      org_id: row.org_id, scope, capabilities: row.capabilities || [],
    })
  }
  G.app.showToast('授权已保存：' + keyRowLabel(row))
  await loadKeySelection()
  await loadKeyScopes(tokens.value)
}
async function removeKeyRow(row) {
  if (row.bundle_code) {
    await call('PUT', '/authz/api-keys/' + encodeURIComponent(keyId.value) + '/grants', {
      org_id: row.org_id, scope: keyRowScope(row), capabilities: [],
    })
  }
  keyRows.value = keyRows.value.filter((x) => x.uid !== row.uid)
  await loadKeyScopes(tokens.value)
}
async function loadKeySelection() {
  if (!keyId.value) return
  const r = await call('GET', '/authz/bindings?subject_ref=' + encodeURIComponent('key:' + keyId.value))
  const active = (r.items || []).filter((b) => b.status === 'active')
  const rows = []
  for (const b of active) {
    const scope = String(b.scope_ref || '')
    const repo = scope.indexOf('/repo:') >= 0 ? scope.split('/repo:')[1] : ''
    const left = scope.indexOf('/repo:') >= 0 ? scope.split('/repo:')[0] : scope
    const org = left.startsWith('org:') ? left.slice(4) : orgId.value
    let capabilities = []
    try {
      const d = await call('GET', '/authz/roles/' + encodeURIComponent(b.bundle_code) + '/capabilities?org_id=' + encodeURIComponent(org))
      capabilities = (d.items || []).map((x) => x.code)
    } catch (e) { capabilities = [] }
    rows.push({ ...keyNewRow(org, repo ? 'repo' : 'org'), repo, capabilities, bundle_code: b.bundle_code })
  }
  keyRows.value = rows.length ? rows : [keyNewRow(orgId.value, 'org')]
  for (const row of keyRows.value) loadKeyOrgRepos(row.org_id)
}
function editKey(id) {
  keyEditorOpen.value = true
  keyId.value = String(id)
  setTab('personal')
  loadKeySelection()
}
async function verify() {
  const scope = scopeOf(verifyKind.value, verifyRepo.value)
  const key = verifyKey.value
  const cap = verifyCap.value
  const r = await effectiveCall('/authz/effective?subject=' + encodeURIComponent('key:' + key)
    + '&capability=' + encodeURIComponent(cap) + '&scope=' + encodeURIComponent(scope)
    + '&credential_kind=key')
  if (key !== verifyKey.value || cap !== verifyCap.value) return
  verifyResult.value = cap + ': ' + (r.allow ? '允许' : '拒绝') + ' · ' + (r.reason_zh || r.reason || '')
}
watch([orgVerifyMember, orgVerifyCap, orgVerifyKind, orgVerifyRepo], () => {
  orgVerifyResult.value = ''
})
watch([verifyKey, verifyCap, verifyKind, verifyRepo], () => {
  verifyResult.value = ''
})
async function refreshAccess() {
  error.value = ''
  await loadAccess()
  if (!canRead.value) { error.value = '你没有访问该组织权限的权限'; return }
  await loadOrg()
}
onMounted(async () => {
  try {
    preselectKey.value = localStorage.getItem('permission_preselect_key') || ''
    preselectMember.value = localStorage.getItem('permission_preselect_member') || ''
    const el = document.getElementById('pageTitle')
    if (el) el.textContent = '权限设置'
    const r = await call('GET', '/orgs')
    orgs.value = r.orgs || r.items || (Array.isArray(r) ? r : [])
    const next = orgs.value.some((o) => o.id === orgId.value)
      ? orgId.value
      : ((orgs.value[0] || {}).id || '')
    if (next !== orgId.value) orgId.value = next
    else await refreshAccess()
  } catch (e) { /* error already set */ }
})
// 组织切换 = scope 改变：必须重取 effective，不能沿用上一组织的结果。
watch(orgId, () => { refreshAccess().catch(() => {}) })
</script>

<style scoped>
.ac { min-height: 100%; }
.stabs a.ac { flex: 0 0 auto; }
.ac__back { margin-left: auto; font-size: 12px; padding: 4px 12px; }
.perm-err { margin: 0 0 12px; padding: 10px 14px; border-radius: 10px; background: rgba(220,40,40,.08); color: var(--r); font-size: 12px; }
.perm-caps { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 2px 16px; max-height: 320px; overflow: auto; padding: 10px 12px; border: 1px solid var(--b); border-radius: 10px; background: var(--bg); }
.perm-cap { display: flex; gap: 8px; align-items: flex-start; font-size: 13px; padding: 5px 2px; color: var(--t); }
.perm-cap small { display: block; color: var(--t2); font-size: 11px; }
.perm-cat { grid-column: 1 / -1; padding: 8px 0 2px; border-bottom: 1px solid var(--b); color: var(--t2); font-size: 12px; font-weight: 600; }
.perm-actions { display: flex; gap: 10px; align-items: center; margin-top: 12px; }
.perm-detail { margin-top: 12px; padding: 10px 12px; border-radius: 10px; background: var(--bg); display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.perm-chip { display: inline-flex; align-items: center; gap: 6px; padding: 2px 9px; border-radius: 999px; background: rgba(0,113,227,.08); color: var(--a); font-size: 12px; }
.perm-chip a { cursor: pointer; color: var(--r); }
.perm-scope { color: var(--t2); font-weight: 400; }
.perm-warn { background: rgba(220, 40, 40, .1); color: var(--r); }
.perm-inline { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.perm-inline input { width: 14px; height: 14px; margin: 0; }
.key-scope { margin: 10px 0; padding: 10px 12px; border: 1px solid var(--b); border-radius: 10px; background: var(--bg); }
.perm-kv { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; width: 100%; padding: 4px 0; }
.perm-result { margin-top: 10px; padding: 10px 12px; border: 1px solid var(--b); border-radius: 10px; background: var(--bg); font-size: 13px; }
.ipt { min-height: 32px; padding: 6px 10px; border: 1px solid var(--b); border-radius: 8px; background: var(--c); color: var(--t); font-size: 13px; }
.tbl { width: 100%; border-collapse: collapse; font-size: 13px; }
.tbl th, .tbl td { text-align: left; padding: 9px 10px; border-bottom: 1px solid var(--b); }
.tbl th { color: var(--t2); font-weight: 500; }
</style>