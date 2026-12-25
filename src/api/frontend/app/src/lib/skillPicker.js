/**
 * Pure helpers for the Loop skill picker modal (Issue #8021).
 * Keeps scope normalization, single-pass filtering/counting,
 * bounded preview cache lifecycle, sequence-guarded loading,
 * and 503 fallback mapping testable.
 */

export const SKILL_SCOPES = ['official', 'repo', 'user']

// Matches the existing skill list request cap (`?page_size=100` in DashboardView.vue)
// so one modal session can cache every fetched skill without unbounded growth.
export const SKILL_PREVIEW_CACHE_MAX_ENTRIES = 100

export function normalizedSkillScope(skill) {
  const raw = skill && typeof skill.scope === 'string' ? skill.scope.trim() : ''
  return raw || 'official'
}

export function buildSkillPickerView(skills, query, scopeFilter) {
  const q = String(query || '')
    .toLowerCase()
    .trim()
  const sf = scopeFilter || 'all'
  const source = Array.isArray(skills) ? skills : []
  const counts = { all: 0, official: 0, repo: 0, user: 0 }
  const bucket = { official: [], repo: [], user: [] }

  for (let i = 0; i < source.length; i += 1) {
    const s = source[i]
    if (!s) continue
    if (q) {
      const hay = [s.skill_name, s.display_name, s.description].join(' ').toLowerCase()
      if (!hay.includes(q)) continue
    }
    const scope = normalizedSkillScope(s)
    counts.all += 1
    if (counts[scope] !== undefined) counts[scope] += 1
    if (bucket[scope] && (sf === 'all' || sf === scope)) {
      bucket[scope].push(s)
    }
  }

  const filteredCount = sf === 'all' ? counts.all : counts[sf] || 0
  const groups = SKILL_SCOPES.filter((key) => bucket[key].length > 0).map((key) => ({
    key,
    items: bucket[key],
  }))

  return { counts, filteredCount, groups }
}

export function skillPreviewCacheKey(skill, repoFullName) {
  const id = skill && skill.skill_id ? String(skill.skill_id) : ''
  if (!id) return ''
  const repo = String(repoFullName || '').trim()
  return repo + ':' + id
}

export function createSkillPreviewCache(maxEntries = SKILL_PREVIEW_CACHE_MAX_ENTRIES) {
  const limit =
    Number.isFinite(maxEntries) && maxEntries > 0
      ? Math.floor(maxEntries)
      : SKILL_PREVIEW_CACHE_MAX_ENTRIES
  const store = new Map()
  return {
    get(key) {
      if (!key || !store.has(key)) return undefined
      const val = store.get(key)
      // Refresh insertion order for LRU eviction.
      store.delete(key)
      store.set(key, val)
      return val
    },
    set(key, val) {
      if (!key) return
      if (store.has(key)) store.delete(key)
      else if (store.size >= limit) {
        const oldest = store.keys().next().value
        if (oldest !== undefined) store.delete(oldest)
      }
      store.set(key, val)
    },
    clear() {
      store.clear()
    },
    size() {
      return store.size
    },
  }
}

export function resolvePreviewErrorKey(err) {
  const status = err && (err.status || (err.response && err.response.status))
  return status === 503 ? 'dv2.skill_preview_error_obs' : 'dv2.skill_preview_error'
}

export function createSkillPreviewLoader({ cache, fetchDetail }) {
  const store = cache || createSkillPreviewCache()
  let seq = 0

  return {
    async load(skill, repoFullName, handlers = {}) {
      const mySeq = ++seq
      const onState = typeof handlers.onState === 'function' ? handlers.onState : () => {}
      const key = skillPreviewCacheKey(skill, repoFullName)
      if (!key) {
        onState({ loading: false, detail: null, errorKey: '' })
        return { applied: true, source: 'empty' }
      }
      const cached = store.get(key)
      if (cached !== undefined) {
        onState({ loading: false, detail: cached, errorKey: '' })
        return { applied: true, source: 'cache', detail: cached }
      }
      onState({ loading: true, detail: null, errorKey: '' })
      try {
        const detail = (await fetchDetail(skill, repoFullName)) || null
        if (mySeq !== seq) return { applied: false, source: 'stale' }
        store.set(key, detail)
        onState({ loading: false, detail, errorKey: '' })
        return { applied: true, source: 'network', detail }
      } catch (err) {
        if (mySeq !== seq) return { applied: false, source: 'stale' }
        const errorKey = resolvePreviewErrorKey(err)
        onState({ loading: false, detail: null, errorKey })
        return { applied: true, source: 'error', errorKey }
      }
    },
    reset() {
      seq += 1
      store.clear()
    },
  }
}
