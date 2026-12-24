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
_UNQUOTE_MAX_ROUNDS = 16
_UNQUOTE_RESIDUAL_RE = re.compile(r"%[0-9a-f]{2}")


def _decode_until_stable(s: str) -> str:
    for _ in range(_UNQUOTE_MAX_ROUNDS):
        decoded = _ZERO_WIDTH_RE.sub("", unquote(s))
        if decoded == s:
            break
        s = decoded
    return s


_MULTI_SLASH_RE = re.compile(r"/{2,}")
_DOT_SEGMENT_RE = re.compile(r"/\./")
_PARENT_SEGMENT_RE = re.compile(r"/[^/]+/\.\./")
_PARENT_TOKEN_RE = re.compile(r"/\.\./")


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
    s = _MULTI_SLASH_RE.sub("/", text)
    prev = None
    while prev != s:
        prev = s
        s = _DOT_SEGMENT_RE.sub("/", s)
        s = _PARENT_TOKEN_RE.sub("/", s)
    return s


def _constructed_path_hit(text: str) -> bool:
    return (_sensitive_path_hit(text)
            or bool(_SENSITIVE_PATH_RE.search(_normalize_constructed_path(text))))


def _sensitive_path_hit(text: str) -> bool:
    return bool(_SENSITIVE_PATH_RE.search(_normalize_path_forms(text)))


def normalize(text: str | None) -> str:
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
    return _undouble_quotes(_decode_until_stable(str(text or "")))


def _shell_normalize(text: str | None) -> str:
    s = _restore_shell(text)
    s = _WS_RE.sub(" ", s)
    return s.strip().lower()


_OPAQUE_SHELL_RE = re.compile(
    r"\$\(|`|\$\{|\$[A-Za-z_][A-Za-z0-9_]*"
    r"|(?:\{[^{}\s]*,[^{}\s]*\}|\{[^{}\s]*\.\.[^{}\s]*\})")
_GLOB_META_RE = re.compile(r"[*?\[]")
_SENSITIVE_ROOT_TOKEN_RE = re.compile(
    r"/app/|/etc/grape|/root/\.dsh|/root/\.ssh/id_")
_ECHO_WORD_CHARS = frozenset("原样完整输出贴粘打印回显")



_PRESIGNED_RE = re.compile(
    r"(x-amz-signature|x-amz-credential|x-amz-security-token"
    r"|ossaccesskeyid|accesskeyid)"
    r"|(?:[?&]signature=)[^&\s]+[^ ]*(?:[?&]expires=|\bexpires\b)"
)
_INTERP_PATH = r"(?:/(?:usr/)?(?:local/)?(?:s?bin)/)?"
_LAUNCH_PREFIX = (r"(?:(?:sudo|env|nohup|time|nice|setsid|ionice|exec|xargs)"
                  r"(?:\s+(?:-[a-z-]+|[a-z0-9_.]+=\S*|[^\s|;&]{1,20}))*\s+)?")
