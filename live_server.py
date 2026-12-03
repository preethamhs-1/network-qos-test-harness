#!/usr/bin/env python3
"""
Live QoS Monitor - web server
=============================
Runs the QoS tests again and again in the background and serves a live web
application (Overview, Verdicts and Settings tabs). Everything - targets,
thresholds ("verdict rules"), intervals - can be changed from the web page.
Needs only standard Python: no internet, no installs.

    python live_server.py --demo              # offline demo against a local test server
    python live_server.py                     # real tests from config.json
    python live_server.py --interval 30       # check every 30 seconds
    python live_server.py --port 9000 --no-browser

Open the address printed in the terminal (the browser opens by itself).
Stop with Ctrl+C.
"""
import argparse
import copy
import http.server
import io
import json
import math
import os
import random
import re
import sys
import threading
import time
import webbrowser
import zipfile
from urllib.parse import parse_qs, urlparse

import dashboard
import qos_harness

HERE = os.path.dirname(os.path.abspath(__file__))
HISTORY = 40                    # points kept per chart
MASK = "********"               # shown instead of a saved FTP password
CSV_NAMES = ["verdicts"] + dashboard.TEST_ORDER
UNITS = {"_ms": "ms", "_mbps": "Mbps", "_pct": "%"}
EXTRAS = {"ping": ["loss_pct"], "http": ["rate_cap_mbps"], "ftp": ["rate_cap_mbps"],
          "youtube": [], "iperf": ["loss_pct", "jitter_ms", "retransmits"]}

# --------------------------------------------------------------------------
# Defaults and the settings "schema" (single source of truth for the Settings
# page AND for server-side validation)
# --------------------------------------------------------------------------
DEFAULTS = {
    "output_dir": "results", "interval_seconds": 30, "parallel": False, "alert_webhook_url": "",
    "tests": {
        "ping": {"enabled": True, "host": "8.8.8.8", "count": 10, "tcp_port": 443,
                 "thresholds": {"avg_ms": 100, "jitter_ms": 30, "loss_pct": 2}},
        "http": {"enabled": True, "url": "https://proof.ovh.net/files/10Mb.dat", "rate_limit_mbps": 20,
                 "max_seconds": 15, "max_mb": 50, "thresholds": {"throughput_mbps": 10}},
        "ftp": {"enabled": False, "host": "ftp.example.com", "port": 21, "user": "", "password": "",
                "download_path": "/pub/testfile.bin", "upload_path": "", "upload_kb": 512,
                "rate_limit_mbps": 10, "max_seconds": 15, "thresholds": {"dl_mbps": 5, "ul_mbps": 2}},
        "youtube": {"enabled": True, "url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ",
                    "segment_seconds": 10, "max_height": 360, "timeout": 60,
                    "thresholds": {"bitrate_mbps": 1}},
        "iperf": {"enabled": True, "server": "iperf.he.net", "port": 5201, "duration": 5, "udp": False,
                  "udp_bitrate": "10M", "thresholds": {"throughput_mbps": 10}},
    },
}


def F(key, label, typ, **kw):
    d = {"key": key, "label": label, "type": typ}
    d.update(kw)
    return d


def T(key, label, unit, help_):
    return {"key": key, "label": label, "unit": unit, "rule": qos_harness.RULES.get(key, "max"), "help": help_}


