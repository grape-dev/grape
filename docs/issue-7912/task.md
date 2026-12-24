# Issue #7912 任务拆解

- [x] worker systemd 单元 / 启动脚本 / 安装与 edge 启动路径移除 `JWT_SECRET`。
- [x] `_get_verify_secret` 无 kid 回退收口与 `JWT_ALLOW_LEGACY_NOKID` 兼容开关。
- [x] 单测与部署配置断言覆盖各分支。
- [x] 相关测试回归与自审查。
