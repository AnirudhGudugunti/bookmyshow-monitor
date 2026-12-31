"""The watch checker and background scheduler.

Each check reads the BookMyShow listing for the watch, compares every matching session with
what the previous check saw (kept in watches.state) and raises alerts for:
  * showtime  - a matching session appears on the listing and is bookable
  * reopen    - a session previously seen sold out is bookable again
  * seats     - the seat layout shows free seats matching the row / seat-range /
                consecutive-seat filters that weren't free on the previous check
Alerts carry a dedup key and are stored with UNIQUE(watch_id, dedup_key), so a given
opening is notified once even across restarts. Listing alerts are published before any
seat layout is read, so a showtime alert goes out as soon as the listing confirms it.
"""
from __future__ import annotations

import hashlib
import logging
import random
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from . import notify
from .bms import (AVAILABILITY, BmsClient, BmsError, Show, cinema_showtimes_url, movie_showtimes_url,
                  seat_layout_url)
from .db import DB
from .filters import Filters, describe_blocks, seat_blocks, seat_sort_key
from .timeutil import fmt_date, fmt_time, iso_now, now_ist

log = logging.getLogger("monitor")

MAX_DATES = 7              # listing pages per check (one per date)
MAX_SEAT_CHECKS = 6        # seat layouts read per check
MAX_ENRICH = 6             # cinema pages read per check to learn screen names (movie links)
MAX_ALERTS_PER_CHECK = 5   # individual notifications per check; the rest go in one summary
MIN_INTERVAL = 15
TITLES = {"showtime": "Showtime open", "reopen": "Sold-out show reopened", "seats": "Seats available"}
TAGS = {"showtime": ["movie_camera", "tada"], "reopen": ["movie_camera", "recycle"],
        "seats": ["movie_camera", "seat"]}


