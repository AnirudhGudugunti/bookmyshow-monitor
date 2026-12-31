"""A local stand-in for BookMyShow used to verify the monitor end to end.

It serves the same shapes the real site does (movie buytickets page and cinema page with
window.__INITIAL_STATE__, and the encrypted doTrans.aspx GETSEATLAYOUT answer), for one
simulated movie at one simulated cinema. Control it with:

  POST /_sim/state  {"open": true, "sold_out": {"90001": false}, "free": {"90001": ["H9","H10"]}}
  GET  /_sim/state

Run:  python -m sim.fake_bms --port 8790
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from server.bms import encrypt_layout  # noqa: E402
from server.timeutil import now_ist  # noqa: E402

CITY = "hyderabad"
EVENT = "ET00999001"
MOVIE = "Simulated Blockbuster"
VENUE = "SIMV"
VENUE_NAME = "Sim Cinemas: Hyderabad"
ROWS = "ABCDEFGHJK"
SEATS_PER_ROW = 20


def sim_date() -> str:
    """The simulated shows are always 'tomorrow' (IST), so they're never in the past."""
    return (now_ist() + timedelta(days=1)).strftime("%Y%m%d")


SESSIONS = [
    {"id": "90001", "time": "1930", "label": "07:30 PM", "screen": "SCREEN 4", "attr": "IMAX"},
    {"id": "90002", "time": "2215", "label": "10:15 PM", "screen": "SCREEN 2", "attr": ""},
]

LOCK = threading.Lock()
# The knobs a test turns: open = bookings listed; sold_out = {session: True}; free = {session: [seats]}
STATE = {"open": False, "sold_out": {}, "free": {}, "requests": []}


def _html(state: dict) -> bytes:
    """Wrap data the way BookMyShow does: inside window.__INITIAL_STATE__ in an HTML page."""
    return ("<!DOCTYPE html><html><head><title>BookMyShow (simulated)</title></head><body>"
            f"<script>window.__INITIAL_STATE__ = {json.dumps(state)};</script></body></html>").encode()


def _avail(sid: str) -> str:
    """availStatus for a session: '0' sold out, '3' available."""
    return "0" if STATE["sold_out"].get(sid) else "3"


def movie_state(date_code: str) -> dict:
    """Page data for the movie showtimes page (same nesting as the real site's)."""
    date = sim_date()
    shows = []
    # Like the real site, a date that isn't open serves the first open date instead.
    if STATE["open"]:
        for s in SESSIONS:
            shows.append({
                "title": s["label"], "screenAttr": s["attr"],
                "cta": {"analytics": {"show_session_id": s["id"]}},
                "additionalData": {"sessionId": s["id"], "availStatus": _avail(s["id"]),
                                   "showDateCode": date, "showDateTime": date + s["time"],
                                   "showTimeCode": s["time"], "showTime": s["label"], "attributes": s["attr"]},
            })
    data = {
        "header": {"title": {"text": MOVIE}},
        "additionalData": {"dateCode": date if STATE["open"] else date_code, "eventCode": EVENT},
        "topStickyWidgets": [{"data": [{"id": date, "cta": {"additionalData": {"dateCode": date}}}]}] if STATE["open"] else [],
        "showtimeWidgets": [{"type": "groupList", "data": [{"type": "venueGroup", "data": [{
            "type": "venue-card", "id": VENUE,
            "additionalData": {"venueCode": VENUE, "venueName": VENUE_NAME},
            "showtimesSections": [{"additionalData": {"eventCode": EVENT}, "showtimes": shows}],
        }]}]}] if shows else [],
    }
    key = f"fetchPrimaryDynamic-{EVENT}---{date_code}-HYD-"
    return {"showtimesFunctionalApi": {"queries": {key: {"isSuccess": True, "isError": False,
                                                         "data": {"data": data}}}}}


