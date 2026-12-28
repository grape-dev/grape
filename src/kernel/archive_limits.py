"""归档下载/解压安全上限的单一事实源（Issue #8037）。

数值来源：五源登记见 docs/issue-8037/pending-values.md 与
docs/10-design/grape-context/pending-values.md。2026-12-28 维护人明确拍板保留下列运行值
（来源＝五源中的「明确业务要求」，决策依据与复核条件见文档），不再是待决策占位。
部署方可通过既有 env 显式覆盖；复核触发时同步更新本文件与两份登记文档。

单位与边界：字节按 bytes、条目按个、重定向按跳计，超过上限（>）即拒绝，等于上限放行。
所有整型 env 走 config.env_int：未设置/空白/非法回退当前运行值，低于下限夹紧到 1。
"""
from src.kernel.config import env_int

# 维护人 2026-12-28 拍板保留 100MB：沿用仓库既有插件包 ZIP 解压口径（PLUGIN_MAX_EXTRACT_BYTES 先例）；
# 复核条件：模板压缩包/解压总量 p99 超过 100MB 时重评。
DEFAULT_MAX_EXTRACT_BYTES = 100 * 1024 * 1024

# 维护人 2026-12-28 拍板保留 10000 条：覆盖正常模板/插件包条目数，保留恶意归档拒绝边界；
# 复核条件：正常包条目数接近 10000 或出现解压失败时重评。
DEFAULT_MAX_ARCHIVE_ENTRIES = 10000

# 维护人 2026-12-28 拍板保留 5 跳：覆盖模板源常见认证/镜像跳转并阻断循环重定向；
# 复核条件：合法源重定向链接近 5 跳时重评。
DEFAULT_MAX_REDIRECTS = 5

# 维护人 2026-12-28 拍板保留 100MB；沿用插件包解压 100MB 口径（仓库先例），
# 不沿用插件包上传 50MB（不同口径）；复核条件：模板源归档体积分布 p99 超过 100MB。
TARBALL_MAX_DOWNLOAD_BYTES = env_int(
    "TARBALL_MAX_DOWNLOAD_BYTES", DEFAULT_MAX_EXTRACT_BYTES,
    why="tarball 下载累计字节上限（> 拒绝；维护人 2026-12-28 拍板保留）")
TARBALL_MAX_EXTRACT_BYTES = env_int(
    "TARBALL_MAX_EXTRACT_BYTES", DEFAULT_MAX_EXTRACT_BYTES,
    why="tarball 解压后总字节上限（> 拒绝；维护人 2026-12-28 拍板保留）")
TARBALL_MAX_MEMBERS = env_int(
    "TARBALL_MAX_MEMBERS", DEFAULT_MAX_ARCHIVE_ENTRIES,
    why="tarball 条目数上限（> 拒绝；维护人 2026-12-28 拍板保留）")
TARBALL_MAX_REDIRECTS = env_int(
    "TARBALL_MAX_REDIRECTS", DEFAULT_MAX_REDIRECTS,
    why="tarball 重定向跳数上限（> 拒绝；维护人 2026-12-28 拍板保留）")

# 插件包 ZIP 上限：保留既有 env 名，运行值与归档上限共用同一拍板常量。
PLUGIN_MAX_EXTRACT_BYTES = env_int(
    "PLUGIN_MAX_EXTRACT_BYTES", DEFAULT_MAX_EXTRACT_BYTES,
    why="插件包 ZIP 解压后总字节上限（> 拒绝；维护人 2026-12-28 拍板保留）")
PLUGIN_MAX_PACKAGE_ENTRIES = env_int(
    "PLUGIN_MAX_PACKAGE_ENTRIES", DEFAULT_MAX_ARCHIVE_ENTRIES,
    why="插件包 ZIP 条目数上限（> 拒绝；维护人 2026-12-28 拍板保留）")