const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VUE = path.join(ROOT, 'src/api/frontend/app/src/views/LlmCredManager.vue');
const VITE = path.join(ROOT, 'src/api/frontend/app/vite.config.js');
const INDEX = path.join(ROOT, 'src/api/frontend/shell/index.html');

const src = fs.readFileSync(VUE, 'utf8');
const vite = fs.readFileSync(VITE, 'utf8');
const html = fs.readFileSync(INDEX, 'utf8');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('弹窗五个控件全部走 class="llmc-fld"', function () {
  const controls = src.match(/<(select|input)\b[^>]*>/g) || [];
  assert.strictEqual(controls.length, 5, '控件数量变了（期望 2 select + 3 input），请核对断言');
  controls.forEach(function (tag) {
    assert.ok(/class="llmc-fld"/.test(tag), '有控件没挂 llmc-fld: ' + tag.slice(0, 80));
  });
});

check('表单控件不再写内联 style（字色/底色只由 .llmc-fld 决定）', function () {
  const controls = src.match(/<(select|input)\b[^>]*>/g) || [];
  const offenders = controls.filter(function (tag) {
    return /\sstyle="/.test(tag);
  });
  assert.strictEqual(
    offenders.length,
    0,
    '控件又走回内联样式（暗色下必然漂移）: ' + offenders.map(function (t) {
      return t.slice(0, 80);
    }).join(' | ')
  );
});

check('.llmc-fld 同时给字色与底色（缺一个就是黑字/白底白字）', function () {
  const i = src.indexOf('.llmc-fld {');
  assert.ok(i > 0, '找不到 .llmc-fld 规则块');
  const block = src.slice(i, src.indexOf('}', i));
  assert.ok(/color:\s*var\(--t\)/.test(block), '.llmc-fld 缺 color: var(--t)');
  assert.ok(/background:\s*var\(--c\)/.test(block), '.llmc-fld 缺 background: var(--c)');
});

check('placeholder 与 option 跟随主题（暗色下不落 UA 灰）', function () {
  assert.ok(/\.llmc-fld::placeholder\s*\{[^}]*color:\s*var\(--t3\)/.test(src), '缺 ::placeholder 字色');
  assert.ok(/\.llmc-fld option\s*\{[^}]*color:\s*var\(--t\)/.test(src), '缺 option 字色');
  assert.ok(/\.llmc-fld option\s*\{[^}]*background:\s*var\(--c\)/.test(src), '缺 option 底色');
});

check('vite.config.js 的 viewCssMap 必须收录 LlmCredManager 的 CSS', function () {
  assert.ok(
    /'llm-cred-manager':\s*\/\^LlmCredManager-\.\*\\\.css\$\//.test(vite),
    'LlmCredManager 未进 viewCssMap → 它的 scoped CSS 不会被 any viewcss/all-views.css 收编，页面加载不到'
  );
});

check('index.html 以阻塞方式引入合并后的 all-views.css', function () {
  assert.ok(
    /<link rel="stylesheet" href="\/static-vue\/assets\/viewcss\/all-views\.css\?v=\d+">/.test(html),
    'index.html 没有引入 all-views.css —— 视图样式整片不会生效'
  );
});

console.log('PASS llm-cred-dialog form styles (' + passed + ' assertions)');
