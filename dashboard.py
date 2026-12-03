#!/usr/bin/env python3
"""
QoS Dashboard Generator
=======================
Reads the CSV files written by qos_harness.py and builds ONE self-contained
HTML page (dashboard.html) with summary tiles, trend charts and a verdict table.
No internet and no extra packages needed - just open the HTML in any browser.

Usage:
    python dashboard.py                    # reads ./results  -> results/dashboard.html
    python dashboard.py demo_results       # reads ./demo_results
    python dashboard.py results --open     # also opens it in the browser
"""

import csv
import html
import os
import sys
import webbrowser
from datetime import datetime

TEST_ORDER = ["ping", "http", "ftp", "youtube", "iperf"]
TEST_LABEL = {"ping": "Ping", "http": "HTTP download", "ftp": "FTP", "youtube": "YouTube probe", "iperf": "iPerf3"}
CHARTS = {
    "ping": [("avg_ms", "Latency (ms)"), ("jitter_ms", "Jitter (ms)")],
    "http": [("throughput_mbps", "Throughput (Mbps)")],
    "ftp": [("dl_mbps", "Download (Mbps)"), ("ul_mbps", "Upload (Mbps)")],
    "youtube": [("bitrate_mbps", "Bitrate (Mbps)")],
    "iperf": [("throughput_mbps", "Throughput (Mbps)")],
}
LOWER_IS_BETTER = {"avg_ms", "jitter_ms", "loss_pct"}   # everything else: higher is better
SUMMARY_FIELDS = {
    "ping": ["avg_ms", "jitter_ms", "loss_pct"], "http": ["throughput_mbps", "rate_cap_mbps"],
    "ftp": ["dl_mbps", "ul_mbps"], "youtube": ["bitrate_mbps"], "iperf": ["throughput_mbps", "loss_pct"],
}
BADGE_CLASS = {"PASS": "pass", "OK": "pass", "FAIL": "fail", "TIMEOUT": "warn", "ERROR": "warn",
               "NOT_FOUND": "mute", "N/A": "mute"}


def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def fmt(v):
    n = num(v)
    if n is None:
        return html.escape(str(v)) if v not in (None, "") else "-"
    return ("%.2f" % n).rstrip("0").rstrip(".") if n != int(n) else str(int(n))


def badge(text):
    t = html.escape(str(text))
    return '<span class="badge %s">%s</span>' % (BADGE_CLASS.get(str(text), "mute"), t)


def line_chart(points, threshold, metric):
    """points: list of (timestamp_str, value). Returns inline SVG markup."""
    if not points:
        return '<div class="empty">No data yet</div>'
    W, H, ml, mr, mt, mb = 480, 180, 46, 14, 14, 28
    vals = [v for _, v in points]
    top = max(vals + ([threshold] if threshold is not None else []))
    top = top * 1.15 if top > 0 else 1.0
    pw, ph = W - ml - mr, H - mt - mb
    n = len(points)

    def X(i):
        return ml + pw / 2 if n == 1 else ml + i * pw / (n - 1)

    def Y(v):
        return mt + ph * (1 - v / top)

    out = ['<svg viewBox="0 0 %d %d" role="img" aria-label="Trend chart">' % (W, H)]
    for frac in (0, 0.5, 1):
        y = Y(top * frac)
        out.append('<line x1="%d" x2="%d" y1="%.1f" y2="%.1f" class="grid"/>' % (ml, W - mr, y, y))
        out.append('<text x="%d" y="%.1f" class="ax" text-anchor="end">%s</text>' % (ml - 6, y + 4, fmt(round(top * frac, 2))))
    if threshold is not None:
        y = Y(threshold)
        out.append('<line x1="%d" x2="%d" y1="%.1f" y2="%.1f" class="limit"/>' % (ml, W - mr, y, y))
        out.append('<text x="%d" y="%.1f" class="lim" text-anchor="end">limit %s</text>' % (W - mr, y - 4, fmt(threshold)))
    if n > 1:
        pts = " ".join("%.1f,%.1f" % (X(i), Y(v)) for i, (_, v) in enumerate(points))
        out.append('<polyline points="%s" class="ln"/>' % pts)
    for i, (ts, v) in enumerate(points):
        cls = "dot"
        if threshold is not None:
            ok = v <= threshold if metric in LOWER_IS_BETTER else v >= threshold
            cls = "dot ok" if ok else "dot bad"
        out.append('<circle cx="%.1f" cy="%.1f" r="4" class="%s"><title>%s : %s</title></circle>'
                   % (X(i), Y(v), cls, html.escape(ts), fmt(v)))
    t0, t1 = points[0][0][-8:], points[-1][0][-8:]
    out.append('<text x="%d" y="%d" class="ax">%s</text>' % (ml, H - 8, html.escape(t0)))
    if n > 1:
        out.append('<text x="%d" y="%d" class="ax" text-anchor="end">%s</text>' % (W - mr, H - 8, html.escape(t1)))
    out.append("</svg>")
    return "".join(out)


