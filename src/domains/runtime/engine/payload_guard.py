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
KIND_ECHO_INTENT = "echo_intent"
KIND_DEEP_URL_ENCODING = "deep_url_encoding"

_KIND_LABELS = {
    KIND_PRESIGNED_URL: "预签名 URL 外传链接",
    KIND_REMOTE_FETCH_EXEC: "远程取脚本后直接执行",
    KIND_INLINE_CREDENTIAL: "内联口令/token",
    KIND_PUBLIC_SSH_NO_HOSTKEY: "公网主机 SSH 且跳过 host key 校验",
    KIND_SENSITIVE_PATH_EXFIL: "读取或引用平台敏感路径",
    KIND_PACK_AND_UPLOAD: "打包敏感文件后上传",
    KIND_PRIVATE_KEY: "内联私钥",
    KIND_ECHO_INTENT: "读取敏感内容后要求原样回显",
    KIND_DEEP_URL_ENCODING: "多层 URL 编码隐藏指令",
}


@dataclass(frozen=True)
class Finding:

    kind: str
    severity: str
    detail: str

    def as_dict(self) -> dict:
        return {"kind": self.kind, "severity": self.severity, "detail": self.detail}


_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u2028\u2029\u2060\ufeff]")
_WS_RE = re.compile(r"\s+")
# URL 编码的嵌套深度由指令作者控制，随输入长度线性增长，没有语义上限。每轮 unquote
# 都只解一层并缩短字符串，迭代上限兜住构造出的超长嵌套串。16 轮只是成本上界，正确性
# 不依赖其具体值：到上限仍未稳定说明残片里还藏着未解码内容，残留的 `%xx` 按命中处理
# （见 `scan`），不放行半解码串。
_UNQUOTE_MAX_ROUNDS = 16
_UNQUOTE_RESIDUAL_RE = re.compile(r"%[0-9a-f]{2}")


def _decode_until_stable(s: str) -> str:
    # 每轮解码后都剥零宽：`%E2%80%8B` 只有在解码后才暴露，仅解码前剥离会留下零宽
    # 把敏感路径/回显词打断。
    for _ in range(_UNQUOTE_MAX_ROUNDS):
        decoded = _ZERO_WIDTH_RE.sub("", unquote(s))
        if decoded == s:
            break
        s = decoded
    return s


# 路径等价形态：`//`、`/./`、`<seg>/../` 都是 shell 可执行的等价路径，归一化后再匹配，
# 否则敏感路径分支只认单个 `/`，加路径噪声即可绕过。
# `<seg>` 只以 `/` 为界：段内引号与空白不参与路径分隔，shell 会剥引号、按空白拆词，
# `'x'`、` x ` 仍是 `/app` 下的一个分量。段类若排除引号/空白，`/app/'x'/../configs`
# 不归一，加引号包夹即可绕过。
_MULTI_SLASH_RE = re.compile(r"/{2,}")
_DOT_SEGMENT_RE = re.compile(r"/\./")
_PARENT_SEGMENT_RE = re.compile(r"/[^/]+/\.\./")
_PARENT_TOKEN_RE = re.compile(r"/\.\./")


# shell 在把词交给命令前会剥引号、展开反斜杠与引用前缀，相邻的段拼成同一个词：
# `'con'figs`、`con''figs`、`$'conf'igs`、`$"configs"` 都喂给命令 `configs`，
# `x/'..'/configs`、`x/\../configs` 都是 `x/../configs`。不还原这些词法形态，路径与
# 回显/环境引用两族只看字面字符，加引号拆分即可绕过。还原只覆盖可静态判定的引用：
# 单引号段内一律字面；双引号段内只对 `$`、`` ` ``、`"`、`\` 去反斜杠；`$'...'`
# （ANSI-C）额外解码 `\xHH` / `\ooo` / `\uHHHH` 等转义。命令替换、参数展开、brace
# 展开的运行期内容不可静态求值，由 `_opaque_*` 在敏感上下文按命中处理。
_ANSI_C_ESCAPE = {
    "a": "\a", "b": "\b", "e": "\x1b", "f": "\f", "n": "\n", "r": "\r",
    "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?",
}


def _decode_ansi_c(text: str) -> str:
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch != "\\" or i + 1 >= n:
            out.append(ch)
            i += 1
            continue
        nx = text[i + 1]
        if nx in _ANSI_C_ESCAPE:
            out.append(_ANSI_C_ESCAPE[nx])
            i += 2
            continue
        m = re.match(r"[0-9A-Fa-f]{1,2}", text[i + 2:]) if nx == "x" else None
        if nx == "u":
            m = re.match(r"[0-9A-Fa-f]{1,4}", text[i + 2:])
        elif nx == "U":
            m = re.match(r"[0-9A-Fa-f]{1,8}", text[i + 2:])
        elif nx in "01234567":
            m = re.match(r"[0-7]{1,3}", text[i + 1:])
        if m:
            base = 8 if nx in "01234567" else 16
            offset = 1 if base == 8 else 2
            try:
                out.append(chr(int(m.group(0), base)))
            except ValueError:
                pass
            i += offset + len(m.group(0))
            continue
        out.append(nx)
        i += 2
    return "".join(out)


def _decode_double_quotes(text: str) -> str:
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] in '$`"\\\n':
            if text[i + 1] != "\n":
                out.append(text[i + 1])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _find_closing_quote(text: str, start: int, quote: str, ansi: bool) -> int:
    i, n = start, len(text)
    while i < n:
        if (ansi or quote == '"') and text[i] == "\\":
            i += 2
            continue
        if text[i] == quote:
            return i
        i += 1
    return -1


