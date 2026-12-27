# Issue #7518 任务拆解

- [x] 取证：核对 user_feedback 落库 / 出网请求体 / 回读三段，确认 Python 链路无转码
- [x] 根因定位：MySQL 表字符集继承建库默认，非 utf8mb4 时服端把 CJK 替换为 0x3F
- [x] 修复 1：建表翻译显式钉住 utf8mb4
- [x] 修复 2：注册迁移把存量 `user_feedback` 转 utf8mb4（SQLite 空操作 + post_check）
- [x] 修复 3：转换器出网前校验 + 建单回读逐字符校验，不一致可见失败（标 integrity_failed）
- [x] 回归：agent feedback / IM user feedback 两入口中文 title/body 逐字符相等
- [x] 回归：人为注入 ascii 降级（翻译层/回读）用例转红并可见失败
- [x] 迁移/建表字符集用例