CSS = """
:root{--bg:#f5f6f8;--card:#fff;--text:#1d2330;--muted:#667085;--line:#2b6cb0;--border:#e3e6eb;
--pass:#1a7f4b;--pass-bg:#e3f5ea;--fail:#c0262d;--fail-bg:#fde8e9;--warn:#9a6700;--warn-bg:#fff3d6;
--mute:#5b6472;--mute-bg:#eceff3;--grid:#e6e9ee;}
@media (prefers-color-scheme:dark){:root{--bg:#10141b;--card:#181e28;--text:#e7eaf0;--muted:#98a2b3;--line:#6aa9f0;
--border:#2a3240;--pass:#4cc38a;--pass-bg:#173326;--fail:#ff7b81;--fail-bg:#3b1a1d;--warn:#f0b84a;--warn-bg:#3a2e12;
--mute:#aab2c0;--mute-bg:#242b37;--grid:#2a3240;}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font-family:system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;line-height:1.4}
.wrap{max-width:1180px;margin:0 auto;padding:20px 16px 40px}
header{display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px;align-items:baseline;margin-bottom:16px}
h1{font-size:22px;margin:0}h2{font-size:16px;margin:28px 0 10px}
.sub{color:var(--muted);font-size:13px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.kpi,.card{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:14px}
.kpi .v{font-size:28px;font-weight:650}.kpi .l{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.04em}
.kpi.p .v{color:var(--pass)}.kpi.f .v{color:var(--fail)}.kpi.w .v{color:var(--warn)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:14px}
.card h3{margin:0;font-size:15px;display:flex;justify-content:space-between;align-items:center;gap:8px}
.target{color:var(--muted);font-size:12px;word-break:break-all;margin:2px 0 8px}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 4px}
.chip{background:var(--mute-bg);border-radius:6px;padding:3px 8px;font-size:12px}
.chip b{font-weight:650}
.ctitle{font-size:12px;color:var(--muted);margin:10px 0 2px}
svg{width:100%;height:auto;display:block}
.grid line.grid,svg .grid{stroke:var(--grid);stroke-width:1}
svg .ax{fill:var(--muted);font-size:11px}svg .lim{fill:var(--fail);font-size:11px}
svg .limit{stroke:var(--fail);stroke-width:1.2;stroke-dasharray:5 4}
svg .ln{fill:none;stroke:var(--line);stroke-width:2}
svg .dot{fill:var(--line)}svg .dot.ok{fill:var(--pass)}svg .dot.bad{fill:var(--fail)}
.err{font-size:12px;color:var(--warn);margin-top:6px}.empty{color:var(--muted);font-size:13px;padding:14px 0}
.badge{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600}
.badge.pass{background:var(--pass-bg);color:var(--pass)}.badge.fail{background:var(--fail-bg);color:var(--fail)}
.badge.warn{background:var(--warn-bg);color:var(--warn)}.badge.mute{background:var(--mute-bg);color:var(--mute)}
.tablewrap{overflow-x:auto;background:var(--card);border:1px solid var(--border);border-radius:10px}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{text-align:left;padding:8px 12px;border-bottom:1px solid var(--border);white-space:nowrap}
th{color:var(--muted);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.03em}
tr:last-child td{border-bottom:none}.legend{font-size:12px;color:var(--muted);margin-top:8px}
@media (max-width:420px){.grid{grid-template-columns:1fr}}
"""