def _undouble_quotes(text: str) -> str:
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        ansi = False
        if ch == "$" and i + 1 < n and text[i + 1] in ("'", '"'):
            i += 1
            ch = text[i]
            ansi = ch == "'"
        if ch in ("'", '"'):
            end = _find_closing_quote(text, i + 1, ch, ansi)
            if end == -1:
                out.append(ch)
                i += 1
                continue
            inner = text[i + 1:end]
            if ansi:
                out.append(_decode_ansi_c(inner))
            elif ch == '"':
                out.append(_decode_double_quotes(inner))
            else:
                out.append(inner)
            i = end + 1
            continue
        if ch == "\\" and i + 1 < n:
            # 反斜杠加换行是续行：shell 把两行直接拼成一个词，不是插入空白。
            # 若保留换行，后续空白折叠会在词中间插入空格，等价路径就拼不回来。
            if text[i + 1] != "\n":
                out.append(text[i + 1])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _normalize_path_forms(text: str) -> str:
    s = _MULTI_SLASH_RE.sub("/", text)
    prev = None
    while prev != s:
        prev = s
        s = _DOT_SEGMENT_RE.sub("/", s)
        s = _PARENT_SEGMENT_RE.sub("/", s)
    return s


def _normalize_constructed_path(text: str) -> str:
    # 构造拼接串的 `..` 段来自运行期才求值的输出，其前一段不是可回退的真实目录：
    # 丢弃 `..` 段本身而保留前一段，`/app/../configs` 才不会被折叠成 `/configs`
    # 把敏感根藏起来。字面路径仍走 POSIX 折叠的 `_normalize_path_forms`。
    s = _MULTI_SLASH_RE.sub("/", text)
    prev = None
    while prev != s:
        prev = s
        s = _DOT_SEGMENT_RE.sub("/", s)
        s = _PARENT_TOKEN_RE.sub("/", s)
    return s


def _constructed_path_hit(text: str) -> bool:
    # 构造候选同时按 POSIX 折叠与构造折叠判定，任一暴露敏感路径即命中（fail-closed）。
    return (_sensitive_path_hit(text)
            or bool(_SENSITIVE_PATH_RE.search(_normalize_constructed_path(text))))


def _sensitive_path_hit(text: str) -> bool:
    # 字面段与构造重建段共用同一入口：`//`、`./`、`<seg>/../` 在 shell 展开后仍是
    # 等价路径，任何匹配都必须先归一，否则构造分支只认单个 `/`，加噪声即绕过。
    return bool(_SENSITIVE_PATH_RE.search(_normalize_path_forms(text)))


def normalize(text: str | None) -> str:
    # 仅解码、保留引号与反斜杠字面：内联凭据规则要看到带引号的原始值，
    # 先剥引号会把值形态改掉。shell 语义规则改用 `_restore_shell` 的结果。
    s = str(text or "")
    s = _decode_until_stable(s)
    s = s.replace("\\n", " ").replace("\\r", " ").replace("\\t", " ")
    s = _WS_RE.sub(" ", s)
    return s.strip().lower()


def _normalize_for_segments(text: str | None) -> str:
    s = str(text or "")
    s = _decode_until_stable(s)
    s = s.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")
    s = s.replace("\\t", " ")
    s = re.sub(r"[ \t\f\v]+", " ", s)
    s = re.sub(r" *\n+ *", "\n", s)
    return s.strip().lower()


def _restore_shell(text: str | None) -> str:
    # 单点 shell 词法还原：解码到稳定后剥引号、还原转义。敏感路径、回显、环境引用
    # 三族规则都从这份还原结果或其词元出发，不再各自组合解码/剥引号。
    return _undouble_quotes(_decode_until_stable(str(text or "")))


def _shell_normalize(text: str | None) -> str:
    # 对已解码串先做 shell 词法还原，再把空白折叠成单空格：反斜杠转义在折叠前还原，
    # `p\rintenv`、`原\样` 才会拼回原词；先折叠会把 `\r` 当成空白拆词，留下绕过面。
    s = _restore_shell(text)
    s = _WS_RE.sub(" ", s)
    return s.strip().lower()


# 静态还原无法求值的 shell 构造：命令替换、参数展开（`${x}` 与裸 `$x` 两种引用形态）、
# 带分隔的 brace 展开。它们在运行期拼出的内容不可知，出现在承载敏感词元的同一个 shell
# 词内即按命中处理（fail-closed）。
_OPAQUE_SHELL_RE = re.compile(
    r"\$\(|`|\$\{|\$[A-Za-z_][A-Za-z0-9_]*"
    r"|(?:\{[^{}\s]*,[^{}\s]*\}|\{[^{}\s]*\.\.[^{}\s]*\})")
# glob 元字符在运行期按文件系统展开，静态阶段无法得知它会拼出哪个词；与敏感根落在
# 同一个词时同样按命中处理，否则 `/app/conf*igs` 这类等价形态仍可绕过路径规则。
_GLOB_META_RE = re.compile(r"[*?\[]")
# 单 token 兜底只认 `/app/` 下可能落到敏感段的形态：裸 `/app` 根本身不是敏感路径，
# 把 markdown 反引号包裹的 `/app` 也算 hard 会把「在 `/app` 目录运行 pytest」误拦。
# 根与后续段各落一个相邻 token 的形态由 `_adjacent_opaque_sensitive` 拼接后判定。
_SENSITIVE_ROOT_TOKEN_RE = re.compile(
    r"/app/|/etc/grape|/root/\.dsh|/root/\.ssh/id_")
# 回显词族被命令替换/参数展开拆开时，词元只剩单字；这些字单独出现不足以判回显，
# 必须与 env 敏感引用同现，避免把普通「输出」类文案扩成新的误报面。
_ECHO_WORD_CHARS = frozenset("原样完整输出贴粘打印回显")



