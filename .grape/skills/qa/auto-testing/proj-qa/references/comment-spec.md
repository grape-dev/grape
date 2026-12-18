# 评论规范（proj-qa）

洁净度、证据写法、机读块与发前自检。

## 评论规范（硬要求）

- 不贴代码块、不贴内联命令/代码片段（如 `py_compile`、`python3 -m`、`git diff`）、不贴终端输出与 diff。
- 证据写成「结论 + 回读位置」：例如「A3 PASS：编译通过（exit 0）」「C1 OK：3 文件全新增」；命令与输出留在执行环境。
- 单条人类可读部分 ≤1200 字；超了拆「结论」「清单」两条。
- 机读 JSON 只放隐藏块（`<!-- requirement:v1 | proj-plan | qa-verdict … -->`），且**块内必须是合法 JSON**（C8）；正文出现裸 JSON（含 `"schema"` 或多处 `":`）、`<pre>/<code>` 标签、diff 行（`+++`/`@@`）同样判违规（C6/C7）。
- 发评论前跑 `python scripts/check_comment.py {comment_md}`，**findings=0 才发**；退出 1 就改文案，不许拿 `--allow-missing` 绕过 C1/C4/C6（该开关只用于「本条确实没有机读块」，并要在评论里写明原因）。
