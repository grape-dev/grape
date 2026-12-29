export const SIGNUP_MODES = Object.freeze(['open', 'whitelist', 'closed', 'unknown'])

export function normalizeSignupMode(value) {
  return SIGNUP_MODES.includes(value) ? value : 'unknown'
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
