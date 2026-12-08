/**
 * Issue #5393：需求详情页宽屏自适应 + 纵向高度压缩（源码级断言）。
 *
 * 背景：全屏需求详情页 `.isk-detailpage` 固定 max-width:720px，1920 视口两侧
 * 留白过半、单列纵向拉长。A 档把宽度按视口放宽；A 档无法降低纵向高度
 * （.isk-row 单行 nowrap，加宽不降高），故条件启用 B 档两列栅格压缩高度。
 *
 * 运行：node tests/js/test_issue_5393_detailpage_wide_layout.js
 *
 * 验证点：
 *   1. A 档：默认仍 720px；@media (min-width:1600px) 放宽到 min(1200px,92%)，
 *      满足 1920 内容区 ≥1200px 且不溢出。
 *   2. 窄屏：改写只在 ≥1281px 生效，≤1280px 维持 720px 与当前一致。
 *   3. B 档：≥1281px 以 1080px 为基准启用两列栅格，1281 早于 1600 声明，
 *      1600 档可覆盖宽度为 1200px。
 *   4. 只对普通任务详情启用栅格；PR 详情分支（is_pr_event）不带 --grid，
 *      栅格不生效，仅随 A 档宽度放宽。
 *   5. 任务派发详情与 SRE 验收结论并排两栏；详情字段/流水线整行，避免窄列
 *      导致长字段省略率回升。
 */
'use strict'

const test = require('node:test')
const assert = require('node:assert')
const fs = require('node:fs')
const path = require('node:path')

const ROOT = path.resolve(__dirname, '..', '..')
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/IssuesView.vue'),
  'utf8'
)

function declBlock(source, selectorRegex) {
  const m = source.match(selectorRegex)
  assert.ok(m, `缺少选择器：${selectorRegex}`)
  return m[0]
}

const baseDetail = declBlock(VIEW, /\.isk-detailpage\s*\{[^}]*\}/)

function mediaBlock(minWidth) {
  const needle = `@media (min-width: ${minWidth}px) {`
  const start = VIEW.indexOf(needle)
  assert.ok(start >= 0, `缺少 @media (min-width: ${minWidth}px) 块`)
  // 按花括号配对截取完整 @media 块，避免固定窗口截断或串入后续规则造成假通过
  let depth = 0
  let end = start + needle.length - 1
  for (let i = end; i < VIEW.length; i += 1) {
    const ch = VIEW[i]
    if (ch === '{') depth += 1
    else if (ch === '}') {
      depth -= 1
      if (depth === 0) {
        end = i + 1
        break
      }
    }
  }
  assert.ok(end > start, `@media (min-width: ${minWidth}px) 块花括号未闭合`)
  return VIEW.slice(start, end)
}

test('A 档：默认宽度仍是 720px（窄屏与当前一致）', () => {
  assert.match(baseDetail, /max-width:\s*720px/, '基线应保留 max-width:720px')
})

test('A 档：≥1600px 放宽到 min(1200px, 92%)', () => {
  const m = mediaBlock(1600)
  assert.match(
    m,
    /\.isk-detailpage\s*\{[^}]*max-width:\s*min\(1200px,\s*92%\)/,
    '≥1600px 应把 .isk-detailpage 上限设为 min(1200px,92%)'
  )
})

