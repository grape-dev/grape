
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const LOCALES_DIR = path.join(__dirname, '..', '..', 'src', 'api', 'frontend', 'shell', 'locales');
const PACKS = {
  zh: JSON.parse(fs.readFileSync(path.join(LOCALES_DIR, 'zh', 'autopilot.json'), 'utf8')),
  en: JSON.parse(fs.readFileSync(path.join(LOCALES_DIR, 'en', 'autopilot.json'), 'utf8')),
};
let _locale = 'zh';
function _t(key) {
  const parts = key.split('.');
  let v = PACKS[_locale];
  for (const p of parts) v = (v && typeof v === 'object') ? v[p] : undefined;
  return v;
}
function _apt(key, vars) {
  let s = String(_t(key) !== undefined ? _t(key) : '');
  if (vars) Object.keys(vars).forEach(function(k) { s = s.replace(new RegExp('{{' + k + '}}', 'g'), String(vars[k])); });
  return s;
}

function _esc(s) {
  s = String(s || '');
  return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}

function _apRenderLogBtn(execId, agentTaskId, agentTaskIds, status, inline) {
  var tid = agentTaskId || (agentTaskIds && agentTaskIds.length > 0 ? agentTaskIds[0] : '');
  if (!tid) return inline ? '' : '<span style="color:var(--t3)">—</span>';
  var label = _apt('exec.log_btn');
  var stopProp = inline ? 'event.stopPropagation();' : '';
  return '<a href="javascript:void(0)" onclick="' + stopProp + '_apOpenTaskLog(\'' + _esc(tid) + '\',' + execId + ')" style="cursor:pointer;color:var(--a);text-decoration:underline;white-space:nowrap;font-size:12px;flex-shrink:0">' + label + '</a>';
}

var _lastOpenCall = null;
function openTaskLog(taskId, title) {
  _lastOpenCall = { taskId: taskId, title: title };
}
function _apOpenTaskLog(agentTaskId, execId) {
  if (typeof openTaskLog === 'function') {
    openTaskLog(agentTaskId, _apt('exec.log_title', {id: execId}));
  }
}


function testSingularShowsButton() {
  var html = _apRenderLogBtn(5, 't_abc123', [], 'success', false);
  assert.ok(html.indexOf('日志') > -1, 'singular agent_task_id should show button');
  assert.ok(html.indexOf('t_abc123') > -1, 'button should contain singular agent_task_id');
  console.log('  PASS: singular agent_task_id shows button even when agent_task_ids empty');
}

function testSingularPriorityOverPlural() {
  var html = _apRenderLogBtn(5, 't_primary', ['t_secondary'], 'success', false);
  assert.ok(html.indexOf('t_primary') > -1, 'should use singular agent_task_id');
  assert.ok(html.indexOf('t_secondary') === -1, 'should not use agent_task_ids[0]');
  console.log('  PASS: singular agent_task_id takes priority over agent_task_ids[0]');
}

function testInlineHasStopPropagation() {
  var html = _apRenderLogBtn(5, 't_abc', [], 'running', true);
  assert.ok(html.indexOf('event.stopPropagation()') > -1, 'inline should have stopPropagation');
  console.log('  PASS: inline=true has event.stopPropagation()');
}

function testDetailNoStopPropagation() {
  var html = _apRenderLogBtn(5, 't_abc', [], 'running', false);
  assert.ok(html.indexOf('event.stopPropagation()') === -1, 'detail should not have stopPropagation');
  console.log('  PASS: inline=false has no event.stopPropagation()');
}

function testInlineEmptyReturnsEmptyString() {
  var html = _apRenderLogBtn(5, '', [], 'success', true);
  assert.strictEqual(html, '', 'inline empty should return empty string');
  console.log('  PASS: inline=true + both empty returns empty string');
}

function testDetailEmptyReturnsDash() {
  var html = _apRenderLogBtn(5, '', [], 'success', false);
  assert.ok(html.indexOf('—') > -1, 'detail empty should show dash');
  console.log('  PASS: inline=false + both empty returns dash');
}