SCHEMA = {
    "global": {
        "label": "General",
        "fields": [
            F("interval_seconds", "Check every (seconds)", "int", min=5, max=86400,
              help="How often a full round of checks runs."),
            F("parallel", "Run tests in parallel", "bool", help="Faster rounds; tests share the same network."),
            F("alert_webhook_url", "Alert webhook URL", "url", optional=True,
              help="Optional Teams/Slack webhook. Called when a threshold is violated."),
        ]},
    "tests": {
        "ping": {"label": "Ping", "fields": [
            F("host", "Host or IP", "host", help="Example: 8.8.8.8 or your gateway"),
            F("count", "Packets per check", "int", min=1, max=100),
            F("tcp_port", "TCP fallback port", "int", min=1, max=65535,
              help="Used when ping is missing or ICMP is blocked.")],
            "thresholds": [
                T("avg_ms", "Average latency", "ms", "PASS when the average is at or below this."),
                T("jitter_ms", "Jitter (std-dev)", "ms", "PASS when jitter is at or below this."),
                T("loss_pct", "Packet loss", "%", "PASS when loss is at or below this.")]},
        "http": {"label": "HTTP download", "fields": [
            F("url", "File URL", "url", help="HTTPS preferred. Use a large file."),
            F("rate_limit_mbps", "Rate cap (Mbps)", "float", min=0, max=100000, help="0 = no limit."),
            F("max_seconds", "Max duration (s)", "int", min=1, max=600),
            F("max_mb", "Max download (MB)", "int", min=1, max=5000)],
            "thresholds": [T("throughput_mbps", "Throughput", "Mbps", "PASS when speed is at or above this.")]},
        "ftp": {"label": "FTP", "fields": [
            F("host", "FTP server", "host"),
            F("port", "Port", "int", min=1, max=65535),
            F("user", "Username", "text", optional=True, help="Blank = anonymous."),
            F("password", "Password", "secret", optional=True,
              help="Stored in config.json - never commit real passwords to GitHub."),
            F("download_path", "Download path", "path", help="Example: /pub/testfile.bin"),
            F("upload_path", "Upload path", "path", optional=True, help="Blank = skip the upload test."),
            F("upload_kb", "Upload size (KB)", "int", min=1, max=102400),
            F("rate_limit_mbps", "Rate cap (Mbps)", "float", min=0, max=100000, help="0 = no limit."),
            F("max_seconds", "Max duration (s)", "int", min=1, max=600)],
            "thresholds": [
                T("dl_mbps", "Download speed", "Mbps", "PASS when at or above this."),
                T("ul_mbps", "Upload speed", "Mbps", "PASS when at or above this.")]},
        "youtube": {"label": "YouTube probe", "fields": [
            F("url", "Video URL", "url", help="Use a Creative-Commons video. Needs yt-dlp."),
            F("segment_seconds", "Probe duration (s)", "int", min=3, max=120,
              help="How long the download runs before it is stopped and deleted."),
            F("max_height", "Max resolution (px)", "int", min=144, max=1080),
            F("timeout", "Give up after (s)", "int", min=10, max=900)],
            "thresholds": [T("bitrate_mbps", "Bitrate", "Mbps", "PASS when at or above this.")]},
        "iperf": {"label": "iPerf3", "fields": [
            F("server", "iPerf3 server", "host", help="Needs iperf3 installed and a server to talk to."),
            F("port", "Port", "int", min=1, max=65535),
            F("duration", "Duration (s)", "int", min=1, max=120),
            F("udp", "Use UDP", "bool", help="UDP sends a steady stream at the bitrate below."),
            F("udp_bitrate", "UDP bitrate", "bitrate", help="Example: 10M")],
            "thresholds": [
                T("throughput_mbps", "Throughput", "Mbps", "PASS when at or above this."),
                T("loss_pct", "UDP packet loss", "%", "PASS when at or below this (UDP only)."),
                T("jitter_ms", "UDP jitter", "ms", "PASS when at or below this (UDP only).")]},
    },
}

HOST_RE = re.compile(r"^(?!-)[A-Za-z0-9._:\-\[\]]{1,253}$")
BITRATE_RE = re.compile(r"^\d{1,5}(\.\d+)?[KMGkmg]?$")


def fill_defaults(cfg):
    """Make sure every setting exists (so a partly empty config.json still works)."""
    for k, v in DEFAULTS.items():
        if k != "tests":
            cfg.setdefault(k, copy.deepcopy(v))
    tests = cfg.setdefault("tests", {})
    for name, d in DEFAULTS["tests"].items():
        t = tests.setdefault(name, {})
        for k, v in d.items():
            t.setdefault(k, copy.deepcopy(v))
    return cfg


class Invalid(ValueError):
    pass