test('窄屏档：改写从 1281px 起，≤1280px 不受影响', () => {
  const wideBreakpoints = [...VIEW.matchAll(/@media\s*\(min-width:\s*(\d+)px\)/g)].map(
    (m) => Number(m[1])
  )
  assert.ok(wideBreakpoints.length >= 1, '应存在至少一个宽度断点')
  const affectingDetail = [
    ...VIEW.matchAll(/@media\s*\(min-width:\s*(\d+)px\)\s*\{[\s\S]*?\.isk-detailpage\s*\{/g)
  ].map((m) => Number(m[1]))
  assert.ok(affectingDetail.length >= 1, '应有断点作用于 .isk-detailpage')
  assert.ok(
    affectingDetail.every((bp) => bp >= 1281),
    `作用于 .isk-detailpage 的断点必须 ≥1281px（实际 ${affectingDetail.join(',')}），` +
      '否则会改变 ≤1280px 的 720px 基线'
  )
})

test('B 档：≥1281px 以 1080px 为基准启用两列栅格', () => {
  const m = mediaBlock(1281)
  assert.match(
    m,
    /\.isk-detailpage\s*\{[^}]*max-width:\s*min\(1080px,\s*92%\)/,
    '≥1281px 应以 1080px 为基准放宽内容区'
  )
  assert.match(
    m,
    /\.isk-detailpage--grid\s*\{[^}]*display:\s*grid/,
    '≥1281px 应为 .isk-detailpage--grid 启用 grid'
  )
  assert.match(
    m,
    /grid-template-columns:\s*repeat\(2,\s*minmax\(0,\s*1fr\)\)/,
    '应为两列等宽栅格'
  )
})

test('档位顺序：1600px 档在 1281px 档之后声明，可覆盖为 1200px', () => {
  const idx1281 = VIEW.indexOf('@media (min-width: 1281px)')
  const idx1600 = VIEW.indexOf('@media (min-width: 1600px)')
  assert.ok(idx1281 >= 0 && idx1600 >= 0, '两档均应存在')
  assert.ok(idx1600 > idx1281, '1600px 档须靠后，确保同元素宽度覆盖为 1200px')
})

test('栅格仅普通任务详情启用，PR 详情分支不带 --grid', () => {
  assert.match(
    VIEW,
    /:class="\{\s*'isk-detailpage--grid':\s*!detailView\.is_pr_event\s*\}"|:class="\{[^}]*isk-detailpage--grid[^}]*!detailView\.is_pr_event/s,
    '详情容器应按 !is_pr_event 条件挂 isk-detailpage--grid'
  )
  const prTemplate = VIEW.slice(
    VIEW.indexOf('v-if="detailView.is_pr_event"'),
    VIEW.indexOf('<!-- 普通任务详情 -->')
  )
  assert.ok(prTemplate.length > 0, '应能切出 PR 详情分支模板')
  assert.ok(
    !/isk-detailpage--grid/.test(prTemplate),
    'PR 详情分支不应出现栅格类（回归：原交互/样式不受两列影响）'
  )
})

test('A 档：详情容器 width:100% 以在 flex 父级下真正撑开', () => {
  assert.match(
    baseDetail,
    /width:\s*100%/,
    '容器是 flex column 子项且 margin:0 auto，必须 width:100% 才能撑满到 max-width'
  )
})

test('并排分组：详情字段与流水线均进入栅格，头部/操作区整行', () => {
  assert.match(
    VIEW,
    /<div class="isk-detail-card" v-html="detailCardHtml"><\/div>/,
    '详情字段卡应作为普通栅格项（与派发卡并排，压缩纵向高度）'
  )
  assert.match(
    VIEW,
    /<div class="isk-pipeline-card">/,
    '流水线卡应作为普通栅格项（与附件卡并排）'
  )
  assert.ok(
    !/isk-dp-span/.test(VIEW.slice(VIEW.indexOf('isk-detailpage'), VIEW.indexOf('<!-- 通用弹窗'))),
    '普通任务详情模板不应再有整行卡，否则纵向高度无法达标'
  )
  assert.match(
    VIEW,
    /isk-detailpage--grid > \.isk-dp-head,[\s\S]*isk-detailpage--grid > \.isk-dp-actions\s*\{[\s\S]*grid-column:\s*1 \/ -1/,
    '头部/操作区应 span 两列'
  )
})

test('栅格内放宽 .isk-row b 占比，补偿半宽列的长字段省略率', () => {
  const m = mediaBlock(1281)
  assert.match(
    m,
    /\.isk-detailpage--grid :deep\(\.isk-row b\)\s*\{[^}]*max-width:\s*7[0-9]%/,
    '半宽列下应放宽 .isk-row b max-width，避免长字段省略率回升'
  )
})

test('任务派发详情卡未加整行类，作为普通栅格项与 SRE 并排', () => {
  const idx = VIEW.indexOf('class="isk-card isk-dispatch-card"')
  assert.ok(idx >= 0, '缺少任务派发详情卡')
  const tag = VIEW.slice(idx, VIEW.indexOf('>', idx))
  assert.ok(!/isk-dp-span/.test(tag), '派发卡不应整行，否则无法与 SRE 并排')
})

console.log('\n#5393 详情页宽屏布局断言通过')