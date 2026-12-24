const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/app/src/views/AgentView.vue'), 'utf8');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('头卡不再渲染引擎 chip', function () {
  assert.ok(VIEW.indexOf('ag__engine') < 0, 'Agent 头卡不应再有 ag__engine 区块');
  assert.ok(VIEW.indexOf('engineText') < 0, 'engineText computed 应随 chip 一起移除');
  assert.ok(VIEW.indexOf('engineDot') < 0, 'engineDot computed 应随 chip 一起移除');
});

check('事件表引擎列口径保留', function () {
  assert.ok(/agents\.event\.table_engine/.test(VIEW), '事件表应有引擎列标题');
  assert.ok(/ev\.backend \|\| '—'/.test(VIEW), '空引擎显示 —（不是 undefined）');
});

console.log('\n#1310 全部通过 (' + passed + '/2)');