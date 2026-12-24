
function normalize(value) {
  return String(value === null || value === undefined ? '' : value)
    .trim()
    .toLowerCase()
}

export function filterBranchesByPrefix(list, keyword) {
  const items = Array.isArray(list) ? list : []
  const prefix = normalize(keyword)
  if (!prefix) return items.slice()
  return items.filter((br) => {
    const name = br && br.name !== undefined && br.name !== null ? String(br.name) : ''
    return normalize(name).startsWith(prefix)
  })
}

export function filterBranchesByKeyword(list, keyword) {
  const items = Array.isArray(list) ? list : []
  const q = normalize(keyword)
  if (!q) return items.slice()
  return items.filter((br) => {
    const name = br && br.name !== undefined && br.name !== null ? String(br.name) : ''
    return normalize(name).includes(q)
  })
}

export function reconcileBranchSelection(selected, list) {
  const items = Array.isArray(list) ? list : []
  const names = items
    .map((br) => (br && br.name !== undefined && br.name !== null ? String(br.name) : ''))
    .filter((name) => name !== '')
  const current = selected === null || selected === undefined ? '' : String(selected)
  if (current && names.indexOf(current) !== -1) return current
  return names.length ? names[0] : ''
}
