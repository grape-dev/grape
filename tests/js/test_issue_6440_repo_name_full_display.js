/*
 * Issue #6440 仓库列表下拉框无法完整展示仓库名称：展示层回归
 *
 * 运行：node tests/js/test_issue_6440_repo_name_full_display.js
 *
 * 验证点：
 *   T1 侧边栏列表项与已选值允许换行，不再 ellipsis 截断
 *   T2 侧边栏列表项/触发器带完整名称 tooltip
 *   T3 关联选择器选项与已选值同样可读全名（换行 + tooltip）
 *   T4 搜索/来源分组行为不变（过滤函数仍在）
 */
const assert = require('assert');
const path = require('path');
const fs = require('fs');

const ROOT = path.resolve(__dirname, '../..');
const SHELL = path.join(ROOT, 'src/api/frontend/shell');
const APP_JS = path.join(SHELL, 'js/app.js');
const INDEX = path.join(SHELL, 'index.html');
const AGSS = path.join(ROOT, 'src/api/frontend/app/src/components/AGSearchSelect.vue');

const html = fs.readFileSync(INDEX, 'utf8');
const appSrc = fs.readFileSync(APP_JS, 'utf8');
const agss = fs.readFileSync(AGSS, 'utf8');
let count = 0;
const ok = (cond, msg) => {
  assert.ok(cond, msg);
  count += 1;
};

// T1 侧边栏允许换行、去掉 ellipsis（最多两行，超出部分悬浮 title 看全名）
ok(/\.sb-sel \.sb-repopick-label\{[^}]*white-space:normal/.test(html),
   'T1 已选值允许换行');
ok(/\.sb-sel \.sb-repopick-label\{[^}]*-webkit-line-clamp:2/.test(html),
   'T1 已选值最多两行');
ok(!/\.sb-sel \.sb-repopick-label\{[^}]*text-overflow:ellipsis/.test(html),
   'T1 已选值不再 ellipsis');
ok(/\.sb-repopanel\{[^}]*--rp-min-w:200px/.test(html),
   'T1 弹层宽度跟随触发器，窄于左侧菜单');
ok(/\.sb-repoopt-text\{[^}]*white-space:normal/.test(html),
   'T1 列表项文本允许换行');
ok(!/\.sb-repoopt-text\{[^}]*text-overflow:ellipsis/.test(html),
   'T1 列表项文本不再 ellipsis');

// T2 tooltip 全名
ok(/<button type="button" class="sb-repoopt" data-val="' \+ _escOpt\(v\)[\s\S]{0,60}?title="' \+ _escOpt\(text\)/.test(appSrc),
   'T2 侧边栏列表项带全名 title');
ok(/label\.setAttribute\('title', text\)/.test(appSrc),
   'T2 触发器 label 同步全名 title');

// T3 关联选择器全名
ok(/class="agss-option"[\s\S]*?:title="it\.option\.label \|\| it\.option\.name"/.test(agss),
   'T3 关联选择器选项带全名 title');
ok(/:title="selectedLabel \|\| placeholder"/.test(agss),
   'T3 关联选择器已选值带全名 title');
ok(/\.agss-option \{[\s\S]*?white-space: normal/.test(agss), 'T3 选项允许换行');
ok(/\.agss-value \{[\s\S]*?white-space: normal/.test(agss), 'T3 已选值允许换行');
ok(/menuStyle\.value = \{[\s\S]*?width: `\$\{Math\.round\(width\)\}px`/.test(agss),
   'T3 菜单使用确定宽度，避免横向溢出');

// T4 搜索/来源过滤行为不变
ok(/function filterSidebarRepos\(q\)/.test(appSrc), 'T4 侧边栏搜索入口保留');
ok(/_sidebarReposAll\.filter\(function\(r\) \{ return _sidebarRepoMatch\(r, q\); \}\)/.test(appSrc),
   'T4 搜索过滤逻辑保留');
ok(/_sidebarProviders\.indexOf\(_providerOfRepo\(r\)\) >= 0/.test(appSrc),
   'T4 来源筛选逻辑保留');
ok(/filterBranchesByKeyword\(props\.options, keyword\.value\)/.test(agss),
   'T4 关联选择器搜索逻辑保留');

console.log(`issue_6440_repo_name_full_display: ${count} checks passed`);