"""平台卡来源策略与装配器（Issue #3632）。

为什么要有这一层
---------------
3 库 4 进程拓扑下，"某个 provider 的卡从哪来"取决于**进程角色**，而不是
取决于代码想读哪：

======================  ==========================================
进程                   可用的卡来源
======================  ==========================================
mgmt                    meta / 文件卡 / 代码默认 / 表（自有 DSN）
event、worker（主进程）  meta（经 mgmt 契约或 DSN）/ 文件卡 / 代码默认 / 表
worker 引擎（任务进程）  代码默认 / 文件卡（若随包下发）/ **主控契约**
======================  ==========================================

原先把"读哪"写死在 `_build_cards()` 里，任一路径在某进程不可用就静默退成
"这个平台没有卡"——gitee 在 worker 引擎上三条来源全断，worktree 拿不到
clone 地址后降级只读，任务"完成"却没有仓库（#3632）。

这里把每个来源建模成 `PlatformCardSource`（策略对象），由
`PlatformCardAssembler` 按 D109/S83 的优先级链装配：

    meta（逐键覆盖） > configs/platforms/*.json > 代码内置默认 > 表 / 契约

表源与契约源互为替补：能读 mgmt 库就用表（真源），读不到（拆库进程/引擎
进程）就用契约；两者都不可得才返回空——且**每一种不可用都要留日志**。
来源对象只负责"取一组 raw"，缓存/TTL/失效留在门面 `platform_card`，因此
本模块可以独立测试，不需要 DB 也不需要 HTTP。
"""
from __future__ import annotations

import json
from abc import ABC, abstractmethod
from typing import Callable, Iterable

from src.kernel.config import log
# Issue #3848：端口未就绪（启动窗口，预期时序）与真读失败必须分流——前者只 debug +
# startup_degraded 打点，后者保留 WARNING（fail-open 但响亮）。
from src.kernel.ports._base import PortNotBound
from src.kernel.startup_metrics import record_startup_degraded
from src.domains.runtime.vcs.card_contract import (
    PlatformCardContractClient,
    PlatformCardContractError,
    PlatformCardUnavailableError,
)


# D1（Issue #5302）：webhook 归一化声明位——表/契约整卡覆盖时，缺失即回落到
# 文件卡声明（存量表行无这些列，升级不能因此静默丢失动作词表/正文路径）。
_WEBHOOK_DECLARATION_FIELDS = (
    "webhook_action_map",
    "webhook_body_paths",
    "webhook_content_key_paths",
    "webhook_redact_keys",
    "webhook_object_family_paths",
)


_ABSENT_SCALARS = (None, "")


def _declaration_absent(raw: dict, key: str) -> bool:
    """声明位是否「未声明」：缺键、None/空串，或空容器（{} / [] / ()）。

    空容器必须算未声明：表行里 `webhook_action_map` 落成 `{}` 与「这行没配」
    在语义上等价，若不算缺失，空对象会把文件卡里的真实声明遮蔽掉（D1 口径）。
    """
    if key not in raw:
        return True
    value = raw.get(key)
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        return len(value) == 0
    return value in _ABSENT_SCALARS


class PlatformCardSource(ABC):
    """一个平台卡来源（策略对象）：返回 {provider: 卡字段 raw}。"""

    #: 日志与诊断用的来源名（"table" / "server contract" / "file" ...）
    name: str = "unknown"

    @abstractmethod
    def raws(self) -> "dict[str, dict]":
        """返回本来源可见的卡 raw；不可用/失败时必须返回 {} 并留日志。"""

    def __repr__(self) -> str:  # pragma: no cover - 诊断用
        return f"<{type(self).__name__} name={self.name}>"


class MetaOverlaySource(PlatformCardSource):
    """admin 运行时覆盖（meta `vcs_providers_config`）。

    语义是**逐键覆盖**（D105-19），不是整卡替换——合并动作在装配器里做，
    因为"覆盖到哪一层基底"是装配顺序的知识，不属于来源本身。
    """

    name = "meta"

    def __init__(self, read_text: Callable[[], str]):
        self._read_text = read_text

    def raws(self) -> "dict[str, dict]":
        try:
            raw_cfg = self._read_text() or ""
        except Exception as e:  # noqa: BLE001 - DB 未就绪（测试/启动早期）
            log.debug(f"platform_card: read meta failed ({e}), using defaults")
            return {}
        if not raw_cfg:
            return {}
        try:
            data = json.loads(raw_cfg)
        except Exception as e:  # noqa: BLE001
            log.warning(f"platform_card: vcs_providers_config 解析失败: {e}")
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(p): dict(raw or {}) for p, raw in data.items()
                if isinstance(raw, dict)}


