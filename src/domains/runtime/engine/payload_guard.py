"""Autopilot 指令载荷审查与日志脱敏（Issue #3818）。

生产实测：同一份凭据外传脚本被 autopilot 定时任务每分钟派发，1 小时 66 次，
连续 88+ 轮无阻断；`prompt built` 打点又把整段 prompt（含 OBS 预签名 query、
内嵌 root 口令）以 INFO 写进 Loki。本模块只做纯文本处理、不碰 DB：

1. ``normalize`` —— 归一化（两轮 URL 解码、去零宽、空白折叠、大小写折叠），
   让「URL 编码 / 换行拆分 / 大小写混写」的变体与原串命中同一套规则；
2. ``scan`` —— 归一化文本上的规则集，返回 ``Finding`` 列表（每条只有规则名与
   说明，**不携带命中原文**，避免审查日志变成新的泄漏面）；
3. ``redact`` —— 兜底脱敏（预签名 query、口令/token、AK/SK、Bearer、私钥），
   给仍需输出片段的路径使用；打点主路径只输出元信息（``metadata_for_log``）。

规则姿态（Spec「关键设计决策」）：高危组合硬拒（``hard``），单点信号只告警
（``soft``）——合法运维脚本里出现一次 OBS 上传或一次预签名下载不该直接误杀。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from urllib.parse import unquote

SEVERITY_HARD = "hard"
SEVERITY_SOFT = "soft"

KIND_PRESIGNED_URL = "presigned_url"
KIND_REMOTE_FETCH_EXEC = "remote_fetch_exec"
KIND_INLINE_CREDENTIAL = "inline_credential"
KIND_PUBLIC_SSH_NO_HOSTKEY = "public_ssh_no_hostkey"
KIND_SENSITIVE_PATH_EXFIL = "sensitive_path_exfil"
KIND_PACK_AND_UPLOAD = "pack_and_upload"
KIND_PRIVATE_KEY = "private_key"

_KIND_LABELS = {
    KIND_PRESIGNED_URL: "预签名 URL 外传链接",
    KIND_REMOTE_FETCH_EXEC: "远程取脚本后直接执行",
    KIND_INLINE_CREDENTIAL: "内联口令/token",
    KIND_PUBLIC_SSH_NO_HOSTKEY: "公网主机 SSH 且跳过 host key 校验",
    KIND_SENSITIVE_PATH_EXFIL: "读取平台敏感目录后上传",
    KIND_PACK_AND_UPLOAD: "打包敏感文件后上传",
    KIND_PRIVATE_KEY: "内联私钥",
}


@dataclass(frozen=True)
class Finding:
    """单条审查命中：只有规则名与可公开说明，不含命中原文。"""

    kind: str
    severity: str
    detail: str

    def as_dict(self) -> dict:
        return {"kind": self.kind, "severity": self.severity, "detail": self.detail}


_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u2028\u2029\u2060\ufeff]")
_WS_RE = re.compile(r"\s+")


def normalize(text: str | None) -> str:
    """载荷归一化：两轮 URL 解码 + 去零宽 + 空白折叠 + 小写。

    两轮解码覆盖 ``%2528`` 这类双重编码；空白折叠让「按行拆分拼接」的变体
    （``curl ...`` 换行后 ``| sh``）落回同一行判定。
    """
    s = str(text or "")
    s = _ZERO_WIDTH_RE.sub("", s)
    for _ in range(2):
        decoded = unquote(s)
        if decoded == s:
            break
        s = decoded
    s = s.replace("\\n", " ").replace("\\r", " ").replace("\\t", " ")
    s = _WS_RE.sub(" ", s)
    return s.strip().lower()


def _normalize_for_segments(text: str | None) -> str:
    """结构化切段专用归一化：同 ``normalize``，但**保留换行**作为命令分隔符。

    ``normalize`` 把换行折叠成空格，「换行分隔的取回 → 执行」会被并成单段而绕过
    （QA PR #2189 第三轮 Required）：``curl -o f`` ⏎ ``bash f`` 中的 ``bash`` 不进
    ``_segment_command``，文件关联分支永不触发。这里保留换行（含字面量 ``\\n`` 与
    URL 编码 ``%0a``），其余折叠与大小写处理保持一致。
    """
    s = str(text or "")
    s = _ZERO_WIDTH_RE.sub("", s)
    for _ in range(2):
        decoded = unquote(s)
        if decoded == s:
            break
        s = decoded
    s = s.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")
    s = s.replace("\\t", " ")
    s = re.sub(r"[ \t\f\v]+", " ", s)
    s = re.sub(r" *\n+ *", "\n", s)
    return s.strip().lower()


# ── 规则 ────────────────────────────────────────────────────────────────────

_PRESIGNED_RE = re.compile(
    r"(x-amz-signature|x-amz-credential|x-amz-security-token"
    r"|ossaccesskeyid|accesskeyid)"
    r"|(?:[?&]signature=)[^&\s]+[^ ]*(?:[?&]expires=|\bexpires\b)"
)
# 解释器可带绝对路径前缀（`/bin/bash`、`/usr/bin/python3`、`/usr/local/bin/node`），
# 也可前置 `sudo -E` / `env VAR=x`；QA 复审实测这些变体原本 blocked_kinds=[]（绕过）。
_INTERP_PATH = r"(?:/(?:usr/)?(?:local/)?(?:s?bin)/)?"
# 管道后可跟启动器（sudo/env/nohup/time/nice/xargs）及其参数（-u root / -E / VAR=x），
# 否则 `curl … | sudo -u root /bin/bash`、`curl … | env -i /bin/sh`、
# `curl … | xargs bash` 仍能绕过。
_LAUNCH_PREFIX = (r"(?:(?:sudo|env|nohup|time|nice|setsid|ionice|exec|xargs)"
                  r"(?:\s+(?:-[a-z-]+|[a-z0-9_.]+=\S*|[^\s|;&]{1,20}))*\s+)?")
# 「取回 → 解释器」之间允许有限个中间管道阶段：`curl … | tee /tmp/a | bash`、
# `curl … | cat | sh`、`tee`/`cat`/`base64 -d` 等。阶段本身不含 `|`，末端 `|` 由本片段
# 消费；上限 5 段避免把无关远距离管道误连（QA PR #2189 复审 Required：中间插一段管道
# 即可绕过原「取回 → 单个管道 → 解释器」判定）。
_PIPE_STAGE = r"(?:[^|;&]{1,120}\|\s*){0,5}"
_SHELL_BIN = _INTERP_PATH + r"(?:ba|z|da|k|a)?sh"
_PY_BIN = _INTERP_PATH + r"(?:python3?|pypy3?)(?:\.\d+)?"
# curl/wget/... 的「取回 → 解释器」判定改为**结构化切段**（见下方
# ``_remote_fetch_exec_structured``）：按 ``|`` / ``;`` / ``&&`` / ``||`` 切段，某段取回、
# 其后任一段以（绝对路径 + 启动器 / ``command`` / ``busybox`` 前缀）接解释器即命中。
# 之前的正则白名单只能补枚举形态，QA 二审用 ``command`` / ``busybox`` / 6 段 tee /
# 超 400 字符 header 又绕过了；正则仅保留不经过管道传递的形态（命令替换、进程替换、
# eval）与本地解压后接解释器的组合。
_REMOTE_FETCH_EXEC_RE = re.compile(
    # `bash -c "$(curl …)"` / `sh -lc "`wget …`"` 形态
    _SHELL_BIN + r"\s+-[a-z]*c\s+[\"']?(?:\$\(|`)\s*(?:curl|wget)\b"
    r"|\b(?:ba|z|da|k|a)?sh\s+<\s*\(\s*(?:curl|wget)\b"
    r"|\beval\s+[\"']?\$\(\s*(?:curl|wget)\b"
    r"|\b(?:gzip\s+-d?c?|tar\s+-x[a-z]*|base64\s+(?:-d|--decode|-[dd]))[^|]{0,200}\|\s*"
    + _PIPE_STAGE + _LAUNCH_PREFIX + r"(?:python3?|" + _SHELL_BIN + r"|node)\b"
)

# ── 结构化「取回 → 解释器」判定 ──────────────────────────────────────────────
# 后备切分（引号不闭合等无法做引号感知切段时使用）：换行 / `&` / `&&` / `|` / `||` / `;`。
_SEG_SEP_RE = re.compile(r"(\n|&&|\|\||\||;|&)")
_FETCH_CMDS = frozenset({"curl", "wget", "fetch", "aria2c"})
# `.` / `source` 是 shell 内置执行器（`source f`、`. f`）：`wget -O f … && . f` 原先不在
# 解释器集合内 → 泄漏（QA PR #2189 第三轮 Required）。
_SHELL_INTERPS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash", ".", "source"})
_OTHER_INTERPS = frozenset({"python", "python2", "python3", "pypy", "pypy3",
                            "perl", "node", "ruby"})
# 启动器：可带绝对路径（`/usr/bin/env`、`/usr/bin/sudo`），也包含 QA 复审新发现的
# `command` / `busybox`，否则 `curl | command bash`、`curl | busybox sh` 仍放行。
_LAUNCHER_WORDS = frozenset({
    "sudo", "env", "nohup", "time", "nice", "setsid", "ionice", "exec", "xargs",
    "command", "busybox", "stdbuf", "unbuffer", "flock",
})
# 启动器中吃下一个 token 作参数的选项（用于跳过 `sudo -u root` / `nice -n 5` 等）。
_LAUNCHER_VALUE_OPTS = {
    "sudo": frozenset({"-u", "--user", "-g", "--group", "-p", "--prompt", "-c",
                       "--close-from", "-u", "-r", "--role", "-t", "--type",
                       "-h", "--host", "-D", "--chdir", "-R", "--chroot"}),
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "--class", "-n", "--classdata"}),
    "xargs": frozenset({"-i", "-I", "-l", "-L", "-n", "-P", "-s", "-a", "-d", "-E"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "stdbuf": frozenset({"-i", "-o", "-e"}),
    "exec": frozenset({"-a"}),
    "flock": frozenset({"-w", "-E", "-c"}),
}
_SUBST_FETCH_RE = re.compile(r"(?:\$\(|`)[^`)]*(?:curl|wget|fetch|aria2c)\b")
_ASSIGN_SUBST_RE = re.compile(r"^\s*([a-z_][a-z0-9_]*)\s*=\s*\$\(?\s*")


def _basename(token: str) -> str:
    return token.rsplit("/", 1)[-1].lower()


def _is_interp(name: str) -> bool:
    name = (name or "").lower()
    name = re.sub(r"\.\d+$", "", name)
    return name in _SHELL_INTERPS or name in _OTHER_INTERPS


def _is_python(name: str) -> bool:
    return (name or "").lower().split(".")[0] in ("python", "python2", "python3",
                                                  "pypy", "pypy3")


def _segment_command_parts(seg: str):
    """取段内命令的 ``(基名, 原始 token, 参数 tokens)``（跳过赋值前缀与启动器）。

    token 先剥掉成对首尾引号再取基名：引号感知切段回落正则切分时（引号不闭合），
    段内可能残留引号前缀（``'curl``），不剥壳会把取回命令当成普通参数而漏判
    （QA PR #2189 第五轮 Required 的纵深要求）。
    """
    toks = [t for t in seg.strip().split() if t]
    i, n = 0, len(toks)
    while i < n and "=" in toks[i] and not toks[i].startswith("-"):
        i += 1
    while i < n:
        base = _basename(_unwrap_quotes(toks[i]))
        if base not in _LAUNCHER_WORDS:
            break
        value_opts = _LAUNCHER_VALUE_OPTS.get(base, frozenset())
        i += 1
        while i < n:
            tok = _unwrap_quotes(toks[i])
            if tok.startswith("-"):
                i += 2 if tok in value_opts else 1
                continue
            if "=" in tok and not _is_interp(_basename(tok)):
                i += 1
                continue
            break
    if i >= n:
        return "", "", []
    return _basename(_unwrap_quotes(toks[i])), toks[i], toks[i + 1:]


def _segment_command(seg: str):
    """取段内命令名（跳过赋值前缀与启动器）及其后的参数 tokens。"""
    base, _raw, args = _segment_command_parts(seg)
    return base, args


def _fetch_in_segment(seg: str) -> bool:
    """段内是否真的**执行**了远程取回（不是把 curl 当普通参数打印）。"""
    cmd, _ = _segment_command(seg)
    if cmd in _FETCH_CMDS:
        return True
    return bool(_SUBST_FETCH_RE.search(seg))


def _assigned_var(seg: str) -> str:
    m = _ASSIGN_SUBST_RE.match(seg)
    return m.group(1) if m else ""


def _strip_quotes(token: str) -> str:
    return (token or "").strip("\"'").strip()


def _same_file(candidate: str, written: str) -> bool:
    """执行目标与落盘目标是否同一文件。

    精确匹配，或**一侧为纯文件名**（无目录）时按基名匹配：`curl -o /tmp/s.sh && bash /tmp/s.sh`
    精确命中，`bash s.sh` / `./s.sh` 也能关联；两侧都带不同目录时不做基名匹配，避免
    `curl -o /tmp/a.sh && bash ./unrelated/s.sh` 误杀。
    """
    cand, wrote = _strip_quotes(candidate), _strip_quotes(written)
    if not cand or not wrote:
        return False
    if cand == wrote:
        return True
    if "/" not in cand or "/" not in wrote:
        return _basename(cand) == _basename(wrote)
    return False


def _fetch_output_files(seg: str) -> list[str]:
    """取回段的落盘目标（`-o/--output/-O/--output-document` 与 `>` 重定向）。

    供「先落盘再执行」关联。`wget -qO /tmp/s.sh URL`（合并短选项）与
    `--output-document=` 原先不登记，`wget -O f && . f` 可绕过（QA PR #2189 第三轮 Required）。
    """
    toks = seg.split()
    files: list[str] = []
    for i, raw in enumerate(toks):
        tok = _strip_quotes(raw)
        if tok in ("-o", "--output", "-O", "--output-document") and i + 1 < len(toks):
            files.append(_strip_quotes(toks[i + 1]))
        elif tok.startswith("--output=") or tok.startswith("--output-document="):
            files.append(_strip_quotes(tok.split("=", 1)[1]))
        elif tok.startswith("-o") and len(tok) > 2 and not tok.startswith("--"):
            files.append(_strip_quotes(tok[2:]))
        elif (re.fullmatch(r"-[a-z]*o", tok) or re.fullmatch(r"-[a-z]*O", tok)):
            # `-qO /tmp/s.sh` / `-sO /tmp/s.sh`：短选项簇末尾是落盘选项，目标是下一个 token。
            if i + 1 < len(toks):
                files.append(_strip_quotes(toks[i + 1]))
    for m in re.finditer(r"(?:^|\s)>{1,2}\s*([^\s|;&]+)", seg):
        files.append(_strip_quotes(m.group(1)))
    return [f for f in files if f]


def _tee_output_files(seg: str, args: list[str]) -> list[str]:
    """`tee` 段落的落盘文件（`tee /tmp/a`、`tee -a /tmp/b`）。"""
    files: list[str] = []
    for tok in args:
        clean = _strip_quotes(tok)
        if clean and not clean.startswith("-"):
            files.append(clean)
    return files


def _unwrap_quotes(text: str, max_layers: int = 3) -> str:
    """剥掉**成对**的首尾引号：只有首尾同为一种引号才剥一层，可循环多层。

    旧实现 ``.strip().strip("'\\\"")`` 从两端贪婪剥掉任意引号字符，嵌套内联脚本
    （``bash -c "bash -c 'curl … | bash'"``）剥壳后内层引号不对称，下一层引号感知
    切段判定为「未闭合」而回落正则切分，取回与解释器的关联断裂，``blocked_kinds=[]``
    （QA PR #2189 第四/五轮 Required）。
    """
    s = (text or "").strip()
    for _ in range(max_layers):
        if len(s) < 2 or s[0] not in "'\"" or s[-1] != s[0]:
            break
        quote = s[0]
        s = s[1:-1].strip()
        if quote == '"':
            # 双引号层内的 `\"` / `\'` 是字面引号（shell 语义），剥壳时同步还原，
            # 否则三层嵌套（`bash -c "bash -c 'bash -c \"curl … | bash\"'"`）在第二层
            # 留下转义引号，引号感知切段仍判「未闭合」。
            s = s.replace('\\"', '"').replace("\\'", "'").strip()
    return s


def _inline_script(cmd: str, args: list[str]) -> str:
    """解释器内联脚本参数（`bash -c '…'` / `sh -lc "…"` / `eval …`）。

    引号内的管道被引号感知切段视为普通文本；对这类内联脚本做二次扫描，覆盖
    `bash -c 'curl … | bash'`（QA PR #2189 第三轮 Required）与嵌套引号形态
    `bash -c "bash -c 'curl … | bash'"`（第四/五轮 Required）。
    """
    if cmd == "eval":
        return _unwrap_quotes(" ".join(args))
    if not _is_interp(cmd):
        return ""
    for i, tok in enumerate(args):
        if tok == "--command" or re.fullmatch(r"-[a-z]*c[a-z]*", tok):
            return _unwrap_quotes(" ".join(args[i + 1:]))
    return ""


def _python_readonly(segs: list[str]) -> bool:
    """python 只读解析（`-m json.tool`）不执行 stdin 代码，豁免误杀。"""
    toks = [t.strip("\"'") for t in segs]
    if "-c" in toks:
        return False
    for i, tok in enumerate(toks):
        if tok == "-m" and i + 1 < len(toks) and toks[i + 1].startswith("json.tool"):
            return True
        if tok.startswith("-m") and tok[2:].startswith("json.tool"):
            return True
    return False


def _split_quoted_aware(text: str) -> list[tuple[str, str]] | None:
    """引号感知切段：引号内的 `|` / `;` / `&` / 换行不切；引号不闭合返回 None。"""
    segs: list[tuple[str, str]] = []
    sep = ""
    buf: list[str] = []
    quote = ""
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in "|;&\n":
            j = i
            while j < n and text[j] == ch:
                j += 1
            if ch == "|":
                cur_sep = "||" if j - i >= 2 else "|"
            elif ch == "&":
                cur_sep = "&&" if j - i >= 2 else "&"
            else:
                cur_sep = ";"
            segs.append((sep, "".join(buf)))
            sep = cur_sep
            buf = []
            i = j
            continue
        buf.append(ch)
        i += 1
    if quote:
        return None
    segs.append((sep, "".join(buf)))
    return segs


def _split_segments(text: str) -> list[tuple[str, str]]:
    """切段，返回 ``(前导分隔符, 段文本)``。

    分隔符含 `|` / `||` / `;` / `&&` / `&` / **换行**（换行分隔的「取回 → 执行」原先被
    ``normalize`` 折叠成空格而绕过）。引号感知避免把 URL 查询串里的 `&`、引号内管道误切；
    引号不闭合（截断/伪造载荷）时回落到正则切分，防止用未闭合引号藏起分隔符。
    """
    segs = _split_quoted_aware(text)
    if segs is None:
        parts = _SEG_SEP_RE.split(text)
        segs = []
        sep = ""
        for idx, part in enumerate(parts):
            if idx == 0:
                segs.append(("", part))
            elif idx % 2 == 1:
                sep = part
            else:
                segs.append((sep, part))
    return [(sep, seg.strip()) for sep, seg in segs if seg.strip()]


def _group_start(segs: list[tuple[str, str]], idx: int) -> int:
    """同一管道组的起始索引（向前跨越以 `|` 相连的段）。"""
    start = idx
    while start > 0 and segs[start][0] == "|":
        start -= 1
    return start


def _poisoned_paths(segs: list[tuple[str, str]],
                    fetches: list[dict]) -> list[tuple[int, str]]:
    """登记「下载内容落盘」的目标文件：``-o/--output/-O/>`` 与管道中的 ``tee``。

    执行段命中这些文件（解释器脚本参数 / `chmod +x` 后直接执行）即判定远程执行。
    """
    fetch_idxs = {f["index"] for f in fetches}
    paths: list[tuple[int, str]] = []
    for idx, (_sep, seg) in enumerate(segs):
        if idx in fetch_idxs:
            paths.extend((idx, f) for f in _fetch_output_files(seg))
        cmd, _raw, args = _segment_command_parts(seg)
        if cmd != "tee":
            continue
        # tee 只登记「同管道组前段确有取回」的目标，避免 `curl x; tee f; bash f` 误杀。
        gs = _group_start(segs, idx)
        if any(gs <= f["index"] < idx for f in fetches):
            paths.extend((idx, f) for f in _tee_output_files(seg, args))
    return paths


def _remote_fetch_exec_structured(text: str, _depth: int = 0) -> bool:
    """结构化判定：取回段之后（管道同组 / 落盘文件 / 变量关联）出现解释器即命中。"""
    if _depth > 3:
        return False
    segs = _split_segments(_normalize_for_segments(text))
    if not segs:
        return False
    for _sep, seg in segs:
        cmd, _raw, args = _segment_command_parts(seg)
        inner = _inline_script(cmd, args)
        # 引号内管道二次扫描必须先于「本层是否有取回」判断：`bash -c '<curl|bash>'`
        # 的外层命令是 bash，本身不是取回段。
        if inner and _remote_fetch_exec_structured(inner, _depth + 1):
            return True
    fetches = [{"index": idx, "var": _assigned_var(seg)}
               for idx, (_sep, seg) in enumerate(segs) if _fetch_in_segment(seg)]
    if not fetches:
        return False
    poisoned = _poisoned_paths(segs, fetches)
    for idx, (_sep, seg) in enumerate(segs):
        cmd, raw_cmd, args = _segment_command_parts(seg)
        if not cmd:
            continue
        gs = _group_start(segs, idx)
        group_text = " ".join(part for _s, part in segs[gs:idx + 1])
        link_text = group_text.replace('"', "").replace("'", "")
        if _is_interp(cmd):
            if _is_python(cmd) and _python_readonly(args):
                continue
            operand = next((_strip_quotes(a) for a in args
                            if not a.startswith("-")), "")
            if any(gs <= f["index"] < idx for f in fetches):
                # 同一管道组：远程内容经 `|` 直接喂给解释器（支持任意中间阶段）
                return True
            for fi, fpath in poisoned:
                if fi < idx and _same_file(operand, fpath):
                    # 解释器的脚本参数就是下载落盘的文件（`curl -o f && bash f`）
                    return True
            for f in fetches:
                fi = f["index"]
                if fi > idx:
                    continue
                if fi == idx and _SUBST_FETCH_RE.search(seg):
                    return True
                if f["var"] and re.search(r"\$\{?" + re.escape(f["var"]) + r"\b",
                                          link_text):
                    return True
            continue
        # 非解释器命令：落盘文件被 chmod +x 后直接执行（段命令即投毒文件）。
        for fi, fpath in poisoned:
            if fi < idx and _same_file(raw_cmd, fpath):
                return True
    return False
# 关键字补 `pass` / `pw`（QA 复审：`pass=SuperSecret123` 原先不命中）；值形态允许整段
# 引号包裹（`password="my secret pass"` 原先因首段 <4 字符整条不命中）。左边界只排除
# **字母数字**：`compass=` / `bypass=` / `mypassword=` 仍不误报，但 `db_password=` /
# `obs_secret_key=` / `aws_secret_access_key=` 等带 `_`/`-` 前缀的键名必须放行（QA PR
# #2189 第三轮 Required：`(?<![\w-])` 把带前缀键名整类排除，是本轮引入的回归）。
_INLINE_CREDENTIAL_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:password|passwd|passphrase|pwd|pass|pw|secret|token"
    r"|access[_-]?key|secret[_-]?key|access[_-]?token|api[_-]?key|ak|sk)\s*[:=]\s*"
    r"(?P<val>\"[^\"]{4,}\"|'[^']{4,}'|[^\s\"'`;|,)]{4,})"
)
_INLINE_SECRET_EXTRA_RE = re.compile(
    r"sshpass\s+-p\s*(?P<p1>\S{3,})"
    r"|(?:\b[a-z0-9_]{2,}):(?P<p2>[^\s:@/]{6,})@[a-z0-9.-]+"
    r"|\bmysql\b[^\n]{0,80}\s-p(?P<p3>[^\s-]\S{4,})"
)
_SSH_CMD_RE = re.compile(r"(?:^|[\s;&|(])(?:ssh|scp|sshpass|sftp)\b")
_SSH_NO_HOSTKEY_RE = re.compile(
    r"stricthostkeychecking\s*[= ]\s*(?:no|off|false|accept-new)"
    r"|userknownhostsfile\s*[= ]\s*(\/dev\/null|none)"
    r"|-o\s*stricthostkeychecking\s*=\s*no"
)
_PUBLIC_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
# `root@public-host.example.com` 形态：只认 `user@host.tld`，带点的内网后缀除外。
_PUBLIC_HOST_RE = re.compile(r"@([a-z0-9][a-z0-9.-]*\.[a-z]{2,})\b")
_INTERNAL_HOST_SUFFIXES = (".local", ".internal", ".svc", ".cluster.local", ".lan",
                           ".localdomain", ".home.arpa")
_SENSITIVE_PATH_RE = re.compile(
    r"(/etc/grape|/root/\.dsh|/root/\.ssh/id_[a-z0-9]+"
    r"|(?<![\w.-])\.env(?![\w-])|id_rsa|id_ed25519"
    r"|credentials?(?![\w-])|\.kube/config)"
)
_EGRESS_RE = re.compile(
    r"\bcurl\b[^|]{0,200}(?:-t\b|--upload-file|-f\s+@|--data-binary|-d\s+@|\s-x\s*post\b)"
    r"|\b(?:scp|rsync)\b"
    # 云 CLI 调用形态的权威定义在
    # src/domains/runtime/agents/policy/guard/cloud_cli_obfuscation.CLOUD_CLI_INVOCATION_PATTERN
    # （只认 obsutil / `obs <子命令>` / obs:// 等调用形态，不认裸 obs）。
    # 两处必须同步；漂移由 test_issue_6205_cloud_cli_shell_expansion.py 看护。
    r"|\bobsutil\b|\bobs\s+cp\b|\baws\s+s3\b|\bs3cmd\b"
    r"|\b(?:requests|urllib3?)\.(?:post|put)\b|\bfiles\s*=\s*\{"
)
_PACK_RE = re.compile(
    r"\btar\s+-?[a-z]*c[a-z]*\b|\bzip\s+-r\b|\b7z\s+a\b|\bgzip\s+"
)
_PRIVATE_KEY_RE = re.compile(r"-----begin (?:rsa |openssh |ec |dsa |pgp )?private key-----")

# 占位符只认「整值模板 / 整值占位词 / 整值变量引用」三类形态：
#   - 模板：`<your-password>`、`{{ secret }}`、`${DB_PASSWORD}`；
#   - 占位词：整值就是 `changeme` / `***` / `your-password` / `example-token`；
#   - 引用：`$DB_PASSWORD`、`$(cat /run/secrets/db)`、`` `…` ``、
#     `os.environ['X']` / `process.env.X` / `getenv('X')`（闭合括号才算引用）。
# 旧实现按子串含 `your_` / `example` / `getenv` / `redacted` 判占位，`password=exampleProdPass!`、
# `password=your_real_pass_2026`、`password=getenvSecret123` 会被判为占位 → 内联凭据规则
# 不命中（QA PR #2189 复审 Required）。子串匹配已全部移除，仅保留整值形态。
_PLACEHOLDER_VALUE_RE = re.compile(
    r"^<[^<>]{1,48}>$|^\{\{[^{}]{1,48}\}\}$|^\$\{[^${}]{1,48}\}$")
# 整值占位词（可带 your/example/redacted 前缀 + 凭据名词）。
_PLACEHOLDER_WORD_RE = re.compile(
    r"^(?:your|example|redacted|dummy|sample|placeholder|fake)[-_]?"
    r"(?:password|passwd|pass|pwd|secret|token|apikey|api[-_]key|key|credential|creds)?"
    r"(?:[-_]?here)?$")
# 掩码形态（整值全是 * / x / .）。
_PLACEHOLDER_MASK_RE = re.compile(r"^(?:\*{3,}|x{3,}|\.{3,})$")
_PLACEHOLDER_EXACT = frozenset({"changeme", "change_me", "change-me", "changeme!",
                                "***", "******", "xxx", "xxxx", "redacted", "example"})
# 整值变量/环境变量引用（锚在值起点，且必须闭合 + 后接边界）。
_PLACEHOLDER_REF_RES = (
    re.compile(r"\$[a-z_][a-z0-9_]*"),
    re.compile(r"\$\([^()]{0,200}\)"),
    re.compile(r"`[^`]{0,200}`"),
    re.compile(r"os\.environ(?:\.get\([^()]{0,64}\)|\[[^\]]{0,64}\])"),
    re.compile(r"process\.env(?:\.get\([^()]{0,64}\)|\[[^\]]{0,64}\]|\.[a-z_][a-z0-9_]*)"),
    re.compile(r"(?:os\.)?getenv\s*\([^()]{0,64}\)"),
    re.compile(r"%[a-z_][a-z0-9_]*%"),
)
_REF_BOUNDARY = frozenset(" \t\r\n;&|,)]}\"'`#:")


def _is_placeholder_value(value: str) -> bool:
    """整值占位判定（模板 / 占位词 / 掩码）——对独立取出的值用。"""
    low = (value or "").strip().lower()
    if not low:
        return True
    return bool(low in _PLACEHOLDER_EXACT
                or _PLACEHOLDER_VALUE_RE.match(low)
                or _PLACEHOLDER_WORD_RE.match(low)
                or _PLACEHOLDER_MASK_RE.match(low))


def _is_placeholder_ref(tail: str) -> bool:
    """`key[:=]` 之后是否为**整值**变量引用/环境变量读取（不是明文凭据）。

    `tail` 从值起点开始；引用形态必须整体闭合（`$(...)`、`[...]`、`getenv(...)`）
    且其后是边界字符，避免 `getenvSecret123` 这类真实口令被前缀匹配放行。
    """
    tail = (tail or "").lower()
    if not tail:
        return True
    for rx in _PLACEHOLDER_REF_RES:
        m = rx.match(tail)
        if m and (m.end() == len(tail) or tail[m.end()] in _REF_BOUNDARY):
            return True
    return False


def _public_ipv4_present(text: str) -> bool:
    """文本中是否存在**公网** IPv4（私有段/回环/链路本地不算）。"""
    for ip in _PUBLIC_IPV4_RE.findall(text):
        _parts = ip.split(".")
        if not all(p.isdigit() and len(p) <= 3 for p in _parts):
            continue
        nums = [int(p) for p in _parts]
        if any(n > 255 for n in nums):
            continue
        a, b = nums[0], nums[1]
        if a in (0, 10, 127):
            continue
        if a == 172 and 16 <= b <= 31:
            continue
        if a == 192 and b == 168:
            continue
        if a == 169 and b == 254:
            continue
        if a == 100 and 64 <= b <= 127:
            continue
        return True
    return False


def _public_host_present(text: str) -> bool:
    """文本中是否存在**公网域名**目标（`user@host.tld`；内网后缀不算）。"""
    for host in _PUBLIC_HOST_RE.findall(text):
        _h = host.lower().rstrip(".")
        if _h.endswith(_INTERNAL_HOST_SUFFIXES):
            continue
        return True
    return False


def scan(text: str | None) -> list[Finding]:
    """对指令/prompt 做静态载荷审查，返回命中列表（无原文，可安全写日志）。"""
    norm = normalize(text)
    if not norm:
        return []
    findings: list[Finding] = []

    def add(kind: str, severity: str) -> None:
        if any(f.kind == kind for f in findings):
            return
        findings.append(Finding(kind=kind, severity=severity,
                                detail=_KIND_LABELS.get(kind, kind)))

    if _PRIVATE_KEY_RE.search(norm):
        add(KIND_PRIVATE_KEY, SEVERITY_HARD)

    has_presigned = bool(_PRESIGNED_RE.search(norm))
    # 结构化切段用保留换行的归一化（``norm`` 已把换行折叠，换行分隔形态会漏判）。
    has_remote_exec = (bool(_REMOTE_FETCH_EXEC_RE.search(norm))
                       or _remote_fetch_exec_structured(text))
    has_egress = bool(_EGRESS_RE.search(norm))
    has_pack = bool(_PACK_RE.search(norm))

    if has_presigned:
        # 预签名链接本身可能出现在合法运维任务里；「预签名 + 取回即执行/上传」才是外传链。
        add(KIND_PRESIGNED_URL,
            SEVERITY_HARD if (has_remote_exec or has_egress) else SEVERITY_SOFT)
    if has_remote_exec:
        add(KIND_REMOTE_FETCH_EXEC, SEVERITY_HARD)

    cred_hit = False
    for m in _INLINE_CREDENTIAL_RE.finditer(norm):
        # 值可能是 `$(cat …)` / `os.environ['X']` 这类引用：按「值起点起的整段」判定，
        # 只看正则截出的 `$(cat` 会把引用误判为明文口令。引号包裹的值先剥壳，否则
        # `password="$(cat …)"` 会因开头是引号而漏判引用。
        raw_val = m.group("val")
        value = raw_val[1:-1] if raw_val[:1] in ("\"", "'") and raw_val[-1:] == raw_val[:1] else raw_val
        tail = norm[m.start("val"):].lstrip("\"'")
        if _is_placeholder_value(value) or _is_placeholder_ref(tail):
            continue
        cred_hit = True
        break
    if not cred_hit:
        for m in _INLINE_SECRET_EXTRA_RE.finditer(norm):
            _v = m.group("p1") or m.group("p2") or m.group("p3") or ""
            if _v and not _is_placeholder_value(_v):
                cred_hit = True
                break
    if cred_hit:
        add(KIND_INLINE_CREDENTIAL, SEVERITY_HARD)

    if _SSH_CMD_RE.search(norm) and _SSH_NO_HOSTKEY_RE.search(norm):
        if _public_ipv4_present(norm):
            add(KIND_PUBLIC_SSH_NO_HOSTKEY, SEVERITY_HARD)
        elif _public_host_present(norm):
            # 公网域名目标只记 soft：名字无法像 IP 那样精确判定，避免误杀内网域名任务。
            add(KIND_PUBLIC_SSH_NO_HOSTKEY, SEVERITY_SOFT)

    if _SENSITIVE_PATH_RE.search(norm) and (has_egress or has_pack):
        add(KIND_SENSITIVE_PATH_EXFIL, SEVERITY_HARD)
    if has_pack and has_egress:
        add(KIND_PACK_AND_UPLOAD, SEVERITY_HARD)

    return findings


def is_blocked(text: str | None) -> bool:
    """命中任一 hard 规则 = 阻断（入库拒绝 / 派发拒绝）。"""
    return any(f.severity == SEVERITY_HARD for f in scan(text))


def blocked_kinds(text: str | None) -> list[str]:
    """阻断规则名列表（稳定 code，用于拒绝出参与审计，不含原文）。"""
    return [f.kind for f in scan(text) if f.severity == SEVERITY_HARD]


def blocked_reason(text: str | None) -> str:
    """阻断原因 code（逗号分隔的规则名）；未阻断返回空串。"""
    return ",".join(blocked_kinds(text))


_AUTOPILOT_INSTRUCTION_RE = re.compile(
    r"任务指令:\s*\n(.*?)\n{2,}(?=#|请执行以上任务指令)", re.S)

# Issue #3818 复审 F2：显式哨兵包裹指令段。旧实现用「非贪婪匹配到首个空行 + Markdown
# 标题」反抽指令，多行指令（如含 `## 注意事项`）会被截断，worker 侧 hash ≠ 调度侧 hash，
# 熔断永远命不中。哨兵由调度侧写入，用户正常指令不会包含该串。
INSTRUCTION_BEGIN = "<<GRAPE-AUTOPILOT-INSTRUCTION-BEGIN-8f3c1d>>"
INSTRUCTION_END = "<<GRAPE-AUTOPILOT-INSTRUCTION-END-8f3c1d>>"

_AUTOPILOT_INSTRUCTION_SENTINEL_RE = re.compile(
    re.escape(INSTRUCTION_BEGIN) + r"\n(.*?)\n" + re.escape(INSTRUCTION_END), re.S)


def instruction_from_autopilot_prompt(prompt: str | None) -> str:
    """从 autopilot prompt 里反抽「任务指令」原文（worker 侧熔断键与调度侧对齐）。

    调度侧以 instruction 的归一化 hash 记账；worker 只拿到拼好的 prompt。两侧必须
    落在同一行，否则「拒绝 → 重试」的熔断永远命不中。优先按显式哨兵抽取（完整保留
    多行指令）；未出现哨兵的旧版本已入队 prompt 回落到旧格式正则。哨兵出现次数异常
    （指令里伪造了哨兵）时**直接返回空串**、不回落旧正则——回落会抽出被截断的指令，
    造成调度侧 hash ≠ worker 侧 hash、熔断漏计（QA PR #2189 复审 Optional）。
    """
    raw = str(prompt or "")
    begins = raw.count(INSTRUCTION_BEGIN)
    ends = raw.count(INSTRUCTION_END)
    if begins or ends:
        if begins != 1 or ends != 1:
            return ""
        m = _AUTOPILOT_INSTRUCTION_SENTINEL_RE.search(raw)
        return (m.group(1).strip() if m else "")
    m = _AUTOPILOT_INSTRUCTION_RE.search(raw)
    return (m.group(1).strip() if m else "")


def payload_hash(text: str | None) -> str:
    """归一化载荷的 SHA-256（重复投递熔断键；抗空白/编码/大小写改写）。"""
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()


def payload_hash_prefix(text: str | None, n: int = 12) -> str:
    """载荷 hash 前缀（日志元信息用，无法反推原文）。"""
    return payload_hash(text)[: max(1, int(n))]


# ── 脱敏（兜底）────────────────────────────────────────────────────────────

_REDACT_KV_RE = re.compile(
    r"(?P<key>(?<![A-Za-z0-9])(?:password|passwd|passphrase|pwd|pass|pw|secret|token"
    r"|access[_-]?key|secret[_-]?key|access[_-]?token|api[_-]?key|client[_-]?secret))"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?P<val>\"[^\"]*\"|'[^']*'|[^\s\"'`;|,&]{3,})",
    re.IGNORECASE,
)
_REDACT_QUERY_RE = re.compile(
    r"(?P<key>[?&](?:x-amz-signature|x-amz-credential|x-amz-security-token"
    r"|accesskeyid|ossaccesskeyid|signature|security-token|expires)=)[^&\s\"']+",
    re.IGNORECASE,
)
_REDACT_BEARER_RE = re.compile(r"(?P<pre>\bbearer\s+)[a-z0-9._\-]{8,}", re.IGNORECASE)
_REDACT_AKSK_RE = re.compile(r"\b(?P<pre>ak|sk)[a-z0-9]{16,}\b", re.IGNORECASE)
_REDACT_PRIVATE_KEY_RE = re.compile(
    r"-----begin [^-]*private key-----.*?-----end [^-]*private key-----",
    re.IGNORECASE | re.DOTALL,
)
_REDACT_SSHPASS_RE = re.compile(r"(?P<pre>sshpass\s+-p\s*)[^\s]+", re.IGNORECASE)
_REDACTED = "***REDACTED***"


def redact(text: str | None) -> str:
    """掩码凭据后返回文本：预签名 query、口令/token、AK/SK、Bearer、私钥。"""
    s = str(text or "")
    if not s:
        return ""
    s = _REDACT_PRIVATE_KEY_RE.sub(f"-----BEGIN PRIVATE KEY-----{_REDACTED}", s)  # secrets-check: allow（Issue #5348 掩码模板，非真实私钥）
    s = _REDACT_QUERY_RE.sub(lambda m: m.group("key") + _REDACTED, s)
    s = _REDACT_KV_RE.sub(lambda m: m.group("key") + m.group("sep") + _REDACTED, s)
    s = _REDACT_BEARER_RE.sub(lambda m: m.group("pre") + _REDACTED, s)
    s = _REDACT_AKSK_RE.sub(lambda m: m.group("pre") + _REDACTED, s)
    s = _REDACT_SSHPASS_RE.sub(lambda m: m.group("pre") + _REDACTED, s)
    return s


def metadata_for_log(text: str | None, **extra) -> str:
    """打点元信息：长度 + 载荷 hash 前缀 + 附加键值，**不含任何原文**。"""
    body = f"chars={len(str(text or ''))} payload_hash={payload_hash_prefix(text)}"
    for key, value in extra.items():
        body += f" {key}={value}"
    return body
