/*
 * 托管确认框展示仓库全名（Issue #4232 源码级回归断言）
 *
 * 需求：
 *   - 点击「托管」的确认弹窗正文必须写明目标仓库的 owner/repo 全名；
 *   - 中英文案都要带 {{repo}} 占位符，避免多卡片浏览时点错仓库。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const REPOS_VUE = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/ReposView.vue'), 'utf8');
const ZH = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/zh/repos.json'), 'utf8');
const EN = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/en/repos.json'), 'utf8');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('中英文案都带 {{repo}} 占位符', function () {
  assert.ok(/"confirm": "确认将仓库 \{\{repo\}\} 添加到托管列表？"/.test(ZH),
    '中文 confirm 必须含 {{repo}} 并写明仓库名');
  assert.ok(/"confirm": "[^"]*\{\{repo\}\}[^"]*"/.test(EN),
    '英文 confirm 必须含 {{repo}} 占位符');
});

check('托管确认弹窗传入仓库全名', function () {
  assert.ok(/const fullName = r\.full_name/.test(REPOS_VUE),
    '托管入口应已派生 full_name');
  const hits = REPOS_VUE.match(/t\('repos\.host\.confirm', \{ repo: fullName \}\)/g) || [];
  assert.ok(hits.length >= 2,
    '两处确认弹窗（详情页与列表页）都必须传 { repo: fullName }，实际命中 ' + hits.length);
  assert.ok(!/t\('repos\.host\.confirm'\)/.test(REPOS_VUE),
    '不允许残留不带仓库名的调用');
});

console.log('\nIssue #4232: ' + passed + ' 组断言通过');