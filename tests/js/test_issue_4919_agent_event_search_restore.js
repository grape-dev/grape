/**
 * Issue #4919：Agent 页面事件历史搜索返回后恢复关键词/页码/结果（源码级断言）
 *
 * 返回路径 = popstate → nav() → renderAgent() 重新挂载 AgentView.vue，组件状态被重建。
 * 本测试守护 sessionStorage 搜索状态持久化与挂载恢复逻辑：
 *  - T1 按「Agent 名称+仓库」组织 key，避免不同页面/仓库串扰
 *  - T2 检索/翻页/改每页条数时写入 keyword/page/pageSize
 *  - T3 关键词清空时清理已保存状态
 *  - T4 onMounted 读取回填并以同条件 reload
 *  - T5 sessionStorage 不可用时 try/catch 降级
 *  - T6 恢复的 pageSize/page 合法性校验（防篡改/旧脏值）
 *
 * 运行：node tests/js/test_issue_4919_agent_event_search_restore.js
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.resolve(__dirname, '..', '..');
const SRC = fs.readFileSync(
  path.join(ROOT, 'src', 'api', 'frontend', 'app', 'src', 'views', 'AgentView.vue'),
  'utf8'
);

function fnBody(name) {
  const i = SRC.indexOf('function ' + name + '(');
  assert.ok(i > -1, `missing function ${name}`);
  let depth = 0,
    started = false,
    out = '';
  for (let j = i; j < SRC.length; j++) {
    const ch = SRC[j];
    out += ch;
    if (ch === '{') {
      depth++;
      started = true;
    } else if (ch === '}') {
      depth--;
      if (started && depth === 0) break;
    }
  }
  return out;
}

test('T1 搜索状态 key 按 Agent 名称 + 仓库隔离', () => {
  assert.match(SRC, /const EVENT_SEARCH_PREFIX = 'agentEventSearch:'/, '缺少搜索状态 key 前缀');
  const body = fnBody('eventSearchKey');
  assert.match(body, /G\.app\.currentRepo\(\)/, 'eventSearchKey 未取当前仓库');
  assert.match(body, /props\.name/, 'eventSearchKey 未用 Agent 名称');
  assert.match(body, /repo\.owner/, 'eventSearchKey 未用仓库 owner');
  assert.match(body, /repo\.name/, 'eventSearchKey 未用仓库 name');
});

test('T2 检索/翻页/改每页条数写入 keyword/page/pageSize', () => {
  const save = fnBody('saveEventSearch');
  assert.match(save, /sessionStorage\.setItem/, 'saveEventSearch 未写 sessionStorage');
  assert.match(save, /JSON\.stringify/, 'saveEventSearch 未序列化状态');
  assert.match(save, /keyword: keyword\.value/, '未保存 keyword');
  assert.match(save, /page: page\.value/, '未保存 page');
  assert.match(save, /pageSize: pageSize\.value/, '未保存 pageSize');
  const reload = fnBody('reload');
  assert.match(reload, /saveEventSearch\(\)/, 'reload（检索/翻页统一入口）未持久化搜索状态');
});

test('T3 关键词清空时清理已保存状态', () => {
  const save = fnBody('saveEventSearch');
  assert.match(save, /keyword\.value\.trim\(\)/, '未判断关键词是否为空');
  assert.match(save, /sessionStorage\.removeItem\(key\)/, '关键词清空时未移除已保存状态');
});

test('T4 onMounted 读取回填并以同条件 reload', () => {
  const restore = fnBody('restoreEventSearch');
  assert.match(restore, /sessionStorage\.getItem\(key\)/, 'restoreEventSearch 未读取 sessionStorage');
  assert.match(restore, /JSON\.parse/, 'restoreEventSearch 未解析状态');
  assert.match(restore, /keyword\.value = saved\.keyword/, '未回填 keyword');
  assert.match(restore, /pageSize\.value = size/, '未回填 pageSize');
  assert.match(restore, /page\.value = Math\.min\(savedPage, totalPages\.value\)/, '未回填 page');
  const mount = SRC.slice(SRC.indexOf('onMounted(function ()'));
  assert.match(mount, /restoreEventSearch\(\)\) reload\(\)/, 'onMounted 未在恢复成功后 reload');
});

test('T5 sessionStorage 不可用时 try/catch 降级', () => {
  assert.match(fnBody('saveEventSearch'), /try \{[\s\S]*\} catch \(e\)/, 'saveEventSearch 缺少 try/catch');
  assert.match(fnBody('restoreEventSearch'), /try \{[\s\S]*\} catch \(e\)/, 'restoreEventSearch 缺少 try/catch');
});

test('T6 恢复的 pageSize/page 合法性校验', () => {
  assert.match(SRC, /const EVENT_PAGE_SIZES = \[10, 20, 50\]/, '缺少合法每页条数白名单');
  const restore = fnBody('restoreEventSearch');
  assert.match(restore, /EVENT_PAGE_SIZES\.indexOf\(size\) > -1/, 'pageSize 未校验是否在 10/20/50 内');
  assert.match(restore, /Number\.isInteger\(savedPage\)/, 'page 未校验为整数');
  assert.match(restore, /savedPage >= 1/, 'page 未校验下界');
  assert.match(restore, /Math\.min\(savedPage, totalPages\.value\)/, 'page 未按 totalPages 收敛上界');
});
