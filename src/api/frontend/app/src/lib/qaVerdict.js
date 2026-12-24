
const COMPLETED = new Set(['completed', 'success', 'succeeded', 'done', 'passed'])
const FAILED = new Set(['failed', 'timeout', 'timeout_failed', 'error', 'errored'])
const CANCELLED = new Set(['cancelled', 'canceled'])
const SKIPPED = new Set(['skipped'])
const QUEUED = new Set(['queued', 'dispatched', 'pending'])
const RUNNING = new Set(['running', 'pending_self_report'])
const NON_CONCLUSION_STATES = new Set(['failed', 'cancelled', 'skipped', 'unknown'])

const FAIL_CONCLUSION = /(不通过|未通过|需要修改|需修改|建议修改|存在问题|发现问题|未解决|有风险)/
const PASS_CONCLUSION =
  /(审查通过|审核通过|验收通过|复核通过|无风险|可合并|可合入|(?:^|[：:，,。！!\s])通过(?:$|[。.!！\s]))/

export function qaStatusState(status) {
  const s = String(status || '')
    .trim()
    .toLowerCase()
  if (COMPLETED.has(s)) return 'completed'
  if (FAILED.has(s)) return 'failed'
  if (CANCELLED.has(s)) return 'cancelled'
  if (SKIPPED.has(s)) return 'skipped'
  if (QUEUED.has(s)) return 'queued'
  if (RUNNING.has(s)) return 'running'
  return 'unknown'
}

export function qaStatusLabel(state) {
  if (state === 'failed') return 'failed'
  if (state === 'cancelled') return 'cancelled'
  if (state === 'skipped') return 'skipped'
  if (state === 'queued') return 'queued'
  if (state === 'running') return 'running'
  if (state === 'unknown') return 'unknown'
  return ''
}

export function qaConclusionLabel(state) {
  return NON_CONCLUSION_STATES.has(state) ? 'no_conclusion' : ''
}

export function conclusionVerdict(text) {
  const s = String(text || '')
  if (!s.trim()) return 'none'
  if (FAIL_CONCLUSION.test(s)) return 'fail'
  if (PASS_CONCLUSION.test(s)) return 'pass'
  return 'none'
}

function parseStructured(result) {
  const raw = String(result || '').trim()
  if (!raw || (raw[0] !== '{' && raw[0] !== '[')) return null
  try {
    const parsed = JSON.parse(raw)
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed) && parsed.conclusion)
      return parsed
  } catch (e) {
  }
  return null
}

export function qaVerdict(qa) {
  const item = qa || {}
  const state = qaStatusState(item.status)
  const executed = state === 'completed'
  const structured = executed ? parseStructured(item.result) : null
  const conclusionText = structured ? String(structured.conclusion) : ''
  const verdict = executed
    ? conclusionVerdict(conclusionText || item.result)
    : 'none'
  return { state, executed, verdict, structured, conclusionText }
}
