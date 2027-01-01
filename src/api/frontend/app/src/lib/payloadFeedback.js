export function normalizePayloadTrigger(raw) {
  if (!raw || typeof raw !== 'object') return null
  const word = typeof raw.word === 'string' ? raw.word : ''
  if (!word) return null
  const start = Number.isInteger(raw.start) ? raw.start : null
  const end = Number.isInteger(raw.end) ? raw.end : null
  return { word, start, end }
}

export function triggerRange(trigger) {
  if (!trigger) return null
  if (!Number.isInteger(trigger.start) || !Number.isInteger(trigger.end)) return null
  return { start: trigger.start + 1, end: trigger.end }
}

export function buildPayloadItem(kind, tr, trigger) {
  const safeKind = typeof kind === 'string' ? kind : ''
  const base = safeKind ? 'payload_guard.kinds.' + safeKind : ''
  const title = safeKind
    ? tr(base + '.title', 'payload_guard.generic_title')
    : tr('payload_guard.generic_title')
  const fix = safeKind
    ? tr(base + '.fix', 'payload_guard.generic_fix')
    : tr('payload_guard.generic_fix')
  const normalizedTrigger = normalizePayloadTrigger(trigger)
  return {
    kind: safeKind,
    title,
    fix,
    trigger: normalizedTrigger,
    range: triggerRange(normalizedTrigger),
  }
}

export function buildPayloadErrorItems(detail, tr) {
  const det = detail || {}
  const findings = Array.isArray(det.findings) ? det.findings : []
  const details = Array.isArray(det.findings_detail) ? det.findings_detail : []
  let items = []
  if (details.length) {
    items = details
      .filter((item) => item && typeof item.kind === 'string')
      .map((item) => buildPayloadItem(item.kind, tr, item.trigger))
  } else if (findings.length) {
    items = findings
      .filter((kind) => typeof kind === 'string' && kind)
      .map((kind) => buildPayloadItem(kind, tr, null))
  }
  if (!items.length) items = [buildPayloadItem('', tr, null)]
  const summary = items.map((item) => item.title).filter(Boolean).join(', ')
  return { items, summary }
}

export function payloadErrorFrom(error, tr) {
  const det = (error && error.detail) || {}
  const isPayload = det.reason_code === 'payload_rejected' ||
    (Array.isArray(det.findings) && det.findings.length > 0)
  if (!isPayload) return null
  return buildPayloadErrorItems(det, tr)
}

export function payloadKindsLabels(kinds, tr) {
  if (!Array.isArray(kinds) || !kinds.length) return ''
  return kinds
    .filter((kind) => typeof kind === 'string' && kind)
    .map((kind) => buildPayloadItem(kind, tr).title)
    .filter(Boolean)
    .join(', ')
}

export function payloadKindsTitleSuffix(kinds, tr) {
  const labels = payloadKindsLabels(kinds, tr)
  return labels ? ' · ' + labels : ''
}

export function buildDetailPayloadItems(kinds, tr) {
  const list = Array.isArray(kinds)
    ? kinds.filter((kind) => typeof kind === 'string' && kind)
    : []
  if (!list.length) return [buildPayloadItem('', tr)]
  return list.map((kind) => buildPayloadItem(kind, tr))
}