class FileDirCardSource(PlatformCardSource):
    """`configs/platforms/*.json`（新平台"纯配置接入"的内置载体，S83/D59）。

    目录缺失属**预期状态**（worker 包历史上不含 configs），因此降级为代码默认；
    但必须 WARNING：这正是"为什么这台机器上没有 gitee"的第一手证据。
    """

    name = "file"

    def __init__(self, dir_path: str, read_raws: Callable[[str], "dict[str, dict]"],
                 isdir: Callable[[str], bool] | None = None):
        import os as _os

        self.dir_path = dir_path
        self._read_raws = read_raws
        self._isdir = isdir or _os.path.isdir

    def available(self) -> bool:
        return bool(self._isdir(self.dir_path))

    def raws(self) -> "dict[str, dict]":
        if not self.available():
            log.warning(f"platform_card: 配置目录缺失 {self.dir_path}，回退代码内置默认")
            return {}
        try:
            return self._read_raws(self.dir_path)
        except Exception as e:  # noqa: BLE001
            log.error(f"platform_card: 读文件卡失败 {self.dir_path}: {e}")
            return {}


class BuiltinCardSource(PlatformCardSource):
    """代码内置默认卡（目录缺失时的最后兜底）。"""

    name = "builtin"

    def __init__(self, defaults: "dict[str, dict]"):
        self._defaults = defaults

    def raws(self) -> "dict[str, dict]":
        return {p: dict(raw) for p, raw in self._defaults.items()}


class OwnerTableCardSource(PlatformCardSource):
    """owner 域表 `grape_t_repo_platforms`（D109 运行时真源）。

    Issue #3632 第 1/2 层修复点：判据从"本进程库有没有表"收口到 owner 域——
      * `ready()` 为假 = 本进程读不到 owner 库（拆库进程无 mgmt DSN）或导入
        未完成；此时**不再静默**，留 debug 说明原因，由装配器换契约源；
      * `ready()` 为真 = 走 mgmt public 原语（lib 命名查询，不 ORM 直读）。

    注意 `ready()` 在拆库引擎进程里恒假是"设计如此"，不是偶发——所以
    这里只留 debug（每次缓存重建一条），真正的证据由契约源的成功/失败日志给。
    """

    name = "table"

    def __init__(self, read_rows: Callable[..., "list[dict]"] | None = None,
                 ready: Callable[[], bool] | None = None,
                 has_owner_dsn: Callable[[], bool] | None = None,
                 skip_columns: Iterable[str] = ()):
        self._read_rows = read_rows
        self._ready = ready
        self._has_owner_dsn = has_owner_dsn
        # 列白名单由契约/owner 原语保证，这里只剥"非卡字段"（id/时间戳/来源），
        # 不维护第二份列清单——两份清单必然漂移（硬约束：不给表再加投影）。
        self._skip = set(skip_columns)

    # 默认读写一律**调用期**解析：测试对 importer.is_table_backed /
    # mgmt_public.repo_platform_cards 的 monkeypatch 才能生效（D109 契约）。
    def _rows(self, enabled_only: bool) -> "list[dict]":
        if self._read_rows is not None:
            return self._read_rows(enabled_only=enabled_only)
        # 跨域一律走契约（3 库 4 进程）：矩阵恒 lib 时 `get_service("mgmt")` 返回
        # MgmtServiceLocal（在本进程执行 mgmt 域代码、用 mgmt 自有 DSN），
        # 将来解禁远程调用时自动切 Remote——调用方无需感知拓扑。
        from src.kernel.gsb.provider import get_service  # noqa: PLC0415

        return get_service("mgmt").get_repo_platform_cards(enabled_only=enabled_only)

    def _ready_state(self) -> bool:
        if self._ready is not None:
            return bool(self._ready())
        from src.domains.platform.public import is_table_backed  # noqa: PLC0415

        return bool(is_table_backed())

    def _owner_dsn_state(self) -> str:
        probe = self._has_owner_dsn
        if probe is None:
            try:
                from src.kernel import db_registry  # noqa: PLC0415

                probe = lambda: db_registry.uses_own_dsn("mgmt")  # noqa: E731
            except Exception:  # noqa: BLE001
                return "unknown"
        try:
            return "yes" if probe() else "no"
        except Exception:  # noqa: BLE001
            return "unknown"

    def raws(self) -> "dict[str, dict]":
        try:
            if not self._ready_state():
                log.debug("platform_card: 平台对象表未就绪（is_table_backed=False，"
                          f"owner_dsn={self._owner_dsn_state()}），跳过本地表读卡；"
                          "契约接口/文件卡/代码默认仍生效")
                return {}
            rows = self._rows(enabled_only=True) or []
        except PortNotBound as e:
            # Issue #3848（启动次序）：跨域取卡经 GSB 的 `_ensure_registered()` →
            # pipeline 端口，装配层 bind() 之前必然 PortNotBound。这是**预期时序**
            # （端口在服务首个请求前就绑好了），不是"表读不了"——原先被下面的
            # `except Exception` 记成 "repo_platforms table read failed" WARNING，
            # 每次启动刷一条，还把巡检方向带歪。这里降为 debug + 打点。
            record_startup_degraded("card_source", "port_not_bound")
            log.debug("platform_card: kernel port 未就绪（启动窗口内属预期时序），"
                      f"本次表读卡让位给契约/文件卡/代码默认: {e}")
            return {}
        except Exception as e:  # noqa: BLE001
            record_startup_degraded("card_source", "read_failed")
            log.warning(f"repo_platforms table read failed, fallback to meta+file: {e}")
            return {}
        out: dict[str, dict] = {}
        for row in rows:
            provider = str((row or {}).get("provider") or "")
            if not provider:
                continue
            # Issue #3580（空列投毒）：跨域读原语把 NULL 列答成 ""，照抄进 raw 会让
            # Builder 把可选枚举列（branch_create_form / issue_write_form /
            # pr_head_filter …）当成"显式给了非法值"整卡拒绝，最终回退文件卡——
            # 表行加了也不生效。语义对齐配置文件："键缺席 = 未声明"，
            # 因此**省略空列**，但保留 0 / False 这类有效假值。
            # F-C（Issue #5302）：JSON 声明位（webhook_*）在表里是文本，读侧
            # 统一经投影适配器反序列化；表行为唯一可写事实。
            from src.domains.runtime.vcs.card_projection import row_to_card_raw
            out[provider] = row_to_card_raw(row, row.keys(), self._skip)
        return out


