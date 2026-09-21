#!/usr/bin/env python3
"""
locustfile.py -- load generation with per-request logging and scripted shapes.

Two jobs:

1. Log EVERY request individually to requests.csv. Locust's own aggregate
   stats are not enough: EMA_RT is defined over individual request response
   times (alpha=0.02), so the per-request series is the ground truth for
   breach detection and the forecasting target. Never reconstruct EMA from
   aggregates.

2. Drive load through one of several scripted shapes. The independent
   variable across scenarios is LOAD ONSET STEEPNESS, because achievable
   prediction lead time is a function of how fast load arrives. Slow ramp
   gives a long warning; a step burst gives essentially none. That gradient
   is the mechanism behind the headline finding, so it is deliberate rather
   than incidental.

Config is entirely by environment variable, so run.sh can drive it.

    SCENARIO      steady | slow_ramp | fast_ramp | burst | oscillate |
                  composite | calibrate        (default: calibrate)
    BREACH_USERS  calibrated user count where EMA_RT crosses 3s (default 20).
                  All scenarios except `calibrate` are defined relative to it.
    IMAGE_PATH    path to the ~500KB JPEG to POST (required)
    ENTRY_PATH    URL path on the entry microservice (default "/")
    FIELD_NAME    multipart field name (default "file")
    REQ_TIMEOUT   per-request timeout in seconds (default 60)
    WAIT_S        think time between a user's requests (default 0 = closed loop)
    REQUESTS_CSV  output path (default requests.csv)

Run:
    locust -f locustfile.py --headless -H http://<entry-ip>:<port> \
        --csv locust_summary --only-summary

Note the shape controls user count, so do NOT pass -u / -r on the command line.
"""

import csv
import math
import os
import sys
import threading
import time

from locust import HttpUser, LoadTestShape, constant, events, task

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

SCENARIO = os.getenv("SCENARIO", "calibrate").strip()
BREACH_USERS = float(os.getenv("BREACH_USERS", "20"))
IMAGE_PATH = os.getenv("IMAGE_PATH", "").strip()
ENTRY_PATH = os.getenv("ENTRY_PATH", "/")
FIELD_NAME = os.getenv("FIELD_NAME", "file")
REQ_TIMEOUT = float(os.getenv("REQ_TIMEOUT", "60"))
WAIT_S = float(os.getenv("WAIT_S", "0"))
REQUESTS_CSV = os.getenv("REQUESTS_CSV", "requests.csv")

if not IMAGE_PATH or not os.path.isfile(IMAGE_PATH):
    sys.exit(
        "ERROR: IMAGE_PATH must point to a real image file.\n"
        "  The app is an image-processing chain -- random bytes will fail to\n"
        "  decode and you will measure error paths instead of processing time.\n"
        "  Use the same ~499.69 KB JPEG the iContinuum paper used, or any JPEG\n"
        "  of comparable size, and keep it identical across ALL runs."
    )

with open(IMAGE_PATH, "rb") as _f:
    IMAGE_BYTES = _f.read()
IMAGE_KB = len(IMAGE_BYTES) / 1024.0
IMAGE_NAME = os.path.basename(IMAGE_PATH)

# --------------------------------------------------------------------------
# Load shapes
#
# A segment is (duration_s, users_at_start, users_at_end, spawn_rate).
# Users are linearly interpolated within a segment, so a "hold" is just a
# segment whose start and end are equal. Step changes use a high spawn rate
# so the step is genuinely a step rather than a disguised ramp.
# --------------------------------------------------------------------------

# LOW_FRAC / HIGH_FRAC set the quiet and peak levels as multiples of the
# calibrated breach point. LOW_FRAC matters more than it looks: if the quiet
# level is so low that EMA_RT sits under the 1s LOWER threshold, then the
# whole quiet period counts as an intent violation (over-provisioning) and
# the satisfaction metric stops being about SLA breaches at all. Pick
# LOW_FRAC from the calibration table -- the highest step whose EMA_RT is
# still comfortably inside the 1s-3s band.
LOW_FRAC = float(os.getenv("LOW_FRAC", "0.7"))
HIGH_FRAC = float(os.getenv("HIGH_FRAC", "1.5"))


def _u(fraction):
    """User count as a fraction of the calibrated breach point.

    Fractions <= 1.0 are rescaled onto LOW_FRAC..1.0 and fractions above 1.0
    onto 1.0..HIGH_FRAC, so retuning the band does not require editing every
    scenario definition.
    """
    if fraction <= 1.0:
        scaled = LOW_FRAC + (fraction - 0.5) * (1.0 - LOW_FRAC) / 0.5
        scaled = min(1.0, max(LOW_FRAC, scaled))
    else:
        scaled = 1.0 + (fraction - 1.0) * (HIGH_FRAC - 1.0) / 0.5
    return max(1, int(round(BREACH_USERS * scaled)))


