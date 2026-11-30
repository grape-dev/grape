/*
 * Issue #5002：场景详情缺 id 的入口判空 / hash 自愈 / 后端错误分类守卫。
 *
 * 源码级断言（前端为构建产物前的源文件）：
 *   1. app.js nav() 对 scene-detail 缺参回退 scene-market，并 replaceState 改写 hash
 *   2. entries/scene-market.js 不再把缺省 id String() 成 "undefined"
 *   3. SceneMarket.vue detailId 过滤字面量 undefined/null、卡片 @open 守卫、
 *      错误文案按 400/422、404、其他分层并提供返回/重试入口
 *   4. mgmt scenes.py 详情路由按字符串接收，非法 400、不存在 404
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const APP = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/shell/js/app.js'),
  'utf8',
);
const ENTRY = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/entries/scene-market.js'),
  'utf8',
);
const VIEW = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/SceneMarket.vue'),
  'utf8',
);
const SCENES_PY = fs.readFileSync(
  path.resolve(__dirname, '../../src/domains/mgmt/routes/scenes.py'),
  'utf8',
);

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('app.js: scene-detail 缺参回退并自愈 hash', function () {
  assert.ok(/function _isMissingSceneParam\(/.test(APP), '应有 _isMissingSceneParam');
  const i = APP.indexOf("view === 'scene-detail' && _isMissingSceneParam(param)");
  assert.ok(i > 0, 'nav 应有 scene-detail 缺参守卫');
  const seg = APP.slice(i, i + 700);
  assert.ok(/replaceState[\s\S]*#scene-market/.test(seg), '应 replaceState 到 #scene-market');
  assert.ok(/nav\('scene-market'\)/.test(seg), '应回退场景市场');
  assert.ok(/console\.warn/.test(seg), '应保留自愈日志');
});

check('entry: 缺 id 不再 String(undefined) 拼 URL', function () {
  assert.ok(/function isMissingMarketId\(/.test(ENTRY), '应有 isMissingMarketId');
  assert.ok(/String\(marketId\) === 'undefined'/.test(ENTRY), '应识别字面量 undefined');
  assert.ok(/if \(isMissingMarketId\(marketId\)\)/.test(ENTRY), '入口应先判空');
});

check('view: detailId 过滤字面量 undefined/null', function () {
  assert.ok(/function normalizeDetailId\(/.test(VIEW), '应有 normalizeDetailId');
  assert.ok(/s === 'undefined' \|\| s === 'null'/.test(VIEW), '应过滤字面量哨兵');
  assert.ok(/ref\(normalizeDetailId\(props\.initialDetailId\)\)/.test(VIEW), 'detailId 应归一化');
});

check('view: 卡片 @open 守卫空场景对象', function () {
  assert.ok(/function onCardOpen\(s\)/.test(VIEW), '应有 onCardOpen');
  assert.ok(/if \(!s \|\| !s\.id\) return/.test(VIEW), '应守卫空场景对象');
  const count = (VIEW.match(/@open="onCardOpen\(s\)"/g) || []).length;
  assert.strictEqual(count, 2, '精选/全部两处卡片均应走守卫');
});

check('view: 错误文案按状态码分层 + 返回/重试入口', function () {
  assert.ok(/status === 400 \|\| status === 422/.test(VIEW), '400/422 分支');
  assert.ok(/tt\('error_param_missing'\)/.test(VIEW), '400/422 文案');
  assert.ok(/status === 404/.test(VIEW), '404 分支');
  assert.ok(/tt\('error_scene_not_found'\)/.test(VIEW), '404 文案');
  assert.ok(/function retryDetail\(/.test(VIEW), '应有重试入口');
  assert.ok(/@click="retryDetail"/.test(VIEW), '模板应绑重试按钮');
  assert.ok(/@click="backToMarket"/.test(VIEW), '模板应绑返回按钮');
});

check('backend: 字符串接收 + 400/404 错误码', function () {
  assert.ok(
    /def get_scene_market_detail\(market_id: str,/.test(SCENES_PY),
    'market_id 应改为 str 自行解析',
  );
  assert.ok(/SCENE_ID_INVALID/.test(SCENES_PY), '非法 id 应返回 SCENE_ID_INVALID');
  assert.ok(/SCENE_NOT_FOUND/.test(SCENES_PY), '不存在应返回 SCENE_NOT_FOUND');
  assert.ok(/status_code=400/.test(SCENES_PY), '非法 id 应为 400');
  assert.ok(/status_code=404/.test(SCENES_PY), '不存在应为 404');
});

check('app.js: 缺参 toast 走 i18n key（D1 整改，MR !2672）', function () {
  assert.ok(
    /I18N\.t\('common\.invalid_scene_param'\)/.test(APP),
    '场景缺参 toast 必须走 I18N.t(common.invalid_scene_param) 而非硬编码中文',
  );
});

console.log('\n' + passed + ' checks passed');