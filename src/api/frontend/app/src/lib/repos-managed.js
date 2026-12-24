
export function isRepoManaged(repo) {
  if (!repo) return false
  if (repo.in_managed !== undefined) return repo.in_managed === true
  if (repo.is_joined === true) return true
  return repo.is_hosted === true
}
