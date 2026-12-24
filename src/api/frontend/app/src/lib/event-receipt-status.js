
const RECEIPT_LABEL_KEYS = {
  failed: 'receipt_failed',
  held: 'receipt_held',
  blocked: 'receipt_blocked',
}

const STATUS_LABEL_KEYS = {
  success: 'status_success',
  failed: 'status_failed',
  cancelled: 'status_cancelled',
  pending: 'status_pending',
  running: '',
}

const KIND_STYLE = {
  failed: { cls: 'tr', icon: '❌', color: 'var(--c-danger)' },
  held: { cls: 'ty', icon: '⏸', color: 'var(--c-warning)' },
  blocked: { cls: 'ty', icon: '⛔', color: 'var(--c-warning)' },
  success: { cls: 'tgx', icon: '✅', color: 'var(--c-success)' },
  cancelled: { cls: 't3', icon: '○', color: 'var(--c-text-3)' },
  pending: { cls: '', icon: '●', color: 'var(--c-accent)' },
  running: { cls: 'ty', icon: '●', color: 'var(--c-accent)' },
}

function payloadOf(ev) {
  if (!ev || typeof ev !== 'object') return {}
  const p = ev.payload
  return p && typeof p === 'object' ? p : {}
}

function positiveSeq(value) {
  const n = Number(value)
  return Number.isFinite(n) && n > 0 ? n : 0
}

function normalizeReceiptKind(raw) {
  const s = String(raw == null ? '' : raw).trim().toLowerCase()
  if (!s) return ''
  if (s.includes('fail')) return 'failed'
  if (s.includes('hold')) return 'held'
  if (s.includes('block')) return 'blocked'
  return ''
}

export function receiptKindOf(ev) {
  if (!ev || ev.is_trace !== true) return ''
  return normalizeReceiptKind(payloadOf(ev).receipt_kind || ev.receipt_kind)
}

export function traceOutcomeKind(ev) {
  return receiptKindOf(ev)
}

export function receiptOriginSeq(ev) {
  if (!ev || typeof ev !== 'object') return 0
  const self = positiveSeq(ev.seq)
  const failed = positiveSeq(payloadOf(ev).failed_event_seq)
  if (failed && failed !== self) return failed
  const origin = positiveSeq(ev.origin_event_seq)
  if (origin && origin !== self) return origin
  return 0
}

export function eventDisplay(ev) {
  const outcome = traceOutcomeKind(ev)
  const isReceipt = !!outcome
  const kind = outcome || statusKind(ev)
  const style = KIND_STYLE[kind] || KIND_STYLE.running
  const originSeq = isReceipt ? receiptOriginSeq(ev) : 0
  return {
    kind,
    isReceipt,
    cls: style.cls,
    icon: style.icon,
    color: style.color,
    labelKey: isReceipt ? RECEIPT_LABEL_KEYS[kind] : STATUS_LABEL_KEYS[kind],
    originSeq,
    canJump: originSeq > 0,
  }
}

function statusKind(ev) {
  const status = String((ev && ev.status) || '')
  if (status === 'completed') return 'success'
  if (status === 'failed') return 'failed'
  if (status === 'cancelled') return 'cancelled'
  if (status === 'pending') return 'pending'
  return 'running'
}
