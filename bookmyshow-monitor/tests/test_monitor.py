import os
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import notify  # noqa: E402
from server.bms import BmsClient, Seat, parse_link  # noqa: E402
from server.db import DB  # noqa: E402
from server.filters import Filters, FilterError, normalize, seat_blocks  # noqa: E402
from server.monitor import Monitor  # noqa: E402
from sim import fake_bms  # noqa: E402


class LinkTests(unittest.TestCase):
    """Pasted links are understood, and alert deep links survive encoding."""

    def test_link_shapes(self):
        p = parse_link("https://in.bookmyshow.com/movies/hyderabad/dune-part-three/buytickets/ET00491771/20261231")
        self.assertEqual((p.kind, p.city, p.slug, p.event_code, p.date_code),
                         ("movie", "hyderabad", "dune-part-three", "ET00491771", "20261231"))
        p = parse_link("Check this https://in.bookmyshow.com/hyderabad/movies/dune-part-three/ET00491771 !")
        self.assertEqual((p.kind, p.city, p.slug, p.event_code), ("movie", "hyderabad", "dune-part-three", "ET00491771"))
        p = parse_link("https://in.bookmyshow.com/cinemas/hyderabad/prasads-multiplex-hyderabad/buytickets/PRHN/20261231")
        self.assertEqual((p.kind, p.city, p.venue_code, p.date_code), ("cinema", "hyderabad", "PRHN", "20261231"))
        p = parse_link("https://in.bookmyshow.com/movies/hyderabad/seat-layout/ET00491771/PRHN/260773/20261231")
        self.assertEqual((p.kind, p.event_code, p.venue_code, p.session_id, p.date_code),
                         ("seat", "ET00491771", "PRHN", "260773", "20261231"))
        for bad in ("https://example.com/movies/x/ET00491771", "https://in.bookmyshow.com/explore/home", ""):
            with self.assertRaises(ValueError):
                parse_link(bad)

    def test_app_link_round_trip(self):
        seat = "https://in.bookmyshow.com/movies/hyderabad/seat-layout/ET1/V/1/20270101"
        link = notify.app_link(seat, "https://in.bookmyshow.com/x?a=1&b=2")
        q = parse_qs(urlparse(link).query)
        self.assertTrue(link.startswith("bmsmon://open?"))
        self.assertEqual(q["seat"][0], seat)
        self.assertEqual(q["show"][0], "https://in.bookmyshow.com/x?a=1&b=2")


class FilterTests(unittest.TestCase):
    """Show filters and the consecutive-seat finder."""

    def _row(self, row, free_numbers, n=12, aisle_after=None):
        # Build one row of n seats; `aisle_after` leaves an empty grid column after that seat.
        seats, col = [], 0
        for i in range(1, n + 1):
            seats.append(Seat(row, str(i), col, i in free_numbers))
            col += 2 if aisle_after == i else 1
        return seats

    def test_consecutive_respects_aisles_rows_and_range(self):
        seats = self._row("H", {3, 4, 5, 6, 7, 10}, aisle_after=5) + self._row("J", {1, 2, 3})
        f = Filters.from_dict(normalize({"rows": "H", "min_consecutive": "2"}))
        self.assertEqual([[s.label for s in b] for b in seat_blocks(seats, f)], [["H3", "H4", "H5"], ["H6", "H7"]])
        f = Filters.from_dict(normalize({"rows": "G-J", "seat_range": "4-12", "min_consecutive": "3"}))
        self.assertEqual([[s.label for s in b] for b in seat_blocks(seats, f)], [])
        f = Filters.from_dict(normalize({"seat_range": "1-3", "min_consecutive": "3"}))
        self.assertEqual([[s.label for s in b] for b in seat_blocks(seats, f)], [["J1", "J2", "J3"]])

    def test_show_filters(self):
        f = Filters.from_dict(normalize({"date_from": "2027-01-05", "times": "18:00-22:00, 10:15 PM"}))
        self.assertTrue(f.date_ok("20270105"))
        self.assertFalse(f.date_ok("20270106"))
        self.assertTrue(f.time_ok("1930"))
        self.assertTrue(f.time_ok("2215"))
        self.assertFalse(f.time_ok("2230"))
        with self.assertRaises(FilterError):
            normalize({"times": "late evening"})
        with self.assertRaises(FilterError):
            normalize({"min_consecutive": "0"})


