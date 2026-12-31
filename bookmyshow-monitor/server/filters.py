"""Watch filters: parsing user input and matching shows / seats against it."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Optional

from .bms import Seat, Show

FIELDS = ("date_from", "date_to", "name", "screens", "times", "rows", "seat_range", "min_consecutive")


class FilterError(ValueError):
    """A filter the user typed couldn't be understood (shown as a 400 error in the dashboard)."""


def _parse_clock(text: str) -> int:
    """'18:30', '6:30 PM', '9pm' ... -> minutes after midnight."""
    t = text.strip().upper().replace(".", ":")
    for fmt in ("%H:%M", "%I:%M %p", "%I:%M%p", "%I %p", "%I%p", "%H%M", "%H"):
        try:
            d = datetime.strptime(t, fmt)
            return d.hour * 60 + d.minute
        except ValueError:
            continue
    raise FilterError(f"Can't read time '{text}' (use 18:30, 6:30 PM or 18:00-22:00)")


def parse_times(spec: str) -> list[tuple[int, int]]:
    """'18:00-22:30, 9:45 PM' -> [(1080, 1350), (1305, 1305)]  (minute ranges; exact time = lo==hi)."""
    out = []
    for part in filter(None, (p.strip() for p in (spec or "").split(","))):
        if re.search(r"\d\s*-\s*\d", part) or re.search(r"(AM|PM)\s*-", part, re.I):
            a, b = re.split(r"\s*-\s*", part, maxsplit=1)
            lo, hi = _parse_clock(a), _parse_clock(b)
            out.append((lo, hi))
        else:
            m = _parse_clock(part)
            out.append((m, m))
    return out


def _row_key(row: str) -> tuple:
    """Sort key for row labels so 'Z' < 'AA' (shorter labels first, then alphabetical)."""
    return (len(row), row.upper())


def parse_rows(spec: str) -> list[tuple[str, str]]:
    """'H, J-L' -> [('H', 'H'), ('J', 'L')]."""
    out = []
    for part in filter(None, (p.strip().upper() for p in (spec or "").split(","))):
        if "-" in part:
            a, b = (x.strip() for x in part.split("-", 1))
            if not a or not b:
                raise FilterError(f"Can't read row range '{part}' (use F-J)")
            if _row_key(a) > _row_key(b):
                a, b = b, a
            out.append((a, b))
        else:
            out.append((part, part))
    return out


def parse_seat_range(spec: str) -> Optional[tuple[int, int]]:
    """'8-20' -> (8, 20); '12' -> (12, 12); '' -> None (no restriction)."""
    s = (spec or "").strip()
    if not s:
        return None
    m = re.fullmatch(r"(\d+)\s*(?:-\s*(\d+))?", s)
    if not m:
        raise FilterError(f"Can't read seat range '{spec}' (use 10-20)")
    lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
    return (min(lo, hi), max(lo, hi))


def _parse_date(s: str) -> str:
    """Accept 2027-01-05 / 20270105 / 05-01-2027 / 05/01/2027 and store it as 'YYYYMMDD'."""
    s = (s or "").strip()
    if not s:
        return ""
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y%m%d")
        except ValueError:
            continue
    raise FilterError(f"Can't read date '{s}' (use YYYY-MM-DD)")


def normalize(raw: dict) -> dict:
    """Validate user-entered filters and return the stored form (raises FilterError)."""
    raw = raw or {}
    f = {k: str(raw.get(k) or "").strip() for k in FIELDS}
    f["date_from"] = _parse_date(f["date_from"])
    f["date_to"] = _parse_date(f["date_to"])
    if f["date_from"] and f["date_to"] and f["date_to"] < f["date_from"]:
        f["date_from"], f["date_to"] = f["date_to"], f["date_from"]
    parse_times(f["times"])
    parse_rows(f["rows"])
    parse_seat_range(f["seat_range"])
    mc = f["min_consecutive"]
    if mc:
        if not mc.isdigit() or not (1 <= int(mc) <= 20):
            raise FilterError("Minimum consecutive seats must be a number from 1 to 20")
        f["min_consecutive"] = int(mc)
    else:
        f["min_consecutive"] = 0
    return f