function testHtmlEscape() {
  var html = _apRenderLogBtn(5, 't_<script>alert(1)</script>', [], 'success', false);
  assert.ok(html.indexOf('<script>') === -1, 'should not contain raw script tag');
  assert.ok(html.indexOf('&lt;script&gt;') > -1, 'should contain escaped script tag');
  console.log('  PASS: agent_task_id HTML-escaped (XSS prevention)');
}

function testQuoteEscapeInOnclick() {
  var evil = "t_'break";
  var html = _apRenderLogBtn(5, evil, [], 'success', false);
  assert.ok(html.indexOf(evil) === -1, 'should not contain raw single quote');
  assert.ok(html.indexOf('&#39;') > -1, 'single quote should be escaped');
  console.log('  PASS: agent_task_id single quote escaped in onclick');
}

function testOpenTaskLogCall() {
  _lastOpenCall = null;
  _apOpenTaskLog('t_xyz', 77);
  assert.ok(_lastOpenCall !== null, 'should call openTaskLog');
  assert.strictEqual(_lastOpenCall.taskId, 't_xyz');
  assert.strictEqual(_lastOpenCall.title, '自动化 #77');
  console.log('  PASS: _apOpenTaskLog calls openTaskLog with correct args (zh)');
}

function testI18nEnLocale() {
  _locale = 'en';
  try {
    var htmlRun = _apRenderLogBtn(5, 't_abc', [], 'running', false);
    assert.ok(htmlRun.indexOf('Logs') > -1, 'en running should show localized label');
    assert.ok(htmlRun.indexOf('执行中') === -1, 'en running must not contain Chinese');
    var htmlDone = _apRenderLogBtn(5, 't_abc', [], 'success', false);
    assert.ok(htmlDone.indexOf('Logs') > -1, 'en terminal should show localized label');
    _lastOpenCall = null;
    _apOpenTaskLog('t_abc', 9);
    assert.strictEqual(_lastOpenCall.title, 'Automation #9', 'en dialog title should be localized');
    assert.ok(PACKS.en.exec.log_btn && PACKS.zh.exec.log_btn, 'exec.log_btn key exists in both locales');
  } finally {
    _locale = 'zh';
  }
  console.log('  PASS: Issue #274 log button/title localized in en (no hardcoded Chinese)');
}

function testRunningStatuses() {
  ['running', 'dispatched', 'pending', 'retrying'].forEach(function(st) {
    var html = _apRenderLogBtn(5, 't_abc', [], st, false);
    assert.ok(html.indexOf('日志') > -1, st + ' should show "日志"（按钮文案已统一）');
  });
  console.log('  PASS: all running statuses show "日志"（按钮文案统一，Issue #261 后产品收敛）');
}

function testTerminalStatuses() {
  ['success', 'failed', 'skipped'].forEach(function(st) {
    var html = _apRenderLogBtn(5, 't_abc', [], st, false);
    assert.ok(html.indexOf('日志') > -1, st + ' should show "查看日志"');
  });
  console.log('  PASS: terminal statuses show "日志"');
}

function testExecIdInOutput() {
  var html = _apRenderLogBtn(123, 't_abc', [], 'success', false);
  assert.ok(html.indexOf('123') > -1, 'execId should be in onclick');
  console.log('  PASS: execId present in onclick');
}

console.log('Issue #261: Autopilot Singular agent_task_id Log Button Tests\n');

let passed = 0, failed = 0;
const tests = [
  testSingularShowsButton,
  testSingularPriorityOverPlural,
  testInlineHasStopPropagation,
  testDetailNoStopPropagation,
  testInlineEmptyReturnsEmptyString,
  testDetailEmptyReturnsDash,
  testHtmlEscape,
  testQuoteEscapeInOnclick,
  testOpenTaskLogCall,
  testRunningStatuses,
  testTerminalStatuses,
  testExecIdInOutput,
  testI18nEnLocale,
];

for (const t of tests) {
  try {
    t();
    passed++;
  } catch (e) {
    console.log('  FAIL:', e.message);
    failed++;
  }
}

console.log('\n' + passed + ' passed, ' + failed + ' failed');
if (failed > 0) process.exit(1);
