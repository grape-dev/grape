/*
 * Chat 新建对话回归（源码级断言）。
 *
 * 「新对话」只重置界面，会话在首条消息发出时按需创建：
 *   1. 点「新对话」不调用创建接口、不刷新侧栏，避免列表堆满空会话；
 *   2. 首条消息发送时才创建会话，并用后端返回的 conversation_id 继续发送；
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

check('新建对话只重置界面，不产生空会话', function () {
  const b = fnBody('newConversation');
  assert.ok(!/G\.API\.post/.test(b), '不应调用创建会话接口');
  assert.ok(!/loadConversations\(/.test(b), '不应重载侧栏列表');
  assert.ok(/currentConvId\.value = null/.test(b), '应清空当前会话');
  assert.ok(/messages\.value = \[\]/.test(b), '新会话主区应为空');
  assert.ok(/streamAbort\.abort\(\)/.test(b), '应中止进行中的流式订阅');
  assert.ok(/streaming\.value = null/.test(b), '应清除流式状态回到首页');
  assert.ok(/bodyLoading\.value = false/.test(b), '应结束加载态回到首页');
});

check('首条消息发送时才创建会话', function () {
  const b = fnBody('sendChatStream');
  assert.ok(/G\.API\.post\('\/chat\/conversations'/.test(b), '应在发送时按需创建会话');
  assert.ok(/currentConvId\.value = d\.conversation_id/.test(b), '应切到新会话 id');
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