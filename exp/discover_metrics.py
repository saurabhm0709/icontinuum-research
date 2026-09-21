#!/usr/bin/env python3
"""
discover_metrics.py -- find out what Prometheus actually has.

Run this FIRST on Monday, before anything else. Everything downstream
(collector.py, the whole dataset) depends on knowing the real metric
names that sFlow-RT's Prometheus exporter is producing, and those names
are not something you can assume.

Stdlib only -- no pip install needed.

Usage:
    python3 discover_metrics.py --prom http://192.168.56.10:9090
    python3 discover_metrics.py --prom http://... --filter cpu mem
    python3 discover_metrics.py --prom http://... --sample sflow_host_cpu_util
"""

import argparse
import json
import sys
import time
import urllib.parse
import urllib.request


def q(prom, path, params=None):
    url = prom.rstrip("/") + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            payload = json.loads(r.read().decode())
    except Exception as e:
        print(f"ERROR talking to {url}: {e}", file=sys.stderr)
        sys.exit(1)
    if payload.get("status") != "success":
        print(f"ERROR from Prometheus: {payload}", file=sys.stderr)
        sys.exit(1)
    return payload["data"]


def check_clock_skew(prom):
    """Compare Prometheus server time with local time.

    This matters more than it looks. Locust runs on master, Prometheus on
    onos. Every lead-time number in the paper is a subtraction across those
    two clocks. A few seconds of drift silently corrupts the central result.
    """
    local_before = time.time()
    data = q(prom, "/api/v1/query", {"query": "time()"})
    local_after = time.time()
    try:
        res = data["result"]
        # time() is a scalar: [timestamp, "value"], not a list of series.
        prom_time = float(res[0]["value"][1]) if res and isinstance(res[0], dict) else float(res[1])
    except (KeyError, IndexError, ValueError, TypeError):
        print("Could not read Prometheus server time.")
        return None
    local_mid = (local_before + local_after) / 2
    skew = prom_time - local_mid
    print(f"\n=== CLOCK SKEW ===")
    print(f"  Prometheus server time : {prom_time:.3f}")
    print(f"  Local time             : {local_mid:.3f}")
    print(f"  Skew (prom - local)    : {skew:+.3f} s")
    if abs(skew) > 2.0:
        print("  *** WARNING: skew > 2s. Fix NTP/chrony before collecting data. ***")
        print("  *** sudo apt install chrony && sudo systemctl enable --now chrony ***")
    else:
        print("  OK (under 2s).")
    return skew


def list_metrics(prom, filters):
    names = q(prom, "/api/v1/label/__name__/values")
    if filters:
        lowered = [f.lower() for f in filters]
        names = [n for n in names if any(f in n.lower() for f in lowered)]
    print(f"\n=== METRIC NAMES ({len(names)}) ===")
    for n in sorted(names):
        print(f"  {n}")
    return names


def sample_metric(prom, name, limit=12):
    data = q(prom, "/api/v1/query", {"query": name})
    results = data.get("result", [])
    print(f"\n=== SAMPLE: {name} ({len(results)} series) ===")
    if not results:
        print("  (no series -- metric exists in the index but has no current data)")
        return
    for series in results[:limit]:
        labels = {k: v for k, v in series["metric"].items() if k != "__name__"}
        value = series["value"][1]
        print(f"  {json.dumps(labels)} = {value}")
    if len(results) > limit:
        print(f"  ... and {len(results) - limit} more series")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prom", required=True, help="e.g. http://192.168.56.10:9090")
    ap.add_argument("--filter", nargs="*", default=[],
                    help="substrings to filter metric names, e.g. cpu mem util")
    ap.add_argument("--sample", nargs="*", default=[],
                    help="metric names to dump sample series+labels for")
    ap.add_argument("--all", action="store_true",
                    help="dump sample series for every matching metric (verbose)")
    args = ap.parse_args()

    check_clock_skew(args.prom)
    names = list_metrics(args.prom, args.filter)

    targets = list(args.sample)
    if args.all:
        targets = names
    for name in targets:
        sample_metric(args.prom, name)

    print("\n" + "=" * 60)
    print("NEXT: copy the metric names + label keys you want into")
    print("metrics_config.py, then run a 60s smoke test of collector.py.")
    print("=" * 60)


if __name__ == "__main__":
    main()
