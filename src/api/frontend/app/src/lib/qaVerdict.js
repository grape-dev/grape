// QA 审查轮次的展示判定：执行状态是权威信号，结论只在成功执行时才从正文解析。
// 判定依赖 status 覆盖 events.status 的终态：timeout 与 failed 同为失败终态，
// 漏掉任何一个都会让该轮次的报错正文被当作审查结论。

const COMPLETED = new Set(['completed', 'success', 'succeeded', 'done', 'passed'])
const FAILED = new Set(['failed', 'timeout', 'timeout_failed', 'failed_passed', 'error', 'errored'])
const CANCELLED = new Set(['cancelled', 'canceled'])
const SKIPPED = new Set(['skipped'])
const QUEUED = new Set(['queued', 'dispatched', 'pending'])
const RUNNING = new Set(['running', 'pending_self_report'])
const NON_CONCLUSION_STATES = new Set(['failed', 'cancelled', 'skipped', 'unknown'])

// 明确结论的关键词：需要「不通过/需要修改」等完整语义，或带结论前缀的「通过」。
// 纯「通过」必须与前置分隔符相邻，避免「配置检查通过」这类过程描述被判定为结论。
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

// 未成功执行的轮次展示执行状态；成功执行的轮次结论由结论徽标表达，状态文案留空。
// D1 i18n：返回状态码（与 state 同名），由调用方映射 t('review_status.qa_state_<code>')。
export function qaStatusLabel(state) {
  if (state === 'failed') return 'failed'
  if (state === 'cancelled') return 'cancelled'
  if (state === 'skipped') return 'skipped'
  if (state === 'queued') return 'queued'
  if (state === 'running') return 'running'
  if (state === 'unknown') return 'unknown'
  return ''
}

// 终结于非完成状态的轮次没有审查结论。徽标需在执行状态旁点明「无结论」，
// 否则读者会把执行失败当成审查判定；排队/进行中的轮次结论未定，不套用该文案。
// D1 i18n：返回 'no_conclusion' 码（调用方映射 t('review_status.qa_no_conclusion')）或空串。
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
    /* 非结构化正文，按原文处理 */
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
