// Shared sandbox provider field filtering rule for the admin Global Workers UI.
// Legacy per-backend fields are edited by dedicated inputs and must stay out of
// registry-driven dynamic fields in both the composable and the provider form.
export const LEGACY_PROVIDER_FIELDS = new Set(['sandbox_domain', 'proxy_node_ip', 'proxy_port'])

export function filterProviderFields(fields) {
  return (fields || []).filter(field => !LEGACY_PROVIDER_FIELDS.has(field.name))
}

export function providerGroupsFor(platforms, platform) {
  const found = (platforms || []).find(p => p.platform === platform)
  const groups = (found && found.ui_schema && found.ui_schema.groups) || []
  return groups
    .map(group => ({
      ...group,
      fields: filterProviderFields(group.fields),
    }))
    // A group whose fields are all legacy (rendered by dedicated inputs) would
    // only leave an empty section header in the form.
    .filter(group => group.fields.length > 0)
}

// Resolve registry ui_schema text keys from the shared admin.global_workers pack.
// Falls back to the raw label/title when the key or locale pack is unavailable.
export function schemaText(key, fallback) {
  if (!key) return fallback || ''
  const i18n = globalThis.I18N
  const full = `admin.global_workers.${key}`
  if (i18n && typeof i18n.t === 'function') {
    const out = i18n.t(full)
    if (out && out !== full) return out
  }
  return fallback || key
}

const GROUP_TITLE_KEYS = {
  '网关': 'platform_group_gateway',
  TLS: 'platform_group_tls',
  SSL: 'platform_group_ssl',
  CubeProxy: 'platform_group_cubeproxy',
}

// Legacy backends (devbox/cubesandbox) carry only raw labels in their ui_schema.
// Resolve those through the same stable naming convention without changing the
// backend modules: platform_field_<name> / platform_field_<name>_help.
export const providerGroupTitleKey = (group) =>
  (group && group.title_key) || GROUP_TITLE_KEYS[(group && group.title) || ''] || ''

export const providerFieldLabelKey = (field) =>
  (field && field.label_key) || (field && field.name ? `platform_field_${field.name}` : '')

export const providerFieldHelpKey = (field) =>
  (field && field.help_key) || (field && field.name ? `platform_field_${field.name}_help` : '')

export const providerFieldPlaceholderKey = (field) =>
  (field && field.placeholder_key) || (field && field.name ? `platform_field_${field.name}_placeholder` : '')

export const schemaGroupTitle = (group) => {
  if (!group || (!group.title && !group.title_key)) return ''
  return schemaText(providerGroupTitleKey(group), group.title)
}

export const schemaFieldLabel = (field) => {
  if (!field || (!field.label && !field.label_key)) return ''
  return schemaText(providerFieldLabelKey(field), field.label)
}

export const schemaFieldHelp = (field) => {
  if (!field || (!field.help && !field.help_key)) return ''
  return schemaText(providerFieldHelpKey(field), field.help)
}

export const schemaFieldPlaceholder = (field) => {
  if (!field || (!field.placeholder && !field.placeholder_key)) return ''
  return schemaText(providerFieldPlaceholderKey(field), field.placeholder)
}

export const schemaOptionLabel = (opt) => {
  if (!opt || (!opt.label && !opt.label_key)) return ''
  return schemaText(opt.label_key, opt.label)
}
