/**
 * 「这个仓库是否已被托管」的唯一判定（Issue #7037 CS1-14）。
 *
 * 为什么收在一处
 * --------------
 * 同一个问题原先在三个地方各写一份，而且兜底口径还不一致：
 *   - ReposView.vue（卡片主结论）
 *   - repo-order.js（列表排序落位）
 *   - DashboardView.vue（顶部「托管凭据未补全」提示）
 * 其中排序那份只认 is_hosted，卡片与工作台认 is_joined || is_hosted。于是「老接口
 * 没有 in_managed 字段」的响应里，卡片说已托管、排序按未托管落位——正好是这一单
 * 声称要统一的「排序与主结论一致」。
 *
 * 口径
 * ----
 * in_managed 是**托管行是否存在**（权威）。缺这个字段的老接口按 is_joined 兜底，
 * 再退 is_hosted（改革前 is_hosted 就是托管存在性）。
 *
 * 注意 is_hosted 现在是「三项凭据齐备」，半截托管仓为 false，直接拿它判存在性会
 * 把待修复的仓显示成「未托管」。
 */

/**
 * @param {object|null|undefined} repo 列表接口的一行
 * @returns {boolean} 该行是否已托管
 */
export function isRepoManaged(repo) {
  if (!repo) return false
  if (repo.in_managed !== undefined) return repo.in_managed === true
  // 老接口（无 in_managed）：is_joined 是「用户已加入/已关联」，再退 is_hosted。
  if (repo.is_joined === true) return true
  return repo.is_hosted === true
}
