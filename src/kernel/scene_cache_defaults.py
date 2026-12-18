"""场景配置进程内缓存的默认 TTL（Issue #7100 R1）。

mgmt.pipeline_config 与 runtime.pipeline.scene_cache 各持一份进程内缓存，同生命周期；
TTL 放在 kernel 单点持有，避免双源漂移，也避免 runtime 顶层 import mgmt 私有常量。
值来源：场景配置低频写、高频读，写路径即时失效，TTL 只兜底其它进程/域未收到失效
的缓存副本（默认部署为多进程，见 deploy/docker-compose.yml）。
"""
SCENE_CACHE_TTL_SECONDS = 60.0