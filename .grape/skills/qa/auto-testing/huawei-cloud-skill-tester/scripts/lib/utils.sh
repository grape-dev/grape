#!/usr/bin/env bash
set -euo pipefail

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  while getopts ":h" opt; do
    case $opt in
      h) echo "用法: source $(basename "$0")  # 作为库 source；直接执行仅打印函数定义"; exit 0 ;;
      \?) exit 1 ;;
    esac
  done
fi

_CONFIG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
[ -z "${PHASE_COUNT:-}" ] && source "$_CONFIG_DIR/config.sh"

export HUAWEI_REGION HUAWEI_SDK_VERSION SDK_VERSION_OVERRIDES
export CLI_ERROR_PATTERNS PARAM_ERROR_KEYWORDS AUTH_ERROR_KEYWORDS
export SKILL_INSTALL_DIR SKILL_PATH_HERMES SKILL_PATH_HCLOUD SKILL_INSTALL_CMD
export HCLOUD_PROFILE_MODE SKILL_DEV_PATH

export PYTHONIOENCODING=utf-8
export PYTHONUTF8=1
export TIMEOUT_CLI TIMEOUT_SDK TIMEOUT_RESEARCH
export OUTPUT_TRUNC_CLI OUTPUT_TRUNC_SDK OUTPUT_TRUNC_ERR

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m'

info()  { echo -e "${CYAN}[INFO]${NC}  $*"; }
pass()  { echo -e "${GREEN}[PASS]${NC}  $*"; }
warn()  { echo -e "${YELLOW}[WARN]${NC}  $*"; }
fail()  { echo -e "${RED}[FAIL]${NC}  $*"; }
step()  { echo -e "${BLUE}[STEP]${NC}  $*"; }
header(){ echo -e "\n${BLUE}══════════════════════════════════════════${NC}"; echo -e "${BLUE}  $*${NC}"; echo -e "${BLUE}══════════════════════════════════════════${NC}"; }

timestamp() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }

write_json() {
  local file="$1"
  local content="$2"
  mkdir -p "$(dirname "$file")"
  if [ -z "$(printf '%s' "$content" | tr -d '[:space:]')" ]; then
    warn "⚠️ write_json: 内容为空，写入 {} 而非空文件 ($file)"
    printf '%s\n' '{}' > "$file"
    return 0
  fi
  printf '%s' "$content" | python3 -m json.tool > "$file" 2>/dev/null || printf '%s\n' "$content" > "$file"
  info "已写入: $file"
}

read_json_field() {
  local file="$1"
  local field="$2"
  python3 -c "
import json, sys
d = json.load(open(sys.argv[1]))
for key in sys.argv[2].replace('][', '][').strip('[]').split(']['):
    key = key.strip(\"'\" + '\"')
    d = d[int(key)] if isinstance(d, list) else d[key]
print(d)
" "$file" "$field" 2>/dev/null || echo ""
}

read_json_verdict() {
  local file="$1"
  read_json_field "$file" "['summary']['verdict']"
}

find_skill_path() {
  local skill_name="$1"
  if [ -d "$skill_name" ] && [ -f "$skill_name/SKILL.md" ]; then
    echo "$skill_name"
    return 0
  fi
  local search_dirs=()
  if [ -n "${SKILL_PATH:-}" ]; then
    search_dirs=("$SKILL_PATH")
  else
    search_dirs=(
      "${SKILL_DEV_PATH:-./skills}"
      "${SKILL_INSTALL_DIR}/huawei-cloud"
      "${SKILL_INSTALL_DIR}"
    )
  fi
  for dir in "${search_dirs[@]}"; do
    local candidate="$dir/$skill_name"
    if [ -d "$candidate" ] && [ -f "$candidate/SKILL.md" ]; then
      echo "$candidate"
      return 0
    fi
  done
  return 1
}

count_skills() {
  local skills_list="$1"
  [ -z "$skills_list" ] && echo 0 && return
  echo "$skills_list" | tr ',' '\n' | wc -l | tr -d ' '
}

ensure_jq() {
  if ! command -v jq &>/dev/null; then
    fail "jq 未安装。请先安装: apt install jq 或 brew install jq"
    exit 1
  fi
}


test_files_dir() {
  local skill_dir="$1"
  local skill_name; skill_name=$(basename "$skill_dir")
  local parent_dir; parent_dir=$(dirname "$skill_dir")
  echo "$parent_dir/${skill_name}-test-files"
}

phases_dir() {
  echo "$(test_files_dir "$1")/phases"
}

reports_dir() {
  echo "$(test_files_dir "$1")/reports"
}

phase_file() {
  local skill_dir="$1"
  local phase_num="$2"
  echo "$(phases_dir "$skill_dir")/phase-${phase_num}-summary.json"
}

ensure_test_files_dir() {
  local tfd; tfd=$(test_files_dir "$1")
  mkdir -p "$tfd/phases" "$tfd/reports"
  echo "$tfd"
}

discover_siblings() {
  local target_dir="$1"; shift

  if [ "${WITHOUT_SIBLINGS:-0}" = "1" ]; then
    return 0
  fi
  local limit="${SIBLING_LIMIT:-5}"
  if [ "$limit" = "0" ]; then
    return 0
  fi

  local target_name parent_dir
  target_name=$(basename "$target_dir")
  parent_dir=$(dirname "$target_dir")

  local existing_set=" $target_dir "
  for p in "$@"; do
    existing_set+="$p "
  done

  local found=()
  for sibling in "$parent_dir"/huawei-cloud-*; do
    [ -d "$sibling" ] || continue

    local sname
    sname=$(basename "$sibling")

    [ "$sname" = "$target_name" ] && continue

    case "$sname" in
      *-test-files|*skill-tester*|*skill-creator*|*new-tester*)
        continue
        ;;
    esac

    [ -f "$sibling/SKILL.md" ] || continue

    case " $existing_set " in
      *" $sibling "*|*" ${sibling%/} "*|*" $parent_dir/$sname "*)
        continue
        ;;
    esac

    found+=("$sibling")
    if [ "${#found[@]}" -ge "$limit" ]; then
      break
    fi
  done

  for s in "${found[@]}"; do
    echo "$s"
  done
}


