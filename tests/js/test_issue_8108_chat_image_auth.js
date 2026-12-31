/*
 * Issue #8108 — chat images must be fetched with Authorization, not via direct img src.
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/app/src/views/ChatView.vue'), 'utf8');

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

check('renderMsg 不直连受保护的图片 URL', function () {
  const b = fnBody('renderMsg');
  assert.ok(b.indexOf('data-chat-img=') >= 0, '应输出 data-chat-img 占位');
  assert.ok(!/src="'\s*\+\s*url/.test(b), '不得把原图 URL 直接拼进 img src');
  assert.ok(b.indexOf('window.open(') < 0, '不得用 onclick window.open 原图 URL');
});

check('图片请求携带 Authorization 并通过 blob URL 渲染/打开', function () {
  const fetchBody = fnBody('chatImgFetch');
  assert.ok(/ensureTokenValid/.test(fetchBody), '应先获取有效 token');
  assert.ok(/Authorization/.test(fetchBody), '应携带 Authorization 头');
  assert.ok(/Bearer/.test(fetchBody), '应使用 Bearer 前缀');
  assert.ok(/resp\.blob\(\)/.test(fetchBody), '应读取 blob');
  const hydrate = fnBody('hydrateChatImages');
  assert.ok(/getChatImgObjectUrl/.test(hydrate), '缩略图应走带鉴权的 blob 获取');
  assert.ok(/img\.src\s*=\s*objectUrl/.test(hydrate), '缩略图应指向 blob URL');
  const open = fnBody('openChatImage');
  assert.ok(/getChatImgObjectUrl\(url,\s*false\)/.test(open), '原图打开应走带鉴权的 blob 获取');
});

check('图片请求仅允许同源 /api/chat/image 路径，避免 JWT 外泄', function () {
  const validate = fnBody('isChatImageUrl');
  assert.ok(validate.indexOf('\\/api\\/chat\\/image\\/') >= 0, '应校验 chat 图片路径前缀');
  assert.ok(validate.indexOf('parsed.origin') >= 0, '应校验同源');
  const fetchBody = fnBody('chatImgFetch');
  assert.ok(fetchBody.indexOf('isChatImageUrl(url)') >= 0, 'fetch 前必须校验 URL');
  const render = fnBody('renderMsg');
  assert.ok(render.indexOf('isChatImageUrl(url)') >= 0, '渲染时也拒绝非法图片 URL');
});

check('会话切换清理 blob 缓存并作废在飞请求', function () {
  const getter = fnBody('getChatImgObjectUrl');
  const guard = getter.indexOf('chatImgGeneration');
  const create = getter.indexOf('URL.createObjectURL');
  assert.ok(guard >= 0 && create >= 0 && guard < create, '失效代际必须在创建 object URL 前校验');
  const revoke = fnBody('revokeChatImgUrls');
  assert.ok(/chatImgGeneration\s*\+=\s*1/.test(revoke), '清理时须抬升代际使在飞请求失效');
  const sw = fnBody('switchConversation');
  assert.ok(sw.indexOf('revokeChatImgUrls()') >= 0, '切换会话时必须清理 blob 缓存');
});

console.log('\n#8108-chat-image-auth 全部通过 (' + passed + '/4)');
