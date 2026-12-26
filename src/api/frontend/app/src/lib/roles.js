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

export function toRole(value) {
  if (typeof value !== 'string') return value
  const role = ROLE_ALIASES[value]
  return role === undefined ? value : role
}

export function toLegacy(value) {
  if (typeof value !== 'string') return value
  const canonical = ROLE_ALIASES[value] === undefined ? value : ROLE_ALIASES[value]
  const legacy = ROLE_TO_LEGACY[canonical]
  return legacy === undefined ? canonical : legacy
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