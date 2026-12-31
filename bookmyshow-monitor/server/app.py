"""BookMyShow Monitor: local dashboard + JSON API + background checker.

Run:  python -m server.app   (from the project folder)
Env:  BMS_HOST (127.0.0.1), BMS_PORT (8787), BMS_DB (data/monitor.db),
      BMS_BASE_URL / BMS_SEAT_SERVICE (point checks at the simulator), BMS_MIN_INTERVAL (15)
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from .bms import PUBLIC_BASE, SEAT_SERVICE, BmsClient, parse_link
from .db import DB
from .filters import FilterError, normalize
from .monitor import Monitor

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
SEAT_ONLY = ("rows", "seat_range", "min_consecutive")
SETTING_KEYS = {"interval_seconds", "ntfy_server", "ntfy_topic", "ntfy_token", "priority",
                "notify_failures", "failure_threshold"}


class ApiError(Exception):
    """An error meant for the browser: carries the HTTP status code to answer with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def build_watch_fields(body: dict) -> dict:
    """Validate a new/edited watch from the dashboard: parse the BookMyShow link (movie, cinema or
    seat layout) and normalise the filters. Seat-layout watches keep only the seat filters, because
    the date/time/screen are already fixed by the link."""
    url = str(body.get("url") or "").strip()
    try:
        link = parse_link(url)
    except ValueError as e:
        raise ApiError(400, str(e))
    try:
        filters = normalize(body.get("filters") or {})
    except FilterError as e:
        raise ApiError(400, str(e))
    if link.kind == "seat":
        filters = {k: (v if k in SEAT_ONLY else "") for k, v in filters.items()}
    return {"url": url, "kind": link.kind, "link": link.to_dict(), "filters": filters}


class App:
    """The JSON API behind the dashboard. Knows nothing about HTTP; `handle()` gets the method,
    path and parsed body and returns a Python object that the handler turns into JSON."""

    def __init__(self, db: DB, monitor: Monitor):
        self.db = db
        self.monitor = monitor

    def state(self) -> dict:
        """Everything the dashboard draws, in one response (polled every 3 s): settings (token
        hidden), watches with their latest matches/status/next-check countdown, and recent alerts."""
        settings = self.db.settings()
        settings["ntfy_token"] = "••••" if settings.get("ntfy_token") else ""
        watches = []
        for w in self.db.watches():
            st = w.pop("state") or {}
            w["matches"] = st.get("matches", [])
            w["meta"] = st.get("meta", {})
            w["next_check_in"] = self.monitor.next_check_in(w["id"]) if w["enabled"] else None
            w["checking"] = self.monitor.current == w["id"]
            watches.append(w)
        return {"settings": settings, "watches": watches, "alerts": self.db.alerts(40),
                "interval": self.monitor.interval(), "min_interval": self.monitor.min_interval}

    def handle(self, method: str, path: str, body: dict):
        """Route one API call. Endpoints:
          GET    /api/state                 dashboard data
          POST   /api/parse                 preview what a pasted link is
          POST   /api/watches               add a watch (and check it right away)
          PUT    /api/watches/<id>          rename, pause/resume or change filters
          DELETE /api/watches/<id>          remove a watch
          POST   /api/watches/<id>/check    run a check now and return the result
          GET    /api/watches/<id>/checks   recent check history
          PUT    /api/settings              interval, ntfy server/topic/token, priority, ...
          POST   /api/test-notification     send a sample alert to the phone"""
        if path == "/api/state" and method == "GET":
            return self.state()
        if path == "/api/parse" and method == "POST":
            try:
                return parse_link(str(body.get("url") or "")).to_dict()
            except ValueError as e:
                raise ApiError(400, str(e))
        if path == "/api/watches" and method == "POST":
            f = build_watch_fields(body)
            wid = self.db.add_watch(f["url"], str(body.get("label") or "").strip()[:120], f["kind"], f["link"],
                                    f["filters"])
            self.monitor.wake(wid)
            return self.db.watch(wid)
        m = re.fullmatch(r"/api/watches/(\d+)(/check|/checks)?", path)
        if m:
            wid = int(m.group(1))
            w = self.db.watch(wid)
            if not w:
                raise ApiError(404, "watch not found")
            if m.group(2) == "/check" and method == "POST":
                return self.monitor.check_watch(wid)
            if m.group(2) == "/checks" and method == "GET":
                return self.db.checks(wid)
            if not m.group(2) and method == "DELETE":
                self.db.delete_watch(wid)
                return {"ok": True}
            if not m.group(2) and method == "PUT":
                fields = {}
                if "label" in body:
                    fields["label"] = str(body["label"] or "").strip()[:120]
                if "enabled" in body:
                    fields["enabled"] = bool(body["enabled"])
                if "filters" in body:
                    f = build_watch_fields({"url": w["url"], "filters": body["filters"]})
                    fields["filters"] = f["filters"]
                    state = w["state"] or {}
                    state.pop("matches", None)
                    fields["state"] = state
                self.db.update_watch(wid, **fields)
                if fields.get("enabled") or "filters" in fields:
                    self.monitor.wake(wid)
                return self.db.watch(wid)
        if path == "/api/settings" and method == "PUT":
            for k, v in body.items():
                if k not in SETTING_KEYS:
                    continue
                v = str(v).strip()
                if k == "ntfy_token" and v == "••••":
                    continue
                if k == "interval_seconds" and (not v.isdigit() or int(v) < self.monitor.min_interval):
                    raise ApiError(400, f"Interval must be at least {self.monitor.min_interval} seconds")
                if k == "priority" and v not in {"1", "2", "3", "4", "5"}:
                    raise ApiError(400, "Priority must be 1-5")
                if k == "failure_threshold" and (not v.isdigit() or int(v) < 1):
                    raise ApiError(400, "Failure threshold must be a positive number")
                if k == "ntfy_server" and not re.match(r"^https?://", v):
                    raise ApiError(400, "ntfy server must start with https://")
                if k == "ntfy_topic" and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", v):
                    raise ApiError(400, "ntfy topic may only contain letters, digits, - and _")
                self.db.set_setting(k, v)
            self.monitor.wake()
            return self.db.settings() | {"ntfy_token": "••••" if self.db.get_setting("ntfy_token") else ""}
        if path == "/api/test-notification" and method == "POST":
            a = self.monitor.send_test()
            if not a.get("sent_at"):
                raise ApiError(502, f"ntfy did not accept the test: {a.get('error') or 'unknown error'}")
            return a
        raise ApiError(404, "not found")