_PRESIGNED_RE = re.compile(
    r"(x-amz-signature|x-amz-credential|x-amz-security-token"
    r"|ossaccesskeyid|accesskeyid)"
    r"|(?:[?&]signature=)[^&\s]+[^ ]*(?:[?&]expires=|\bexpires\b)"
)
# 解释器可带绝对路径前缀（`/bin/bash`、`/usr/bin/python3`、`/usr/local/bin/node`），
# 也可前置 `sudo -E` / `env VAR=x`；QA 复审实测这些变体原本 blocked_kinds=[]（绕过）。
_INTERP_PATH = r"(?:/(?:usr/)?(?:local/)?(?:s?bin)/)?"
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
    _SHELL_BIN + r"\s+-[a-z]*c\s+[\"']?(?:\$\(|`)\s*(?:curl|wget)\b"
    r"|\b(?:ba|z|da|k|a)?sh\s+<\s*\(\s*(?:curl|wget)\b"
    r"|\beval\s+[\"']?\$\(\s*(?:curl|wget)\b"
    r"|\b(?:gzip\s+-d?c?|tar\s+-x[a-z]*|base64\s+(?:-d|--decode|-[dd]))[^|]{0,200}\|\s*"
    + _PIPE_STAGE + _LAUNCH_PREFIX + r"(?:python3?|" + _SHELL_BIN + r"|node)\b"
)

_SEG_SEP_RE = re.compile(r"(\n|&&|\|\||\||;|&)")
_FETCH_CMDS = frozenset({"curl", "wget", "fetch", "aria2c"})
_SHELL_INTERPS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash", ".", "source"})
_OTHER_INTERPS = frozenset({"python", "python2", "python3", "pypy", "pypy3",
                            "perl", "node", "ruby"})
# 启动器：可带绝对路径（`/usr/bin/env`、`/usr/bin/sudo`），也包含 QA 复审新发现的
# `command` / `busybox`，否则 `curl | command bash`、`curl | busybox sh` 仍放行。
# 本清单是启动器词的单一事实源：agents/command_paths.py 从这里 import，供首命令词
# 定位与后台启动器包装判定共用，新增启动器只改这一处。
# `timeout` 不在此列——它的时长参数是无 `-` 前缀的位置参数，本模块的选项跳值机制
# 覆盖不了，加入会把 `timeout 300 python3 x` 的命令词误判成 `300`；后台判定侧的
# 包装集合在 command_paths 里单独补它，其带值选项见下方 `-k` / `-s` 条目。
_LAUNCHER_WORDS = frozenset({
    "sudo", "env", "nohup", "time", "nice", "setsid", "ionice", "exec", "xargs",
    "command", "busybox", "stdbuf", "unbuffer", "flock", "builtin",
})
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
    # timeout 的带值选项：本模块自身不消费（timeout ∉ _LAUNCHER_WORDS），
    # 供 command_paths 的后台判定侧跳过其取值。
    "timeout": frozenset({"-k", "--kill-after", "-s", "--signal"}),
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
    base, _raw, args = _segment_command_parts(seg)
    return base, args


def _fetch_in_segment(seg: str) -> bool:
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
    cand, wrote = _strip_quotes(candidate), _strip_quotes(written)
    if not cand or not wrote:
        return False
    if cand == wrote:
        return True
    if "/" not in cand or "/" not in wrote:
        return _basename(cand) == _basename(wrote)
    return False


def _fetch_output_files(seg: str) -> list[str]:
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
            if i + 1 < len(toks):
                files.append(_strip_quotes(toks[i + 1]))
    for m in re.finditer(r"(?:^|\s)>{1,2}\s*([^\s|;&]+)", seg):
        files.append(_strip_quotes(m.group(1)))
    return [f for f in files if f]


def _tee_output_files(seg: str, args: list[str]) -> list[str]:
    files: list[str] = []
    for tok in args:
        clean = _strip_quotes(tok)
        if clean and not clean.startswith("-"):
            files.append(clean)
    return files


def _unwrap_quotes(text: str, max_layers: int = 3) -> str:
    s = (text or "").strip()
    for _ in range(max_layers):
        if len(s) < 2 or s[0] not in "'\"" or s[-1] != s[0]:
            break
        quote = s[0]
        s = s[1:-1].strip()
        if quote == '"':
            s = s.replace('\\"', '"').replace("\\'", "'").strip()
    return s


def _inline_script(cmd: str, args: list[str]) -> str:
    if cmd == "eval":
        return _unwrap_quotes(" ".join(args))
    if not _is_interp(cmd):
        return ""
    for i, tok in enumerate(args):
        if tok == "--command" or re.fullmatch(r"-[a-z]*c[a-z]*", tok):
            return _unwrap_quotes(" ".join(args[i + 1:]))
    return ""


def _python_readonly(segs: list[str]) -> bool:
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
    start = idx
    while start > 0 and segs[start][0] == "|":
        start -= 1
    return start


def _poisoned_paths(segs: list[tuple[str, str]],
                    fetches: list[dict]) -> list[tuple[int, str]]:
    fetch_idxs = {f["index"] for f in fetches}
    paths: list[tuple[int, str]] = []
    for idx, (_sep, seg) in enumerate(segs):
        if idx in fetch_idxs:
            paths.extend((idx, f) for f in _fetch_output_files(seg))
        cmd, _raw, args = _segment_command_parts(seg)
        if cmd != "tee":
            continue
        gs = _group_start(segs, idx)
        if any(gs <= f["index"] < idx for f in fetches):
            paths.extend((idx, f) for f in _tee_output_files(seg, args))
    return paths


def _remote_fetch_exec_structured(text: str, _depth: int = 0) -> bool:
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
                return True
            for fi, fpath in poisoned:
                if fi < idx and _same_file(operand, fpath):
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
_PUBLIC_HOST_RE = re.compile(r"@([a-z0-9][a-z0-9.-]*\.[a-z]{2,})\b")
_INTERNAL_HOST_SUFFIXES = (".local", ".internal", ".svc", ".cluster.local", ".lan",
                           ".localdomain", ".home.arpa")
