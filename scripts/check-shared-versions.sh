#!/bin/bash
declare -A SHARED_FILES=(
  ["tokens.css"]="admin.html,index.html"
  ["app.css"]="index.html,register.html,forgot.html"
  ["i18n.js"]="admin.html,index.html,register.html,forgot.html"
  ["api.js"]="index.html,register.html,forgot.html"
  ["pwd-blocklist.js"]="admin.html,index.html,register.html,forgot.html"
)

FAIL=0
for file in "${!SHARED_FILES[@]}"; do
  consumers="${SHARED_FILES[$file]}"
  IFS=',' read -ra arr <<< "$consumers"
  if [ "${#arr[@]}" -lt 2 ]; then
    echo "WARN: $file 只有 ${#arr[@]} 个消费者，跨页一致性检查无意义"
    continue
  fi
  prev_ver=""
  prev_page=""
  for c in "${arr[@]}"; do
    [ -f "src/api/frontend/shell/$c" ] || continue
    mapfile -t vers < <(grep -oP "${file}\\?v=\\K[0-9a-zA-Z-]+" "src/api/frontend/shell/$c" 2>/dev/null | sort -u)
    if [ "${#vers[@]}" -eq 0 ]; then
      echo "WARN: $c does not reference $file"
      continue
    fi
    if [ "${#vers[@]}" -gt 1 ]; then
      echo "FAIL: $c 内 $file 出现多个版本: ${vers[*]}"
      FAIL=1
      continue
    fi
    ver="${vers[0]}"
    if [ -n "$prev_ver" ] && [ "$ver" != "$prev_ver" ]; then
      echo "FAIL: $file version mismatch: $prev_page=?v=$prev_ver vs $c=?v=$ver"
      FAIL=1
    fi
    prev_ver="$ver"
    prev_page="$c"
  done
done
exit $FAIL