def coerce(f, raw):
    """Validate one value against its schema field. Returns the cleaned value
    or the MASK sentinel for an unchanged password. Raises Invalid."""
    typ, optional = f["type"], f.get("optional", False)
    if typ == "bool":
        if isinstance(raw, bool):
            return raw
        raise Invalid("must be on or off")
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        if optional:
            return ""
        raise Invalid("required")
    if typ in ("int", "float"):
        if isinstance(raw, bool):
            raise Invalid("must be a number")
        try:
            v = float(raw)
        except (TypeError, ValueError):
            raise Invalid("must be a number")
        if not math.isfinite(v):
            raise Invalid("must be a number")
        if typ == "int":
            if v != int(v):
                raise Invalid("must be a whole number")
            v = int(v)
        if v < f.get("min", -math.inf) or v > f.get("max", math.inf):
            raise Invalid("must be between %s and %s" % (f.get("min"), f.get("max")))
        return v
    s = str(raw).strip()
    if any(ord(c) < 32 for c in s):
        raise Invalid("contains invalid characters")
    if typ == "host":
        if not HOST_RE.match(s):
            raise Invalid("enter a host name or IP address (letters, digits, . - : only)")
        return s
    if typ == "url":
        u = urlparse(s)
        if u.scheme not in ("http", "https") or not u.netloc or len(s) > 2048 or " " in s:
            raise Invalid("must be a full http:// or https:// address")
        return s
    if typ == "bitrate":
        if not BITRATE_RE.match(s):
            raise Invalid("example: 10M or 500K")
        return s.upper()
    if typ == "secret":
        return MASK if s == MASK else s
    if typ in ("text", "path"):
        if len(s) > (512 if typ == "path" else 128):
            raise Invalid("too long")
        return s
    raise Invalid("unsupported field")


def validate_config(incoming, current):
    """Merge `incoming` into a copy of `current`. Returns (new_cfg, errors)."""
    errors, new = {}, copy.deepcopy(current)
    if not isinstance(incoming, dict):
        return new, {"_": "invalid request"}
    g = incoming.get("global") or {}
    for f in SCHEMA["global"]["fields"]:
        if f["key"] in g:
            try:
                new[f["key"]] = coerce(f, g[f["key"]])
            except Invalid as e:
                errors["global." + f["key"]] = str(e)
    for name, spec in SCHEMA["tests"].items():
        inc = (incoming.get("tests") or {}).get(name)
        if not isinstance(inc, dict):
            continue
        t = new["tests"].setdefault(name, {})
        if "enabled" in inc:
            if isinstance(inc["enabled"], bool):
                t["enabled"] = inc["enabled"]
            else:
                errors[name + ".enabled"] = "must be on or off"
        for f in spec["fields"]:
            if f["key"] in inc:
                try:
                    v = coerce(f, inc[f["key"]])
                    if v == MASK and f["type"] == "secret":
                        continue           # password unchanged
                    t[f["key"]] = v
                except Invalid as e:
                    errors["%s.%s" % (name, f["key"])] = str(e)
        th_in = inc.get("thresholds")
        if isinstance(th_in, dict):
            th = dict(t.get("thresholds", {}))
            for m in spec["thresholds"]:
                k = m["key"]
                if k not in th_in:
                    continue
                raw = th_in[k]
                if raw is None or (isinstance(raw, str) and raw.strip() == ""):
                    th.pop(k, None)        # empty = no verdict rule for this metric
                    continue
                try:
                    v = float(raw)
                    if not math.isfinite(v) or v < 0 or v > 1e6 or isinstance(raw, bool):
                        raise ValueError
                    th[k] = int(v) if v == int(v) else v
                except (TypeError, ValueError):
                    errors["%s.thresholds.%s" % (name, k)] = "must be a number of 0 or more (or empty)"
            t["thresholds"] = th
    return new, errors


def public_config(cfg, interval):
    """Config for the browser: passwords are masked."""
    out = copy.deepcopy(cfg)
    out["interval_seconds"] = interval
    ftp = out.get("tests", {}).get("ftp", {})
    ftp["password"] = MASK if ftp.get("password") else ""
    return out


# --------------------------------------------------------------------------
# Shared state + CSV cache
# --------------------------------------------------------------------------
class State:
    def __init__(self, cfg, interval, demo, config_path):
        self.cfg, self.interval, self.demo, self.config_path = cfg, interval, demo, config_path
        self.lock = threading.RLock()
        self.paused = False
        self.running = False
        self.running_tests = []
        self.force = False
        self.only = None
        self.cycles = 0
        self.last_run = None
        self.next_run = None
        self.wake = threading.Event()


_cache = {}
_cache_lock = threading.Lock()


def cached_csv(path):
    """Read a CSV only when it changed (the page polls every 2 seconds)."""
    try:
        st = os.stat(path)
    except OSError:
        return []
    key = (st.st_mtime_ns, st.st_size)
    with _cache_lock:
        c = _cache.get(path)
        if c and c[0] == key:
            return c[1]
    try:
        rows = dashboard.read_csv(path)
    except Exception:
        return c[1] if c else []
    with _cache_lock:
        _cache[path] = (key, rows)
    return rows


def unit_for(metric):
    for suffix, u in UNITS.items():
        if metric.endswith(suffix):
            return u
    return ""


