#!/usr/bin/env python3
import json
import os
import os
import time
import urllib.request

OTLP = "http://127.0.0.1:4318/v1/metrics"
STATE = "/tmp/nginx_probe_state.json"

def _load_nodes() -> list:
    import json as _json
    raw = os.environ.get("PROBE_NODES", "").strip()
    if not raw:
        return [{"node": "local", "nginx": "http://127.0.0.1:38080",
                 "exporter": "http://127.0.0.1:9100"}]
    try:
        nodes = _json.loads(raw)
    except Exception:
        return []
    return nodes if isinstance(nodes, list) else []


NODES = _load_nodes()

LGTM = [
    {"component": "grafana", "url": "http://127.0.0.1:3000/api/health"},
    {"component": "prometheus", "url": "http://127.0.0.1:9090/-/ready"},
    {"component": "loki", "url": "http://127.0.0.1:3100/ready"},
    {"component": "tempo", "url": "http://127.0.0.1:3200/ready"},
    {"component": "alloy", "url": "http://127.0.0.1:12345/-/ready"},
]


def _get(url, timeout=5):
    req = urllib.request.Request(url, headers={"User-Agent": "grape-probe/2"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def _parse_exporter(text):
    out = {}
    for line in text.splitlines():
        if line.startswith('node_network_receive_bytes_total{device="eth0"}'):
            out["rx"] = float(line.rsplit(" ", 1)[1])
        elif line.startswith('node_network_transmit_bytes_total{device="eth0"}'):
            out["tx"] = float(line.rsplit(" ", 1)[1])
        elif line.startswith("node_netstat_Tcp_CurrEstab"):
            out["tcp"] = float(line.rsplit(" ", 1)[1])
        elif line.startswith("node_load1 "):
            out["load1"] = float(line.rsplit(" ", 1)[1])
        elif line.startswith("node_memory_MemAvailable_bytes"):
            out["mem_avail"] = float(line.rsplit(" ", 1)[1])
        elif line.startswith("node_memory_MemTotal_bytes"):
            out["mem_total"] = float(line.rsplit(" ", 1)[1])
    return out


def _parse_stub_status(text):
    import re as _re
    out = {}
    m = _re.search(r"Active connections:\s*(\d+)", text)
    if m:
        out["active"] = float(m.group(1))
    m = _re.search(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s*$", text, _re.M)
    if m:
        out["accepts"] = float(m.group(1))
        out["handled"] = float(m.group(2))
        out["requests"] = float(m.group(3))
    m = _re.search(r"Reading:\s*(\d+)\s+Writing:\s*(\d+)\s+Waiting:\s*(\d+)", text)
    if m:
        out["reading"] = float(m.group(1))
        out["writing"] = float(m.group(2))
        out["waiting"] = float(m.group(3))
    return out



LOKI_QUERY = "http://127.0.0.1:3100/loki/api/v1/query"
LB_QUERY = ('sum by (upstream) (count_over_time({job="nginx-lb"} | upstream=~".+" | upstream!~".*," [5m]))')


def _lb_share():
    import urllib.parse
    url = LOKI_QUERY + "?" + urllib.parse.urlencode({"query": LB_QUERY, "time": int(time.time())})
    try:
        with urllib.request.urlopen(url, timeout=8) as resp:
            data = json.loads(resp.read().decode())
        rows = data.get("data", {}).get("result", []) or []
        counts = {}
        for r in rows:
            up = (r.get("metric") or {}).get("upstream") or ""
            if not up:
                continue
            try:
                counts[up] = float(r["value"][1])
            except Exception:
                continue
        total = sum(counts.values())
        out = []
        for up, cnt in counts.items():
            out.append(("lb_requests_5m", cnt, {"upstream": up}))
            if total > 0:
                out.append(("lb_share_percent", round(cnt * 100.0 / total, 1), {"upstream": up}))
        return out
    except Exception:
        return []


def collect():
    state = {}
    if os.path.exists(STATE):
        try:
            state = json.load(open(STATE))
        except Exception:
            state = {}

    metrics = []
    now = time.time()

    for spec in NODES:
        node = spec["node"]
        labels = {"node": node}

        up, code, latency = 0, 0, 0.0
        t0 = time.perf_counter()
        try:
            code, _ = _get(spec["nginx"] + "/api/health", timeout=5)
            latency = (time.perf_counter() - t0) * 1000
            up = 1 if code < 500 else 0
        except Exception:
            latency = (time.perf_counter() - t0) * 1000
            up, code = 0, 0
        metrics += [("nginx_probe_up", up, labels),
                    ("nginx_probe_http_status", code, labels),
                    ("nginx_probe_latency_ms", round(latency, 1), labels)]

        try:
            _, body = _get(spec["nginx"] + "/nginx_status", timeout=5)
            st = _parse_stub_status(body.decode("utf-8", "ignore"))
            for key, name in (("active", "nginx_conn_active"), ("reading", "nginx_conn_reading"),
                              ("writing", "nginx_conn_writing"), ("waiting", "nginx_conn_waiting")):
                if key in st:
                    metrics.append((name, st[key], labels))
            if "requests" in st:
                metrics.append(("nginx_requests_cum", st["requests"], labels))
            metrics.append(("nginx_status_up", 1, labels))
        except Exception:
            metrics.append(("nginx_status_up", 0, labels))

        try:
            _, body = _get(spec["exporter"] + "/metrics", timeout=5)
            cur = _parse_exporter(body.decode("utf-8", "ignore"))
            prev = state.get(node, {})
            rx_bps = tx_bps = None
            if prev.get("ts") and cur.get("rx") is not None and prev.get("rx") is not None:
                dt = max(1e-3, now - float(prev["ts"]))
                rx_bps = max(0.0, (cur["rx"] - prev["rx"]) / dt)
                tx_bps = max(0.0, (cur["tx"] - prev["tx"]) / dt)
            metrics.append(("host_probe_up", 1, labels))
            if cur.get("tcp") is not None:
                metrics.append(("host_tcp_established", cur["tcp"], labels))
            if cur.get("load1") is not None:
                metrics.append(("host_load1", cur["load1"], labels))
            if cur.get("mem_avail") is not None and cur.get("mem_total"):
                metrics.append(("host_mem_available_ratio", cur["mem_avail"] / cur["mem_total"], labels))
            if rx_bps is not None:
                metrics += [("host_net_rx_bps", rx_bps, labels), ("host_net_tx_bps", tx_bps, labels)]
            state[node] = {"ts": now, "rx": cur.get("rx"), "tx": cur.get("tx")}
        except Exception:
            metrics.append(("host_probe_up", 0, labels))

    for spec in LGTM:
        comp = spec["component"]
        labels = {"component": comp}
        up, code, latency = 0, 0, 0.0
        t0 = time.perf_counter()
        try:
            code, _ = _get(spec["url"], timeout=5)
            latency = (time.perf_counter() - t0) * 1000
            up = 1 if code < 500 else 0
        except Exception:
            latency = (time.perf_counter() - t0) * 1000
            up, code = 0, 0
        metrics += [("lgtm_probe_up", up, labels),
                    ("lgtm_probe_http_status", code, labels),
                    ("lgtm_probe_latency_ms", round(latency, 1), labels)]

    metrics += _lb_share()

    return metrics, state


def push(metrics):
    ts = str(int(time.time() * 1e9))
    points = {}
    for name, value, labels in metrics:
        key = (name, tuple(sorted(labels.items())))
        points.setdefault(key, []).append({
            "asDouble": float(value), "timeUnixNano": ts,
            "attributes": [{"key": k, "value": {"stringValue": str(v)}} for k, v in labels.items()],
        })
    payload = {"resourceMetrics": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "grape-probe"}}]},
        "scopeMetrics": [{"metrics": [{"name": name, "gauge": {"dataPoints": pts}}
                                      for (name, _labels), pts in points.items()]}],
    }]}
    req = urllib.request.Request(OTLP, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status


def main():
    metrics, state = collect()
    try:
        json.dump(state, open(STATE, "w"))
    except Exception:
        pass
    code = push(metrics)
    if code >= 300:
        print(f"probe push failed: {code}")


if __name__ == "__main__":
    main()
