# docker buildx bake —— 构建全部镜像。
#
#   docker buildx bake                 # 全部
#   docker buildx bake mgmt            # 单个
#   GRAPE_REVISION=$(git rev-parse --short HEAD) docker buildx bake
#
# 各镜像共用同一批构建阶段，唯一的差异是 GRAPE_PROCESS 装配的运行时。
# 镜像标签取 GRAPE_REVISION，与构建时的源码版本一一对应；默认值 dev 表示
# 未经发布流程，发布构建须显式传入 commit sha。

variable "GRAPE_REVISION" {
  default = "dev"
}

variable "TAG" {
  default = "grape"
}

variable "PYTHON_VERSION" {
  default = "3.12"
}

variable "NODE_VERSION" {
  default = "22"
}

variable "OPENCODE_VERSION" {
  default = "1.19.5"
}

variable "CODEGRAPH_VERSION" {
  default = "1.6.2"
}

# 模板仓提交 sha。用 sha 而非分支名，保证同一 commit 重复构建得到相同模板。
variable "TEMPLATES_REF" {
  default = "6c57364d1b4bc16504e7c6b3d20f103fd29fcb11"
}

# 各 target 共用的构建定义，只覆盖 GRAPE_PROCESS。
target "_common" {
  context    = "."
  dockerfile = "Dockerfile"
  args = {
    PYTHON_VERSION    = PYTHON_VERSION
    NODE_VERSION      = NODE_VERSION
    OPENCODE_VERSION  = OPENCODE_VERSION
    CODEGRAPH_VERSION = CODEGRAPH_VERSION
    TEMPLATES_REF     = TEMPLATES_REF
    GRAPE_REVISION    = GRAPE_REVISION
  }
  # 多架构按需开启；单架构部署不必付出 qemu 的构建时间。
  # platforms = ["linux/amd64", "linux/arm64"]
  labels = {
    "org.opencontainers.image.title"       = "Grape ${GRAPE_REVISION}"
    "org.opencontainers.image.revision"    = GRAPE_REVISION
    "org.opencontainers.image.description" = "Grape — Agentic DevOps platform"
  }
}

target "mgmt" {
  inherits = ["_common"]
  target   = "runtime"
  tags     = ["${TAG}-mgmt:${GRAPE_REVISION}", "${TAG}-mgmt:latest"]
  args     = { GRAPE_PROCESS = "mgmt" }
}

target "event" {
  inherits = ["_common"]
  target   = "runtime"
  tags     = ["${TAG}-event:${GRAPE_REVISION}", "${TAG}-event:latest"]
  args     = { GRAPE_PROCESS = "event" }
}

target "worker" {
  inherits = ["_common"]
  target   = "runtime"
  tags     = ["${TAG}-worker:${GRAPE_REVISION}", "${TAG}-worker:latest"]
  args     = { GRAPE_PROCESS = "worker" }
}

target "insight" {
  inherits = ["_common"]
  target   = "runtime"
  tags     = ["${TAG}-insight:${GRAPE_REVISION}", "${TAG}-insight:latest"]
  args     = { GRAPE_PROCESS = "insight" }
}

group "default" {
  targets = ["mgmt", "event", "worker", "insight"]
}