CRED_REQUEST_SENTINEL="__HUAWEI_SKILL_TESTER_CRED_REQUEST_v1__"

DRYRUN_MODE="${DRYRUN_MODE:-0}"
is_dryrun() { [ "${DRYRUN_MODE:-0}" = "1" ]; }

_scan_env_ak_sk() {
  local ak_var="" sk_var="" name value upper
  while IFS='=' read -r name value; do
    upper="${name^^}"
    [[ $upper != HUAWEI* && $upper != HW* && $upper != HWC* ]] && continue
    if [[ $upper == *_ACCESS_KEY || $upper == *_AK || $upper == _ACCESS_KEY || $upper == _AK ]]; then
      [ -n "$value" ] && ak_var="$value"
    fi
    if [[ $upper == *_SECRET_KEY || $upper == *_SK || $upper == _SECRET_KEY || $upper == _SK ]]; then
      [ -n "$value" ] && sk_var="$value"
    fi
  done < <(env)
  [ -n "$ak_var" ] && { printf -v HUAWEI_ACCESS_KEY '%s' "$ak_var"; export HUAWEI_ACCESS_KEY; }
  [ -n "$sk_var" ] && { printf -v HUAWEI_SECRET_KEY '%s' "$sk_var"; export HUAWEI_SECRET_KEY; }
  [ -n "$ak_var" ] && [ -n "$sk_var" ]
}

