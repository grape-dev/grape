"""缺陷指纹：把「同一个问题的不同措辞」归一到同一个确定性 key。

背景
----
`feedback_issue_converter` 原来的幂等只比「标题归一化全等」，而 agent 每次按
自己的话写标题（实测同一批反馈里绝大多数标题互不相同），同一缺陷换一种措辞就
会被再建一条 Issue。指纹把「同一个缺陷」变成确定性 key，供建单前去重与限额使用。

做法（确定性，无 LLM）
----------------------
反馈 `description` 是 runbook 强制写的结构化串：
``source_agent=..; skill=..; evidence=..; repro=..; expected=..; actual=..``
从中取 ``actual`` → ``evidence`` → ``repro`` 作为「报错签名」，抽 **技术锚点**：

- 标识符/包名/表名（含下划线，如 ``distributed_locks``、``branch_guard``）；
- 命令行 flag（``--state``、``--write-tree``）；
- 异常类/错误码（``ImportError``、``http404``）。

归一化去掉 PR/Issue 号、sha、行号、路径、版本号，只保留锚点集合。
锚点不足（<2 个）或没有「硬标识」时**不产出指纹**，调用方退回原「标题全等」
行为 —— 宁可漏合并，也不把两个不同问题并成一条。

指纹 = sha1(目标仓 | 技能 | 排序去重后的锚点集)，取前 _FP_HEX_LEN 个 hex 字符。
同一缺陷无论多少次、换多少种写法，锚点集合一致 → 同一指纹。

限制与取舍
----------
- 只对 ``source='agent'`` 的自动反馈启用（真人反馈走原路，不受限流影响）。
- 指纹只是「限流键」，不合并 Issue 正文、不追评论；被限流的那条反馈行标记
  ``conversion_state='throttled'`` 留在库里可查。
"""
from __future__ import annotations

import hashlib
import re

#: 抽取结构化字段（runbook 约定 key=value，分号分隔）。
_FIELD_RE = re.compile(
    r"(source_agent|skill_version|skill_scope|skill|env|cli|os|repo|evidence|repro|expected|actual)"
    r"\s*=\s*([^;]*)")

#: 锚点候选：英文标识符（>=3 字符）与长 flag。
_IDENT_RE = re.compile(r"[a-z_][a-z0-9_\-]{2,}")
_FLAG_RE = re.compile(r"--[a-z][a-z0-9\-]{2,}")
# HTTP 状态码锚点必须带上下文（http/status/code 前缀）：裸三位数（行号 :500、
# 耗时 502ms）不是缺陷特征，按它取指纹会把同一缺陷按行号拆成两条（QA F1）。
_HTTP_RE = re.compile(r"\b(?:http|status(?:\s*code)?|code)\s*[:=]?\s*([45]\d\d)\b")

#: 通用词（几乎每条反馈都出现，不能作为锚点，否则全被并到一起）。
_GENERIC = {
    "source", "agent", "feedback", "grape", "skill", "skills", "skill_dir", "runbook",
    "step", "issue", "issues", "pr", "pulls", "status", "state", "json", "cli", "env",
    "repo", "worker", "error", "errors", "failed", "failure", "http", "https", "url",
    "localhost", "server", "token", "auth", "file", "files", "path", "command", "cmd",
    "output", "result", "test", "tests", "true", "false", "none", "null", "http500",
    # 语言/运行时噪声（QA I1）：traceback 的 from/import/line、锁等待的 lock/wait/
    # timeout 几乎随处可见，留着会让「≥2 锚点」门槛形同虚设，也会把不同缺陷拉近。
    "from", "import", "name", "cannot", "line", "lock", "wait", "timeout", "while",
}

#: 指纹截断长度（hex 字符）。64 位来自生日界估算：同仓一年新增缺陷基数量级 1e5 时，
#: 碰撞概率 ≈ n²/2^65 ≈ 2.7e-10，远低于任何实际误并容忍度；而 16 位仍短到可以
#: 直接进日志与排障查询（32 位只会让日志更难读，安全性收益可忽略）。
_FP_HEX_LEN = 16

#: 产出指纹所需的最少锚点数。来源=实测样本：在真实反馈上衡量「锚点数 vs 误并」，
#: 2 个锚点且含 1 个硬标识时零误并；降到 1 个锚点时，不同缺陷会因共享单个通用
#: 标识符（线程名、异常类）被并成同一条（例：import 语句与锁名各取其一）。因此
#: 1 个锚点一律回退标题全等查重，宁可漏并不误并。
_MIN_ANCHORS = 2


def parse_fields(description: str) -> dict:
    """解析 description 的结构化字段（同名取首次出现，避免后段正文干扰）。"""
    out: dict = {}
    for m in _FIELD_RE.finditer(description or ""):
        out.setdefault(m.group(1), (m.group(2) or "").strip())
    return out


def anchors_of(text: str) -> tuple:
    """从报错签名里抽技术锚点集合（排序后的 tuple，便于稳定比较）。"""
    if not text:
        return ()
    t = (text or "").lower()
    codes = {"http" + c for c in _HTTP_RE.findall(t)}
    # 去「变量化的噪声」：sha/commit/version 这类键值本身不是缺陷特征，留着会让
    # 同一缺陷因为多带一个 sha= 就分成两个指纹。
    t = re.sub(r"\b(sha|commit|build|version|rev|line|id)\s*[=:]\s*[0-9a-z_.\-]*", " ", t)
    # 去 sha / 路径 / 数字，避免「不同次数」被当成不同缺陷
    t = re.sub(r"\b[0-9a-f]{8,}\b", " ", t)
    # 路径整段抹掉（含文件名）：同一缺陷换机器/换目录不能变成两个指纹；
    # 只按「/」拆半会残留 dist/、skills 这类目录名，仍会分叉，故整段替换。
    t = re.sub(r"[A-Za-z0-9_.\-]*/[A-Za-z0-9_./\-]*", " /path ", t)
    t = re.sub(r"\d+", " ", t)
    found = set(_IDENT_RE.findall(t)) | set(_FLAG_RE.findall(t)) | codes
    return tuple(sorted(a for a in found if a not in _GENERIC and len(a) > 2))


def _signature_text(desc_fields: dict) -> str:
    """报错签名取值顺序：actual > evidence > repro（缺则空串 → 无指纹）。"""
    for key in ("actual", "evidence", "repro"):
        val = (desc_fields.get(key) or "").strip()
        if val:
            return val
    return ""


def has_hard_anchor(anchors) -> bool:
    """是否存在「硬标识」：带下划线的标识符或长 flag（表名/包名/命令参数）。"""
    return any(("_" in a or a.startswith("--")) for a in anchors)


def defect_fingerprint(target_repo: str, skill_name: str, description: str) -> str:
    """返回缺陷指纹（16 位 hex）；锚点不足时返回空串（调用方退回标题全等）。"""
    anchors = anchors_of(_signature_text(parse_fields(description)))
    if len(anchors) < _MIN_ANCHORS or not has_hard_anchor(anchors):
        return ""
    sig = f"{target_repo or ''}|{skill_name or ''}|{','.join(anchors)}"
    return hashlib.sha1(sig.encode("utf-8")).hexdigest()[:_FP_HEX_LEN]