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

    SCENARIO      smoke | calibrate | hold | cycles | steady | slow_ramp | fast_ramp |
                  burst | oscillate | composite      (default: calibrate)
                  hold = constant BREACH_USERS users for HOLD_S seconds
    BREACH_USERS  calibrated user count where EMA_RT crosses 3s (default 20).
                  All scenarios except `calibrate` are defined relative to it.
    IMAGE_PATH    path to the ~500KB JPEG to POST (required)
    ENTRY_PATH    URL path on the entry microservice (default "/resize")
    FIELD_NAME    multipart field name (default "image")
    WEBHOOKS      comma-separated downstream chain, sent as X-Webhooks
                  (default m2-svc -> m3-svc -> m4-svc)
    DB_URL        central timing DB, sent as X-Central-DB-URL
    LOGS_URL      central log endpoint, sent as X-Logs-URL
    SPECIAL_OBJECT  object class m4 alerts on (default "person")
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
import uuid

from locust import HttpUser, LoadTestShape, constant, events, task

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

SCENARIO = os.getenv("SCENARIO", "calibrate").strip()
BREACH_USERS = float(os.getenv("BREACH_USERS", "20"))
IMAGE_PATH = os.getenv("IMAGE_PATH", "").strip()
ENTRY_PATH = os.getenv("ENTRY_PATH", "/resize")
FIELD_NAME = os.getenv("FIELD_NAME", "image")
REQ_TIMEOUT = float(os.getenv("REQ_TIMEOUT", "60"))
WAIT_S = float(os.getenv("WAIT_S", "0"))
REQUESTS_CSV = os.getenv("REQUESTS_CSV", "requests.csv")

# The chain is routed BY THE REQUEST: each stage reads X-Webhooks, forwards to
# the first URL and passes the rest along. These names must match the
# Services in app-deployment.yaml. They are resolved by cluster DNS from
# INSIDE the pods, so they are service names, not node IPs.
WEBHOOKS = os.getenv(
    "WEBHOOKS",
    "http://m2-svc:5002/bw,http://m3-svc:80/,http://m4-svc:5004/notify",
)
DB_URL = os.getenv("DB_URL", "http://db-svc:5005/track_time")
LOGS_URL = os.getenv("LOGS_URL", "http://db-svc:5005/log")
SPECIAL_OBJECT = os.getenv("SPECIAL_OBJECT", "person")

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

    if scenario == "cycles":
        # Multi-event trace for lead-time characterisation (Phase 1). Repeats
        #   quiet (low level) -> ramp up to peak -> hold -> drop back to quiet
        # once per entry in CYCLE_RAMPS, whose values are the ramp durations
        # in seconds (0 = an instant step, i.e. a burst). Default "0,90,300,
        # 0,90,300" gives six breach events at three onset speeds in one run
        # (~46 min). Single-event traces give too few events to report
        # detection rates or lead times credibly; this is the fix.
        ramps = [int(x) for x in os.getenv("CYCLE_RAMPS", "0,90,300,0,90,300").split(",")]
        quiet = int(os.getenv("CYCLE_QUIET", "180"))
        hold = int(os.getenv("CYCLE_HOLD", "120"))
        lo, hi = _u(0.5), _u(1.5)
        seg = []
        for r in ramps:
            seg.append((quiet, lo, lo, 100))          # instant drop to quiet
            if r <= 0:
                seg.append((hold, hi, hi, 100))       # instant step up
            else:
                seg.append((r, lo, hi, 1))            # gradual ramp
                seg.append((hold, hi, hi, 1))
        seg.append((quiet, lo, lo, 100))              # final quiet: observe recovery
        return seg

    if scenario == "hold":
        # Constant load at exactly BREACH_USERS users (used here as a plain user
        # count, NOT a calibrated breach point) for HOLD_S seconds, default 900.
        # Built for the scaling-feasibility test: hold a definite breach, scale
        # the chain mid-run by hand, and check that response time recovers.
        hold_s = int(os.getenv("HOLD_S", "900"))
        n = max(1, int(round(BREACH_USERS)))
        return [(hold_s, n, n, 5)]

    if scenario == "smoke":
        # 60 seconds at 2 users. Proves the whole pipeline -- app, headers,
        # logging, collector, analysis -- works before committing 21 minutes
        # to calibration. Always run this first after any change.
        return [(60, 2, 2, 2)]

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
    "request_id",      # matches the X-Request-ID the db service logs, so
                       # client and server timings can be joined later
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
    print(f"  X-Webhooks    : {WEBHOOKS}")
    print(f"  DB / LOGS     : {DB_URL} | {LOGS_URL}")
    print(f"  PER-REQ LOG   : {REQUESTS_CSV}")
    print("  SEGMENTS      : " + ", ".join(
        f"{d}s {a}->{b}u" for d, a, b, _ in SEGMENTS))
    print("=" * 62)


@events.request.add_listener
def _on_request(request_type=None, name=None, response_time=None,
                response_length=None, exception=None, start_time=None,
                context=None, **kwargs):
    global _rows_written
    ts_end = time.time()
    row = {
        "ts_end": f"{ts_end:.4f}",
        "ts_start": f"{start_time:.4f}" if isinstance(start_time, (int, float)) else "",
        "request_id": (context or {}).get("request_id", "") if isinstance(context, dict) else "",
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
        request_id = uuid.uuid4().hex
        headers = {
            "X-Request-ID": request_id,
            "X-Webhooks": WEBHOOKS,
            "X-Central-DB-URL": DB_URL,
            "X-Logs-URL": LOGS_URL,
            "X-Special-Object": SPECIAL_OBJECT,
        }
        files = {FIELD_NAME: (IMAGE_NAME, IMAGE_BYTES, "image/jpeg")}

        # catch_response is essential here, not a nicety. The microservices'
        # exception handlers return jsonify({'error': ...}) WITHOUT a status
        # code, so Flask sends HTTP 200. A failure anywhere in the chain comes
        # back as a fast, successful-looking response. Without inspecting the
        # body, overload would show up as your BEST response times and breaches
        # would appear to vanish exactly when they happen.
        #
        # The explicit timeout matters too: under breach an untimed request can
        # hang for minutes and stall its user, quietly cutting real concurrency.
        with self.client.post(
            ENTRY_PATH,
            files=files,
            headers=headers,
            name="process",
            timeout=REQ_TIMEOUT,
            catch_response=True,
            context={"request_id": request_id},
        ) as resp:
            if resp.status_code == 0:
                # Connection-level failure: refused, reset, DNS, timeout.
                # Report the real cause rather than a meaningless "HTTP 0".
                resp.failure(f"connection error: {str(resp.error)[:120]}")
                # Back off briefly. A dead endpoint fails in ~1ms, so a
                # closed-loop user would otherwise spin at ~1000 req/s, peg the
                # load generator's CPU (distorting metrics collected on the
                # same VM) and fill requests.csv with junk. These rows are not
                # measurements of the service, so slowing them costs nothing.
                time.sleep(0.5)
                return
            if resp.status_code != 200:
                resp.failure(f"HTTP {resp.status_code}")
                return
            try:
                body = resp.json()
            except Exception:
                resp.failure("non-JSON response body")
                return
            if isinstance(body, dict) and "error" in body:
                resp.failure(f"app error: {str(body.get('error'))[:120]}")
                return
            resp.success()
