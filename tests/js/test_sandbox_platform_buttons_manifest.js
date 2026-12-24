'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.resolve(__dirname, '..', '..');
const read = (p) => fs.readFileSync(path.join(ROOT, p), 'utf8');
const Sandbox = read('src/api/frontend/app/src/views/SandboxView.vue');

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
    Sandbox.includes('v-if="scanCapable !== false"'),
    '扫描按钮未按能力位显隐'
  );
  assert.ok(
    Sandbox.includes('v-else') && Sandbox.includes('sbx.scan_unsupported'),
    '不支持扫描时缺少禁用/提示分支'
  );
});

test('T2 按钮显隐/禁用分支不出现写死平台名判定', () => {
  const hits = hardcodedPlatformBranches(Sandbox);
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
