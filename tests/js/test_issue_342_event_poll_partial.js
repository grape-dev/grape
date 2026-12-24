const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/app/src/views/EventView.vue'), 'utf8');
const GUARD = fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/app/src/lib/pollGuard.js'), 'utf8');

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

check('终态立即停止轮询', function () {
  const b = fnBody('startPoll');
  assert.ok(/st === 'completed' \|\| st === 'failed' \|\| st === 'cancelled'/.test(b), '应识别终态');
  assert.ok(/stopPoll\(\)[\s\S]{0,20}return/.test(b), '终态应 stopPoll 并返回');
});

check('无 seq 不轮询', function () {
  const b = fnBody('startPoll');
  assert.ok(/if \(!seq\)/.test(b), '应有 seq 守卫');
  assert.ok(/stopPoll\(\)/.test(b), '无 seq 应停止');
});

check('定时器统一清理', function () {
  assert.ok(/function stopPoll\(/.test(VIEW), '应有 stopPoll');
  const b = fnBody('stopPoll');
  assert.ok(
    /clearInterval|clearTimeout|detailPoller\.stop\(\)/.test(b),
    '应清理定时器（或委托轮询器 stop）'
  );
  assert.ok(
    /function clearTimer\(\) \{[\s\S]{0,200}?clearInterval\(timer\)/.test(GUARD),
    '轮询器 stop 必须真实 clearInterval（封装不得变成空转）'
  );
  assert.ok(/onBeforeUnmount/.test(VIEW), '组件卸载应停轮询');
});

check('轮询不整页刷新（只更新当前事件状态）', function () {
  assert.ok(/setConvTask|status =|apply|update/.test(VIEW), '只更新事件状态字段');
  assert.ok(!/location\.reload/.test(VIEW), '不得整页 reload');
});

console.log('\n#342 全部通过 (' + passed + '/4)');