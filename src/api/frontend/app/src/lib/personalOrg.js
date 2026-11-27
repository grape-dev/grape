// 个人组织（is_personal）判定（Issue #4237）：
// 后端 profile/orgs 接口已随组织下发 is_personal 标记（与后端 is_org_personal() 同源），
// 前端需求详情页用它短路个人空间的组织派发请求，消除必现 400 INVALID_ORG_CONTEXT。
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
