export function buildPersonalOrgMap(orgs) {
  const map = {}
  ;(orgs || []).forEach(function (o) {
    if (o && o.is_personal && o.id !== undefined && o.id !== null) map[String(o.id)] = true
  })
  return map
}

export function isPersonalOrg(orgId, map) {
  return !!map[String(orgId || '')]
}
