import { splitRepoProvider } from './repo-key.js'

export function repoKeyOf(repo) {
  if (!repo) return ''
  return String(repo.repoKey || repo.repo_key || repo.fullName || '')
}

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

export function repoLabel(rk, platformLabel) {
  const { provider, bare } = splitRepoProvider(rk)
  if (!bare) return '—'
  if (!provider) return bare
  const name = (typeof platformLabel === 'function' && platformLabel(provider)) || provider
  return name + ' · ' + bare
}

export function resolveViewMode(saved, savedRepo, curRepo) {
  if (saved !== 'mine' && saved !== 'repo_all') return 'mine'
  if (saved === 'repo_all' && curRepo && (!savedRepo || !sameRepo(savedRepo, curRepo))) return 'mine'
  return saved
}
