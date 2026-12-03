# Network Traffic & QoS Test Harness

A small, dependency-free Python tool that measures network quality across common
protocols, logs every result to CSV, and gives a **PASS / FAIL** verdict for each
metric against configurable thresholds. It includes a **live web monitor** where
every setting can be changed from the browser.

## Features

| Area | What it does |
|------|--------------|
| **Ping** | Latency (avg), jitter (std-dev), packet loss. Native flags per OS (Windows `-n`, Linux/macOS `-c`). Falls back to TCP-connect timing if `ping` is missing or ICMP is blocked. |
| **HTTP** | Rate-limited download (target Mbps) to generate a steady load; reports achieved throughput. |
| **FTP** | Rate-limited download and optional upload; credentials from config or `QOS_FTP_USER` / `QOS_FTP_PASS`. |
| **YouTube probe** | Time-boxed download of a Creative-Commons video with `yt-dlp`, resolution capped, files auto-deleted, bitrate reported. |
| **iPerf3** | TCP baseline or UDP at a fixed bitrate (e.g. `-u -b 10M`). |
| **Threshold engine** | Per-metric limits ("verdict rules"); verdicts logged next to raw values. |
| **Scheduling** | One-shot (`--once`) or continuous (`--loop`), with backoff after repeated failures. |
| **Resilient execution** | Timeouts, return codes, stderr captured; error taxonomy `OK / TIMEOUT / NOT_FOUND / ERROR`. |
| **Logging** | `ping.csv`, `http.csv`, `ftp.csv`, `youtube.csv`, `iperf.csv` plus unified `verdicts.csv`. |
| **Live web monitor** | Overview, Verdicts and Settings tabs; auto-updating charts; edit targets and verdict rules in the browser. |

## Files

| File | Purpose |
|------|---------|
| `qos_harness.py` | The test engine (command line) |
| `config.json` | Settings and thresholds |
| `live_server.py` + `live_dashboard.html` | The live web monitor |
| `dashboard.py` | Builds a static `dashboard.html` from the CSV files |
| `demo.py` | Offline demo (local test server) |

## Requirements

* Python 3.8+ (no pip packages needed)
* Optional: `yt-dlp` for the YouTube probe (`pip install yt-dlp`; it is found even if pip's
  Scripts folder is not on PATH), `iperf3` for iPerf tests, `ping` (built in on most systems).

## Quick start

```bash
python live_server.py --demo        # live web monitor, offline demo (recommended for showing)
python live_server.py               # live web monitor with the real tests from config.json
python live_server.py --interval 30 # check every 30 seconds
python demo.py                      # one-off demo that builds a static dashboard
python qos_harness.py --once        # command line, one round
python qos_harness.py --loop --interval 300
```

If port 8000 is blocked on your computer, the server tries other ports automatically
and prints the address to open. Stop it with Ctrl+C.

## Live web monitor

* **Overview** - health banner, pass-rate gauge, one card per test with live trend charts, the
  dashed limit line, "Run this test" buttons and a feed of the latest verdicts. Violations pop up as alerts.
* **Verdicts** - every PASS/FAIL result with filters and search, per-test pass bars, CSV/ZIP export, clear data.
* **Settings** - change targets (hosts, URLs, rate caps, durations), switch tests on/off, edit
  the **verdict rules** (thresholds) and the check interval. Input is validated; changes are saved to
  `config.json` and used from the next check. Use **Save and run this test now** for instant feedback.
  (In `--demo` mode changes apply live but are not written to disk.)

The server only listens on `127.0.0.1` (your own computer).

## Configuration (`config.json`)

* `"enabled": false` switches a test off. Thresholds: `avg_ms`, `jitter_ms`, `loss_pct` must be
  **at or below** the limit; `throughput_mbps`, `dl_mbps`, `ul_mbps`, `bitrate_mbps` must be **at or above**.
* `rate_limit_mbps` caps HTTP/FTP traffic (0 = unlimited).
* `alert_webhook_url`: Teams/Slack incoming webhook for violation alerts.

## CSV schema

`verdicts.csv`: `timestamp, test, target, metric, value, threshold, verdict`

## Running in the background

* **Linux:** `nohup python qos_harness.py --loop --interval 300 &` or a systemd service.
* **Windows:** Task Scheduler -> `python C:\path\qos_harness.py --once`, repeat every N minutes.

`qos_harness.py` exits with code 1 when a threshold is violated, so schedulers can detect failures.

## Troubleshooting

* **Ping shows "used TCP connect timing"** - `ping` is missing or ICMP is blocked by a firewall; the tool measures TCP connect time instead.
* **YouTube probe fails** - YouTube changes often: update with `pip install -U yt-dlp`. Some networks block it.
* **iPerf3 NOT_FOUND** - install iperf3 (iperf.fr) and make sure a reachable iperf3 server is configured.
* **"cannot write ... is it open in Excel?"** - close the CSV; the next run saves normally.

## Security notes

* HTTPS test files are preferred. Settings input is validated (hosts, URLs, paths) before use.
* Do not commit real FTP passwords to Git: keep a private copy of `config.json` or use the environment variables.
