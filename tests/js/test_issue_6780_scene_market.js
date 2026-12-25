/*
 * Issue #6780 — 场景市场入口精简 / 概览结构化介绍 / 摘要书面化 / 用户评论。
 *
 * 断言三块：
 *   1. 「仓库场景」作用域子页签与切换逻辑移除，旧深链收敛到单一场景市场；
 *   2. 概览五段场景介绍（含节点职责/变量）与摘要书面化接线；
 *   3. 用户评论组件接线 list/create，语言包中英文 key 齐备。
 */
const assert = require('assert')
const fs = require('fs')
const path = require('path')
const os = require('os')

const ROOT = path.resolve(__dirname, '../..')
const APP = path.join(ROOT, 'src/api/frontend/app/src')
const VIEW = fs.readFileSync(path.join(APP, 'views/SceneMarket.vue'), 'utf8')
const TPL = VIEW.slice(0, VIEW.indexOf('<script'))
const ENTRY = fs.readFileSync(path.join(APP, 'views/entries/scene-market.js'), 'utf8')
const LIB = path.join(APP, 'lib/plainTextSummary.js')
const ZH = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/zh/skills.json'), 'utf8'))
const EN = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/en/skills.json'), 'utf8'))

let pass = 0
function ok(cond, name) {
  assert.ok(cond, name)
  pass += 1
}

function block(startMarker, endMarker, span) {
  const start = VIEW.indexOf(startMarker)
  assert.ok(start >= 0, '应存在 ' + startMarker)
  const end = VIEW.indexOf(endMarker, start)
  return VIEW.slice(start, end > start ? end : start + span)
}

;(async function main() {
  // ---- 1. 仓库场景作用域移除 + 旧深链兜底 ----
  ok(!/scene_scope_repo/.test(TPL), '模板不再渲染「仓库场景」子页签')
  ok(!/setMarketScope/.test(VIEW), '移除作用域切换函数')
  ok(!/activeScope/.test(VIEW), '移除 activeScope 状态')
  const loadList = block('function loadList()', 'function stale()', 1600)
  ok(/'&scope=official'/.test(loadList), '列表固定按官方市场读取')
  ok(!/scope === 'repo'/.test(loadList), '列表不再有仓库作用域分支')
  ok(!/activeScope\.value !== 'official'/.test(VIEW), '精选请求不再受作用域裁剪')
  ok(/canonicalizeMarketRoute/.test(ENTRY), '旧深链统一收敛函数存在')
  ok(/#scene-market/.test(ENTRY) && /\(repo\|official\)/i.test(ENTRY),
    '识别 #scene-market/repo / :repo 旧深链')
  ok(/scope=\(repo\|official\)/.test(ENTRY), '识别 ?scope=repo 旧参数')
  ok(/replaceState/.test(ENTRY), '旧深链改写为规范路由')

  // ---- 2. 概览五段介绍 + 摘要书面化 ----
  const sections = block('const introSections = computed', 'const commentDraft', 2600)
  for (const key of ['scene_intro', 'slot_steps', 'slot_review', 'slot_nodes', 'slot_products']) {
    ok(new RegExp("tt\\('" + key + "'\\)").test(sections), '五段含 ' + key)
  }
  ok(/slot_scope/.test(sections), '场景介绍段包含适用范围')
  ok(/variableText\.value/.test(sections), '使用方法段包含变量说明')
  ok(/nodeDutyText\.value/.test(sections), '节点职责段由执行流程节点生成')
  ok(/intro_empty/.test(sections), '缺数据段给占位说明')
  ok(/v-for="slot in introSections"/.test(TPL), '模板按 introSections 渲染介绍卡片')
  const vars = block('const sceneVariables = computed', 'const variableText', 1600)
  ok(/preset_custom_fields/.test(vars), '变量来源为 preset_custom_fields')
  ok(/scene_var_default/.test(VIEW) && /scene_var_secret/.test(VIEW),
    '变量展示默认值与敏感标记')
  ok(/secret \? '' : \(f\.default_value \|\| f\.value/.test(vars),
    '敏感变量不展示默认值')
  ok(/sceneSummary\(fullSummary\.value, 90\)/.test(VIEW), '摘要走书面化摘要工具')
  ok(!/plainTextSummary\(raw, 90\)/.test(VIEW), '摘要不再直接取首段纯文本')

  // ---- 3. 用户评论接线 ----
  ok(/scenes\/market\/'[\s\S]{0,120}'\/comments/.test(VIEW) ||
     /\/comments\?page=/.test(VIEW), '评论列表请求接线')
  ok(/G\.API\.post\('\/scenes\/market\/' \+ encodeURIComponent\(detailId\.value\) \+ '\/comments'/.test(VIEW),
    '评论发表请求接线')
  ok(/v-model="commentDraft"/.test(TPL) && /maxlength="1000"/.test(TPL), '评论输入框限 1000 字')
  ok(/comments\.total/.test(TPL) && /comment_empty/.test(TPL), '评论计数与空态渲染')
  ok(/loadMoreComments/.test(VIEW), '评论分页加载')
  ok(/login_required/.test(VIEW), '未登录提示')

  // ---- 4. 语言包中英文 key 齐备 ----
  for (const key of ['slot_nodes', 'intro_empty', 'scene_vars_title', 'scene_var_default',
    'scene_var_optional', 'scene_var_secret', 'scene_var_undescribed',
    'scene_node_fallback', 'comment_failed']) {
    ok(typeof ZH[key] === 'string' && ZH[key], 'zh 缺 key: ' + key)
    ok(typeof EN[key] === 'string' && EN[key], 'en 缺 key: ' + key)
  }
  ok(!('scene_scope_repo' in ZH) && !('scene_scope_repo' in EN), '仓库场景文案已清理')

  // ---- 5. 摘要书面化行为 ----
  const tmp = path.join(os.tmpdir(), 'plainTextSummary-6780-' + process.pid + '.mjs')
  fs.writeFileSync(tmp, fs.readFileSync(LIB, 'utf8'))
  const mod = await import('file://' + tmp)
  const sceneSummary = mod.sceneSummary
  ok(sceneSummary('你可以在项目中搞定发布啦') === '可在项目中完成发布。',
    '口语化措辞书面化并收口句号')
  ok(sceneSummary('先构建，再部署') === '先构建，再部署。', '缺少句末标点补齐')
  ok(sceneSummary('流程 A -> B') === '流程 A，B。', '流程箭头改为陈述停顿')
  ok(sceneSummary('') === '', '空值返回空串')
  ok(sceneSummary('Build the project then deploy') === 'Build the project then deploy.',
    '英文摘要收口英文句号，不写中文句号')
  ok(sceneSummary('Flow A -> B') === 'Flow A, B.',
    '英文摘要把箭头换成英文逗号而不是中文逗号')
  ok(sceneSummary('Ship it!') === 'Ship it!', '英文感叹号保留，不改成中文句号')

  console.log('test_issue_6780_scene_market: ' + pass + ' checks passed')
})().catch((e) => {
  console.error(e.stack || e)
  process.exit(1)
})