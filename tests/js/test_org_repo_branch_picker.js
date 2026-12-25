/*
 * 组织关联仓库分析分支选择（源码级回归断言）
 *
 * 需求：
 *   - 关联仓库时可选择分析分支，默认 main，其次 dev；
 *   - 两者都不存在时必须由用户选择，未选择不能提交；
 *   - 批量关联时把每个仓库的分支一起提交。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ORGS = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/Organizations.vue'), 'utf8');
const LAZY = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/components/ui/AGLazySelect.vue'), 'utf8');

function funcBody(name) {
  const start = ORGS.indexOf('function ' + name + '(');
  assert.ok(start >= 0, '缺少函数 ' + name);
  const rest = ORGS.slice(start + 1);
  const next = rest.search(/\n(?:function |watch\(|onMounted|onUnmounted|let |const )/);
  return next >= 0 ? rest.slice(0, next) : rest;
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('关联弹窗有分支选择状态与加载函数', function () {
  assert.ok(/const bindRepoBranches = ref\(\{\}\)/.test(ORGS), '缺少 bindRepoBranches');
  assert.ok(/const bindRepoBranchOptions = ref\(\{\}\)/.test(ORGS), '缺少分支选项状态');
  assert.ok(/const bindRepoBranchLoading = ref\(\{\}\)/.test(ORGS), '缺少加载状态');
  const body = funcBody('loadBindRepoBranches');
  assert.ok(/\/scenes\/branches\//.test(body), '必须调用分支列表 API');
  assert.ok(/names\.includes\('main'\)/.test(body), '默认应优先 main');
  assert.ok(/names\.includes\('dev'\)/.test(body), '没有 main 时应默认 dev');
  assert.ok(/picker_branch_none/.test(body), '无分支时应提示并禁止关联');
});

check('未选分支不能提交，批量请求携带 branches', function () {
  assert.ok(/const bindRepoSelectionReady = computed/.test(ORGS), '缺少提交就绪计算');
  assert.ok(/:disabled="bindRepoSubmitting \|\| !bindRepoSelectionReady"/.test(ORGS),
    '关联按钮必须在分支未就绪时禁用');
  const body = funcBody('submitBindRepos');
  assert.ok(/picker_branch_required/.test(body), '缺分支时应提示用户选择');
  assert.ok(/repo_keys: keys,/.test(body) && /branches,/.test(body),
    '批量提交必须同时携带 repo_keys 与 branches');
});

check('每个仓库默认展示分支下拉，点击后才查询分支', function () {
  assert.ok(!/v-if="bindRepoSelected\.includes\(r\.repo_key\)"\s+class="org-bind__branch"/.test(ORGS),
    '分支下拉不应在勾选后才出现');
  const body = funcBody('setBindRepoBranch');
  assert.ok(/bindRepoSelected\.value\.concat\(key\)/.test(body),
    '选择分支后应自动勾选该仓库');
  assert.ok(/@open="loadBindRepoBranches\(r\.repo_key\)"/.test(ORGS),
    '分支列表应在用户点开下拉时才查询');
});

check('已关联仓库列表可切换分支并自动重分析', function () {
  assert.ok(/const linkedBranchOptions = ref\(\{\}\)/.test(ORGS), '缺少已关联分支选项状态');
  assert.ok(!/forEach\(loadLinkedBranchOptions\)/.test(ORGS),
    '打开详情时不应预取所有仓库分支');
  assert.ok(/@open="loadLinkedBranchOptions\(repo\)"/.test(ORGS),
    '分支列表应在用户点开下拉时才查询');
  const loadBody = funcBody('loadLinkedBranchOptions');
  assert.ok(/\/scenes\/branches\//.test(loadBody), '已关联仓库需加载分支列表');
  const body = funcBody('changeLinkedRepoBranch');
  assert.ok(/G\.API\.put\(/.test(body), '切换分支必须调用 PUT 接口');
  assert.ok(/\/branch'/.test(body), 'PUT 目标必须是 branch 接口');
  assert.ok(/branch === old/.test(body), '分支未变化时不应重复触发分析');
  assert.ok(/analysis_triggered/.test(body), '需按后端结果提示是否已触发分析');
  assert.ok(/setTimeout\(loadRepoMap/.test(body), '切换分支后应刷新仓库地图');
});

check('懒加载下拉：默认显示触发器，打开后才请求选项', function () {
  assert.ok(/emit\('open'\)/.test(LAZY), '下拉打开时必须通知父组件加载');
  assert.ok(/<Teleport to="body">/.test(LAZY), '菜单需 Teleport 避免被滚动容器裁切');
  assert.ok(/v-if="open"/.test(LAZY) && /v-for="\(opt, idx\) in options"/.test(LAZY),
    '选项加载完成后菜单应原位刷新');
  assert.ok(/v-if="loading"/.test(LAZY), '加载中应有占位提示');
});

check('分支列表截断会在 UI 明示，且懒加载下拉支持键盘', function () {
  const bindLoad = funcBody('loadBindRepoBranches');
  const linkedLoad = funcBody('loadLinkedBranchOptions');
  assert.ok(/d && d\.truncated/.test(bindLoad), '关联弹窗应消费 truncated');
  assert.ok(/d && d\.truncated/.test(linkedLoad), '已关联列表应消费 truncated');
  assert.ok(ORGS.includes('organizations.workbench.repos.picker_branch_truncated'),
    '缺少截断提示 i18n key');
  assert.ok(/@keydown\.down\.prevent="moveActive\(1\)"/.test(LAZY),
    '下拉应支持上下键');
  assert.ok(/@keydown\.enter\.prevent="onEnter"/.test(LAZY),
    '下拉应支持 Enter 选择');
  assert.ok(/aria-activedescendant/.test(LAZY), '缺少 aria-activedescendant');
});

check('已关联仓库下拉受权限/加载/切换态保护', function () {
  assert.ok(/v-if="canManageRepos"/.test(ORGS), '仅管理员可见分支下拉');
  assert.ok(/linkedBranchUpdating\[repo\.repo_key\]/.test(ORGS), '切换中应禁用下拉');
  assert.ok(/linkedBranchError\[repo\.repo_key\]/.test(ORGS), '分支加载失败需提示');
  for (const key of ['branch_loading', 'branch_switching', 'branch_change_success',
                     'branch_change_pending', 'branch_change_failed']) {
    assert.ok(ORGS.includes('organizations.workbench.repos.' + key),
      '缺少 i18n key ' + key);
  }
});

console.log('\n' + passed + ' checks passed');
