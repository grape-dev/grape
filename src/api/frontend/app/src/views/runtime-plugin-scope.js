
export function computeMissing(desired, registryNames, capabilityNames) {
  const registry = new Set(registryNames || [])
  const caps = new Set(capabilityNames || [])
  return (desired || []).filter(function (n) {
    return !registry.has(n) && !caps.has(n)
  })
}

export function computeHealth(desired, registryNames, capabilityNames) {
  const missing = computeMissing(desired, registryNames, capabilityNames)
  return { missing: missing, healthy: missing.length === 0 }
}

export function mergeInstalledRows(capabilities, registry, desired) {
  const relevant = new Set()
  ;(capabilities || []).forEach(function (p) {
    if (p && p.name) relevant.add(p.name)
  })
  ;(desired || []).forEach(function (n) {
    if (n) relevant.add(n)
  })
  const byName = {}
  ;(registry || []).forEach(function (p) {
    if (!p || !p.name || !relevant.has(p.name)) return
    byName[p.name] = {
      name: p.name,
      version: p.version || '',
      status: p.status || 'installed',
      scope: p.scope || 'org',
      owner_id: p.owner_id || '',
      health: '',
      fingerprint: '',
      toggleable: true,
      global: (p.scope || 'org') === 'org',
    }
  })
  ;(capabilities || []).forEach(function (p) {
    if (!p || !p.name) return
    const row = byName[p.name] || (byName[p.name] = {
      name: p.name,
      version: '',
      status: p.status || 'installed',
      scope: '',
      owner_id: '',
      health: '',
      fingerprint: '',
      toggleable: false,
      global: false,
    })
    row.version = p.version || row.version
    row.health = p.health || row.health
    row.fingerprint = p.fingerprint || row.fingerprint
  })
  return Object.keys(byName).map(function (k) { return byName[k] })
}