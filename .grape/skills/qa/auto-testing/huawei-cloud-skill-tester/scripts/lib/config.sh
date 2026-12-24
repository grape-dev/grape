#!/usr/bin/env bash
set -euo pipefail

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  while getopts ":h" opt; do
    case $opt in
      h) echo "用法: source $(basename "$0")  # 作为库 source；直接执行仅打印配置"; exit 0 ;;
      \?) exit 1 ;;
    esac
  done
fi

HUAWEI_REGION="${HUAWEI_REGION:-cn-north-4}"

HUAWEI_SDK_VERSION="${HUAWEI_SDK_VERSION:-v2}"

HCLOUD_CLI="${HCLOUD_CLI:-hcloud}"

if [ -z "${SKILL_INSTALL_DIR:-}" ]; then
  if [ -n "${SKILL_PATH_HERMES:-}" ]; then
    SKILL_INSTALL_DIR="$SKILL_PATH_HERMES"
  elif [ -d "$HOME/.agents/skills" ]; then
    SKILL_INSTALL_DIR="$HOME/.agents/skills"
  elif [ -d "$HOME/.hermes/skills" ]; then
    SKILL_INSTALL_DIR="$HOME/.hermes/skills"
  else
    SKILL_INSTALL_DIR="$HOME/.agents/skills"
  fi
fi
SKILL_PATH_HERMES="$SKILL_INSTALL_DIR"
SKILL_PATH_HCLOUD="${SKILL_PATH_HCLOUD:-$SKILL_INSTALL_DIR/huawei-cloud}"
HCLOUD_CONFIG="${HCLOUD_CONFIG:-$HOME/.hcloud/config.json}"

if [ -z "${SKILL_INSTALL_CMD:-}" ]; then
  if command -v hermes >/dev/null 2>&1; then
    SKILL_INSTALL_CMD="hermes skills"
  elif command -v npx >/dev/null 2>&1; then
    SKILL_INSTALL_CMD="npx skills"
  else
    SKILL_INSTALL_CMD=""
  fi
fi

TIMEOUT_CLI="${TIMEOUT_CLI:-30}"
TIMEOUT_SDK="${TIMEOUT_SDK:-60}"
TIMEOUT_RESEARCH="${TIMEOUT_RESEARCH:-10}"
TIMEOUT_FULL_FLOW_CLI="${TIMEOUT_FULL_FLOW_CLI:-30}"
TIMEOUT_FULL_FLOW_SDK="${TIMEOUT_FULL_FLOW_SDK:-60}"

PHASE_COUNT=7
declare -A PHASE_NAMES=(
  [0]="install-check"
  [1]="skill-analysis"
  [2]="tech-research"
  [3]="test-case-generation"
  [4]="test-execution"
  [5]="orchestration"
  [6]="full-flow"
)

PHASE_FILE_PREFIX="phase"
PHASE_FILE_SUFFIX="-summary.json"
REPORT_DIR_DEFAULT="reports"
REPORT_JSON="test-report.json"
REPORT_MD="test-report.md"


SERVICES_CLI_FALLBACK=(
    ecs vpc evs eip ims as elb rds dns obs
    iam nat cdn cce scm ces rfs ucs dcs kps
    bss cfw hss secmaster coc aom cts swr cci
    dds gaussdb ddm drs das dli dws mrs smn
    functiongraph apig vpn dc cc er eg
)

HCLOUD_SERVICES_CACHE=""

