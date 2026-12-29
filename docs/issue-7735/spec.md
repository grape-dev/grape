# Issue #7735 Spec — worker npm registry 可达性与离线依赖

## 目标
任务工作区支持 npm/pnpm/yarn 依赖源配置（代理/映射/回退镜像）、启动/构建前 registry
可达性探测、可写缓存与按锁文件 seed 缓存，并把 registry/网络不可达归类为 env_degrade
而非代码构建失败。

## 范围
- 进程级注入 npm registry/cache 配置，不修改仓库 `.npmrc`。
- 优先级：显式配置 > 私网 registry 映射 > 回退镜像 > 仓库 `.npmrc` 原值。
- 扫描仓库（含子目录工程）`.npmrc` 的 `registry=`，有限超时探测；不可达告警给出
  registry 地址与覆盖方式，不阻断任务。
- 工作区 `.npm-cache` 可写，按 `package-lock.json` / `pnpm-lock.yaml` / `yarn.lock`
  内容哈希定位 seed 缓存并预热。
- env_degrade 记录支持 npm 子项，与 pre-push 子项并存；仅在探测结果或输出证据成立时
  归类环境不可用，真实编译失败仍为代码失败。

## 验收标准
- [ ] 配置优先级生效，仓库 `.npmrc` 未被改写。
- [ ] `.npmrc` registry 有超时探测；不可达有告警、地址与覆盖方式，不长时间阻塞。
- [ ] 无缓存/有 seed 缓存两条路径可执行：seed 命中复制依赖，无 seed 不报错。
- [ ] env_degrade reasons 可聚合；结果标记环境不可达；证据不足保持代码失败。
- [ ] 新增测试覆盖配置优先级、探测超时/不可达、缓存命中/无缓存、归类正反例。