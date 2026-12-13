#!/usr/bin/env bash
# Issue #5370：codearts run 模式 KERNEL_DATA_DIR 启动期自愈（单一实现）
#
# 缺陷（dev-zj 代码 + 实机取证双向确认）：
#   平台在 src/domains/runtime/engine/agent.py::_prepare_codearts_data_dir 为每个任务
#   预写 per-task 数据目录（/var/cache/codearts-tasks/<task>/cli-data，global.json 里
#   edit/write/external_directory_write=allow），并把该目录注入 env["KERNEL_DATA_DIR"]。
#   但引擎实际由华为安装器生成的 wrapper（~/.codeartsdoer/installers/codearts）启动，
#   该文件无条件 `export KERNEL_DATA_DIR="$HOME/.codeartsdoer/cli-data"`，覆盖平台注入值
#   → CLI 读宿主机 global.json（一律 ask），无 TTY 无人确认 → Write/Edit 全被拒；
#   bash 走 --auto 不受该闸门约束，于是「bash 正常、落盘全拒、任务仍 completed 零产出」。
#
# 修复（方案 A，Issue #5370 Spec）：
#   把 wrapper 的该行改写为默认值语义
#       KERNEL_DATA_DIR="${KERNEL_DATA_DIR:-$HOME/.codeartsdoer/cli-data}"
#   平台注入优先；未注入时默认值仍是宿主机目录 —— 与修复前行为逐字等价。
#
#   - 改写保留原 RHS（PR #2879 QA CS5-16）：默认值取该行原有的值（去外层引号），
#     不硬编码 $HOME/.codeartsdoer/cli-data —— 自定义默认目录不得被静默替换；
#     行尾内联注释一并保留。空/非常规 RHS 记 warning 并回退标准默认值。
#   - 判定语义（PR #2879 QA CS3-08）：只要存在任一无条件赋值行就判 unconditional
#     并逐行改写（运行时 shell 的「最后一条赋值生效」——若前面有无条件 export、
#     后面才是 default 行，注入值仍被覆盖；只认 default 行存在即合规会漏掉该形态）。
# 幂等：已合规（`${KERNEL_DATA_DIR:-` 默认值语义）直接 no-op；只有无条件 export/赋值行被改写。
# 固化（单一实现，禁止各处各写一份）：
#   - scripts/install-worker.sh（安装/升级期，section 5.8b）
#   - scripts/start-worker.sh（每次启动）
#   - deploy/systemd/grape-worker-server.service 的 ExecStartPre（每次启动）
#   codearts 重装/镜像重建会覆盖 wrapper，三处复用本文件的同一函数 → 每次启动自愈，
#   不依赖一次性热修。
#
# 回滚开关：CODEARTS_PER_TASK_DATA=0 → 本函数 no-op（平台不再注入 per-task 目录，
#   wrapper 默认值语义与修复前行为一致；供灰度中快速止损）。
#
# 环境变量：
#   CODEARTS_WRAPPER                wrapper 路径（默认 ~/.codeartsdoer/installers/codearts）
#   CODEARTS_INSTALL_DIR            codearts 安装根（默认 $HOME/.codeartsdoer；Issue #6728，
#                                   路径来源统一 $HOME 或显式配置，不写死用户 home）
#   CODEARTS_DEFAULT_CLI_DATA       wrapper 默认数据目录（默认 $HOME/.codeartsdoer/cli-data）
#   CODEARTS_PER_TASK_DATA          =0 时跳过本补丁（回滚开关）
#
# 退出码：0 = 已合规 / 已改写 / wrapper 不存在或无需处理；1 = 改写后自检仍未合规。
#   systemd 侧用 `ExecStartPre=-...` 忽略失败（第三方文件问题不得阻断 worker 启动）。
# Issue #6728：wrapper target 存在性自检只告警不改变退出码（回滚态同样告警），
#   与 ExecStartPre=- 的「不阻断」语义一致。

CODEARTS_PER_TASK_DATA_ENV="CODEARTS_PER_TASK_DATA"

_codearts_provision_log() {
  echo "[codearts-provision] $*"
}

