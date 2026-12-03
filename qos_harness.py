#!/usr/bin/env python3
"""
Network Traffic & QoS Test Harness
==================================
Measures Ping, HTTP, FTP, YouTube-probe and iPerf3 performance, writes the
results to CSV files and gives a PASS / FAIL / ERROR verdict per metric
based on thresholds defined in config.json.

Only the Python standard library is needed. External tools (ping, iperf3,
yt-dlp) are optional - if one is missing the test is reported as NOT_FOUND
(or falls back to a built-in method) instead of crashing.

Usage:
    python qos_harness.py --once                  # run all enabled tests once
    python qos_harness.py --once --tests ping http
    python qos_harness.py --loop --interval 60    # run forever, every 60 s
    python qos_harness.py --config my_config.json
"""

import argparse
import csv
import ftplib
import json
import os
import platform
import re
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

CHUNK = 64 * 1024  # 64 KB chunks give stable throughput estimates

# Error taxonomy used everywhere
OK, TIMEOUT, NOT_FOUND, ERROR = "OK", "TIMEOUT", "NOT_FOUND", "ERROR"

_csv_lock = threading.Lock()   # several tests may write verdicts.csv at the same time


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def run_cmd(cmd, timeout):
    """Run an external command safely.
    Returns dict(status, rc, stdout, stderr). status is OK/TIMEOUT/NOT_FOUND/ERROR."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
        status = OK if p.returncode == 0 else ERROR
        return {"status": status, "rc": p.returncode, "stdout": p.stdout, "stderr": p.stderr.strip()}
    except subprocess.TimeoutExpired:
        return {"status": TIMEOUT, "rc": -1, "stdout": "", "stderr": "timed out after %ss" % timeout}
    except FileNotFoundError:
        return {"status": NOT_FOUND, "rc": -1, "stdout": "", "stderr": "%s not installed" % cmd[0]}
    except Exception as e:  # noqa
        return {"status": ERROR, "rc": -1, "stdout": "", "stderr": str(e)}


class RateLimiter:
    """Token-bucket style pacing. Call wait(n_bytes) after each chunk; it sleeps
    just enough so the long-run speed stays near target_mbps. Sleeps are capped
    so the program stays responsive. target_mbps <= 0 means unlimited."""

    def __init__(self, target_mbps, max_sleep=0.5):
        try:
            target_mbps = float(target_mbps or 0)
        except (TypeError, ValueError):
            target_mbps = 0
        self.rate = target_mbps * 1_000_000 / 8 if target_mbps > 0 else 0  # bytes/sec
        self.max_sleep = max_sleep
        self.start = time.monotonic()
        self.sent = 0

    def wait(self, n):
        if not self.rate:
            return
        self.sent += n
        expected = self.sent / self.rate           # time this many bytes SHOULD have taken
        ahead = expected - (time.monotonic() - self.start)
        if ahead > 0:
            time.sleep(min(ahead, self.max_sleep))


def mbps(num_bytes, seconds):
    return round((num_bytes * 8) / (seconds * 1_000_000), 3) if seconds > 0 else 0.0


# --------------------------------------------------------------------------
# Tests - each returns a dict: {status, error, <metrics...>, target}
# --------------------------------------------------------------------------
def tcp_ping_fallback(cfg, res):
    """Used when the `ping` binary is missing or ICMP is blocked: time TCP connects to host:port."""
    host, port, count = cfg["host"], int(cfg.get("tcp_port", 80)), int(cfg.get("count", 10))
    times, lost = [], 0
    for _ in range(count):
        t = time.monotonic()
        try:
            with socket.create_connection((host, port), timeout=2):
                times.append((time.monotonic() - t) * 1000)
        except OSError:
            lost += 1
        time.sleep(0.05)
    res = {**res, "method": "tcp-connect-fallback"}
    if not times:
        return {**res, "status": ERROR, "loss_pct": 100.0, "avg_ms": None, "jitter_ms": None,
                "error": "no ping replies and TCP connect to port %d failed" % port}
    return {**res, "status": OK, "loss_pct": round(100 * lost / count, 1),
            "avg_ms": round(statistics.mean(times), 2),
            "jitter_ms": round(statistics.pstdev(times), 2), "error": ""}


def test_ping(cfg):
    host, count = cfg["host"], int(cfg.get("count", 10))
    system = platform.system().lower()
    if system.startswith("win"):
        cmd = ["ping", "-n", str(count), "-w", "2000", host]       # -w = per-reply timeout in ms
    elif system == "darwin":
        cmd = ["ping", "-c", str(count), "-W", "2000", host]       # macOS: ms
    else:
        cmd = ["ping", "-c", str(count), "-W", "2", host]          # Linux: seconds
    r = run_cmd(cmd, cfg.get("timeout", count * 3 + 10))
    res = {"target": host, "method": "ping"}

    if r["status"] == NOT_FOUND:
        fb = tcp_ping_fallback(cfg, res)
        if fb["status"] == OK:
            fb["error"] = "ping tool missing - used TCP connect timing"
        return fb
    if r["status"] == TIMEOUT:
        return {**res, "status": TIMEOUT, "error": r["stderr"]}

    out = r["stdout"]
    # RTT values: Linux/mac "time=12.3 ms", Windows "time=12ms" or "time<1ms"
    times = [float(x) for x in re.findall(r"time[=<]\s*([\d.]+)\s*ms", out)]
    if not times:
        # No replies at all: host down, or ICMP blocked by a firewall (common on company networks)
        fb = tcp_ping_fallback(cfg, res)
        if fb["status"] == OK:
            fb["error"] = "ICMP ping got no replies (blocked?) - used TCP connect timing"
            return fb
        return {**res, "status": OK, "loss_pct": 100.0, "avg_ms": None, "jitter_ms": None,
                "error": "no replies from %s" % host}
    sent = count
    loss = round(100.0 * (sent - len(times)) / sent, 1) if sent else 0.0
    loss_m = re.search(r"([\d.]+)%\s*(?:packet\s*)?loss", out)
    if loss_m:
        loss = float(loss_m.group(1))
    return {**res, "status": OK, "loss_pct": loss, "avg_ms": round(statistics.mean(times), 2),
            "jitter_ms": round(statistics.pstdev(times), 2), "error": ""}


def _opener(url):
    """urllib opener. Skips any system/company proxy for localhost targets."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def test_http(cfg):
    url = cfg["url"]
    max_sec, max_bytes = float(cfg.get("max_seconds", 15)), float(cfg.get("max_mb", 50)) * 1024 * 1024
    limiter = RateLimiter(cfg.get("rate_limit_mbps", 0))
    res = {"target": url, "rate_cap_mbps": cfg.get("rate_limit_mbps", 0)}
    total, t0 = 0, time.monotonic()
    try:
        with _opener(url).open(url, timeout=cfg.get("timeout", 10)) as resp:
            while True:
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                limiter.wait(len(chunk))
                if time.monotonic() - t0 > max_sec or total >= max_bytes:
                    break
        secs = time.monotonic() - t0
        return {**res, "status": OK, "bytes": total, "seconds": round(secs, 2),
                "throughput_mbps": mbps(total, secs), "error": ""}
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.timeout, TimeoutError)):
            return {**res, "status": TIMEOUT, "error": "http timeout"}
        return {**res, "status": ERROR, "error": str(e.reason)}
    except (socket.timeout, TimeoutError):
        return {**res, "status": TIMEOUT, "error": "http timeout"}
    except Exception as e:
        return {**res, "status": ERROR, "error": str(e)}


