export function featureFlags() {
  const raw = typeof globalThis !== 'undefined' ? globalThis.__FEATURES__ : null
  return raw && typeof raw === 'object' ? raw : {}
}

export function isFeatureEnabled(name, fallback = true) {
  const value = featureFlags()[name]
  return typeof value === 'boolean' ? value : fallback
}

export function pluginsEnabled() {
  return isFeatureEnabled('plugins', true)
}