_codearts_wrapper_path() {
  if [ -n "${CODEARTS_WRAPPER:-}" ]; then
    printf '%s\n' "$CODEARTS_WRAPPER"
  elif [ -n "${CODEARTS_INSTALL_DIR:-}" ]; then
    printf '%s\n' "$CODEARTS_INSTALL_DIR/installers/codearts"
  else
    printf '%s\n' "$HOME/.codeartsdoer/installers/codearts"
  fi
}

_codearts_default_cli_data() {
  if [ -n "${CODEARTS_DEFAULT_CLI_DATA:-}" ]; then
    printf '%s\n' "$CODEARTS_DEFAULT_CLI_DATA"
  else
    printf '%s\n' "$HOME/.codeartsdoer/cli-data"
  fi
}

# per-task 数据目录开关：=0/false/off/no 时视为回滚态（本补丁 no-op）。
_codearts_per_task_enabled() {
  case "${CODEARTS_PER_TASK_DATA:-1}" in
    0|false|FALSE|off|OFF|no|NO) return 1 ;;
    *) return 0 ;;
  esac
}

# 写入 wrapper 的字面量默认值：未显式覆盖时保留 `$HOME` 字面量（跟随 wrapper 运行
# 用户的 HOME，与安装器原文一致）；显式 CODEARTS_DEFAULT_CLI_DATA 时用其值。
_codearts_default_cli_data_literal() {
  if [ -n "${CODEARTS_DEFAULT_CLI_DATA:-}" ]; then
    printf '%s\n' "$CODEARTS_DEFAULT_CLI_DATA"
  else
    printf '%s\n' '$HOME/.codeartsdoer/cli-data'
  fi
}

# 判定 wrapper 的 KERNEL_DATA_DIR 行语义：missing / no-line / default / unconditional。
# 与 src/domains/runtime/engine/codearts.py::probe_wrapper_kernel_data_dir 同口径
# （只认 `${KERNEL_DATA_DIR:-` 默认值语义为合规）。
_codearts_wrapper_state() {
  local _cws_path="$1"
  local _cws_state="no-line"
  local _cws_line=""
  local _cws_value=""
  if [ ! -f "$_cws_path" ]; then
    echo "missing"
    return 0
  fi
  while IFS= read -r _cws_line || [ -n "$_cws_line" ]; do
    if [[ "$_cws_line" =~ ^[[:space:]]*(export[[:space:]]+)?KERNEL_DATA_DIR=(.*)$ ]]; then
      _cws_value="${BASH_REMATCH[2]}"
      if [[ "$_cws_value" == *'${KERNEL_DATA_DIR:-'* ]]; then
        [ "$_cws_state" = "unconditional" ] || _cws_state="default"
      else
        # PR #2879 QA CS3-08：任一无条件赋值行即不合规（前 export 后 default 的
        # 多赋值形态下，运行时最后一条生效前的无条件 export 仍会覆盖注入值）。
        _cws_state="unconditional"
      fi
    fi
  done < "$_cws_path"
  echo "$_cws_state"
}

