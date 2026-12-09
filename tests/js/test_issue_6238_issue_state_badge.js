/**
 * Issue #6238：需求详情/列表/看板在 Issue 编号旁展示平台原生状态（open/closed）。
 *
 * 约定：
 *   L1. 详情卡（v-html）、列表行、看板卡三处编号旁都有状态徽标；
 *   L2. open/closed 颜色文案区分，空值降级「未知态」不阻断；
 *   L3. 深链详情消费后端 issue_vcs_state 字段；
 *   L4. 中英文状态词条齐备。
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.resolve(__dirname, '..', '..');
const read = (p) => fs.readFileSync(path.join(ROOT, p), 'utf8');
const ISS = read('src/api/frontend/app/src/views/IssuesView.vue');

test('L1 列表/看板/详情卡三处编号旁渲染状态徽标', () => {
  assert.match(ISS, /function issueStateBadge\(tk\)/, '缺少状态徽标渲染函数');
  const templateCalls = ISS.match(/v-html="issueStateBadge\(tk\)"/g) || [];
  assert.ok(templateCalls.length >= 2, '列表行与看板卡应各有一处状态徽标');
  assert.match(ISS, /#\$\{tk\.issue_number\} ↗<\/a>\$\{issueStateBadge\(tk\)\}/,
    '详情卡编号旁未渲染状态徽标');
});

test('L2 open/closed 视觉可区分且空值降级未知态', () => {
  assert.match(ISS, /raw === 'open' \|\| raw === 'opened'/, 'open/opened 未共用一个分支');
  assert.match(ISS, /status\.issue_state_open/, 'open 文案键缺失');
  assert.match(ISS, /status\.issue_state_closed/, 'closed 文案键缺失');
  assert.match(ISS, /status\.issue_state_unknown/, '未知态文案键缺失');
  assert.match(ISS, /if \(!raw\) \{[\s\S]{0,200}issue_state_unknown/,
    '空值未降级为未知态');
});

test('L3 深链详情消费 issue_vcs_state 字段', () => {
  assert.match(ISS, /issue_vcs_state: d\.issue_vcs_state \|\| ''/, '深链卡片未映射状态字段');
});

test('L4 中英文状态词条齐备', () => {
  const keys = ['issue_state_open', 'issue_state_closed', 'issue_state_unknown'];
  for (const lang of ['zh', 'en']) {
    const d = JSON.parse(read(`src/api/frontend/shell/locales/${lang}/tasks.json`));
    assert.ok(d.status, `${lang}/tasks.json 缺 status 段`);
    for (const k of keys) assert.ok(d.status[k], `${lang} 缺 status.${k}`);
  }
});