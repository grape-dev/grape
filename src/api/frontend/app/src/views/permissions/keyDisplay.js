import { DAY_MS, API_KEY_EXPIRING_SOON_MS } from './apiKeyPolicy.js'

export function apiKeyStatusCode(key) {
  if (!key || key.permission_status === undefined) return ''
  if (key.status === 'expired') return 'expired'
  if (key.permission_status === 'ungranted') return 'ungranted'
  if (key.status === 'permanent') return 'active'
  const left = new Date(key.valid_until).getTime() - Date.now()
  if (Number.isFinite(left) && left > 0 && left <= API_KEY_EXPIRING_SOON_MS) return 'expiring'
  return 'active'
}

export function apiKeyStatusLabel(code, t) {
  if (code === 'expired') return t('expired')
  return t('ux_key_' + (code || 'active'))
}

export function apiKeySummaryText(keys, t) {
  const counts = { active: 0, expiring: 0, expired: 0, ungranted: 0 }
  ;(keys || []).forEach((key) => {
    const code = apiKeyStatusCode(key)
    if (code && counts[code] !== undefined) counts[code] += 1
  })
  const parts = [t('ux_key_count', { n: (keys || []).length })]
  if (counts.active) parts.push(t('ux_key_active_count', { n: counts.active }))
  if (counts.expiring) parts.push(t('ux_key_expiring_count', { n: counts.expiring }))
  if (counts.expired) parts.push(t('ux_key_expired_count', { n: counts.expired }))
  if (counts.ungranted) parts.push(t('ux_key_ungranted_count', { n: counts.ungranted }))
  return parts.join(' · ')
}

export function dateOnly(v) {
  if (!v) return '—'
  const d = new Date(v)
  if (Number.isNaN(d.getTime())) return String(v)
  return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0')
}

export function fullTime(v, G) {
  if (!v) return '—'
  try { return (G && G.fmtLocalTime && G.fmtLocalTime(v)) || String(v) } catch (e) { return String(v) }
}

export function relativeTime(v, t, G) {
  if (!v) return t('ux_key_never_used')
  const diff = Date.now() - new Date(v).getTime()
  if (!Number.isFinite(diff) || diff <= 0) return t('ux_key_just_now')
  const mins = Math.floor(diff / 60000)
  if (mins < 1) return t('ux_key_just_now')
  if (mins < 60) return t('ux_key_minutes_ago', { n: mins })
  const hours = Math.floor(mins / 60)
  if (hours < 24) return t('ux_key_hours_ago', { n: hours })
  const days = Math.floor(hours / 24)
  if (days < 30) return t('ux_key_days_ago', { n: days })
  return dateOnly(v)
}

export function expiryText(key, t) {
  if (!key || key.status === 'permanent' || !key.valid_until) return t('validity_forever')
  return dateOnly(key.valid_until)
}

export function expiryRelative(key, t) {
  if (!key || !key.valid_until || key.status === 'permanent' || key.status === 'expired' || key.permission_status === 'ungranted') return ''
  const diff = new Date(key.valid_until).getTime() - Date.now()
  if (!Number.isFinite(diff) || diff <= 0) return ''
  const days = Math.floor(diff / DAY_MS)
  if (days >= 1) return t('ux_key_days_left', { n: days })
  return t('ux_key_remaining_hours', { n: Math.max(1, Math.floor(diff / 3600000)) })
}

export function expiryForecast(key) {
  if (!key || !key.valid_until) return ''
  const left = new Date(key.valid_until).getTime() - Date.now()
  if (left <= 0) return 'danger'
  return left <= API_KEY_EXPIRING_SOON_MS ? 'warn' : ''
}