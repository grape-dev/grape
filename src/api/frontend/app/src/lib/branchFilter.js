// Issue #4372：分支选择框的前缀过滤（忽略大小写）。
// Issue #5137：搜索框实际给人用，前缀过滤导致「输中间一截永远搜不到」，追加按包含匹配的
// filterBranchesByKeyword 作为视图用实现；前缀函数保留给仍有前缀语义的调用方与测试。
// 分支列表由 loadBranches 一次性加载，这里只做本地纯函数过滤，不触达后端。

/** 归一化输入：去除首尾空白并转小写，空值归一为空串。 */
function normalize(value) {
  return String(value === null || value === undefined ? '' : value)
    .trim()
    .toLowerCase()
}

/**
 * 按前缀过滤分支列表（忽略大小写）。
 * - keyword 为空 → 返回全部（保持原顺序）；
 * - 分支名以 keyword 开头即命中（忽略大小写）；
 * - 坏数据（非数组/缺 name）跳过，不抛错。
 */
export function filterBranchesByPrefix(list, keyword) {
  const items = Array.isArray(list) ? list : []
  const prefix = normalize(keyword)
  if (!prefix) return items.slice()
  return items.filter((br) => {
    const name = br && br.name !== undefined && br.name !== null ? String(br.name) : ''
    return normalize(name).startsWith(prefix)
  })
}

/**
 * 按「名称包含」过滤分支列表（忽略大小写）。
 * - keyword 为空 → 返回全部（保持原顺序）；
 * - 分支名包含 keyword 即命中（忽略大小写、裁剪首尾空白）；
 * - 坏数据（非数组/缺 name）跳过，不抛错。
 *
 * 与 filterBranchesByPrefix 的差异：搜索框是给人手输的关键字，用包含匹配才符合
 * 「搜一截就出来」的预期（前缀匹配时输入 acp 搜不到 weekly-codearts-acp）。
 */
export function filterBranchesByKeyword(list, keyword) {
  const items = Array.isArray(list) ? list : []
  const q = normalize(keyword)
  if (!q) return items.slice()
  return items.filter((br) => {
    const name = br && br.name !== undefined && br.name !== null ? String(br.name) : ''
    return normalize(name).includes(q)
  })
}

/**
 * 对账选中值：选中项不在当前可见列表中时回退首个可见项，列表为空则清空。
 * - 仅用于「所见即所提交」：过滤/加载导致选项集变化后，避免提交被隐藏的旧值。
 */
export function reconcileBranchSelection(selected, list) {
  const items = Array.isArray(list) ? list : []
  const names = items
    .map((br) => (br && br.name !== undefined && br.name !== null ? String(br.name) : ''))
    .filter((name) => name !== '')
  const current = selected === null || selected === undefined ? '' : String(selected)
  if (current && names.indexOf(current) !== -1) return current
  return names.length ? names[0] : ''
}
