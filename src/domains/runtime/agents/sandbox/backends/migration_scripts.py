"""沙箱内平台资产迁移脚本模板（Issue #5452）。

Python 侧只负责传入路径参数与判定退出码；迁移的原子性/回滚逻辑集中在模板里，
避免在 ``cubesandbox.py`` 中用字符串拼接 bury bash 程序。

用法（``sh -c <template> -- <repo_dir> <asset_root> <old:new>...``）：
- ``$1`` = repo 检出目录（遗留资产所在）
- ``$2`` = 资产根目录（repo 外）
- 其余参数 = ``<old>:<new>`` 迁移对，来源于 ``asset_paths.LEGACY_REPO_ASSET_DIRS``

脚本把每个遗留目录先搬到 ``<dst>.migrating.<pid>``，目标目录为空则移除后就位；
任一步失败回滚原位并以非 0 退出。skills 目录迁移后校验每个 ``SKILL.md`` 落点。
"""

MIGRATE_LEGACY_ASSETS_SH = r'''
exec 2>&1
_repo_dir="$1"
_asset_root="$2"
shift 2
mkdir -p "$_asset_root/skills" "$_asset_root/project-info" "$_asset_root/knowledge" "$_repo_dir" || exit 1
_rc=0
for _pair in "$@"; do
  _old=${_pair%%:*}
  _new=${_pair##*:}
  _src="$_repo_dir/$_old"
  _dst="$_asset_root/$_new"
  if [ ! -e "$_src" ]; then continue; fi
  if [ -n "$(ls -A "$_dst" 2>/dev/null)" ]; then
    rm -rf "$_src" || _rc=1
    continue
  fi
  _tmp="${_dst}.migrating.$$"
  _manifest="${_tmp}.manifest"
  rm -rf "$_tmp" "$_manifest"
  if ! mv "$_src" "$_tmp"; then _rc=1; continue; fi
  if [ -e "$_dst" ] && ! rmdir "$_dst" 2>/dev/null; then
    _rc=1
    mv "$_tmp" "$_src"
    continue
  fi
  if [ "$_new" = "skills" ]; then
    : > "$_manifest"
    for _d in "$_tmp"/*; do
      [ -d "$_d" ] || continue
      [ -f "$_d/SKILL.md" ] || continue
      printf "%s\n" "$(basename "$_d")" >> "$_manifest"
    done
  fi
  if ! mv "$_tmp" "$_dst"; then
    _rc=1
    [ -e "$_tmp" ] && mv "$_tmp" "$_src"
    rm -f "$_manifest"
    mkdir -p "$_dst"
    continue
  fi
  _ok=1
  if [ "$_new" = "skills" ]; then
    while IFS= read -r _n; do
      [ -n "$_n" ] || continue
      [ -f "$_dst/$_n/SKILL.md" ] || _ok=0
    done < "$_manifest"
  fi
  rm -f "$_manifest"
  if [ "$_ok" -ne 1 ]; then
    _rc=1
    if [ -e "$_src" ]; then rm -rf "$_dst"; else mv "$_dst" "$_src"; fi
    mkdir -p "$_dst"
  fi
done
exit $_rc
'''
