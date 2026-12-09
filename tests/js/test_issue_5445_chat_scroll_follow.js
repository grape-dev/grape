/*
 * Issue #5445 — Chat Agent 思考时无法翻阅历史记录，自动跳转到底部（源码 + 行为断言）
 *
 * 需求：滚动跟随条件化——仅当用户位于消息区底部（容差 ≤32px）时自动跟随；
 *   上滑离开底部后锁定阅读位置，后续 SSE 增量不再改变 scrollTop；
 *   离开底部时展示「回到底部」浮层按钮，点击平滑回底并恢复跟随；
 *   首次进入 / 切换会话强制定位最新消息。
 *
 * 1. 源码结构：scrollBody 受 followBottom 约束、滚动监听维护底部判定、
 *    按钮模板/点击处理/挂载与卸载监听齐备；
 * 2. 行为：从组件源码抽取滚动相关函数，在伪造 DOM + ref 沙箱中验证
 *    底部判定容差、条件跟随、强制回底、上滑锁位与平滑回底。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/ChatView.vue'),
  'utf8'
);
const TPL = VIEW.slice(0, VIEW.indexOf('<script'));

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

// ── 从组件源码抽取函数，搭一个最小沙箱做行为验证 ──
function makeSandbox(initial) {
  const state = {
    followBottom: { value: true },
    showScrollBottom: { value: false },
    programmaticScroll: false,
    programmaticScrollTimer: 0,
    scrollRafId: 0,
    el: {
      scrollHeight: initial.scrollHeight,
      clientHeight: initial.clientHeight,
      scrollTop: initial.scrollTop,
      scrollCalls: [],
      scrollTo(opts) {
        this.scrollCalls.push(opts);
        this.scrollTop = opts.top;
      },
    },
  };
  const documentMock = {
    getElementById(id) {
      return id === 'chatBody' ? state.el : null;
    },
  };
  const G = { window: { requestAnimationFrame: fn => fn(), cancelAnimationFrame: () => {} } };
  const source =
    'var programmaticScroll = false;\n' +
    'var programmaticScrollTimer = 0;\n' +
    'var scrollRafId = 0;\n' +
    fnBody('isNearBottom') +
    '\n' +
    fnBody('updateFollowState') +
    '\n' +
    fnBody('onBodyScroll') +
    '\n' +
    fnBody('scrollBody') +
    '\n' +
    fnBody('scrollToBottom') +
    '\nreturn { isNearBottom, updateFollowState, onBodyScroll, scrollBody, scrollToBottom };';
  const factory = new Function(
    'SCROLL_BOTTOM_TOLERANCE',
    'followBottom',
    'showScrollBottom',
    'G',
    'document',
    'setTimeout',
    'clearTimeout',
    source
  );
  const fns = factory(
    32,
    state.followBottom,
    state.showScrollBottom,
    G,
    documentMock,
    () => 1,
    () => {}
  );
  return { state, ...fns };
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

// ── 源码结构断言 ──
check('模板含「回到底部」浮层按钮并绑定点击处理', function () {
  assert.ok(/class="cv__scrolldown"/.test(TPL), '应有浮层按钮');
  assert.ok(/v-show="showScrollBottom"/.test(TPL), '按钮显隐应由底部状态控制');
  assert.ok(/@click="scrollToBottom"/.test(TPL), '点击应触发回底处理');
});

check('scrollBody 受 followBottom 约束（非无条件回底）', function () {
  const b = fnBody('scrollBody');
  assert.ok(/followBottom\.value/.test(b), '应读取 followBottom 状态');
  assert.ok(/return/.test(b), '离开底部时应提前返回、不改变位置');
});

check('滚动监听维护底部判定并在卸载时移除', function () {
  assert.ok(/addEventListener\('scroll', onBodyScroll/.test(VIEW), '应监听消息容器滚动');
  assert.ok(/removeEventListener\('scroll', onBodyScroll/.test(VIEW), '应在卸载时移除监听');
  assert.ok(/function updateFollowState\(/.test(VIEW), '应有底部状态更新函数');
});

check('首次进入 / 切换会话强制定位最新消息', function () {
  const idx = VIEW.indexOf('function switchConversation(');
  const b = VIEW.slice(idx, idx + 6000);
  assert.ok(/scrollBody\(true\)/.test(b), '切换会话应强制回底');
});

// ── 行为断言（伪 DOM） ──
check('底部判定容差：≤32px 视为底部，>32px 视为离开', function () {
  const sb = makeSandbox({ scrollHeight: 1000, clientHeight: 200, scrollTop: 768 });
  assert.strictEqual(sb.isNearBottom(sb.state.el), true, '距离 32px 应算底部');
  sb.state.el.scrollTop = 767;
  assert.strictEqual(sb.isNearBottom(sb.state.el), false, '距离 33px 应算离开底部');
});

check('位于底部时新内容自动跟随', function () {
  const sb = makeSandbox({ scrollHeight: 1000, clientHeight: 200, scrollTop: 800 });
  sb.updateFollowState();
  sb.state.el.scrollHeight = 1200;
  sb.scrollBody();
  assert.strictEqual(sb.state.el.scrollTop, 1200, 'followBottom=true 应回到底部');
});

check('上滑离开底部后锁定位置，流式增量不改变 scrollTop', function () {
  const sb = makeSandbox({ scrollHeight: 1000, clientHeight: 200, scrollTop: 300 });
  sb.updateFollowState();
  assert.strictEqual(sb.state.followBottom.value, false, '离开底部应关闭跟随');
  assert.strictEqual(sb.state.showScrollBottom.value, true, '应展示回底按钮');
  sb.state.el.scrollHeight = 1400;
  sb.scrollBody();
  assert.strictEqual(sb.state.el.scrollTop, 300, '跟随关闭时不得改变滚动位置');
});

check('用户手动滚回底部自动恢复跟随', function () {
  const sb = makeSandbox({ scrollHeight: 1000, clientHeight: 200, scrollTop: 300 });
  sb.updateFollowState();
  sb.state.el.scrollTop = 800;
  sb.updateFollowState();
  assert.strictEqual(sb.state.followBottom.value, true, '回到底部应恢复跟随');
  assert.strictEqual(sb.state.showScrollBottom.value, false, '回到底部应隐藏按钮');
});

check('回底按钮：平滑回底 + 恢复跟随 + 隐藏按钮', function () {
  const sb = makeSandbox({ scrollHeight: 1600, clientHeight: 200, scrollTop: 200 });
  sb.updateFollowState();
  sb.scrollToBottom();
  assert.strictEqual(sb.state.el.scrollCalls.length, 1, '应调用 scrollTo');
  assert.strictEqual(sb.state.el.scrollCalls[0].behavior, 'smooth', '应平滑滚动');
  assert.strictEqual(sb.state.el.scrollCalls[0].top, 1600, '应滚到 scrollHeight');
  assert.strictEqual(sb.state.followBottom.value, true, '应恢复跟随');
  assert.strictEqual(sb.state.showScrollBottom.value, false, '应隐藏按钮');
});

check('强制回底（首次进入/切换会话/发送）不受跟随状态影响', function () {
  const sb = makeSandbox({ scrollHeight: 1000, clientHeight: 200, scrollTop: 100 });
  sb.updateFollowState();
  assert.strictEqual(sb.state.followBottom.value, false, '前置：应先处于离开底部');
  sb.scrollBody(true);
  assert.strictEqual(sb.state.el.scrollTop, 1000, 'force=true 应强制定位底部');
  assert.strictEqual(sb.state.followBottom.value, true, 'force=true 应恢复跟随');
});

console.log('\n#5445 全部通过 (' + passed + '/10)');