'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.resolve(__dirname, '..', '..');
const BIND = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/components/BindDialog.vue'), 'utf8');

test('缺 workflow：设置预警后不立即 emit bound，保留弹窗', () => {
  assert.match(BIND, /missing\.indexOf\('workflow'\) >= 0[\s\S]*?patWarning\.value = t\('github_workflow_scope_missing'\)/,
    '缺 workflow 分支未设置 patWarning');
  const branch = BIND.split(/missing\.indexOf\('workflow'\) >= 0/)[1] || '';
  const body = branch.split(/function /)[0]
    .split('\n').filter((l) => !l.trim().startsWith('//')).join('\n');
  assert.ok(!body.includes("emit('bound'"), '缺 workflow 分支不应立即 emit bound');
  assert.match(BIND, /return refreshRelations\(\)\s*\n\s*\}/,
    '缺 workflow 分支应仅刷新关系并保留弹窗');
});

test('用户确认后才关闭并 emit：ackPatWarning -> refreshRelations -> bindOk', () => {
  assert.match(BIND, /function ackPatWarning\(\)\s*\{\s*patWarning\.value = ''\s*\n\s*refreshRelations\(\)\.then\(function \(\)\s*\{\s*bindOk\(\)\s*\}\)/,
    'ackPatWarning 应清预警、刷新关系后走 bindOk 关闭/emit');
  assert.match(BIND, /v-if="!patWarning"[\s\S]*?savePat\(\)/,
    '保存按钮未按 patWarning 条件渲染');
  assert.match(BIND, /v-else class="bt bt-o bd__wide" @click="ackPatWarning\(\)"/,
    '预警态缺确认按钮');
  assert.match(BIND, /v-if="patWarning" class="bd__warn"[\s\S]*?patUrl[\s\S]*?open_token_page/,
    '预警块未携带重新创建令牌链接');
});
