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

function stripLeadingBom(text) {
  return String(text || '').replace(/^\uFEFF+/, '')
}

function escapeHtml(text) {
  return String(text == null ? '' : text)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

function stripInlineYamlComment(val) {
  let quote = ''
  for (let i = 0; i < val.length; i += 1) {
    const ch = val[i]
    if (quote) {
      if (ch === '\\' && quote === '"') {
        i += 1
      } else if (ch === quote) {
        quote = ''
      }
      continue
    }
    if (ch === '"' || ch === "'") {
      quote = ch
      continue
    }
    if (ch === '#' && i > 0 && /\s/.test(val[i - 1])) {
      return val.slice(0, i).trim()
    }
  }
  return val.trim()
}

/**
 * Parse the common SKILL.md YAML frontmatter subset:
 * - top-level scalar values (inline ` # comment` stripped outside quotes),
 * - block scalars (`|`, `>`, `|-`, `>-`) where indented `#` lines remain literal,
 * - `- ` sequence items (nested mapping lines stop collection instead of flattening).
 */
function parseYAMLFrontMatter(text) {
  const lines = String(text || '').split(/\r?\n/)
  const entries = []
  let i = 0
  while (i < lines.length) {
    const line = lines[i]
    if (!line.trim() || line.trim().startsWith('#')) {
      i += 1
      continue
    }
    const kvMatch = line.match(/^(\w[\w.-]*)\s*:\s*(.*)$/)
    if (!kvMatch) {
      i += 1
      continue
    }
    const key = kvMatch[1]
    const valPart = kvMatch[2].trim()
    let value
    if (valPart === '|' || valPart === '>' || valPart === '|-' || valPart === '>-') {
      i += 1
      const multiline = []
      while (i < lines.length) {
        const ml = lines[i]
        if (ml.trim() === '') {
          multiline.push('')
          i += 1
          continue
        }
        if (/^\s/.test(ml)) {
          multiline.push(ml.replace(/^\s{2}/, ''))
          i += 1
        } else break
      }
      value = multiline.join('\n').trim()
    } else if (valPart === '') {
      i += 1
      const listItems = []
      while (i < lines.length) {
        const li = lines[i]
        if (/^\s+-\s+/.test(li)) {
          listItems.push(stripInlineYamlComment(li.replace(/^\s+-\s+/, '').trim()))
          i += 1
        } else break
      }
      value = listItems.length > 0 ? listItems.join(', ') : ''
    } else {
      value = stripInlineYamlComment(valPart)
      i += 1
    }
    entries.push({ key, value })
  }
  return entries
}

/**
 * Render SKILL.md into HTML: escapes YAML frontmatter into a key-value table
 * and delegates the Markdown body to the provided renderer (window.renderMarkdown
 * escapes raw HTML before marked.parse). Falls back to escaped plain text.
 */
export function renderSkillPreviewHtml(rawContent, renderMarkdownFn) {
  if (!rawContent) return ''
  const render =
    typeof renderMarkdownFn === 'function'
      ? renderMarkdownFn
      : (txt) => '<pre class="skm-pv-md-raw">' + escapeHtml(txt) + '</pre>'
  const cleaned = stripLeadingBom(rawContent)
  const fmMatch = cleaned.match(/^---\r?\n([\s\S]*?)\r?\n---\r?\n?/)
  if (!fmMatch) return render(cleaned)
  const entries = parseYAMLFrontMatter(fmMatch[1])
  if (entries.length === 0) return render(cleaned)
  let fmHtml = '<table class="skm-pv-fm"><tbody>'
  for (let i = 0; i < entries.length; i += 1) {
    fmHtml +=
      '<tr><th>' +
      escapeHtml(entries[i].key) +
      '</th><td>' +
      escapeHtml(entries[i].value) +
      '</td></tr>'
  }
  fmHtml += '</tbody></table>'
  const bodyText = cleaned.slice(fmMatch[0].length)
  const bodyHtml = bodyText.trim() ? render(bodyText) : ''
  return fmHtml + bodyHtml
}
