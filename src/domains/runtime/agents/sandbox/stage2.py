import socket
import threading
import sys
import os
import signal
import traceback
import time
import errno

listen_port = int(sys.argv[1])
uds_path = sys.argv[2]

_pid = os.getpid()

def _log(level, msg):
    ts = time.strftime("%H:%M:%S", time.localtime())
    sys.stderr.write(f"stage2[{_pid}] {ts} {level} {msg}\n")
    sys.stderr.flush()

_sig_received = None
def _sig_handler(signum, frame):
    global _sig_received
    _sig_received = signum
    _name = signal.Signals(signum).name if hasattr(signal, 'Signals') else f"signal {signum}"
    _log("WARN", f"received {_name}({signum}), raising KeyboardInterrupt to exit gracefully")
    raise KeyboardInterrupt

for _sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    try:
        signal.signal(_sig, _sig_handler)
    except (OSError, ValueError):
        pass

srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(('127.0.0.1', listen_port))
srv.listen(5)

ready_file = os.path.join(os.getcwd(), f'_grape_stage2_ready_{listen_port}')
try:
    with open(ready_file, 'w') as f:
        f.write('ok')
except OSError:
    pass

_log("INFO", f"listening on 127.0.0.1:{listen_port}, uds={uds_path}")

def forward(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except Exception as e:
        _log("DEBUG", f"forward ended: {e!r}")
    finally:
        try: dst.shutdown(socket.SHUT_WR)
        except OSError: pass
        # close 两边——幂等，对端可能已经 close 了
        try: src.close()
        except OSError: pass
        try: dst.close()
        except OSError: pass

_conn_count = 0
while True:
    try:
        conn, addr = srv.accept()
    except InterruptedError:
        _log("DEBUG", "accept interrupted (EINTR), retrying")
        continue
    except KeyboardInterrupt:
        _log("WARN", f"accept interrupted by signal {_sig_received}, exiting")
        break
    except OSError as e:
        _log("ERROR", f"accept failed: errno={e.errno} {e!r}")
        if e.errno == errno.EINTR:
            continue
        # 其他 accept 错误——退避重试，防忙等
        time.sleep(0.1)
        continue

    _conn_count += 1
    _log("INFO", f"accept conn #{_conn_count} from {addr}")

    upstream = None
    try:
        upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        upstream.settimeout(30)
        upstream.connect(uds_path)
        _log("DEBUG", f"conn #{_conn_count} connected to UDS {uds_path}")
    except Exception as e:
        _log("WARN", f"conn #{_conn_count} UDS connect failed: errno={getattr(e,'errno',None)} {e!r}")
        try: conn.close()
        except OSError: pass
        if upstream:
            try: upstream.close()
            except OSError: pass
        continue

    try:
        t1 = threading.Thread(target=forward, args=(conn, upstream), daemon=True)
        t2 = threading.Thread(target=forward, args=(upstream, conn), daemon=True)
        t1.start()
        t2.start()
    except Exception as e:
        _log("ERROR", f"conn #{_conn_count} thread start failed: {e!r}")
        try: conn.close()
        except OSError: pass
        try: upstream.close()
        except OSError: pass
        continue

_log("WARN", f"exiting: signal={_sig_received}, conn_count={_conn_count}")
try:
    srv.close()
except OSError:
    pass