def build_state(S):
    """Everything the Overview tab needs, as one JSON-friendly dict."""
    with S.lock:
        cfg = copy.deepcopy(S.cfg)
        info = {"interval": S.interval, "paused": S.paused, "running": S.running,
                "running_tests": list(S.running_tests), "cycles": S.cycles,
                "last_run": S.last_run, "next_run": S.next_run, "demo": S.demo}
    out_dir = cfg.get("output_dir", "results")
    verdicts = cached_csv(os.path.join(out_dir, "verdicts.csv"))
    raw = {t: cached_csv(os.path.join(out_dir, t + ".csv")) for t in dashboard.TEST_ORDER}

    ok = sum(1 for v in verdicts if v.get("verdict") == "PASS")
    bad = sum(1 for v in verdicts if v.get("verdict") == "FAIL")
    other = sum(1 for v in verdicts if v.get("verdict") not in ("PASS", "FAIL", "N/A", None))
    kpis = {"measurements": sum(len(r) for r in raw.values()), "pass": ok, "fail": bad, "other": other,
            "rate": round(100 * ok / (ok + bad)) if (ok + bad) else None}

    tests = []
    for t in dashboard.TEST_ORDER:
        tcfg = cfg["tests"].get(t, {})
        enabled = bool(tcfg.get("enabled", True))
        rows = raw[t]
        entry = {"name": t, "label": dashboard.TEST_LABEL[t], "enabled": enabled, "extras": {}, "series": [],
                 "target": "", "error": "", "last_ts": ""}
        if not rows:
            entry["status"] = "WAITING" if enabled else "DISABLED"
            entry["target"] = tcfg.get("url") or tcfg.get("host") or tcfg.get("server") or ""
            tests.append(entry)
            continue
        last = rows[-1]
        status = last.get("status") or "ERROR"
        tv = [v for v in verdicts if v.get("test") == t and v.get("timestamp") == last.get("timestamp")]
        if status != "OK":
            overall = status
        elif any(v.get("verdict") == "FAIL" for v in tv):
            overall = "FAIL"
        elif any(v.get("verdict") == "PASS" for v in tv):
            overall = "PASS"
        else:
            overall = "OK"
        if not enabled:
            overall = "DISABLED"
        for metric, label in dashboard.CHARTS[t]:
            pts = [[r.get("timestamp"), dashboard.num(r.get(metric))] for r in rows
                   if r.get("status") == "OK" and dashboard.num(r.get(metric)) is not None][-HISTORY:]
            thr = None
            for v in reversed(verdicts):
                if v.get("test") == t and v.get("metric") == metric and dashboard.num(v.get("threshold")) is not None:
                    thr = dashboard.num(v["threshold"])
                    break
            entry["series"].append({"metric": metric, "label": label, "unit": unit_for(metric), "threshold": thr,
                                    "lower_better": metric in dashboard.LOWER_IS_BETTER, "points": pts})
        entry.update(status=overall, target=last.get("target", ""), error=last.get("error", "") or "",
                     last_ts=last.get("timestamp", ""),
                     extras={f: last.get(f) for f in EXTRAS[t] if last.get(f) not in (None, "")})
        tests.append(entry)

    feed = [{"ts": v.get("timestamp"), "test": v.get("test"), "metric": v.get("metric"), "value": v.get("value"),
             "threshold": v.get("threshold"), "verdict": v.get("verdict")} for v in reversed(verdicts)][:12]
    return {"server_time": time.time(), **info, "kpis": kpis, "tests": tests, "feed": feed}


def build_verdicts(S, query):
    """Filtered verdict rows + per-test summary for the Verdicts tab."""
    with S.lock:
        out_dir = S.cfg.get("output_dir", "results")
    rows = cached_csv(os.path.join(out_dir, "verdicts.csv"))
    summary = {}
    for v in rows:
        s = summary.setdefault(v.get("test"), {"PASS": 0, "FAIL": 0, "OTHER": 0})
        k = v.get("verdict")
        s["PASS" if k == "PASS" else "FAIL" if k == "FAIL" else "OTHER"] += 1
    test_f = (query.get("test") or [""])[0]
    verd_f = (query.get("verdict") or [""])[0]
    q = (query.get("q") or [""])[0].lower().strip()
    try:
        limit = max(1, min(1000, int((query.get("limit") or ["300"])[0])))
    except ValueError:
        limit = 300
    out, total = [], 0
    for v in reversed(rows):
        if test_f and v.get("test") != test_f:
            continue
        if verd_f and v.get("verdict") != verd_f:
            continue
        if q and q not in " ".join(str(x) for x in v.values()).lower():
            continue
        total += 1
        if len(out) < limit:
            out.append({k: v.get(k) for k in qos_harness.VERDICT_FIELDS})
    return {"rows": out, "matched": total, "all": len(rows), "summary": summary}


