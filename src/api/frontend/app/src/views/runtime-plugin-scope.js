/* 引擎插件面板的「缺件」与「已装行」口径（Issue #5490）
 *
 * QA 复审整改（Spec-1 / Spec-2）：
 *   1) 缺件 = desired 中「注册表无命中 且 能力链无命中」的插件。
 *      已装但 disabled 的插件仍在注册表（status='disabled'），只是被能力链剔除，
 *      不能算缺件，否则表头 ⚠N missing / pill --miss 与「已停用」自相矛盾。
 *   2) 已装行只合并「本引擎相关」的注册表行：能力链命中或本引擎 desired 命中。
 *      注册表是全局安装事实（无 scope 列），不能把其它引擎/仓库的行直接铺进本面板；
 *      这些全局行仍需标注 scope 并在启停前二次确认（启停改的是全局状态）。
 *
 * 纯函数（无 Vue 依赖），供 RuntimesView.vue 引用，并由
 * tests/js/test_issue_5490_plugin_scope.js 直接执行做行为回归。
 */

/** 缺件集合：注册表命中（含 disabled）或能力链命中都不算缺件。 */
export function computeMissing(desired, registryNames, capabilityNames) {
  const registry = new Set(registryNames || [])
  const caps = new Set(capabilityNames || [])
  return (desired || []).filter(function (n) {
    return !registry.has(n) && !caps.has(n)
  })
}

/** 协商健康口径：healthy = missing 为空（多装 extra 不扣健康）。 */
export function computeHealth(desired, registryNames, capabilityNames) {
  const missing = computeMissing(desired, registryNames, capabilityNames)
  return { missing: missing, healthy: missing.length === 0 }
}

/**
 * 合并已装行（本引擎作用域）：
 *   - 能力链条目直接纳入（引擎自报/B5 是引擎作用域事实源）；
 *   - 注册表行仅当名称命中能力链或本引擎 desired 时纳入（disabled 的已装件
 *     被能力链剔除，只能通过 desired 命中保留，供重新启用）；
 *   - 注册表行标 global=true（状态变更作用于全局安装注册表）。
 */
export function mergeInstalledRows(capabilities, registry, desired) {
  const relevant = new Set()
  ;(capabilities || []).forEach(function (p) {
    if (p && p.name) relevant.add(p.name)
  })
  ;(desired || []).forEach(function (n) {
    if (n) relevant.add(n)
  })
  const byName = {}
  ;(registry || []).forEach(function (p) {
    if (!p || !p.name || !relevant.has(p.name)) return
    byName[p.name] = {
      name: p.name,
      version: p.version || '',
      status: p.status || 'installed',
      scope: p.scope || 'org',
      owner_id: p.owner_id || '',
      health: '',
      fingerprint: '',
      toggleable: true,
      global: (p.scope || 'org') === 'org',
    }
  })
  ;(capabilities || []).forEach(function (p) {
    if (!p || !p.name) return
    const row = byName[p.name] || (byName[p.name] = {
      name: p.name,
      version: '',
      status: p.status || 'installed',
      scope: '',
      owner_id: '',
      health: '',
      fingerprint: '',
      toggleable: false,
      global: false,
    })
    row.version = p.version || row.version
    row.health = p.health || row.health
    row.fingerprint = p.fingerprint || row.fingerprint
  })
  return Object.keys(byName).map(function (k) { return byName[k] })
}