/*
 * Issue #8702 — legacy shell engine meta request must carry auth via API.get.
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const APP_JS_PATH = path.resolve(__dirname, '../../src/api/frontend/shell/js/app.js');
const appJs = fs.readFileSync(APP_JS_PATH, 'utf8');

function fnBody(name) {
  const i = appJs.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('未找到 ' + name);
  let d = 0;
  let started = false;
  for (let j = i; j < appJs.length; j++) {
    if (appJs[j] === '{') {
      d++;
      started = true;
    } else if (appJs[j] === '}') {
      d--;
      if (started && d === 0) return appJs.slice(i, j + 1);
    }
  }
  throw new Error(name + ' 括号不闭合');
}

const loadEngineMeta = fnBody('loadEngineMeta');

async function main() {
  assert.ok(
    !/fetch\s*\(\s*['"`]\/api\/engines\/meta/.test(loadEngineMeta),
    'loadEngineMeta 不得再裸 fetch /api/engines/meta',
  );
  assert.ok(
    /API\.get\(\s*['"`]\/engines\/meta['"`]\s*\)/.test(loadEngineMeta),
    'loadEngineMeta 应通过 API.get(/engines/meta) 携带登录态 Authorization',
  );

  const calls = [];
  const apiStub = {
    get: function (url) {
      calls.push(url);
      return Promise.resolve({
        engines: [
          { canonical: 'opencode', display: { dot_color: '#111111' } },
          { canonical: 'hermes', display: { dot_color: '#8b5cf6' } },
        ],
      });
    },
  };
  const fetchStub = function () {
    throw new Error('loadEngineMeta 不应直接调用 fetch');
  };
  const win = {};
  const runner = new Function(
    'window',
    'API',
    'fetch',
    'return ' + loadEngineMeta,
  )(win, apiStub, fetchStub);

  runner();
  await new Promise(function (resolve) {
    setTimeout(resolve, 0);
  });

  assert.deepStrictEqual(calls, ['/engines/meta']);
  assert.strictEqual(win._ENGINE_META.length, 2);
  assert.strictEqual(win._ENGINE_DOT.opencode, '#111111');
  assert.strictEqual(win._ENGINE_DOT.hermes, '#8b5cf6');

  const failingApi = {
    get: function () {
      return Promise.reject(new Error('401'));
    },
  };
  const winFail = {};
  const runFail = new Function(
    'window',
    'API',
    'fetch',
    'return ' + loadEngineMeta,
  )(winFail, failingApi, fetchStub);
  runFail();
  await new Promise(function (resolve) {
    setTimeout(resolve, 0);
  });
  assert.strictEqual(winFail._ENGINE_META, undefined, '失败时应静默降级');

  console.log('✓ #8702 legacy shell engine meta auth passes');
}

main().catch(function (err) {
  console.error(err);
  process.exit(1);
});