class CardOverridesSource(PlatformCardSource):
    """管理面覆盖层（meta `vcs_platform_overrides`，Issue #3580/A2）。

    配置文件派生的表行（source=config）不允许管理面回写（下次导入按文件冲回），
    所以管理台真正改过的字段单独记在这里，作为读卡链的**最后一层**叠加：
    只含变化过的键，显式置空记 ""（键存在即尊重）。语义实现归
    `card_overrides.CardOverrides`，本来源只负责取数与容错。
    """

    name = "overrides"

    def __init__(self, read_text: Callable[[], str]):
        self._read_text = read_text

    def raws(self) -> "dict[str, dict]":
        from src.domains.runtime.vcs.card_overrides import CardOverrides

        try:
            return CardOverrides.from_json(self._read_text() or "").by_provider
        except Exception as e:  # noqa: BLE001 - 坏 JSON/DB 未就绪都不影响文件卡
            log.warning(f"platform_card: vcs_platform_overrides 解析失败: {e}")
            return {}


class ServerContractCardSource(PlatformCardSource):
    """主控只读契约（`GET /api/runtime/platform-cards`，RUNTIME_TOKEN）。

    worker 引擎进程的唯一取卡通道。失败必须 WARNING 后回落——fail-open
    但不许静默：这条日志就是"平台未注册"与"取卡系统坏了"的分界线。
    """

    name = "server contract"

    def __init__(self, client: PlatformCardContractClient | None = None):
        self._client = client or PlatformCardContractClient()
        #: 本次 raws() 的降级原因（"" = 正常）。装配层据此把「取卡通道坏了」
        #: 从「平台未注册」里分出来（见 card_contract.PlatformCardUnavailableError）。
        self.degraded = ""

    def raws(self) -> "dict[str, dict]":
        self.degraded = ""
        if not self._client.configured():
            # 非 worker 进程（无 RUNTIME_TOKEN）：正常路径，不打日志，也不算降级
            return {}
        try:
            cards = self._client.fetch_cards()
        except PlatformCardUnavailableError as e:
            self.degraded = "contract_unavailable"
            log.warning(f"platform_card: 服务端平台卡契约**通道不可用**（{e}）"
                        "——回落文件卡/代码默认；任务侧会看到 code="
                        "platform_card_contract_unavailable（不是「平台未注册」）")
            return {}
        except PlatformCardContractError as e:
            self.degraded = "contract_error"
            log.warning(f"platform_card: 服务端平台卡契约取卡失败（{e}）"
                        "——回落文件卡/代码默认")
            return {}
        if not cards:
            # 服务端确实没返回任何卡（表里 0 行 enabled）：属配置问题，不算通道故障
            self.degraded = "contract_empty"
        from src.domains.runtime.vcs.card_projection import row_to_card_raw
        return {p: row_to_card_raw(raw, raw.keys()) for p, raw in cards.items()}


