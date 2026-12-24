export const REPOS_BIND_KEY = 'grape.repos.bind'

export function stashReposBind(repoKey) {
  const rk = String(repoKey || '').trim()
  if (!rk) return
  try {
    sessionStorage.setItem(REPOS_BIND_KEY, rk)
  } catch (e) {
  }
}

export function consumeReposBind() {
  let rk = ''
  try {
    rk = String(sessionStorage.getItem(REPOS_BIND_KEY) || '')
    if (rk) sessionStorage.removeItem(REPOS_BIND_KEY)
  } catch (e) {
    return ''
  }
  return rk
}

export const CURRENT_REPO_KEY = 'currentRepo'

export function stashCurrentRepo(repo) {
  if (!repo) return
  const owner = String(repo.owner || '')
  const name = String(repo.name || '')
  if (!owner || !name) return
  const state = {
    fullName: owner + '/' + name,
    owner: owner,
    name: name,
    repoKey: String(repo.repo_key || repo.repoKey || ''),
  }
  try {
    sessionStorage.setItem(CURRENT_REPO_KEY, JSON.stringify(state))
  } catch (e) {
  }
}

export function readCurrentRepo() {
  try {
    return JSON.parse(sessionStorage.getItem(CURRENT_REPO_KEY) || 'null')
  } catch (e) {
    return null
  }
}
