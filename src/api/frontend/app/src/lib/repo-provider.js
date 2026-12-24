export function providerFromRepoKey(repoKey) {
  const rk = String(repoKey || '')
  const i = rk.indexOf(':')
  if (i <= 0) return ''
  const p = rk.slice(0, i)
  const rest = rk.slice(i + 1)
  if (!/^[a-z][a-z0-9_-]*$/.test(p)) return ''
  if (!rest || rest.indexOf('/') <= 0 || rest.indexOf('//') >= 0) return ''
  return p
}

export function repoKeyOf(row) {
  const r = row || {}
  const rawKey = r.repo_key || r.repoKey || ''
  if (rawKey) return rawKey
  const legacyCamel = r.fullName !== undefined && r.full_name === undefined
  const provider = providerFromRepoKey(rawKey) || String(r.provider || '')
    || (legacyCamel ? 'gitcode' : '')
  const full = String(r.full_name || r.fullName || '')
  if (!provider || !full) return ''
  return provider + ':' + full
}

export function platformChoices(providers, repos, labelOf, order) {
  const seen = []
  const push = (k) => {
    const p = String(k || '')
    if (p && seen.indexOf(p) < 0) seen.push(p)
  }
  ;(providers || []).forEach(push)
  ;(repos || []).forEach((r) => push(providerFromRepoKey((r && r.repo_key) || '')))
  if (Array.isArray(order)) {
    const rank = (k) => {
      const i = order.indexOf(k)
      return i < 0 ? Number.MAX_SAFE_INTEGER : i
    }
    seen.sort((a, b) => rank(a) - rank(b) || a.localeCompare(b))
  }
  return seen.map((k) => ({ key: k, name: (labelOf && labelOf(k)) || k }))
}

export function createPlatformChoices(providers, labelOf, order) {
  return platformChoices(providers, [], labelOf, order)
}
