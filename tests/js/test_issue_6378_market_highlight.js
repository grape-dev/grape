/*
 * Issue #6378 — 市场中心的插件视图丢失左侧「市场」高亮
 *
 * Seam：app.nav() 在视图自身没有侧栏锚点时，把市场中心的页内页签视图
 * （skills / skill / scene-detail / plugins）回指高亮左侧「市场」聚合入口
 * （nav-scene-market）。用例用 DOM stub 驱动 nav() 的高亮分支本身，
 * 覆盖反复切换不丢失/不错位，以及页内 param 与侧栏 onclick 撞名时不双重高亮。
 */
'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.resolve(__dirname, '..', '..');
const read = (p) => fs.readFileSync(path.join(ROOT, p), 'utf8');

const APP = read('src/api/frontend/shell/js/app.js');
const INDEX = read('src/api/frontend/shell/index.html');

function fnBody(src, name) {
  const i = src.indexOf('function ' + name + '(');
  assert.ok(i > -1, 'missing function ' + name);
  let depth = 0;
  let started = false;
  let out = '';
  for (let j = i; j < src.length; j++) {
    const ch = src[j];
    out += ch;
    if (ch === '{') {
      depth++;
      started = true;
    } else if (ch === '}') {
      depth--;
      if (started && depth === 0) break;
    }
  }
  return out;
}

// 取「页内页签 → 回指市场高亮」的分支条件表达式
function marketHighlightCondition() {
  const nav = fnBody(APP, 'nav');
  const m = nav.match(/if \(!navEl && \(([^)]*view === 'skills'[^)]*)\)\)/);
  assert.ok(m, 'nav() 缺少回指市场高亮的白名单条件');
  return m[1];
}

// 截取 nav() 中决定侧栏高亮的整段赋值逻辑（清空 → navEl → 市场回指 → param 匹配）
function highlightBody() {
  const start = APP.indexOf("document.querySelectorAll('.sb-nav a').forEach(a => a.classList.remove('act'));");
  assert.ok(start > -1, '缺少侧栏高亮清空逻辑');
  const endMarker = '// 导航到折叠分组内的项时自动展开该分组';
  const end = APP.indexOf(endMarker, start);
  assert.ok(end > start, '缺少侧栏高亮逻辑结束标记');
  return APP.slice(start, end);
}

// 以 index.html 侧栏为准构造 anchor stub；onclick 取真实字面量
function makeDom() {
  const anchors = [];
  function anchor(id, onclick) {
    const classes = new Set();
    const a = {
      id,
      getAttribute(name) { return name === 'onclick' ? (onclick || null) : null; },
      classList: {
        add(c) { classes.add(c); },
        remove(c) { classes.delete(c); },
        contains(c) { return classes.has(c); },
      },
      actClasses() { return Array.from(classes); },
    };
    anchors.push(a);
    return a;
  }
  const re = /<a id="([^"]+)"([^>]*?onclick="([^"]*)")?[^>]*>/g;
  let m;
  while ((m = re.exec(INDEX))) anchor(m[1], m[3]);
  const byId = {};
  anchors.forEach((a) => { byId[a.id] = a; });
  const document = {
    querySelectorAll(sel) {
      assert.strictEqual(sel, '.sb-nav a', 'highlight logic should only query sidebar anchors');
      return anchors;
    },
  };
  const $ = (id) => byId[id] || null;
  return { anchors, document, $ };
}

function runNav(view, param) {
  const dom = makeDom();
  const run = new Function('document', '$', 'view', 'param', highlightBody());
  run(dom.document, dom.$, view, param);
  return dom.anchors.filter((a) => a.classList.contains('act')).map((a) => a.id);
}

const cases = [];
function test(name, fn) {
  cases.push([name, fn]);
}

test('nav() 的市场高亮白名单纳入 plugins', () => {
  assert.match(marketHighlightCondition(), /view === 'plugins'/, '白名单应包含 plugins');
});

test('白名单命中：plugins / skills / skill / scene-detail 回指市场', () => {
  const matches = new Function('view', 'return (' + marketHighlightCondition() + ');');
  ['plugins', 'skills', 'skill', 'scene-detail'].forEach(function (view) {
    assert.strictEqual(matches(view), true, view + ' 应命中市场高亮');
  });
});

test('白名单不误伤：其他模块视图不回指市场', () => {
  const matches = new Function('view', 'return (' + marketHighlightCondition() + ');');
  ['dash', 'pipe', 'vod', 'issue', 'coding', 'qa', 'scene-market', 'settings', 'repos'].forEach(function (view) {
    assert.strictEqual(matches(view), false, view + ' 不应命中市场高亮');
  });
});

test('运行时：plugins 视图高亮市场入口', () => {
  assert.deepStrictEqual(runNav('plugins'), ['nav-scene-market']);
  assert.deepStrictEqual(runNav('plugins', 'mcp-demo'), ['nav-scene-market']);
});

test('运行时：页内 param 与侧栏 onclick 撞名不双重高亮', () => {
  assert.deepStrictEqual(runNav('plugins', 'gitcode'), ['nav-scene-market'], 'plugins 命中 gitcode 时不应点亮仓库设置');
  assert.deepStrictEqual(runNav('skill', 'gitcode'), ['nav-scene-market'], 'skill 命中 gitcode 时不应点亮仓库设置');
  assert.deepStrictEqual(runNav('scene-detail', 'gitcode'), ['nav-scene-market'], 'scene-detail 命中 gitcode 时不应点亮仓库设置');
});

test('运行时：非市场视图保留 param 侧栏匹配', () => {
  assert.deepStrictEqual(runNav('settings', 'gitcode'), ['nav-settings-gitcode']);
  assert.deepStrictEqual(runNav('dash'), ['nav-dash']);
});

test('运行时：反复切换始终与当前视图一致、不丢失不错位', () => {
  const steps = [
    ['dash', null, ['nav-dash']],
    ['plugins', null, ['nav-scene-market']],
    ['skills', null, ['nav-scene-market']],
    ['plugins', 'mcp-demo', ['nav-scene-market']],
    ['scene-market', null, ['nav-scene-market']],
    ['plugins', 'gitcode', ['nav-scene-market']],
    ['scene-detail', 'gitcode', ['nav-scene-market']],
    ['plugins', null, ['nav-scene-market']],
    ['issue', null, ['nav-issue']],
    ['plugins', null, ['nav-scene-market']],
  ];
  steps.forEach(function (s) {
    assert.deepStrictEqual(runNav(s[0], s[1]), s[2], 'step view=' + s[0] + ' param=' + s[1]);
  });
});

test('侧栏仍提供 nav-scene-market 市场聚合入口', () => {
  assert.match(INDEX, /id="nav-scene-market"/, 'index.html 应有市场聚合入口');
  assert.match(INDEX, /app\.nav\('scene-market'\)/, '市场入口应触发 nav scene-market');
});

let failed = 0;
for (const [name, fn] of cases) {
  try {
    fn();
    console.log('  \u2713 ' + name);
  } catch (e) {
    failed++;
    console.log('  \u2717 ' + name + '\n    ' + e.message);
  }
}
if (failed) process.exit(1);
console.log('Issue #6378 全部通过 (' + cases.length + '/' + cases.length + ')');