// 场景「关联仓库」选项/回显的纯函数集（Issue #3943 / #5083）。
//
// 背景：选择面拓展为 /repos/member 全量可操作仓库后，选项值是带平台前缀的
// repo_key，而历史配置可能存的是裸 owner/repo。若直接用字符串相等匹配，
// 历史裸键回显为空、托管标识失效、分支请求也拿不到平台前缀。
// 这里统一做「精确优先 → 裸键唯一匹配 → 保留裸键」的规范化。
// provider 前缀剥离复用 lib/repo-key.js 的唯一实现，避免口径分叉。
import { stripRepoPrefix } from './repo-key.js'

function repoNameOf(row) {
  if (!row) return ''
  return String(row.full_name || '') || stripRepoPrefix(row.repo_key)
}

function repoKeyOf(row) {
  return String((row && (row.repo_key || row.full_name)) || '').trim()
}

// 从选项集合中找匹配项：
// - 带平台前缀的键只做精确匹配，避免 ``github:org/x`` 命中 ``gitcode:org/x``；
// - 历史裸键优先精确，其次唯一 owner/repo 匹配。
export function linkedRepoOptionFor(repoKey, options) {
  const key = String(repoKey || '').trim()
  if (!key) return null
  const opts = options || []
  const exact = opts.find(function (r) {
    return repoKeyOf(r) === key
  })
  if (exact) return exact
  if (key.indexOf(':') > 0) return null
  const target = stripRepoPrefix(key)
  const matches = opts.filter(function (r) {
    const v = repoKeyOf(r)
    return v && stripRepoPrefix(v) === target
  })
  return matches.length === 1 ? matches[0] : null
}

// 历史裸键 → 带平台前缀的规范化键；无法唯一匹配时原样返回裸键，不猜平台前缀。
// 前缀来源只允许来自 /repos/member 选项（repo-key.js / repo-provider.js 约定），
// 业务代码禁止自拼平台前缀——否则 /repos/member 未就绪时 gitee/gitlab 历史裸键
// 会被误标成 gitcode:，保存走精确前缀匹配时反被判 403。后端 repo_key_candidates
// 已支持裸键候选集，故此处保留裸键即可。
export function normalizeLinkedRepoKey(repoKey, options) {
  const raw = String(repoKey || '').trim()
  if (!raw) return ''
  if (raw.indexOf(':') > 0) return raw
  const match = linkedRepoOptionFor(raw, options)
  if (match && match.repo_key) return String(match.repo_key)
  return raw
}

// 分支接口失败时的降级决策（Issue #5083 Acceptance 6）。
// 仅「选项已就绪且确认未托管」才降级 main 并提示；否则清空分支列表，
// 避免 /repos/member 未就绪时把已托管仓库误降级为未托管。返回结构供视图直接落地，
// 调用方不抛错，故降级不会阻断保存主流程。
export function linkedRepoBranchFallback(optionsReady, option) {
  const confirmedUnmanaged = !!option && !linkedRepoIsHosted(option)
  if (confirmedUnmanaged && optionsReady) {
    return {
      branches: [{ name: 'main' }],
      fallbackBranch: 'main',
      toastKey: 'linked_repo_branch_fallback',
    }
  }
  return { branches: [], fallbackBranch: '', toastKey: '' }
}

// 新建场景提交体（Issue #5083 P2）：linked_repos 随 create 一次提交，create 路径
// 已做权限/上限校验；后续高级选项保存失败也不会出现「场景已建但关联仓库丢失」。
export function sceneCreatePayload(fields) {
  const f = fields || {}
  return {
    name: f.name || '',
    description: f.description || '',
    scope: 'repo',
    nodes: f.nodes || [],
    icon: f.icon || '',
    pr_subscription_enabled: !!f.prSubscriptionEnabled,
    linked_repos: f.linkedRepos || [],
  }
}

// 新建场景收尾导航（Issue #5083 P2）：高级选项保存成功才回列表；失败跳转已创建
// 场景详情，禁止停留在新建页重试再次 POST 生成重复/孤儿场景。
export function sceneCreateDoneTarget(sceneId, advancedSaved) {
  if (advancedSaved) return { view: 'dash', sceneId: '' }
  return { view: 'scene-detail-local', sceneId: String(sceneId || '') }
}

// 托管标识以是否已纳入托管表（in_managed）为准；is_hosted 仅表示 webhook 就绪。
// 已托管但 webhook 未就绪不应显示「未托管」，也不会走未托管的分支降级。
export function linkedRepoIsHosted(row) {
  return !!(row && (row.in_managed || row.is_hosted))
}

export function linkedRepoDisplayName(row, t) {
  const name = repoNameOf(row)
  const suffix = typeof t === 'function'
    ? t(linkedRepoIsHosted(row) ? 'linked_repo_hosted' : 'linked_repo_unmanaged')
    : ''
  return suffix ? name + ' (' + suffix + ')' : name
}
