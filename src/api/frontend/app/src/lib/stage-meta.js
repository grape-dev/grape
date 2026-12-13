// Shared pipeline stage metadata (Issue #5415).
// Single source of truth for stage order, colors, display names and node status
// semantics so EventView / Pipeline / AgentView do not drift apart (and stays
// aligned with #5394 / PR #2877 which previously kept a private copy).

export const STAGE_ORDER = ['vod', 'issue', 'coding', 'qa', 'sre']

export const TAG_COLORS = {
  vod: '#e86aa8',
  issue: '#ff7a70',
  coding: '#6fb4ff',
  qa: '#b39bf2',
  sre: '#ffc66e',
  chat: '#67cbe8',
}

export const TAG_CLASSES = {
  vod: 'tg-v',
  issue: 'tg-i',
  coding: 'tg-c',
  qa: 'tg-q',
  sre: 'tg-s',
  chat: 'tg-ch',
}

export const STAGE_I18N_KEYS = {
  vod: 'pipeline.agent_vod',
  issue: 'pipeline.agent_issue',
  coding: 'pipeline.agent_coding',
  qa: 'pipeline.agent_qa',
  sre: 'pipeline.agent_sre',
  done: 'pipeline.stage_done',
}

export const STAGE_LABELS = {
  vod: 'VOD',
  issue: 'Issue',
  coding: 'Coding',
  qa: 'QA',
  sre: 'SRE',
  done: 'Done',
}

export const STATUS_KIND = {
  0: 'dim',
  1: 'run',
  2: 'done',
  3: 'failed',
  4: 'cancelled',
  5: 'skipped',
  // Issue #6539: previous stage failed but later stages already advanced.
  6: 'failed_passed',
}

export function normalizeStage(value) {
  const id = String(value == null ? '' : value)
    .toLowerCase()
    .trim()
  return STAGE_ORDER.indexOf(id) >= 0 ? id : ''
}

export function isPipelineStage(value) {
  return !!normalizeStage(value)
}

export function nodeTag(node) {
  const n = node || {}
  return String(n.tag || n.id || '')
    .toLowerCase()
    .trim()
}

export function stageColor(stage) {
  return TAG_COLORS[normalizeStage(stage)] || TAG_COLORS[String(stage || '').toLowerCase()] || ''
}

export function stageClass(stage) {
  return TAG_CLASSES[normalizeStage(stage)] || TAG_CLASSES[String(stage || '').toLowerCase()] || ''
}

export function stageLabel(stage, translate) {
  const id = normalizeStage(stage) || String(stage || '').toLowerCase()
  const key = STAGE_I18N_KEYS[id]
  if (key && typeof translate === 'function') {
    const text = translate(key)
    if (text && text !== key) return text
  }
  return STAGE_LABELS[id] || id
}

// statuses[i] follows the backend node status codes (0 pending, 1 running,
// 2 done, 3 failed, 4 cancelled, 5 skipped, 6 failed but passed), same source
// as Pipeline.nodeStatus.
export function nodeStatusKind(statuses, index) {
  const status = (statuses || [])[index] || 0
  return STATUS_KIND[status] || 'dim'
}

export function stageIndexOf(nodes, stage) {
  const target = normalizeStage(stage) || String(stage || '').toLowerCase()
  if (!target) return -1
  return (nodes || []).findIndex(function (node) {
    return nodeTag(node) === target
  })
}

export function nodeColor(node, index, fallbackColors) {
  const color = stageColor(nodeTag(node))
  if (color) return color
  const colors = fallbackColors || []
  return colors.length ? colors[index % colors.length] : ''
}
