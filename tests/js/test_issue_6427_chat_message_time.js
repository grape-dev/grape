const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/ChatView.vue'),
  'utf8'
);
const API = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/js/api.js'),
  'utf8'
);
const TPL = VIEW.slice(0, VIEW.indexOf('<script'));

function fnBody(src, name) {
  const i = src.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('未找到 ' + name);
  let d = 0,
    started = false;
  for (let j = i; j < src.length; j++) {
    if (src[j] === '{') {
      d++;
      started = true;
    } else if (src[j] === '}') {
      d--;
      if (started && d === 0) return src.slice(i, j + 1);
    }
  }
  throw new Error(name + ' 括号不闭合');
}

function makeFn(src, name, deps) {
  const names = Object.keys(deps || {});
  const vals = names.map(function (k) {
    return deps[k];
  });
  return new Function(
    names.join(','),
    'return (' + fnBody(src, name) + ')'
  ).apply(null, vals);
}

const fmtLocalTime = new Function(
  'return (' + fnBody(API, 'fmtLocalTime') + ')'
)();
const localTimeOf = makeFn(VIEW, 'localTimeOf', { fmtLocalTime: fmtLocalTime });
const rowExtras = makeFn(VIEW, 'rowExtras', { localTimeOf: localTimeOf });
const messages = { value: [] };
const computeMessageRows = new Function(
  'localTimeOf',
  'rowExtras',
  'messages',
  'let _messageRowCache = []; return (' + fnBody(VIEW, 'computeMessageRows') + ');'
)(localTimeOf, rowExtras, messages);
const withCreatedAt = makeFn(VIEW, 'withCreatedAt');
const pushAgentBubble = makeFn(VIEW, 'pushAgentBubble', {
  withCreatedAt: withCreatedAt,
});
const recalledMessage = makeFn(VIEW, 'recalledMessage');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('时分取本地时间 HH:mm，日期取 YYYY-MM-DD', function () {
  const t = localTimeOf({ created_at: '2026-12-10T12:00:00+00:00' });
  assert.ok(/^\d{2}:\d{2}$/.test(t.clock), 'HH:mm 格式，实际 ' + t.clock);
  assert.ok(/^\d{4}-\d{2}-\d{2}$/.test(t.day), 'YYYY-MM-DD 格式，实际 ' + t.day);
});

check('同一本地日内不重复日期分隔线，跨天重新标日期', function () {
  messages.value = [
    { id: 1, created_at: '2026-12-10T12:00:00+00:00' },
    { id: 2, created_at: '2026-12-10T12:30:00+00:00' },
    { id: 3, created_at: '2026-12-12T12:00:00+00:00' },
  ];
  const rows = computeMessageRows();
  assert.strictEqual(rows[0].showDay, true, '首条消息应标日期');
  assert.strictEqual(rows[1].showDay, false, '同一天不应重复分隔');
  assert.strictEqual(rows[2].showDay, true, '跨天应重新标日期');
  assert.notStrictEqual(rows[2].day, rows[0].day, '跨天日期应可区分');
});

check('缺 created_at 时不渲染时间/分隔线（不补造）', function () {
  const t = localTimeOf({ role: 'agent' });
  assert.strictEqual(t.day, '');
  assert.strictEqual(t.clock, '');
  assert.strictEqual(localTimeOf(null).day, '');
  assert.strictEqual(localTimeOf(null).clock, '');
  assert.strictEqual(localTimeOf(undefined).day, '');
  assert.strictEqual(localTimeOf(undefined).clock, '');
  messages.value = [{ role: 'agent', content: 'x' }];
  const rows = computeMessageRows();
  assert.strictEqual(rows[0].showDay, false);
  assert.strictEqual(rows[0].clock, '');
});

check('解析失败的时间串降级为空，不截取脏串展示', function () {
  assert.strictEqual(localTimeOf({ created_at: 'not-a-timestamp' }).day, '');
  assert.strictEqual(localTimeOf({ created_at: 'not-a-timestamp' }).clock, '');
  assert.strictEqual(localTimeOf({ created_at: '2026-12-10' }).day, '');
  assert.strictEqual(localTimeOf({ created_at: '2026-12-10' }).clock, '');
});