class Monitor:
    """Runs checks in a background thread and turns changes into ntfy alerts."""

    def __init__(self, db: DB, client: BmsClient, publisher: Callable = notify.publish,
                 min_interval: int = MIN_INTERVAL):
        # `publisher` is swappable so tests can capture notifications instead of sending them.
        self.db = db
        self.client = client
        self.publisher = publisher
        self.min_interval = min_interval
        self._due: dict[int, float] = {}          # watch id -> monotonic time of its next check
        self._check_lock = threading.Lock()       # one check at a time (scheduler or "Check now")
        self._wake = threading.Event()            # set to make the loop look at due watches now
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_retry = 0.0
        self.current: Optional[int] = None        # watch being checked (shown as "checking…")

    # ------------------------------------------------------------------ scheduler
    def interval(self) -> int:
        """Check interval from settings, never below the minimum."""
        try:
            return max(self.min_interval, int(self.db.get_setting("interval_seconds")))
        except ValueError:
            return 60

    def start(self) -> None:
        """Start the background scheduler thread (daemon: dies with the program)."""
        self._thread = threading.Thread(target=self._loop, name="monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Ask the scheduler loop to exit."""
        self._stop.set()
        self._wake.set()

    def wake(self, wid: Optional[int] = None) -> None:
        """Make a watch due immediately (after add/edit/resume) and nudge the loop."""
        if wid is not None:
            self._due[wid] = 0
        self._wake.set()

    def next_check_in(self, wid: int) -> Optional[int]:
        """Seconds until a watch's next check (for the dashboard countdown)."""
        due = self._due.get(wid)
        return None if due is None else max(0, int(due - time.monotonic()))

    def _loop(self) -> None:
        """Scheduler: every second, retry undelivered alerts (every 30 s) and check each enabled
        watch whose time has come; then schedule its next check at interval ±10% (jitter, so
        requests don't look robotic)."""
        while not self._stop.is_set():
            try:
                if time.monotonic() - self._last_retry > 30:
                    self._last_retry = time.monotonic()
                    self.retry_unsent()
                for w in self.db.watches():
                    if self._stop.is_set():
                        break
                    if not w["enabled"]:
                        continue
                    if time.monotonic() >= self._due.get(w["id"], 0):
                        self.check_watch(w["id"])
                        self._due[w["id"]] = time.monotonic() + self.interval() * random.uniform(0.9, 1.1)
            except Exception:
                log.error("scheduler error: %s", traceback.format_exc())
            self._wake.wait(1)
            self._wake.clear()

    # ------------------------------------------------------------------ notifications
    def _send(self, aid: int, alert: dict, tags: list[str]) -> None:
        """Publish one stored alert to ntfy and record success/failure on it."""
        s = self.db.settings()
        payload = notify.build_payload(s["ntfy_topic"], alert["title"], alert["message"], alert["priority"],
                                       alert["app_link"], alert["web_link"], tags)
        try:
            self.publisher(s["ntfy_server"], payload, s.get("ntfy_token", ""))
            self.db.mark_alert(aid, True)
        except Exception as e:
            log.warning("ntfy publish failed: %s", e)
            self.db.mark_alert(aid, False, str(e))

    def retry_unsent(self) -> None:
        """Resend alerts ntfy didn't accept earlier (older than 20 s, so in-flight ones are skipped)."""
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=20)).isoformat(timespec="seconds")
        with self._check_lock:
            for a in self.db.unsent_alerts(older_than=cutoff):
                self._send(a["id"], a, TAGS.get(a["kind"], ["movie_camera"]))

    def raise_alert(self, wid: Optional[int], key: str, kind: str, title: str, message: str,
                    app_link: str = "", web_link: str = "", priority: Optional[int] = None,
                    batched: bool = False) -> Optional[int]:
        """Store an alert under its dedup key and send it. If the key already exists (same opening
        seen before) nothing happens and None is returned: this is the de-duplication."""
        prio = priority if priority is not None else int(self.db.get_setting("priority") or 5)
        aid = self.db.reserve_alert(wid, key, kind, title, message, app_link, web_link, prio, batched)
        if aid and not batched:
            self._send(aid, {"title": title, "message": message, "priority": prio,
                             "app_link": app_link, "web_link": web_link}, TAGS.get(kind, ["warning"]))
        return aid

    def send_test(self) -> dict:
        """Dashboard's test button: a sample alert reusing the latest real alert's links (so the
        phone hand-off can be tried on a real seat layout), or sample links if there are none."""
        last = next((a for a in self.db.alerts(20) if a["app_link"] and a["kind"] in TITLES), None)
        seat = "https://in.bookmyshow.com/movies/hyderabad/seat-layout/ET00000000/TEST/0/20270101"
        show = "https://in.bookmyshow.com/explore/movies-hyderabad"
        app = last["app_link"] if last else notify.app_link(seat, show)
        web = last["web_link"] if last else show
        msg = ("This is a test from BookMyShow Monitor.\nTheatre: Example Cinemas\nScreen: SCREEN 1\n"
               f"Date: {fmt_date(now_ist().strftime('%Y%m%d'))}\nTime: 07:30 PM IST\nSeats (verified): H10–H13 (4)\n"
               "Tap 'Open in BookMyShow' to test the hand-off.")
        key = f"test:{int(time.time() * 1000)}"
        aid = self.raise_alert(None, key, "test", "Test alert: BookMyShow Monitor", msg, app, web)
        return self.db.alert(aid) if aid else {}

    # ------------------------------------------------------------------ checks
    def check_watch(self, wid: int) -> dict:
        """Run one check for a watch (used by the scheduler and the "Check now" button).
        Never raises: unexpected errors are recorded as a failed check."""
        with self._check_lock:
            w = self.db.watch(wid)
            if not w:
                return {"ok": False, "error": "watch not found"}
            self.current = wid
            try:
                return self._check(w)
            except Exception as e:  # never let one watch kill the scheduler
                log.error("check %s crashed: %s", wid, traceback.format_exc())
                return self._finish(w, w["state"] or {}, [f"internal error: {e}"], "Check crashed")
            finally:
                self.current = None

    def _check(self, w: dict) -> dict:
        """The actual check, in four steps (see the numbered comments below).
        `state` is this watch's memory from earlier checks, saved back to SQLite at the end:
          sessions[session_id] = {avail, date, reopens, seats, ...}  what each show looked like
          screens[session_id]  = "SCREEN 4"                        cached screen names
          meta                 = movie/theatre names for labels"""
        link, kind = w["link"], w["kind"]
        flt = Filters.from_dict(w["filters"])
        state = w["state"] or {}
        sessions: dict = state.setdefault("sessions", {})
        screens: dict = state.setdefault("screens", {})
        meta: dict = state.setdefault("meta", {})
        errors: list[str] = []
        today = now_ist().strftime("%Y%m%d")

        # ---- 1. listing
        # Read the showtimes page(s) and keep only shows that pass the filters. Movie pages don't
        # include screen names, so if the user filters by screen we look them up on cinema pages.
        if kind == "seat":
            shows = self._seat_show(link, meta, errors)
        else:
            shows = self._listing(w, flt, today, errors)
            if shows is None:
                return self._finish(w, state, errors, "Listing could not be read")
        if kind == "movie":
            self._apply_screens(shows, screens)
            if flt.screens:
                pending = [s for s in shows if s.session_id not in screens and flt.show_ok(s, kind, False)]
                self._enrich(link, pending, screens, errors)
        matched = shows if kind == "seat" else sorted(
            (s for s in shows if flt.show_ok(s, kind)), key=lambda s: (s.date_code, s.time_code))

        # ---- 2. listing transitions -> alerts, published immediately
        # Compare each show with what we remembered:
        #   never seen + bookable          -> "showtime" alert (key show:<session>, sent once ever)
        #   was sold out ("0"), now not    -> "reopen" alert   (key counts reopenings, so a second
        #                                     sell-out-and-reopen alerts again)
        events = []
        for s in matched:
            prev = sessions.get(s.session_id)
            if prev is None:
                sessions[s.session_id] = {"avail": s.avail, "date": s.date_code, "reopens": 0, "seats": None}
                if not s.sold_out and kind != "seat":
                    events.append(("showtime", s, f"show:{s.session_id}"))
            else:
                if prev.get("avail") == "0" and s.avail and not s.sold_out:
                    prev["reopens"] = prev.get("reopens", 0) + 1
                    events.append(("reopen", s, f"reopen:{s.session_id}:{prev['reopens']}"))
                prev["avail"] = s.avail or prev.get("avail", "")
        if events and kind == "movie":
            # Look up screen names only for shows we're about to announce (keeps requests low).
            self._enrich(link, [s for _, s, _ in events[:MAX_ALERTS_PER_CHECK] if s.session_id not in screens],
                         screens, None)
            self._apply_screens([s for _, s, _ in events], screens)
        self._emit(w, link, events, {})  # sent now, before any slow seat-layout reads

        # ---- 3. seat layouts
        # Only if seat filters are set (or it's a seat-layout link). Read up to MAX_SEAT_CHECKS
        # layouts, least recently checked first, find matching blocks, and alert when the matching
        # set contains seats that weren't free last time (key = hash of the seat list).
        seat_info = {}
        if kind == "seat" or flt.wants_seats:
            seat_events = []
            targets = [s for s in matched if kind == "seat" or not s.sold_out]
            targets.sort(key=lambda s: sessions[s.session_id].get("seat_at", ""))
            for s in targets[:MAX_SEAT_CHECKS]:
                rec = sessions[s.session_id]
                try:
                    seats = self.client.seat_layout(s.venue_code, s.session_id, self._seat_url(link, s))
                except BmsError as e:
                    errors.append(f"seats {s.time_label} {s.venue_name}: {e}")
                    continue
                rec["seat_at"] = iso_now()
                blocks = seat_blocks(seats, flt)
                labels = sorted({x.label for b in blocks for x in b}, key=seat_sort_key)
                prev = set(rec.get("seats") or [])
                new = set(labels) - prev
                if labels and new and (flt.wants_seats or not prev):
                    digest = hashlib.sha1(",".join(labels).encode()).hexdigest()[:12]
                    seat_events.append(("seats", s, f"seats:{s.session_id}:{digest}"))
                    seat_info[s.session_id] = blocks
                rec["seats"] = labels[:500]
                rec["free_total"] = sum(1 for x in seats if x.free)
                rec["blocks"] = describe_blocks(blocks) if blocks else ""
            self._emit(w, link, seat_events, seat_info)

        # ---- 4. bookkeeping
        # Forget past dates, store the matches table for the dashboard and build the status line.
        for sid in [k for k, v in sessions.items() if v.get("date", "99999999") < today]:
            sessions.pop(sid, None)
            screens.pop(sid, None)
        state["matches"] = [self._match_row(s, sessions.get(s.session_id, {}), link) for s in matched[:40]]
        if matched:
            meta.setdefault("movie", matched[0].movie)
            meta.setdefault("venue", matched[0].venue_name)
        open_n = sum(1 for s in matched if not s.sold_out)
        summary = f"{len(matched)} matching show{'s' if len(matched) != 1 else ''}"
        if matched:
            summary += f" ({open_n} bookable, {len(matched) - open_n} sold out)"
        elif kind != "seat":
            summary += " — waiting for a matching showtime"
        seat_hits = [v.get("blocks") for v in sessions.values() if v.get("blocks")]
        if kind == "seat" or flt.wants_seats:
            summary += f" · matching seats in {len(seat_hits)} show(s)" if seat_hits else " · no matching seats yet"
        return self._finish(w, state, errors, summary)

    def _finish(self, w: dict, state: dict, errors: list[str], summary: str) -> dict:
        """Save the check's outcome: status ok/error, last_success_at (only when nothing failed),
        failure streak, auto label, history row; and send one "Check failing" alert when the
        streak reaches the threshold (re-armed after the watch recovers)."""
        ok = not errors
        fields = {"last_check_at": iso_now(), "state": state, "summary": summary,
                  "status": "ok" if ok else "error", "last_error": "; ".join(errors)[:1000]}
        failures = 0 if ok else int(w.get("failures") or 0) + 1
        fields["failures"] = failures
        if ok:
            fields["last_success_at"] = iso_now()
            if int(w.get("failures") or 0) >= self._fail_threshold():
                state["fail_epoch"] = state.get("fail_epoch", 0) + 1
        if not w.get("label") and state.get("meta"):
            fields["label"] = state["meta"].get("movie") if w["kind"] == "movie" else \
                " · ".join(x for x in (state["meta"].get("venue"), state["meta"].get("movie")) if x)
        self.db.update_watch(w["id"], **fields)
        self.db.add_check(w["id"], ok, summary if ok else "; ".join(errors))
        if not ok and failures == self._fail_threshold() and self.db.get_setting("notify_failures") == "1":
            label = w.get("label") or fields.get("label") or w["url"]
            self.raise_alert(w["id"], f"fail:{state.get('fail_epoch', 0)}", "failure",
                             f"Check failing: {label}"[:120],
                             f"{failures} checks in a row failed.\nLast error: {errors[0][:300]}", priority=3)
        return {"ok": ok, "summary": summary, "errors": errors}

    def _fail_threshold(self) -> int:
        """How many failures in a row before a "Check failing" notification."""
        try:
            return max(1, int(self.db.get_setting("failure_threshold")))
        except ValueError:
            return 3

    # ------------------------------------------------------------------ listing helpers
    def _fetch(self, link: dict, kind: str, date_code: str):
        """Read the right listing page (movie or cinema) for one date."""
        if kind == "movie":
            return self.client.movie_listing(link["city"], link["slug"], link["event_code"], date_code)
        return self.client.cinema_listing(link["city"], link["slug"], link["venue_code"], date_code)

    def _listing(self, w: dict, flt: Filters, today: str, errors: list[str]) -> Optional[list[Show]]:
        """All shows within the date filter: read the first date's page, learn which dates are
        on sale from its date strip, then read those dates too (up to MAX_DATES pages).
        Returns None if even the first page failed (the whole check is then a failure)."""
        link, kind = w["link"], w["kind"]
        first = max(flt.date_from or today, today)
        try:
            listing = self._fetch(link, kind, first)
        except BmsError as e:
            errors.append(f"{fmt_date(first)}: {e}")
            return None
        found = {s.session_id: s for s in listing.shows if flt.date_ok(s.date_code)}
        # Only trust the "served date" substitution when the page really carries that date's shows.
        fetched = {first} | ({listing.served_date} if any(s.date_code == listing.served_date
                                                          for s in listing.shows) else set())
        more = [d for d in listing.dates if d >= today and flt.date_ok(d) and d not in fetched]
        for d in more[:MAX_DATES - 1]:
            try:
                extra = self._fetch(link, kind, d)
            except BmsError as e:
                errors.append(f"{fmt_date(d)}: {e}")
                continue
            found.update({s.session_id: s for s in extra.shows if flt.date_ok(s.date_code)})
        return list(found.values())

    def _seat_show(self, link: dict, meta: dict, errors: list[str]) -> list[Show]:
        """The single session of a seat-layout watch, described from its cinema's listing."""
        sid = link["session_id"]
        show = None
        if link.get("city") and link.get("date_code"):
            try:
                listing = self.client.cinema_listing(link["city"], "theatre", link["venue_code"], link["date_code"])
                show = next((s for s in listing.shows if s.session_id == sid), None)
                if show is None:
                    meta["note"] = "session not on the cinema's listing (not open, cancelled or sold out)"
            except BmsError as e:
                errors.append(f"cinema listing: {e}")
        if show:
            meta.update(movie=show.movie, venue=show.venue_name, screen=show.screen, fmt=show.fmt,
                        time_code=show.time_code, time_label=show.time_label, event=show.event_code)
            meta.pop("note", None)
            return [show]
        return [Show(session_id=sid, event_code=link.get("event_code") or meta.get("event", ""),
                     movie=meta.get("movie", ""), venue_code=link["venue_code"],
                     venue_name=meta.get("venue", link["venue_code"]), date_code=link.get("date_code", ""),
                     time_code=meta.get("time_code", ""), time_label=meta.get("time_label", ""), avail="",
                     screen=meta.get("screen", ""), fmt=meta.get("fmt", ""))]

    @staticmethod
    def _apply_screens(shows: list[Show], screens: dict) -> None:
        """Fill in screen names we already learned (cache keyed by session id)."""
        for s in shows:
            if not s.screen and screens.get(s.session_id):
                s.screen = screens[s.session_id]

    def _enrich(self, link: dict, shows: list[Show], screens: dict, errors: Optional[list[str]]) -> None:
        """Learn screen names for movie-link shows from their cinemas' listings (cached per session)."""
        pairs = []
        for s in shows:
            if (s.venue_code, s.date_code) not in pairs:
                pairs.append((s.venue_code, s.date_code))
        for venue, date in pairs[:MAX_ENRICH]:
            try:
                listing = self.client.cinema_listing(link["city"], "theatre", venue, date)
            except BmsError as e:
                if errors is not None:
                    errors.append(f"screen names at {venue}: {e}")
                continue
            for x in listing.shows:
                if x.screen:
                    screens[x.session_id] = x.screen
        self._apply_screens(shows, screens)

    # ------------------------------------------------------------------ alert composition
    @staticmethod
    def _seat_url(link: dict, s: Show) -> str:
        """Exact seat-layout link for a show ('' if any part is unknown)."""
        if link.get("city") and s.event_code and s.venue_code and s.session_id and s.date_code:
            return seat_layout_url(link["city"], s.event_code, s.venue_code, s.session_id, s.date_code)
        return ""

    @staticmethod
    def _showtimes_url(link: dict, s: Show) -> str:
        """Fallback showtimes page for a show (movie page for movie watches, else cinema page)."""
        date = s.date_code or link.get("date_code", "")
        if link["kind"] == "movie":
            return movie_showtimes_url(link["city"], link["slug"], link["event_code"], date)
        if link.get("city"):
            return cinema_showtimes_url(link["city"], link.get("slug") or "theatre", s.venue_code, date)
        return "https://in.bookmyshow.com/"

    def _match_row(self, s: Show, rec: dict, link: dict) -> dict:
        """One row of the dashboard's "matching shows" table."""
        return {"session_id": s.session_id, "movie": s.movie, "venue": s.venue_name, "screen": s.screen,
                "fmt": s.fmt, "date": s.date_code, "time": fmt_time(s.time_code),
                "status": AVAILABILITY.get(s.avail, "unknown"), "seats": rec.get("blocks", ""),
                "free_total": rec.get("free_total"), "seat_url": self._seat_url(link, s)}

    def _compose(self, kind: str, s: Show, link: dict, blocks=None) -> tuple[str, str]:
        """Notification title and body: movie, theatre, screen, date, time in IST, and verified
        seat numbers (seat alerts) or availability (listing alerts)."""
        title = f"{TITLES[kind]}: {s.movie or 'BookMyShow'}"
        screen = " · ".join(x for x in (s.screen, s.fmt) if x) or "—"
        lines = [f"Theatre: {s.venue_name}", f"Screen: {screen}", f"Date: {fmt_date(s.date_code)}",
                 f"Time: {fmt_time(s.time_code) if s.time_code else '—'}"]
        if blocks:
            lines.append(f"Seats (verified): {describe_blocks(blocks)}")
        elif s.avail in AVAILABILITY:
            lines.append(f"Status: {AVAILABILITY[s.avail]}")
        return title[:200], "\n".join(lines)

    def _emit(self, w: dict, link: dict, events: list, seat_info: dict) -> None:
        """Turn detected events (kind, show, dedup key) into alerts. Up to MAX_ALERTS_PER_CHECK
        go out individually; if there are more (e.g. a whole movie opens at once), the extras are
        recorded as delivered and summarised in one notification so the phone isn't flooded."""
        if not events:
            return
        head, rest = events[:MAX_ALERTS_PER_CHECK], events[MAX_ALERTS_PER_CHECK:]
        if rest:
            head = events[:MAX_ALERTS_PER_CHECK - 1]
            rest = events[MAX_ALERTS_PER_CHECK - 1:]
        for kind, s, key in head:
            title, msg = self._compose(kind, s, link, seat_info.get(s.session_id) if kind == "seats" else None)
            seat_url = self._seat_url(link, s)
            show_url = self._showtimes_url(link, s)
            self.raise_alert(w["id"], key, kind, title, msg, notify.app_link(seat_url, show_url), seat_url or show_url)
        if rest:
            fresh = [e for e in rest if not self.db.alert_exists(w["id"], e[2])]
            if not fresh:
                return
            lines = []
            for kind, s, key in fresh:
                title, msg = self._compose(kind, s, link, seat_info.get(s.session_id) if kind == "seats" else None)
                seat_url = self._seat_url(link, s)
                show_url = self._showtimes_url(link, s)
                self.raise_alert(w["id"], key, kind, title, msg, notify.app_link(seat_url, show_url),
                                 seat_url or show_url, batched=True)
                lines.append(f"{TITLES[kind]}: {s.venue_name}, {fmt_date(s.date_code)} {fmt_time(s.time_code)}")
            first = fresh[0][1]
            digest = hashlib.sha1(",".join(k for _, _, k in fresh).encode()).hexdigest()[:12]
            show_url = self._showtimes_url(link, first)
            self.raise_alert(w["id"], f"batch:{digest}", "showtime",
                             f"{len(fresh)} more openings: {first.movie or 'BookMyShow'}"[:200],
                             "\n".join(lines[:12]) + (f"\n+{len(lines) - 12} more" if len(lines) > 12 else ""),
                             notify.app_link("", show_url), show_url)