@dataclass
class Filters:
    """A watch's stored filters, with the matching logic used by every check."""
    date_from: str = ""
    date_to: str = ""
    name: str = ""
    screens: str = ""
    times: str = ""
    rows: str = ""
    seat_range: str = ""
    min_consecutive: int = 0

    @classmethod
    def from_dict(cls, d: dict) -> "Filters":
        """Build from the JSON stored in SQLite (missing keys -> no restriction)."""
        d = d or {}
        return cls(**{k: d.get(k) or (0 if k == "min_consecutive" else "") for k in FIELDS})

    @property
    def wants_seats(self) -> bool:
        """True if any seat filter is set, i.e. the monitor must read seat layouts."""
        return bool(self.rows or self.seat_range or (self.min_consecutive or 0) > 1)

    def date_ok(self, code: str) -> bool:
        """Is show date 'YYYYMMDD' inside the date filter?"""
        if self.date_from and code < self.date_from:
            return False
        if self.date_to and code > self.date_to:
            return False
        if self.date_from and not self.date_to and code != self.date_from:
            return False  # a single date means exactly that date
        return True

    def time_ok(self, hhmm: str) -> bool:
        """Is show time 'HHMM' (IST) inside any of the showtime ranges?"""
        ranges = parse_times(self.times)
        if not ranges:
            return True
        try:
            m = int(hhmm[:2]) * 60 + int(hhmm[2:4])
        except ValueError:
            return False
        return any(lo <= m <= hi for lo, hi in ranges)

    def screen_ok(self, show: Show) -> bool:
        """Does any screen term appear in the screen name or format (case/space-insensitive)?"""
        wanted = [w.strip().lower() for w in self.screens.split(",") if w.strip()]
        if not wanted:
            return True
        hay = f"{show.screen} | {show.fmt}".lower()
        return any(w in hay or w.replace(" ", "") in hay.replace(" ", "") for w in wanted)

    def name_ok(self, show: Show, kind: str) -> bool:
        """'Name contains': theatre name for movie links, movie title for cinema links."""
        wanted = [w.strip().lower() for w in self.name.split(",") if w.strip()]
        if not wanted:
            return True
        hay = (show.venue_name if kind == "movie" else show.movie).lower()
        return any(w in hay for w in wanted)

    def show_ok(self, show: Show, kind: str, check_screen: bool = True) -> bool:
        """All show-level filters together. check_screen=False is used before screen names are
        known (movie pages don't carry them)."""
        return (self.date_ok(show.date_code) and self.time_ok(show.time_code)
                and self.name_ok(show, kind) and (not check_screen or self.screen_ok(show)))

    def row_ok(self, row: str) -> bool:
        """Is this row letter allowed by the rows filter ('H, J-L')?"""
        ranges = parse_rows(self.rows)
        if not ranges:
            return True
        r = row.upper()
        for a, b in ranges:
            if a == b and r == a:
                return True
            if a != b and len(a) == len(b) == len(r) and a <= r <= b:
                return True
        return False


def seat_blocks(seats: Iterable[Seat], flt: Filters) -> list[list[Seat]]:
    """Runs of physically adjacent free seats that satisfy the row/range/consecutive filters.
    Walk each allowed row left to right by grid column; a run continues only while the next
    seat is free, in range and in the very next column (an aisle gap breaks the run)."""
    rng = parse_seat_range(flt.seat_range)
    need = max(1, int(flt.min_consecutive or 1))
    by_row: dict[str, list[Seat]] = {}
    for s in seats:
        by_row.setdefault(s.row, []).append(s)
    blocks: list[list[Seat]] = []
    for row, row_seats in by_row.items():
        if not flt.row_ok(row):
            continue
        run: list[Seat] = []
        for s in sorted(row_seats, key=lambda x: x.col):
            ok = s.free
            if ok and rng:
                ok = s.number.isdigit() and rng[0] <= int(s.number) <= rng[1]
            if ok and run and s.col == run[-1].col + 1:
                run.append(s)
                continue
            if len(run) >= need:
                blocks.append(run)
            run = [s] if ok else []
        if len(run) >= need:
            blocks.append(run)
    return blocks


def seat_sort_key(label: str):
    """Sort 'H9' before 'H10' (row, then seat number as an integer)."""
    m = re.match(r"([A-Za-z]+)(\d+)", label)
    return (len(m.group(1)), m.group(1), int(m.group(2))) if m else (99, label, 0)


def describe_blocks(blocks: list[list[Seat]], limit: int = 24) -> str:
    """'H12–H15, J3–J4' style summary, numerically ordered within each block."""
    parts = []
    total = 0
    for b in sorted(blocks, key=lambda b: seat_sort_key(b[0].label)):
        nums = sorted(b, key=lambda s: int(s.number) if s.number.isdigit() else 0)
        labels = [s.label for s in nums]
        total += len(labels)
        parts.append(labels[0] if len(labels) == 1 else f"{labels[0]}–{labels[-1]} ({len(labels)})")
    text = ", ".join(parts[:limit])
    if len(parts) > limit:
        text += f" +{len(parts) - limit} more blocks"
    return text
