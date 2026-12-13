// 列表展示次序在数据载入时固化，点击星标只改状态不改位置。
//
// 若比较器直接读行上的 is_favorite，点击后该行立即跳到关注组首位，
// 点击位置上的卡片随之换成别的仓库；用户继续点击时命中的已是下一行，
// 表现为从列表首条起依次打星（Issue #6477）。
function snapshotOf(repo) {
  return { favorite: !!repo.is_favorite, at: repo.favorite_at || '' }
}

export function captureFavoriteOrder(repos, identity) {
  const order = {}
  for (const repo of repos || []) {
    const key = identity(repo)
    if (!key) continue
    order[key] = snapshotOf(repo)
  }
  return order
}

function favoriteOf(repo, favoriteOrder, identity) {
  const key = identity(repo)
  const snap = key && favoriteOrder ? favoriteOrder[key] : null
  return snap || snapshotOf(repo)
}

export function compareReposForDisplay(a, b, favoriteOrder, identity) {
  const fa = favoriteOf(a, favoriteOrder, identity)
  const fb = favoriteOf(b, favoriteOrder, identity)
  if (fa.favorite !== fb.favorite) return fa.favorite ? -1 : 1
  if (fa.favorite && fb.favorite && fa.at !== fb.at) return fa.at < fb.at ? 1 : -1
  const pa = a.is_hosted ? 2 : a.is_joined ? 1 : 0
  const pb = b.is_hosted ? 2 : b.is_joined ? 1 : 0
  if (pa !== pb) return pb - pa
  const ca = a.created_at || ''
  const cb = b.created_at || ''
  if (ca && cb && ca !== cb) return ca < cb ? 1 : -1
  if (ca && !cb) return -1
  if (!ca && cb) return 1
  return (a.full_name || '').localeCompare(b.full_name || '')
}
