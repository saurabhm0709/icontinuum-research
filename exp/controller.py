#!/usr/bin/env python3
"""
controller.py -- Phase 2 closed-loop scaling controller (reactive OR proactive).

Watches the live per-request log that Locust writes (requests.csv), maintains
EMA_RT exactly as analyze.py does (alpha = 0.02 over successful requests in
completion order), samples it on a 5 s grid, and scales the chain ONCE when
its trigger fires:

  reactive  -- fire when EMA_RT exceeds the deadline (IntentContinuum-style).
  proactive -- fire when EMA_RT, or any point of the forecast over the next
               H seconds, exceeds the deadline.

The two modes are the same program: same loop, same signal, same action. The
only difference is where the trigger looks. Forecasters are IMPORTED from
replay.py, so the model selected on Phase 1 is exactly the code that runs
here -- no reimplementation, no drift between selection and test.

Action: `kubectl scale deployment m1 m2 m3 --replicas=2` (the balanced
pipeline must scale together; see calibration). One-shot: after firing, it
keeps logging but takes no further action -- the Phase 2 scenarios contain a
single breach episode each.

Every grid step is logged to <run-dir>/controller.csv; the firing decision and
the kubectl result to <run-dir>/controller_events.csv. Started and stopped by
run.sh when CONTROLLER=reactive|proactive is set.

Usage (normally via run.sh):
    python3 controller.py --run-dir DIR --mode proactive --model linear --horizon 45
"""

import argparse
import csv
import os
import signal
import subprocess
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from replay import fc_arima, fc_linear, fc_reactive, parse_model  # noqa: E402

_STOP = False


def _stop(signum, frame):
    global _STOP
    _STOP = True


signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)


class RequestTail:
    """Incrementally reads new rows appended to requests.csv."""

    def __init__(self, path):
        self.path, self.pos, self.header = path, 0, None

    def read_new(self):
        if not os.path.exists(self.path):
            return []
        rows = []
        with open(self.path, "r", newline="") as f:
            f.seek(self.pos)
            chunk = f.read()
            # only consume complete lines; a partial last line waits for next poll
            last_nl = chunk.rfind("\n")
            if last_nl < 0:
                return []
            complete = chunk[: last_nl + 1]
            self.pos += len(complete.encode("utf-8"))
        lines = complete.splitlines()
        if self.header is None and lines:
            self.header = next(csv.reader([lines[0]]))
            lines = lines[1:]
        for rec in csv.DictReader(lines, fieldnames=self.header):
            rows.append(rec)
        return rows


def forecast(model, hist, steps, lin_win):
    kind, _, drift = parse_model(model, len(hist))
    if kind == "reactive":
        return fc_reactive(hist, steps)
    if kind == "linear":
        return fc_linear(hist, steps, lin_win)
    if kind == "arima":
        return fc_arima(hist, steps, drift)
    raise ValueError(model)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--mode", choices=["reactive", "proactive"], required=True)
    ap.add_argument("--model", default="linear", help="forecaster for proactive mode (replay.py names)")
    ap.add_argument("--horizon", type=float, default=45, help="seconds (proactive)")
    ap.add_argument("--threshold", type=float, default=3.0)
    ap.add_argument("--alpha", type=float, default=0.02)
    ap.add_argument("--grid", type=float, default=5.0, help="seconds per step")
    ap.add_argument("--warmup", type=float, default=120, help="seconds before any action")
    ap.add_argument("--window", type=int, default=36, help="history samples given to the forecaster")
    ap.add_argument("--lin-win", type=int, default=12)
    ap.add_argument("--deployments", default="m1,m2,m3")
    ap.add_argument("--replicas", type=int, default=2)
    ap.add_argument("--dry-run", action="store_true", help="log the decision but do not call kubectl")
    args = ap.parse_args()

    req_path = os.path.join(args.run_dir, "requests.csv")
    tail = RequestTail(req_path)
    kind, model_window, _ = parse_model(args.model, args.window)
    window = model_window if kind == "arima" else args.window
    h_steps = max(1, int(round(args.horizon / args.grid)))

    log_f = open(os.path.join(args.run_dir, "controller.csv"), "w", newline="", buffering=1)
    log = csv.writer(log_f)
    log.writerow(["ts", "ema_rt", "requests_seen", "forecast_max", "alarm", "fired"])
    ev_f = open(os.path.join(args.run_dir, "controller_events.csv"), "w", newline="", buffering=1)
    ev = csv.writer(ev_f)
    ev.writerow(["ts", "event", "detail"])
    ev.writerow([f"{time.time():.3f}", "start",
                 f"mode={args.mode} model={args.model} H={args.horizon}s thr={args.threshold}"])

    print(f"[controller] mode={args.mode} model={args.model} H={args.horizon}s "
          f"thr={args.threshold}s grid={args.grid}s warmup={args.warmup}s", flush=True)

    ema, seen, hist = None, 0, []
    fired = False
    t_start = time.monotonic()
    tick = 0

    while not _STOP:
        target = t_start + (tick + 1) * args.grid
        delay = target - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        if _STOP:
            break
        tick += 1

        # --- ingest new requests, update EMA exactly as analyze.py does
        rows = tail.read_new()
        rows.sort(key=lambda r: float(r.get("ts_end") or 0))
        for r in rows:
            try:
                if int(r.get("success", 0)) != 1:
                    continue
                rt = float(r["response_time_ms"]) / 1000.0
            except (TypeError, ValueError, KeyError):
                continue
            ema = rt if ema is None else (1 - args.alpha) * ema + args.alpha * rt
            seen += 1
        if ema is None:
            log.writerow([f"{time.time():.3f}", "", seen, "", 0, int(fired)])
            continue
        hist.append(ema)

        # --- decide
        elapsed = time.monotonic() - t_start
        fc_max = ""
        if args.mode == "reactive":
            alarm = ema > args.threshold
        else:
            h = np.asarray(hist[-window:], dtype=float)
            path = forecast(args.model, h, h_steps, args.lin_win)
            fc_max = float(np.nanmax(path))
            alarm = ema > args.threshold or fc_max > args.threshold

        act = alarm and not fired and elapsed >= args.warmup
        log.writerow([f"{time.time():.3f}", f"{ema:.4f}", seen,
                      f"{fc_max:.4f}" if fc_max != "" else "", int(alarm), int(fired or act)])

        if act:
            fired = True
            detail = f"ema={ema:.3f} forecast_max={fc_max if fc_max != '' else 'n/a'}"
            ev.writerow([f"{time.time():.3f}", "fire", detail])
            print(f"[controller] FIRE at +{elapsed:.0f}s: {detail}", flush=True)
            if args.dry_run:
                ev.writerow([f"{time.time():.3f}", "scale_skipped", "dry-run"])
            else:
                cmd = ["kubectl", "scale", "deployment"] + args.deployments.split(",") + \
                      [f"--replicas={args.replicas}"]
                try:
                    out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
                    ok = out.returncode == 0
                    ev.writerow([f"{time.time():.3f}", "scale_ok" if ok else "scale_failed",
                                 (out.stdout + out.stderr).strip().replace("\n", " | ")[:300]])
                    print(f"[controller] kubectl -> {'ok' if ok else 'FAILED'}", flush=True)
                except Exception as e:
                    ev.writerow([f"{time.time():.3f}", "scale_failed", str(e)[:300]])

    ev.writerow([f"{time.time():.3f}", "stop", f"fired={fired} requests_seen={seen}"])
    log_f.close()
    ev_f.close()
    print(f"[controller] stopped (fired={fired})", flush=True)


if __name__ == "__main__":
    main()