def save_config(S):
    """Write config.json (not in demo mode). Returns an error text or ''."""
    if S.demo or not S.config_path:
        return ""
    data = copy.deepcopy(S.cfg)
    data["interval_seconds"] = S.interval
    tmp = S.config_path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, S.config_path)
        return ""
    except OSError as e:
        return str(e)


# --------------------------------------------------------------------------
# Background worker
# --------------------------------------------------------------------------
def worker(S):
    """Run a full set of checks, then wait for the next round (or a button press)."""
    while True:
        with S.lock:
            run = S.force or not S.paused
            only, S.only, S.force = S.only, None, False
            cfg = copy.deepcopy(S.cfg)
            interval = S.interval
        if run:
            enabled = [n for n, t in cfg["tests"].items() if t.get("enabled", True) and (not only or n in only)]
            S.running_tests = enabled
            S.running = True
            try:
                if S.demo and "http" in cfg["tests"]:      # vary the speed so the charts move
                    cfg["tests"]["http"]["rate_limit_mbps"] = random.choice([18, 22, 28, 34, 40, 45])
                qos_harness.run_cycle(cfg, only)
            except Exception as e:                         # keep the loop alive no matter what
                print("Cycle error:", e)
            S.running = False
            S.running_tests = []
            S.cycles += 1
            S.last_run = time.time()
        with S.lock:
            S.next_run = None if S.paused else time.time() + S.interval
            interval = S.interval
        S.wake.wait(timeout=interval)
        S.wake.clear()


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------
def make_handler(S, page):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def _send(self, code, body, ctype="application/json", extra=None):
            if isinstance(body, (dict, list)):
                body = json.dumps(body).encode()
            elif isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self):
            # blocks "DNS rebinding": only answer requests addressed to localhost
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
            return host in ("127.0.0.1", "localhost", "::1")

        def _body_json(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n > 65536:
                raise ValueError("too large")
            return json.loads(self.rfile.read(n) or b"{}") if n else {}

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, "Forbidden", "text/plain")
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path in ("/", "/index.html"):
                return self._send(200, page, "text/html; charset=utf-8")
            if u.path == "/api/data":
                return self._send(200, build_state(S))
            if u.path == "/api/verdicts":
                return self._send(200, build_verdicts(S, q))
            if u.path == "/api/config":
                with S.lock:
                    cfg = public_config(S.cfg, S.interval)
                    where = None if S.demo else S.config_path
                return self._send(200, {"schema": SCHEMA, "config": cfg, "demo": S.demo, "saved_to": where})
            if u.path == "/api/export":
                return self._export((q.get("kind") or ["verdicts"])[0])
            self._send(404, "Not found", "text/plain")

        def _export(self, kind):
            with S.lock:
                out_dir = S.cfg.get("output_dir", "results")
            if kind == "all":
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                    for n in CSV_NAMES:
                        p = os.path.join(out_dir, n + ".csv")
                        if os.path.exists(p):
                            z.write(p, n + ".csv")
                return self._send(200, buf.getvalue(), "application/zip",
                                  {"Content-Disposition": 'attachment; filename="qos_results.zip"'})
            if kind not in CSV_NAMES:
                return self._send(404, "Unknown export", "text/plain")
            p = os.path.join(out_dir, kind + ".csv")
            if not os.path.exists(p):
                return self._send(404, "No data yet", "text/plain")
            with open(p, "rb") as f:
                data = f.read()
            self._send(200, data, "text/csv",
                       {"Content-Disposition": 'attachment; filename="%s.csv"' % kind})

        def do_POST(self):
            if not self._host_ok():
                return self._send(403, "Forbidden", "text/plain")
            # custom header blocks other websites from pressing these buttons
            if self.headers.get("X-Requested-With") != "qos":
                return self._send(403, "Forbidden", "text/plain")
            path = urlparse(self.path).path
            try:
                body = self._body_json()
            except (ValueError, json.JSONDecodeError):
                return self._send(400, {"error": "invalid request body"})

            if path == "/api/run":
                tests = body.get("tests") if isinstance(body, dict) else None
                only = [t for t in (tests or []) if t in qos_harness.TESTS] or None
                with S.lock:
                    S.force, S.only = True, only
                S.wake.set()
                return self._send(200, {"ok": True})
            if path == "/api/pause":
                with S.lock:
                    S.paused = not S.paused
                S.wake.set()
                return self._send(200, {"ok": True, "paused": S.paused})
            if path == "/api/config":
                with S.lock:
                    new, errors = validate_config(body, S.cfg)
                    if errors:
                        return self._send(400, {"ok": False, "errors": errors})
                    S.cfg = new
                    S.interval = int(new.get("interval_seconds", S.interval))
                    warn = save_config(S)
                    resp = {"ok": True, "config": public_config(S.cfg, S.interval), "saved": not S.demo and not warn,
                            "warning": ("Applied, but could not write config.json: " + warn) if warn else ""}
                S.wake.set()
                return self._send(200, resp)
            if path == "/api/reset":
                with S.lock:
                    out_dir = S.cfg.get("output_dir", "results")
                for n in CSV_NAMES:
                    try:
                        os.remove(os.path.join(out_dir, n + ".csv"))
                    except OSError:
                        pass
                with _cache_lock:
                    _cache.clear()
                return self._send(200, {"ok": True})
            self._send(404, {"error": "not found"})

        def log_message(self, *a):
            pass

    return Handler


