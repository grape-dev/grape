# 版本更新闸门（GET /api/version-gate）

门限真源是运行域 meta（动态：改值即生效、不发版、不重启），键：

```
version_gate:grape-dsh:recommend_min_version
version_gate:grape-dsh:required_min_version
version_gate:grape-kit:recommend_min_version
version_gate:grape-kit:required_min_version
```

值为版本串（如 `1.1.9`）；空串或键不存在 = 该档不设限。

## 判定在客户端

服务端只下发门限，不引入设备/会话状态：

- 安装版本 < `required_min_version` → 功能不可用（持续提醒）
- 安装版本 < `recommend_min_version` → 建议升级（可关闭，约 12h 后再提示）

## 兜底口径

fail-open：键缺失 / 值非法 / 读 meta 异常 → 下发空串 + WARNING，不返 5xx。
这是运营开关不是安全边界——读不到就全员「请升级」的代价更大。

## 复评条件

- 需要按设备/渠道差异化门限 → 引入会话状态前先评估隐私与缓存一致性
- 门限开始承担「安全强制」（如禁掉有漏洞的客户端版本）→ 必须改 fail-closed 并单独设计