/*
 * Chat message dedupe must not fold agent messages that carry no task_id.
 *
 * The backend normalizes a NULL task_id to an empty string, so session-synced
 * Issue comments, task assignment cards and approval notices all arrive with
 * task_id === "". The dedupe helper keeps only the latest agent message per
 * task_id, therefore comparing against null was not enough: every message with
 * an empty task_id collapsed into one, leaving a single agent bubble per
 * conversation.
 *
 * Guarded here:
 *   1. the source no longer tests `m.task_id != null`
 *   2. messages with task_id === "" are all kept, in order
 *   3. messages of one real round (same non-empty task_id) still collapse to
 *      the latest one, so the duplicate-bubble protection keeps working
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/ChatView.vue'),
  'utf8'
);

function fnBody(name) {
  const i = VIEW.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('missing function ' + name);
  let d = 0,
    started = false;
  for (let j = i; j < VIEW.length; j++) {
    if (VIEW[j] === '{') {
      d++;
      started = true;
    } else if (VIEW[j] === '}') {
      d--;
      if (started && d === 0) return VIEW.slice(i, j + 1);
    }
  }
  throw new Error(name + ' braces not balanced');
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ok ' + name);
}

const body = fnBody('dedupeMessages');
const dedupeMessages = new Function('list', 'return (' + body + ')(list)');

check('source does not treat an empty task_id as a round id', function () {
  assert.ok(!/m\.task_id\s*!=\s*null/.test(body), 'dedupe still compares task_id against null');
  assert.ok(/m\.task_id\)/.test(body), 'dedupe no longer gates on a truthy task_id');
});

check('agent messages without task_id are all kept in order', function () {
  const msgs = [192551, 192574, 192575, 192608, 192609, 192610, 192611, 192612, 192613, 192614, 192615, 192710, 192711].map(
    function (id) {
      return { id: id, role: 'agent', content: 'comment-' + id, task_id: '' };
    }
  );
  const out = dedupeMessages(msgs);
  assert.strictEqual(out.length, msgs.length, 'expected all ' + msgs.length + ' messages, got ' + out.length);
  assert.deepStrictEqual(
    out.map(function (m) {
      return m.id;
    }),
    msgs.map(function (m) {
      return m.id;
    })
  );
});

check('agent replies of one round still collapse to the latest', function () {
  const msgs = [
    { id: 1, role: 'user', content: 'hi', task_id: 't-1' },
    { id: 2, role: 'agent', content: 'stream-a', task_id: 't-1' },
    { id: 3, role: 'agent', content: 'stream-b', task_id: 't-1' },
    { id: 4, role: 'agent', content: 'comment', task_id: '' },
  ];
  const out = dedupeMessages(msgs);
  assert.deepStrictEqual(
    out.map(function (m) {
      return m.content;
    }),
    ['hi', 'stream-b', 'comment']
  );
});

console.log('passed ' + passed + '/3');