const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const ORGS_VUE = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/Organizations.vue'), 'utf8');
const ORG_ANALYSIS = fs.readFileSync(
  path.join(ROOT, 'src/domains/mgmt/org_analysis.py'), 'utf8');
const ORG_REPOS = fs.readFileSync(
  path.join(ROOT, 'src/domains/mgmt/routes/org_repos.py'), 'utf8');
const REPOS = fs.readFileSync(
  path.join(ROOT, 'src/domains/mgmt/routes/repos.py'), 'utf8');

function check(name, fn) {
  fn();
  console.log('  ✓ ' + name);
}

check('失败横幅持久可见且带重试入口', () => {
  assert.match(ORGS_VUE, /detail\.provision_status === 'failed'/);
  assert.match(ORGS_VUE, /detail\.provision_error/);
  assert.match(ORGS_VUE, /function retryProvision\(/);
  assert.match(ORGS_VUE, /'\/provision\/retry'/);
  assert.match(ORGS_VUE, /retryingProvision\.value = true/);
  assert.match(ORGS_VUE, /detail\.provision_retrying/);
});

check('branches_pending 有等待提示', () => {
  assert.match(ORGS_VUE, /detail\.provision_status === 'branches_pending'/);
  assert.match(ORGS_VUE, /detail\.provision_branches_pending/);
});

check('60s 轮询到期不再误报成功', () => {
  assert.match(ORGS_VUE, /create\.repo_provision_pending/);
  assert.match(ORGS_VUE, /pst !== 'ready' && pst !== 'none'/);
  assert.match(ORGS_VUE, /_poll_exhausted: true/);
  assert.match(ORGS_VUE, /var exhausted = !!\(p && p\._poll_exhausted\)/);
  assert.match(ORGS_VUE, /exhausted \|\| \(pst && pst !== 'ready' && pst !== 'none'\)/);
});

check('升级路径轮询到期不报成功', () => {
  assert.match(ORGS_VUE, /res && res\._poll_exhausted/);
  assert.match(ORGS_VUE, /detail\.upgrade_pending/);
});

check('地图轮询宽限 3s 且有分析/排队汇总', () => {
  assert.match(ORGS_VUE, /const MAP_POLL_GRACE_MS = 3000/);
  assert.match(ORGS_VUE, /const mapProgress = computed/);
  assert.match(ORGS_VUE, /detail\.repo_map_progress/);
});

check('link 分析去抖为单一共享常量', () => {
  assert.match(ORG_ANALYSIS, /ANALYSIS_LINK_DEBOUNCE_SECONDS = 1\.0/);
  assert.match(ORG_REPOS, /delay=org_analysis\.ANALYSIS_LINK_DEBOUNCE_SECONDS/);
  assert.match(REPOS, /delay=org_analysis\.ANALYSIS_LINK_DEBOUNCE_SECONDS/);
  assert.doesNotMatch(ORG_REPOS, /delay=10\.0/);
  assert.doesNotMatch(REPOS, /delay=10\.0/);
});

check('新文案 zh/en key 成对存在', () => {
  const keys = [
    'create.repo_provision_pending',
    'detail.provision_failed_title',
    'detail.provision_failed_fallback',
    'detail.provision_retry',
    'detail.provision_retrying',
    'detail.provision_retry_started',
    'detail.provision_branches_pending',
    'detail.repo_map_progress',
    'detail.upgrade_pending',
  ];
  for (const lang of ['zh', 'en']) {
    const data = JSON.parse(fs.readFileSync(
      path.join(ROOT, `src/api/frontend/shell/locales/${lang}/organizations.json`), 'utf8'));
    for (const key of keys) {
      const [section, name] = key.split('.');
      assert.ok(data[section] && data[section][name],
        `${lang} 缺少 ${key}`);
    }
  }
});

console.log('\norg ux provisioning status: all checks passed');