check('流式气泡追加路径补 created_at 且可展示时间', function () {
  const list = [];
  const idx = pushAgentBubble(list);
  assert.strictEqual(idx, 0);
  assert.strictEqual(list.length, 1);
  assert.strictEqual(list[0].role, 'agent');
  assert.strictEqual(list[0].content, '__stream__');
  assert.ok(!Number.isNaN(Date.parse(list[0].created_at)), '应写入合法 ISO 时间');
  messages.value = list;
  const rows = computeMessageRows();
  assert.ok(/^\d{2}:\d{2}$/.test(rows[0].clock), '流式转正后应显示时分');
});

check('本地即时消息补 created_at，刷新回看展示一致', function () {
  const iso = '2026-12-10T12:00:00+00:00';
  const local = withCreatedAt({ role: 'user', content: 'hi' }, iso);
  const persisted = { id: 1, role: 'agent', content: 'reply', created_at: iso };
  assert.strictEqual(local.created_at, iso);
  messages.value = [local];
  const localRow = computeMessageRows()[0];
  messages.value = [persisted];
  const refreshedRow = computeMessageRows()[0];
  assert.strictEqual(localRow.day, refreshedRow.day);
  assert.strictEqual(localRow.clock, refreshedRow.clock);
});

check('撤回原位替换保留原时间', function () {
  const cur = {
    role: 'user',
    id: 7,
    content: 'hi',
    created_at: '2026-12-10T12:00:00+00:00',
  };
  const recalled = recalledMessage(cur, 7);
  assert.strictEqual(recalled.created_at, cur.created_at);
  assert.strictEqual(recalled.recalled, true);
  messages.value = [cur, recalled];
  const rows = computeMessageRows();
  assert.strictEqual(rows[1].day, rows[0].day);
  assert.strictEqual(rows[1].clock, rows[0].clock);
});

check('messageRows 按源引用缓存，流式更新保持其余行引用稳定', function () {
  const first = { id: 1, role: 'user', content: 'a', created_at: '2026-12-10T12:00:00+00:00' };
  const second = { id: 2, role: 'agent', content: 'b', created_at: '2026-12-10T12:01:00+00:00' };
  const streaming = { id: 3, role: 'agent', content: '__stream__', created_at: '2026-12-10T12:02:00+00:00' };
  messages.value = [first, second, streaming];
  const rows1 = computeMessageRows();
  const rows2 = computeMessageRows();
  assert.notStrictEqual(rows1, rows2, '每次应返回新的行数组');
  assert.strictEqual(rows2[0], rows1[0], '未变化的历史行应复用');
  assert.strictEqual(rows2[1], rows1[1], '未变化的历史行应复用');
  assert.strictEqual(rows2[2], rows1[2], '末位流式行应复用');
  assert.strictEqual(rows1[2], streaming, '末位流式行直接使用源对象');
  streaming._html = 'chunk-1';
  const rows3 = computeMessageRows();
  assert.strictEqual(rows3[0], rows1[0], '流式 chunk 不应重建历史行');
  assert.strictEqual(rows3[1], rows1[1], '流式 chunk 不应重建历史行');
  assert.strictEqual(rows3[2], streaming, '流式行保持不变且就地更新');
  assert.strictEqual(rows3[2]._html, 'chunk-1');
});

check('模板使用预计算行数据，不逐次重复求值', function () {
  assert.ok(TPL.includes('v-for="m in messageRows"'), '消息列表应遍历预计算行');
  assert.ok(TPL.includes('v-if="m.showDay"'), '分隔线应使用预计算标记');
  assert.ok(TPL.includes('v-if="m.clock"'), '时间标签应使用预计算时分');
  assert.ok(TPL.includes('class="chat-day-sep"'), '应保留日期分隔线样式锚点');
  assert.ok(TPL.includes('class="chat-msg-time"'), '应保留时间标签样式锚点');
  assert.ok(!/msgDayOf\s*\(|msgClockOf\s*\(|buildMessageRows\s*\(/.test(TPL),
    '模板内不应调用时间解析或旧构建函数');
});

console.log('\n#6427 全部通过 (' + passed + '/9)');
