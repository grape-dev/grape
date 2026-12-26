/*
 * Issue #5394：流水线阶段跳事件历史——seq 定位 / 返回入口 / 灰节点拦截（源码级断言）
 *
 * 运行：node tests/js/test_issue_5394_pipeline_event_highlight.js
 */
'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.resolve(__dirname, '..', '..');
const read = (p) => fs.readFileSync(path.join(ROOT, p), 'utf8');

const PIPELINE = read('src/api/frontend/app/src/views/Pipeline.vue');
const AGENT = read('src/api/frontend/app/src/views/AgentView.vue');
const APP = read('src/api/frontend/shell/js/app.js');
const AGENTS_PY = read('src/domains/mgmt/routes/agents.py');
const PUBLIC_PY = read('src/domains/runtime/public/__init__.py');

function fnBody(src, name) {
  const i = src.indexOf('function ' + name + '(');
  assert.ok(i > -1, 'missing function ' + name);
  let depth = 0;
  let started = false;
  let out = '';
  for (let j = i; j < src.length; j++) {
    const ch = src[j];
    out += ch;
    if (ch === '{') {
      depth++;
      started = true;
    } else if (ch === '}') {
      depth--;
      if (started && depth === 0) break;
    }
  }
  return out;
}

const cases = [];
function test(name, fn) {
  cases.push([name, fn]);
}

test('Pipeline 灰节点点击拦截且传 seq', () => {
  assert.match(PIPELINE, /@click="nodeClick\(node, i\)"/, '节点点击应携带阶段索引');
  const body = fnBody(PIPELINE, 'nodeClick');
  const guard = body.indexOf('nodeStatus(i) === 0');
  const nav = body.indexOf('G.app.nav(');
  assert.ok(guard > -1, 'nodeClick 缺少灰节点判断');
  assert.ok(nav > guard, '灰节点判断必须在跳转之前');
  assert.match(body, /stage\.latest_event\.seq/, '未读取阶段最新事件 seq');
  assert.match(body, /G\.app\.nav\(toLegacy\(node\.tag \|\| node\.id\), num, seq \? \{ seq: seq \} : undefined\)/, '跳转未传 seq');
  assert.match(PIPELINE, /\.pl__nd\.dim\s*\{[\s\S]*?cursor:\s*default/, '.dim 缺 cursor:default');
});

test('AgentView 持久高亮 + 自动滚动 + 返回入口', () => {
  assert.match(AGENT, /const highlightSeq = computed/, '缺少 highlight_seq computed');
  const current = fnBody(AGENT, 'isCurrent');
  assert.match(current, /highlightSeq\.value > 0/, 'isCurrent 未判断 highlight_seq');
  assert.match(current, /Number\(ev\.seq\) === highlightSeq\.value/, 'isCurrent 未按 seq 精确匹配');
  const hl = fnBody(AGENT, 'isHighlighted');
  assert.match(hl, /if \(highlightSeq\.value > 0\) return isCurrent\(ev\)/, 'isHighlighted 未优先用 seq');
  assert.match(AGENT, /'is-current': isCurrent\(ev\)/, '行未绑定 is-current');
  const mount = AGENT.slice(AGENT.indexOf('onMounted(function ()'));
  assert.match(mount, /querySelector\('\.is-current'\)/, 'onMounted 未优先滚动到 is-current');
  assert.match(AGENT, /\.hl-flash td[\s\S]*?box-shadow:\s*inset 3px 0 0 var\(--agent-hue\)/, '缺少当前行左侧竖条样式');
  assert.match(AGENT, /@keyframes agHlBreathe/, '缺少一次性呼吸动画');
  const back = fnBody(AGENT, 'backToPipeline');
  assert.match(back, /G\.app\.nav\('pipe', sourceIssue\.value\)/, '返回流水线未带 issue 以保留选中行');
  assert.match(back, /G\.window\.history\.back\(\)/, '缺少 history.back 兜底');
  assert.match(AGENT, /eventHistoryCrumbs/, '缺少返回流水线的面包屑');
  assert.match(AGENT, /agents\.event\.history_title/, '面包屑缺少事件历史当前项');
  assert.match(AGENT, /agents\.event\.from_context/, '头卡缺少来源上下文文案');
});

test('agents.py 支持可选 seq 并回 highlight_seq', () => {
  assert.match(AGENTS_PY, /seq: int = Query\(0, ge=0/, '详情路由未接受可选 seq');
  assert.match(AGENTS_PY, /highlight_seq = int\(seq or 0\)/, '未归一化 highlight_seq');
  assert.match(AGENTS_PY, /_rt_agents\.event_seq_page\(/, '未按 seq 计算目标事件页');
  assert.match(AGENTS_PY, /"highlight_seq": highlight_seq/, '响应未回 highlight_seq');
  assert.match(PUBLIC_PY, /def event_seq_page\(/, '缺少 event_seq_page 查询原语');
  assert.match(PUBLIC_PY, /ORDER BY seq DESC|seq>/, 'event_seq_page 未按 seq 倒序计算排名');
});

test('app.js 深链携带 seq 且旧链接形态不变', () => {
  const push = fnBody(APP, '_pushHistory');
  assert.match(push, /const seq = opts && opts\.seq/, '_pushHistory 未读取 opts.seq');
  assert.match(push, /seq: seq \|\| null/, 'history.state 未持久化 seq');
  assert.match(push, /const hash = '#' \+ view \+ \(param !== undefined && param !== null \? '\/' \+ encodeURIComponent\(param\) : ''\)[\s\S]*?seq \? '\/' \+ encodeURIComponent\(seq\) : ''\)/, 'seq 未写入第三段 hash');
  const nav = fnBody(APP, 'nav');
  assert.match(nav, /function nav\(view, param, opts\)|_pushHistory\(view, param, opts\)/, 'nav 未透传 opts');
  assert.match(APP, /nav\(s\.view, s\.param, \{ seq: s\.seq \}\)/, 'popstate 回放未恢复 seq');
  assert.match(APP, /seq=' \+ encodeURIComponent\(opts\.seq\)/, 'Agent 详情请求未追加 seq');
  assert.match(APP, /parts\[2\] \? decodeURIComponent\(parts\[2\]\) : undefined/, '初始 hash 未解析第三段 seq');
});

test('i18n 文案齐平', () => {
  ['zh', 'en'].forEach(function (lang) {
    const d = JSON.parse(read('src/api/frontend/shell/locales/' + lang + '/agents.json'));
    assert.ok(d.event.back_to_pipeline, lang + ' 缺少 back_to_pipeline');
    assert.ok(d.event.from_context, lang + ' 缺少 from_context');
  });
});

let failed = 0;
for (const [name, fn] of cases) {
  try {
    fn();
    console.log('  \u2713 ' + name);
  } catch (e) {
    failed++;
    console.log('  \u2717 ' + name + '\n    ' + e.message);
  }
}
if (failed) process.exit(1);
console.log('Issue #5394 全部通过 (' + cases.length + '/' + cases.length + ')');
