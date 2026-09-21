#!/usr/bin/env python3
"""
collector.py -- sample system state on a fixed 5s grid into one CSV.

Design notes that matter for the paper:

* Fixed monotonic grid, not sleep(interval). Naive sleeping accumulates
  drift, and after an hour your samples no longer line up with anything.
* Header is locked after a warmup poll. Series can appear and disappear
  (a pod restarts, an interface goes quiet); a CSV whose columns change
  mid-file is unparseable. New columns after warmup are logged and dropped,
  missing ones are written blank.
* Clock skew against Prometheus is measured at startup and recorded, since
  every lead-time number depends on it.
* Node CPU/mem for master and worker1 is logged alongside app metrics, so
  a run contaminated by host memory pressure can be detected and discarded
  rather than silently poisoning the training set.

Stdlib only (plus kubectl on PATH if the kubectl sources are enabled).

Usage:
    python3 collector.py --out metrics.csv
    python3 collector.py --out metrics.csv --duration 1260
    python3 collector.py --smoke          # 60s sanity check, prints columns
"""

import argparse
import csv
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request

_STOP = False


def _handle_stop(signum, frame):
    global _STOP
    _STOP = True


signal.signal(signal.SIGINT, _handle_stop)
signal.signal(signal.SIGTERM, _handle_stop)


