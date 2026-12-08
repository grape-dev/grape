/*
 * Issue #5444 — Chat 新建对话回归（源码级断言）。
 *
 * 后端修复（MySQL 部分唯一索引 + create_conversation）后，前端必须：
 *   1. 新建会话使用后端返回的新 conversation_id（而非清空当前窗口）；
 *   2. 新建后重载侧栏列表，旧会话保留；
 *   3. 切换会话只按该 conv_id 拉取历史；
 *   4. 刷新时 lastConv 已不存在则回退列表首项，不串档。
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
  if (i < 0) throw new Error('未找到 ' + name);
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
  throw new Error(name + ' 括号不闭合');
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('新建对话使用后端返回的新 id 并重载侧栏', function () {
  const b = fnBody('newConversation');
  assert.ok(/G\.API\.post\('\/chat\/conversations'/.test(b), '应调用创建会话接口');
  assert.ok(/currentConvId\.value = d\.conversation_id/.test(b), '应切到新会话 id');
  assert.ok(/saveLastConv\(d\.conversation_id\)/.test(b), '应记住新会话');
  assert.ok(/loadConversations\(\)/.test(b), '应重载侧栏列表');
  assert.ok(/messages\.value = \[\]/.test(b), '新会话主区应为空');
});

check('刷新/重载时 lastConv 不存在则回退列表首项', function () {
  const b = fnBody('loadConversations');
  assert.ok(/getLastConv\(\)/.test(b), '应读取 lastConv');
  assert.ok(/convs\.value\.some/.test(b), '应校验 lastConv 仍在列表中');
  assert.ok(/convs\.value\[0\]\.id/.test(b), '不存在时回退首项');
});

check('切换会话按 conv_id 拉取独立历史', function () {
  const b = fnBody('switchConversation');
  assert.ok(/G\.API\.get\('\/chat\/messages\/' \+ convId\)/.test(b), '应按会话 id 拉历史');
  assert.ok(/currentConvId\.value = convId/.test(b), '应更新当前会话');
  assert.ok(/saveLastConv\(convId\)/.test(b), '应持久化当前会话');
});

console.log('\n#5444-chat-new-conversation 全部通过 (' + passed + '/3)');