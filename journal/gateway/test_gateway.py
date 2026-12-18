"""
test_gateway.py -- checks the gateway against a fake m1, no cluster needed.

Run:  python3 test_gateway.py
It starts a fake m1 on port 15001 and the gateway on 18080, sends frames,
and checks: images reach m1 unchanged, routing headers are passed on,
1-of-k skipping per camera, instant mode switch, counters, logs, bad input.
"""
import asyncio
import csv
import hashlib
import os
import subprocess
import sys
import tempfile
import time

import aiohttp
from aiohttp import web

FAKE_PORT, GW_PORT = 15001, 18080
GW = f"http://127.0.0.1:{GW_PORT}"
received = []   # what the fake m1 saw


async def fake_m1(request):
    reader = await request.multipart()
    part = await reader.next()
    data = await part.read()
    received.append({
        "field": part.name,
        "sha": hashlib.sha256(data).hexdigest(),
        "webhooks": request.headers.get("X-Webhooks"),
        "request_id": request.headers.get("X-Request-ID"),
        "camera": request.headers.get("X-Camera-ID"),
        "path": request.path,
    })
    await asyncio.sleep(0.05)
    return web.json_response({"message": "Image resized successfully in Microservice1"})


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        check.failed = True
check.failed = False


async def send(session, camera, i, img):
    form = aiohttp.FormData()
    form.add_field("image", img, filename="frame.jpg", content_type="image/jpeg")
    headers = {"X-Request-ID": f"{camera}-{i}", "X-Camera-ID": camera,
               "X-Webhooks": "http://m2-svc:5002/bw,http://m3-svc:80/,http://m4-svc:5004/notify"}
    async with session.post(f"{GW}/resize", data=form, headers=headers) as r:
        return r.status, await r.json(), r.headers.get("X-Gateway-Skipped")


async def main():
    img = os.urandom(500_000)                      # a 0.5 MB "frame"
    img_sha = hashlib.sha256(img).hexdigest()

    fake = web.Application(client_max_size=10 * 1024 * 1024)
    fake.router.add_post("/resize", fake_m1)
    runner = web.AppRunner(fake)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", FAKE_PORT).start()

    logdir = tempfile.mkdtemp()
    env = dict(os.environ, UPSTREAM=f"http://127.0.0.1:{FAKE_PORT}", PORT=str(GW_PORT),
               LOG_DIR=logdir)
    gw = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(__file__), "gateway.py")],
                          env=env)
    try:
        async with aiohttp.ClientSession() as s:
            for _ in range(50):                       # wait for the gateway to start
                try:
                    async with s.get(f"{GW}/gw/health") as r:
                        if r.status == 200:
                            break
                except aiohttp.ClientError:
                    await asyncio.sleep(0.1)

            # 1) normal mode: all 6 frames of 2 cameras reach m1 unchanged
            res = [await send(s, cam, i, img) for i in range(3) for cam in ("camA", "camB")]
            check(all(r[0] == 200 and r[2] == "0" for r in res), "normal mode: every frame forwarded")
            check(len(received) == 6, f"normal mode: fake m1 got 6 frames (got {len(received)})")
            check(all(r["sha"] == img_sha and r["field"] == "image" for r in received),
                  "image bytes and form field name arrive unchanged")
            check(all(r["webhooks"].startswith("http://m2-svc") and r["path"] == "/resize"
                      for r in received), "routing header X-Webhooks and path passed on")

            # 2) switch to keep 1 of 2; takes effect at once
            async with s.post(f"{GW}/gw/mode", json={"keep_every": 2},
                              headers={"X-Changed-By": "test"}) as r:
                check(r.status == 200 and (await r.json())["previous"] == 1, "mode switch to k=2 accepted")
            received.clear()
            # interleave cameras: camA 0..5 and camB 0..5
            res = [await send(s, cam, i, img) for i in range(6) for cam in ("camA", "camB")]
            fw = [r for r in res if r[2] == "0"]
            sk = [r for r in res if r[2] == "1"]
            check(len(fw) == 6 and len(sk) == 6, f"k=2: 6 forwarded, 6 skipped (got {len(fw)}, {len(sk)})")
            per_cam = {c: [x["request_id"] for x in received if x["camera"] == c] for c in ("camA", "camB")}
            check(per_cam["camA"] == ["camA-0", "camA-2", "camA-4"] and
                  per_cam["camB"] == ["camB-0", "camB-2", "camB-4"],
                  f"k=2 per camera keeps frames 0,2,4 of each camera: {per_cam}")
            check(all(r[1].get("skipped") is True for r in sk), "skipped frames get a 'skipped' reply")

            # 3) skipped replies are fast (no trip to m1)
            t0 = time.time(); await send(s, "camA", 99, img); first = time.time() - t0
            t0 = time.time(); r = await send(s, "camA", 100, img); second = time.time() - t0
            check(r[2] == "1" and second < first, f"skipped reply faster than forwarded ({second*1000:.1f} ms vs {first*1000:.1f} ms)")

            # 4) back to normal
            async with s.post(f"{GW}/gw/mode", json={"keep_every": 1}) as r:
                check(r.status == 200, "switch back to k=1")
            res = [await send(s, "camC", i, img) for i in range(4)]
            check(all(r[2] == "0" for r in res), "k=1 again: every frame forwarded")

            # 5) bad mode values are refused
            for bad in ({"keep_every": 0}, {"keep_every": 99}, {"oops": 1}):
                async with s.post(f"{GW}/gw/mode", json=bad) as r:
                    check(r.status == 400, f"bad mode {bad} refused")

            # 6) counters
            async with s.get(f"{GW}/gw/metrics") as r:
                m = dict(l.split() for l in (await r.text()).splitlines() if not l.startswith("#"))
            check(m["gw_frames_total"] == "24" and m["gw_frames_skipped_total"] == "7"
                  and m["gw_frames_forwarded_total"] == "17", f"metrics add up: {m}")

        # 7) logs written
        time.sleep(0.2)
        with open(os.path.join(logdir, "gw_requests.csv")) as f:
            rows = list(csv.DictReader(f))
        with open(os.path.join(logdir, "gw_mode_events.csv")) as f:
            modes = list(csv.DictReader(f))
        check(len(rows) == 24 and sum(r["action"] == "skipped" for r in rows) == 7,
              f"request log has 24 rows, 7 skipped (got {len(rows)})")
        check(len(modes) == 2 and modes[0]["changed_by"] == "test", "mode log has both switches")
    finally:
        gw.terminate(); gw.wait()
        await runner.cleanup()
    print("\nALL CHECKS PASSED" if not check.failed else "\nSOME CHECKS FAILED")
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
