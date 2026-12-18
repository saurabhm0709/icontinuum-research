"""
gateway.py -- frame-skipping gateway in front of m1 (journal work, degrade action).

What it does, in plain words:
  * Every camera frame (HTTP POST) from the load generator comes here first.
  * Normal mode (keep_every = 1): every frame is passed on to m1, unchanged.
  * Degrade mode (keep_every = k > 1): for each camera, only 1 of every k frames
    is passed on. The other frames get an immediate "skipped" reply and never
    reach m1, so every stage (m1..m4) gets less work at once.
  * The controller switches the mode with one HTTP call (POST /gw/mode). The
    change is in memory, so it takes effect for the very next frame.

Why per camera: with several cameras, a single shared counter could skip all
frames of one camera and none of another. Counting per camera (X-Camera-ID
header) keeps the rule "1 of every k frames" true for each camera.

Endpoints
  POST /<any path>     a frame; forwarded to UPSTREAM/<same path> or skipped
  GET  /gw/mode        current mode, as JSON
  POST /gw/mode        {"keep_every": k}  (1 = normal), optional header X-Changed-By
  GET  /gw/metrics     Prometheus text format counters
  GET  /gw/health      "ok"

Logs (CSV, one line per event, flushed at once)
  gw_requests.csv      t_arrive, t_done, request_id, camera, action, keep_every,
                       upstream_status, upstream_s
  gw_mode_events.csv   t, old_keep_every, new_keep_every, changed_by

Settings (environment variables)
  UPSTREAM      base URL of m1, e.g. http://m1-svc:5001   (required)
  PORT          listening port, default 8080
  LOG_DIR       where the CSV logs go, default .
  MAX_KEEP      largest allowed k, default 10
  UPSTREAM_TIMEOUT_S  seconds to wait for the whole chain, default 300
"""

import asyncio
import csv
import json
import os
import time

from aiohttp import ClientSession, ClientTimeout, TCPConnector, web

UPSTREAM = os.environ.get("UPSTREAM", "").rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))
LOG_DIR = os.environ.get("LOG_DIR", ".")
MAX_KEEP = int(os.environ.get("MAX_KEEP", "10"))
UPSTREAM_TIMEOUT_S = float(os.environ.get("UPSTREAM_TIMEOUT_S", "300"))

# Headers that belong to one HTTP hop and must not be copied to the next one.
HOP_HEADERS = {
    "host", "content-length", "connection", "keep-alive", "transfer-encoding",
    "te", "trailer", "upgrade", "proxy-authorization", "proxy-authenticate",
}


class State:
    def __init__(self):
        self.keep_every = 1
        self.cam_counter = {}          # camera id -> frames seen since last mode change
        self.frames_total = 0
        self.frames_forwarded = 0
        self.frames_skipped = 0
        self.upstream_errors = 0
        self.mode_changes = 0
        self.lock = asyncio.Lock()      # guards the counters and the mode


def _open_csv(path, header):
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    f = open(path, "a", newline="", buffering=1)  # line-buffered
    w = csv.writer(f)
    if new:
        w.writerow(header)
    return f, w


async def decide(state, camera):
    """Return (forward?, keep_every used). Frame 0, k, 2k, ... of each camera pass."""
    async with state.lock:
        k = state.keep_every
        n = state.cam_counter.get(camera, 0)
        state.cam_counter[camera] = n + 1
        state.frames_total += 1
        forward = (n % k == 0)
        if forward:
            state.frames_forwarded += 1
        else:
            state.frames_skipped += 1
        return forward, k


