/*
 * Issue #5068 — 失败卡片按 retryable 展示「重新派发」引导，旧事件降级原文案（源码级断言）
 *
 *   1. 读取 failure_info.retryable：true → 可重试提示 + 重新派发按钮文案
 *   2. retryable=false → 需人工介入提示
 *   3. 缺 retryable 字段（旧事件）不追加提示，保持 fail_legacy_hint 降级
 *   4. zh/en locale 新增文案齐备
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/EventView.vue'),
  'utf8'
);
const ZH = JSON.parse(
  fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/shell/locales/zh/events.json'), 'utf8')
);
const EN = JSON.parse(
  fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/shell/locales/en/events.json'), 'utf8')
);

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('可重试类展示重新派发引导', function () {
  assert.ok(/fi\.retryable === true/.test(VIEW), '应按 retryable=true 分支');
  assert.ok(/fail_retryable_hint/.test(VIEW), '应使用可重试提示');
  assert.ok(/t\('btn_redispatch'\)/.test(VIEW), '可重试类按钮复用既有 btn_redispatch');
  assert.ok(/data-ev-act="failretry"/.test(VIEW), '重新派发仍复用 failretry 动作');
});

check('永久错误展示人工介入提示', function () {
  assert.ok(/fi\.retryable === false/.test(VIEW), '应按 retryable=false 分支');
  assert.ok(/fail_manual_hint/.test(VIEW), '应使用需人工介入提示');
});

check('旧事件缺字段降级原文案', function () {
  const m = VIEW.match(/}\s*else\s*\{([\s\S]{0,400}?fail_legacy_hint)/);
  assert.ok(m, '旧事件必须走 else 分支并落到 fail_legacy_hint');
  assert.ok(!/retryable/.test(m[1]), '旧事件 else 分支不得追加 retryable 提示');
});

check('zh/en 新增文案齐备', function () {
  const keys = ['fail_retryable_hint', 'fail_manual_hint'];
  keys.forEach(function (k) {
    assert.ok(ZH[k], 'zh 缺 ' + k);
    assert.ok(EN[k], 'en 缺 ' + k);
  });
});

console.log('\n#5068 全部通过 (' + passed + '/4)');