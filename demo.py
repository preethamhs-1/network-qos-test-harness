#!/usr/bin/env python3
"""
Offline demo - needs no internet.
Starts a small web server on this computer, runs the QoS harness against it
several times (so the charts have a trend), then builds the dashboard and
opens it in your browser.

    python demo.py
"""
import http.server
import os
import threading
import webbrowser

import dashboard
import qos_harness

PORT = 8765
FILE_MB = 8
OUT_DIR = "demo_results"
# HTTP speed cap for each of the demo runs (Mbps). The threshold is 25, so the
# 20 Mbps run shows up as a violation (FAIL) on the dashboard.
HTTP_CAPS = [40, 35, 40, 20, 30, 40]


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        size = FILE_MB * 1024 * 1024
        self.send_response(200)
        self.send_header("Content-Length", str(size))
        self.end_headers()
        block = b"x" * 65536
        try:
            for _ in range(size // len(block)):
                self.wfile.write(block)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):
        pass


def main():
    # start fresh so the demo always looks the same
    if os.path.isdir(OUT_DIR):
        for f in os.listdir(OUT_DIR):
            if f.endswith((".csv", ".html")):
                os.remove(os.path.join(OUT_DIR, f))

    server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    cfg = {
        "output_dir": OUT_DIR,
        "parallel": True,
        "dashboard": False,          # we build it once at the end
        "tests": {
            "ping": {"host": "127.0.0.1", "count": 5, "tcp_port": PORT,
                     "thresholds": {"avg_ms": 50, "jitter_ms": 20, "loss_pct": 1}},
            "http": {"url": "http://127.0.0.1:%d/test.bin" % PORT, "rate_limit_mbps": 40,
                     "thresholds": {"throughput_mbps": 25}},
            "ftp": {"enabled": False, "host": "x", "thresholds": {}},
            # switched off so this demo needs no internet and no extra tools
            "youtube": {"enabled": False, "url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ",
                        "thresholds": {"bitrate_mbps": 1}},
            "iperf": {"enabled": False, "server": "127.0.0.1", "duration": 2,
                      "thresholds": {"throughput_mbps": 10}},
        },
    }
    for cap in HTTP_CAPS:
        cfg["tests"]["http"]["rate_limit_mbps"] = cap
        qos_harness.run_cycle(cfg)

    path = os.path.abspath(dashboard.build(OUT_DIR))
    print("\nDashboard created: %s" % path)
    webbrowser.open("file://" + path)
    server.shutdown()


if __name__ == "__main__":
    main()