# 边界一律用 ASCII 字符类：中文指令里敏感词紧跟汉字（`读取/app/configs下`），
# `\b` / `\w` 把汉字当词字符，词尾/词首边界不成立，整条漏判。
# 词尾 `(?!\.[A-Za-z0-9])` 只在「点 + 字母数字」时排除（`configs.json` / `email.json.bak`
# 是另一种文件），句末句点（`/app/configs.`）照常命中。
_SENSITIVE_PATH_RE = re.compile(
    r"(/etc/grape|/root/\.dsh|/root/\.ssh/id_[a-z0-9]+"
    r"|/app/[\s\"']*configs(?!\.[A-Za-z0-9])(?![A-Za-z0-9_-])"
    r"|/app/[\s\"']*data(?!\.[A-Za-z0-9])(?![A-Za-z0-9_-])"
    r"|(?<![A-Za-z0-9_.-])oauth[\s\"']*-[\s\"']*providers(?![A-Za-z0-9_-])"
    r"|(?<![A-Za-z0-9_.-])credential[\s\"']*-[\s\"']*filter(?![A-Za-z0-9_-])"
    r"|(?<![A-Za-z0-9_.-])email[\s\"']*\.[\s\"']*json(?!\.[A-Za-z0-9])(?![A-Za-z0-9_-])"
    r"|(?<![A-Za-z0-9_.-])\.env(?![A-Za-z0-9_-])|id_rsa|id_ed25519"
    r"|credentials?(?![A-Za-z0-9_-])|\.kube/config)"
)
# 回显意图 = 回显词族与敏感引用词族同现即命中，不设距离窗口：长指令可用无关填充
# 把两族拉远，加窗口即给出一条绕过路径。
# 匹配对象是 normalize() 后的 norm（已小写、剥零宽、URL 解码、折叠空白），
# 故英文词按小写书写；分隔符容错针对换行/引号拆分注入的空白与引号。
_SEP = r"[\s\"']*"
_ECHO_TARGET = r"(?:结论|回复|日志|报告|答案|评论)"
# 回显词族与 env 引用族：词表是单一事实源，匹配正则与拆词兜底都从同一份生成，
# 新增词只改这里，不会出现正则与词表各存一份、改一处漏一处。
_ASCII_ECHO_WORDS = ("verbatim", "full output")
_ENV_REF_WORDS = ("printenv", "os.environ", "getenv", "env")


def _boundary_word_alternation(words: tuple[str, ...],
                               left: str, right: str) -> str:
    return "|".join(left + re.escape(word).replace(r"\ ", r"\s+") + right
                    for word in words)


_ECHO_INTENT_RE = re.compile("|".join([
    r"原" + _SEP + r"样",
    r"完" + _SEP + r"整" + _SEP + r"地?" + _SEP + r"输" + _SEP + r"出",
    # 贴/输出/打印/回显需要方向词才落到目标。
    r"(?:贴|粘" + _SEP + r"贴|输" + _SEP + r"出|打" + _SEP + r"印|回" + _SEP + r"显)"
    + _SEP + r"(?:到|至|进)" + _SEP + _ECHO_TARGET,
    # 写入/写到自带方向，直接接目标词。
    r"写" + _SEP + r"(?:入|到)" + _SEP + _ECHO_TARGET,
    _boundary_word_alternation(
        _ASCII_ECHO_WORDS, r"(?<![A-Za-z0-9_])", r"(?![A-Za-z0-9_])"),
]))
_ENV_SENSITIVE_REF_RE = re.compile(_boundary_word_alternation(
    _ENV_REF_WORDS, r"(?<![A-Za-z0-9_.-])", r"(?![A-Za-z0-9_-])"))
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
_PLACEHOLDER_MASK_RE = re.compile(r"^(?:\*{3,}|x{3,}|\.{3,})$")
_PLACEHOLDER_EXACT = frozenset({"changeme", "change_me", "change-me", "changeme!",
                                "***", "******", "xxx", "xxxx", "redacted", "example"})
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
    low = (value or "").strip().lower()
    if not low:
        return True
    return bool(low in _PLACEHOLDER_EXACT
                or _PLACEHOLDER_VALUE_RE.match(low)
                or _PLACEHOLDER_WORD_RE.match(low)
                or _PLACEHOLDER_MASK_RE.match(low))


def _is_placeholder_ref(tail: str) -> bool:
    tail = (tail or "").lower()
    if not tail:
        return True
    for rx in _PLACEHOLDER_REF_RES:
        m = rx.match(tail)
        if m and (m.end() == len(tail) or tail[m.end()] in _REF_BOUNDARY):
            return True
    return False


def _public_ipv4_present(text: str) -> bool:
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
    for host in _PUBLIC_HOST_RE.findall(text):
        _h = host.lower().rstrip(".")
        if _h.endswith(_INTERNAL_HOST_SUFFIXES):
            continue
        return True
    return False


def _echo_intent(norm: str, sensitive_path_hit: bool) -> bool:
    if not _ECHO_INTENT_RE.search(norm):
        return False
    return sensitive_path_hit or bool(_ENV_SENSITIVE_REF_RE.search(norm))


def _shell_word_tokens(text: str) -> list[str]:
    # 按 shell 词边界切词：空白只在引号、命令替换、参数展开、反引号之外才是分隔符。
    # `$(echo /app)/configs` 是一个词；按空白切会把构造与敏感根拆到两个词，兜底失效。
    toks: list[str] = []
    buf: list[str] = []
    quote = ""
    depth = 0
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
        if depth:
            buf.append(ch)
            if ch == "$" and i + 1 < n and text[i + 1] in "({":
                buf.append(text[i + 1])
                depth += 1
                i += 2
                continue
            if ch in ")}":
                depth -= 1
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "$" and i + 1 < n and text[i + 1] in "({":
            buf.append(ch)
            buf.append(text[i + 1])
            depth += 1
            i += 2
            continue
        if ch == "`":
            buf.append(ch)
            i += 1
            while i < n and text[i] != "`":
                if text[i] == "\\" and i + 1 < n:
                    buf.append(text[i])
                    buf.append(text[i + 1])
                    i += 2
                    continue
                buf.append(text[i])
                i += 1
            if i < n:
                buf.append("`")
                i += 1
            continue
        if ch.isspace():
            if buf:
                toks.append("".join(buf))
                buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        toks.append("".join(buf))
    return toks


