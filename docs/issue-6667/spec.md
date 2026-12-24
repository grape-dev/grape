# Spec: Issue #6667 — install 域基址判定接入 meta.server_base_url

> 来源：Issue #6667 Spec（issue agent，2026-12-11 22:12「install 域基址判定接入 meta.server_base_url」）。

## 目标

生产仅有 `meta.server_base_url`、无 `configs/server-config.json` 时，安装机白名单、默认下发基址与一键 bootstrap 命令可用，与全仓统一口径一致。

## 范围

- `src/domains/mgmt/routes/install.py`：`_install_base_decision()` 无显式配置时回落 `src/domains/mgmt/user/db.py::get_server_base_url()`（meta.server_base_url > webhook_url 派生；回环地址视为未配置，不下发远端安装机）；`create_install_host` 基址为空时返回 400 明确提示；自报值被拒的告警只在取值变化时输出；`kind=unset` 决策行常态可见。
- 不改 server-config.json 字段语义；不改 pull_worker 客户端兜底。

## 验收

- 无 server-config.json + `meta.server_base_url=https://www.grapedev.cn` → allowlist 非空、default 非空、kind=domain；自报 `https://www.grapedev.cn:443` 命中白名单。
- 显式 `install_host_base_url(s)` / `browser_callback_url` / `server_base_url` 仍优先于回落。
- 未配置对外基址（含回环）→ create 返回 400，不再每 30s 产出无节流 WARNING。
