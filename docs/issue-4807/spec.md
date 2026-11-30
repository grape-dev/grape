# Issue #4807 Spec — 本机无引擎时隐藏本机直连 Worker 设备卡片

## 目标

- 本机探测不到任何已安装引擎时，Worker 设备列表不展示该机器的「本机直连」设备卡片。
- 用户在本机 PATH 新增引擎、被 grape 探测后，同一 hostname 的设备卡片与引擎自动恢复显示且在线。
- 不物理删除设备记录、不产生重复设备、不影响凭据类 worker 设备。

## 范围

### In Scope

- 设备列表读取/返回层按「本机直连设备当前已安装引擎数 > 0」过滤。
- 本机探测持久化口径修正：完整探测快照落库，已卸载引擎 `installed` 回落为 0。
- 恢复复用既有「引擎名 + 主机 + 归属」幂等登记。

### Out of Scope

- 物理删除设备记录、新增删除按钮。
- 凭据类 worker 设备行为变更。
- 探测算法、探测频率改造。

## 方案

1. `_build_runtime_devices`：`credential_id=0` 的 runtime 行仅当 `installed` 为真时参与设备卡片合成，
   未安装/已卸载的残留行不生成卡片（记录保留）。
1b. `_build_runtime_devices` 尾部整卡剔除：真实部署里本机自注册 host 凭据
   （`runtime_credentials.device_name = engine_host()`、`status=active`）会以 `runtimes=[]`
   走过「空设备过滤」的凭据豁免。因此设备视图构建尾部增加判据——设备为本机 host 设备
   （复用单一来源 `engine_mounts_to_credential` / `local_engine_device_name`，不新增裸字符串比较）
   且其挂载引擎中无任何 `installed=1` → 剔除该设备；凭据行与 runtime 行保留，不做物理删除。
   剔除置于「本机设备 health 修正」之后，顺序自洽。
2. 手动刷新与 10 分钟本机探测循环共用 `mgmt/user/local_runtimes.py::probe_and_persist_local_runtimes`
   单一实现：持久化包含未安装引擎的完整快照，使已卸载引擎的 `installed` 标记准确回落 0；
   未安装条目不会新增 runtime 行；对外刷新响应与循环日志仍只计已安装引擎。
   （两处各写一份是本单根因，收口后再改一处不会再次分叉。）
3. 引擎列表 `get_agent_runtimes` 的 `credential_id=0` 分支补 `if not rt.get("installed"): continue`：
   未安装本机行与建库默认种子锚行不展示，DB 行保留（重新探测后 installed 回正、同一行恢复）。
4. 前端 `RuntimesView.vue` 直接消费后端过滤后的设备列表，无客户端二次判断。

## 验收标准

- [ ] 本机无已安装引擎：Worker 设备列表不出现该 hostname 的本机直连卡片。
- [ ] 真实部署形态（本机自注册 host 凭据 `device_name=engine_host()`、active）：本机引擎全部未安装时，
      该凭据设备卡整卡隐藏（凭据行保留），引擎列表 `cid=0`/`installed=0` 行（含种子锚行）不展示。
- [ ] PATH 新增引擎被探测后：同一设备卡片恢复且在线，引擎在线。
- [ ] 本机发现引擎但引擎离线（`installed=1`、`healthy=0`）：引擎卡片与 Worker 设备卡片均不隐藏，
      仅以健康态标记为离线；隐藏判据只认 `installed`（发现/安装），不认在线态。
- [ ] 隐藏/恢复不产生重复设备记录（复用既有幂等键与 runtime 行）。
- [ ] 凭据类 worker 设备行为不受影响（远端 worker 凭据设备不受本机整卡剔除判据影响）。
- [ ] 现有测试通过，新增 12 例覆盖隐藏、恢复、离线保留、凭据设备、手动刷新完整快照、
      周期循环共用落库口径、自注册 host 凭据卡与引擎列表 installed 过滤等路径；
      用例已登记 `.github/workflows/lint.yml`，PR 上可直接复算。