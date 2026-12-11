# Issue #6395 部署验证：需求单四节点闭环

> 载体 Issue：6395 | 目标基线：`weekly-mys` | 环境：3000 端口三库四进程

## 验证目标

确认一张需求单在场景/流水线中可沿 `vod → issue → coding → qa` 四节点流转，且各节点产生可回读证据。

## 节点流转证据

来源：`grape issues pipeline`（Issue #6395）。

| seq | 节点 | 事件类型 | 状态 | terminal |
|-----|------|----------|------|----------|
| 198219 | vod | issue_opened | completed | true |
| 198220 | vod | a2a_event | completed | true |
| 198221 | issue | a2a_event | completed | true |
| 198225 | vod | cross_scene_handoff | completed | true |
| 198226 | vod | a2a_event | completed | true |
| 198228 | issue | a2a_event | completed | true |
| 198229 | coding | a2a_event | 本次承接 | — |
| qa | qa | a2a_event | 待承接 | — |

- `vod`：需求收敛并跨流水线移交，产出见 Issue 评论。
- `issue`：评级 `ready`、发布 Spec、派发 coding，产出见 Issue 评论。
- `coding`：本次交付（本文档 + PR）。
- `qa`：由 coding 交办后承接，结论回写 Issue。

## 节点可核验产出

- vod：`[VOD Agent]` 需求收敛评论。
- issue：`📋 Spec Document` 与节点级证据评论，标签 `deployment`/`spec-ready`/`triaged`/`运行域-任务编排专用`。
- coding：分支 `feat/issue-6395`、本验证报告、PR（base `weekly-mys`）。
- qa：质量验证结论（待 qa 节点回写）。

## 复验命令

```bash
grape issues pipeline --owner "$REPO_OWNER" --repo "$REPO_NAME" --number 6395 --json-out \
  | jq -r '.segments[]? | "seq=\(.seq) agent=\(.agent) type=\(.event_type) status=\(.status) terminal=\(.terminal)"'
grape scenes detail --scene_id "$GRAPE_SCENE_ID" --json-out | jq -r '.nodes[]?.tag'
```

场景节点核对结果：`vod`、`issue`、`coding`、`qa` 均已编排；`next` 链路 `issue → coding → qa` 可承接。