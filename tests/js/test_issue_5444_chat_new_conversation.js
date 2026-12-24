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
const vm = require('vm');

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
  const calls = { post: 0, load: 0, saveDraft: [], saveChatImages: [], clearVideo: 0, clearFiles: 0, abort: 0 };
  const ctx = {
    calls,
    ref: v => ({ value: v }),
    saveDraft: (id, v) => calls.saveDraft.push([id, v]),
    saveChatImages: (id, v) => calls.saveChatImages.push([id, JSON.parse(JSON.stringify(v || []))]),
    clearVideo: () => { calls.clearVideo += 1; },
    clearFiles: () => { calls.clearFiles += 1; },
    G: { API: { post: () => { calls.post += 1; } } },
  };
  vm.createContext(ctx);
  vm.runInContext(
    `
    let streamAbort = { abort: function () { calls.abort += 1; } };
    const streaming = ref({ elId: 't-stream' });
    let pendingStop = true;
    const stopping = ref(true);
    const currentConvId = ref('c-old');
    const draft = ref('草稿');
    const pendingImages = ref([{ name: 'a.png' }]);
    const messages = ref([{ role: 'user', content: 'hi' }]);
    const hdrTitle = ref('旧会话');
    const bodyLoading = ref(true);
    const bodyError = ref(true);
    const followBottom = ref(false);
    const showScrollBottom = ref(true);
    function loadConversations() { calls.load += 1; }
    ${fnBody('newConversation')}
    newConversation();
    globalThis.__result = JSON.stringify({
      streamAbort: streamAbort,
      streaming: streaming.value,
      pendingStop: pendingStop,
      stopping: stopping.value,
      currentConvId: currentConvId.value,
      draft: draft.value,
      pendingImages: pendingImages.value,
      messages: messages.value,
      hdrTitle: hdrTitle.value,
      bodyLoading: bodyLoading.value,
      bodyError: bodyError.value,
      followBottom: followBottom.value,
      showScrollBottom: showScrollBottom.value,
    });
    `,
    ctx
  );
  const result = JSON.parse(ctx.__result);
  assert.strictEqual(calls.post, 0, '不应调用创建会话接口');
  assert.strictEqual(calls.load, 0, '不应重载侧栏列表');
  assert.strictEqual(calls.abort, 1, '应中止进行中的流式订阅');
  assert.strictEqual(result.streamAbort, null, '应清空流式中止句柄');
  assert.strictEqual(result.streaming, null, '应清除流式状态回到首页');
  assert.strictEqual(result.pendingStop, false, '应清除待停止意图');
  assert.strictEqual(result.stopping, false, '应复位停止按钮状态');
  assert.strictEqual(result.currentConvId, null, '应清空当前会话');
  assert.strictEqual(result.draft, '', '应清空草稿');
  assert.deepStrictEqual(result.pendingImages, [], '应清空待发图片');
  assert.deepStrictEqual(result.messages, [], '新会话主区应为空');
  assert.strictEqual(result.hdrTitle, '', '应清空会话标题');
  assert.strictEqual(result.bodyLoading, false, '应结束加载态回到首页');
  assert.strictEqual(result.bodyError, false, '应清除错误态');
  assert.strictEqual(result.followBottom, true, '应恢复跟随底部');
  assert.strictEqual(result.showScrollBottom, false, '应隐藏回到底部按钮');
  assert.deepStrictEqual(calls.saveDraft, [['c-old', '草稿']], '应保存旧会话草稿');
  assert.deepStrictEqual(calls.saveChatImages, [['c-old', [{ name: 'a.png' }]]], '应保存旧会话图片');
  assert.strictEqual(calls.clearVideo, 1, '应清除待发视频');
  assert.strictEqual(calls.clearFiles, 1, '应清除待发文件');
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

console.log('\n#5444-chat-new-conversation 全部通过 (' + passed + '/4)');