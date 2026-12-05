from src.kernel.id_gen import uuid7_str
"""缺插件协商（D1-a，Issue #1090 / 插件市场 C2）。

职责（Spec In Scope）：
- Agent 检测到任务所需插件不在能力清单中 → 生成结构化「缺插件报告」
  （missing_plugin_report）；
- 由报告构造「建议安装项」（plugin_install_request），对齐 B3（#1086）
  统一插件卡片/确认单字段契约：name(@owner/name)/version/namespace/
  credentials_required/reason/source_task；
- 提交补装请求：契约对接市场服务端（src.api.plugin_market
  .create_plugin_install_request，B3/B1 合入后生效）；未合入或提交失败 →
  降级为 comment 通道（Agent 回帖协商，用户确认后走补装），不抛异常、
  不阻塞任务核心链路（降级先行）。

协商触发（Spec 决策）：Agent 主动报告（模型判断，依据 Prompt 注入的能力
清单与任务需求比对），覆盖面广于硬编码能力探测。
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from src.kernel.config import env_int

logger = logging.getLogger(__name__)

REPORT_TYPE = "missing_plugin_report"
REQUEST_TYPE = "plugin_install_request"

#: 缺件队列保留期，天（A7/B2 数值证据门 · PR #2871 待决策清单）：
#: `<undecided: 需要实测入队速率与运营查询窗口>`——默认 30 为工程临时值
#: （队列低频、行小，此前只增不删的形态下防表无限增长），可用
#: PLUGIN_INSTALL_REQUEST_TTL_DAYS 收紧/放宽（env_int 受控解析，非法值回退
# 并告警）。归档需求出现前不建第二张表，超期行直接清理（保留期内语义不变）。
_QUEUE_TTL_DAYS = env_int(
    "PLUGIN_INSTALL_REQUEST_TTL_DAYS", 30,
    why="缺件安装队列保留天数（A7 待定值：临时工程默认，见 PR #2871 待决策清单）")


def _purge_stale_queue_rows(c) -> int:
    """删除超保留期的队列行（A7：防只增不删；尽力而为，失败不阻断入队）。

    created_at 列两后端同为 'YYYY-MM-DD HH:MM:SS' 文本形态，字典序即时间序，
    与 Python 生成的 cutoff 字符串直接比较（双后端同语义，不引入方言函数）。
    """
    try:
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(days=_QUEUE_TTL_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        cur = c.execute(
            "DELETE FROM grape_t_plugin_install_requests WHERE created_at < ?", (cutoff,))
        return int(getattr(cur, "rowcount", 0) or 0)
    except Exception:
        return 0


def _plugin_name(entry) -> str:
    """容忍 str / dict（{"name": ...}）两种所需能力表达。"""
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        return (entry.get("name") or "").strip()
    return ""


def build_missing_plugin_report(required, installed=None, task_ref: str = "") -> dict:
    """比对任务所需插件与已装清单 → 结构化缺插件报告。

    required: list[str | dict]（dict 可带 reason，如 {"name": "@o/x", "reason": "..."}）；
    installed: list[dict]（collect_plugin_capabilities 归一化条目）或 list[str]。
    返回 {"type", "task_ref", "missing": [{name, reason, status}],
          "installed_names": [...], "degraded": bool}。
    """
    installed = installed or []
    installed_names = []
    for it in installed:
        n = _plugin_name(it) or (it.get("name", "") if isinstance(it, dict) else "")
        if n:
            installed_names.append(n)
    installed_set = set(installed_names)

    missing, seen = [], set()
    for entry in (required or []):
        name = _plugin_name(entry)
        if not name or name in seen:
            continue
        seen.add(name)
        if name in installed_set:
            continue
        reason = entry.get("reason", "") if isinstance(entry, dict) else ""
        missing.append({"name": name, "reason": reason or "required by task", "status": "missing"})

    return {
        "type": REPORT_TYPE,
        "task_ref": task_ref,
        "missing": missing,
        "installed_names": sorted(installed_set),
        "degraded": bool(missing),
    }


def build_install_request(report: dict, task_ref: str = "") -> dict:
    """由缺插件报告构造建议安装项（B3 统一确认单契约 payload）。

    契约字段（对齐 B3 统一插件卡片）：
    - name: @owner/name 命名空间全名；namespace: owner 段；version: 缺省 latest
    - credentials_required: 凭据声明（报告未携带时为空数组，卡片上补配）
    - reason: 安装原因（来自报告）；source_task: 发起任务
    """
    items = []
    for m in (report or {}).get("missing", []):
        name = m.get("name", "")
        namespace = name.split("/")[0] if "/" in name else ""
        items.append({
            "name": name,
            "namespace": namespace,
            "version": m.get("version") or "latest",
            "credentials_required": m.get("credentials_required") or [],
            "reason": m.get("reason") or "required by task",
        })
    return {
        "type": REQUEST_TYPE,
        "items": items,
        "source_task": task_ref or (report or {}).get("task_ref", ""),
        "channel": "confirmation_card",
    }


def _enqueue_unified_queue(request: dict, repo_key: str = "", agent_type: str = "",
                           runtime_id: int = 0, source: str = "agent_report") -> dict:
    """入 #1089 统一确认队列 grape_t_plugin_install_requests（B3 确认单落地队列）。

    - source：agent_report（D1-a Agent 主动上报）/ console（#5490 控制台请求安装）；
    - 幂等：同插件同来源同作用域同 runtime 已存在 queued 请求 → deduped，不重复入队；
      runtime_id 必须入去重键：#5490 面板按 runtime_id 读队列，同仓库不同引擎各自
      排队才不会互相吞掉（否则 runtime B 的请求 deduped 且无任何排队反馈）。
    - 表未就绪/写库异常 → {"ok": False}，由调用方继续降级。
    - 队列归属 runtime 域（迁移 202612040007 建表），读写统一走
      `db_pair("runtime")`，保证 mgmt 路由/worker 进程都落到 owner 库。
    """
    queued, deduped = [], []
    try:
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("runtime")
        with db_lock:
            c = db.cursor()
            # A7：入队是低频写路径，顺带清理超保留期行（尽力而为，不影响入队结果）
            purged = _purge_stale_queue_rows(c)
            if purged:
                logger.debug("plugin_install_requests purged %d stale row(s)", purged)
            for it in (request or {}).get("items", []):
                if not isinstance(it, dict):
                    continue
                name = str(it.get("name", "")).strip()
                if not name:
                    continue
                dup = c.execute(
                    "SELECT 1 FROM grape_t_plugin_install_requests WHERE plugin_name=? "
                    "AND source=? AND repo_key=? AND runtime_id=? AND status='queued' LIMIT 1",
                    (name, source, repo_key or "", runtime_id or 0)).fetchone()
                if dup:
                    deduped.append(name)
                    continue
                c.execute(
                    "INSERT INTO grape_t_plugin_install_requests "
                    "(id, plugin_name, version, source, runtime_id, repo_key, agent_type, status) "
                    "VALUES (?,?,?,?,?,?,?,'queued')",
                    (uuid7_str(), name, str(it.get("version", "") or ""), source,
                     runtime_id or 0, repo_key or "", agent_type or ""))
                queued.append(name)
            db.commit()
    except Exception:
        return {"ok": False, "queued": [], "deduped": []}
    if not queued and not deduped:
        return {"ok": False, "queued": [], "deduped": []}
    return {"ok": True, "queued": queued, "deduped": deduped}


def list_install_requests(runtime_id: int = 0, repo_key: str = "",
                          plugin_name: str = "", limit: int = 200,
                          repo_keys=None) -> list[dict]:
    """读取缺件安装队列（控制台排队态渲染 / 排障；Issue #5490）。

    支持按 runtime_id / repo_key / plugin_name 过滤，最新在前；表未就绪或
    读取异常 → []（降级先行，不影响页面其余数据）。

    - repo_keys（A9，PR #2871）：repo_key 为空时的**可见仓库集合**（set/list，
      None = 不限，仅供内部/测试）。空集合 → []；给定时按 `repo_key IN (…)`
      过滤，队列不再对空过滤全表可读。repo_key 与 repo_keys 同时给定时以
      repo_key 精确过滤为准（调用方已先过 check_repo_access）。
    """
    try:
        from src.kernel.owner_db import db_pair
        db, _db_lock = db_pair("runtime")
        where, params = [], []
        if repo_key:
            where.append("repo_key=?")
            params.append(repo_key)
        elif repo_keys is not None:
            keys = sorted({str(k or "").strip() for k in repo_keys
                           if str(k or "").strip()})
            if not keys:
                return []
            where.append("repo_key IN (%s)" % ",".join("?" * len(keys)))
            params.extend(keys)
        if runtime_id:
            where.append("runtime_id=?")
            params.append(int(runtime_id))
        if plugin_name:
            where.append("plugin_name=?")
            params.append(plugin_name)
        sql = ("SELECT plugin_name, version, source, runtime_id, repo_key, agent_type, "
               "status, created_at, updated_at FROM grape_t_plugin_install_requests")
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(int(limit or 200), 500)))
        # 单条只读查询不持 db_lock（避免请求路径排队）
        rows = db.cursor().execute(sql, tuple(params)).fetchall()
        return [{
            "plugin_name": r[0], "version": r[1] or "", "source": r[2] or "",
            "runtime_id": r[3] or 0, "repo_key": r[4] or "", "agent_type": r[5] or "",
            "status": r[6] or "queued", "created_at": r[7] or "", "updated_at": r[8] or "",
        } for r in rows]
    except Exception:
        return []


def submit_install_request(request: dict, repo_key: str = "", agent_type: str = "",
                           runtime_id: int = 0, source: str = "agent_report") -> dict:
    """提交补装请求（契约对接 + 降级先行，绝不抛异常）。

    提交源链（命中即返回）：
    1. B3 市场服务端契约：src.api.plugin_market.create_plugin_install_request(request)
       （B1/B3 合入后提供；返回统一确认单引用 dict）→ channel=confirmation_card；
    2. #1089 统一确认队列：grape_t_plugin_install_requests 入队（source 可指定，幂等去重）
       → channel=unified_queue；
    3. 均未就绪/失败 → 降级 comment 通道：
       {"submitted": False, "channel": "comment", "reason": ..., "request": ...}
       Agent 将协商文本回帖/写入报告，用户确认后走补装——不阻塞核心链路。
    """
    try:
        from src.api.plugin_market import create_plugin_install_request
        confirm_ref = create_plugin_install_request(request)
        return {"submitted": True, "channel": "confirmation_card",
                "confirm_ref": confirm_ref or {}, "request": request}
    except ImportError:
        pass
    except Exception as exc:
        # 市场契约存在但异常 → 继续源链降级，不阻塞；debug 留痕便于诊断
        logger.debug("plugin_market create_plugin_install_request failed, "
                     "degrading to next source: %s", exc, exc_info=True)
    enq = _enqueue_unified_queue(request, repo_key=repo_key, agent_type=agent_type,
                                 runtime_id=runtime_id, source=source)
    if enq.get("ok"):
        return {"submitted": True, "channel": "unified_queue",
                "queued": enq.get("queued", []), "deduped": enq.get("deduped", []),
                "request": request}
    return {"submitted": False, "channel": "comment",
            "reason": "plugin_market_api_unavailable", "request": request}


def render_negotiation_comment(report: dict, request: dict) -> str:
    """降级 comment 通道：生成用户可见的协商文本（缺插件报告 + 建议安装项 + 确认指引）。"""
    task_ref = (report or {}).get("task_ref") or (request or {}).get("source_task", "")
    lines = [f"[degraded] 缺插件协商（任务 {task_ref or '-'}）",
             "", f"```json\n{json.dumps(report, ensure_ascii=False)}\n```", "",
             "建议安装项（统一确认单）："]
    for it in (request or {}).get("items", []):
        cred = "、".join(it.get("credentials_required") or []) or "无"
        lines.append(
            f"- {it.get('name')}（version: {it.get('version')}，namespace: {it.get('namespace') or '-'}，"
            f"凭据: {cred}）— {it.get('reason')}")
    lines.append("")
    lines.append("安装需经统一确认单确认后执行（@[确认]）；确认前本任务按降级路径继续，不阻塞核心链路。"
                 "补装完成后能力自动恢复。")
    return "\n".join(lines)
