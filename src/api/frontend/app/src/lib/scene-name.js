// 场景名称阶梯命名（纯函数，便于单测）：通用开发 → 通用开发（副本）→ 通用开发（副本 2）…
// suffix/suffixN 由调用方从语言包注入（zh/en），limit 用调用方常量；超限返回 ''（不返回已占用的名字）。
export function nextSceneName(base, names, opts) {
  opts = opts || {}
  var b = (base || '').trim()
  if (!b) return ''
  var suffix = opts.suffix || ' (copy)'
  var suffixN = opts.suffixN || ' (copy {n})'
  var limit = opts.limit || 20
  var list = names || []
  var taken = function (n) {
    return list.indexOf(n) >= 0
  }
  if (!taken(b)) return b
  for (var i = 1; i <= limit; i++) {
    var cand = b + (i === 1 ? suffix : suffixN.replace('{n}', i))
    if (!taken(cand)) return cand
  }
  return ''
}