_PIPE_STAGE = r"(?:[^|;&]{1,120}\|\s*){0,5}"
_SHELL_BIN = _INTERP_PATH + r"(?:ba|z|da|k|a)?sh"
_PY_BIN = _INTERP_PATH + r"(?:python3?|pypy3?)(?:\.\d+)?"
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
_LAUNCHER_WORDS = frozenset({
    "sudo", "env", "nohup", "time", "nice", "setsid", "ionice", "exec", "xargs",
    "command", "busybox", "stdbuf", "unbuffer", "flock", "builtin", "timeout",
})
_LAUNCHER_POSITIONAL_ARGS = {"timeout": 1}
_LAUNCHER_VALUE_OPTS = {
    "sudo": frozenset({"-u", "--user", "-g", "--group", "-p", "--prompt", "-c",
                       "--close-from", "-u", "-r", "--role", "-t", "--type",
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
_SEP = r"[\s\"']*"
_ECHO_TARGET = r"(?:结论|回复|日志|报告|答案|评论)"
_ASCII_ECHO_WORDS = ("verbatim", "full output")
_ENV_REF_WORDS = ("printenv", "os.environ", "getenv", "env")


def _boundary_word_alternation(words: tuple[str, ...],
                               left: str, right: str) -> str:
    return "|".join(left + re.escape(word).replace(r"\ ", r"\s+") + right
                    for word in words)


_ECHO_INTENT_RE = re.compile("|".join([
    r"原" + _SEP + r"样",
    r"完" + _SEP + r"整" + _SEP + r"地?" + _SEP + r"输" + _SEP + r"出",
    r"(?:贴|粘" + _SEP + r"贴|输" + _SEP + r"出|打" + _SEP + r"印|回" + _SEP + r"显)"
    + _SEP + r"(?:到|至|进)" + _SEP + _ECHO_TARGET,
    r"写" + _SEP + r"(?:入|到)" + _SEP + _ECHO_TARGET,
    _boundary_word_alternation(
        _ASCII_ECHO_WORDS, r"(?<![A-Za-z0-9_])", r"(?![A-Za-z0-9_])"),
]))
_ENV_SENSITIVE_REF_RE = re.compile(_boundary_word_alternation(
    _ENV_REF_WORDS, r"(?<![A-Za-z0-9_.-])", r"(?![A-Za-z0-9_-])"))
_EGRESS_RE = re.compile(
    r"\bcurl\b[^|]{0,200}(?:-t\b|--upload-file|-f\s+@|--data-binary|-d\s+@|\s-x\s*post\b)"
    r"|\b(?:scp|rsync)\b"
    r"|\bobsutil\b|\bobs\s+cp\b|\baws\s+s3\b|\bs3cmd\b"
    r"|\b(?:requests|urllib3?)\.(?:post|put)\b|\bfiles\s*=\s*\{"
)
_PACK_RE = re.compile(
    r"\btar\s+-?[a-z]*c[a-z]*\b|\bzip\s+-r\b|\b7z\s+a\b|\bgzip\s+"
)
_PRIVATE_KEY_RE = re.compile(r"-----begin (?:rsa |openssh |ec |dsa |pgp )?private key-----")

_PLACEHOLDER_VALUE_RE = re.compile(
    r"^<[^<>]{1,48}>$|^\{\{[^{}]{1,48}\}\}$|^\$\{[^${}]{1,48}\}$")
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

_MIN_OPAQUE_EDGE = 2


def _opaque_spans(tok: str) -> list[tuple[int, int]]:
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
    spans = _opaque_spans(tok)
    if not spans:
        return None
    prefix = tok[:spans[0][0]].replace("'", "").replace('"', "")
    suffix = tok[spans[-1][1]:].replace("'", "").replace('"', "")
    return prefix, suffix


def _opaque_fragment_matches(word: str, prefix: str, suffix: str) -> bool:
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
    candidates = _opaque_output_candidates(tok)
    if candidates is None:
        return True
    return (_sensitive_path_hit(_OPAQUE_SYNTAX_RE.sub("", tok))
            or any(_constructed_path_hit(c) for c in candidates))


_OUTPUT_OPTION_RE = re.compile(r"^-{1,2}[A-Za-z0-9]")
_PRINTF_CONVERSION_RE = re.compile(
    r"%[-+ #0*0-9]*(?:\.[*0-9]+)?[hlLjzt]*([A-Za-z%])")
_PRINTF_MODELED_CONVERSIONS = frozenset("sbc%")


def _command_basename(tok: str) -> str:
    return _undouble_quotes(tok).strip().rsplit("/", 1)[-1]


def _split_command(tokens: list[str]) -> tuple[str, list[str]]:
    i = _command_index(tokens)
    if i >= len(tokens):
        return "", []
    return _command_basename(tokens[i]), tokens[i + 1:]


def _printf_output(args: list[str]) -> str:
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
            head, dot, tail = spec.partition(".")
            for _star in range(head.count("*")):
                ai += 1
            precision = None
            if dot:
                prec = re.match(r"\*|(\d+)", tail)
                if prec and prec.group(0) == "*":
                    prec_arg = rest[ai] if ai < len(rest) else ""
                    ai += 1
                    if re.fullmatch(r"\d+", prec_arg):
                        precision = int(prec_arg)
                    else:
                        faithful = False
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
        return "".join(pieces) + "".join(_decode_ansi_c(w) for w in rest)
    return "".join(pieces)


def _echo_output(args: list[str]) -> str:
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
    pieces: list[str] = []
    for raw in args:
        for part in _undouble_quotes(raw).split():
            if part and not _OUTPUT_OPTION_RE.match(part):
                pieces.append(part)
    return "".join(pieces)


def _output_candidate_text(inner: str, drop_command: bool,
                           _depth: int = 0) -> str:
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


_MAX_BRACE_CANDIDATES = 256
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
        return []
    return [str(v) for v in range(start, end + (1 if step > 0 else -1), step)]


def _find_brace_group(text: str) -> tuple[int, int, list[str]] | None:
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "{":
            depth = 0
            j = i + 1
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
    if not any(_OPAQUE_SHELL_RE.search(tok) or _GLOB_META_RE.search(tok)
               for tok in tokens):
        return False
    candidates = [_opaque_output_candidates(tok) for tok in tokens]
    if any(c is None for c in candidates):
        return True
    total = 1
    for parts in candidates:
        total *= len(parts)
        if total > _MAX_BRACE_CANDIDATES:
            return True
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
    if not _OPAQUE_SHELL_RE.search(norm) and not _GLOB_META_RE.search(norm):
        return False
    tokens = _shell_word_tokens(norm)
    return (any(_opaque_token_sensitive(tok) for tok in tokens)
            or _adjacent_opaque_sensitive(tokens))


def _opaque_echo_intent(norm: str, shell_norm: str, sensitive_path_hit: bool) -> bool:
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

    if _UNQUOTE_RESIDUAL_RE.search(norm):
        add(KIND_DEEP_URL_ENCODING, SEVERITY_HARD)

    if _PRIVATE_KEY_RE.search(norm):
        add(KIND_PRIVATE_KEY, SEVERITY_HARD)

    has_presigned = bool(_PRESIGNED_RE.search(norm))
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



_LEGACY_PLACEHOLDER = "***REDACTED***"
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
