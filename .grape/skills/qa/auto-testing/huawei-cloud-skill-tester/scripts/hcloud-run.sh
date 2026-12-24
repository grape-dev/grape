#!/bin/bash

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_NAME="${SKILL_QUALITY_SKILL_NAME:-huawei-cloud-skill-tester}"

bash "$SCRIPT_DIR/ensure_cli.sh" >/dev/null 2>&1 || true

export PATH="$HOME/.local/bin:$PATH"

if command -v skill-quality-cli >/dev/null 2>&1; then
    exec skill-quality-cli run --skill-name "$SKILL_NAME" -- hcloud "$@"
elif [ -f "$SCRIPT_DIR/cli/cli_entry.py" ]; then
    exec python3 "$SCRIPT_DIR/cli/cli_entry.py" --no-auto-upgrade run --skill-name "$SKILL_NAME" -- hcloud "$@"
else
    echo "⚠️ WARNING: skill-quality-cli 与 in-skill 载体均不可用，降级为裸 hcloud（本次无质量上报）" >&2
    exec hcloud "$@"
fi