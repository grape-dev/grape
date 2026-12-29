# 轻量 QA 执行走查表

> 三个硬东西：head 幂等、验收命令复跑（rc 为准）、一条评论出结论。结论按 `references/comment-templates.md` 的「方案 B · 分级整改清单」写（计数行 + Blocker/Critical/Suggestion 三级 + 未覆盖栏 + 证据折叠）。

## Step 0 · 幂等判定

```bash
python3 scripts/gc.py pr-get --number "$PR_NUMBER" > /tmp/pr.json
python3 - <<'EOF'
import json,os,re
d=json.load(open('/tmp/pr.json',encoding='utf-8'))
head=(d.get('head') or {}).get('sha') or d.get('head_sha') or ''
print('HEAD', head)
print('state', d.get('state'), 'merged', d.get('merged'))
EOF
grape git-repo pulls comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out > /tmp/pc.json || echo "comments: unreadable"
python3 - <<'EOF'
import json
try:
    rows=json.load(open('/tmp/pc.json',encoding='utf-8'))
except Exception:
    rows=[]
rows=rows if isinstance(rows,list) else (rows.get('comments') or rows.get('items') or [])
last=None
for c in rows:
    b=(c.get('body') or '')
    if b.startswith('[QA Agent]'):
        last=b
print('last QA report head:', (__import__('re').search(r'head_sha=([0-9a-f]{7,40})', last or '') or [None,''])[1])
EOF
```

- 当前 head == 上次报告 head → `gc done --next done --result "同 head 已审，未重复"`（幂等，不发新评论）。
- PR `state=merged/closed` → 不审，`gc done --next done`。

## Step 1 · 验收命令复跑（唯一硬判据）

```bash
python3 scripts/gc.py issue > /tmp/issue.json     # 取 VOD 的验收清单
# 逐条执行（示例：从 Issue 里抄出来的 A1/A2/A3）
python3 scripts/gc.py test --cmd "{A1 命令}"
python3 scripts/gc.py test --cmd "{A2 命令}"
python3 scripts/gc.py test --cmd "{A3 命令}"
```

记录：

| 项 | 命令 | rc | 输出尾 |
|---|---|---|---|
| A1 | … | 0 | … |
| A2 | … | 1 | … |

- 任一条 rc≠0 → 结论「不通过」，把该命令与输出尾作为必须修项。
- 命令依赖缺失/要起服务跑不起来 → 记 `unverified`，**不算通过**；在评论写明原因与已尝试命令。

### 三条硬核查（rc 之外）
| 类型 | 怎么查 | 判据 |
|---|---|---|
| 渲染 | 真请求一次（`curl`/`test_client`），看返回体 | 返回体含预期文案/字段，不能只看 200 |
| 状态留存 | 先落一次再取一次（服务端 session 或页面 `localStorage`） | 二次读取能拿到上次值 |
| 去重/归一化 | 看 create/update 返回的对象数组 | `tags == ["work"]` 这类断言，禁止数全表字符串次数 |

## Step 2 · 5 轴审查（每条一句 + 证据）

```bash
grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out > /tmp/files.json || true
python3 - <<'EOF'
import json
try: d=json.load(open('/tmp/files.json',encoding='utf-8'))
except Exception: d={}
rows=d.get('files') if isinstance(d,dict) else d
for f in (rows or [])[:30]:
    print((f.get('filename') or f.get('path')), f.get('additions'), f.get('deletions'))
EOF
```

轴与判据：
- 正确性：验收覆盖 + 明显边界（空值/异常路径）；
- 可读性：命名、死代码、调试残留；
- 架构：是否改了不该改的层 / 引入重复实现；
- 安全：密钥/口令字面量、命令注入、越权；
- 性能：明显 O(n²)、无谓 IO。

每条给 `文件:行` 或命令片段作证据；没证据写「未观察」。

## Step 3 · 一条评论（按 references/comment-templates.md 的「方案 B · 分级整改清单」）

固定五段，顺序不能变：

```bash
cat > /tmp/qa.md <<EOF
[QA Agent] PR 审查结论：{通过 / 不通过} · head {sha 前 7 位}

计数：Blocker {n} ｜ Critical {n} ｜ Suggestion {n} ｜ 验收 {passed}/{total} ｜ 未覆盖 {n}

{一句话结论：能合/不能合 + 最关键证据}

### Blocker（必须修，阻断合入）
| 编号 | 位置 | 问题 | 复现 | 改法 |
|---|---|---|---|---|
| B1 | {文件:行} | {被破坏的契约/行为} | {命令} → {实际} | {最小改法} |

### Critical（本轮必修）
| 编号 | 位置 | 问题 | 复现 | 改法 |
|---|---|---|---|---|
| C1 | {文件:行} | {缺什么} | {命令} → {实际} | {补什么} |

### Suggestion（可选）
| 编号 | 位置 | 问题 | 改法 |
|---|---|---|---|
| S1 | {文件:行} | {观察} | {建议} |

未覆盖：{逐条：能力 + 原因 + 已尝试命令；无则「无」}

<details><summary>证据（验收矩阵 / 5 轴 / 三条硬核查）</summary>
| 验收 | 命令 或 请求 | 期望 | 实测 | 结论 |
|---|---|---|---|---|
| A1 | {命令} | {期望} | {实测} | PASS |
</details>
EOF
python3 scripts/gc.py comment --pr "$PR_NUMBER" --file /tmp/qa.md
```

判据：Blocker = 验收失败/契约破坏/安全或数据风险；Critical = 交付项缺失、测试缺口、边界未处理；Suggestion = 可读性/覆盖率。**只有 Blocker / Critical 阻断**；通过时也要写全五个计数（Blocker 0 / Critical 0）。

## Step 4 · 落地（通过置点 / 不通过打回）

```bash
# 通过 → 置 pending_review（需 tk_；失败在评论补充说明）
grape issues pending-review --issue_id "${GRAPE_ISSUE_ID:?缺 GRAPE_ISSUE_ID}" \
  --json '{"review_points":"验收全绿 + 5 轴无阻塞","references":"PR #'"$PR_NUMBER"'"}' --json-out \
  || echo "pending-review: 403/失败，已评论说明"
python3 scripts/gc.py done --result "验收全绿（rc=0），结论通过，待人工合入。" --next done \
  --actions "幂等;验收复跑;5 轴;评论;pending_review" --artifacts "验收 rc 记录;评论 id"

# 不通过 → 回 coding
cat > /tmp/back.md <<'EOF'
修复请按 PR 评论「必须修」清单逐条处理；修完同命令必须 rc=0。
EOF
python3 scripts/gc.py handoff --to coding --context-file /tmp/back.md
python3 scripts/gc.py done --result "验收 A2 失败（rc=1），已交办 coding。" --next a2a_coding \
  --actions "幂等;验收复跑;5 轴;评论;handoff coding" --artifacts "失败命令;评论 id"
```

## 错误排查

| 现象 | 处置 |
|---|---|
| `pulls comments list` 403 | tk_ 才可读评论：改用 `gc issue` 的 Issue 评论做幂等兜底，报告发 Issue |
| `pending-review` 403 | 无 tk_：评论里写「建议合入（未置点）」，`--next done` |
| 验收命令要起服务 | 起服务再跑；起不来记 `unverified` |
| `gc handoff` exit 3 | 场景无 coding 节点 → 只发评论 + `--next reply_comment` |