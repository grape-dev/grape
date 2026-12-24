const assert = require('assert');
const path = require('path');
const fs = require('fs');

const root = path.resolve(__dirname, '../..');
const SRC = path.join(root, 'src/api/frontend/app/src/lib/bot-summary.js');

const ZH = {
  'page.bots_none_short': 'bot 未配置（回落用户 PAT）',
  'page.bots_all_inactive': 'bot 全部不可用（回落用户 PAT）',
  'page.col_bots': 'bot 账号数',
  'page.bot_default': '默认',
};

async function load() {
  const code = fs.readFileSync(SRC, 'utf8').replace(/^export\s+/m, '');
  const url = 'data:text/javascript;base64,' + Buffer.from(code + '\nexport { botSummary };\n').toString('base64');
  return import(url);
}

(async () => {
  const { botSummary } = await load();
  const tr = (k) => ZH[k] || k;

  assert.strictEqual(
    botSummary({ provider: 'gitee', bot_accounts: [] }, tr),
    'bot 未配置（回落用户 PAT）',
    '无 bot 行必须说明回落语义，而不是 0'
  );

  assert.strictEqual(
    botSummary({ bot_accounts: [{ username: 'a', status: 'revoked' }, { username: 'b', status: 'invalid' }] }, tr),
    'bot 全部不可用（回落用户 PAT）',
    '吊销/失效行不能被读成"未配置"或"可用"'
  );

  assert.strictEqual(
    botSummary(
      {
        bot_accounts: [
          { username: 'ci-bot', status: 'active', is_default: true },
          { username: 'mirror-bot', status: 'active' },
        ],
      },
      tr
    ),
    'bot 账号数 2 · 默认:ci-bot',
    '计数只数 active，并带默认账号'
  );

  assert.strictEqual(
    botSummary({ bot_accounts: [{ username: 'solo', status: 'active' }] }, tr),
    'bot 账号数 1',
    '没有默认账号时不得留半个"默认:"'
  );

  assert.strictEqual(botSummary({ provider: 'gitlab' }, tr), 'bot 未配置（回落用户 PAT）', '缺 bot_accounts 不得抛');
  assert.strictEqual(botSummary(null, tr), 'bot 未配置（回落用户 PAT）', 'null 平台不得抛');

  assert.strictEqual(
    botSummary({ bot_accounts: [{ username: 'legacy' }] }, tr),
    'bot 账号数 1',
    'status 缺省应视作 active'
  );

  console.log('test_bot_summary: 6 checks passed');
})();