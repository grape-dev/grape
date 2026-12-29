import { ROLES, toRole } from './roles.js'

export const STAGE_ORDER = ROLES.slice()

export const TAG_COLORS = {
  aligner: '#e86aa8',
  planner: '#ff7a70',
  generator: '#6fb4ff',
  validator: '#b39bf2',
  releaser: '#ffc66e',
  chat: '#67cbe8',
}

export const TAG_CLASSES = {
  aligner: 'tg-v',
  planner: 'tg-i',
  generator: 'tg-c',
  validator: 'tg-q',
  releaser: 'tg-s',
  chat: 'tg-ch',
}

export const STAGE_I18N_KEYS = {
  aligner: 'pipeline.agent_vod',
  planner: 'pipeline.agent_issue',
  generator: 'pipeline.agent_coding',
  validator: 'pipeline.agent_qa',
  releaser: 'pipeline.agent_sre',
  done: 'pipeline.stage_done',
}

export const STAGE_LABELS = {
  aligner: 'Aligner',
  planner: 'Planner',
  generator: 'Generator',
  validator: 'Validator',
  releaser: 'Releaser',
  done: 'Done',
}

export const STATUS_KIND = {
  0: 'dim',
  1: 'run',
  2: 'done',
  3: 'failed',
  4: 'cancelled',
  5: 'skipped',
}

function roleToken(value) {
  const id = String(value == null ? '' : value)
    .toLowerCase()
    .trim()
  return toRole(id)
}

function hasOwn(obj, key) {
  return Object.prototype.hasOwnProperty.call(obj, key)
}

export function normalizeStage(value) {
  const id = roleToken(value)
  return STAGE_ORDER.indexOf(id) >= 0 ? id : ''
}

export function isPipelineStage(value) {
  return !!normalizeStage(value)
}

export function nodeTag(node) {
  const n = node || {}
  return roleToken(n.tag || n.id || '')
}

export function stageColor(stage) {
  const id = normalizeStage(stage) || roleToken(stage)
  return hasOwn(TAG_COLORS, id) ? TAG_COLORS[id] : ''
}

export function stageClass(stage) {
  const id = normalizeStage(stage) || roleToken(stage)
  return hasOwn(TAG_CLASSES, id) ? TAG_CLASSES[id] : ''
}

export function stageLabel(stage, translate) {
  const id = normalizeStage(stage) || roleToken(stage)
  const key = hasOwn(STAGE_I18N_KEYS, id) ? STAGE_I18N_KEYS[id] : ''
  if (key && typeof translate === 'function') {
    const text = translate(key)
    if (text && text !== key) return text
  }
  return hasOwn(STAGE_LABELS, id) ? STAGE_LABELS[id] : id
}

// statuses[i] follows the backend node status codes (0 pending, 1 running,
// 2 done, 3 failed, 4 cancelled, 5 skipped, 6 failed but passed), same source
// as Pipeline.nodeStatus.
export function nodeStatusKind(statuses, index) {
  const status = (statuses || [])[index] || 0
  return hasOwn(STATUS_KIND, status) ? STATUS_KIND[status] : 'dim'
}

export function stageIndexOf(nodes, stage) {
  const target = normalizeStage(stage) || roleToken(stage)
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