def make_handler(app: App):
    """Build the http.server request handler class (bound to our App). It serves the static
    dashboard files from web/ and forwards /api/* calls to App.handle()."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "BMSMonitor/1.0"

        def log_message(self, fmt, *args):
            # Keep per-request access logs quiet (debug level only).
            logging.getLogger("http").debug(fmt, *args)

        def _send(self, status: int, data: bytes, ctype: str):
            """Write a complete HTTP response (no caching, no MIME sniffing)."""
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def _json(self, status: int, obj):
            """Send a Python object as a JSON response."""
            self._send(status, json.dumps(obj, default=str).encode(), "application/json")

        def _api(self, method: str):
            """Read the JSON body, call App.handle() and turn exceptions into JSON errors.
            Writes must be application/json: a malicious web page can't send that cross-site
            without the browser blocking it, which protects the local API from CSRF."""
            path = urlparse(self.path).path
            body = {}
            if method in ("POST", "PUT"):
                if "application/json" not in (self.headers.get("Content-Type") or ""):
                    return self._json(415, {"error": "JSON body required"})
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                except ValueError:
                    return self._json(400, {"error": "invalid JSON"})
            try:
                self._json(200, app.handle(method, path, body if isinstance(body, dict) else {}))
            except ApiError as e:
                self._json(e.status, {"error": str(e)})
            except Exception as e:
                logging.exception("api error")
                self._json(500, {"error": f"internal error: {e}"})

        def do_GET(self):
            """API calls go to _api(); anything else is a file from web/ (path traversal blocked)."""
            path = urlparse(self.path).path
            if path.startswith("/api/"):
                return self._api("GET")
            name = "index.html" if path in ("/", "") else path.lstrip("/")
            f = (WEB / name).resolve()
            if WEB.resolve() not in f.parents or not f.is_file():
                return self._send(404, b"not found", "text/plain")
            ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            self._send(200, f.read_bytes(), ctype)

        def do_POST(self):
            self._api("POST")

        def do_PUT(self):
            self._api("PUT")

        def do_DELETE(self):
            self._api("DELETE")

    return Handler


def main():
    """Program entry point: open the SQLite DB, create the BookMyShow client, start the
    background Monitor thread, then serve the dashboard until Ctrl+C.
    Environment variables let the simulator/tests point it at a fake BookMyShow."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    host = os.environ.get("BMS_HOST", "127.0.0.1")
    port = int(os.environ.get("BMS_PORT", "8787"))
    db_path = Path(os.environ.get("BMS_DB", str(ROOT / "data" / "monitor.db")))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = DB(str(db_path))
    client = BmsClient(os.environ.get("BMS_BASE_URL", PUBLIC_BASE), os.environ.get("BMS_SEAT_SERVICE", SEAT_SERVICE),
                       min_interval=float(os.environ.get("BMS_REQUEST_GAP", "1.5")))
    monitor = Monitor(db, client, min_interval=int(os.environ.get("BMS_MIN_INTERVAL", "15")))
    monitor.start()
    server = ThreadingHTTPServer((host, port), make_handler(App(db, monitor)))
    logging.info("Dashboard: http://%s:%d  (db: %s, BookMyShow: %s)", host, port, db_path, client.base_url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        monitor.stop()
        server.server_close()


if __name__ == "__main__":
    sys.exit(main())
