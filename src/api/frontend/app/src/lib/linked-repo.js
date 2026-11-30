// 场景「关联仓库」选项/回显的纯函数集（Issue #3943 / #5083）。
//
// 背景：选择面拓展为 /repos/member 全量可操作仓库后，选项值是带平台前缀的
// repo_key，而历史配置可能存的是裸 owner/repo。若直接用字符串相等匹配，
// 历史裸键回显为空、托管标识失效、分支请求也拿不到平台前缀。
// 这里统一做「精确优先 → 裸键唯一匹配 → 默认前缀」的规范化。
// provider 前缀剥离复用 lib/repo-key.js 的唯一实现，避免口径分叉。
import { stripRepoPrefix } from './repo-key.js'

export function repoNameOf(row) {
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

// 历史裸键 → 带平台前缀的规范化键；无法唯一匹配时按默认平台（gitcode）补齐。
export function normalizeLinkedRepoKey(repoKey, options) {
  const raw = String(repoKey || '').trim()
  if (!raw) return ''
  if (raw.indexOf(':') > 0) return raw
  const match = linkedRepoOptionFor(raw, options)
  if (match && match.repo_key) return String(match.repo_key)
  return 'gitcode:' + raw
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