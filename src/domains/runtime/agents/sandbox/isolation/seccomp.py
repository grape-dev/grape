from __future__ import annotations

import ctypes
import logging
import os
import threading
from typing import Protocol

log = logging.getLogger("devops-bot")

SCMP_ACT_ALLOW = 0x7FFF0000
SCMP_ACT_ERRNO_EPERM = 0x00050001

DENY_SYSCALLS = [
    "io_uring_setup",
    "io_uring_enter",
    "io_uring_register",
]


class SeccompProgram(Protocol):

    def open(self) -> int:
        ...

    def args(self) -> list[str]:
        ...

    def close(self) -> None:
        ...


class LibseccompProgram:

    def __init__(self):
        self._fd: int | None = None
        self._lock = threading.Lock()
        self._lib = None
        try:
            self._lib = ctypes.CDLL("libseccomp.so.2")
        except OSError:
            pass

    def open(self) -> int:
        if self._fd is not None:
            return self._fd
        with self._lock:
            if self._fd is not None:
                return self._fd
            self._fd = self._build_once()
            while self._fd >= 0 and self._fd < 3:
                new_fd = os.dup(self._fd)
                os.close(self._fd)
                self._fd = new_fd
            return self._fd

    def _build_once(self) -> int:
        if self._lib is None:
            return -1

        lib = self._lib
        ctx = lib.seccomp_init(SCMP_ACT_ALLOW)
        if not ctx:
            return -1

        try:
            lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
            lib.seccomp_syscall_resolve_name.restype = ctypes.c_int

            for name in DENY_SYSCALLS:
                num = lib.seccomp_syscall_resolve_name(name.encode())
                if num >= 0:
                    lib.seccomp_rule_add(ctx, SCMP_ACT_ERRNO_EPERM, num, 0)

            # TIOCSTI P1 跳过——需要 arg 条件过滤，P2 补
            # P2: lib.seccomp_rule_add(ctx, SCMP_ACT_ERRNO_EPERM, ioctl_num, 1,
            #   SCMP_A0(SCMP_CMP_EQ, 0x5412))

            memfd = os.memfd_create("seccomp-bpf", os.MFD_CLOEXEC)
            if memfd < 0:
                return -1

            ret = lib.seccomp_export_fd(ctx, memfd)
            if ret != 0:
                os.close(memfd)
                return -1

            return memfd
        finally:
            lib.seccomp_release(ctx)

    def args(self) -> list[str]:
        if self._fd is None or self._fd < 0:
            return []
        return ["--seccomp", str(self._fd)]

    def close(self) -> None:
        if self._fd is not None and self._fd >= 0:
            try:
                os.close(self._fd)
            except Exception:
                pass
        self._fd = None


def socket_syscall_nr(arch: str) -> int:
    _a = (arch or "").lower()
    if _a in ("x86_64", "amd64", "x64", "i386", "i686", "x86"):
        return 41
    if _a in ("aarch64", "arm64"):
        return 198
    log.warning(f"seccomp: unknown architecture {arch}, using aarch64 __NR_socket=198")
    return 198


class NullSeccompProgram:

    def open(self) -> int:
        return -1

    def args(self) -> list[str]:
        return []

    def close(self) -> None:
        pass


class BPFSocketFilter:

    import platform as _platform
    _SECCOMP_SUPPORTED = os.name == "posix"
    _NR_SOCKET = socket_syscall_nr(_platform.machine())
    _AF_INET = 2
    _AF_INET6 = 10
    _SECCOMP_RET_ALLOW = 0x7FFF0000
    _SECCOMP_RET_ERRNO = 0x00050001

    def __init__(self):
        self._fd: int | None = None
        self._lock = threading.Lock()
        self._tmpfile: str | None = None

    def open(self) -> int:
        if not self._SECCOMP_SUPPORTED:
            if self._fd is None:
                log.debug("seccomp: skipped (not a POSIX platform)")
            return -1
        if self._fd is not None:
            return self._fd
        with self._lock:
            if self._fd is not None:
                return self._fd
            self._fd = self._build_bpf()
            return self._fd

    def _build_bpf(self) -> int:
        import struct

        filters = [
            # 1: jeq #198 (socket), jt=1, jf=0
            # 4: jeq #2 (AF_INET), jt=2, jf=0
            # 5: jeq #10 (AF_INET6), jt=1, jf=0
            struct.pack('<HBBI', 0x20, 0, 0, 0),
            struct.pack('<HBBI', 0x15, 1, 0, self._NR_SOCKET),
            struct.pack('<HBBI', 0x06, 0, 0, self._SECCOMP_RET_ALLOW),
            struct.pack('<HBBI', 0x20, 0, 0, 16),
            struct.pack('<HBBI', 0x15, 2, 0, self._AF_INET),
            struct.pack('<HBBI', 0x15, 1, 0, self._AF_INET6),
            struct.pack('<HBBI', 0x06, 0, 0, self._SECCOMP_RET_ALLOW),
            struct.pack('<HBBI', 0x06, 0, 0, self._SECCOMP_RET_ERRNO),
        ]

        prog = b''.join(filters)

        # bwrap --seccomp 期望：raw BPF filter 数组（8 的倍数）
        try:
            memfd = os.memfd_create("seccomp-bpf-socket", os.MFD_CLOEXEC)
            os.write(memfd, prog)
            os.lseek(memfd, 0, os.SEEK_SET)
            while memfd < 3:
                new_fd = os.dup(memfd)
                os.close(memfd)
                memfd = new_fd
            log.info(f"BPF socket filter created: {len(filters)} instructions, {len(prog)} bytes, fd={memfd}")
            return memfd
        except Exception as e:
            log.error(f"BPF socket filter creation failed: {e}")
            return -1

    def args(self) -> list[str]:
        if self._fd is None or self._fd < 0:
            return []
        return ["--seccomp", str(self._fd)]

    def close(self) -> None:
        if self._fd is not None and self._fd >= 0:
            try:
                os.close(self._fd)
            except Exception:
                pass
        self._fd = None
