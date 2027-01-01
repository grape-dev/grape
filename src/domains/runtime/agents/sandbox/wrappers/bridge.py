#!/usr/bin/env python3
import os
import sys
import select

FIFO = "/tmp/_grape_acp/hermes_in"
EXIT = "/tmp/_grape_acp/exit_code"
RX_LOG = "/tmp/_grape_acp/bridge_rx.txt"

def main():
    pty_path = sys.argv[1] if len(sys.argv) > 1 else "/dev/tty"
    pty_fd = os.open(pty_path, os.O_RDONLY | os.O_NONBLOCK)
    fifo_fd = os.open(FIFO, os.O_WRONLY)

    while True:
        if os.path.exists(EXIT):
            break
        r, _, _ = select.select([pty_fd], [], [], 0.2)
        if r:
            try:
                data = os.read(pty_fd, 65536)
            except (OSError, BlockingIOError):
                continue
            if not data:
                break
            try:
                with open(RX_LOG, "ab") as f:
                    f.write(data)
            except OSError:
                pass
            try:
                os.write(fifo_fd, data)
            except BrokenPipeError:
                break
    os.close(fifo_fd)
    os.close(pty_fd)

if __name__ == "__main__":
    main()
