// 页面权限投影：把 /authz/effective 的判定收敛成三态呈现。
// 服务端 PEP 才是授权点；这里只决定显隐，allow 之外的任何状态都 fail-closed。
// 缓存键带 subject+capability+scope——切换组织/仓库必须换键重取，不能复用上一 scope 的结果。

export const VISIBLE = 'visible'
export const DISABLED = 'disabled'
export const HIDDEN = 'hidden'

/** 投影结果的身份：同一 subject+capability+scope 才可复用上一次判定。 */
export function projectionKey(subject, capability, scope) {
  return [subject || '', capability || '', scope || ''].join('\u0000')
}

/**
 * 判定结果 → 页面状态。
 * 只有服务端明确返回 allow=true 才可见；加载中、缺结果、超时/5xx 一律隐藏。
 * 显式 deny 可按调用点选择 hidden（不占位）或 disabled（占位但不可点）。
 */
export function projectEffective(result, options = {}) {
  if (result && result.allow === true && !result.error) return VISIBLE
  if (!result || result.loading || result.error) return HIDDEN
  return options.denied === DISABLED ? DISABLED : HIDDEN
}

export function isOperable(state) {
  return state === VISIBLE
}

export function isHidden(state) {
  return state === HIDDEN
}

export function subjectRef(uid) {
  return 'grape:' + String(uid || '')
}

/** /authz/effective 查询串；credential_kind/tier 只在调用方显式给出时携带。 */
export function effectiveQuery({ subject, capability, scope, credentialKind, tier, actor } = {}) {
  const parts = [
    'subject=' + encodeURIComponent(subject || ''),
    'capability=' + encodeURIComponent(capability || ''),
    'scope=' + encodeURIComponent(scope || ''),
  ]
  if (credentialKind) parts.push('credential_kind=' + encodeURIComponent(credentialKind))
  if (tier) parts.push('tier=' + encodeURIComponent(tier))
  if (actor) parts.push('actor=' + encodeURIComponent(actor))
  return parts.join('&')
}

/**
 * 取一次判定并归一化；任何请求失败都折成 allow=false + error，绝不抛出，
 * 让调用方统一走 projectEffective 的 fail-closed 分支。
 */
export async function fetchEffective(apiGet, params) {
  try {
    const data = await apiGet('/authz/effective?' + effectiveQuery(params))
    const d = data || {}
    return {
      allow: d.allow === true,
      reason: d.reason || '',
      reasonZh: d.reason_zh || '',
      matched: d.matched || '',
      contractVersion: d.contract_version || '',
      error: null,
    }
  } catch (error) {
    return { allow: false, reason: '', reasonZh: '', matched: '', contractVersion: '', error }
  }
}
