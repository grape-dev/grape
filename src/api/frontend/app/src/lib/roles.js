export const ROLES = ['aligner', 'planner', 'generator', 'validator', 'releaser']

export const ROLE_TO_LEGACY = {
  aligner: 'vod',
  planner: 'issue',
  generator: 'coding',
  validator: 'qa',
  releaser: 'sre',
}

export const LEGACY_TO_ROLE = {
  vod: 'aligner',
  issue: 'planner',
  coding: 'generator',
  qa: 'validator',
  sre: 'releaser',
}

export const ROLE_ALIASES = {
  aligner: 'aligner',
  vod: 'aligner',
  sync: 'aligner',
  planner: 'planner',
  issue: 'planner',
  plan: 'planner',
  generator: 'generator',
  coding: 'generator',
  code: 'generator',
  validator: 'validator',
  qa: 'validator',
  test: 'validator',
  qa_gate: 'validator',
  releaser: 'releaser',
  sre: 'releaser',
  deploy: 'releaser',
  release: 'releaser',
}

function hasOwn(obj, key) {
  return Object.prototype.hasOwnProperty.call(obj, key)
}

export function toRole(value) {
  if (typeof value !== 'string') return value
  return hasOwn(ROLE_ALIASES, value) ? ROLE_ALIASES[value] : value
}

export function toLegacy(value) {
  if (typeof value !== 'string') return value
  const canonical = hasOwn(ROLE_ALIASES, value) ? ROLE_ALIASES[value] : value
  return hasOwn(ROLE_TO_LEGACY, canonical) ? ROLE_TO_LEGACY[canonical] : canonical
}

export function agentLocaleKeys(value, field) {
  const keyField = field || 'name'
  const role = toRole(value)
  const keys = ['agents.role.' + role + '.' + keyField]
  const legacy = toLegacy(role)
  if (legacy !== role) keys.push('agents.type.' + legacy + '.' + keyField)
  keys.push('agents.type.' + role + '.' + keyField)
  return keys
}

export function agentText(translate, value, field, fallback) {
  if (typeof translate !== 'function') return fallback || ''
  const keys = agentLocaleKeys(value, field)
  for (let i = 0; i < keys.length; i++) {
    const key = keys[i]
    const text = translate(key)
    if (text && text !== key) return text
  }
  return fallback || ''
}