class MonitorFlowTests(unittest.TestCase):
    """Simulated BookMyShow -> monitor -> notification payload, without network access."""

    @classmethod
    def setUpClass(cls):
        # One simulator for all tests in this class, on a free port.
        cls.srv = fake_bms.serve(0)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        # Fresh simulator state and a fresh database per test; notifications go into self.sent.
        fake_bms.STATE.update(open=False, sold_out={}, free={}, requests=[])
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        self.sent = []
        self.monitor = self._monitor()

    def tearDown(self):
        self.monitor.db.conn.close()
        self.tmp.cleanup()

    def _monitor(self, base=None):
        # A Monitor pointed at the simulator (or another base URL) that records instead of sending.
        client = BmsClient(base or self.base, (base or self.base) + "/doTrans.aspx", min_interval=0, timeout=5)
        return Monitor(DB(self.db_path), client, publisher=lambda server, payload, token="": self.sent.append(payload))

    def _add(self, url, **filters):
        # Add a watch straight into the DB, like the dashboard's "Add watch" does.
        p = parse_link(url)
        return self.monitor.db.add_watch(url, "", p.kind, p.to_dict(), normalize(filters))

    def movie_url(self):
        # Link to the simulated movie's showtimes page.
        return f"https://in.bookmyshow.com/movies/hyderabad/simulated-blockbuster/buytickets/{fake_bms.EVENT}/{fake_bms.sim_date()}"

    def test_opening_seats_reopen_dedup_and_restart(self):
        wid = self._add(self.movie_url(), rows="H", min_consecutive="2")
        r = self.monitor.check_watch(wid)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.sent, [])
        self.assertIn("waiting", r["summary"])

        # Bookings open: one showtime alert per session, sent from the listing alone.
        fake_bms.STATE["open"] = True
        self.assertTrue(self.monitor.check_watch(wid)["ok"])
        self.assertEqual([p["title"] for p in self.sent], ["Showtime open: Simulated Blockbuster"] * 2)
        first = self.sent[0]
        self.assertEqual(first["priority"], 5)
        self.assertIn("Theatre: Sim Cinemas: Hyderabad", first["message"])
        self.assertIn("Screen: SCREEN 4 · IMAX", first["message"])
        self.assertIn("Time: 07:30 PM IST", first["message"])
        seat_url = (f"https://in.bookmyshow.com/movies/hyderabad/seat-layout/{fake_bms.EVENT}/SIMV/90001/"
                    f"{fake_bms.sim_date()}")
        q = parse_qs(urlparse(first["click"]).query)
        self.assertEqual(q["seat"][0], seat_url)
        self.assertTrue(q["show"][0].endswith(f"/buytickets/{fake_bms.EVENT}/{fake_bms.sim_date()}"))
        self.assertEqual(first["actions"][0]["label"], "Open in BookMyShow")
        self.assertEqual(first["actions"][0]["url"], first["click"])
        self.assertEqual(first["actions"][1]["url"], seat_url)

        # No change: nothing new.
        self.sent.clear()
        self.monitor.check_watch(wid)
        self.assertEqual(self.sent, [])

        # Seats free up: H10/H11 are split by an aisle, so only H5-H6 and H9-H10 qualify.
        fake_bms.STATE["free"] = {"90001": ["H5", "H6", "H9", "H10", "H11", "J1", "J2"]}
        self.monitor.check_watch(wid)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["title"], "Seats available: Simulated Blockbuster")
        self.assertIn("Seats (verified): H5–H6 (2), H9–H10 (2)", self.sent[0]["message"])
        self.sent.clear()
        self.monitor.check_watch(wid)
        self.assertEqual(self.sent, [])

        # Sold out, then reopened: exactly one reopen alert.
        fake_bms.STATE["sold_out"] = {"90002": True}
        self.monitor.check_watch(wid)
        self.assertEqual(self.sent, [])
        fake_bms.STATE["sold_out"] = {}
        self.monitor.check_watch(wid)
        self.assertEqual([p["title"] for p in self.sent], ["Sold-out show reopened: Simulated Blockbuster"])
        self.assertIn("10:15 PM IST", self.sent[0]["message"])

        # Restart with the same database: still deduplicated.
        self.sent.clear()
        self.monitor.db.conn.close()
        self.monitor = self._monitor()
        self.monitor.check_watch(wid)
        self.assertEqual(self.sent, [])
        w = self.monitor.db.watch(wid)
        self.assertEqual(w["status"], "ok")
        self.assertEqual(w["label"], "Simulated Blockbuster")

    def test_screen_and_time_filters_and_seat_link_watch(self):
        fake_bms.STATE["open"] = True
        wid = self._add(self.movie_url(), screens="screen 2")
        self.monitor.check_watch(wid)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("10:15 PM IST", self.sent[0]["message"])

        self.sent.clear()
        seat_link = (f"https://in.bookmyshow.com/movies/hyderabad/seat-layout/{fake_bms.EVENT}/SIMV/90001/"
                     f"{fake_bms.sim_date()}")
        sid = self._add(seat_link)
        self.monitor.check_watch(sid)
        self.assertEqual(self.sent, [])     # fully booked: no free seats
        fake_bms.STATE["free"] = {"90001": ["K20"]}
        self.monitor.check_watch(sid)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("K20", self.sent[0]["message"])
        self.assertIn("Screen: SCREEN 4", self.sent[0]["message"])
        self.assertEqual(parse_qs(urlparse(self.sent[0]["click"]).query)["seat"][0], seat_link)

    def test_failures_are_reported_and_notified_once(self):
        wid = self._add(self.movie_url())
        fake_bms.STATE["open"] = False
        self.monitor.check_watch(wid)
        ok_at = self.monitor.db.watch(wid)["last_success_at"]
        self.monitor.db.conn.close()
        self.monitor = self._monitor(base="http://127.0.0.1:9")  # nothing listens there
        for _ in range(4):
            r = self.monitor.check_watch(wid)
            self.assertFalse(r["ok"])
        w = self.monitor.db.watch(wid)
        self.assertEqual(w["status"], "error")
        self.assertEqual(w["failures"], 4)
        self.assertIn("network error", w["last_error"])
        self.assertEqual(w["last_success_at"], ok_at)
        self.assertEqual([p["title"] for p in self.sent], [f"Check failing: {w['label'] or w['url']}"[:120]])


if __name__ == "__main__":
    unittest.main()
