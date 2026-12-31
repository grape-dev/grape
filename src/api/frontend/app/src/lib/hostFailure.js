export function hostFailureReasonKey(det) {
  const reason = String((det && det.reason) || '')
  if (!reason) return ''
  if (reason.indexOf('permission_probe_failed') === 0) {
    return 'repos.host.reason.permission_probe_failed'
  }
  return 'repos.host.reason.' + reason
}

export function hostFailureToast(det, reasonKey, options = {}) {
  const _det = det || {}
  const { t, platformLabel } = options || {}
  const prov = String(_det.provider || '')
  const provider = prov && typeof platformLabel === 'function' ? platformLabel(prov) : prov
  if (typeof t !== 'function') return reasonKey || ''
  const bot = _det.bot_username || t('repos.host.reason.bot_default')
  const action = String(_det.suggested_action || '').trim()
  const translated = reasonKey ? t(reasonKey, { provider, bot }) : ''
  const known = translated && translated !== reasonKey
  let msg = ''
  if (!known) {
    msg = _det.retryable
      ? t('repos.host.reason.default_retryable', { provider, bot })
      : t('repos.host.reason.default')
  } else {
    msg = translated
  }
  if (action && msg && msg.indexOf(action) < 0) {
    msg = msg + ' ' + action
  }
  return msg || action
}