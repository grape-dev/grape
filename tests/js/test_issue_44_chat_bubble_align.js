/**
 * Issue #44: 用户消息气泡整体靠右，气泡内多行文本左对齐。
 *
 * 运行：node tests/js/test_issue_44_chat_bubble_align.js
 * 零依赖：node:test / node:assert / node:fs。
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.resolve(__dirname, '..', '..');
const CSS = fs.readFileSync(
  path.join(ROOT, 'src', 'api', 'frontend', 'shell', 'workbench-views.css'),
  'utf8'
);

function findRule(selector) {
  const body = CSS.replace(/\s+/g, ' ');
  const esc = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const m = new RegExp(esc + '\\s*\\{([^}]*)\\}').exec(body);
  return m ? m[1].replace(/\s+/g, ' ').trim() : null;
}

const USER = '#pageContent .cv .chat-body .msg.r';
const ASSISTANT = '#pageContent .cv .chat-body .msg.l';
const RECALLED = '#pageContent .cv .chat-body .msg.r.chat-msg-recalled';

test('user bubble block stays right-aligned via margins', () => {
  const rule = findRule(USER);
  assert.ok(rule, 'user bubble rule must exist');
  assert.match(rule, /margin-left:\s*auto/);
  assert.match(rule, /margin-right:\s*0/);
});

test('user bubble inner text is left-aligned for multiline messages', () => {
  const rule = findRule(USER);
  assert.ok(rule);
  assert.match(rule, /text-align:\s*left/);
  assert.doesNotMatch(rule, /text-align:\s*right/);
});

test('assistant messages remain left-aligned', () => {
  const rule = findRule(ASSISTANT);
  assert.ok(rule, 'assistant rule must exist');
  assert.match(rule, /text-align:\s*left/);
});

test('recalled notice keeps right-aligned hint', () => {
  const rule = findRule(RECALLED);
  assert.ok(rule, 'recalled rule must exist');
  assert.match(rule, /text-align:\s*right/);
});
