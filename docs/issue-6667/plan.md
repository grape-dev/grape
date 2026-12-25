# Plan: Issue #6667

## 根因

`_install_base_decision()` 的白名单与主基址只从 `configs/server-config.json`（gitignored，生产缺失返回 `{}`）派生。生产只配了 `meta.server_base_url`，白名单恒空 → 自报 origin 100% 被拒、`bootstrap_command` 为空、派单 `server` 为空。全仓统一解析 `get_server_base_url()`（server-config > meta > webhook 派生）已存在，install 域是唯一未接该面的读点。

## 改动

1. `_fallback_base()`：server-config 四键（install_host_base_urls / install_host_base_url / browser_callback_url / server_base_url）均未显式配置时，取 `get_server_base_url()` 原始值；解析为回环 host 视为未配置（远端安装机不可达）。复用既有实现，不造第二套口径。
2. `_install_base_decision()`：主基址为空时回落；回落值同时补入白名单（归一侧统一 `_norm_origin`）。显式配置存在时不回落、不合并（显式优先，不回归 2026-12-07 裁定）。
3. `create_install_host`：无 `server_url` 且基址为空 → 400「未配置对外可访问基址」，铸凭据前拒绝（不留孤儿凭据）。
4. `install_pending`：自报被拒的 WARNING 仅在该 host 的被拒取值变化时输出；`kind=unset` 决策行每次决策输出（空白名单可诊断）。

## 测试 seam

白名单/默认基址经 `_install_base_urls()` / `_install_default_base()` 公开取值；API 行为经 `POST /api/admin/install-hosts`（client fixture）。