class _StopTransfer(Exception):
    pass


def _ftp_connect(cfg):
    user = cfg.get("user") or os.environ.get("QOS_FTP_USER", "anonymous")
    pwd = cfg.get("password") or os.environ.get("QOS_FTP_PASS", "anonymous@")
    ftp = ftplib.FTP(timeout=cfg.get("timeout", 15))
    ftp.connect(cfg["host"], int(cfg.get("port", 21)))
    ftp.login(user, pwd)
    return ftp


def test_ftp(cfg):
    """Download (and optionally upload) with rate limiting."""
    res = {"target": "ftp://%s%s" % (cfg["host"], cfg.get("download_path", ""))}
    out = {**res, "rate_cap_mbps": cfg.get("rate_limit_mbps", 0), "error": ""}
    ftp = None
    try:
        ftp = _ftp_connect(cfg)
        # ---- download
        limiter_dl = RateLimiter(cfg.get("rate_limit_mbps", 0))
        max_sec = float(cfg.get("max_seconds", 15))
        total, t0, aborted = 0, time.monotonic(), False

        def on_data(b):
            nonlocal total
            total += len(b)
            limiter_dl.wait(len(b))
            if time.monotonic() - t0 > max_sec:
                raise _StopTransfer()

        try:
            ftp.retrbinary("RETR " + cfg["download_path"], on_data, blocksize=CHUNK)
        except _StopTransfer:
            aborted = True
        secs = time.monotonic() - t0
        out.update(dl_bytes=total, dl_mbps=mbps(total, secs))
        if aborted:              # the control connection is mid-transfer: start a fresh one
            try:
                ftp.close()
            except Exception:
                pass
            ftp = None
        # ---- upload (optional)
        if cfg.get("upload_path"):
            if ftp is None:
                ftp = _ftp_connect(cfg)
            payload = os.urandom(int(cfg.get("upload_kb", 512)) * 1024)
            limiter_ul = RateLimiter(cfg.get("rate_limit_mbps", 0))
            sent, t1 = 0, time.monotonic()

            class Reader:
                def __init__(self):
                    self.pos = 0

                def read(self, n):
                    nonlocal sent
                    b = payload[self.pos:self.pos + n]
                    self.pos += len(b)
                    sent += len(b)
                    limiter_ul.wait(len(b))
                    return b

            ftp.storbinary("STOR " + cfg["upload_path"], Reader(), blocksize=CHUNK)
            out.update(ul_bytes=sent, ul_mbps=mbps(sent, time.monotonic() - t1))
        if ftp is not None:
            try:
                ftp.quit()
            except Exception:
                ftp.close()
        return {**out, "status": OK}
    except (socket.timeout, TimeoutError):
        return {**out, "status": TIMEOUT, "error": "ftp timeout"}
    except Exception as e:
        return {**out, "status": ERROR, "error": str(e)}
    finally:
        if ftp is not None:
            try:
                ftp.close()
            except Exception:
                pass


