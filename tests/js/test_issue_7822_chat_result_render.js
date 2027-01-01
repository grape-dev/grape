const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/ChatView.vue'),
  'utf8'
);

function fnBody(name) {
  const i = VIEW.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('missing function ' + name);
  let d = 0;
  let started = false;
  for (let j = i; j < VIEW.length; j++) {
    if (VIEW[j] === '{') {
      d++;
      started = true;
    } else if (VIEW[j] === '}') {
      d--;
      if (started && d === 0) return VIEW.slice(i, j + 1);
    }
  }
  throw new Error(name + ' braces not balanced');
}

function buildApi() {
  const names = [
    'resultList',
    'localizedCodeLabel',
    'nextStepLabels',
    'verdictLabels',
    'evidenceLines',
    'resultSectionValues',
    'normalizeStructuredResult',
    'parseStructuredContent',
    'parseStructuredResult',
    'structuredSummaryText',
    'renderStructuredFields',
    'replaceChatImages',
    'renderStructuredMessage',
    'renderResultText',
    'renderStreamText',
    'renderMsg',
  ];
  const constants =
    "const RESULT_SECTIONS = [\n" +
    "  { key: 'actions', label: 'result.actions' },\n" +
    "  { key: 'artifacts', label: 'result.artifacts' },\n" +
    "  { key: 'next_step', label: 'result.next_step' },\n" +
    "  { key: 'issue_summary', label: 'result.issue_summary' },\n" +
    "  { key: 'conclusion', label: 'result.conclusion' },\n" +
    "  { key: 'verdict', label: 'result.verdict' },\n" +
    "  { key: 'test_evidence', label: 'result.test_evidence' },\n" +
    "];\n" +
    "const RESULT_FIELDS = RESULT_SECTIONS.map(function (sec) { return sec.key });\n" +
    'const AGENT_PREFIX_RE = /^\\[[^\\]]{1,60}\\s+Agent\\]\\s*/i;\n' +
    "const NEXT_STEP_LABEL_KEYS = {\n" +
    "  a2a_issue: 'result.action.a2a_issue', reply_comment: 'result.action.reply_comment',\n" +
    "  a2a_need_clarify: 'result.action.a2a_clarify', a2a_clarify: 'result.action.a2a_clarify',\n" +
    "  done: 'result.action.done', a2a_qa: 'result.action.a2a_qa',\n" +
    "  a2a_review: 'result.action.a2a_review', a2a_coding: 'result.action.a2a_coding',\n" +
    "  a2a_handoff: 'result.action.a2a_handoff',\n" +
    '};\n' +
    "const VERDICT_LABEL_KEYS = {\n" +
    "  pass: 'result.verdict_value.pass', fail: 'result.verdict_value.fail', skipped: 'result.verdict_value.skipped',\n" +
    '};\n';
  const source = constants + names.map(fnBody).join('\n');
  const labels = {
    'result.details': 'Task details',
    'result.actions': 'Actions',
    'result.artifacts': 'Artifacts',
    'result.next_step': 'Next step',
    'result.issue_summary': 'Summary',
    'result.conclusion': 'Conclusion',
    'result.verdict': 'Verdict',
    'result.test_evidence': 'Test evidence',
    'result.list_separator': '; ',
    'result.action.a2a_issue': 'Hand off to Issue',
    'result.action.reply_comment': 'Reply to comment',
    'result.action.a2a_clarify': 'Request clarification',
    'result.action.done': 'Done',
    'result.action.a2a_qa': 'Hand off to QA review',
    'result.action.a2a_review': 'Hand off to re-review',
    'result.action.a2a_coding': 'Hand off to Coding',
    'result.action.a2a_handoff': 'Hand off to another Agent',
    'result.verdict_value.pass': 'Passed',
    'result.verdict_value.fail': 'Failed',
    'result.verdict_value.skipped': 'Skipped',
    'result.evidence.commit': 'Commit',
    'result.evidence.log': 'Execution log',
    'result.evidence.total': 'Test methods',
    'result.evidence.added': 'Added methods',
    'result.evidence.categories': 'Categories',
    stopped: 'stopped',
  };
  const runner = new Function(
    't',
    'esc',
    'renderMarkdown',
    'linkifyIssueNumbers',
    'convMeta2',
    source +
      '\nreturn { parseStructuredResult, structuredSummaryText, renderStructuredFields, renderMsg, renderResultText, renderStreamText };'
  );
  return runner(
    function (key) {
      return labels[key] || key;
    },
    function (s) {
      return String(s == null ? '' : s)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    },
    function (text) {
      return String(text == null ? '' : text);
    },
    function (html) {
      return html;
    },
    { value: { repo_key: 'grape-dev/grape' } }
  );
}

const api = buildApi();

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('structured_result 字段优先解析', function () {
  const msg = {
    role: 'agent',
    content: '[ISSUE Agent] 修复完成',
    structured_result: { actions: ['edit'], conclusion: '修复完成', artifacts: ['PR #1'] },
  };
  const st = api.parseStructuredResult(msg);
  assert.strictEqual(st.conclusion, '修复完成');
  assert.deepStrictEqual(st.actions, ['edit']);
});