def _build(scenario):
    if scenario == "steady":
        # Negative control. No breach should occur; this measures the
        # false-positive rate on quiet data. Skipping this is how papers end
        # up reporting precision numbers nobody believes.
        return [(1800, _u(0.6), _u(0.6), 1)]

    if scenario == "slow_ramp":
        # ~30 min onset. Long warning window -- proactive should win clearly.
        return [
            (300, _u(0.5), _u(0.5), 1),
            (1800, _u(0.5), _u(1.5), 1),
            (300, _u(1.5), _u(1.5), 1),
        ]

    if scenario == "fast_ramp":
        # ~3 min onset. The interesting middle: warning exists but is short.
        return [
            (300, _u(0.5), _u(0.5), 2),
            (180, _u(0.5), _u(1.5), 5),
            (720, _u(1.5), _u(1.5), 5),
        ]

    if scenario == "burst":
        # Instant onset, three cycles. Expected failure mode for forecasting.
        # This is a finding, not a bug -- a predictor cannot see a step coming.
        seg = []
        for _ in range(3):
            seg.append((300, _u(0.5), _u(0.5), 100))
            seg.append((300, _u(1.5), _u(1.5), 100))
        return seg

    if scenario == "oscillate":
        # Sawtooth across the threshold. Stresses thrashing and false
        # positives, and is where a cooldown policy earns its keep.
        seg = []
        for _ in range(8):
            seg.append((120, _u(0.7), _u(1.3), 2))
            seg.append((120, _u(1.3), _u(0.7), 2))
        return seg

    if scenario == "composite":
        # Mixed, vaguely diurnal. Headline figure candidate.
        return [
            (300, _u(0.5), _u(0.5), 2),
            (600, _u(0.5), _u(1.2), 1),
            (300, _u(1.2), _u(1.2), 2),
            (240, _u(1.6), _u(1.6), 100),
            (240, _u(0.6), _u(0.6), 100),
            (600, _u(0.6), _u(1.4), 1),
            (240, _u(1.4), _u(1.4), 2),
        ]

    if scenario == "calibrate":
        # ABSOLUTE user counts, not relative -- this is the run that
        # discovers BREACH_USERS in the first place.
        return [(180, n, n, 5) for n in (5, 10, 15, 20, 25, 30, 40)]

    raise SystemExit(f"ERROR: unknown SCENARIO '{scenario}'")


SEGMENTS = _build(SCENARIO)
TOTAL_S = sum(s[0] for s in SEGMENTS)


class ScriptedShape(LoadTestShape):
    """Single shape class; the scenario is selected at import time.

    Locust errors out if more than one LoadTestShape subclass is visible in
    the module, so dispatch happens inside tick() rather than via subclasses.
    """

    def tick(self):
        t = self.get_run_time()
        if t >= TOTAL_S:
            return None
        elapsed = 0.0
        for dur, u0, u1, spawn in SEGMENTS:
            if t < elapsed + dur:
                frac = (t - elapsed) / dur if dur > 0 else 0.0
                users = int(round(u0 + (u1 - u0) * frac))
                return max(1, users), max(0.1, float(spawn))
            elapsed += dur
        return None


# --------------------------------------------------------------------------
# Per-request logging
# --------------------------------------------------------------------------

_lock = threading.Lock()
_fh = None
_writer = None
_rows_written = 0

FIELDS = [
    "ts_end",          # epoch seconds, request completion (EMA is in this order)
    "ts_start",        # epoch seconds, request start (if Locust provides it)
    "name",
    "request_type",
    "response_time_ms",
    "response_length",
    "success",
    "exception",
]


@events.test_start.add_listener
def _on_start(environment, **kwargs):
    global _fh, _writer
    _fh = open(REQUESTS_CSV, "w", newline="", buffering=1)
    _writer = csv.DictWriter(_fh, fieldnames=FIELDS)
    _writer.writeheader()

    mins = TOTAL_S / 60.0
    peak = max(max(s[1], s[2]) for s in SEGMENTS)
    print("=" * 62)
    print(f"  SCENARIO      : {SCENARIO}")
    print(f"  DURATION      : {TOTAL_S}s ({mins:.1f} min)")
    print(f"  BREACH_USERS  : {BREACH_USERS:g}" if SCENARIO != "calibrate"
          else "  BREACH_USERS  : n/a (calibration uses absolute counts)")
    print(f"  PEAK USERS    : {peak}")
    print(f"  IMAGE         : {IMAGE_NAME} ({IMAGE_KB:.1f} KB)")
    print(f"  ENTRY PATH    : {ENTRY_PATH}  field={FIELD_NAME}")
    print(f"  PER-REQ LOG   : {REQUESTS_CSV}")
    print("  SEGMENTS      : " + ", ".join(
        f"{d}s {a}->{b}u" for d, a, b, _ in SEGMENTS))
    print("=" * 62)


@events.request.add_listener
def _on_request(request_type=None, name=None, response_time=None,
                response_length=None, exception=None, start_time=None,
                **kwargs):
    global _rows_written
    ts_end = time.time()
    row = {
        "ts_end": f"{ts_end:.4f}",
        "ts_start": f"{start_time:.4f}" if isinstance(start_time, (int, float)) else "",
        "name": name or "",
        "request_type": request_type or "",
        "response_time_ms": f"{response_time:.2f}" if response_time is not None else "",
        "response_length": response_length if response_length is not None else "",
        "success": 0 if exception else 1,
        "exception": str(exception)[:200] if exception else "",
    }
    with _lock:
        if _writer is not None:
            _writer.writerow(row)
            _rows_written += 1


@events.test_stop.add_listener
def _on_stop(environment, **kwargs):
    with _lock:
        if _fh is not None:
            _fh.flush()
            _fh.close()
    print(f"\n  Wrote {_rows_written} request records to {REQUESTS_CSV}")


# --------------------------------------------------------------------------
# The user
# --------------------------------------------------------------------------

class ImageUser(HttpUser):
    # Closed-loop by default: each user issues its next request as soon as the
    # previous completes, so "users" means concurrency, matching the
    # iContinuum setup.
    wait_time = constant(WAIT_S)

    @task
    def process_image(self):
        files = {FIELD_NAME: (IMAGE_NAME, IMAGE_BYTES, "image/jpeg")}
        # An explicit timeout matters: under breach conditions an untimed
        # request can hang for minutes and stall the user, which quietly
        # reduces real concurrency and corrupts the load level.
        self.client.post(ENTRY_PATH, files=files, name="process",
                         timeout=REQ_TIMEOUT)
