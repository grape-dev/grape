/*
 * Issue #187 — 工作台切 tab 记忆上次选择的仓库（源码级断言）
 *
 * 迁移说明：原测试沙箱执行 legacy repos.js；仓库选择与恢复在 app.js（Issue #82 语义）。
 *   1. 已有 currentRepo 时不覆写（刷新/切 tab 保持用户选择，不跳回列表首位）
 *   2. 仅当没有选中仓库时默认选 managedRepos[0]
 *   3. 无托管仓库时清空 sessionStorage.currentRepo（不留脏值）
 *   4. 选择结果写入 sessionStorage（页签级隔离）
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const APP = fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/js/app.js'), 'utf8');

function fnBody(src, name) {
  const i = src.indexOf('  function ' + name + '(') >= 0 ? src.indexOf('  function ' + name + '(') : src.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('未找到 ' + name);
  let d = 0,
    started = false;
  for (let j = i; j < src.length; j++) {
    if (src[j] === '{') {
      d++;
      started = true;
    } else if (src[j] === '}') {
      d--;
      if (started && d === 0) return src.slice(i, j + 1);
    }
  }
  throw new Error(name + ' 括号不闭合');
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

function blockAt(src, start) {
  let d = 0,
    started = false;
  for (let j = start; j < src.length; j++) {
    if (src[j] === '{') {
      d++;
      started = true;
    } else if (src[j] === '}') {
      d--;
      if (started && d === 0) return src.slice(start, j + 1);
    }
  }
  throw new Error('括号不闭合');
}

const REGION = fnBody(APP, 'renderReposFromData');

check('仅在无选中仓库时才默认首选', function () {
  assert.ok(/if \(!current\) \{/.test(REGION), '应有 !current 守卫');
  assert.ok(/_pickDefaultRepo\(managedRepos\)/.test(REGION), '无选中时按统一排序取首个托管仓库');
});

check('有选中仓库不覆写（保持用户选择）', function () {
  let i = -1,
    guard = null;
  while ((i = REGION.indexOf('if (!current) {', i + 1)) >= 0) {
    const block = blockAt(REGION, i);
    if (/_applyDefaultRepo\(_pickDefaultRepo\(managedRepos\)\)/.test(block)) {
      guard = block;
      break;
    }
  }
  assert.ok(guard, '仅在守卫内用统一排序选择器选中默认仓库');
  const ai = APP.indexOf('function _applyDefaultRepo(');
  assert.ok(ai > 0, '应存在统一的 _applyDefaultRepo');
  assert.ok(/_applyRepoState\(/.test(APP.slice(ai, ai + 600)), '统一实现复用唯一上下文入口 _applyRepoState 写 currentRepo');
  assert.ok(/Issue #82/.test(REGION), '应保留 Issue #82 决策注释（不覆写用户选择）');
});

check('无托管仓库清脏值', function () {
  assert.ok(/sessionStorage\.removeItem\('currentRepo'\)/.test(REGION), '无仓库应移除 currentRepo');
});

check('选择结果写 sessionStorage（页签级）', function () {
  assert.ok(/sessionStorage\.setItem\('currentRepo'/.test(APP), '应写 sessionStorage');
  assert.ok(/function currentRepo\(/.test(APP), '应有 currentRepo 读取函数');
});

console.log('\n#187 全部通过 (' + passed + '/4)');