async def handle_frame(request):
    app = request.app
    state = app["state"]
    t_arrive = time.time()
    request_id = request.headers.get("X-Request-ID", "")
    camera = request.headers.get("X-Camera-ID", "default")

    forward, k = await decide(state, camera)

    if not forward:
        app["req_w"].writerow([f"{t_arrive:.6f}", f"{time.time():.6f}", request_id,
                               camera, "skipped", k, "", ""])
        return web.json_response(
            {"skipped": True, "request_id": request_id, "keep_every": k},
            headers={"X-Gateway-Skipped": "1"})

    body = await request.read()
    headers = {h: v for h, v in request.headers.items() if h.lower() not in HOP_HEADERS}
    url = UPSTREAM + request.rel_url.path_qs
    t0 = time.time()
    try:
        async with app["session"].request(request.method, url, data=body,
                                          headers=headers) as resp:
            payload = await resp.read()
            status = resp.status
            ctype = resp.headers.get("Content-Type", "application/json")
    except Exception as exc:  # m1 down, timeout, reset ...
        async with state.lock:
            state.upstream_errors += 1
        app["req_w"].writerow([f"{t_arrive:.6f}", f"{time.time():.6f}", request_id,
                               camera, "error", k, "", f"{time.time() - t0:.6f}"])
        return web.json_response(
            {"error": f"gateway could not reach m1: {type(exc).__name__}: {exc}",
             "request_id": request_id}, status=502)

    t_done = time.time()
    app["req_w"].writerow([f"{t_arrive:.6f}", f"{t_done:.6f}", request_id, camera,
                           "forwarded", k, status, f"{t_done - t0:.6f}"])
    return web.Response(body=payload, status=status, content_type=None,
                        headers={"Content-Type": ctype, "X-Gateway-Skipped": "0"})


async def get_mode(request):
    s = request.app["state"]
    return web.json_response({"keep_every": s.keep_every, "max_keep": MAX_KEEP})


async def set_mode(request):
    state = request.app["state"]
    try:
        data = await request.json()
        k = int(data["keep_every"])
    except Exception:
        return web.json_response({"error": 'send JSON like {"keep_every": 2}'}, status=400)
    if not 1 <= k <= MAX_KEEP:
        return web.json_response({"error": f"keep_every must be 1..{MAX_KEEP}"}, status=400)
    async with state.lock:
        old = state.keep_every
        state.keep_every = k
        state.cam_counter.clear()   # next frame of every camera is forwarded
        state.mode_changes += 1
    request.app["mode_w"].writerow([f"{time.time():.6f}", old, k,
                                    request.headers.get("X-Changed-By", "")])
    return web.json_response({"keep_every": k, "previous": old})


async def metrics(request):
    s = request.app["state"]
    lines = [
        "# TYPE gw_frames_total counter", f"gw_frames_total {s.frames_total}",
        "# TYPE gw_frames_forwarded_total counter", f"gw_frames_forwarded_total {s.frames_forwarded}",
        "# TYPE gw_frames_skipped_total counter", f"gw_frames_skipped_total {s.frames_skipped}",
        "# TYPE gw_upstream_errors_total counter", f"gw_upstream_errors_total {s.upstream_errors}",
        "# TYPE gw_mode_changes_total counter", f"gw_mode_changes_total {s.mode_changes}",
        "# TYPE gw_keep_every gauge", f"gw_keep_every {s.keep_every}",
    ]
    return web.Response(text="\n".join(lines) + "\n", content_type="text/plain")


async def health(request):
    return web.Response(text="ok")


async def on_startup(app):
    # limit=0: no cap on open connections, so the gateway never queues frames itself.
    app["session"] = ClientSession(connector=TCPConnector(limit=0),
                                   timeout=ClientTimeout(total=UPSTREAM_TIMEOUT_S))


async def on_cleanup(app):
    await app["session"].close()
    app["req_f"].close()
    app["mode_f"].close()


def make_app():
    if not UPSTREAM:
        raise SystemExit("Set UPSTREAM, e.g. UPSTREAM=http://m1-svc:5001")
    os.makedirs(LOG_DIR, exist_ok=True)
    app = web.Application(client_max_size=50 * 1024 * 1024)  # frames are ~0.5 MB
    app["state"] = State()
    app["req_f"], app["req_w"] = _open_csv(
        os.path.join(LOG_DIR, "gw_requests.csv"),
        ["t_arrive", "t_done", "request_id", "camera", "action", "keep_every",
         "upstream_status", "upstream_s"])
    app["mode_f"], app["mode_w"] = _open_csv(
        os.path.join(LOG_DIR, "gw_mode_events.csv"),
        ["t", "old_keep_every", "new_keep_every", "changed_by"])
    app.router.add_get("/gw/mode", get_mode)
    app.router.add_post("/gw/mode", set_mode)
    app.router.add_get("/gw/metrics", metrics)
    app.router.add_get("/gw/health", health)
    app.router.add_post("/{tail:.*}", handle_frame)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    web.run_app(make_app(), host="0.0.0.0", port=PORT, access_log=None)