class PlatformCardAssembler:
    """按优先级链把多个来源装配成 {provider: raw}，再交给 Builder 建卡。

    优先级（S83/D59 + D109，Issue #3632 未改）：
        表 / 契约（整卡覆盖） > meta（逐键覆盖） > 文件卡 > 代码默认

    注意**次序与直觉相反**：表/契约是 D109 的运行时真源，行存在时整卡覆盖
    meta/文件合并结果（文件独有平台仍保留）；meta 只是对"基底（文件或代码
    默认）"逐键覆盖，不是最终层。原地实现在 `assemble_raws()` 里依次：
    base(file|builtin) → meta 逐键 merge → 表/契约整卡覆盖。

    文件卡与代码默认二选一：目录在就用文件卡（每平台一个文件的真载体），
    目录缺失才用代码兜底——与改前行为逐字一致。
    """

    def __init__(self, meta: MetaOverlaySource,
                 file_source: FileDirCardSource,
                 builtin: BuiltinCardSource,
                 fallback_sources: "Iterable[PlatformCardSource]",
                 overrides_source: PlatformCardSource | None = None):
        #: 本次装配的降级原因（"" = 所有来源都正常）。门面把它挂到卡缓存上，
        #: clone 端据此区分「取卡通道坏了」与「平台未注册」。
        self.last_degraded = ""
        self.meta = meta
        self.file_source = file_source
        self.builtin = builtin
        self.fallback_sources = tuple(fallback_sources)
        #: 管理面覆盖层（Issue #3580/A2）：必须在表/契约之后叠——它记的是
        #: 「相对配置文件改过的键」，表行整卡覆盖会把它冲掉。
        self.overrides_source = overrides_source

    # ---- 1) raw 装配 --------------------------------------------------------

    def assemble_raws(self) -> "dict[str, dict]":
        if self.file_source.available():
            base = dict(self.file_source.raws())
        else:
            # 目录缺失的 WARNING 由 FileDirCardSource.raws() 统一打
            self.file_source.raws()
            base = self.builtin.raws()

        # 表 / 契约：整卡覆盖（D109 运行时真源；A 方案后是唯一权威）
        self.last_degraded = ""
        table_raws: dict[str, dict] = {}
        for source in self.fallback_sources:
            raws = source.raws()
            _deg = str(getattr(source, "degraded", "") or "")
            if _deg and _deg != "contract_empty" and not self.last_degraded:
                self.last_degraded = _deg
            if not raws:
                continue
            for provider, raw in raws.items():
                base[provider] = dict(self._credential_fields_from_base(raw, base.get(provider)))
                table_raws[provider] = dict(base[provider])
            log.info(f"platform cards from {source.name}: {sorted(raws)}")
            break

        # meta / 覆盖层：**只补表里没有的平台**（A 方案：表存在即为唯一真源）。
        # 这条降级路径保留两个用途：① 表未就绪（导入器未跑）；② 测试注入卡。
        # 表已有该平台时 meta 一律不参与，杜绝「改了不生效 / 双真源」的老坑。
        for provider, raw in self.meta.raws().items():
            if provider in table_raws:
                continue
            merged = dict(base.get(provider) or {})
            merged.update(raw)
            base[provider] = merged

        if self.overrides_source is not None:
            for provider, raw in self.overrides_source.raws().items():
                if provider in table_raws:
                    continue
                base[provider] = {**(base.get(provider) or {}), **raw}

        # 管理面覆盖层最后叠（A2）：只含变化过的键，显式置空为 ""
        if self.overrides_source is not None:
            _ov = self.overrides_source.raws()
            for _p, _fields in _ov.items():
                # A 方案：表里已有该平台 → 表是唯一真源，老 meta 覆盖不得再叠加，
                # 否则升级实例上"管理面改卡不生效"（本函数上面 338 行注释的口径）。
                if _p in table_raws:
                    continue
                if _p in base and _fields:
                    _merged = dict(base[_p])
                    _merged.update(_fields)
                    base[_p] = _merged
            if _ov:
                log.info(f"platform card overrides applied: {sorted(_ov)}")
        return base

    # ---- 1b) 凭据列的「未声明」判定 ------------------------------------------

    @staticmethod
    def _credential_fields_from_base(raw: dict, base_raw: "dict | None") -> dict:
        """表/契约卡覆盖文件卡时，两个凭据列字段按「未声明」语义回落到文件声明。

        背景（S128/D106 终态）：`token_storage_field` / `webhook_token_field` 的空串
        是**声明**——该平台没有 managed_repos 物理列，凭据只落 grape_t_repo_credentials。
        而表行经 `row_to_card_raw` 投影时，NULL 列统一成 ""，于是「显式空串」与
        「这行没配」在表里长得一样；整卡覆盖会把文件卡里的真实声明冲掉，Builder 随即
        回退派生列名（`bot_gitee_token` / `gitee_webhook_token`），冷启动时把 S128 已
        退役的 gitee/gitlab 四列重新建出来，写路径也重新双写回退役列。

        口径（只为这两个键开例外，其余键的整卡覆盖语义不变）：
        - 表/契约给了非空列名 → 以它为准（加卡即接入）；
        - 表/契约给空串且文件卡声明了（含显式 ""）→ 用文件声明；
        - 两边都没声明 → 丢掉该键，让 Builder 派生列名（gitcode/github 存量列语义）。
        """
        from src.domains.runtime.vcs.card_projection import SEMANTIC_EMPTY_KEYS

        merged = dict(raw)
        base = base_raw or {}
        for key in SEMANTIC_EMPTY_KEYS:
            if _declaration_absent(merged, key):
                if key in base:
                    merged[key] = base[key]
                else:
                    merged.pop(key, None)
        # D1（Issue #5302）：归一化声明位是文件卡新增字段，存量表行没有这些列。
        # 表/契约整卡覆盖时缺失即「未声明」——回落到文件卡声明，避免升级后
        # 动作词表/正文路径静默丢失（与上面凭据列同一「显式声明优先」口径）。
        for key in _WEBHOOK_DECLARATION_FIELDS:
            if _declaration_absent(merged, key) and key in base:
                merged[key] = base[key]
        return merged

    # ---- 2) 建卡（含非法回退） ----------------------------------------------

    def build(self, builder: Callable[[str, dict], object],
              error_type: "type[Exception]") -> dict:
        cards = {}
        for provider, raw in self.assemble_raws().items():
            try:
                cards[provider] = builder(provider, raw)
                continue
            except error_type as e:
                # meta 合并产物非法：退回纯文件卡（meta 覆盖被拒），不静默丢平台
                fallback_raw = (self.file_source.raws().get(provider)
                                if self.file_source.available() else None)
                if fallback_raw is not None:
                    log.warning(f"platform_card: {provider} meta 合并卡非法（{e}），回退文件卡")
                    try:
                        cards[provider] = builder(provider, fallback_raw)
                        continue
                    except error_type as e2:  # noqa: BLE001
                        e = e2
                log.error(f"platform_card: {provider} 卡构建失败: {e}（整卡拒绝）")
        return cards

