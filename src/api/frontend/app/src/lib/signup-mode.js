export const SIGNUP_MODES = Object.freeze(['open', 'whitelist', 'closed', 'unknown'])

export function normalizeSignupMode(value) {
  return SIGNUP_MODES.includes(value) ? value : 'unknown'
}

export function applySignupModeAttribute(mode, root) {
  const normalized = normalizeSignupMode(mode)
  const target = root || (typeof document !== 'undefined' ? document.documentElement : null)
  if (!target || typeof target.setAttribute !== 'function') return normalized
  target.setAttribute('data-signup-mode', normalized)
  return normalized
}

export function reconcileSignupMode(api, applySignupMode, onProviders) {
  if (!api || typeof api.get !== 'function') return
  api.get('/auth/providers')
    .then((d) => {
      if (typeof onProviders === 'function') onProviders(d && d.providers)
      applySignupMode(d && d.signup_mode)
    })
    .catch(() => {})
}

export function signupNoticeKeys(mode, enabled = true) {
  if (!enabled) return { titleKey: '', key: '' }
  const normalized = normalizeSignupMode(mode)
  if (normalized === 'closed' || normalized === 'unknown') {
    return { titleKey: 'app.login.signup_closed_title', key: 'app.login.signup_closed_hint' }
  }
  if (normalized === 'whitelist') {
    return { titleKey: 'app.login.signup_whitelist_title', key: 'app.login.signup_whitelist_hint' }
  }
  return { titleKey: '', key: '' }
}
