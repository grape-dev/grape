const assert = require('assert')
const fs = require('fs')
const path = require('path')

const ROOT = path.resolve(__dirname, '../..')
const VIEWS = path.join(ROOT, 'src/api/frontend/app/src/views')
const SCENE = fs.readFileSync(path.join(VIEWS, 'SceneMarket.vue'), 'utf8')
const EVENT = fs.readFileSync(path.join(VIEWS, 'EventView.vue'), 'utf8')
const KNOWLEDGE = fs.readFileSync(path.join(VIEWS, 'KnowledgeView.vue'), 'utf8')
const DASHBOARD = fs.readFileSync(path.join(VIEWS, 'DashboardView.vue'), 'utf8')

let passed = 0
function check(name, fn) {
  fn()
  passed++
  console.log('  ✓ ' + name)
}

function fnBody(source, name) {
  const i = source.indexOf('function ' + name + '(')
  assert.ok(i >= 0, '未找到函数 ' + name)
  let depth = 0
  let started = false
  for (let j = i; j < source.length; j++) {
    if (source[j] === '{') {
      depth++
      started = true
    } else if (source[j] === '}') {
      depth--
      if (started && depth === 0) return source.slice(i, j + 1)
    }
  }
  throw new Error(name + ' 括号不闭合')
}

check('SceneMarket AGENT_META 按角色键索引且 agentMeta 先归一后走 locale', function () {
  assert.match(SCENE, /const AGENT_META = \{[\s\S]*?aligner:[\s\S]*?planner:[\s\S]*?generator:[\s\S]*?validator:[\s\S]*?releaser:/)
  const body = fnBody(SCENE, 'agentMeta')
  assert.match(body, /toRole\(/)
  assert.match(body, /agentText\(/)
  assert.ok(!/AGENT_META\[\s*sk\.tag/.test(body), 'agentMeta 仍按旧标签直查 AGENT_META')
})

check('SceneMarket scopeAgents 值域保持旧 tag，展示文案走角色解析', function () {
  assert.match(SCENE, /const scopeAgents = \['all', 'vod', 'issue', 'coding', 'qa', 'sre'\]/)
  assert.match(SCENE, /scopeAgentLabel\(/)
})

check('EventView 面包屑键按角色归一后查询', function () {
  assert.match(
    EVENT,
    /const PREV_VIEW_CRUMB_KEYS = \{[\s\S]*?aligner:[\s\S]*?planner:[\s\S]*?generator:[\s\S]*?validator:[\s\S]*?releaser:/
  )
  assert.match(EVENT, /PREV_VIEW_CRUMB_KEYS\[toRole\(v\)\]/)
})

check('KnowledgeView 职责描述优先 agentText，旧 key 仅兜底', function () {
  assert.match(KNOWLEDGE, /agentText\(translate, role, 'desc'\)/)
  assert.ok(!/t\(\s*['"]agent_desc_/.test(KNOWLEDGE))
})

check('DashboardView agentDesc 先查 role.* 再回落 desc_*', function () {
  const body = fnBody(DASHBOARD, 'agentDesc')
  assert.match(body, /agentText\(/)
  assert.match(body, /toLegacy\(/)
  assert.match(body, /desc_/)
})

console.log('\n#8141 全部通过 (' + passed + '/' + passed + ')')