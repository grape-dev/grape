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
  const actionKey = String(_det.suggested_action || '').trim()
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
  // suggested_action 是语言无关的 i18n key；只翻译 key，绝不拼接服务端文案。
  // 旧载荷里的中文句子（非 repos.* key）直接忽略，避免英文界面混排中文。
  if (!known && actionKey.indexOf('repos.host.reason.') === 0) {
    const localized = t(actionKey, { provider, bot })
    if (localized && localized !== actionKey) msg = localized
  }
  return msg || actionKey
}