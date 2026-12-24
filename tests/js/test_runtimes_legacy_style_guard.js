/*
 * Agent 运行时页样式看护（源码级断言，零依赖）
 *
 * 本页自锁调色板，并保留若干自己的形态（搜索框、添加设备、卡片左侧状态条）。
 * 按钮的几何与配色归 app.css 的按钮皮肤，页内不得再写 .bt 覆盖——
 * 一旦回退成页内药丸/蓝色，工具栏会与全站脱节，这里钉成守卫。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(path.join(ROOT, 'src/api/frontend/app/src/views/RuntimesView.vue'), 'utf8');
const BRIDGE = fs.readFileSync(path.join(ROOT, 'src/api/frontend/app/src/styles/bridge.css'), 'utf8');

let count = 0;
function ok(cond, msg) {
  count++;
  assert.ok(cond, msg);
}

function block(src, sel) {
  const i = src.indexOf(sel + ' {');
  assert.ok(i >= 0, '未找到样式块 ' + sel);
  const j = src.indexOf('}', i);
  return src.slice(i, j + 1);
}

function fnBody(name) {
  const i = VIEW.indexOf('function ' + name + '(');
  assert.ok(i >= 0, '未找到 ' + name);
  let depth = 0, started = false;
  for (let j = i; j < VIEW.length; j++) {
    const c = VIEW[j];
    if (c === '{') { depth++; started = true; }
    else if (c === '}') { depth--; if (started && depth === 0) return VIEW.slice(i, j + 1); }
  }
  assert.fail('未闭合 ' + name);
}

// 0. 本页自锁旧调色板/几何：不得再被 apple 主题 token 覆盖
const rtvRoot = block(VIEW, '.rtv');
ok(rtvRoot.indexOf('--r2: 18px') >= 0, '本页卡片圆角应与旧页 apple 主题一致（--r2 18px）');
ok(rtvRoot.indexOf('--b: #e3e6ee') >= 0, '本页应锁旧描边色 #e3e6ee');
ok(rtvRoot.indexOf('--sh: 0 1px 3px') >= 0, '本页应锁旧投影');

// 1. 搜索框：旧形态是「输入框 + 独立按钮」两个方框拼接，整组不带边框/药丸圆角
const searchGrp = block(VIEW, '.rtv-searchgrp');
ok(searchGrp.indexOf('999px') < 0, '搜索组不应再是整组药丸（出现 999px）');
ok(searchGrp.indexOf('border:') < 0, '搜索组旧形态没有整组边框');
const searchInput = block(VIEW, '.rtv-search');
ok(searchInput.indexOf('border-radius: 10px 0 0 10px') >= 0, '搜索输入框左半 10px 圆角缺失');

// 2. 添加设备：旧形态是蓝紫渐变 10px 圆角，非实心 accent 药丸
const addBtn = block(VIEW, '.rtv-addbtn');
ok(addBtn.indexOf('linear-gradient(135deg, #3b82f6, #8b5cf6)') >= 0, '添加设备应保留旧蓝紫渐变');
ok(addBtn.indexOf('border-radius: 10px') >= 0, '添加设备应为 10px 圆角（非药丸）');

// 3. 卡片：旧形态是左侧 3px 状态描边 + 仅右侧圆角
const ecard = block(VIEW, '.rtv-ecard');
ok(ecard.indexOf('border-left: 3px solid') >= 0, '引擎卡片缺少 3px 左侧状态描边');
ok(ecard.indexOf('border-radius: 0 var(--r2) var(--r2) 0') >= 0, '引擎卡片应为「左侧直角、右侧圆角」旧形态');

// 4. 全局按钮语言不得再套住本页自绘控件（否则药丸 999px 会盖过页内几何）
const geoList = BRIDGE.slice(BRIDGE.indexOf('按钮语言'), BRIDGE.indexOf('/* 主按钮级别'));
ok(geoList.indexOf('.rtv-searchbtn') < 0, 'bridge.css 全局几何规则不应再作用 .rtv-searchbtn');
ok(geoList.indexOf('.rtv-addbtn') < 0, 'bridge.css 全局几何规则不应再作用 .rtv-addbtn');

// 5. 引擎卡在线 = 3px 绿条（旧页口径）；Workers 在线仍是 1px 中性描边
const clb = fnBody('cardLeftBorder');
ok(/borderLeft: '3px solid ' \+ \(RUNTIME_COLOR\[h\]/.test(clb), '引擎卡应统一 3px 状态色左边条（含在线绿条）');
ok(VIEW.indexOf('workerCardBorder(d)') >= 0, '设备卡应走 workerCardBorder（在线不出彩条）');
ok(/boxShadow: ABNORMAL_RING/.test(clb), '异常/离线引擎卡应带整卡红圈（旧页 0 0 0 1px var(--r)）');
const wcb = fnBody('workerCardBorder');
ok(wcb.indexOf('borderLeft: s.borderLeft') >= 0 && wcb.indexOf('boxShadow') < 0, '设备卡不得带整卡红圈');

// 6. 工具栏按钮不做页内覆盖：几何与配色走 app.css 的按钮皮肤，页内只保留布局
ok(!/\.rtv :is\(\.bt/.test(VIEW), '页内不得再对 .bt 家族写几何/配色覆盖（皮肤归全局）');
ok(!/\n\.rtv \.bt-p \{/.test(VIEW), '页内不得再改写主按钮配色');
ok(!/\.rtv \.bt-r \{/.test(VIEW), '页内不得再改写危险按钮配色');
const zh = fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/zh/runtimes.json'), 'utf8');
ok(/"search_placeholder"/.test(zh), 'zh 语言包必须含 runtimes.search_placeholder');

// 7. 设备卡操作按钮（改名/吊销/范围）压回旧页 inline 口径
ok(VIEW.indexOf('.rtv .rtv-wbtn') < 0, '设备卡按钮不得再单独压几何，跟随 .bt 家族（旧页 13px 药丸）');

// 8. 模板不得残留裸 ">" 文本节点（会渲染成「在线 > 本机」这种无意义箭头）
ok(!/-->\s*>\s*</.test(VIEW), '模板注释后残留了裸 ">" 文本节点');

// 9. 暗色档：本页自锁 token 必须自带暗色变体，否则暗色模式下页面永远停在浅色
//    （2026-11-18 用户报「暗色下 Engines/Workers 卡片还是白底」）
//    2026-11-20：卡片暗色值由 #1c1c1e 校准到壳同源 #303033（卡片必须比页面底
//    #232326 亮一档，否则是「凹进去」）。契约不变：暗色变体必须存在，只改取值。
ok(
  /:root\[data-theme-mode='dark'\]\s*\.rtv\s*\{[\s\S]{0,400}--c:\s*#303033/.test(VIEW),
  '自锁 token 缺 data-theme-mode=dark 的暗色变体（卡片会保持白底）',
);
ok(
  /prefers-color-scheme:\s*dark[\s\S]{0,200}:root\[data-theme-mode='auto'\]\s*\.rtv\s*\{[\s\S]{0,400}--c:\s*#303033/.test(VIEW),
  'auto 模式缺 prefers-color-scheme:dark 的暗色变体',
);

// 10. 暗色档的徽章：pastel 徽章压成「同色系低透明度底 + 提亮字」。
//     契约：①徽章底色必须来自 --tag；②暗色两档淡底固定 20%（再抬会把 400 档字色对比压到 3.2 以下）
//     并加同色 inset 环。
ok(
  /\.rtv-hbadge\s*\{[\s\S]{0,220}background:\s*color-mix\(in srgb, var\(--tag/.test(VIEW),
  '健康徽章底色必须由 --tag 派生（暗色档靠 --rtv-ok 提档）',
);
const BADGE_DEEP = 'background: color-mix(in srgb, var(--tag, var(--t3)) 20%, transparent)';
ok(
  VIEW.split(BADGE_DEEP).length - 1 === 2,
  '暗色两档（dark + auto/media）都要把徽章淡底抬到 26%',
);
const BADGE_RING =
  'box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--tag, var(--t3)) 38%, transparent)';
ok(
  VIEW.split(BADGE_RING).length - 1 === 2,
  '暗色两档徽章都要带同色 inset 环（否则淡底糊在深卡上看不出色）',
);
ok(
  /\.rtv-sbadge\.global\s*\{[^}]*--tag:\s*var\(--rtv-sc-global\)/.test(VIEW),
  '范围徽章 global 应取 --rtv-sc-global（暗色档由该变量提档到 #60a5fa）',
);

// 11. 凭据卡「沙箱平台」行（2026-11-18 用户两轮反馈：先说紫色不好看，再裁定「去掉链接，
//     点旁边的详情按钮就可以了」）。终态：平台名是只读文本（var(--t2)），行内不再有 <a> / ↗，
//     进平台页只走右侧「详情」按钮；同族一次性滤净：视图内不得再有 color: #6d28d9。
ok(
  /\.rtv-plat-name\s*\{[^}]*color:\s*var\(--t2\)/.test(VIEW),
  '平台名应是只读文本（次级文字色 var(--t2)）',
);
ok(
  !/rtv-plat-link/.test(VIEW),
  '平台名不得再做成行内链接（2026-11-18 用户裁定：进平台页只走右侧「详情」按钮）',
);
const PLAT_ROW = VIEW.slice(VIEW.indexOf('rtv-wcard-plat'), VIEW.indexOf('rtv-wcard-engines'));
ok(
  PLAT_ROW.indexOf('<a') === -1 && PLAT_ROW.indexOf('↗') === -1,
  '卡片平台行不得残留 <a> 或 ↗ 外链标记',
);
ok(
  /class="bt bt-o bt-s rtv-plat-btn"[\s\S]{0,200}gotoProviderDetail\(d\.provider_id\)/.test(VIEW),
  '详情按钮必须保留并仍调用 gotoProviderDetail(provider_id)',
);
ok(
  !/color:\s*#6d28d9/i.test(VIEW),
  '视图内不得再有 color: #6d28d9（紫色已从沙箱平台行整族移除）',
);

// 12. 暗色刺眼两处（2026-11-20 主人两轮反馈）：
//     ①「有问题机器的红框对比度太高」：整卡 1px 环 + 3px 左条改走语义变量
//        --ring / --bar-bad —— 浅色档=原口径（var(--r) 纯红），暗色档压暗到 40% / 55%↔卡片；
//     ②「一键加回按钮风格不一致」：它原先是实心 accent 药丸，夹在一排「淡底+同色字」徽章里，
//        改回徽章同族（淡底 + 同色字 + 同色 inset 环），暗色档字色再提亮一档。
ok(
  /const ABNORMAL_RING = 'var\(--sh\), var\(--ring\)'/.test(VIEW),
  '整卡红环应由 --ring 语义变量给出（否则暗色压不下去）',
);
ok(
  /\.rtv \{[\s\S]{0,2000}--ring: 0 0 0 1px var\(--r\);/.test(VIEW),
  '浅色档 --ring 必须等于原口径 0 0 0 1px var(--r)',
);
const RING_DARK = '--ring: 0 0 0 1px color-mix(in srgb, var(--r) 40%, transparent);';
const BAR_DARK = '--bar-bad: color-mix(in srgb, var(--r) 55%, var(--c));';
ok(VIEW.split(RING_DARK).length - 1 === 2, '暗色两档（dark + auto）都要把红环压到 40%');
ok(VIEW.split(BAR_DARK).length - 1 === 2, '暗色两档都要把 3px 红左条压到 55%↔卡片');
const readd = block(VIEW, '.rtv-readd');
ok(readd.indexOf('background: var(--a);') < 0, '一键加回不得再用实心 accent 底（与徽章不是一套语言）');
ok(
  readd.indexOf('background: color-mix(in srgb, var(--a) 12%, transparent)') >= 0 &&
    readd.indexOf('color: var(--a)') >= 0,
  '一键加回应取徽章同族：淡底 + 同色字',
);
ok(
  VIEW.split('color: color-mix(in srgb, var(--a) 55%, #fff);').length - 1 === 2,
  '暗色两档一键加回字色要提亮（实心 #0a84ff 在深底上只有 2.9:1）',
);

console.log('PASS runtimes legacy style guard (' + count + ' assertions)');