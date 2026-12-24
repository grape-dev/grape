const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/RuntimesView.vue'),
  'utf8',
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

check('isAbnormalEngine 以后端 health_abnormal 为准', function () {
  const b = fnBody('isAbnormalEngine');
  assert.ok(/if \(h !== 'online'\) return true/.test(b), '非在线一律异常');
  assert.ok(/health_abnormal !== undefined && rt\.health_abnormal !== null/.test(b), '应检测字段是否给出');
  assert.ok(/return rt\.health_abnormal === true/.test(b), '给了字段就以其为准');
  assert.ok(/health_consecutive_failures/.test(b) && /health_heartbeat_alive/.test(b), '无字段时回退派生信号');
});

check('abnormalBorderColor 与应用规则', function () {
  const b = fnBody('abnormalBorderColor');
  assert.ok(
    /h === 'about_to_gc' \|\| h === 'offline'\) return 'var\(--bar-bad\)'/.test(b),
    '红/灰态恒红（走 --bar-bad 语义变量）',
  );
  assert.ok(/rt\.health_abnormal === true \? 'var\(--bar-bad\)' : ''/.test(b), 'false 时不给红框');
});

check('卡片边框消费异常判定（两处传入 rt）', function () {
  const b = fnBody('cardLeftBorder');
  assert.ok(/isAbnormalEngine\(rt\)/.test(b), '边框应看 isAbnormalEngine');
  assert.ok(/abnormalBorderColor\(rt\)/.test(b), '颜色应取 abnormalBorderColor');
  const n = (VIEW.match(/cardLeftBorder\([^)]*,\s*(rt|d)\)/g) || []).length;
  assert.ok(n >= 2, '引擎卡与设备卡都要把对象传进去，实际 ' + n);
});

check('worker_version_stale 独立琥珀标签、不参与描边', function () {
  const b = fnBody('workerVersionStale');
  assert.ok(/worker_version_stale/.test(b), '应识别该字段');
  const cbb = fnBody('cardLeftBorder');
  assert.ok(!/worker_version_stale/.test(cbb), '版本陈旧不应触发异常描边');
  assert.ok(/class="rtv-vstale"/.test(VIEW), '应有独立琥珀标签');
});

console.log('\n#498 全部通过 (' + passed + '/4)');