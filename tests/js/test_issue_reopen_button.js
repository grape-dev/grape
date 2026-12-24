const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/IssuesView.vue'),
  'utf8'
);
const ROUTES = fs.readFileSync(
  path.join(ROOT, 'src/domains/runtime/routes/issues.py'),
  'utf8'
);
const FLOWS = fs.readFileSync(
  path.join(ROOT, 'src/domains/runtime/issues_center.py'),
  'utf8'
);

let count = 0;
function ok(cond, msg) {
  count++;
  assert.ok(cond, msg);
}

const fn = (() => {
  const i = VIEW.indexOf('function reopenTask(');
  assert.ok(i >= 0, '缺少 reopenTask()');
  let d = 0, started = false;
  for (let j = i; j < VIEW.length; j++) {
    if (VIEW[j] === '{') { d++; started = true; }
    else if (VIEW[j] === '}') { d--; if (started && d === 0) return VIEW.slice(i, j + 1); }
  }
  assert.fail('reopenTask 括号不闭合');
})();
ok(
  /API\(\)\.post\('\/issues\/' \+ tk\.id \+ '\/reopen'\)/.test(fn),
  'reopenTask 必须 POST /issues/{id}/reopen（专用端点）'
);
ok(/grapeConfirm\(/.test(fn), '回到处理中必须二次确认（防误触）');
ok(/withTaskLoading\(/.test(fn), 'reopenTask 必须走统一的 loading/toast 包装');

const reopenButtons = VIEW.match(/v-if="(sel|detailView)\.status === 'completed'"/g) || [];
ok(
  reopenButtons.length >= 2,
  '已完成任务的回退按钮应同时出现在列表行与详情栏，实际 ' + reopenButtons.length
);
ok(
  (VIEW.match(/@click="reopenTask\((sel|detailView), \$event\)"/g) || []).length >= 2,
  '两处按钮都要绑 reopenTask'
);

const flows = (() => {
  const i = FLOWS.indexOf('_TASK_STATUS_FLOWS = {');
  assert.ok(i >= 0, '未找到 _TASK_STATUS_FLOWS');
  const j = FLOWS.indexOf('}', i);
  return FLOWS.slice(i, j + 1);
})();
ok(
  !/completed['"]?\s*:\s*\([^)]*processing/.test(flows),
  'completed 不得在通用流转表里放行 processing（会绕过 stage 清空）'
);
ok(
  /completed['"]?\s*:\s*\(\s*['"]pending_review['"]\s*,?\s*\)/.test(flows),
  'completed→pending_review（#1408 受控撤销）必须保留'
);

const ep = (() => {
  const i = ROUTES.indexOf('async def reopen_issue(');
  assert.ok(i >= 0, '缺少 reopen_issue 端点');
  const j = ROUTES.indexOf('\n@router.', i);
  return ROUTES.slice(i, j < 0 ? i + 4000 : j);
})();
ok(/@router\.post\("\/\{issue_id\}\/reopen"/.test(ROUTES), '端点必须是 POST /{issue_id}/reopen');
ok(/cur_status != "completed"/.test(ep), '必须拒绝非 completed 需求（400）');
ok(
  /UPDATE issue SET status='processing', stage='', completed_at=NULL,/.test(ep),
  '必须回 status=processing 并清空 stage/completed_*（否则前端仍判「已完成」）'
);
ok(
  !/urlopen|resolve_a2a_base|api\/a2a/.test(ep),
  '口径 B：端点内不得出现任何 A2A 自动派发（派发语句，不是注释里的「不派发」）'
);
ok(/user_id=\? OR user_id=0/.test(ep), '必须按 owner 过滤（他人需求 404）');

for (const lang of ['zh', 'en']) {
  const loc = JSON.parse(
    fs.readFileSync(
      path.join(ROOT, 'src/api/frontend/shell/locales', lang, 'tasks.json'),
      'utf8'
    )
  );
  for (const k of ['reopen_task', 'reopen_task_message', 'task_reopened_toast']) {
    ok(typeof loc[k] === 'string' && loc[k].length > 0, lang + ' 缺文案键 ' + k);
  }
}
const zh = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/zh/tasks.json'), 'utf8')
);
ok(
  /不会自动重派/.test(zh.reopen_task_message),
  '中文确认文案必须写明「不会自动重派」（否则用户以为点了就自动续跑）'
);

console.log('PASS issue reopen guard (' + count + ' assertions)');