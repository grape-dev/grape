// Receipt-aware display state for event rows (Issue #7421).
//
// A terminal failure receipt is written as a system trace event
// (`runtime_blocked`) whose own status is `completed`: the trace was recorded,
// not an execution that succeeded. The backend projects `receipt_kind` onto
// every row whether or not the raw payload is available, so detail, list and
// board rows feed this single mapping and show the same outcome, while a
// normal completed node stays successful.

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

// Single styling table keyed by display kind. Views look up `ds.kind` here
// instead of re-deriving class/icon/colour from `status` on each surface.
// D2（架构守护 round-3）：颜色一律读 tokens.css 语义令牌（--c-danger /
// --c-warning / --c-accent / --c-success / --c-text-3），暗色与 Apple 主题由
// [data-theme] 块自动切换；不落裸 hex，也不引用主壳 legacy 变量（--g/--t3
// 在 SPA 的 styles/tokens.css 中并未定义）。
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
  // unconsumed_hold: execution neither succeeded nor failed, so it is held.
  if (s.includes('hold')) return 'held'
  if (s.includes('block')) return 'blocked'
  // Unknown kinds stay empty rather than falling back to blocked, which would
  // mislabel any future receipt as an execution block.
  return ''
}

// Receipt kind carried by the trace payload. Only terminal receipts belong
// here; a plain retry/disposal trace has no receipt outcome to report.
export function receiptKindOf(ev) {
  if (!ev || ev.is_trace !== true) return ''
  return normalizeReceiptKind(payloadOf(ev).receipt_kind || ev.receipt_kind)
}

// Outcome kind for a receipt row. Only `receipt_kind` marks a terminal business
// conclusion; a bare `trace_kind=stalled|blocked` is an in-flight observation
// that stays folded into the original event's badge instead of standing alone.
export function traceOutcomeKind(ev) {
  return receiptKindOf(ev)
}

// Sequence of the execution a receipt points at. The receipt payload stores it
// in `failed_event_seq`; the resolved trace origin covers the other trace
// shapes. Zero means the original execution cannot be located.
export function receiptOriginSeq(ev) {
  if (!ev || typeof ev !== 'object') return 0
  const self = positiveSeq(ev.seq)
  const failed = positiveSeq(payloadOf(ev).failed_event_seq)
  if (failed && failed !== self) return failed
  const origin = positiveSeq(ev.origin_event_seq)
  if (origin && origin !== self) return origin
  return 0
}

// Display state for a row. `isReceipt` marks outcomes whose event status is
// not the execution result; callers must not render them as success.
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
