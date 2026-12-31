"""End-to-end check: simulated opening -> background monitor -> ntfy.sh -> delivered notification.

  python -m sim.verify_e2e [--topic TOPIC]

Starts the BookMyShow simulator and a real dashboard process pointed at it, adds a watch through
the dashboard API, lets the background scheduler notice the opening (no manual trigger), then
reads the notifications back from ntfy and checks title, details, priority and the
"Open in BookMyShow" link. Prints the deep link so it can be fired on a phone/emulator.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from sim import fake_bms  # noqa: E402

DASH_PORT = 8799


def call(method: str, url: str, body=None):
    """Small JSON HTTP client for the dashboard API."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read() or b"{}")


def wait_for(pred, timeout: float, what: str, step: float = 1.0):
    """Poll pred() until it returns something truthy, or fail the run after `timeout` seconds."""
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    raise SystemExit(f"FAIL: timed out waiting for {what}")


def ntfy_messages(server: str, topic: str, since: int) -> list[dict]:
    """Read back the messages ntfy.sh stored for the topic (ntfy's poll API), i.e. what the phone got."""
    with urllib.request.urlopen(f"{server}/{topic}/json?poll=1&since={since}", timeout=30) as r:
        return [m for m in (json.loads(x) for x in r.read().decode().splitlines() if x.strip())
                if m.get("event") == "message"]


def main():
    """The scenario: closed -> first check OK, open bookings -> 3 alerts on ntfy with correct
    details and deep link -> another check -> no duplicates."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--topic", default="bms-e2e-" + secrets.token_hex(6))
    ap.add_argument("--server", default="https://ntfy.sh")
    ap.add_argument("--interval", type=int, default=15)
    a = ap.parse_args()

    sim = fake_bms.serve(0)
    sim_base = f"http://127.0.0.1:{sim.server_address[1]}"
    tmp = tempfile.mkdtemp()
    env = dict(os.environ, BMS_BASE_URL=sim_base, BMS_SEAT_SERVICE=sim_base + "/doTrans.aspx",
               BMS_DB=os.path.join(tmp, "e2e.db"), BMS_PORT=str(DASH_PORT), BMS_MIN_INTERVAL=str(a.interval),
               BMS_REQUEST_GAP="0.2")
    dash = subprocess.Popen([sys.executable, "-m", "server.app"], cwd=str(ROOT), env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    base = f"http://127.0.0.1:{DASH_PORT}"
    try:
        wait_for(lambda: _alive(base), 20, "dashboard to start")
        call("PUT", base + "/api/settings", {"ntfy_server": a.server, "ntfy_topic": a.topic,
                                             "interval_seconds": str(a.interval), "priority": "5"})
        print(f"[setup] dashboard {base} -> simulator {sim_base}; ntfy {a.server}/{a.topic}")

        movie_url = (f"https://in.bookmyshow.com/movies/hyderabad/simulated-blockbuster/buytickets/"
                     f"{fake_bms.EVENT}/{fake_bms.sim_date()}")
        w = call("POST", base + "/api/watches", {"url": movie_url, "filters": {
            "date_from": fake_bms.sim_date(), "rows": "H", "min_consecutive": "2"}})
        wid = w["id"]

        def watch():
            # Current state of our watch as the dashboard sees it.
            return next(x for x in call("GET", base + "/api/state")["watches"] if x["id"] == wid)

        first = wait_for(lambda: (lambda x: x if x["last_success_at"] else None)(watch()), 30, "first check")
        print(f"[1] before opening: status={first['status']} summary='{first['summary']}'")
        assert first["status"] == "ok" and "waiting" in first["summary"], first

        since = int(time.time()) - 1
        fake_bms.STATE.update(open=True, free={"90001": ["H5", "H6", "H7"]})
        t_open = time.time()
        print("[2] simulator: bookings OPEN (2 showtimes, seats H5-H7 free in the 07:30 PM show)")

        msgs = wait_for(lambda: (lambda m: m if len(m) >= 3 else None)(ntfy_messages(a.server, a.topic, since)),
                        a.interval * 2 + 30, "3 notifications on ntfy", step=2)
        latency = max(m["time"] for m in msgs) - t_open
        print(f"[3] ntfy delivered {len(msgs)} notifications (last one {latency:.0f}s after the opening; "
              f"interval {a.interval}s)")
        for m in msgs:
            print(f"    - p{m.get('priority')} {m['title']} | " + m["message"].replace("\n", " | "))

        seat_url = (f"https://in.bookmyshow.com/movies/hyderabad/seat-layout/{fake_bms.EVENT}/SIMV/90001/"
                    f"{fake_bms.sim_date()}")
        show = [m for m in msgs if m["title"].startswith("Showtime open")]
        seats = [m for m in msgs if m["title"].startswith("Seats available")]
        assert len(show) == 2 and len(seats) == 1, [m["title"] for m in msgs]
        s1 = next(m for m in show if "07:30 PM IST" in m["message"])
        assert all(x in s1["message"] for x in ("Sim Cinemas: Hyderabad", "SCREEN 4", "07:30 PM IST")), s1
        assert "H5–H7 (3)" in seats[0]["message"], seats[0]
        assert all(m.get("priority") == 5 for m in show + seats)
        act = s1["actions"][0]
        q = parse_qs(urlparse(act["url"]).query)
        assert act["label"] == "Open in BookMyShow" and act["url"].startswith("bmsmon://open?"), act
        assert q["seat"][0] == seat_url, q
        assert s1.get("click") == act["url"]
        print(f"[4] 'Open in BookMyShow' -> {act['url']}\n    seat layout: {q['seat'][0]}\n    fallback:    {q['show'][0]}")

        # Dedup: further background checks must not repeat anything.
        time.sleep(a.interval * 1.5)
        again = ntfy_messages(a.server, a.topic, since)
        assert len(again) == len(msgs), f"duplicate alerts: {len(again)} vs {len(msgs)}"
        st = watch()
        print(f"[5] after another background check: no repeats; status={st['status']}, "
              f"last success {st['last_success_at']}; summary='{st['summary']}'")
        with open(os.path.join(ROOT, "dist", "e2e-last-link.txt"), "w", encoding="utf-8") as f:
            f.write(act["url"])
        print(f"PASS  (topic {a.topic}; app link saved to dist/e2e-last-link.txt)")
    finally:
        dash.terminate()
        try:
            dash.wait(10)
        except subprocess.TimeoutExpired:
            dash.kill()
        sim.shutdown()


def _alive(base: str) -> bool:
    """Is the dashboard answering yet?"""
    try:
        call("GET", base + "/api/state")
        return True
    except OSError:
        return False


if __name__ == "__main__":
    main()
