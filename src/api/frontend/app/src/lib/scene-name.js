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