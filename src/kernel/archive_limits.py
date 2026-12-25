"""归档下载/解压安全上限的单一事实源（Issue #8037）。

单位与边界：字节按 bytes、条目按个、重定向按跳计，超过上限（>）即拒绝，等于上限放行。
所有整型 env 走 config.env_int：未设置/空白/非法回落默认，低于下限夹紧到 1。
"""
from src.kernel.config import env_int

# 五源 c) 沿用既有 skills/plugins 100MB 同口径常量；初始保守值，待实测。
# <undecided: 模板归档与插件包正常解压总量分布（p95/p99）实测>
DEFAULT_MAX_EXTRACT_BYTES = 100 * 1024 * 1024

# 五源 c) 沿用既有插件包 10000 条同口径常量；初始保守值，待实测。
# <undecided: 模板归档与插件包条目数分布实测>
DEFAULT_MAX_ARCHIVE_ENTRIES = 10000

# 五源 c) 常见 HTTP 客户端 5 跳惯例；待实测。
# <undecided: 模板源下载重定向链长度分布实测>
DEFAULT_MAX_REDIRECTS = 5

# 模板源 tarball 上限：下载默认与解压上限同值（压缩包通常不大于解压总量），
# 不沿用插件包上传 50MB（不同口径）。
# <undecided: 模板源归档压缩包体积分布（p95/p99）实测>
TARBALL_MAX_DOWNLOAD_BYTES = env_int(
    "TARBALL_MAX_DOWNLOAD_BYTES", DEFAULT_MAX_EXTRACT_BYTES,
    why="tarball 下载累计字节上限（> 拒绝）")
TARBALL_MAX_EXTRACT_BYTES = env_int(
    "TARBALL_MAX_EXTRACT_BYTES", DEFAULT_MAX_EXTRACT_BYTES,
    why="tarball 解压后总字节上限（> 拒绝）")
TARBALL_MAX_MEMBERS = env_int(
    "TARBALL_MAX_MEMBERS", DEFAULT_MAX_ARCHIVE_ENTRIES,
    why="tarball 条目数上限（> 拒绝）")
TARBALL_MAX_REDIRECTS = env_int(
    "TARBALL_MAX_REDIRECTS", DEFAULT_MAX_REDIRECTS,
    why="tarball 重定向跳数上限（> 拒绝）")

# 插件包 ZIP 上限：保留既有 env 名，默认值与归档上限共用同一常量。
PLUGIN_MAX_EXTRACT_BYTES = env_int(
    "PLUGIN_MAX_EXTRACT_BYTES", DEFAULT_MAX_EXTRACT_BYTES,
    why="插件包 ZIP 解压后总字节上限（> 拒绝）")
PLUGIN_MAX_PACKAGE_ENTRIES = env_int(
    "PLUGIN_MAX_PACKAGE_ENTRIES", DEFAULT_MAX_ARCHIVE_ENTRIES,
    why="插件包 ZIP 条目数上限（> 拒绝）")