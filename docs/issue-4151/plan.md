# Issue #4151 方案设计：销毁点复位 + 取用点防御校验

## 关键判断（为何重试 100% 失效）

`finish()` 的 `finally: self._cleanup()` 是**唯一**的临时目录销毁点，
`_workdir()` 是**唯一**的取用点：

```
finish() #1 → _hermes_rows() → _workdir()=[mkdtemp /tmp/grape-usage-A]
            → _open_sqlite_readonly 拷三件套到 A → 读账本
            finally → _cleanup(): rmtree(A)      # _tmpdir 仍 == A（缺陷）
finish() #2（1.5s 重试） → _workdir(): _tmpdir 非空 → 原样返回 A（目录已不存在）
            → shutil.copy2(path, A/state.db) → ENOENT
            → except → log.warning("copy/open sqlite failed") → return None
            → 采集结果 []（用量少计）
```

所以只需在销毁点复位指针即可让重试回到「重新建目录」的路径；`isdir` 校验是兜底，
覆盖目录被外部清理（tmpwatch/容器清理）与旧实例残留指针两种场景。

## 设计

| 位置 | 改动 | 理由 |
|---|---|---|
| `_cleanup()` | `rmtree` 之后无条件 `self._tmpdir = None` | 不在 `finish()` 的 finally 里复位——销毁与复位同点，任何调用方（含 `collect_usage()`、测试直接调用）都不会漏复位 |
| `_workdir()` | `if not self._tmpdir or not os.path.isdir(self._tmpdir): mkdtemp()` | 复位修主因，`isdir` 兜外部删除；`isdir` 单次 stat 开销可忽略 |
| 回归用例 | 双次 `finish()` 断言第二次返回非空 + 断言 `_tmpdir is None` + 断言无 `copy/open sqlite failed` 告警 | 原 `test_hermes_finish_is_idempotent_no_errno2` 的基线等于当前值，两次都返回 `[]`，只守住「不抛异常」，守不住「采集不空」这一真实缺陷 |

### 兼容性

- `UsageCollector` 公开签名（`start/feed/finish/collect_usage`）与返回口径不变；
- 复位后 `_tmpdir` 为 `None`，下次取用时重建——对「一次性 `collect_usage()`」路径等价；
- 不改变 script 侧 `_report_llm_usage` 的 1.5s 重试时序，也不改变「首次非空即不回退重试」的判定。

### 现有测试为何没拦住

`agent.py::_report_llm_usage` 的重试判定是 `if not usages`，而缺陷下第二次返回的也是空
→ 行为上与「账本确实没有新增」不可区分，只有 WARNING 日志能暴露。故本次回归用例同时断言
「第二次有记录」与「没有 copy/open sqlite failed 告警」两条。