def venue_state(date_code: str) -> dict:
    """Page data for the cinema showtimes page (includes screen names)."""
    date = sim_date()
    show_times = []
    if STATE["open"] and date_code == date:
        for s in SESSIONS:
            show_times.append({"ShowDateTime": date + s["time"], "SessionId": s["id"], "AvailStatus": _avail(s["id"]),
                               "ShowTime": s["label"], "ScreenName": s["screen"], "Attributes": s["attr"],
                               "ShowDateCode": date, "ShowTimeCode": s["time"]})
    data = {
        "ShowDatesArray": [{"DateCode": date, "isDisabled": not STATE["open"]}],
        "showDetailsTransformed": {
            "Venues": {"VenueName": VENUE_NAME, "VenueCode": VENUE},
            "Event": [{"EventTitle": MOVIE, "EventGroup": "EG00999001", "ChildEvents": [{
                "EventCode": EVENT, "EventName": MOVIE, "EventDimension": "2D", "EventLanguage": "English",
                "ShowTimes": show_times}]}] if show_times else [],
        },
    }
    return {"venueShowtimesFunctionalApi": {"queries": {f"getShowtimesByVenue-{VENUE}-{date_code}": {
        "isSuccess": True, "isError": False, "data": data}}}}


def seat_layout(sid: str) -> str:
    """Plain-text seat map in BookMyShow's format: rows A-K, 20 seats each with an aisle after
    seat 10; seats listed in STATE['free'] are free (status 1), the rest sold (status 2)."""
    free = set(STATE["free"].get(sid, []))
    rows = []
    for i, row in enumerate(ROWS, 1):
        cells = ["A000"]
        for n in range(1, SEATS_PER_ROW + 1):
            if n == 11:
                cells.append("A0+0")  # aisle between seats 10 and 11
            status = 1 if f"{row}{n}" in free else 2
            cells.append(f"A{status}01{n}+{n}")
        rows.append(f"{i}:{row}:" + ":".join(cells))
    return "GOLD:A:0000000003:1:N:0||" + "|".join(reversed(rows))


class Handler(BaseHTTPRequestHandler):
    """Serves the fake BookMyShow pages and the /_sim/state control endpoint."""

    def log_message(self, fmt, *args):
        pass  # silence per-request logging

    def _send(self, status: int, body: bytes, ctype: str):
        """Write a complete response."""
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _log(self):
        """Remember the last 200 requests (handy when debugging a test)."""
        with LOCK:
            STATE["requests"].append(f"{self.command} {self.path}")
            del STATE["requests"][:-200]

    def do_GET(self):
        """Movie page, cinema page, or the current simulator state."""
        self._log()
        path = urlparse(self.path).path
        with LOCK:
            if path == "/_sim/state":
                return self._send(200, json.dumps(STATE).encode(), "application/json")
            m = re.fullmatch(r"/movies/[^/]+/[^/]+/buytickets/(ET\d+)/(\d{8})", path)
            if m:
                if m.group(1) != EVENT:
                    return self._send(404, b"no such movie", "text/plain")
                return self._send(200, _html(movie_state(m.group(2))), "text/html")
            m = re.fullmatch(r"/cinemas/[^/]+/[^/]+/buytickets/([A-Z0-9]+)/(\d{8})", path)
            if m:
                if m.group(1) != VENUE:
                    return self._send(404, b"no such cinema", "text/plain")
                return self._send(200, _html(venue_state(m.group(2))), "text/html")
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        """Change the simulator state, or answer a seat-layout request (encrypted like the real one)."""
        self._log()
        path = urlparse(self.path).path
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        with LOCK:
            if path == "/_sim/state":
                upd = json.loads(raw or b"{}")
                for k in ("open", "sold_out", "free"):
                    if k in upd:
                        STATE[k] = upd[k]
                return self._send(200, json.dumps(STATE).encode(), "application/json")
            if path == "/doTrans.aspx":
                form = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
                sid = form.get("strParam1", "")
                if not STATE["open"] or sid not in {s["id"] for s in SESSIONS} or form.get("strVenueCode") != VENUE:
                    body = {"BookMyShow": {"blnSuccess": "false", "strException": "Session not available", "strData": ""}}
                else:
                    body = {"BookMyShow": {"blnSuccess": "true", "strException": "",
                                           "strData": encrypt_layout(seat_layout(sid))}}
                return self._send(200, json.dumps(body).encode(), "application/json")
        self._send(404, b"not found", "text/plain")


def serve(port: int) -> ThreadingHTTPServer:
    """Start the simulator in a background thread (port 0 = any free port); used by tests."""
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main():
    """Run the simulator standalone: python -m sim.fake_bms --port 8790"""
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8790)
    a = ap.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"Simulated BookMyShow on http://127.0.0.1:{a.port}  movie link: "
          f"https://in.bookmyshow.com/movies/{CITY}/simulated-blockbuster/buytickets/{EVENT}/{sim_date()}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
