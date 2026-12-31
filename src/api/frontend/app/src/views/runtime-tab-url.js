export const RUNTIMES_TABS = ['engines', 'workers']
export const RUNTIMES_TAB_DEFAULT = 'engines'

function normalizeRaw(raw) {
  return String(raw == null ? '' : raw)
    .trim()
    .toLowerCase()
}

export function normalizeRuntimesTab(raw) {
  const v = normalizeRaw(raw)
  return RUNTIMES_TABS.includes(v) ? v : RUNTIMES_TAB_DEFAULT
}

export function parseRuntimesTabHash(hash) {
  const h = String(hash || '').replace(/^#/, '')
  const segs = h.split('/')
  if (segs[0] !== 'runtimes') return ''
  const raw = (segs[1] || '').split('?')[0]
  let decoded
  try {
    decoded = decodeURIComponent(raw)
  } catch (_e) {
    decoded = ''
  }
  const v = normalizeRaw(decoded)
  return RUNTIMES_TABS.includes(v) ? v : ''
}

export function buildRuntimesTabHash(tab) {
  return '#runtimes/' + normalizeRuntimesTab(tab)
}

export function resolveRuntimesInitialTab(initialTab, hash) {
  return normalizeRuntimesTab(initialTab || parseRuntimesTabHash(hash))
}

export function buildRuntimesTabHistoryCall(tab, mode, prevState) {
  const isPush = mode === 'push'
  const prev = prevState && typeof prevState === 'object' ? prevState : {}
  return {
    method: isPush ? 'pushState' : 'replaceState',
    state: { ...prev, view: 'runtimes', param: normalizeRuntimesTab(tab) },
    hash: buildRuntimesTabHash(tab),
  }
}

export function applyRuntimesTabHistory(history, tab, mode) {
  if (!history) return null
  const call = buildRuntimesTabHistoryCall(tab, mode, history.state)
  const fn = call.method
  if (typeof history[fn] !== 'function') return null
  history[fn](call.state, '', call.hash)
  return call
}

export function resolveRuntimesEntryProps(callerTab, hash) {
  return { initialTab: callerTab || parseRuntimesTabHash(hash) }
}