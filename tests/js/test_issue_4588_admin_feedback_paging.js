/*
 * Issue #4588 — 反馈管理页翻页（源码级行为断言）
 *
 * 回归背景（PR #2417 审查 Required-1）：`query()` 把 `page=0` 写死，`turn()` 只改
 * `page.value` 而不进查询串 → 点「下一页」只翻页指示器，列表仍取第一页（反馈数 >20 必现）。
 *
 * 契约（与后端 `GET /api/feedback/list` 0 基分页一致）：
 *   1. 首屏查询串 `page=0`
 *   2. 翻页后查询串带真实页号（`turn(1)` → `page=1`），且列表 items 与第一页不同
 *   3. 改筛选 `reload()` 回第一页（`page=0`），不残留在第 2 页
 *   4. 页号与 size/筛选共存（`page=0&size=20&os=windows&plugin_version=...`）
 *
 * 运行：node tests/js/test_issue_4588_admin_feedback_paging.js
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/AdminFeedback.vue'),
  'utf8'
);
const SCRIPT = /<script setup>([\s\S]*?)<\/script>/.exec(VIEW);
assert.ok(SCRIPT, 'AdminFeedback.vue 应有 <script setup>');
// 去掉 vue 具名 import：沙箱里 ref/reactive/onMounted 由测试注入
const SRC = SCRIPT[1].replace(/^\s*import \{[^}]*\}\s*from\s*'vue'\s*$/m, '');

/* 以「后端 0 基分页」语义作假后端：第 p 页返回 id = p*20+1..p*20+2，共 60 条 */
function mount() {
  const calls = [];
  const api = async (url) => {
    calls.push(url);
    const m = /[?&]page=(\d+)/.exec(url);
    const page = m ? Number(m[1]) : 0;
    return { items: [{ id: page * 20 + 1 }, { id: page * 20 + 2 }], total: 60, stats: {} };
  };
  const ref = (v) => ({ value: v });
  const reactive = (o) => o;
  const defineProps = () => ({ api });
  const onMounted = () => {};
  const fn = new Function(
    'ref', 'reactive', 'defineProps', 'onMounted',
    SRC + '\n; return { query, load, turn, reload, page, items, total, totalPages, filters, size };'
  );
  return { vm: fn(ref, reactive, defineProps, onMounted), calls };
}

/* api 为 async：让挂起的 load() 微任务落地后再断言 */
function flush() {
  return new Promise((resolve) => setImmediate(resolve));
}

const TESTS = [];

TESTS.push(['首屏查询串 page=0', async () => {
  const { vm, calls } = mount();
  await vm.load();
  assert.ok(calls.length >= 1, '首屏应发起一次 list 查询');
  assert.ok(/[?&]page=0(&|$)/.test(calls[0]), `首屏查询串应带 page=0，实际 ${calls[0]}`);
}]);

TESTS.push(['turn(1) 后查询串带 page=1 且 items 换页', async () => {
  const { vm, calls } = mount();
  await vm.load();
  const first = vm.items.value.map((it) => it.id);
  vm.turn(1);
  await flush();
  const last = calls[calls.length - 1];
  assert.ok(/[?&]page=1(&|$)/.test(last), `翻页查询串应带 page=1，实际 ${last}`);
  const second = vm.items.value.map((it) => it.id);
  assert.notDeepStrictEqual(second, first, `第 2 页 items 应与第 1 页不同（首屏 ${first}）`);
  assert.strictEqual(vm.page.value, 1, '页码应停在第 2 页（0 基=1）');
}]);

TESTS.push(['reload() 回第一页（翻页后改筛选不残留第 2 页）', async () => {
  const { vm, calls } = mount();
  vm.turn(2);
  await flush();
  assert.ok(/[?&]page=2(&|$)/.test(calls[calls.length - 1]), 'turn(2) 应请求第 3 页');
  vm.filters.channel = 'dsh';
  vm.reload();
  await flush();
  const last = calls[calls.length - 1];
  assert.ok(/[?&]page=0(&|$)/.test(last), `改筛选后应回第一页，实际 ${last}`);
  assert.ok(/[?&]channel=dsh(&|$)/.test(last), `筛选应进查询串，实际 ${last}`);
  assert.strictEqual(vm.page.value, 0);
}]);

TESTS.push(['查询串页号与 size/筛选共存', async () => {
  const { vm } = mount();
  vm.filters.os = 'windows';
  vm.filters.plugin_version = '1.2.3';
  const qs = vm.query();
  assert.ok(/(^|[?&])page=0(&|$)/.test(qs), `query() 应含 page=0，实际 ${qs}`);
  assert.ok(/size=20/.test(qs), `query() 应含 size，实际 ${qs}`);
  assert.ok(/os=windows/.test(qs) && /plugin_version=1\.2\.3/.test(qs),
    `query() 应带 os/plugin_version 过滤，实际 ${qs}`);
}]);

(async () => {
  console.log('Issue #4588：管理端反馈页翻页契约');
  let passed = 0, failed = 0;
  for (const [name, fn] of TESTS) {
    try {
      await fn();
      passed++;
      console.log('  ✓ ' + name);
    } catch (e) {
      failed++;
      console.log('  ✗ ' + name + '\n      ' + e.message);
    }
  }
  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed) process.exit(1);
})();