def _yt_cmd():
    """Find yt-dlp even when pip put it in a folder that is not on PATH (common on Windows)."""
    exe = shutil.which("yt-dlp") or shutil.which("yt-dlp.exe")
    if exe:
        return [exe]
    try:
        import importlib.util
        if importlib.util.find_spec("yt_dlp"):
            return [sys.executable, "-m", "yt_dlp"]     # works no matter what PATH says
    except Exception:
        pass
    return None


def _dir_size(path):
    total = 0
    try:
        for name in os.listdir(path):
            try:
                total += os.path.getsize(os.path.join(path, name))
            except OSError:
                pass
    except OSError:
        pass
    return total


def test_youtube(cfg):
    """Time-boxed YouTube probe: start downloading a Creative-Commons video with yt-dlp
    (resolution capped), measure the speed for `segment_seconds`, stop, then delete
    everything. bitrate_mbps = bytes * 8 / seconds of actual transfer."""
    res = {"target": cfg["url"]}
    base = _yt_cmd()
    if not base:
        return {**res, "status": NOT_FOUND, "error": "yt-dlp not found. Install it with: pip install yt-dlp"}
    dur = max(3, int(cfg.get("segment_seconds", 10)))
    timeout = float(cfg.get("timeout", 60))
    h = int(cfg.get("max_height", 360))
    tmp = tempfile.mkdtemp(prefix="qos_yt_")
    cmd = base + ["-q", "--no-warnings", "--no-playlist", "--socket-timeout", "15",
                  "--max-filesize", "60M",
                  "-f", "best[height<=%d]/bv*[height<=%d]/worst" % (h, h),
                  "-o", os.path.join(tmp, "probe.%(ext)s"), cfg["url"]]
    errf = tempfile.TemporaryFile()
    t0 = time.monotonic()
    start, timed_out = None, False
    try:
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=errf)
        except OSError as e:
            return {**res, "status": ERROR, "error": str(e)}
        try:
            while p.poll() is None:
                t = time.monotonic()
                if start is None:
                    if _dir_size(tmp) > 0:
                        start = t                      # first bytes arrived: start the stopwatch
                elif t - start >= dur:
                    break
                if t - t0 > timeout:
                    timed_out = True
                    break
                time.sleep(0.2)
        finally:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
        end = time.monotonic()
        size = _dir_size(tmp)
        errf.seek(0)
        err = errf.read().decode("utf-8", "replace").strip()
    finally:
        errf.close()
        shutil.rmtree(tmp, ignore_errors=True)            # auto-delete the downloaded data

    if start is None or size == 0:
        lines = [ln for ln in err.splitlines() if ln.startswith("ERROR")]
        msg = (lines[-1] if lines else err[-250:]) or "no data received"
        if timed_out:
            return {**res, "status": TIMEOUT, "error": "no data within %ss. %s" % (int(timeout), msg)[:300]}
        return {**res, "status": ERROR, "error": msg[:300]}
    secs = max(end - start, 0.1)
    return {**res, "status": OK, "bytes": size, "seconds": round(secs, 2),
            "bitrate_mbps": mbps(size, secs), "error": ""}