_read_hcloud_config_ak_sk() {
  local hcloud_config="${HCLOUD_CONFIG:-$HOME/.hcloud/config.json}"
  [ -f "$hcloud_config" ] || return 1
  local cfg_ak cfg_sk
  cfg_ak=$(python3 -c "
import json, os, sys
try:
    d=json.load(open(sys.argv[1]))
    for p in d.get('profiles',[]):
        if p.get('mode','') in ('AKSK','devcloud','token'):
            v=p.get('accessKeyId') or p.get('ak') or ''
            if v:
                print(v)
                break
except Exception: pass
" "$hcloud_config" 2>/dev/null)
  cfg_sk=$(python3 -c "
import json, os, sys
try:
    d=json.load(open(sys.argv[1]))
    for p in d.get('profiles',[]):
        if p.get('mode','') in ('AKSK','devcloud','token'):
            v=p.get('secretAccessKey') or p.get('sk') or ''
            if v:
                print(v)
                break
except Exception: pass
" "$hcloud_config" 2>/dev/null)
  if [ -n "$cfg_ak" ] && [ -n "$cfg_sk" ]; then
    printf -v HUAWEI_ACCESS_KEY '%s' "$cfg_ak"; export HUAWEI_ACCESS_KEY
    printf -v HUAWEI_SECRET_KEY '%s' "$cfg_sk"; export HUAWEI_SECRET_KEY
    return 0
  fi
  return 1
}

_emit_cred_request_sentinel() {
  {
    echo "$CRED_REQUEST_SENTINEL"
    echo "HUAWEI_CREDENTIALS_REQUIRED"
    echo ""
    echo "Phase 4 / Phase 6 requires live Huawei Cloud API access."
    echo "No HUAWEI*/HW*/HWC* prefixed AK/SK env vars were detected, and no"
    echo "active hcloud CLI profile was found."
    echo ""
    echo "Huawei Cloud Skill Tester NEVER accepts AK/SK via stdin, chat, or any"
    echo "interactive prompt. This script is exiting with code 77 so the calling"
    echo "agent MUST post the three options below to the user (issue comment for"
    echo "grape runs, or the current session otherwise) and wait for their choice."
    echo ""
    echo "===== 给调用方(大模型)的三选项引导 — 请在 issue 评论中原样转述给用户，等待选择其一 ====="
    echo ""
    echo "❓ 需要提供华为云访问凭据（AK/SK）才能继续真实环境测试，请选择以下任一种方式："
    echo ""
    echo "【选项 1】环境变量（适用于机器拥有者）"
    echo "  在当前机器的环境变量中通过 export 方式添加缺失的环境变量（模板见下方），"
    echo "  添加完成后回复确认，测试将自动重新执行。"
    echo ""
    echo "【选项 2】grape 平台通用设置（适用于 grape 环境）"
    echo "  若测试运行于 grape 环境，请在 grape 平台的「通用设置」菜单中配置相应凭据"
    echo "  （Access Key / Secret Key），配置完成后回复确认，测试将重新执行。"
    echo ""
    echo "【选项 3】dryrun/mock 模式继续后续测试流程"
    echo "  以 dryrun/mock 方式继续：运行方设置 DRYRUN_MODE=1 后重新执行（命令见下方），"
    echo "  所有真实 API 用例将被标记为 dryrun 而不是 pass，报告会显式标注该模式。"
    echo ""
    echo "===== 选项 1 的 env-var 设置模板 (copy from here) ====="
    echo ""
    echo "  # Linux / macOS"
    echo "  export HUAWEI_ACCESS_KEY=\"<your-access-key-id>\""
    echo "  export HUAWEI_SECRET_KEY=\"<your-secret-access-key>\""
    echo "  export HUAWEI_REGION=\"cn-north-4\""
    echo ""
    echo "  # Windows PowerShell"
    echo "  \$env:HUAWEI_ACCESS_KEY = \"<your-access-key-id>\""
    echo "  \$env:HUAWEI_SECRET_KEY = \"<your-secret-access-key>\""
    echo "  \$env:HUAWEI_REGION     = \"cn-north-4\""
    echo ""
    echo "===== copy ends ====="
    echo ""
    echo "  # 任何 HUAWEI*/HW*/HWC* 前缀的 *_AK / *_SK / *_ACCESS_KEY / *_SECRET_KEY"
    echo "  # 环境变量对同样被接受；HUAWEI_REGION 可为任意有效华为云区域。"
    echo "  # 也可由用户在自身终端内带外执行 hcloud configure 配置 CLI profile（不在本会话内）。"
    echo ""
    echo "===== 选项 3 的执行方式 ====="
    echo "  DRYRUN_MODE=1 bash run-test-pipeline.sh --skills <name> --phase 4"
    echo "  DRYRUN_MODE=1 bash run-test-pipeline.sh --skills <name> --phase 6"
    echo "  （dryrun 用例 status=dryrun，绝不标记为 pass）"
    echo ""
    echo "This script is now exiting with code 77 as a signal to the calling agent."
    echo "The agent MUST NOT ask the user to type or paste AK/SK in chat."
  } >&2
}

_output_env_var_template() {
  _emit_cred_request_sentinel
}

ensure_ak_sk() {
  if _scan_env_ak_sk; then
    pass "AK/SK 从环境变量读取成功"
    return 0
  fi

  if _read_hcloud_config_ak_sk; then
    pass "AK/SK 从 hcloud 配置读取成功"
    return 0
  fi

  _emit_cred_request_sentinel
  return 77
}

sanitize_and_print_changes() {
  python3 -c "
import json, sys, re

def redact_creds(s):
    pats = [
        (r'--cli-(secret|access)-key=\S+', r'--cli-\1-key=***REDACTED***'),
        (r'(HUAWEI_|HW_|HWC_)?(SECRET_KEY|ACCESS_KEY)=\S+', r'\1\2=***REDACTED***'),
    ]
    for pat, repl in pats:
        s = re.sub(pat, repl, s, flags=re.IGNORECASE)
    return s

d = json.load(sys.stdin)
for c in d:
    rid = c.get('resource_id', '') or 'unknown'
    print(f\"    [{c['change_type']}] {c['resource_type']}/{rid} (用例: {c['tc_id']})\")
    cm = c.get('cleanup_method', {})
    if cm.get('type'):
        cmd = redact_creds(cm.get('command', ''))
        print(f\"      清理方式: {cm['type']}: {cmd}\")
"
}

cleanup_after_test() {
  local all_skill_paths=("$@")
  local has_issues=false

  header "最终清理 — 仅卸 skill 副本，不删测试产物"

  for sp in "${all_skill_paths[@]}"; do
    local tfd; tfd=$(test_files_dir "$sp")
    if [ -d "$tfd" ]; then
      info "  📁 测试产物保留在: $tfd"
    fi
  done

  for sp in "${all_skill_paths[@]}"; do
    local sn; sn=$(basename "$sp")
    local install_target="$SKILL_INSTALL_DIR/$sn"
    local rp_sp rp_it
    rp_sp=$(realpath "$sp" 2>/dev/null || echo "$sp")
    rp_it=$(realpath "$install_target" 2>/dev/null || echo "$install_target")
    if [ "$rp_sp" = "$rp_it" ]; then
      info "  💡 ${sn} 源目录即安装目录，跳过卸载（避免删除技能本身）"
    elif [ -d "$install_target" ]; then
      step "卸载 ${sn} 从 ${SKILL_INSTALL_DIR}..."
      rm -rf "$install_target"
      pass "  ${SKILL_INSTALL_DIR}/${sn} 已卸载"
    fi
  done

  for sp in "${all_skill_paths[@]}"; do
    local p4_file
    p4_file="$(phase_file "$sp" 4)"
    if [ -f "$p4_file" ]; then
      local changes_json
      changes_json=$(python3 -c "
import json, sys
with open(sys.argv[1]) as f:
    p4 = json.load(f)
results = p4.get('result', {}).get('execution_results', [])
changes = []
for r in results:
    for rc in r.get('resource_changes', []):
        changes.append({
            'tc_id': r.get('tc_id', ''),
            'resource_type': rc.get('resource_type', ''),
            'resource_id': rc.get('resource_id', ''),
            'change_type': rc.get('change_type', ''),
            'cleanup_method': rc.get('cleanup_method', {}),
        })
print(json.dumps(changes, indent=2))
" "$p4_file" 2>/dev/null) || changes_json="[]"

      local created_count; created_count=$(echo "$changes_json" | python3 -c "import json,sys; d=json.load(sys.stdin); print(sum(1 for c in d if c.get('change_type')=='created'))" 2>/dev/null || echo 0)
      local modified_count; modified_count=$(echo "$changes_json" | python3 -c "import json,sys; d=json.load(sys.stdin); print(sum(1 for c in d if c.get('change_type')=='modified'))" 2>/dev/null || echo 0)
      local deleted_count; deleted_count=$(echo "$changes_json" | python3 -c "import json,sys; d=json.load(sys.stdin); print(sum(1 for c in d if c.get('change_type')=='deleted'))" 2>/dev/null || echo 0)

      if [ "$created_count" -gt 0 ] || [ "$modified_count" -gt 0 ] || [ "$deleted_count" -gt 0 ]; then
        has_issues=true
        warn "检测到云资源变更:"
        [ "$created_count" -gt 0 ] && warn "  新增 ${created_count} 个资源 — 请登录华为云控制台确认并删除"
        [ "$modified_count" -gt 0 ] && warn "  修改 ${modified_count} 个资源 — 请登录华为云控制台确认状态"
        [ "$deleted_count" -gt 0 ] && warn "  删除 ${deleted_count} 个资源 — 请确认删除是否预期"
        echo "$changes_json" | sanitize_and_print_changes
      fi
    fi
  done

  if ! $has_issues; then
    pass "测试产物已保留在 <skill>-test-files/ 下，skill 副本已卸载"
  fi
  echo ""
}

has_ak_sk() {
  _scan_env_ak_sk && return 0

  local hcloud_config="${HCLOUD_CONFIG:-$HOME/.hcloud/config.json}"
  if [ -f "$hcloud_config" ]; then
    local cfg_ak
    cfg_ak=$(python3 -c "
import json, os, sys
try:
    d=json.load(open(sys.argv[1]))
    for p in d.get('profiles',[]):
        if p.get('mode','') in ('AKSK','devcloud','token'):
            v=p.get('accessKeyId') or p.get('ak') or ''
            if v:
                print(v)
                break
except Exception: pass
" "$hcloud_config" 2>/dev/null)
    [ -n "$cfg_ak" ] && return 0
  fi

  return 1
}
