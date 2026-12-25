/**
 * Issue #5124 桶1：沙箱平台按钮按 MANIFEST capabilities 渲染（静态守卫）。
 *
 * 设计口径：/sandbox-platforms 返回 manifest 全量；前端按 capabilities 渲染按钮
 * （无 list_templates 不显示/禁用「扫描」），替代点击后 400。
 * 禁止以写死平台名的显示/隐藏分支替代能力判定。
 *
 * 打法学 tests/js/test_qa_i18n_no_hardcoded_zh.js：纯静态读取 Vue 源码断言，
 * 零环境依赖。附「人为造漂移必红」自检。
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.resolve(__dirname, '..', '..');
const read = (p) => fs.readFileSync(path.join(ROOT, p), 'utf8');
const Sandbox = read('src/api/frontend/app/src/views/SandboxView.vue');

// 写死平台名的判定/分派形态（不是裸平台名：模板展示 provider.platform 合法）。
const HARDCODED_PLATFORM_BRANCH = [
  /(?:===|!==|==|!=)\s*['"](?:cubesandbox|devbox)['"]/g,
  /includes\(\s*['"](?:cubesandbox|devbox)['"]/g,
];

function hardcodedPlatformBranches(text) {
  const hits = [];
  for (const re of HARDCODED_PLATFORM_BRANCH) {
    const m = text.match(re);
    if (m) hits.push(...m);
  }
  return hits;
}

test('T1 扫描按钮能力位读 manifest.capabilities，不写死平台名', () => {
  assert.match(
    Sandbox,
    /scanCapable\(\)\s*\{[\s\S]{0,400}manifest[\s\S]{0,120}capabilities[\s\S]{0,200}list_templates/,
    'scanCapable 未从 manifest.capabilities 派生 list_templates 能力'
  );
  assert.ok(
    /v-if="[^"]*scanCapable !== false"/.test(Sandbox),
    '扫描按钮未按能力位显隐'
  );
  assert.ok(
    Sandbox.includes('v-else') && Sandbox.includes('sbx.scan_unsupported'),
    '不支持扫描时缺少禁用/提示分支'
  );
});

test('T2 按钮显隐/禁用分支不出现写死平台名判定', () => {
  const btnStart = Sandbox.indexOf('scanCapable !== false');
  const btnEnd = Sandbox.indexOf('sbx.scan_unsupported', btnStart);
  assert.ok(btnStart >= 0 && btnEnd > btnStart, '找不到扫描按钮区块');
  const compStart = Sandbox.indexOf('scanCapable() {');
  assert.ok(compStart >= 0, '找不到 scanCapable computed');
  const region = Sandbox.slice(btnStart - 200, btnEnd + 400) + '\n' +
    Sandbox.slice(compStart, compStart + 600);
  const hits = hardcodedPlatformBranches(region);
  assert.deepStrictEqual(hits, [], `检测到写死平台名分支: ${hits.join(', ')}`);
});

test('T3 人为造漂移必红：写死平台名分支会被检出', () => {
  const drifted = `
    <button v-if="selectedProvider.platform === 'cubesandbox'">扫描</button>
    const canScan = p.platforms.includes('cubesandbox');
  `;
  const hits = hardcodedPlatformBranches(drifted);
  assert.ok(hits.length >= 2, '写死平台名分支未被检出');
});