def test_iperf(cfg):
    res = {"target": cfg["server"], "protocol": "UDP" if cfg.get("udp") else "TCP"}
    duration = int(cfg.get("duration", 5))
    cmd = ["iperf3", "-c", cfg["server"], "-p", str(cfg.get("port", 5201)), "-t", str(duration), "-J"]
    if cfg.get("udp"):
        cmd += ["-u", "-b", str(cfg.get("udp_bitrate", "10M"))]
    r = run_cmd(cmd, duration + 20)
    if r["status"] == NOT_FOUND:
        return {**res, "status": NOT_FOUND,
                "error": "iperf3 not installed (download from iperf.fr and add it to PATH)"}
    if r["status"] != OK:
        detail = r["stderr"][-200:] or r["stdout"][-200:]
        try:   # iperf3 -J reports errors inside the JSON
            detail = json.loads(r["stdout"]).get("error", detail)
        except Exception:
            pass
        return {**res, "status": r["status"], "error": str(detail)[-250:]}
    try:
        end = json.loads(r["stdout"])["end"]
        if cfg.get("udp"):
            s = end["sum"]
            return {**res, "status": OK, "throughput_mbps": round(s["bits_per_second"] / 1e6, 3),
                    "loss_pct": round(s.get("lost_percent", 0), 3),
                    "jitter_ms": round(s.get("jitter_ms", 0), 3), "error": ""}
        s = end["sum_received"]
        return {**res, "status": OK, "throughput_mbps": round(s["bits_per_second"] / 1e6, 3),
                "retransmits": end.get("sum_sent", {}).get("retransmits", ""), "error": ""}
    except Exception as e:
        return {**res, "status": ERROR, "error": "bad iperf output: %s" % e}


TESTS = {"ping": test_ping, "http": test_http, "ftp": test_ftp,
         "youtube": test_youtube, "iperf": test_iperf}


# --------------------------------------------------------------------------
# Threshold engine
# --------------------------------------------------------------------------
# metric -> rule: "max" means value must be <= limit, "min" means value must be >= limit
RULES = {
    "avg_ms": "max", "jitter_ms": "max", "loss_pct": "max",
    "throughput_mbps": "min", "dl_mbps": "min", "ul_mbps": "min", "bitrate_mbps": "min",
}


def evaluate(test, result, thresholds):
    """Returns list of (metric, value, limit, verdict) for every threshold set for this test."""
    rows = []
    for metric, limit in thresholds.items():
        if metric.startswith("_"):
            continue
        if result["status"] != OK:
            rows.append((metric, "", limit, result["status"]))
            continue
        val = result.get(metric)
        if val is None or val == "":
            total_loss = result.get("loss_pct") == 100.0 and metric in ("avg_ms", "jitter_ms")
            rows.append((metric, "", limit, "FAIL" if total_loss else "N/A"))
            continue
        good = val <= limit if RULES.get(metric, "max") == "max" else val >= limit
        rows.append((metric, val, limit, "PASS" if good else "FAIL"))
    return rows


# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------
RAW_FIELDS = {
    "ping": ["timestamp", "target", "method", "status", "loss_pct", "avg_ms", "jitter_ms", "error"],
    "http": ["timestamp", "target", "status", "rate_cap_mbps", "bytes", "seconds", "throughput_mbps", "error"],
    "ftp": ["timestamp", "target", "status", "rate_cap_mbps", "dl_bytes", "dl_mbps", "ul_bytes", "ul_mbps", "error"],
    "youtube": ["timestamp", "target", "status", "bytes", "seconds", "bitrate_mbps", "error"],
    "iperf": ["timestamp", "target", "status", "protocol", "throughput_mbps", "loss_pct", "jitter_ms", "retransmits", "error"],
}
VERDICT_FIELDS = ["timestamp", "test", "target", "metric", "value", "threshold", "verdict"]


