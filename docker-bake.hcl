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
variable "TEMPLATES_REF" {
  default = "6c57364d1b4bc16504e7c6b3d20f103fd29fcb11"
}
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