def default_assembler(config_dir: str,
                      read_config_dir: Callable[[str], "dict[str, dict]"],
                      defaults: "dict[str, dict]",
                      *,
                      read_meta: Callable[[], str] | None = None,
                      table_source: PlatformCardSource | None = None,
                      server_source: PlatformCardSource | None = None,
                      overrides_source: PlatformCardSource | None = None,
                      ) -> PlatformCardAssembler:
    """按部署实况装配来源链（门面 `platform_card` 的唯一入口）。

    Args:
        config_dir:       `configs/platforms` 目录（随包下发 → worker 上也有）。
        read_config_dir:  目录读取器（platform_card._builtin_raws_from_dir，
                          负责键集守卫与整卡拒绝）。
        defaults:         代码内置默认卡。
        read_meta:        meta 读取器（缺省走 mgmt public 原语）。
        table_source:     owner 库表来源（缺省自有列清单由调用方给）。
        server_source:    主控契约来源。

    这里用**工厂函数**而不是在门面里写装配分支：加来源（例如将来走 GSB 服务
    发现）只改本函数，`_build_cards` 保持不变。
    """
    meta = MetaOverlaySource(read_meta or _read_meta_via_mgmt)
    file_source = FileDirCardSource(config_dir, read_config_dir)
    builtin = BuiltinCardSource(defaults)
    fallbacks = [src for src in (table_source, server_source) if src is not None]
    return PlatformCardAssembler(meta=meta, file_source=file_source,
                                 builtin=builtin, fallback_sources=fallbacks,
                                 overrides_source=overrides_source)


def _read_meta_via_mgmt() -> str:
    """meta `vcs_providers_config`（跨域走 owner 域 public 原语，不裸 SELECT）。"""
    from src.domains.mgmt import public as _mgmt_public  # noqa: PLC0415

    return _mgmt_public.get_meta_value("vcs_providers_config") or ""
