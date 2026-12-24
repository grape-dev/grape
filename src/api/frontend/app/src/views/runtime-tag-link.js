
export const ALL_ROLES = ['vod', 'issue', 'coding', 'qa', 'sre', 'chat']

export function normalizeRoles(tags) {
  return (tags || []).filter((x) => ALL_ROLES.indexOf(x) >= 0)
}

export function initialRoles(agentTags) {
  const raw = (agentTags || []).filter((x) => ALL_ROLES.indexOf(x) >= 0 || x === 'all')
  return raw.indexOf('all') >= 0 ? ALL_ROLES.slice() : ALL_ROLES.filter((r) => raw.indexOf(r) >= 0)
}

export function visibleRoles(options) {
  return (options || []).filter((x) => x !== 'all' && ALL_ROLES.indexOf(x) >= 0)
}

export function isAllChecked(tags, visible) {
  const vis = visibleRoles(visible)
  if (!vis.length) return false
  return vis.every((r) => (tags || []).indexOf(r) >= 0)
}

export function isChecked(tags, tag, visible) {
  if (tag === 'all') return isAllChecked(tags, visible)
  return (tags || []).indexOf(tag) >= 0
}

export function toggle(tags, tag, checked, visible) {
  const cur = normalizeRoles(tags)
  if (tag === 'all') {
    if (!checked) return []
    const vis = visibleRoles(visible)
    const out = cur.slice()
    vis.forEach((r) => {
      if (out.indexOf(r) < 0) out.push(r)
    })
    return ALL_ROLES.filter((r) => out.indexOf(r) >= 0)
  }
  const set = cur.slice()
  const i = set.indexOf(tag)
  if (checked && i < 0) set.push(tag)
  if (!checked && i >= 0) set.splice(i, 1)
  return ALL_ROLES.filter((r) => set.indexOf(r) >= 0)
}

export function selectedVisible(tags, visible) {
  const vis = visibleRoles(visible)
  return normalizeRoles(tags).filter((r) => vis.indexOf(r) >= 0)
}

export function droppedByScene(tags, visible) {
  if (isAllChecked(tags, visible)) return []
  const vis = visibleRoles(visible)
  return normalizeRoles(tags).filter((r) => vis.indexOf(r) < 0)
}

export function toPayload(tags, visible) {
  return isAllChecked(tags, visible) ? ['all'] : selectedVisible(tags, visible)
}