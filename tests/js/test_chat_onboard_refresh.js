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

const B = fnBody('closeOnboardModal');
let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('关闭即复位状态并清定时器', function () {
  assert.ok(/onboardTaskId = null/.test(B), 'taskId 应置空');
  assert.ok(/clearInterval\(onboardTimer\)/.test(B), '应清轮询定时器');
  assert.ok(/clearInterval\(countdownTimer\)/.test(B), '应清倒计时');
  assert.ok(/onboard\.open = false/.test(B), '应关闭弹窗');
});

check('refresh=true 按视图分派刷新', function () {
  assert.ok(/if \(refresh\) \{/.test(B), '刷新需显式开关');
  assert.ok(/_currentView === 'im-channel'/.test(B), 'im-channel 视图走 loadImChannelConfig');
  assert.ok(/loadImChannelConfig/.test(B), '应调用 loadImChannelConfig');
  assert.ok(/refreshVodOnboard/.test(B), 'VOD bot 应走 refreshVodOnboard');
  assert.ok(/loadConfigData\(\)/.test(B), '其余走 loadConfigData');
});

check('扫码成功入口传 refresh=true', function () {
  assert.ok(/closeOnboardModal\(true\)/.test(VIEW), '成功路径应传 true');
  const manual = (VIEW.match(/closeOnboardModal\(\)/g) || []).length;
  assert.ok(manual >= 1, '手动关闭不应触发刷新，实际 ' + manual);
});

console.log('\n#onboard-refresh 全部通过 (' + passed + '/3)');