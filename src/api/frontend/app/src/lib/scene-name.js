// 场景名称阶梯命名（纯函数，便于单测）：通用开发 → 通用开发（副本）→ 通用开发（副本 2）…
// suffix/suffixN 由调用方从语言包注入（zh/en）；limit 只由调用方传入（上限口径唯一真源在
// SceneMarket.vue 的 APPLY_NAME_SUFFIX_LIMIT，此处不再内置兜底数字，防两处口径漂移）。
// 超限返回 ''（不返回已占用的名字）；未传 limit 时不设上限（循环至必然空位，names 有限必收敛）。
export function nextSceneName(base, names, opts) {
  opts = opts || {}
  var b = (base || '').trim()
  if (!b) return ''
  var suffix = opts.suffix || ' (copy)'
  var suffixN = opts.suffixN || ' (copy {n})'
  var limit = opts.limit
  var list = names || []
  var taken = function (n) {
    return list.indexOf(n) >= 0
  }
  if (!taken(b)) return b
  for (var i = 1; limit === undefined || i <= limit; i++) {
    var cand = b + (i === 1 ? suffix : suffixN.replace('{n}', i))
    if (!taken(cand)) return cand
  }
  return ''
}