def append_csv(path, fields, row):
    with _csv_lock:
        try:
            new = not os.path.exists(path)
            with open(path, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
                if new:
                    w.writeheader()
                w.writerow(row)
        except PermissionError:
            print("  (cannot write %s - is it open in Excel? close it and the next run will save)" % path)
        except OSError as e:
            print("  (cannot write %s: %s)" % (path, e))


def send_alert(url, text):
    """Optional webhook (Teams / Slack / generic). Never lets an alert failure break the run."""
    if not url:
        return
    try:
        req = urllib.request.Request(url, data=json.dumps({"text": text}).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:
        print("  (alert webhook failed: %s)" % e)


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------
def run_one(name, test_cfg, out_dir):
    ts = now()
    try:
        result = TESTS[name](test_cfg)
    except Exception as e:  # last-resort safety net
        result = {"status": ERROR, "target": "", "error": "unhandled: %s" % e}
    result["timestamp"] = ts
    append_csv(os.path.join(out_dir, name + ".csv"), RAW_FIELDS[name], result)
    verdicts = evaluate(name, result, test_cfg.get("thresholds", {}))
    for metric, val, limit, verdict in verdicts:
        append_csv(os.path.join(out_dir, "verdicts.csv"), VERDICT_FIELDS, {
            "timestamp": ts, "test": name, "target": result.get("target", ""),
            "metric": metric, "value": val, "threshold": limit, "verdict": verdict})
    return name, result, verdicts


def run_cycle(cfg, only=None):
    out_dir = cfg.get("output_dir", "results")
    os.makedirs(out_dir, exist_ok=True)
    jobs = []
    for name, tcfg in cfg["tests"].items():
        if name not in TESTS:
            continue
        if not tcfg.get("enabled", True) or (only and name not in only):
            continue
        jobs.append((name, tcfg))
    workers = len(jobs) if cfg.get("parallel") and jobs else 1
    with ThreadPoolExecutor(max_workers=max(workers, 1)) as ex:
        outcomes = list(ex.map(lambda j: run_one(j[0], j[1], out_dir), jobs))

    print("\n=== QoS run @ %s ===" % now())
    failures = []
    for name, result, verdicts in outcomes:
        print("[%s] %s  status=%s %s" % (name.upper(), result.get("target", ""), result["status"],
                                           ("- " + str(result["error"])) if result.get("error") else ""))
        for metric, val, limit, verdict in verdicts:
            print("     %-16s value=%-10s threshold=%-8s -> %s" % (metric, val, limit, verdict))
            if verdict in ("FAIL", TIMEOUT, ERROR):
                failures.append("%s/%s=%s (limit %s) %s" % (name, metric, val, limit, verdict))
    passed = sum(1 for _, _, vs in outcomes for v in vs if v[3] == "PASS")
    total = sum(len(vs) for _, _, vs in outcomes)
    print("--- Summary: %d/%d checks passed, %d problem(s) ---" % (passed, total, len(failures)))
    if failures:
        send_alert(cfg.get("alert_webhook_url"), "QoS threshold violations:\n" + "\n".join(failures))
    # Refresh the static HTML dashboard after every run (set "dashboard": false to disable)
    if cfg.get("dashboard", True):
        try:
            import dashboard
            path = dashboard.build(out_dir, refresh=cfg.get("dashboard_refresh_seconds", 0))
            print("Dashboard updated: %s" % os.path.abspath(path))
        except Exception as e:  # never let the dashboard break a measurement run
            print("  (dashboard not updated: %s)" % e)
    return bool(failures)


def main():
    for stream in (sys.stdout, sys.stderr):   # avoid crashes on old Windows code pages
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="Network Traffic & QoS test harness")
    ap.add_argument("--config", default="config.json")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="run one cycle and exit (default)")
    mode.add_argument("--loop", action="store_true", help="run continuously")
    ap.add_argument("--interval", type=int, help="seconds between cycles (loop mode)")
    ap.add_argument("--tests", nargs="+", choices=list(TESTS), help="run only these tests")
    args = ap.parse_args()

    with open(args.config, encoding="utf-8") as f:
        cfg = json.load(f)

    if not args.loop:
        has_problem = run_cycle(cfg, args.tests)
        sys.exit(1 if has_problem else 0)

    interval = args.interval or cfg.get("interval_seconds", 60)
    bad_streak = 0
    print("Looping every %ss. Press Ctrl+C to stop." % interval)
    try:
        while True:
            problem = run_cycle(cfg, args.tests)
            bad_streak = bad_streak + 1 if problem else 0
            # simple backoff: wait longer after repeated problems (max 5x)
            sleep_for = interval * min(1 + bad_streak // 3, 5)
            print("Sleeping %ss..." % sleep_for)
            time.sleep(sleep_for)
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