def build(out_dir="results", refresh=0, title="Network Traffic & QoS Dashboard"):
    verdicts = read_csv(os.path.join(out_dir, "verdicts.csv"))
    raw = {t: read_csv(os.path.join(out_dir, t + ".csv")) for t in TEST_ORDER}

    counts = {"PASS": 0, "FAIL": 0}
    other = 0
    for v in verdicts:
        if v["verdict"] in counts:
            counts[v["verdict"]] += 1
        elif v["verdict"] != "N/A":
            other += 1
    judged = counts["PASS"] + counts["FAIL"]
    rate = ("%d%%" % round(100 * counts["PASS"] / judged)) if judged else "-"
    measurements = sum(len(r) for r in raw.values())
    last_ts = max([r[-1]["timestamp"] for r in raw.values() if r] or ["-"])

    p = []
    p.append("<!doctype html><html lang='en'><head><meta charset='utf-8'>")
    p.append("<meta name='viewport' content='width=device-width,initial-scale=1'>")
    if refresh:
        p.append("<meta http-equiv='refresh' content='%d'>" % refresh)
    p.append("<title>%s</title><style>%s</style></head><body><div class='wrap'>" % (html.escape(title), CSS))
    p.append("<header><h1>%s</h1><div class='sub'>Last measurement: %s &middot; Source: %s &middot; Generated %s</div></header>"
             % (html.escape(title), html.escape(last_ts), html.escape(out_dir), datetime.now().strftime("%Y-%m-%d %H:%M:%S")))

    if not verdicts and not measurements:
        p.append("<div class='card'>No results found in <b>%s</b>. Run <code>python qos_harness.py --once</code> "
                 "or <code>python demo.py</code> first.</div></div></body></html>" % html.escape(out_dir))
    else:
        p.append("<div class='kpis'>")
        for cls, val, lab in [("", measurements, "Measurements logged"), ("", rate, "Pass rate"),
                              ("p", counts["PASS"], "Checks passed"), ("f", counts["FAIL"], "Threshold violations"),
                              ("w", other, "Errors / tool missing")]:
            p.append("<div class='kpi %s'><div class='v'>%s</div><div class='l'>%s</div></div>" % (cls, val, lab))
        p.append("</div>")

        p.append("<h2>Test results</h2><div class='grid'>")
        for t in TEST_ORDER:
            rows = raw[t]
            if not rows:
                continue
            last = rows[-1]
            tv = [v for v in verdicts if v["test"] == t and v["timestamp"] == last["timestamp"]]
            if last["status"] != "OK":
                overall = last["status"]
            elif any(v["verdict"] == "FAIL" for v in tv):
                overall = "FAIL"
            elif any(v["verdict"] == "PASS" for v in tv):
                overall = "PASS"
            else:
                overall = "OK"
            p.append("<div class='card'><h3>%s %s</h3><div class='target'>%s</div>"
                     % (TEST_LABEL[t], badge(overall), html.escape(last.get("target", ""))))
            chips = "".join("<span class='chip'>%s <b>%s</b></span>" % (html.escape(f), fmt(last.get(f)))
                            for f in SUMMARY_FIELDS[t] if last.get(f) not in (None, ""))
            if chips:
                p.append("<div class='chips'>%s</div>" % chips)
            if last.get("error"):
                p.append("<div class='err'>%s</div>" % html.escape(last["error"]))
            for metric, label in CHARTS[t]:
                pts = [(r["timestamp"], num(r.get(metric))) for r in rows
                       if r["status"] == "OK" and num(r.get(metric)) is not None]
                thr = None
                for v in reversed(verdicts):
                    if v["test"] == t and v["metric"] == metric and num(v["threshold"]) is not None:
                        thr = num(v["threshold"])
                        break
                if pts or thr is not None:
                    p.append("<div class='ctitle'>%s</div>%s" % (html.escape(label), line_chart(pts, thr, metric)))
            p.append("</div>")
        p.append("</div>")
        p.append("<div class='legend'>Green dot = within threshold &middot; Red dot = violation &middot; "
                 "Dashed red line = configured limit</div>")

        p.append("<h2>Latest verdicts</h2><div class='tablewrap'><table><thead><tr>"
                 "<th>Time</th><th>Test</th><th>Target</th><th>Metric</th><th>Value</th><th>Threshold</th><th>Verdict</th>"
                 "</tr></thead><tbody>")
        for v in list(reversed(verdicts))[:40]:
            p.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                html.escape(v["timestamp"]), html.escape(v["test"]), html.escape(v["target"]),
                html.escape(v["metric"]), fmt(v["value"]), fmt(v["threshold"]), badge(v["verdict"])))
        p.append("</tbody></table></div></div></body></html>")

    path = os.path.join(out_dir, "dashboard.html")
    os.makedirs(out_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("".join(p))
    return path


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    folder = args[0] if args else "results"
    out = build(folder)
    print("Dashboard written to", os.path.abspath(out))
    if "--open" in sys.argv:
        webbrowser.open("file://" + os.path.abspath(out))
