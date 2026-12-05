/*
 * Issue #6092 C — scene-market 仓库场景作用域（源码级断言）
 *
 * Seam：后端仅对 scope=repo 且解析出 repo_key 的已应用场景产出 health；
 * scene-market 必须真正请求/展示 repo 场景，否则全离线徽标永远到不了卡片。
 *
 * 锁：
 *   1. 模板存在「仓库场景」作用域入口（setMarketScope('repo')）
 *   2. loadList 由 activeScope 决定 scope=，repo 作用域附带 repo 参数
 *   3. 精选请求只在 official 作用域发起
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/SceneMarket.vue'), 'utf8');
const TPL = VIEW.slice(0, VIEW.indexOf('<script'));

function loadListBody() {
  const start = VIEW.indexOf('function loadList()');
  assert.ok(start >= 0, '应存在 loadList');
  const end = VIEW.indexOf('\nfunction stale()', start);
  return VIEW.slice(start, end > start ? end : start + 1600);
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('模板有仓库场景作用域入口', function () {
  assert.ok(/setMarketScope\('repo'\)/.test(TPL), '应有切换到 repo 作用域的入口');
  assert.ok(/scene_scope_repo/.test(TPL), '应有仓库场景作用域文案 key');
});

check('loadList 用 activeScope 决定 scope 并透传 repo', function () {
  const body = loadListBody();
  assert.ok(/activeScope\.value/.test(body), 'loadList 应读取 activeScope');
  assert.ok(/'&scope='\s*\+\s*scope/.test(body) || /'&scope=' \+/.test(body),
    'loadList 应拼接 scope=<activeScope>');
  assert.ok(/'&repo='\s*\+\s*encodeURIComponent\(repo\)/.test(body),
    'repo 作用域应附带 repo 参数');
  assert.ok(!/'&scope=official'/.test(body), 'loadList 不应再硬编码 scope=official');
});

check('精选请求只在 official 作用域发起', function () {
  const start = VIEW.indexOf('function loadFeatured()');
  assert.ok(start >= 0, '应存在 loadFeatured');
  const end = VIEW.indexOf('\nfunction loadCategories()', start);
  const body = VIEW.slice(start, end > start ? end : start + 800);
  assert.ok(/activeScope\.value !== 'official'/.test(body), '非 official 应跳过精选请求');
});

check('stale 守卫随作用域切换', function () {
  assert.ok(/scene-market:' \+ activeScope\.value/.test(VIEW), 'stale 应按 activeScope 判定');
});

console.log('\n#6092 scene-market repo scope 全部通过 (' + passed + '/4)');