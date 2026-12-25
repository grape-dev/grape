/*
 * Issue #6099 — 会话气泡 #N 链接化：PR#/Issue# 分流 + 已渲染链接防二次改写
 *
 * 断言项：
 *   1. PR #N / PR#N → /pull/N
 *   2. Issue #N / 裸 #N → /issues/N（裸号按 Spec 默认 Issue）
 *   3. 已渲染的 <a>#N</a> 不被二次改写，不产生嵌套 <a>
 *   4. 无 repoKey 时不生成链接
 *   5. 正文 renderMsg 与会话头标题共用 linkifyIssueNumbers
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

const source = fnBody('linkifyIssueNumbers');
const factory = new Function('vcsUrl', 'return (' + source + ');');
const linkify = factory(function (repoKey, p) {
  return 'https://gitcode.com/' + repoKey + p;
});

function hrefs(html) {
  const out = [];
  const re = /href="([^"]*)"/g;
  let m;
  while ((m = re.exec(html))) out.push(m[1]);
  return out;
}
function count(html, needle) {
  return html.split(needle).length - 1;
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('PR #N → /pull/N', function () {
  const out = linkify('PR #3045 复审通过', 'grape-dev/grape');
  assert.deepStrictEqual(hrefs(out), ['https://gitcode.com/grape-dev/grape/pull/3045']);
  assert.ok(out.includes('PR #3045'), '应保留原展示文本');
});

check('PR#N → /pull/N', function () {
  const out = linkify('见 PR#12', 'grape-dev/grape');
  assert.deepStrictEqual(hrefs(out), ['https://gitcode.com/grape-dev/grape/pull/12']);
});

check('Issue #N → /issues/N', function () {
  const out = linkify('Issue #88 已完成', 'grape-dev/grape');
  assert.deepStrictEqual(hrefs(out), ['https://gitcode.com/grape-dev/grape/issues/88']);
});

check('裸 #N （无法判定）按 Spec 默认 /issues/N', function () {
  const out = linkify('关联 #99', 'grape-dev/grape');
  assert.deepStrictEqual(hrefs(out), ['https://gitcode.com/grape-dev/grape/issues/99']);
});

check('PR 与 Issue 混合分流正确', function () {
  const out = linkify('PR #7 修复了 Issue #6，另有 #5', 'o/r');
  assert.deepStrictEqual(hrefs(out), [
    'https://gitcode.com/o/r/pull/7',
    'https://gitcode.com/o/r/issues/6',
    'https://gitcode.com/o/r/issues/5',
  ]);
});

check('已渲染 <a> 内层不被二次改写，无嵌套 <a>', function () {
  const inner = '<a href="https://gitcode.com/o/r/pull/3045" target="_blank">#3045</a>';
  const out = linkify('PR 已合并：' + inner, 'o/r');
  assert.strictEqual(count(out, '<a '), 1, '不应产生嵌套 <a>');
  assert.ok(out.includes('https://gitcode.com/o/r/pull/3045'), '原 PR 链接应保留');
  assert.ok(!out.includes('/issues/3045'), '显式 PR 链接不应被改写为 Issue');
});

check('已有 <a> 之外的新编号仍被链接化', function () {
  const inner = '<a href="https://gitcode.com/o/r/pull/1">#1</a>';
  const out = linkify(inner + ' 另见 PR #2', 'o/r');
  assert.strictEqual(count(out, '<a '), 2);
  assert.deepStrictEqual(hrefs(out), [
    'https://gitcode.com/o/r/pull/1',
    'https://gitcode.com/o/r/pull/2',
  ]);
});

check('无 repoKey 时不生成链接', function () {
  const input = 'PR #3045 / Issue #6 / #7';
  const out = linkify(input, '');
  assert.strictEqual(out, input);
  assert.strictEqual(count(out, '<a '), 0);
});

check('正文与会话头标题共用 linkifyIssueNumbers', function () {
  assert.ok(
    /linkifyIssueNumbers\(rendered,\s*repoKey\)/.test(fnBody('renderMsg')),
    'renderMsg 应调用 linkifyIssueNumbers'
  );
  assert.ok(
    /linkifyIssueNumbers\(esc\((?:name|stripped\.title \|\| titleBase)\), conv\.repo_key \|\| ''\)/.test(VIEW),
    '会话头标题应调用 linkifyIssueNumbers'
  );
});

check('renderMsg 正文 _html 分支走 linkifyIssueNumbers（行为级）', function () {
  const source = fnBody('renderMsg');
  const factory = new Function(
    'linkifyIssueNumbers',
    'convMeta2',
    'renderMarkdown',
    't',
    'return (' + source + ');'
  );
  const renderMsg = factory(
    linkify,
    { value: { repo_key: 'grape-dev/grape' } },
    function () {
      throw new Error('_html 分支不应调用 renderMarkdown');
    },
    function (k) {
      return k;
    }
  );
  const out = renderMsg({ _html: 'PR #3045 已完成' });
  assert.deepStrictEqual(hrefs(out), [
    'https://gitcode.com/grape-dev/grape/pull/3045',
  ]);
});

console.log('\n#6099 全部通过 (' + passed + '/' + passed + ')');