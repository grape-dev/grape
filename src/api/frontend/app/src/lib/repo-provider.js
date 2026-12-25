// 从 repo_key 前缀取平台——别再写「非 github 即 gitcode」的二分。
//
// 背景（2026-11-14 实锤）：托管的 provider 判定原先是
//   github: → 'github'，gitcode: → 'gitcode'，其它 → ''（空）
// gitee 仓库因此不带 provider 进 /repos/host，后端退到「按 token 可用性兜底」
// 挑到 github，用 GitHub token 去查 gitee 仓库 → 上游 404「明明我是管理员却托管失败」。
export function providerFromRepoKey(repoKey) {
  const rk = String(repoKey || '')
  const i = rk.indexOf(':')
  if (i <= 0) return ''
  const p = rk.slice(0, i)
  const rest = rk.slice(i + 1)
  // provider key 只允许 [a-z0-9_-]；且后半必须是 owner/repo（不能像 URL 那样带 //）
  if (!/^[a-z][a-z0-9_-]*$/.test(p)) return ''
  if (!rest || rest.indexOf('/') <= 0 || rest.indexOf('//') >= 0) return ''
  return p
}

// 由建仓/派生响应拼 repo_key：provider 优先，其次响应自带 repo_key，最后前缀不猜（空串）。
// 原实现 `provider === 'github' ? 'github:' : 'gitcode:'` 把 gitee/gitlab 建出来的仓库
// 都标成 gitcode（2026-11-14 实锤同款二分支），后续托管/探活全打错平台。
export function repoKeyOf(row) {
  const r = row || {}
  // 兼容 camelCase 快照（currentRepo() 返回 {repoKey, fullName, owner, name}，
  // 不是后端行的 {repo_key, full_name}）。只认 snake_case 会让老会话/未回写
  // repoKey 的调用方拿到空仓库键（Issue #5993 QA Required）。
  const rawKey = r.repo_key || r.repoKey || ''
  if (rawKey) return rawKey
  // currentRepo 历史快照是 camelCase（{fullName,...}）且早于多平台支持，
  // 那时只可能是 gitcode——恢复旧实现的 gitcode 兜底；snake_case 的后端
  // 建仓响应仍不猜平台（无 provider 线索返回空串，见 test_repo_provider）。
  const legacyCamel = r.fullName !== undefined && r.full_name === undefined
  const provider = providerFromRepoKey(rawKey) || String(r.provider || '')
    || (legacyCamel ? 'gitcode' : '')
  const full = String(r.full_name || r.fullName || '')
  if (!provider || !full) return ''
  return provider + ':' + full
}

// 可一键创建的平台 = 服务端 /auth/platform-links 的 providers（关系 ∪ PAT 口径）
// ∪ 已加载仓库的 repo_key 前缀；tags 用调用方传入的取名函数（platformLabel）。
// order 可选：给定平台固定优先级时按其排序（同旧口径），缺省保持来源顺序。
export function platformChoices(providers, repos, labelOf, order) {
  const seen = []
  const push = (k) => {
    const p = String(k || '')
    if (p && seen.indexOf(p) < 0) seen.push(p)
  }
  ;(providers || []).forEach(push)
  ;(repos || []).forEach((r) => push(providerFromRepoKey((r && r.repo_key) || '')))
  if (Array.isArray(order)) {
    const rank = (k) => {
      const i = order.indexOf(k)
      return i < 0 ? Number.MAX_SAFE_INTEGER : i
    }
    seen.sort((a, b) => rank(a) - rank(b) || a.localeCompare(b))
  }
  return seen.map((k) => ({ key: k, name: (labelOf && labelOf(k)) || k }))
}

// 新建项目弹窗的可建仓平台（Issue #6004）：只来自服务端
// /auth/platform-links.providers（身份绑定 ∪ PAT 可用，已与仓库列表解耦），
// 使「已绑定但 0 仓库」的平台也能被选中建首仓。复用 platformChoices 的
// 去重/取名逻辑，仅额外传入平台固定优先级。
export function createPlatformChoices(providers, labelOf, order) {
  return platformChoices(providers, [], labelOf, order)
}
