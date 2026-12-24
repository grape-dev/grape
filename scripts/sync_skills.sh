#!/usr/bin/env bash
set -euo pipefail

SKILLS_REPO="${SKILLS_REPO:-https://gitcode.com/grape-dev/grape-skills.git}"
SKILLS_REF="${SKILLS_REF:-main}"

SKILL_AGENT_DIRS=(vod issue coding qa sre chat _template)

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SCENES_DIR="$ROOT_DIR/configs/scenes"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

echo "[sync-skills] fetch ${SKILLS_REPO}@${SKILLS_REF}"
git clone --depth 1 --branch "$SKILLS_REF" "$SKILLS_REPO" "$STAGE/skills-repo" >/dev/null 2>&1

for d in "${SKILL_AGENT_DIRS[@]}"; do
  rm -rf "$ROOT_DIR/.grape/skills/$d"
  if [ -d "$STAGE/skills-repo/skills/$d" ]; then
    cp -a "$STAGE/skills-repo/skills/$d" "$ROOT_DIR/.grape/skills/$d"
    echo "[sync-skills] synced .grape/skills/$d"
  else
    echo "[sync-skills] WARN: skills/$d missing in repo, skip"
  fi
done

if [ -f "$STAGE/skills-repo/skill-description.json" ]; then
  cp -a "$STAGE/skills-repo/skill-description.json" "$ROOT_DIR/configs/skill-description.json"
  echo "[sync-skills] synced configs/skill-description.json"
else
  echo "[sync-skills] WARN: skill-description.json missing in repo" >&2
fi

if [ -d "$STAGE/skills-repo/scenes" ]; then
  rm -rf "$SCENES_DIR"
  mkdir -p "$SCENES_DIR"
  copied=0
  for sdir in "$STAGE/skills-repo/scenes/"*/; do
    base="$(basename "$sdir")"
    case "$base" in
      _template|third-party|__MACOSX|.DS_Store|.git) continue ;;
    esac
    [ -d "$sdir" ] || continue
    cp -a "$sdir" "$SCENES_DIR/$base"
    copied=$((copied + 1))
  done
  echo "[sync-skills] synced $copied official scenes -> $SCENES_DIR"
else
  echo "[sync-skills] WARN: scenes/ missing in repo, no official scenes copied" >&2
fi

echo "[sync-skills] done (${SKILLS_REPO}@${SKILLS_REF})"

bash "$(dirname "$0")/adapt_skills_vcs.sh"