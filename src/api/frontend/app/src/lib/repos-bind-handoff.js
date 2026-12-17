// 「重新绑定这个仓」跨视图交接（Issue #6677 / CS5-16）。
//
// 详情页点「重新绑定」→ 切到项目列表 → 列表按 repo_key 打开补绑弹窗。此前用
// `window._reposOpenBind` 做跨视图传值（全局可变状态、键名各写一份）；现在收成
// sessionStorage + 本模块的读写函数，键名只有一个来源。
//
// 为什么用 sessionStorage 而不是路由参数：列表页的补绑弹窗要等行数据到齐
// （owner/name/健康口径）才打开，路由参数会在数据未到时触发第二次弹窗；sessionStorage
// 是「一次性交接」，消费即清空，天然不回放。
export const REPOS_BIND_KEY = 'grape.repos.bind'

//: 交接一个待打开的 repo_key（空值忽略，不覆盖已有交接）
export function stashReposBind(repoKey) {
  const rk = String(repoKey || '').trim()
  if (!rk) return
  try {
    sessionStorage.setItem(REPOS_BIND_KEY, rk)
  } catch (e) {
    /* 隐私模式/配额满：交接失败不影响导航 */
  }
}

//: 取出并清空待打开的 repo_key（无交接返回空串）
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

//: 「跳到设置页的仓库接入」交接（Issue #7037，复审 CS1-14）：两处入口原本各自拼装
//: 同一份 state 并写 sessionStorage，一处补字段另一处就会漏。state 形状与键名只留这里。
export const CURRENT_REPO_KEY = 'currentRepo'

//: 交接「当前仓库」给设置页（owner/name 缺失时忽略；写不进去也不影响调用方导航）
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
    /* 隐私模式/配额满：交接失败不影响导航 */
  }
}

//: 读取当前交接的仓库（无交接返回 null）
export function readCurrentRepo() {
  try {
    return JSON.parse(sessionStorage.getItem(CURRENT_REPO_KEY) || 'null')
  } catch (e) {
    return null
  }
}
