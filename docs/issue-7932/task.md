# Issue #7932 任务拆解

- [x] 技能物化写入剥离 UTF-8 BOM 并保留原始行尾，写入后校验字节数
- [x] 技能目录文本 BOM 归一化并复用至 skill_sync（委托 skill_materialize），保留行尾，远端同步 hash 幂等
- [x] 沙箱 sink 写入前文本归一化
- [x] 工作区 `.skills/` 路径规范化放行、根符号链接边界与 fd 锚定读取
- [x] 新增套件登记 CI 门禁
- [x] 空结果与磁盘 stat 一致性兜底告警
- [x] ACP fs 读取接入并传递工作区根
- [x] 新增 Linux/Windows 等价路径回归测试并运行相关既有测试
- [x] 自审查、提交、推送并创建 PR