check('历史原始 JSON 回执自动解析并取摘要', function () {
  const msg = {
    role: 'agent',
    content:
      '[VOD Agent] ' +
      JSON.stringify({
        actions: ['澄清需求'],
        conclusion: '需要确认部署目标',
        artifacts: [],
        next_step: 'a2a_clarify',
        issue_summary: '待澄清',
      }),
  };
  const st = api.parseStructuredResult(msg);
  assert.ok(st);
  assert.strictEqual(api.structuredSummaryText(msg, st), '[VOD Agent] 需要确认部署目标');
  assert.ok(!api.structuredSummaryText(msg, st).includes('"actions"'));
  const html = api.renderMsg(msg);
  assert.ok(html.includes('Request clarification'));
  assert.ok(!html.includes('a2a_clarify'));
});

check('结构化摘要列表分隔符跟随 locale', function () {
  const msg = {
    role: 'agent',
    content: JSON.stringify({ actions: ['编辑代码', '运行测试'] }),
  };
  const st = api.parseStructuredResult(msg);
  const summary = api.structuredSummaryText(msg, st);
  assert.strictEqual(summary, '编辑代码; 运行测试');
  assert.ok(!summary.includes('；'));
});

check('解析失败回退原文不丢消息', function () {
  const msg = { role: 'agent', content: '[ISSUE Agent] {"actions": ["broken"' };
  assert.strictEqual(api.parseStructuredResult(msg), null);
  const html = api.renderMsg(msg);
  assert.ok(html.includes('{"actions": ["broken"'));
});

check('结构化回执渲染折叠分区且转义字段内容', function () {
  const msg = {
    role: 'agent',
    content: '[ISSUE Agent] 修复完成',
    structured_result: {
      actions: ['修改 <script>'],
      artifacts: ['PR #12'],
      conclusion: '修复完成',
    },
  };
  const html = api.renderMsg(msg);
  assert.ok(html.includes('<details class="cv__result-fields">'));
  assert.ok(html.includes('Actions'));
  assert.ok(html.includes('Artifacts'));
  assert.ok(html.includes('PR #12'));
  assert.ok(html.includes('修改 &lt;script&gt;'));
  assert.ok(!html.includes('修改 <script>'));
  assert.ok(!html.includes('{"actions"'));
});

check('新消息仅正文摘要不混入 JSON', function () {
  const msg = {
    role: 'agent',
    content: '[ISSUE Agent] 已完成修复',
    structured_result: { actions: ['edit'], conclusion: '已完成修复' },
  };
  const html = api.renderMsg(msg);
  assert.ok(html.includes('[ISSUE Agent] 已完成修复'));
  assert.ok(html.includes('Task details'));
  assert.ok(!html.includes('{"actions"'));
});

check('仅 verdict/test_evidence 结构化结果渲染分区不回退 JSON', function () {
  const msg = {
    role: 'agent',
    content: '',
    structured_result: {
      verdict: 'pass',
      test_evidence: { commit_sha: 'abc123', total: 12, added: 3, categories: [{ name: 'api', count: 2 }] },
    },
  };
  const html = api.renderMsg(msg);
  assert.ok(html.includes('Verdict'));
  assert.ok(html.includes('Passed'));
  assert.ok(html.includes('Test evidence'));
  assert.ok(html.includes('Commit: abc123'));
  assert.ok(html.includes('Test methods: 12'));
  assert.ok(html.includes('api (2)'));
  assert.ok(!html.includes('"verdict"'));
});

check('next_step 已知动作映射产品名，未知代码不展示', function () {
  const msg = {
    role: 'agent',
    content: '',
    structured_result: { next_step: 'a2a_clarify', actions: ['确认范围'] },
  };
  const html = api.renderMsg(msg);
  assert.ok(html.includes('Request clarification'));
  assert.ok(!html.includes('a2a_clarify'));
  const unknown = api.renderMsg({
    role: 'agent',
    content: '',
    structured_result: { next_step: 'internal_future_code', actions: ['确认范围'] },
  });
  assert.ok(!unknown.includes('internal_future_code'));
});

check('SSE done/text 原始 JSON 走结构化渲染而非 _html 原始 JSON', function () {
  const raw = JSON.stringify({
    actions: ['修改代码'],
    conclusion: '已完成',
    next_step: 'a2a_qa',
    artifacts: ['PR #9'],
  });
  const doneHtml = api.renderResultText('[ISSUE Agent] ' + raw, null);
  assert.ok(doneHtml.includes('已完成'));
  assert.ok(doneHtml.includes('Hand off to QA review'));
  assert.ok(!doneHtml.includes('"actions"'));
  const streamHtml = api.renderStreamText('[ISSUE Agent] ' + raw);
  assert.ok(streamHtml.includes('Hand off to QA review'));
  assert.ok(!streamHtml.includes('"actions"'));
  const partial = api.renderStreamText('[ISSUE Agent] {"actions": ["broken"');
  assert.strictEqual(partial, '');
  const bubbleHtml = api.renderMsg({ role: 'agent', _html: doneHtml });
  assert.ok(bubbleHtml.includes('Hand off to QA review'));
  assert.ok(!bubbleHtml.includes('"actions"'));
});

console.log('\nissue7822_chat_result_render passed (' + passed + '/9)');