def load_config(path):
    spec = importlib.util.spec_from_file_location("metrics_config", path)
    if spec is None or spec.loader is None:
        sys.exit(f"ERROR: cannot load config at {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def sanitize(value):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(value))


# --------------------------------------------------------------------------
# Prometheus
# --------------------------------------------------------------------------

def prom_query(prom_url, expr, timeout):
    url = prom_url.rstrip("/") + "/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    with urllib.request.urlopen(url, timeout=timeout) as r:
        payload = json.loads(r.read().decode())
    if payload.get("status") != "success":
        raise RuntimeError(str(payload)[:200])
    return payload["data"].get("result", [])


def sample_prometheus(cfg):
    """Return {column_name: value}. Never raises -- a failed query yields no
    columns for that tick, which shows up as blanks and is itself a signal."""
    out = {}
    for entry in cfg.PROM_QUERIES:
        name, expr, label = entry["name"], entry["expr"], entry.get("label")
        try:
            results = prom_query(cfg.PROM_URL, expr, cfg.QUERY_TIMEOUT_S)
        except Exception as e:
            out[f"{name}__ERROR"] = str(e)[:60]
            continue
        for series in results:
            try:
                value = series["value"][1]
            except (KeyError, IndexError):
                continue
            if label:
                raw = series.get("metric", {}).get(label, "unknown")
                # sFlow agents identify themselves by IP (e.g. 192.168.56.234),
                # which makes for unreadable columns. Map to node names.
                raw = getattr(cfg, "LABEL_ALIASES", {}).get(str(raw), raw)
                out[f"{name}__{sanitize(raw)}"] = value
            else:
                out[name] = value
    return out


# --------------------------------------------------------------------------
# kubectl
# --------------------------------------------------------------------------

def _kubectl(args, timeout=8):
    res = subprocess.run(["kubectl"] + args, capture_output=True,
                         text=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip()[:120])
    return res.stdout


def _cpu_to_millicores(text):
    text = text.strip()
    if text.endswith("m"):
        return float(text[:-1])
    if text.endswith("n"):
        return float(text[:-1]) / 1e6
    return float(text) * 1000.0


def _mem_to_mib(text):
    text = text.strip()
    units = {"Ki": 1 / 1024, "Mi": 1, "Gi": 1024, "Ti": 1024 * 1024}
    for suffix, factor in units.items():
        if text.endswith(suffix):
            return float(text[: -len(suffix)]) * factor
    return float(re.sub(r"[^0-9.]", "", text) or 0) / (1024 * 1024)


def sample_kubectl_top(cfg):
    out = {}
    try:
        for line in _kubectl(["top", "pods", "-n", cfg.KUBECTL_NAMESPACE,
                              "--no-headers"]).splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            pod, cpu, mem = parts[0], parts[1], parts[2]
            prefixes = getattr(cfg, "POD_PREFIXES", [])
            if prefixes and not any(pod.startswith(p) for p in prefixes):
                continue
            # Group by deployment prefix rather than full pod name: pod names
            # contain a random suffix that changes on every restart, so
            # per-pod-name columns would differ between runs and be useless
            # for cross-run comparison.
            key = pod.rsplit("-", 2)[0] if pod.count("-") >= 2 else pod
            out[f"pod_cpu_m__{sanitize(key)}"] = round(
                out.get(f"pod_cpu_m__{sanitize(key)}", 0) + _cpu_to_millicores(cpu), 2)
            out[f"pod_mem_mib__{sanitize(key)}"] = round(
                out.get(f"pod_mem_mib__{sanitize(key)}", 0) + _mem_to_mib(mem), 2)
    except Exception as e:
        out["pod_top__ERROR"] = str(e)[:60]

    try:
        for line in _kubectl(["top", "nodes", "--no-headers"]).splitlines():
            parts = line.split()
            if len(parts) < 5:
                continue
            node, cpu, cpu_pct, mem, mem_pct = parts[0], parts[1], parts[2], parts[3], parts[4]
            n = sanitize(node)
            out[f"node_cpu_m__{n}"] = round(_cpu_to_millicores(cpu), 2)
            out[f"node_cpu_pct__{n}"] = cpu_pct.rstrip("%")
            out[f"node_mem_mib__{n}"] = round(_mem_to_mib(mem), 2)
            out[f"node_mem_pct__{n}"] = mem_pct.rstrip("%")
    except Exception as e:
        out["node_top__ERROR"] = str(e)[:60]
    return out


def sample_replicas(cfg):
    out = {}
    try:
        raw = _kubectl(["get", "deploy", "-n", cfg.KUBECTL_NAMESPACE, "-o", "json"])
        for item in json.loads(raw).get("items", []):
            name = item["metadata"]["name"]
            wanted = getattr(cfg, "DEPLOYMENTS", [])
            if wanted and name not in wanted:
                continue
            status = item.get("status", {})
            spec = item.get("spec", {})
            n = sanitize(name)
            out[f"replicas_desired__{n}"] = spec.get("replicas", "")
            out[f"replicas_ready__{n}"] = status.get("readyReplicas", 0) or 0
    except Exception as e:
        out["replicas__ERROR"] = str(e)[:60]
    return out


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------

def sample_all(cfg):
    row = {}
    row.update(sample_prometheus(cfg))
    if getattr(cfg, "ENABLE_KUBECTL_TOP", False):
        row.update(sample_kubectl_top(cfg))
    if getattr(cfg, "ENABLE_KUBECTL_REPLICAS", False):
        row.update(sample_replicas(cfg))
    return row


def measure_skew(cfg):
    try:
        before = time.time()
        result = prom_query(cfg.PROM_URL, "time()", cfg.QUERY_TIMEOUT_S)
        after = time.time()
        # time() is a SCALAR query: Prometheus returns [timestamp, "value"],
        # not a list of series. Reading it as a vector silently failed on
        # every run until Sept 21, so skew was never actually measured.
        if result and isinstance(result[0], dict):
            prom_time = float(result[0]["value"][1])      # vector form
        else:
            prom_time = float(result[1])                  # scalar form
        return prom_time - (before + after) / 2
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "metrics_config.py"))
    ap.add_argument("--out", default="metrics.csv")
    ap.add_argument("--duration", type=float, default=0,
                    help="seconds; 0 = run until killed")
    ap.add_argument("--smoke", action="store_true",
                    help="60s run, prints the discovered columns and exits")
    args = ap.parse_args()

    cfg = load_config(args.config)
    duration = 60 if args.smoke else args.duration
    out_path = "smoke_metrics.csv" if args.smoke else args.out

    skew = measure_skew(cfg)
    if skew is None:
        print("WARNING: could not measure clock skew against Prometheus.")
    else:
        print(f"Clock skew (prom - local): {skew:+.3f}s"
              + ("   *** > 2s, FIX NTP ***" if abs(skew) > 2 else ""))

    print(f"Warmup poll to discover columns (interval {cfg.INTERVAL_S}s)...")
    warmup = sample_all(cfg)
    if not warmup:
        sys.exit("ERROR: warmup poll returned nothing. Check PROM_URL and "
                 "that metrics_config.py has real metric names in it.")

    errors = [k for k in warmup if k.endswith("__ERROR")]
    if errors:
        print("\n  *** Some sources failed on warmup: ***")
        for k in errors:
            print(f"      {k}: {warmup[k]}")
        print("  *** Fix these before a real run -- blank columns now mean")
        print("  *** missing data you cannot recover later. ***\n")

    columns = ["ts", "skew_s"] + sorted(k for k in warmup if not k.endswith("__ERROR"))
    print(f"Locked {len(columns) - 2} metric columns:")
    for c in columns[2:]:
        print(f"  {c}")

    fh = open(out_path, "w", newline="", buffering=1)
    writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()

    start = time.monotonic()
    tick = 0
    unseen_warned = set()
    print(f"\nCollecting to {out_path}. Ctrl-C to stop.")

    while not _STOP:
        target = start + tick * cfg.INTERVAL_S
        now = time.monotonic()
        if target > now:
            time.sleep(min(target - now, 1.0))
            if time.monotonic() < target:
                continue
        if duration and (time.monotonic() - start) > duration:
            break

        row = sample_all(cfg)
        new_keys = set(row) - set(columns) - unseen_warned
        for k in new_keys:
            if not k.endswith("__ERROR"):
                print(f"  note: column appeared after warmup, dropping: {k}")
            unseen_warned.add(k)

        row["ts"] = f"{time.time():.3f}"
        row["skew_s"] = f"{skew:.3f}" if skew is not None else ""
        writer.writerow(row)
        tick += 1
        if tick % 60 == 0:
            print(f"  ... {tick} samples ({tick * cfg.INTERVAL_S / 60:.1f} min)")

    fh.close()
    print(f"\nStopped. Wrote {tick} samples to {out_path}.")
    if args.smoke:
        print("\nSmoke test done. If columns above look right and none are")
        print("blank, the collector is ready for a real run.")


if __name__ == "__main__":
    main()