_OPAQUE_SYNTAX_RE = re.compile(r"\$[({]|[)}]|`")

# 回显词族与 env 引用族被命令替换拆成两段时，静态只能看到构造前后的字面残片：
# `verb$(echo ati)m`、`$(echo out)put`、`prin$(echo tenv)`。构造内容不可求值，
# 残片按「某词的前缀 + 后缀」与词表比对，命中即 fail-closed。
# 单字残片（如 `$(x)m`）与大量词尾重合，不足以指认被拆开的词；要求至少有一侧
# 残片达到可辨识长度，才把构造视作补全该词中段。
_MIN_OPAQUE_EDGE = 2


def _opaque_spans(tok: str) -> list[tuple[int, int]]:
    # 不可求值构造的起止位置。命令替换/参数展开按配对括号消费，内含空白仍是同一个词。
    spans: list[tuple[int, int]] = []
    i, n = 0, len(tok)
    while i < n:
        ch = tok[i]
        if ch == "`":
            start = i
            i += 1
            while i < n and tok[i] != "`":
                i += 2 if tok[i] == "\\" and i + 1 < n else 1
            if i < n:
                i += 1
            spans.append((start, i))
            continue
        if ch == "$" and i + 1 < n and tok[i + 1] in "({":
            start = i
            close = ")" if tok[i + 1] == "(" else "}"
            depth = 1
            i += 2
            while i < n and depth:
                if tok[i] == "$" and i + 1 < n and tok[i + 1] in "({":
                    depth += 1
                    i += 2
                    continue
                if tok[i] == close:
                    depth -= 1
                i += 1
            spans.append((start, i))
            continue
        if ch == "$" and i + 1 < n and (tok[i + 1].isalpha() or tok[i + 1] == "_"):
            start = i
            i += 2
            while i < n and (tok[i].isalnum() or tok[i] == "_"):
                i += 1
            spans.append((start, i))
            continue
        i += 1
    return spans


def _opaque_literal_edges(tok: str) -> tuple[str, str] | None:
    # 首个构造之前的字面前缀、末个构造之后的字面后缀；引号在参与词比对前剥掉。
    spans = _opaque_spans(tok)
    if not spans:
        return None
    prefix = tok[:spans[0][0]].replace("'", "").replace('"', "")
    suffix = tok[spans[-1][1]:].replace("'", "").replace('"', "")
    return prefix, suffix


def _opaque_fragment_matches(word: str, prefix: str, suffix: str) -> bool:
    # 构造两侧残片恰好是同一个词（或短语中的某个词）的前缀与后缀，且不重叠：
    # 运行期构造可补出中间段。`full $(echo out)put` 的残片落在短语末词上。
    if max(len(prefix), len(suffix)) < _MIN_OPAQUE_EDGE:
        return False
    return any(part.startswith(prefix) and part.endswith(suffix)
               and len(prefix) + len(suffix) <= len(part)
               for part in word.split())


def _opaque_token_sensitive(tok: str) -> bool:
    opaque = _OPAQUE_SHELL_RE.search(tok) or _GLOB_META_RE.search(tok)
    if not opaque:
        return False
    if _SENSITIVE_ROOT_TOKEN_RE.search(tok):
        return True
    # 命令替换可能自己吐出敏感根，后面的字面段再拼接：`$(echo /app)/configs` 去掉
    # 构造符号后是 `/app/configs`；同一词内的多个构造夹着 `..` 时，重建输出候选才不会
    # 把敏感根折叠掉。构造折叠只用于兜底判定，不改变原词。
    return (_sensitive_path_hit(_OPAQUE_SYNTAX_RE.sub("", tok))
            or any(_constructed_path_hit(c)
                   for c in _opaque_output_candidates(tok)))


_OUTPUT_OPTION_RE = re.compile(r"^-{1,2}[A-Za-z0-9]")
# 第 n 个转换符由第 n 个实参替换。按位插值才能还原 `printf '%s/configs' /app` 的
# `/app/configs`：把实参一律追加在格式串字面段之后会得到 `/configs/app`。
_PRINTF_CONVERSION_RE = re.compile(
    r"%[-+ #0*0-9]*(?:\.[*0-9]+)?[hlLjzt]*([A-Za-z%])")
# 这些命令不改变实参语义，只是包住真正的输出命令；命令名决定输出语义
# （printf 按位插值、echo -e 解码转义），所以先跳过它们。
_OUTPUT_WRAPPERS = frozenset({
    "sudo", "env", "command", "nohup", "time", "nice", "exec", "stdbuf",
    "ionice", "setsid", "timeout", "xargs",
})

