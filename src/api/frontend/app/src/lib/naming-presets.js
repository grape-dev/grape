import { agentText, toRole } from './roles.js'

export const NAMING_PRESETS = [
  {
    id: 'default',
    labelKey: 'dashboard.naming_preset_default',
    nodes: {},
  },
]

export function getNamingPreset(presetId) {
  for (let i = 0; i < NAMING_PRESETS.length; i++) {
    if (NAMING_PRESETS[i].id === presetId) return NAMING_PRESETS[i]
  }
  return NAMING_PRESETS[0]
}

export function resolveNamingPresetAction(presetId, restoreDefault) {
  const preset = restoreDefault ? NAMING_PRESETS[0] : getNamingPreset(presetId)
  return {
    presetId: preset.id,
    meta: restoreDefault ? {} : { preset: preset.id },
  }
}

function translateText(translate, key) {
  if (typeof translate !== 'function' || !key) return ''
  const text = translate(key)
  if (!text || text === key) return ''
  return String(text).trim()
}

export function applyNamingPreset(nodes, presetId, translate) {
  const preset = getNamingPreset(presetId)
  return (nodes || []).map(function (node) {
    const copy = Object.assign({}, node || {})
    delete copy.display_name
    delete copy.duty
    const role = toRole(copy.tag || copy.id || '')
    const entry = preset.nodes[role]
    if (!entry) return copy
    const displayName = translateText(translate, entry.nameKey)
    const duty = translateText(translate, entry.dutyKey)
    if (displayName) copy.display_name = displayName
    if (duty) copy.duty = duty
    return copy
  })
}

function resolveFallback(fallback) {
  return typeof fallback === 'function' ? fallback() : fallback
}

export function resolveNodeDisplayName(node, translate, fallback) {
  const custom = node && typeof node.display_name === 'string' ? node.display_name.trim() : ''
  if (custom) return custom
  // 历史场景（无 display_name）回落旧文案（VOD/Issue/...）——历史零改变；
  // 新建场景在创建时预填 display_name（角色名），只影响新场景。
  const tag = node && (node.tag || node.id) ? String(node.tag || node.id) : ''
  const localized = tag ? agentText(translate, tag, 'name') : ''
  if (localized) return localized
  return resolveFallback(fallback) || tag
}

export function resolveNodeDuty(node, translate, fallback) {
  const custom = node && typeof node.duty === 'string' ? node.duty.trim() : ''
  if (custom) return custom
  const tag = node && (node.tag || node.id) ? String(node.tag || node.id) : ''
  const localized = tag ? agentText(translate, tag, 'desc') : ''
  if (localized) return localized
  return resolveFallback(fallback) || ''
}
