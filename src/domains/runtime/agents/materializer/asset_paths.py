"""平台物化资产路径——单一事实源（Issue #5452）。

云沙箱内平台资产（skill / project-info / knowledge）与代码检出目录彻底解耦：
资产统一落在 repo 外的 ``/home/user/.grape-assets``，``/home/user/repo`` 保持
空目录（或已是 ``.git`` 工作树），因此 ``cd /home/user/repo && git clone <url> .``
一次成功，agent 不需要 ``mv``/``rm`` 任何平台目录。

本模块只放常量，不 import 任何业务模块——供 cubesandbox 后端与 materializer
共用，避免双写路径漂移。
"""

from __future__ import annotations

REPO_DIR = "/home/user/repo"
ASSET_ROOT_DIR = "/home/user/.grape-assets"
SKILLS_DIR = f"{ASSET_ROOT_DIR}/skills"
PROJECT_INFO_DIR = f"{ASSET_ROOT_DIR}/project-info"
KNOWLEDGE_DIR = f"{ASSET_ROOT_DIR}/knowledge"

# 历史上平台资产曾物化在 repo 根下（非空且无 .git，阻断 git clone）。
# ensure 时把这些遗留目录迁出 repo，按新目录名落到 ASSET_ROOT_DIR。
LEGACY_REPO_ASSET_DIRS = {
    ".skills": "skills",
    ".project-info": "project-info",
    ".knowledge": "knowledge",
}