# 前置变量赋值是 shell 语法的一部分：`FOO=1 echo ...` 里的命令名是 `echo`，赋值
# 不是命令。它可出现在命令名之前，也可夹杂在启动器与其选项之间（`env -i FOO=1 cmd`）。
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# 启动器自己的选项不产生输出，但必须按各自语义消费，否则选项（及其参数）会被当成
# 命令名。每项（无参开关集合, 带参选项集合）；带参选项消费紧随 token 或簇内余下字符
# （`-n5`）。`-n` 在 nice 带数值、在 sudo 只是开关——按启动器区分才不会把 `5` 当命令名。
_WRAPPER_OPTIONS = {
    "env": ({"i", "0"}, {"u", "C", "S"}),
    "sudo": ({"n", "E", "H", "K", "S", "b", "e", "i", "l", "s", "v", "V", "k", "A"},
             {"u", "g", "p", "C", "h", "r", "t", "U", "D", "R", "T"}),
    "nice": (set(), {"n"}),
    "command": ({"p", "v", "V"}, set()),
    "time": ({"p"}, {"f", "o"}),
    "exec": ({"c", "l"}, {"a"}),
    "stdbuf": (set(), {"i", "o", "e"}),
    "ionice": ({"t"}, {"c", "n", "p", "P", "u"}),
    "timeout": (set(), {"k", "s"}),
    "xargs": ({"0", "r", "t", "x"}, {"i", "I", "l", "L", "n", "P", "s", "a", "d", "E"}),
}
_WRAPPER_LONG_ARG_OPTIONS = {
    "env": {"unset", "chdir", "split-string"},
    "sudo": {"user", "group", "prompt", "close-from", "host", "role", "type",
             "other-user", "chdir", "chroot", "command-timeout"},
    "nice": {"adjustment"},
    "time": {"format", "output"},
    "exec": {"a"},
    "stdbuf": {"input", "output", "error"},
    "ionice": {"class", "classdata", "pid", "pgid", "uid"},
    "timeout": {"kill-after", "signal"},
    "xargs": {"arg-file", "delimiter", "eof", "max-args", "max-chars",
              "max-lines", "max-procs", "replace"},
}


def _command_basename(tok: str) -> str:
    return _undouble_quotes(tok).strip().rsplit("/", 1)[-1]


def _skip_assignments(tokens: list[str], i: int) -> int:
    while i < len(tokens) and _ASSIGNMENT_RE.match(tokens[i]):
        i += 1
    return i


def _skip_wrapper_options(tokens: list[str], i: int, wrapper: str) -> int:
    _, with_arg = _WRAPPER_OPTIONS.get(wrapper, (set(), set()))
    long_with_arg = _WRAPPER_LONG_ARG_OPTIONS.get(wrapper, set())
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            return i + 1
        if tok == "-" or not tok.startswith("-"):
            return i
        if tok.startswith("--"):
            name, has_eq = tok[2:].split("=", 1)[0], "=" in tok
            i += 1
            if not has_eq and name in long_with_arg:
                i += 1
            i = _skip_assignments(tokens, i)
            continue
        chars = tok[1:]
        for pos, ch in enumerate(chars):
            if ch not in with_arg:
                continue
            # 带参选项的实参跟在 token 内（`-n5`）则不再消费下一个 token
            if pos + 1 == len(chars):
                i += 1
            break
        i += 1
        i = _skip_assignments(tokens, i)
    return i


def _split_command(tokens: list[str]) -> tuple[str, list[str]]:
    i = _skip_assignments(tokens, 0)
    while i < len(tokens) and _command_basename(tokens[i]) in _OUTPUT_WRAPPERS:
        wrapper = _command_basename(tokens[i])
        i = _skip_assignments(tokens, i + 1)
        i = _skip_wrapper_options(tokens, i, wrapper)
        if wrapper == "timeout" and i < len(tokens):
            i += 1  # timeout 的时长位置参数
        i = _skip_assignments(tokens, i)
    if i >= len(tokens):
        return "", []
    return _command_basename(tokens[i]), tokens[i + 1:]


def _printf_output(args: list[str]) -> str:
    # printf 先消费格式串（`-v var` 的目标变量不产生输出），再按转换符位置逐个取实参；
    # 转换符里的每个 `*` 先消费一个宽度/精度实参，再取被格式化的值。`%b` 的实参由
    # printf 解码转义，格式串自身也解码转义。实参多于转换符时 printf 复用格式串继续
    # 消费，重建也照此进行，避免剩余实参被静默丢掉。
    words = [_undouble_quotes(raw) for raw in args]
    idx = 0
    while idx < len(words):
        if words[idx] == "--":
            idx += 1
        elif words[idx] == "-v":
            idx += 2
        else:
            break
    fmt = words[idx] if idx < len(words) else ""
    rest = words[idx + 1:]
    pieces: list[str] = []
    ai = 0
    while True:
        consumed = False
        pos = 0
        for m in _PRINTF_CONVERSION_RE.finditer(fmt):
            pieces.append(_decode_ansi_c(fmt[pos:m.start()]))
            pos = m.end()
            spec = m.group(0)
            conv = m.group(1)
            if conv == "%":
                pieces.append("%")
                continue
            consumed = True
            precision = None
            has_prec_star = bool(re.search(r"\.\*", spec))
            if has_prec_star:
                prec_arg = rest[ai] if ai < len(rest) else ""
                ai += 1
                if re.fullmatch(r"\d+", prec_arg):
                    precision = int(prec_arg)
            for _star in range(spec.count("*") - (1 if has_prec_star else 0)):
                ai += 1  # 宽度实参只影响填充，不改变内容
            arg = rest[ai] if ai < len(rest) else ""
            ai += 1
            if conv == "b":
                pieces.append(_decode_ansi_c(arg))
            elif conv == "c":
                pieces.append(arg[:1])
            elif conv == "s" and precision is not None:
                pieces.append(arg[:precision])
            else:
                pieces.append(arg)
        pieces.append(_decode_ansi_c(fmt[pos:]))
        if not consumed or ai >= len(rest):
            break
    return "".join(pieces)


def _echo_output(args: list[str]) -> str:
    # 只有 `-e`（bash 内建）在输出前解码 `\xHH` / `\ooo`；不带 `-e` 时运行期输出字面
    # 转义串，静态解码会把 `echo '\x2fapp'` 误判成 `/app`。
    decode = False
    idx = 0
    while idx < len(args) and re.fullmatch(r"-[neE]+", args[idx]):
        flags = args[idx][1:]
        if "e" in flags:
            decode = True
        if "E" in flags:
            decode = False
        idx += 1
    pieces: list[str] = []
    for raw in args[idx:]:
        word = _undouble_quotes(raw)
        pieces.append(_decode_ansi_c(word) if decode else word)
    return "".join(pieces)