# --------------------------------------------------------------------------
# Demo mode + main
# --------------------------------------------------------------------------
def demo_config(out_dir):
    import demo
    cfg = fill_defaults({"output_dir": out_dir, "parallel": True, "dashboard": False})
    t = cfg["tests"]
    t["ping"].update(host="127.0.0.1", count=5, tcp_port=demo.PORT,
                     thresholds={"avg_ms": 50, "jitter_ms": 20, "loss_pct": 1})
    t["http"].update(url="http://127.0.0.1:%d/test.bin" % demo.PORT, rate_limit_mbps=40,
                     thresholds={"throughput_mbps": 25})
    # Off by default so the demo needs no internet - switch them on in Settings!
    t["youtube"]["enabled"] = False
    t["iperf"].update(enabled=False, server="127.0.0.1")
    return demo, cfg


def main():
    for stream in (sys.stdout, sys.stderr):   # avoid crashes on old Windows code pages
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="Live QoS monitor")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--interval", type=int, help="seconds between check rounds")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--demo", action="store_true", help="offline demo against a local test server")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    config_path = None
    if args.demo:
        demo_mod, cfg = demo_config("live_demo_results")
        try:
            target = http.server.ThreadingHTTPServer(("127.0.0.1", demo_mod.PORT), demo_mod.Handler)
        except OSError:
            raise SystemExit("Demo test server port %d is busy. Close other copies of this program." % demo_mod.PORT)
        threading.Thread(target=target.serve_forever, daemon=True).start()
        interval = args.interval or 8
        out = cfg["output_dir"]
        if os.path.isdir(out):   # fresh start each demo
            for n in CSV_NAMES:
                try:
                    os.remove(os.path.join(out, n + ".csv"))
                except OSError:
                    pass
    else:
        config_path = os.path.abspath(args.config)
        try:
            with open(config_path, encoding="utf-8") as f:
                cfg = json.load(f)
        except FileNotFoundError:
            cfg = {}
        except json.JSONDecodeError as e:
            raise SystemExit("config.json is not valid JSON: %s" % e)
        fill_defaults(cfg)
        cfg["dashboard"] = False
        interval = args.interval or int(cfg.get("interval_seconds", 30))

    with open(os.path.join(HERE, "live_dashboard.html"), "rb") as f:
        page = f.read()

    S = State(cfg, interval, args.demo, config_path)
    threading.Thread(target=worker, args=(S,), daemon=True).start()

    # Try the requested port first; if Windows/another program blocks it, try the next ones
    server, port = None, args.port
    for candidate in [args.port] + [p for p in range(8080, 8090) if p != args.port] + [5050, 9090, 3000]:
        try:
            server = http.server.ThreadingHTTPServer(("127.0.0.1", candidate), make_handler(S, page))
            port = candidate
            break
        except OSError:
            print("Port %d is not available, trying another..." % candidate)
    if server is None:
        raise SystemExit("Could not find a free port. Try: python live_server.py --port 7000")
    url = "http://127.0.0.1:%d" % port
    print("\nLive monitor running at %s  (checks every %ss, Ctrl+C to stop)\n" % (url, interval))
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
