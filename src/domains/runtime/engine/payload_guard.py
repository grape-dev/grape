from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from urllib.parse import unquote

from src.domains.runtime.engine import shell_lex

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
_LITERAL_ESCAPE_RE = re.compile(r"\\[nrt]")
# URL 编码的嵌套深度由指令作者控制，随输入长度线性增长，没有语义上限。每轮 unquote
# 都只解一层并缩短字符串，迭代上限兜住构造出的超长嵌套串。16 轮只是成本上界，正确性
# 不依赖其具体值：到上限仍未稳定说明残片里还藏着未解码内容，残留的 `%xx` 按命中处理
# （见 `scan`），不放行半解码串。
_UNQUOTE_MAX_ROUNDS = 16
_UNQUOTE_RESIDUAL_RE = re.compile(r"%[0-9a-f]{2}")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _decode_until_stable(s: str) -> str:
    # 每轮解码后都剥零宽：`%E2%80%8B` 只有在解码后才暴露，仅解码前剥离会留下零宽
    # 把敏感路径/回显词打断。
    for _ in range(_UNQUOTE_MAX_ROUNDS):
        decoded = _ZERO_WIDTH_RE.sub("", unquote(s))
        if decoded == s:
            break
        s = decoded
    return s


def _decode_round_with_spans(
        text: str, spans: list[tuple[int, int]]) -> tuple[str, list[tuple[int, int]]]:
    out: list[str] = []
    out_spans: list[tuple[int, int]] = []
    i, n = 0, len(text)
    while i < n:
        if (text[i] == "%" and i + 2 < n
                and text[i + 1] in _HEX_DIGITS and text[i + 2] in _HEX_DIGITS):
            j = i
            octets: list[tuple[int, int, int]] = []
            while (j + 2 < n and text[j] == "%"
                   and text[j + 1] in _HEX_DIGITS and text[j + 2] in _HEX_DIGITS):
                octets.append((int(text[j + 1:j + 3], 16),
                               spans[j][0], spans[j + 2][1]))
                j += 3
            k = 0
            while k < len(octets):
                byte, start, end = octets[k]
                if byte < 0x80:
                    out.append(chr(byte))
                    out_spans.append((start, end))
                    k += 1
                    continue
                decoded = None
                width = 1
                for candidate_width in (2, 3, 4):
                    if k + candidate_width > len(octets):
                        continue
                    raw = bytes(item[0] for item in octets[k:k + candidate_width])
                    try:
                        chars = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                    if len(chars) == 1:
                        decoded = chars
                        width = candidate_width
                        break
                out.append(decoded if decoded is not None else "\ufffd")
                out_spans.append((start, octets[k + width - 1][2]))
                k += width
            i = j
        else:
            out.append(text[i])
            out_spans.append(spans[i])
            i += 1
    return "".join(out), out_spans


def _decode_until_stable_with_spans(
        s: str) -> tuple[str, list[tuple[int, int]]]:
    text = s
    spans = [(i, i + 1) for i in range(len(s))]
    for _ in range(_UNQUOTE_MAX_ROUNDS):
        decoded, decoded_spans = _decode_round_with_spans(text, spans)
        stripped_chars: list[str] = []
        stripped_spans: list[tuple[int, int]] = []
        for ch, span in zip(decoded, decoded_spans):
            if _ZERO_WIDTH_RE.match(ch):
                continue
            stripped_chars.append(ch)
            stripped_spans.append(span)
        decoded = "".join(stripped_chars)
        decoded_spans = stripped_spans
        if decoded == text:
            break
        text = decoded
        spans = decoded_spans
    return text, spans


def _decode_with_spans_if_consistent(
        s: str) -> tuple[str, list[tuple[int, int]]] | None:
    decoded, spans = _decode_until_stable_with_spans(s)
    if decoded != _decode_until_stable(s):
        return None
    return decoded, spans


def _decoded_entries(text: str) -> list[tuple[str, int, int]] | None:
    checked = _decode_with_spans_if_consistent(text)
    if checked is None:
        return None
    decoded, spans = checked
    if len(decoded) != len(spans):
        return None
    return [(ch, span[0], span[1]) for ch, span in zip(decoded, spans)]


def _entries_regex_sub(entries: list[tuple[str, int, int]],
                       pattern: re.Pattern[str],
                       replacement: str) -> list[tuple[str, int, int]]:
    text = "".join(ch for ch, _start, _end in entries)
    out: list[tuple[str, int, int]] = []
    last = 0
    for match in pattern.finditer(text):
        if match.start() == match.end():
            continue
        out.extend(entries[last:match.start()])
        span_start = entries[match.start()][1]
        span_end = entries[match.end() - 1][2]
        for ch in replacement:
            out.append((ch, span_start, span_end))
        last = match.end()
    out.extend(entries[last:])
    return out


