# Issue #8289 — Pending values（待决策数值）

登记来源：PR #5206 架构守护 B2 Critical（`native_arch.py` 两个新增防御上限无来源）。
整改后已彻底移除固定魔法数上限，改为基于文件大小的结构化校验，不再存在未溯源数值：
取得实际样本分布后，若仍需显式上限，再按五源登记回填数值并更新本表。

## 已移除的魔法数上限

| 原常量/位置 | 原值 | 整改后语义 | 需要的测量依据 |
|---|---|---|---|
| Mach-O fat arch 数量上限 `src/domains/runtime/engine/native_arch.py::read_macho_archs` | `nfat > 64` | 结构化校验：`nfat > 0` 且 `nfat * stride <= 文件剩余字节数`（`file_size - 8`），否则判非法返回空 | `<undecided: 缺 Mach-O fat 样本 arch 数量分布/标准边界确认>`：采集真实浏览器/原生二进制 fat 样本的 arch 数量与表长度分布 |
| PE 头偏移上限 `src/domains/runtime/engine/native_arch.py::read_pe_arch` | `pe_offset > 16 * 1024 * 1024` | 结构化校验：`pe_offset >= 0x40` 且 `pe_offset + 6 <= 文件长度`（读取完整 PE 签名），否则返回空 | `<undecided: 缺 PE 样本 e_lfanew 偏移分布/标准边界确认>`：采集真实 PE 样本偏移分布与文件长度关系 |

## 待测量项

- Mach-O fat 二进制样本：arch 数量分布、fat_arch 表长度与文件大小关系（确认结构化边界
  是否覆盖所有合法样本，是否需要更大的解析缓冲上限）。
- PE 二进制样本：`e_lfanew` 偏移分布与文件长度关系（确认结构化边界不会拒绝合法但偏移
  较大的 PE 样本）。

在测量回填前，结构化校验以文件真实字节数为唯一边界，不引入新的固定数值。