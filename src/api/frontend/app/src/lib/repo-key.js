export function stripRepoPrefix(raw) {
  const s = String(raw || '')
  const fn = typeof globalThis !== 'undefined' ? globalThis.stripRepoPrefix : null
  if (typeof fn === 'function') {
    try {
      return fn(s)
    } catch (e) {
    }
  }
  const i = s.indexOf(':')
  if (i > 0 && /^[a-z][a-z0-9_-]*$/.test(s.slice(0, i)) && s.slice(i + 1).indexOf('/') > 0) {
    return s.slice(i + 1)
  }
  return s
}

export function splitRepoProvider(raw) {
  const s = String(raw || '')
  const bare = stripRepoPrefix(s)
  if (bare !== s) return { provider: s.slice(0, s.indexOf(':')).toLowerCase(), bare }
  const i = s.indexOf(':')
  if (i > 0 && /^[A-Za-z][A-Za-z0-9_-]*$/.test(s.slice(0, i)) && s.slice(i + 1).indexOf('/') > 0) {
    return { provider: s.slice(0, i).toLowerCase(), bare: s.slice(i + 1) }
  }
  return { provider: '', bare: s }
}
