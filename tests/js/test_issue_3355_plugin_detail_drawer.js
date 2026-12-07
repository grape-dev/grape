/*
 * Issue #3355 — 插件详情契约（2026-12 整页化改造后的重写）
 *
 * 历史：切片1 原契约为右侧抽屉（pm__drawer-mask）。2026-12 导航/详情改造
 * （PR #3058：63693ec44e 整页新开结构，替代 tab 化方案）后，详情改为
 * 整页新开——点卡片 → 列表消失 → 详情页整页渲染，back 返回列表。
 * 本测试断言重写为整页契约，并守护「抽屉残留不回潮」。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const FE = path.resolve(__dirname, '../../src/api/frontend');
const read = (p) => fs.readFileSync(path.join(FE, p), 'utf8');
const MARKET = read('app/src/views/PluginMarketView.vue');
const MARKET_TPL = MARKET.slice(0, MARKET.indexOf('<script'));

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('详情为整页新开结构：detailOpen 时整页渲染详情，列表分支独立', function () {
  assert.ok(/v-if="detailOpen"[\s\S]*pm-detail-page/.test(MARKET_TPL),
    'detailOpen 时应有 pm-detail-page 整页详情');
  assert.ok(/v-if="!detailOpen"/.test(MARKET_TPL),
    '列表应以 v-if="!detailOpen" 与详情互斥（整页替换，非浮层共存）');
});

check('抽屉契约已退役：无 pm__drawer 残留', function () {
  assert.ok(!/pm__drawer-mask/.test(MARKET_TPL), '不应残留抽屉遮罩层');
  assert.ok(!/pm__drawer\b/.test(MARKET_TPL), '不应残留抽屉面板容器');
});

check('整页返回：详情页有返回列表入口', function () {
  assert.ok(/closeDetail/.test(MARKET_TPL), '详情模板应有返回/关闭入口（closeDetail）');
});

check('返回仅复位整页态：detailOpen=false，不重拉列表', function () {
  const i = MARKET.indexOf('function closeDetail(');
  const seg = MARKET.slice(i, i + 500);
  assert.ok(/detailOpen\.value = false/.test(seg), 'closeDetail 应复位 detailOpen');
  assert.ok(!/loadPlugins\(\)/.test(seg), '返回列表不得重拉（保持筛选/滚动状态）');
  assert.ok(/'plugins:' \+ tab\.value/.test(seg), '应复位视图哨兵到列表态');
});

console.log('\n#3355 详情整页契约通过 (' + passed + '/4)');
