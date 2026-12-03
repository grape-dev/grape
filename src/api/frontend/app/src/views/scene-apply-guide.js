// Issue #5515：场景应用后的凭据/缺件引导分组（纯函数，无副作用）。
//
// apply 响应三份清单：
// - credential_required：已安装但凭据未配置（[{plugin, display_name, missing_fields, required_fields}]）
// - missing_plugins：节点声明但未安装（[{name, display_name, scope, market_id, market_status}]）
// - cleared_plugins：跨仓应用时被剥离的个人插件（[{node_id, plugin, owner}]）
//
// buildGuide 负责去重与分组：同一插件既缺凭据又未安装时只归入「未安装」，
// 其凭据字段作为次要提示挂在 missing 条目上；三者皆空时 empty=true。

function asArray(value) {
  return Array.isArray(value) ? value : []
}

function pluginName(item) {
  if (!item || typeof item !== 'object') return ''
  const raw = item.name || item.plugin || ''
  return String(raw).trim()
}

function displayName(item, fallback) {
  if (item && typeof item === 'object') {
    const v = item.display_name || item.displayName
    if (v) return String(v)
  }
  return fallback
}

function normalizeMissing(item) {
  const name = pluginName(item)
  return {
    name: name,
    display_name: displayName(item, name),
    scope: item.scope || '',
    market_id: item.market_id === undefined ? null : item.market_id,
    market_status: item.market_status === 'listed' ? 'listed' : 'unknown',
  }
}

function normalizeCredential(item) {
  const name = pluginName(item)
  return {
    plugin: name,
    display_name: displayName(item, name),
    missing_fields: asArray(item && item.missing_fields),
    required_fields: asArray(item && item.required_fields),
  }
}

export function buildGuide(payload) {
  const src = payload && typeof payload === 'object' ? payload : {}
  const credential = []
  const missing = []
  const cleared = []
  const missingByName = {}
  const credentialByName = {}
  const clearedByName = {}

  asArray(src.missing_plugins).forEach(function (item) {
    const name = pluginName(item)
    if (!name || missingByName[name]) return
    const entry = normalizeMissing(item)
    missingByName[name] = entry
    missing.push(entry)
  })

  asArray(src.credential_required).forEach(function (item) {
    const name = pluginName(item)
    if (!name || credentialByName[name]) return
    const entry = normalizeCredential(item)
    credentialByName[name] = entry
    if (missingByName[name]) {
      // 同插件已归入「未安装」，保留凭据字段作为次要提示，不重复列在「缺凭据」。
      missingByName[name].credential = entry
      return
    }
    credential.push(entry)
  })

  asArray(src.cleared_plugins).forEach(function (item) {
    const name = pluginName(item)
    if (!name || clearedByName[name]) return
    const entry = {
      name: name,
      display_name: displayName(item, name),
      node_id: (item && item.node_id) || '',
    }
    clearedByName[name] = entry
    cleared.push(entry)
  })

  return {
    credential: credential,
    missing: missing,
    cleared: cleared,
    empty: credential.length === 0 && missing.length === 0 && cleared.length === 0,
  }
}

export default buildGuide