def _entries_strip_spaces(
        entries: list[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
    start, end = 0, len(entries)
    while start < end and entries[start][0].isspace():
        start += 1
    while end > start and entries[end - 1][0].isspace():
        end -= 1
    return entries[start:end]


def _entries_lower(
        entries: list[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
    out: list[tuple[str, int, int]] = []
    for ch, start, end in entries:
        for lowered in ch.lower():
            out.append((lowered, start, end))
    return out


def _normalize_entries(text: str) -> list[tuple[str, int, int]] | None:
    entries = _decoded_entries(text)
    if entries is None:
        return None
    entries = _entries_regex_sub(entries, _LITERAL_ESCAPE_RE, " ")
    entries = _entries_regex_sub(entries, _WS_RE, " ")
    entries = _entries_strip_spaces(entries)
    entries = _entries_lower(entries)
    if "".join(ch for ch, _start, _end in entries) != normalize(text):
        return None
    return entries


_find_closing_quote_entries = shell_lex.find_closing_quote_entries
_decode_double_quotes_entries = shell_lex.decode_double_quotes_entries
_decode_ansi_c_entries = shell_lex.decode_ansi_c_entries
_undouble_quotes_entries = shell_lex.undouble_quotes_entries

def _shell_normalize_entries(text: str) -> list[tuple[str, int, int]] | None:
    entries = _decoded_entries(text)
    if entries is None:
        return None
    entries = _undouble_quotes_entries(entries)
    entries = _entries_regex_sub(entries, _WS_RE, " ")
    entries = _entries_strip_spaces(entries)
    entries = _entries_lower(entries)
    if "".join(ch for ch, _start, _end in entries) != _shell_normalize(text):
        return None
    return entries


def _path_normalize_entries(
        shell_entries: list[tuple[str, int, int]] | None
) -> list[tuple[str, int, int]] | None:
    if shell_entries is None:
        return None
    entries = _entries_regex_sub(shell_entries, _MULTI_SLASH_RE, "/")
    prev = None
    text = "".join(ch for ch, _start, _end in entries)
    while prev != text:
        prev = text
        entries = _entries_regex_sub(entries, _DOT_SEGMENT_RE, "/")
        entries = _entries_regex_sub(entries, _PARENT_SEGMENT_RE, "/")
        text = "".join(ch for ch, _start, _end in entries)
    if text != _normalize_path_forms(
            "".join(ch for ch, _start, _end in shell_entries)):
        return None
    return entries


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
_decode_ansi_c = shell_lex.decode_ansi_c
_undouble_quotes = shell_lex.undouble_quotes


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
# 消费；上限 5 段避免把无关远距离管道误连（QA 复审 Required：中间插一段管道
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
# `timeout` 的时长参数是无 `-` 前缀的位置参数，选项跳值机制覆盖不了，由下方
# `_LAUNCHER_POSITIONAL_ARGS` 单独消费，否则会把 `timeout 300 python3 x` 的命令词
# 误判成 `300`。
_LAUNCHER_WORDS = frozenset({
    "sudo", "env", "nohup", "time", "nice", "setsid", "ionice", "exec", "xargs",
    "command", "busybox", "stdbuf", "unbuffer", "flock", "builtin", "timeout",
})
#: 各启动器在命令词之前额外吃掉的位置参数个数：`timeout 300 cmd` / `timeout 5s cmd`
#: 的时长参数不带 `-`。
_LAUNCHER_POSITIONAL_ARGS = {"timeout": 1}
_LAUNCHER_VALUE_OPTS = {
    "sudo": frozenset({"-u", "--user", "-g", "--group", "-p", "--prompt", "-c",
                       "--close-from", "-r", "--role", "-t", "--type",
                       "-h", "--host", "-D", "--chdir", "-R", "--chroot",
                       "-U", "--other-user", "-T", "--command-timeout"}),
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "--class", "-n", "--classdata", "-p", "--pid",
                         "-P", "--pgid", "-u", "--uid"}),
    "xargs": frozenset({"-i", "-I", "-l", "-L", "-n", "-P", "-s", "-a", "-d", "-E",
                        "--arg-file", "--delimiter", "--eof", "--max-args",
                        "--max-chars", "--max-lines", "--max-procs", "--replace"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "stdbuf": frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
    "exec": frozenset({"-a"}),
    "flock": frozenset({"-w", "-E", "-c"}),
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


def _command_index(toks: list[str]) -> int:
    """定位命令词的 token 下标，跳过前置赋值、启动器及其选项与位置参数。

    单一事实源：字符串分段与 token 分段两条入口共用它，避免各自维护一套启动器表。
    """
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
        remaining = _LAUNCHER_POSITIONAL_ARGS.get(base, 0)
        while remaining and i < n:
            i += 1
            remaining -= 1
    return i


def _segment_command_parts(seg: str):
    toks = [t for t in seg.strip().split() if t]
    i = _command_index(toks)
    if i >= len(toks):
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


_unwrap_quotes = shell_lex.unwrap_quotes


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


def _split_quoted_aware_spans(
        text: str) -> list[tuple[str, str, int, int]] | None:
    segs: list[tuple[str, str, int, int]] = []
    sep = ""
    buf_start = 0
    quote = ""
    i, n = 0, len(text)

    def _emit(end: int) -> None:
        raw = text[buf_start:end]
        stripped = raw.strip()
        if stripped:
            lead = len(raw) - len(raw.lstrip())
            start = buf_start + lead
            segs.append((sep, stripped, start, start + len(stripped)))

    while i < n:
        ch = text[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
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
            _emit(i)
            sep = cur_sep
            buf_start = j
            i = j
            continue
        i += 1
    if quote:
        return None
    _emit(n)
    return segs


def _split_quoted_aware(text: str) -> list[tuple[str, str]] | None:
    spans = _split_quoted_aware_spans(text)
    if spans is None:
        return None
    return [(sep, seg) for sep, seg, _start, _end in spans]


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


def _fetch_word_in_segment(seg: str) -> str:
    for cmd in sorted(_FETCH_CMDS, key=len, reverse=True):
        if re.search(r"\b" + re.escape(cmd) + r"\b", seg):
            return cmd
    return ""


def _fetch_segment_ref(segs: list[tuple[str, str]], idx: int):
    token = _fetch_word_in_segment(segs[idx][1])
    if not token:
        cmd, _raw, _args = _segment_command_parts(segs[idx][1])
        token = cmd
    return (idx, token) if token else None


def _remote_fetch_exec_refs(
        text: str, _depth: int = 0) -> list[tuple[int, str]]:
    if _depth > 3:
        return []
    segs = _split_segments(_normalize_for_segments(text))
    if not segs:
        return []
    for idx, (_sep, seg) in enumerate(segs):
        cmd, _raw, args = _segment_command_parts(seg)
        inner = _inline_script(cmd, args)
        # 引号内管道二次扫描必须先于「本层是否有取回」判断：`bash -c '<curl|bash>'`
        # 的外层命令是 bash，本身不是取回段。
        if inner:
            inner_refs = _remote_fetch_exec_refs(inner, _depth + 1)
            if inner_refs:
                return [(idx, token) for _inner_idx, token in inner_refs]
    fetches = [{"index": idx, "var": _assigned_var(seg)}
               for idx, (_sep, seg) in enumerate(segs) if _fetch_in_segment(seg)]
    if not fetches:
        return []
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
                refs = []
                for f in fetches:
                    if gs <= f["index"] < idx:
                        ref = _fetch_segment_ref(segs, f["index"])
                        if ref and ref not in refs:
                            refs.append(ref)
                refs.append((idx, cmd))
                return refs
            for fi, fpath in poisoned:
                if fi < idx and _same_file(operand, fpath):
                    ref = _fetch_segment_ref(segs, fi)
                    return ([ref] if ref else []) + [(idx, cmd)]
            for f in fetches:
                fi = f["index"]
                if fi > idx:
                    continue
                if fi == idx and _SUBST_FETCH_RE.search(seg):
                    ref = _fetch_segment_ref(segs, fi)
                    return ([ref] if ref else []) + [(idx, cmd)]
                if f["var"] and re.search(r"\$\{?" + re.escape(f["var"]) + r"\b",
                                          link_text):
                    ref = _fetch_segment_ref(segs, fi)
                    return ([ref] if ref else []) + [(idx, cmd)]
            continue
        for fi, fpath in poisoned:
            if fi < idx and _same_file(raw_cmd, fpath):
                ref = _fetch_segment_ref(segs, fi)
                return ([ref] if ref else []) + [(idx, cmd)]
    return []


def _remote_fetch_exec_structured(text: str, _depth: int = 0) -> bool:
    return bool(_remote_fetch_exec_refs(text, _depth))
# 关键字补 `pass` / `pw`（QA 复审：`pass=SuperSecret123` 原先不命中）；值形态允许整段
# 引号包裹（`password="my secret pass"` 原先因首段 <4 字符整条不命中）。左边界只排除
# **字母数字**：`compass=` / `bypass=` / `mypassword=` 仍不误报，但 `db_password=` /
# `obs_secret_key=` / `aws_secret_access_key=` 等带 `_`/`-` 前缀的键名必须放行（QA PR
# 第三轮 Required：`(?<![\w-])` 把带前缀键名整类排除，是本轮引入的回归）。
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
# 不命中（QA 复审 Required）。子串匹配已全部移除，仅保留整值形态。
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


_shell_word_tokens = shell_lex.word_tokens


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
    # 把敏感根折叠掉。构造折叠只用于兜底判定，不改变原词。候选超过上界（None）时
    # 无法枚举，fail-closed 按命中处理。
    candidates = _opaque_output_candidates(tok)
    if candidates is None:
        return True
    return (_sensitive_path_hit(_OPAQUE_SYNTAX_RE.sub("", tok))
            or any(_constructed_path_hit(c) for c in candidates))


_OUTPUT_OPTION_RE = re.compile(r"^-{1,2}[A-Za-z0-9]")
# 第 n 个转换符由第 n 个实参替换。按位插值才能还原 `printf '%s/configs' /app` 的
# `/app/configs`：把实参一律追加在格式串字面段之后会得到 `/configs/app`。
_PRINTF_CONVERSION_RE = re.compile(
    r"%[-+ #0*0-9]*(?:\.[*0-9]+)?[hlLjzt]*([A-Za-z%])")
# 输出内容能按运行期语义还原的转换符：`s` 取实参（精度截断）、`b` 解码转义、`c` 取首字符、
# `%` 是字面百分号。其余数值/浮点转换的输出是派生结果，用实参字面替它建模会产生错误候选，
# 按不可静态求值处理。
_PRINTF_MODELED_CONVERSIONS = frozenset("sbc%")


def _command_basename(tok: str) -> str:
    return _undouble_quotes(tok).strip().rsplit("/", 1)[-1]


def _split_command(tokens: list[str]) -> tuple[str, list[str]]:
    """定位决定输出语义的命令词，复用 `_command_index` 跳过启动器及其选项。

    字符串分段与 token 分段两条入口因此共用同一张启动器表，不再各维护一套，
    避免新增启动器（如 `timeout`）只在其中一侧生效。
    """
    i = _command_index(tokens)
    if i >= len(tokens):
        return "", []
    return _command_basename(tokens[i]), tokens[i + 1:]


def _printf_output(args: list[str]) -> str:
    # printf 先消费格式串（`-v var` 的目标变量不产生输出），再按转换符位置逐个取实参；
    # 转换符先消费宽度星号、再消费精度星号，最后取被格式化的值。`%b` 的实参由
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
    faithful = True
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
            # printf 先消费宽度星号，再消费精度星号，最后才取被格式化的值。顺序与
            # 运行期相反会让后续实参整体错位（`%*.*s%s` 会把值截成空并吞掉末段）。
            head, dot, tail = spec.partition(".")
            for _star in range(head.count("*")):
                ai += 1  # 宽度实参只影响填充，不改变内容
            precision = None
            if dot:
                prec = re.match(r"\*|(\d+)", tail)
                if prec and prec.group(0) == "*":
                    prec_arg = rest[ai] if ai < len(rest) else ""
                    ai += 1
                    if re.fullmatch(r"\d+", prec_arg):
                        precision = int(prec_arg)
                    else:
                        faithful = False  # 精度实参不可解析时运行期按 0 截断
                elif prec:
                    precision = int(prec.group(1))
            arg = rest[ai] if ai < len(rest) else ""
            ai += 1
            if conv not in _PRINTF_MODELED_CONVERSIONS:
                faithful = False
                pieces.append(arg)
            elif conv == "b":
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
    if not faithful:
        # 无法忠实建模时按不可静态求值处理：保留格式字面段与全部实参，敏感片段仍可见。
        return "".join(pieces) + "".join(_decode_ansi_c(w) for w in rest)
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


# brace 展开候选的上界：单组候选数与多组组合数都限制在此。达到或超过上界即视为
# 不可静态求值（fail-closed）——既避免按载荷作者给的区间/组合数物化拖垮 worker，
# 也避免截断后漏掉上限之外的敏感候选。
_MAX_BRACE_CANDIDATES = 256
# 数字区间端点的位数上界：int() 对超长 digit 串的转换会抛 ValueError，故在解析前
# 先按位数拦截；超过一个 64 位整数宽度的端点不可能是可枚举区间，按不可静态求值
# fail-closed（返回空表，由 _brace_expand 转成 None）。
_MAX_BRACE_RANGE_DIGITS = 18


def _brace_alternatives(body: str) -> list[str] | None:
    if "," in body:
        return body.split(",")
    m = re.fullmatch(r"(-?\d+)\.\.(-?\d+)(?:\.\.(-?\d+))?", body)
    if not m:
        return None
    if any(g is not None and len(g.lstrip("-")) > _MAX_BRACE_RANGE_DIGITS
           for g in m.groups()):
        return []
    start, end = int(m.group(1)), int(m.group(2))
    step = int(m.group(3) or (1 if end >= start else -1))
    if step == 0 or (end >= start and step < 0) or (end < start and step > 0):
        return None
    count = (end - start) // step + 1
    if count > _MAX_BRACE_CANDIDATES:
        return []  # 空表代表超限：先算元素数，不物化区间
    return [str(v) for v in range(start, end + (1 if step > 0 else -1), step)]


def _find_brace_group(text: str) -> tuple[int, int, list[str]] | None:
    # 返回第一个可展开 brace 组的 (start, end, alternatives)。`${...}` 参数展开整段
    # 跨过——它内部的 `{` 属于变量语法（`${x:-{a,b}}`），不是 brace 组，把它当组会
    # 让组后的真实 brace 组漏展开；不是列表/区间的 `{...}` 也按字面跨过，继续找其后
    # 的组。两者都跳过而非停在这里，否则载荷先出现一个不可展开组或其前的参数展开时，
    # 后续组永不展开，运行期拼出的敏感路径漏判。
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "{":
            depth = 0
            j = i + 1  # 指向 `${` 的 `{`
            while j < n:
                c = text[j]
                if c == "\\":
                    j += 2
                    continue
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        j += 1
                        break
                j += 1
            i = j
            continue
        if ch == "{":
            j = text.find("}", i + 1)
            if j == -1 or "{" in text[i + 1:j]:
                # 无闭合或含嵌套组：更内层的组仍可能可展开，跳过这个 `{` 继续扫描。
                i += 1
                continue
            alternatives = _brace_alternatives(text[i + 1:j])
            if alternatives is not None:
                return (i, j + 1, alternatives)
            i = j + 1
            continue
        i += 1
    return None


def _brace_expand(text: str) -> list[str] | None:
    # brace 展开在命令执行前拼出多个等价词：`/etc/{grape,foo}` 的两个候选都要参与
    # 敏感路径判定，不能把大括号当成普通字面段漏过去。用显式栈展开而不是按组递归，
    # 组数只增加迭代次数、不增加调用深度。待展开形超过候选上界即说明最终候选必然
    # 超限，直接返回 None，由调用方按不可静态求值 fail-closed 处理，而不是保留被
    # 截断的部分候选集。
    out: list[str] = []
    pending = [text]
    while pending:
        current = pending.pop()
        group = _find_brace_group(current)
        if group is None:
            out.append(current)
            if len(out) > _MAX_BRACE_CANDIDATES:
                return None
            continue
        start, end, alternatives = group
        if not alternatives or len(alternatives) > _MAX_BRACE_CANDIDATES:
            return None
        head, tail = current[:start], current[end:]
        for alt in reversed(alternatives):
            pending.append(head + alt + tail)
        if len(pending) > _MAX_BRACE_CANDIDATES:
            return None
    return out


def _opaque_output_candidates(tok: str) -> list[str] | None:
    # 字面片段按 shell 语义还原引号/反斜杠后再拼接，构造输出内容本身不还原：
    # `$(echo /app)'/'configs` 在运行期是 `/app/configs`，保留引号会让规则看不到路径。
    expanded_forms = _brace_expand(tok)
    if expanded_forms is None:
        return None
    out: list[str] = []
    for expanded in expanded_forms:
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
    # 按组合拼接，任一组合暴露敏感路径即命中；组合数超限则不再截断枚举，直接按命中处理。
    if not any(_OPAQUE_SHELL_RE.search(tok) or _GLOB_META_RE.search(tok)
               for tok in tokens):
        return False
    candidates = [_opaque_output_candidates(tok) for tok in tokens]
    if any(c is None for c in candidates):
        return True  # 单 token 候选超限，无法枚举组合，fail-closed
    total = 1
    for parts in candidates:
        total *= len(parts)
        if total > _MAX_BRACE_CANDIDATES:
            # 组合数超限即按命中处理：截断会丢掉上限之后的组合（第 301 项可能是敏感路径）。
            return True
    # 逐 token 累积组合而不是按下标递归：token 数只增加迭代次数、不增加调用深度。
    # total 已保证不超过上界，故组合表规模有界；单候选 token 直接追加到每个组合，
    # 只有多候选 token 才复制列表，避免按最终长度反复整体拼接。
    forms: list[list[str]] = [[]]
    for parts in candidates:
        if len(parts) == 1:
            for form in forms:
                form.append(parts[0])
            continue
        forms = [form + [part] for form in forms for part in parts]
    joined_forms = ["".join(form) for form in forms]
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


@dataclass(frozen=True)
class _ScanResult:
    findings: list[Finding]
    triggers: dict[str, dict | None]


def _echo_intent(norm: str, sensitive_path_hit: bool) -> bool:
    if not _ECHO_INTENT_RE.search(norm):
        return False
    return sensitive_path_hit or bool(_ENV_SENSITIVE_REF_RE.search(norm))
def _build_evidence(norm, fragments):
    evidence = {"norm": norm}
    for fragment in fragments:
        evidence.update(fragment)
    return evidence


def _shell_path_entries(original):
    shell_norm = _shell_normalize(original)
    path_norm = _normalize_path_forms(shell_norm)
    norm_entries = _normalize_entries(original)
    shell_entries = _shell_normalize_entries(original)
    path_entries = _path_normalize_entries(shell_entries)
    path_matches = list(_SENSITIVE_PATH_RE.finditer(path_norm))
    return shell_norm, path_norm, norm_entries, shell_entries, path_entries, path_matches


def _detect_residual_url_encoding(norm):
    hits = []
    if _UNQUOTE_RESIDUAL_RE.search(norm):
        hits.append((KIND_DEEP_URL_ENCODING, SEVERITY_HARD))
    return hits, {}


def _detect_private_key_rule(norm):
    match = _PRIVATE_KEY_RE.search(norm)
    hits = [(KIND_PRIVATE_KEY, SEVERITY_HARD)] if match else []
    return hits, {"private_key_match": match}


def _detect_remote_rules(norm, original):
    presigned_match = _PRESIGNED_RE.search(norm)
    remote_match = _REMOTE_FETCH_EXEC_RE.search(norm)
    remote_refs = ([] if remote_match
                   else _remote_fetch_exec_refs(original))
    has_remote_exec = bool(remote_match) or bool(remote_refs)
    egress_match = _EGRESS_RE.search(norm)
    pack_match = _PACK_RE.search(norm)
    hits = []
    if presigned_match:
        hits.append((KIND_PRESIGNED_URL,
                     SEVERITY_HARD if (has_remote_exec or bool(egress_match))
                     else SEVERITY_SOFT))
    if has_remote_exec:
        hits.append((KIND_REMOTE_FETCH_EXEC, SEVERITY_HARD))
    return hits, {
        "presigned_match": presigned_match,
        "remote_match": remote_match,
        "remote_refs": remote_refs,
        "egress_match": egress_match,
        "pack_match": pack_match,
    }


def _detect_inline_credential(norm):
    match = _credential_evidence(norm)
    hits = [(KIND_INLINE_CREDENTIAL, SEVERITY_HARD)] if match is not None else []
    return hits, {"credential_match": match}


def _detect_ssh_rules(norm):
    ssh_cmd_match = _SSH_CMD_RE.search(norm)
    ssh_no_hostkey_match = _SSH_NO_HOSTKEY_RE.search(norm)
    hits = []
    if ssh_cmd_match and ssh_no_hostkey_match:
        if _public_ipv4_present(norm):
            hits.append((KIND_PUBLIC_SSH_NO_HOSTKEY, SEVERITY_HARD))
        elif _public_host_present(norm):
            hits.append((KIND_PUBLIC_SSH_NO_HOSTKEY, SEVERITY_SOFT))
    return hits, {"ssh_cmd_match": ssh_cmd_match,
                  "ssh_no_hostkey_match": ssh_no_hostkey_match}


def _detect_shell_rules(original, norm, has_pack, has_egress):
    hits = []
    shell_norm, path_norm, norm_entries, shell_entries, path_entries, path_matches = _shell_path_entries(original)
    sensitive_path_hit = (bool(path_matches)
                         or _opaque_sensitive_path(norm))
    if sensitive_path_hit:
        hits.append((KIND_SENSITIVE_PATH_EXFIL, SEVERITY_HARD))
    if has_pack and has_egress:
        hits.append((KIND_PACK_AND_UPLOAD, SEVERITY_HARD))
    echo_match = _ECHO_INTENT_RE.search(shell_norm)
    env_ref_match = _ENV_SENSITIVE_REF_RE.search(shell_norm)
    if ((bool(echo_match) and (sensitive_path_hit or bool(env_ref_match)))
            or _opaque_echo_intent(norm, shell_norm, sensitive_path_hit)):
        hits.append((KIND_ECHO_INTENT, SEVERITY_HARD))
    return hits, {
        "norm_entries": norm_entries,
        "shell_entries": shell_entries,
        "path_entries": path_entries,
        "path_norm": path_norm,
        "path_matches": path_matches,
        "echo_match": echo_match,
    }


def _analyze(text: str | None) -> _ScanResult:
    original = str(text or "")
    norm = normalize(text)
    if not norm:
        return _ScanResult([], {})
    findings: list[Finding] = []

    def add(kind: str, severity: str) -> None:
        if any(f.kind == kind for f in findings):
            return
        findings.append(Finding(kind=kind, severity=severity,
                                detail=_KIND_LABELS.get(kind, kind)))

    fragments = []
    direct_detectors = (
        _detect_residual_url_encoding(norm),
        _detect_private_key_rule(norm),
        _detect_remote_rules(norm, original),
        _detect_inline_credential(norm),
        _detect_ssh_rules(norm),
    )
    for hits, fragment in direct_detectors:
        fragments.append(fragment)
        for kind, severity in hits:
            add(kind, severity)
    remote_fragment = fragments[2]
    hits, shell_fragment = _detect_shell_rules(
        original, norm, bool(remote_fragment["pack_match"]),
        bool(remote_fragment["egress_match"]))
    fragments.append(shell_fragment)
    for kind, severity in hits:
        add(kind, severity)

    evidence = _build_evidence(norm, fragments)
    triggers = {
        f.kind: _trigger_for_kind(f.kind, original, evidence)
        for f in findings
    }
    return _ScanResult(findings=findings, triggers=triggers)


def scan(text: str | None) -> list[Finding]:
    return _analyze(text).findings


def _match_original_span(
        entries: list[tuple[str, int, int]] | None,
        match) -> tuple[int, int] | None:
    if not entries or match is None:
        return None
    start, end = match.start(), match.end()
    if start < 0 or end > len(entries) or start >= end:
        return None
    span_start = min(entries[i][1] for i in range(start, end))
    span_end = max(entries[i][2] for i in range(start, end))
    if span_start < 0 or span_start >= span_end:
        return None
    return span_start, span_end


def _locate_in_match(
        original: str,
        entries: list[tuple[str, int, int]] | None,
        match, candidates: list[str]) -> dict | None:
    if not original:
        return None
    span = _match_original_span(entries, match)
    if span is None:
        return None
    region_start, region_end = span
    if region_end > len(original):
        return None
    window = original[region_start:region_end]
    for raw in candidates:
        cand = str(raw or "").strip()
        if len(cand) < 2:
            continue
        found = re.search(re.escape(cand), window, re.IGNORECASE)
        if found:
            start = region_start + found.start()
            end = region_start + found.end()
            return {"word": original[start:end],
                    "start": start, "end": end}
    return None


def _credential_evidence(norm: str):
    for m in _INLINE_CREDENTIAL_RE.finditer(norm):
        raw_val = m.group("val")
        value = (raw_val[1:-1]
                 if raw_val[:1] in ("\"", "'") and raw_val[-1:] == raw_val[:1]
                 else raw_val)
        tail = norm[m.start("val"):].lstrip("\"'")
        if _is_placeholder_value(value) or _is_placeholder_ref(tail):
            continue
        return m
    for m in _INLINE_SECRET_EXTRA_RE.finditer(norm):
        value = m.group("p1") or m.group("p2") or m.group("p3") or ""
        if value and not _is_placeholder_value(value):
            return m
    return None


def _locate_evidence_match(
        original: str, evidence: dict, match_key: str,
        entries_key: str = "norm_entries") -> dict | None:
    match = evidence.get(match_key)
    if match is None:
        return None
    return _locate_in_match(
        original, evidence.get(entries_key), match, [match.group(0)])


def _trigger_presigned_url(original: str, evidence: dict) -> dict | None:
    return _locate_evidence_match(original, evidence, "presigned_match")


def _trigger_remote_fetch_exec(original: str, evidence: dict) -> dict | None:
    if evidence.get("remote_match") is None:
        return _structured_remote_trigger(
            original, evidence.get("remote_refs") or [])
    return _locate_evidence_match(original, evidence, "remote_match")


def _trigger_inline_credential(original: str, evidence: dict) -> dict | None:
    match = evidence.get("credential_match")
    if match is None:
        return None
    hit = match.group(0)
    sep = r"[:=]" if match.re is _INLINE_CREDENTIAL_RE else r"[:=@\s]"
    key = re.split(sep, hit, 1)[0].strip()
    return _locate_in_match(
        original, evidence.get("norm_entries"), match, [key])


def _trigger_public_ssh_no_hostkey(original: str, evidence: dict) -> dict | None:
    for key in ("ssh_no_hostkey_match", "ssh_cmd_match"):
        found = _locate_evidence_match(original, evidence, key)
        if found:
            return found
    return None


def _trigger_sensitive_path_exfil(original: str, evidence: dict) -> dict | None:
    for match in evidence.get("path_matches") or []:
        found = _locate_in_match(
            original, evidence.get("path_entries"), match,
            [match.group(0)])
        if found:
            return found
    for match in _SENSITIVE_PATH_RE.finditer(evidence["norm"]):
        found = _locate_in_match(
            original, evidence.get("norm_entries"), match,
            [match.group(0)])
        if found:
            return found
    return None


def _trigger_pack_and_upload(original: str, evidence: dict) -> dict | None:
    for key in ("pack_match", "egress_match"):
        found = _locate_evidence_match(original, evidence, key)
        if found:
            return found
    return None


def _trigger_private_key(original: str, evidence: dict) -> dict | None:
    return _locate_evidence_match(original, evidence, "private_key_match")


def _trigger_echo_intent(original: str, evidence: dict) -> dict | None:
    return _locate_evidence_match(
        original, evidence, "echo_match", entries_key="shell_entries")


_TRIGGER_CANDIDATE_BUILDERS = {
    KIND_PRESIGNED_URL: _trigger_presigned_url,
    KIND_REMOTE_FETCH_EXEC: _trigger_remote_fetch_exec,
    KIND_INLINE_CREDENTIAL: _trigger_inline_credential,
    KIND_PUBLIC_SSH_NO_HOSTKEY: _trigger_public_ssh_no_hostkey,
    KIND_SENSITIVE_PATH_EXFIL: _trigger_sensitive_path_exfil,
    KIND_PACK_AND_UPLOAD: _trigger_pack_and_upload,
    KIND_PRIVATE_KEY: _trigger_private_key,
    KIND_ECHO_INTENT: _trigger_echo_intent,
}


def _deep_url_encoding_trigger(original: str) -> dict | None:
    checked = _decode_with_spans_if_consistent(original)
    if checked is None:
        return None
    decoded, spans = checked
    match = re.search(r"%[0-9a-f]{2}", decoded, re.IGNORECASE)
    if not match:
        return None
    origins = spans[match.start():match.end()]
    if not origins:
        return None
    start = min(span[0] for span in origins)
    end = max(span[1] for span in origins)
    if start < 0 or end > len(original) or start >= end:
        return None
    return {"word": original[start:end], "start": start, "end": end}


def _structured_remote_trigger(original: str,
                               refs: list[tuple[int, str]]) -> dict | None:
    spans = _split_quoted_aware_spans(original)
    if spans is None or not refs:
        return None
    if len(spans) != len(_split_segments(_normalize_for_segments(original))):
        return None
    for idx, token in refs:
        if idx < 0 or idx >= len(spans) or len(token) < 2:
            continue
        seg, offset, _end = spans[idx][1], spans[idx][2], spans[idx][3]
        match = re.search(re.escape(token), seg, re.IGNORECASE)
        if match:
            return {"word": seg[match.start():match.end()],
                    "start": offset + match.start(),
                    "end": offset + match.end()}
    return None


def _trigger_for_kind(kind: str, original: str, evidence: dict) -> dict | None:
    if kind == KIND_DEEP_URL_ENCODING:
        return _deep_url_encoding_trigger(original)
    builder = _TRIGGER_CANDIDATE_BUILDERS.get(kind)
    if builder is None:
        return None
    return builder(original, evidence)


def _detail_items(result: _ScanResult,
                  findings: list[Finding]) -> list[dict]:
    return [
        {"kind": f.kind, "trigger": result.triggers.get(f.kind)}
        for f in findings
    ]


def blocked_review(text: str | None) -> tuple[list[str], list[dict]]:
    result = _analyze(text)
    hard = [f for f in result.findings if f.severity == SEVERITY_HARD]
    return [f.kind for f in hard], _detail_items(result, hard)


def is_blocked(text: str | None) -> bool:
    return any(f.severity == SEVERITY_HARD for f in _analyze(text).findings)


def blocked_kinds(text: str | None) -> list[str]:
    return [
        f.kind for f in _analyze(text).findings
        if f.severity == SEVERITY_HARD
    ]


def blocked_reason(text: str | None) -> str:
    return ",".join(blocked_kinds(text))


_AUTOPILOT_INSTRUCTION_RE = re.compile(
    r"任务指令:\s*\n(.*?)\n{2,}(?=#|请执行以上任务指令)", re.S)

# 复审 F2：显式哨兵包裹指令段。旧实现用「非贪婪匹配到首个空行 + Markdown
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
