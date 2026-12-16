// Issue #6879：需求中心「按当前仓库收敛」的唯一入口。
//
// 仓库是列表 / 看板 / 派发查询的硬边界：一张卡片属于哪个仓库，决定它能否进入
// 当前视图。收敛只在此实现，视图侧不得再手写 filter/find 判仓——多份副本会
// 在比较口径上漂移（大小写、平台前缀），跨仓串用就是从这种漂移里漏出来的。
import { splitRepoProvider } from './repo-key.js'

// repo 对象 → repo_key。优先平台前缀键（能区分同名跨平台仓），其次裸全名。
export function repoKeyOf(repo) {
  if (!repo) return ''
  return String(repo.repoKey || repo.repo_key || repo.fullName || '')
}

// 两端都带平台前缀时，前缀不同即不同仓（gitcode:o/r ≠ github:o/r）。
// 任一端无前缀（旧快照 / 裸 fullName）无法区分平台，只能退回裸名比较。
export function sameRepo(a, b) {
  const x = splitRepoProvider(a)
  const y = splitRepoProvider(b)
  if (!x.bare || !y.bare) return false
  if (!x.provider || !y.provider) return x.bare.toLowerCase() === y.bare.toLowerCase()
  return (
    x.provider.toLowerCase() === y.provider.toLowerCase() &&
    x.bare.toLowerCase() === y.bare.toLowerCase()
  )
}

// 卡片是否属于该仓库。缺仓库键的行不判定归属（放行），由查询侧按仓库取数保证。
export function taskInRepo(task, repoKey) {
  const cur = String(repoKey || '')
  if (!cur) return true
  const tkRepo = String((task && task.repo_key) || '')
  if (!tkRepo) return true
  return sameRepo(tkRepo, cur)
}

export function scopeTasks(items, repoKey) {
  const arr = items || []
  const cur = String(repoKey || '')
  if (!cur) return arr.slice()
  return arr.filter((task) => taskInRepo(task, cur))
}

// 卡片 / 列表 / 详情展示的仓库名：带平台标识，同名跨平台仓仍能区分。
// platformLabel 由壳注入（平台目录驱动），缺失时回退 provider 原名。
export function repoLabel(rk, platformLabel) {
  const { provider, bare } = splitRepoProvider(rk)
  if (!bare) return '—'
  if (!provider) return bare
  const name = (typeof platformLabel === 'function' && platformLabel(provider)) || provider
  return name + ' · ' + bare
}

// 「我的需求 / 仓库全部」的读取口径：仓库全部只对记录归属的同一仓库生效。
// 旧会话没有归属记录（savedRepo 为空）时同样按当前仓库默认范围处理。
export function resolveViewMode(saved, savedRepo, curRepo) {
  if (saved !== 'mine' && saved !== 'repo_all') return 'mine'
  if (saved === 'repo_all' && curRepo && (!savedRepo || !sameRepo(savedRepo, curRepo))) return 'mine'
  return saved
}
