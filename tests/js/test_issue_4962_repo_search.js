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

const r = { name: 'grape', full_name: 'grape-dev/grape', repo_key: 'gitcode:grape-dev/grape' };
ok(matches(r, 'grape'), 'T1 name/full_name 命中');
ok(matches(r, 'GRAPE'), 'T1 大小写不敏感');
ok(matches(r, 'grape-dev/'), 'T1 owner 段命中');
ok(matches(r, 'gitcode:'), 'T1 provider 前缀命中（此前只有侧边栏能搜到）');
ok(matches(r, 'code:grape-d'), 'T1 repo_key 中间段命中');
ok(matches({ repo_key: 'gitee:o/r', name: 'r' }, 'gitee:'), 'T1 换平台也按 repo_key 命中');

ok(matches(r, '  grape  '), 'T2 关键词去首尾空白');
ok(matches(r, ''), 'T2 空关键词不过滤');
ok(matches(r, '   '), 'T2 全空白不过滤');
ok(matches(r, null), 'T2 null 关键词不过滤');
ok(matches({ name: '名字' }, '名字'), 'T2 中文名可搜');

ok(matches({ repo_key: 'gitcode:o/my-repo', repo_name: 'my-repo' }, 'my-repo'),
   'T3 repo_name 形态可搜');
ok(matches({ repoKey: 'gitcode:o/x', fullName: 'o/x' }, 'x'), 'T3 camelCase 字段可搜');

ok(matches(r, 'zzz') === false, 'T4 不命中返回 false');
ok(matches({}, 'grape') === false, 'T4 空对象返回 false');
ok(matches(null, 'grape') === false, 'T4 null 仓库返回 false');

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