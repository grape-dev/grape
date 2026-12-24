
export const VISIBLE = 'visible'
export const DISABLED = 'disabled'
export const HIDDEN = 'hidden'

export function projectionKey(subject, capability, scope) {
  return [subject || '', capability || '', scope || ''].join('\u0000')
}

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
