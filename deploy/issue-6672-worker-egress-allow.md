# 变更清单（Issue #6672）：worker 出口访问业务 API 探测端点放行

> 执行角色：sre（本链路落地面）。基线：www.grapedev.cn 边缘对 worker 出口 `1.92.126.251` 的 GET `/api/health`、GET `/api/issues/mine` 返回 403 `access forbidden by rule`，导致 `prompt_builder` 业务 API 注入守护永久不可达（约 91 条/h ERROR、fail_streak 30/3）。
> 403 来自边缘访问控制（WAF/ACL 规则），不在仓内 nginx 配置内；仓内 `deploy/nginx-grape*.conf` 无拦截项，本清单面向边缘控制台规则与平台配置。

## 变更一（主修）：边缘规则最小放行

在 www.grapedev.cn 的边缘访问控制（WAF/ACL）中新增精确匹配规则，其余规则不动：

- 动作：allow（放行）
- 源 IP：`1.92.126.251/32`（worker 出口；如出口为网段，按实际网段收敛为最小 CIDR）
- 路径：`/api/health`、`/api/issues/mine`
- 方法：GET
- 优先级：置于拦截规则之前（allow 先于 deny 生效）

生效后验证（worker 出口机执行）：

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://www.grapedev.cn/api/health        # 预期 200
curl -s -o /dev/null -w '%{http_code}\n' https://www.grapedev.cn/api/issues/mine   # 预期 401（鉴权挑战，非 403）
```

## 变更二（备选/并行）：`task_business_api_url` 改内网直连

worker 侧不再穿公网边缘，直接指向 mgmt 内网地址（以实际内网地址/端口替换）：

```sql
-- 平台配置（server-config 表，键 task_business_api_url）
-- 旧值（被拒的公网边缘）: https://www.grapedev.cn
-- 新值（内网直连 mgmt A 进程）: http://<mgmt内网地址>:38080
```

适用于出口网段无法收敛或边缘规则短期不可改的场景；与变更一并行实施可互为冗余。

## 回滚

- 变更一：删除新增 allow 规则（单条，无级联）。
- 变更二：`task_business_api_url` 恢复旧值。

## 验收（放行后 10 分钟窗口）

```promql
sum(count_over_time({job="nginx-error"} |= "access forbidden by rule" [10m]))        # → 0
sum(count_over_time({job="grape-prod",level="error"} |= "injection guard failed" [10m]))  # → 0
```

代码侧（同 PR）：探测 403 标注 `denied`、404/HTML 标注 `frontend_takeover`；回退不再选被拒候选、全部被拒返回 degraded；guard 失败日志 60s 窗口采样——放行未落地期间 ERROR 刷屏也被压缩为每基址每分钟至多 1 条。
