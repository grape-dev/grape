/* Issue #4962：仓库名称搜索的唯一匹配实现。
 *
 * 侧边栏「仓库」下拉（shell/js/app.js）、工作台「关联仓库」下拉（views/DashboardView.vue）
 * 与服务端 ?q=（domains/mgmt/routes/repos.py::_filter_by_query）此前是三份不同实现
 * （分别匹配 name+full_name / full_name+repo_key / full_name+name），于是同一个关键词在
 * 三个入口的结果不一致（例：搜 "gitcode:" 只有侧边栏能命中）。这里收口成一份：
 *
 *   规则：大小写不敏感、去首尾空白；name / full_name / repo_key 任一命中即算匹配
 *        （repo_key = <provider>:<owner>/<repo>，所以 provider 前缀也能搜）。
 *
 * 用法（与 platform-icons.js 的 window.platformHost 同一先例：classic script 暴露到 window，
 * Vue 视图在运行时按 typeof 守卫调用）：
 *   window.grapeRepoMatchesQuery(repo, q)
 * node 用例（tests/js/test_issue_4962_repo_search.js）直接 require 本文件取同一个函数。
 */
(function (root) {
  var FIELDS = ['name', 'full_name', 'repo_name', 'fullName', 'repo_key', 'repoKey'];

  function repoMatchesQuery(repo, q) {
    var needle = String(q == null ? '' : q).trim().toLowerCase();
    if (!needle) return true;
    if (!repo) return false;
    for (var i = 0; i < FIELDS.length; i++) {
      var v = repo[FIELDS[i]];
      if (v === null || v === undefined || v === '') continue;
      if (String(v).toLowerCase().indexOf(needle) >= 0) return true;
    }
    return false;
  }

  root.grapeRepoMatchesQuery = repoMatchesQuery;
  if (typeof module !== 'undefined' && module.exports) module.exports = repoMatchesQuery;
})(typeof window !== 'undefined' ? window : globalThis);