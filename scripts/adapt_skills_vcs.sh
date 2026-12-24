#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SKILLS_DIR="$ROOT_DIR/.grape/skills"

GITHUB_DIFF_SECTION='

## GitHub 与 GitCode 差异对照（重要！）

调用 VCS API 前先确认仓库 provider（由 prompt 的 VCS API Access 段指定），按下表选择正确的参数格式：

| 功能 | GitCode | GitHub |
|------|---------|--------|
| Issue 关闭 | `state="close"` | `state="closed"` |
| labels 格式 | 逗号分隔字符串 `"bug,feature"` | 数组 `["bug","feature"]` |
| assignees | `assignee` 单值字符串 | `assignees` 数组 `["user1"]` |
| Create Issue body | 需带 `repo` 字段 | 不需要（repo 在 URL 里） |
| PR 普通评论 | `POST /pulls/:n/comments` | `POST /issues/:n/comments`（GitHub 把 PR 视为 Issue） |
| Create file | `POST /contents/:path` | `PUT /contents/:path` |
| Update file | `PUT /contents/:path`（需 `sha`） | `PUT /contents/:path`（需 `sha`） |
| Create branch | `POST /branches`（body: `branch_name`, `ref`） | `POST /git/refs`（body: `ref`, `sha`） |
| Delete file | 不支持 | `DELETE /contents/:path` |
| Accept header | 不需要 | `application/vnd.github+json`（必须带！） |
| Create label | form-encoded | JSON body |
| Add labels to issue | 通过 `PATCH /issues/:n` 的 `labels` 字段 | `POST /issues/:n/labels`（专用端点） |
| Rate limit | 400 req/min | 5000 req/hour（认证用户） |
| 关联 Issue | `inner_issue_nums` / `close_related_issue` | PR body 中 `Closes #N` / `Fixes #N` |'

adapted=0
skipped=0

echo "[adapt-vcs] scanning $SKILLS_DIR ..."


find "$SKILLS_DIR" -type f \( -name '*.md' -o -name '*.sh' -o -name '*.py' -o -name '*.js' \) | while IFS= read -r f; do
  _needs_adapt=0
  if grep -q '\$BOT_GITCODE_TOKEN\|BOT_GITCODE_TOKEN' "$f" 2>/dev/null; then _needs_adapt=1; fi
  if grep -q 'USER_GITCODE_TOKEN' "$f" 2>/dev/null; then _needs_adapt=1; fi
  if grep -q 'https://api\.gitcode\.com/api/v5' "$f" 2>/dev/null; then _needs_adapt=1; fi
  if grep -q 'https://gitcode\.com/api/v5' "$f" 2>/dev/null; then
    if grep 'https://gitcode\.com/api/v5' "$f" 2>/dev/null | grep -v 'developer-skill\|2501_91318609' | grep -q .; then _needs_adapt=1; fi
  fi
  if grep -q 'GitCode API' "$f" 2>/dev/null; then _needs_adapt=1; fi
  if grep -q 'gitcode-api-reference\.md' "$f" 2>/dev/null; then _needs_adapt=1; fi
  if grep -q 'gitcode_bot' "$f" 2>/dev/null; then _needs_adapt=1; fi
  if grep -q 'GitCode用户名' "$f" 2>/dev/null; then _needs_adapt=1; fi
  if grep -q 'GitCode 仓库设置\|在 GitCode 仓库设置' "$f" 2>/dev/null; then _needs_adapt=1; fi
  if grep -q '# GitCode API 参考' "$f" 2>/dev/null; then _needs_adapt=1; fi

  if [ "$_needs_adapt" = "0" ]; then
    continue
  fi

  changed=0

  if grep -q '\$BOT_GITCODE_TOKEN' "$f" 2>/dev/null; then
    sed -i 's/\$BOT_GITCODE_TOKEN/\$BOT_TOKEN/g' "$f"
    changed=1
  fi

  if grep -q 'BOT_GITCODE_TOKEN' "$f" 2>/dev/null; then
    sed -i 's/BOT_GITCODE_TOKEN/BOT_TOKEN/g' "$f"
    changed=1
  fi

  if grep -q 'USER_GITCODE_TOKEN' "$f" 2>/dev/null; then
    sed -i 's/USER_GITCODE_TOKEN/USER_TOKEN/g' "$f"
    changed=1
  fi

  if grep -q 'https://api\.gitcode\.com/api/v5' "$f" 2>/dev/null; then
    sed -i 's|https://api\.gitcode\.com/api/v5|\$VCS_API_BASE|g' "$f"
    changed=1
  fi

  if grep -q 'https://gitcode\.com/api/v5' "$f" 2>/dev/null; then
    sed -i '/raw\.gitcode\.com/!{/developer-skill/!{/2501_91318609/!{s|https://gitcode\.com/api/v5|\$VCS_API_BASE|g}}}' "$f"
    changed=1
  fi

  if grep -q 'GitCode API' "$f" 2>/dev/null; then
    sed -i 's/GitCode API/VCS API/g' "$f"
    changed=1
  fi

  if grep -q 'gitcode-api-reference\.md' "$f" 2>/dev/null; then
    sed -i 's/gitcode-api-reference\.md/vcs-api-reference.md/g' "$f"
    changed=1
  fi

  if grep -q 'gitcode_bot' "$f" 2>/dev/null; then
    sed -i 's/gitcode_bot/grape_bot/g' "$f"
    changed=1
  fi

  if grep -q 'GitCode用户名' "$f" 2>/dev/null; then
    sed -i 's/GitCode用户名/VCS用户名/g' "$f"
    changed=1
  fi
  if grep -q 'GitCode 仓库设置' "$f" 2>/dev/null; then
    sed -i 's/GitCode 仓库设置/仓库设置/g' "$f"
    changed=1
  fi
  if grep -q '在 GitCode 仓库设置' "$f" 2>/dev/null; then
    sed -i 's/在 GitCode 仓库设置/在仓库设置/g' "$f"
    changed=1
  fi

  if grep -q 'BOT_GITCODE_TOKEN' "$f" 2>/dev/null; then
    sed -i 's/BOT_GITCODE_TOKEN/BOT_TOKEN/g' "$f"
    changed=1
  fi

  if grep -q '# GitCode API 参考' "$f" 2>/dev/null; then
    sed -i 's/# GitCode API 参考/# VCS API 参考/g' "$f"
    changed=1
  fi

  if [ "$changed" = "1" ]; then
    adapted=$((adapted + 1))
    echo "[adapt-vcs] adapted: ${f#$SKILLS_DIR/}"
  fi
done

find "$SKILLS_DIR" -type f -name 'gitcode-api-reference.md' | while IFS= read -r f; do
  dir="$(dirname "$f")"
  target="$dir/vcs-api-reference.md"

  if [ -f "$target" ]; then
    rm -f "$f"
    echo "[adapt-vcs] removed old (target exists): ${f#$SKILLS_DIR/}"
  else
    mv "$f" "$target"
    echo "[adapt-vcs] renamed: ${f#$SKILLS_DIR/} → vcs-api-reference.md"
  fi

  if ! grep -q 'GitHub 与 GitCode 差异对照' "$target" 2>/dev/null; then
    printf '%s\n' "$GITHUB_DIFF_SECTION" >> "$target"
    echo "[adapt-vcs] appended GitHub diff table: ${target#$SKILLS_DIR/}"
  fi
done

echo "[adapt-vcs] done (adapted=$adapted)"