discover_hcloud_services() {
    if [ -n "$HCLOUD_SERVICES_CACHE" ]; then
        echo "$HCLOUD_SERVICES_CACHE"
        return 0
    fi

    local help_output=""
    if command -v hcloud >/dev/null 2>&1; then
        help_output=$(hcloud --help 2>&1) || true
    fi

    local discovered=()

    if [ -n "$help_output" ]; then
        while IFS= read -r line; do
            if echo "$line" | grep -Eq '^\s+[a-z]{2,10}\s+'; then
                local svc
                svc=$(echo "$line" | awk '{gsub(/^[[:space:]]+/,""); print tolower($1)}')
                if echo "$svc" | grep -Eq '^[a-z]{2,10}$'; then
                    if [[ ! " ${discovered[*]} " =~ " ${svc} " ]]; then
                        discovered+=("$svc")
                    fi
                fi
            fi
        done <<< "$help_output"
    fi

    if [ ${#discovered[@]} -gt 0 ]; then
        local IFS=' '
        HCLOUD_SERVICES_CACHE="${discovered[*]}"
    else
        local IFS=' '
        HCLOUD_SERVICES_CACHE="${SERVICES_CLI_FALLBACK[*]}"
    fi

    echo "$HCLOUD_SERVICES_CACHE"
}

SERVICES_CLI_COMMA="$(
    IFS=','
    echo "${SERVICES_CLI_FALLBACK[*]}"
)"
export SERVICES_CLI_COMMA

get_cli_services_as_json() {
    local services
    services=$(discover_hcloud_services)
    local escaped="${services// /\",\"}"
    echo "[\"$escaped\"]"
}

SERVICES_CLI=($(discover_hcloud_services))

declare -A SERVICES_SDK=(
  [bss]=BssClient
  [ecs]=EcsClient
  [vpc]=VpcClient
  [evs]=EvsClient
  [eip]=EipClient
  [iam]=IamClient
  [rds]=RdsClient
  [dns]=DnsClient
  [obs]=ObsClient
  [nat]=NatClient
  [cdn]=CdnClient
  [cce]=CceClient
  [ces]=CesClient
  [dcs]=DcsClient
  [dds]=DdsClient
  [mrs]=MrsClient
  [dli]=DliClient
  [rfs]=RfsClient
  [apig]=ApigClient
  [functiongraph]=FunctionGraphClient
  [smn]=SmnClient
  [scm]=ScmClient
  [hss]=HssClient
  [cfw]=CfwClient
  [secmaster]=SecMasterClient
  [aom]=AomClient
  [cts]=CtsClient
  [swr]=SwrClient
  [cci]=CciClient
  [kps]=KpsClient
  [ucs]=UcsClient
  [gaussdb]=GaussDBClient
  [ddm]=DdmClient
  [drs]=DrsClient
  [das]=DasClient
  [dws]=DwsClient
  [vpn]=VpnClient
  [dc]=DcClient
  [cc]=CcClient
  [er]=ErClient
  [eg]=EgClient
  [as]=AsClient
  [elb]=ElbClient
  [ims]=ImsClient
  [coc]=CocClient
)

SERVICES_SDK_MAP_JSON="$(
    IFS=','
    items=()
    for svc in "${!SERVICES_SDK[@]}"; do
        items+=("\"$svc\":\"${SERVICES_SDK[$svc]}\"")
    done
    echo "{$(IFS=','; echo "${items[*]}")}"
)"
export SERVICES_SDK_MAP_JSON

SDK_VERSION_OVERRIDES='{"iam":"v3"}'

CLI_ERROR_PATTERNS='["[use_error]","[error]","use_error","error occurred"]'

PARAM_ERROR_KEYWORDS='["paramvalidation","parameter","invalidparam","valueerror","typeerror","field required","must be","cannot be none","cannot be empty","invalid value","out of range","limit","400","bad request"]'

AUTH_ERROR_KEYWORDS='["unauthorized","401","403","forbidden","access denied","auth","credential","ak cannot be none","sk cannot be none"]'

BSS_KEYWORDS=(bss coupon voucher stored_value card order_coupon 代金券 优惠券 储值卡)

declare -A RESOURCE_PATTERNS=(
  [ecs]="ecs instance 云服务器 弹性云服务器"
  [vpc]="vpc 虚拟私有云"
  [eip]="eip 弹性公网"
  [evs]="evs clouddvolume 云硬盘"
  [bss_voucher]="voucher coupon 代金券 优惠券"
  [obs]="obs 存储桶 桶"
  [rds]="rds 数据库 mysql"
)

SDK_PARAM_DEFAULTS='{"limit":10,"offset":0}'

HCLOUD_PROFILE_MODE="${HCLOUD_PROFILE_MODE:-devcloud}"

SKILL_DEV_PATH="${SKILL_DEV_PATH:-./skills}"

OUTPUT_TRUNC_CLI=1000
OUTPUT_TRUNC_SDK=2000
OUTPUT_TRUNC_ERR=300
OUTPUT_TRUNC_ERR_DETAIL=200
OUTPUT_TRUNC_SDK_ERR=500
