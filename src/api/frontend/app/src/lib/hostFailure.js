export const HOST_FAILURE_REASONS = Object.freeze([
  'invite_permission_denied',
  'invite_not_found',
  'invite_invalid',
  'invite_member_conflict',
  'invite_rate_limited',
  'invite_upstream_error',
  'invite_failed',
  'accept_failed',
  'insufficient_permission',
  'missing_credentials',
  'credentials_unavailable',
  'owner_token',
  'host_token_missing',
  'owner_type_unavailable',
])

export function hostFailureReasonKey(det) {
  const reason = String((det && det.reason) || '')
  if (!reason) return ''
  if (reason.indexOf('permission_probe_failed') === 0) {
    return 'repos.host.reason.permission_probe_failed'
  }
  if (HOST_FAILURE_REASONS.indexOf(reason) >= 0) {
    return 'repos.host.reason.' + reason
  }
  return 'repos.host.reason.default'
}

export function hostFailureToast(det, reasonKey, options = {}) {
  const _det = det || {}
  const { t, platformLabel } = options || {}
  const prov = String(_det.provider || '')
  const provider = prov && typeof platformLabel === 'function' ? platformLabel(prov) : prov
  if (typeof t !== 'function') return reasonKey || ''
  const bot = _det.bot_username || t('repos.host.reason.bot_default')
  const action = String(_det.suggested_action || '').trim()
  let msg = ''
  if (reasonKey === 'repos.host.reason.default' && _det.retryable) {
    msg = t('repos.host.reason.default_retryable', { provider, bot })
  } else {
    msg = t(reasonKey, { provider, bot })
  }
  if (action && msg && msg.indexOf(action) < 0) {
    msg = msg + ' ' + action
  }
  return msg || action
}