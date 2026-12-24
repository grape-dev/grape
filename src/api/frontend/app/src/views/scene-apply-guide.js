
function asArray(value) {
  return Array.isArray(value) ? value : []
}

function pluginName(item) {
  if (!item || typeof item !== 'object') return ''
  const raw = item.name || item.plugin || ''
  return String(raw).trim()
}

function displayName(item, fallback) {
  if (item && typeof item === 'object') {
    const v = item.display_name || item.displayName
    if (v) return String(v)
  }
  return fallback
}

function normalizeMissing(item) {
  const name = pluginName(item)
  return {
    name: name,
    display_name: displayName(item, name),
    scope: item.scope || '',
    market_id: item.market_id === undefined ? null : item.market_id,
    market_status: item.market_status === 'listed' ? 'listed' : 'unknown',
  }
}

function normalizeCredential(item) {
  const name = pluginName(item)
  return {
    plugin: name,
    display_name: displayName(item, name),
    missing_fields: asArray(item && item.missing_fields),
    required_fields: asArray(item && item.required_fields),
  }
}

export function buildGuide(payload) {
  const src = payload && typeof payload === 'object' ? payload : {}
  const credential = []
  const missing = []
  const missingByName = {}
  const credentialByName = {}

  asArray(src.missing_plugins).forEach(function (item) {
    const name = pluginName(item)
    if (!name || missingByName[name]) return
    const entry = normalizeMissing(item)
    missingByName[name] = entry
    missing.push(entry)
  })

  asArray(src.credential_required).forEach(function (item) {
    const name = pluginName(item)
    if (!name || credentialByName[name]) return
    const entry = normalizeCredential(item)
    credentialByName[name] = entry
    if (missingByName[name]) {
      missingByName[name].credential = entry
      return
    }
    credential.push(entry)
  })

  return {
    credential: credential,
    missing: missing,
    empty: credential.length === 0 && missing.length === 0,
  }
}

export default buildGuide
