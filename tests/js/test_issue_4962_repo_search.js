/*
 * Issue #4962 仓库名称搜索：唯一匹配实现的行为回归
 *
 * 运行：node tests/js/test_issue_4962_repo_search.js
 *
 * 背景：侧边栏「仓库」下拉（shell/js/app.js）、工作台「关联仓库」（DashboardView.vue）
 * 与服务端 ?q=（repos.py::_filter_by_query）此前是三份不同实现，同一个关键词在三处
 * 结果不一致（搜 "gitcode:" 只有侧边栏能命中）。收口后三处共用
 * window.grapeRepoMatchesQuery（shell/js/repo-search.js）。
 *
 * 验证点：
 *   T1 名称/全名/repo_key 任一命中即匹配（含 provider 前缀）
 *   T2 大小写不敏感、去首尾空白；空关键词不过滤
 *   T3 无字段的托管行（repo_key + repo_name 形态）也能按名搜到
 *   T4 不匹配 / 空对象 / null 仓库返回 false（不误命中）
 *   T5 两个消费方（app.js、DashboardView.vue）都走同一实现，不再留本地匹配式
 */
const assert = require('assert');
const path = require('path');
const fs = require('fs');

const ROOT = path.resolve(__dirname, '../..');
const SHELL = path.join(ROOT, 'src/api/frontend/shell');
const APP_JS = path.join(SHELL, 'js/app.js');
const DASH = path.join(ROOT, 'src/api/frontend/app/src/views/DashboardView.vue');
const INDEX = path.join(SHELL, 'index.html');

const matches = require(path.join(SHELL, 'js/repo-search.js'));
let count = 0;
const ok = (cond, msg) => {
  assert.ok(cond, msg);
  count += 1;
};

// T1 三个字段任一命中
const r = { name: 'grape', full_name: 'grape-dev/grape', repo_key: 'gitcode:grape-dev/grape' };
ok(matches(r, 'grape'), 'T1 name/full_name 命中');
ok(matches(r, 'GRAPE'), 'T1 大小写不敏感');
ok(matches(r, 'grape-dev/'), 'T1 owner 段命中');
ok(matches(r, 'gitcode:'), 'T1 provider 前缀命中（此前只有侧边栏能搜到）');
ok(matches(r, 'code:grape-d'), 'T1 repo_key 中间段命中');
ok(matches({ repo_key: 'gitee:o/r', name: 'r' }, 'gitee:'), 'T1 换平台也按 repo_key 命中');

// T2 trim / 空关键词
ok(matches(r, '  grape  '), 'T2 关键词去首尾空白');
ok(matches(r, ''), 'T2 空关键词不过滤');
ok(matches(r, '   '), 'T2 全空白不过滤');
ok(matches(r, null), 'T2 null 关键词不过滤');
ok(matches({ name: '名字' }, '名字'), 'T2 中文名可搜');

// T3 托管行形态（/repos/managed 行可能是 repo_key + repo_name，没有 full_name）
ok(matches({ repo_key: 'gitcode:o/my-repo', repo_name: 'my-repo' }, 'my-repo'),
   'T3 repo_name 形态可搜');
ok(matches({ repoKey: 'gitcode:o/x', fullName: 'o/x' }, 'x'), 'T3 camelCase 字段可搜');

// T4 不误命中
ok(matches(r, 'zzz') === false, 'T4 不命中返回 false');
ok(matches({}, 'grape') === false, 'T4 空对象返回 false');
ok(matches(null, 'grape') === false, 'T4 null 仓库返回 false');

// T5 消费方接线：两处都调用同一实现，且没有残留的本地匹配式
const appSrc = fs.readFileSync(APP_JS, 'utf8');
const dashSrc = fs.readFileSync(DASH, 'utf8');
const indexSrc = fs.readFileSync(INDEX, 'utf8');
ok(appSrc.includes('window.grapeRepoMatchesQuery'), 'T5 侧边栏调用唯一实现');
ok(dashSrc.includes('window.grapeRepoMatchesQuery'), 'T5 工作台调用唯一实现');
ok(/repo-search\.js\?v=\d+/.test(indexSrc), 'T5 index.html 已加载 repo-search.js');
ok(!/fn\.indexOf\(q\)\s*>=\s*0\s*\|\|\s*rk\.indexOf/.test(appSrc),
   'T5 侧边栏不再保留旧的 full_name/repo_key 本地匹配式');
ok(!/\(r\.full_name \|\| ''\)\.toLowerCase\(\)\.includes\(q\)/.test(dashSrc),
   'T5 工作台不再保留旧的 full_name/name 本地匹配式');

console.log(`PASS tests/js/test_issue_4962_repo_search.js (${count} assertions)`);