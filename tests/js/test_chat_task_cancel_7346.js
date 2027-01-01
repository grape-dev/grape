/*
 * Issue #7346 — chat 对话进行中停止生成（源码级断言）
 *
 *   1. streaming 非空时发送按钮切换为停止按钮（不再可发送新消息）
 *   2. stopChatStream 调 POST /chat/tasks/{taskId}/cancel，失败提示 stop_failed
 *   3. startStream 处理 SSE cancelled：upsertBubble 定格已输出内容 + 「已停止」标记并结束 streaming
 *   4. 刷新后 generate_status=4 的 agent 回复仍带「已停止」标记
 *   5. zh/en 词条 stop / stopped / stop_failed 齐全
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/app/src/views/ChatView.vue'), 'utf8');
const TPL = VIEW.slice(0, VIEW.indexOf('<script'));
const ZH = JSON.parse(fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/shell/locales/zh/chat.json'), 'utf8'));
const EN = JSON.parse(fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/shell/locales/en/chat.json'), 'utf8'));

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

check('streaming 时发送按钮切换为停止按钮', function () {
  assert.ok(/v-if="!streaming"/.test(TPL), '发送按钮应在非 streaming 时显示');
  assert.ok(/v-else/.test(TPL), '应有 streaming 分支');
  assert.ok(/@click="stopChatStream"/.test(TPL), '停止按钮应调 stopChatStream');
  assert.ok(/t\('stop'\)/.test(TPL), '停止按钮文案应取 stop 词条');
});

check('停止入口不绕过发送守卫', function () {
  const b = fnBody('sendChatStream');
  assert.ok(/if \(streaming\.value\) return/.test(b), '生成中不得再发新消息');
});

check('stopChatStream 调取消接口并使用 stop_failed', function () {
  const b = fnBody('stopChatStream');
  assert.ok(/\/chat\/tasks\//.test(b) && /\/cancel'/.test(b), '应调用 /chat/tasks/{id}/cancel');
  assert.ok(/t\('stop_failed'/.test(b), '失败应提示 stop_failed');
  assert.ok(/streaming\.value\.taskId/.test(b), '应优先使用当前流任务 id');
});

check('cancelled SSE 定格气泡 + 已停止标记', function () {
  const b = fnBody('startStream');
  assert.ok(/d\.type === 'cancelled'/.test(b), '应处理 cancelled 事件');
  assert.ok(/stoppedBubbleHtml\(d\.text, finalText\)/.test(b), '应用服务端 d.text 优先、本地累积兜底');
  assert.ok(/t\('stopped'\)/.test(fnBody('stoppedBubbleHtml')), '应追加 stopped 文案');
  assert.ok(/streaming\.value = null/.test(b), '收敛后应清空 streaming');
});

check('已停止气泡以服务端落库文本为准，本地为空也不丢正文', function () {
  const src = fnBody('stoppedBubbleHtml');
  const make = new Function(
    'renderResultText',
    'esc',
    't',
    src + '\nreturn stoppedBubbleHtml;'
  );
  const build = make(
    function (s) { return 'MD:' + s; },
    function (s) { return s; },
    function (k) { return k === 'stopped' ? '已停止' : k; }
  );
  // 跨主控/重连：本地 finalText 为空，必须用服务端 cancelled 携带的 text
  const remote = build('服务端部分正文', '');
  assert.ok(remote.indexOf('MD:服务端部分正文') >= 0, '应渲染服务端文本');
  assert.ok(remote.indexOf('已停止') >= 0, '应带已停止标记');
  // 同主控：服务端 text 为空 → 回退本地流式累积
  const local = build('', '本地部分正文');
  assert.ok(local.indexOf('MD:本地部分正文') >= 0, '空服务端文本应回退本地累积');
  assert.ok(local.indexOf('已停止') >= 0, '应带已停止标记');
  // 两处都空 → 只剩标记
  assert.ok(build('', '').indexOf('已停止') >= 0, '无正文也应显示已停止');
});

check('submit 在途窗口的停止意图在 task_id 到手后补发', function () {
  const stop = fnBody('stopChatStream');
  assert.ok(/pendingStop = true/.test(stop), '无 task_id 时应记下停止意图而非静默返回');
  const stream = fnBody('startStream');
  assert.ok(/if \(pendingStop\)/.test(stream), 'startStream 拿到 task_id 后应补发取消');
  assert.ok(/stopChatStream\(\)/.test(stream), '补发动作应走 stopChatStream');
});

check('刷新后已停止回复仍显示标记', function () {
  const b = fnBody('renderMsg');
  assert.ok(/Number\(m\.generate_status\) === 4/.test(b), '应识别 generate_status=4');
  assert.ok(/chat-stopped-hint/.test(b), '已停止回复应加标记');
});

check('撤回 cancelled（cause=recall）不追加「已停止」标记', function () {
  const b = fnBody('startStream');
  const ci = b.indexOf("d.type === 'cancelled'");
  const branch = b.slice(ci, b.indexOf("d.type === 'error'", ci));
  assert.ok(/d\.cause !== 'recall'/.test(branch), '撤回先于 abort 到达时应按 cause 区分');
  assert.ok(/upsertBubble\(stoppedBubbleHtml/.test(branch), '停止仍定格已输出内容 + 已停止标记');
});

check('已停止标记经 :deep 命中 v-html 节点', function () {
  const style = VIEW.slice(VIEW.indexOf('<style'));
  assert.ok(/\.msg :deep\(\.chat-stopped-hint\)/.test(style), 'scoped 下 v-html 标记须走 :deep()');
  assert.ok(!/^\.chat-stopped-hint\s*\{/m.test(style), '不得保留无 :deep() 的裸选择器');
});

check('zh/en 词条齐全', function () {
  for (const k of ['stop', 'stopped', 'stop_failed']) {
    assert.ok(typeof ZH[k] === 'string' && ZH[k], 'zh 缺少 ' + k);
    assert.ok(typeof EN[k] === 'string' && EN[k], 'en 缺少 ' + k);
  }
});

console.log('\n#7346 全部通过 (' + passed + '/10)');