# wrapper 的可执行引用行（首条 exec 行；shebang 不匹配该模式）：去引号、
# 展开 $HOME 字面量后判 target 可执行。与 src/domains/runtime/engine/
# codearts.py::probe_wrapper_target 同口径（ok / missing_target /
# no_target_line / missing）。输出 "state [target]"。
_codearts_wrapper_target_state() {
  local _cwt_path="$1"
  local _cwt_line="" _cwt_tok=""
  if [ ! -f "$_cwt_path" ]; then
    echo "missing"
    return 0
  fi
  while IFS= read -r _cwt_line || [ -n "$_cwt_line" ]; do
    if [[ "$_cwt_line" =~ ^[[:space:]]*exec[[:space:]]+(\"[^\"]+\"|\'[^\']+\'|[^[:space:]]+) ]]; then
      _cwt_tok="${BASH_REMATCH[1]}"
      _cwt_tok="${_cwt_tok%\"}"; _cwt_tok="${_cwt_tok#\"}"
      _cwt_tok="${_cwt_tok%\'}"; _cwt_tok="${_cwt_tok#\'}"
      _cwt_tok="${_cwt_tok/\$\{HOME\}/$HOME}"
      _cwt_tok="${_cwt_tok/\$HOME/$HOME}"
      if [ -n "$_cwt_tok" ] && [ -x "$_cwt_tok" ]; then
        echo "ok $_cwt_tok"
      else
        echo "missing_target $_cwt_tok"
      fi
      return 0
    fi
  done < "$_cwt_path"
  echo "no_target_line"
  return 0
}

# 幂等 provisioning：无条件 export → 默认值语义（保留缩进与 export 前缀）。
provision_codearts_cli_data_default() {
  local _pcpd_wrapper _pcpd_default_dir _pcpd_literal _pcpd_state _pcpd_tmp _pcpd_changed _pcpd_line _pcpd_after _pcpd_target_state
  _pcpd_wrapper="$(_codearts_wrapper_path)"
  _pcpd_default_dir="$(_codearts_default_cli_data)"
  _pcpd_literal="$(_codearts_default_cli_data_literal)"
  # Issue #6728：wrapper target 存在性自检——只告警不改变退出码，回滚开关下
  # 同样执行（安装完整性与 KERNEL_DATA_DIR 改写无关，告警面不随灰度收窄）。
  _pcpd_target_state="$(_codearts_wrapper_target_state "$_pcpd_wrapper")"
  if [[ "$_pcpd_target_state" == missing_target* ]]; then
    _codearts_provision_log "warning: ENGINE_WRAPPER_TARGET_MISSING wrapper=$_pcpd_wrapper target=${_pcpd_target_state#missing_target }"
  fi
  if ! _codearts_per_task_enabled; then
    _codearts_provision_log "skip: ${CODEARTS_PER_TASK_DATA_ENV}=${CODEARTS_PER_TASK_DATA:-} (rollback switch on, host cli-data unchanged)"
    return 0
  fi
  _pcpd_state="$(_codearts_wrapper_state "$_pcpd_wrapper")"
  case "$_pcpd_state" in
    missing)
      _codearts_provision_log "skip: codearts installer wrapper not found ($_pcpd_wrapper); engine not installed on this node"
      return 0
      ;;
    no-line)
      _codearts_provision_log "skip: wrapper has no KERNEL_DATA_DIR assignment ($_pcpd_wrapper)"
      return 0
      ;;
    default)
      _codearts_provision_log "ok: wrapper already uses default-value semantics (KERNEL_DATA_DIR=${_pcpd_default_dir:-<env>})"
      return 0
      ;;
  esac

  # PR #2856 QA Optional：临时文件必须与 wrapper 同目录（同文件系统）——
  # mktemp 建在 TMPDIR 时，跨挂载点 mv 退化为 copy+unlink，中断可能留截断文件，
  # 与下方「原子替换」声明不等价。
  _pcpd_tmp="$(mktemp "$(dirname "$_pcpd_wrapper")/.codearts-wrapper.XXXXXX")" || {
    _codearts_provision_log "error: cannot create temp file for wrapper rewrite"
    return 1
  }
  _pcpd_changed=0
  while IFS= read -r _pcpd_line || [ -n "$_pcpd_line" ]; do
    if [[ "$_pcpd_line" =~ ^([[:space:]]*(export[[:space:]]+)?)KERNEL_DATA_DIR=(.*)$ ]]; then
      _pcpd_prefix="${BASH_REMATCH[1]}"
      _pcpd_rhs="${BASH_REMATCH[3]}"
      if [[ "$_pcpd_rhs" == *'${KERNEL_DATA_DIR:-'* ]]; then
        printf '%s\n' "$_pcpd_line" >> "$_pcpd_tmp"
      else
        # PR #2879 QA CS5-16：默认值取原行 RHS（去外层引号），保留行尾内联注释；
        # 空值/非常规 RHS（含引号拼接/替换）回退标准默认值并记 warning。
        _pcpd_val=""
        _pcpd_tail=""
        if [[ "$_pcpd_rhs" =~ ^\"([^\"]*)\"([[:space:]]+\#.*)?$ ]]; then
          _pcpd_val="${BASH_REMATCH[1]}"
          _pcpd_tail="${BASH_REMATCH[2]}"
        elif [[ "$_pcpd_rhs" =~ ^\'([^\']*)\'([[:space:]]+\#.*)?$ ]]; then
          _pcpd_val="${BASH_REMATCH[1]}"
          _pcpd_tail="${BASH_REMATCH[2]}"
        elif [[ "$_pcpd_rhs" =~ ^([^[:space:]]*)([[:space:]]+\#.*)?$ ]]; then
          _pcpd_val="${BASH_REMATCH[1]}"
          _pcpd_tail="${BASH_REMATCH[2]}"
        fi
        if [ -z "$_pcpd_val" ] || [[ "$_pcpd_val" == *'"'* || "$_pcpd_val" == *"'"* ]]; then
          _codearts_provision_log "warning: non-standard KERNEL_DATA_DIR value '$_pcpd_rhs' -> falling back to default '$_pcpd_literal'"
          _pcpd_val="$_pcpd_literal"
        elif [ "$_pcpd_val" != "$_pcpd_literal" ]; then
          _codearts_provision_log "note: preserving wrapper's own default '$_pcpd_val' (differs from standard '$_pcpd_literal')"
        fi
        printf '%sKERNEL_DATA_DIR="${KERNEL_DATA_DIR:-%s}"%s\n' \
          "$_pcpd_prefix" "$_pcpd_val" "$_pcpd_tail" >> "$_pcpd_tmp"
        _pcpd_changed=1
      fi
    else
      printf '%s\n' "$_pcpd_line" >> "$_pcpd_tmp"
    fi
  done < "$_pcpd_wrapper"

  if [ "$_pcpd_changed" -eq 0 ]; then
    rm -f "$_pcpd_tmp"
    _codearts_provision_log "ok: no unconditional KERNEL_DATA_DIR line to rewrite ($_pcpd_wrapper)"
    return 0
  fi
  # 首次改写留原始副本便于回滚（不覆盖既有备份）
  if [ ! -f "${_pcpd_wrapper}.pre-5370.bak" ]; then
    cp -p "$_pcpd_wrapper" "${_pcpd_wrapper}.pre-5370.bak" 2>/dev/null || true
  fi
  # 原子替换（PR #2856 QA Optional）：保留权限位后 mv 到目标路径——中断/掉电只会留下
  # 旧 wrapper 或新 wrapper，不会出现截断的半份文件（旧实现 `cat > wrapper` 非原子）。
  if ! { chmod --reference="$_pcpd_wrapper" "$_pcpd_tmp" 2>/dev/null || chmod 755 "$_pcpd_tmp"; } \
     || ! mv -f "$_pcpd_tmp" "$_pcpd_wrapper" 2>/dev/null; then
    rm -f "$_pcpd_tmp"
    _codearts_provision_log "error: failed to replace wrapper atomically ($_pcpd_wrapper); check file ownership/permissions"
    return 1
  fi
  _pcpd_tmp=""

  _pcpd_after="$(_codearts_wrapper_state "$_pcpd_wrapper")"
  if [ "$_pcpd_after" = "default" ]; then
    _codearts_provision_log "patched: wrapper KERNEL_DATA_DIR now defaults to $_pcpd_default_dir when unset (injected value wins)"
    return 0
  fi
  # 自检失败 → 回滚到改写前备份（保持「不阻断启动」语义：宁可修复不生效也不留坏文件）
  if [ -f "${_pcpd_wrapper}.pre-5370.bak" ]; then
    if cp -p "${_pcpd_wrapper}.pre-5370.bak" "$_pcpd_wrapper" 2>/dev/null; then
      _codearts_provision_log "error: wrapper rewrite self-check failed (state=$_pcpd_after, $_pcpd_wrapper); restored pre-5370 backup"
      return 1
    fi
  fi
  _codearts_provision_log "error: wrapper rewrite self-check failed (state=$_pcpd_after, $_pcpd_wrapper)"
  return 1
}

# 直接执行（systemd ExecStartPre / 运维手工调用）时跑一轮；被 source 时只定义函数。
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  set -u
  provision_codearts_cli_data_default
  exit $?
fi