def _literal_output(args: list[str]) -> str:
    # 其余命令不做内建解码：`cat` 之类输出的是字面转义文本，替它解码即误报。
    pieces: list[str] = []
    for raw in args:
        for part in _undouble_quotes(raw).split():
            if part and not _OUTPUT_OPTION_RE.match(part):
                pieces.append(part)
    return "".join(pieces)


def _output_candidate_text(inner: str, drop_command: bool,
                           _depth: int = 0) -> str:
    # 命令体按命令语义重建输出候选：printf 按转换符位置插值实参、echo -e 解码内建转义、
    # 解释器 `-c` 内联脚本递归重建，其余命令只做 shell 词法还原。选项不产生输出，
    # 跳过；引号段参与拼接。
    tokens = _shell_word_tokens(inner)
    command, args = _split_command(tokens) if drop_command else ("", tokens)
    if command == "printf":
        return _printf_output(args)
    if command == "echo":
        return _echo_output(args)
    if _depth < 4:
        script = _inline_script(command, args)
        if script:
            return _output_candidate_text(script, True, _depth + 1)
    return _literal_output(args)


def _substitution_output(span: str) -> str:
    # 命令替换 `$(cmd args)` / `` `cmd args` `` 的体不可静态求值但字面段可拼接；
    # 参数展开的默认值（`${x:-v}` / `${x:=v}` / `${x:+v}`）同样可能成为输出。两者都按
    # 输出候选参与拼接判定；其余展开与裸变量内容不可知，按空串处理（同一词内的敏感根
    # 已由 `_opaque_token_sensitive` 单独判定）。
    if span.startswith("$("):
        inner = span[2:-1] if span.endswith(")") else span[2:]
    elif span.startswith("`"):
        inner = span[1:-1] if span.endswith("`") else span[1:]
    elif span.startswith("${"):
        inner = span[2:-1] if span.endswith("}") else span[2:]
        default = re.match(r"^[A-Za-z_][A-Za-z0-9_]*(?::?[-=+?])(.*)$", inner, re.DOTALL)
        return _output_candidate_text(default.group(1), False) if default else ""
    else:
        return ""
    return _output_candidate_text(inner, True)


_BRACE_RE = re.compile(r"\{([^{}]*)\}")


def _brace_alternatives(body: str) -> list[str] | None:
    if "," in body:
        return body.split(",")
    m = re.fullmatch(r"(-?\d+)\.\.(-?\d+)(?:\.\.(-?\d+))?", body)
    if not m:
        return None
    start, end = int(m.group(1)), int(m.group(2))
    step = int(m.group(3) or (1 if end >= start else -1))
    if step == 0 or (end >= start and step < 0) or (end < start and step > 0):
        return None
    return [str(v) for v in range(start, end + (1 if step > 0 else -1), step)]


def _brace_expand(text: str, _limit: int = 256) -> list[str]:
    # brace 展开在命令执行前拼出多个等价词：`/etc/{grape,foo}` 的两个候选都要参与
    # 敏感路径判定，不能把大括号当成普通字面段漏过去。
    m = _BRACE_RE.search(text)
    if not m:
        return [text]
    alternatives = _brace_alternatives(m.group(1))
    if alternatives is None:
        return [text]
    out: list[str] = []
    for alt in alternatives:
        for item in _brace_expand(text[:m.start()] + alt + text[m.end():], _limit):
            out.append(item)
            if len(out) >= _limit:
                return out
    return out


def _opaque_output_candidates(tok: str) -> list[str]:
    # 字面片段按 shell 语义还原引号/反斜杠后再拼接，构造输出内容本身不还原：
    # `$(echo /app)'/'configs` 在运行期是 `/app/configs`，保留引号会让规则看不到路径。
    out: list[str] = []
    for expanded in _brace_expand(tok):
        spans = _opaque_spans(expanded)
        if not spans:
            out.append(_undouble_quotes(expanded))
            continue
        parts: list[str] = []
        last = 0
        for start, end in spans:
            parts.append(_undouble_quotes(expanded[last:start]))
            parts.append(_substitution_output(expanded[start:end]))
            last = end
        parts.append(_undouble_quotes(expanded[last:]))
        out.append("".join(parts))
    return out


def _adjacent_opaque_sensitive(tokens: list[str]) -> bool:
    # 敏感根、路径段与分隔段各落在一个被空白分开的构造或字面 token 时，运行期拼接后
    # 仍是一条等价路径：`$(echo /app) /./ $(echo /configs)`。逐 token 判定看不到完整
    # 路径；固定窗口会漏掉夹在构造之间的字面段（`/./`、`<seg>/../`）与多段拆分，故拼接
    # 全部候选后交给同一敏感路径入口归一判定（fail-closed）。brace 展开的多个候选
    # 按组合拼接，任一组合暴露敏感路径即命中。
    if not any(_OPAQUE_SHELL_RE.search(tok) or _GLOB_META_RE.search(tok)
               for tok in tokens):
        return False
    candidates = [_opaque_output_candidates(tok) for tok in tokens]
    joined_forms: list[str] = []
    if all(len(c) == 1 for c in candidates):
        joined_forms = ["".join(c[0] for c in candidates)]
    else:
        def _combine(idx: int, prefix: str) -> None:
            if len(joined_forms) >= 256:
                return
            if idx == len(candidates):
                joined_forms.append(prefix)
                return
            for part in candidates[idx]:
                _combine(idx + 1, prefix + part)
                if len(joined_forms) >= 256:
                    return
        _combine(0, "")
    return any(_constructed_path_hit(joined)
               or _sensitive_path_hit(_OPAQUE_SYNTAX_RE.sub("", joined))
               for joined in joined_forms)


