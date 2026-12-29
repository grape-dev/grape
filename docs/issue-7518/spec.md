# Issue #7518 需求：反馈 → Issue 中文全链路 UTF-8

来源 Spec：Issue #7518 评论 #211659159（承接刷新版 v2，目标分支 `weekly-mys`）。

## 目标

Feishu/Chat feedback 自动建单链路（采集 → 平台建单 → VCS 同步）全程 UTF-8 直传，
中文 title/body 原样落库、原样回读，不出现 `0x3F` 字符级替换。

## 验收

- `POST /api/feedback`（含 agent / IM-user 两入口）提交中文 title/body 后，建单请求体与
  回读内容逐字符一致，正文 `0x3F` 计数为 0；
- 回归用例覆盖两入口与中文 title/body，断言「逐字符相等」而非「长度相等」；
- 人为注入 ascii 降级即红；
- 建单写入失败或回读不一致时可见失败（日志 + 反馈台账标记），不静默写入损坏内容。

## 不在范围

历史 Issue #35/#36/#37/#40 原文恢复（反馈台账侧人工处理）。