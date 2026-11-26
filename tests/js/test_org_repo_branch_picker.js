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

check('每个已选仓库渲染分支下拉', function () {
  assert.ok(/v-if="bindRepoSelected\.includes\(r\.repo_key\)"/.test(ORGS),
    '分支选择应只对已勾选仓库展示');
  assert.ok(/v-model="bindRepoBranches\[r\.repo_key\]"/.test(ORGS),
    '分支下拉必须绑定该仓库的选中分支');
  assert.ok(/picker_branch_placeholder/.test(ORGS), '缺少分支占位提示');
});

console.log('\n' + passed + ' checks passed');