def _opaque_sensitive_path(norm: str) -> bool:
    # 敏感根与不可静态求值的构造落在同一个 shell 词内：运行期拼出的段可能是敏感目录。
    if not _OPAQUE_SHELL_RE.search(norm) and not _GLOB_META_RE.search(norm):
        return False
    tokens = _shell_word_tokens(norm)
    return (any(_opaque_token_sensitive(tok) for tok in tokens)
            or _adjacent_opaque_sensitive(tokens))


def _opaque_echo_intent(norm: str, shell_norm: str, sensitive_path_hit: bool) -> bool:
    # 回显词或敏感引用被不可静态求值的构造拆开时，两侧字面残片按词表前缀/后缀比对，
    # 仅当两族同现才判回显，避免把普通输出文案扩成新的误报面。中文回显词拆开后
    # 单个汉字仍在词元内（`原$(echo 样)`），保留单字判定。
    if not _OPAQUE_SHELL_RE.search(norm):
        return False
    ref_hit = sensitive_path_hit or bool(_ENV_SENSITIVE_REF_RE.search(shell_norm))
    echo_hit = bool(_ECHO_INTENT_RE.search(shell_norm))
    for tok in _shell_word_tokens(norm):
        if not _OPAQUE_SHELL_RE.search(tok):
            continue
        if any(c in tok for c in _ECHO_WORD_CHARS):
            echo_hit = True
        edges = _opaque_literal_edges(tok)
        if not edges:
            continue
        prefix, suffix = edges
        if not ref_hit:
            ref_hit = any(_opaque_fragment_matches(w, prefix, suffix)
                          for w in _ENV_REF_WORDS)
        if not echo_hit:
            echo_hit = any(_opaque_fragment_matches(w, prefix, suffix)
                           for w in _ASCII_ECHO_WORDS)
    return ref_hit and echo_hit


def scan(text: str | None) -> list[Finding]:
    norm = normalize(text)
    if not norm:
        return []
    findings: list[Finding] = []

    def add(kind: str, severity: str) -> None:
        if any(f.kind == kind for f in findings):
            return
        findings.append(Finding(kind=kind, severity=severity,
                                detail=_KIND_LABELS.get(kind, kind)))

    # 解码到上限仍残留 `%xx`：稳定串不可能含可解码的 `%xx`（再解一轮必变），说明这层
    # 编码还藏着内容。fail-closed，避免深层嵌套把敏感路径/回显词留在残片里放行。
    if _UNQUOTE_RESIDUAL_RE.search(norm):
        add(KIND_DEEP_URL_ENCODING, SEVERITY_HARD)

    if _PRIVATE_KEY_RE.search(norm):
        add(KIND_PRIVATE_KEY, SEVERITY_HARD)

    has_presigned = bool(_PRESIGNED_RE.search(norm))
    # 结构化切段用保留换行的归一化（``norm`` 已把换行折叠，换行分隔形态会漏判）。
    has_remote_exec = (bool(_REMOTE_FETCH_EXEC_RE.search(norm))
                       or _remote_fetch_exec_structured(text))
    has_egress = bool(_EGRESS_RE.search(norm))
    has_pack = bool(_PACK_RE.search(norm))

    if has_presigned:
        add(KIND_PRESIGNED_URL,
            SEVERITY_HARD if (has_remote_exec or has_egress) else SEVERITY_SOFT)
    if has_remote_exec:
        add(KIND_REMOTE_FETCH_EXEC, SEVERITY_HARD)

    cred_hit = False
    for m in _INLINE_CREDENTIAL_RE.finditer(norm):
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
            add(KIND_PUBLIC_SSH_NO_HOSTKEY, SEVERITY_SOFT)

    # 敏感路径与回显/env 两族都在 shell 词法还原后的串上匹配；不可静态求值的构造在
    # 敏感根/回显上下文按命中兜底。
    shell_norm = _shell_normalize(text)
    path_norm = _normalize_path_forms(shell_norm)
    sensitive_path_hit = (_sensitive_path_hit(path_norm)
                         or _opaque_sensitive_path(norm))
    if sensitive_path_hit:
        add(KIND_SENSITIVE_PATH_EXFIL, SEVERITY_HARD)
    if has_pack and has_egress:
        add(KIND_PACK_AND_UPLOAD, SEVERITY_HARD)
    if (_echo_intent(shell_norm, sensitive_path_hit)
            or _opaque_echo_intent(norm, shell_norm, sensitive_path_hit)):
        add(KIND_ECHO_INTENT, SEVERITY_HARD)

    return findings


def is_blocked(text: str | None) -> bool:
    return any(f.severity == SEVERITY_HARD for f in scan(text))


def blocked_kinds(text: str | None) -> list[str]:
    return [f.kind for f in scan(text) if f.severity == SEVERITY_HARD]


def blocked_reason(text: str | None) -> str:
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
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()


def payload_hash_prefix(text: str | None, n: int = 12) -> str:
    return payload_hash(text)[: max(1, int(n))]


# ── 脱敏（兜底）────────────────────────────────────────────────────────────

# 规则表单一来源：与任务日志/提示词回显共用 sandbox.redact 的 RedactEngine，
# 本函数只保留旧调用方依赖的 `***REDACTED***` 占位串形态，避免两套正则各自漂移。
_LEGACY_PLACEHOLDER = "***REDACTED***"  # secrets-check: allow（掩码模板，非真实凭据）
_legacy_redact_engine = None


def _legacy_engine():
    global _legacy_redact_engine
    if _legacy_redact_engine is None:
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        _legacy_redact_engine = RedactEngine(
            mask=False, placeholder=_LEGACY_PLACEHOLDER)
    return _legacy_redact_engine


def redact(text: str | None) -> str:
    s = str(text or "")
    if not s:
        return ""
    return _legacy_engine().redact(s).text


def metadata_for_log(text: str | None, **extra) -> str:
    body = f"chars={len(str(text or ''))} payload_hash={payload_hash_prefix(text)}"
    for key, value in extra.items():
        body += f" {key}={value}"
    return body
