"""BookMyShow access: link parsing, listing/cinema/seat-layout fetching and parsing.

Data sources (the same requests the in.bookmyshow.com website makes for any visitor):
  * Movie showtimes:  GET /movies/<city>/<slug>/buytickets/<ET>/<YYYYMMDD>  (HTML)
      window.__INITIAL_STATE__.showtimesFunctionalApi.queries["fetchPrimaryDynamic-..."]
      .data.data.showtimeWidgets[type=groupList] -> venue-card -> showtimesSections -> showtimes
  * Cinema showtimes: GET /cinemas/<city>/<slug>/buytickets/<VENUE>/<YYYYMMDD>  (HTML)
      window.__INITIAL_STATE__.venueShowtimesFunctionalApi.queries["getShowtimesByVenue-..."]
  * Seat layout:      POST https://services-in.bookmyshow.com/doTrans.aspx (GETSEATLAYOUT)
      strData is AES-256-CBC (zero IV) with the key from BookMyShow's public web script.
None of this is a published API, so every parser is defensive and raises BmsError on
anything it cannot read (an error means "unknown", never "no shows").
"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
from dataclasses import dataclass, field, asdict
from typing import Any
from urllib.parse import urlparse

PUBLIC_BASE = "https://in.bookmyshow.com"
SEAT_SERVICE = "https://services-in.bookmyshow.com/doTrans.aspx"
SEAT_LAYOUT_KEY = b"kYp3s6v9y$B&E)H+MbQeThWmZq4t7w!z"
FREE_STATUSES = {"1", "4"}  # 1 = available, 4 = available "best seat"
AVAILABILITY = {"0": "sold out", "1": "almost full", "2": "filling fast", "3": "available"}

ET_RE = re.compile(r"ET\d{8,}", re.I)
DATE_RE = re.compile(r"^\d{8}$")


class BmsError(Exception):
    """Anything we couldn't read from BookMyShow (blocked, network, page changed). The monitor
    reports it as a failed check instead of pretending there are no shows."""


# --------------------------------------------------------------------------- links


@dataclass
class ParsedLink:
    """What a pasted BookMyShow URL points at, split into the codes we need to fetch data."""
    kind: str                       # movie | cinema | seat
    city: str
    event_code: str = ""
    slug: str = ""
    venue_code: str = ""
    session_id: str = ""
    date_code: str = ""

    def to_dict(self) -> dict:
        # Plain dict for JSON / SQLite storage.
        return asdict(self)


def parse_link(raw: str) -> ParsedLink:
    """Recognise a BookMyShow link (text around it is ignored) and extract its parts:
      seat layout  /movies/<city>/seat-layout/<ET event>/<VENUE>/<SESSION>/<date>
      cinema       /cinemas/<city>/<slug>/buytickets/<VENUE>/<date>
      movie        /movies/<city>/<slug>/[buytickets/]<ET event>[/<date>]  or  /<city>/movies/<slug>/<ET>
    Raises ValueError with a readable message for anything else."""
    m = re.search(r"https?://\S+", raw or "")
    url = (m.group(0) if m else (raw or "")).strip()
    u = urlparse(url)
    if not u.hostname or not u.hostname.lower().endswith("bookmyshow.com"):
        raise ValueError("Not a BookMyShow link")
    parts = [p for p in u.path.split("/") if p]
    low = [p.lower() for p in parts]
    date = next((p for p in parts if DATE_RE.match(p)), "")

    # /movies/<city>/seat-layout/<ET>/<VENUE>/<SESSION>/<DATE>
    if "seat-layout" in low:
        i = low.index("seat-layout")
        rest = parts[i + 1:]
        city = parts[i - 1] if i >= 1 and low[i - 1] != "movies" else ""
        if len(rest) < 3:
            raise ValueError("Seat-layout link is incomplete (needs event, venue and session)")
        return ParsedLink("seat", city.lower(), rest[0].upper(), "", rest[1].upper(), rest[2],
                          rest[3] if len(rest) > 3 and DATE_RE.match(rest[3]) else date)

    # /cinemas/<city>/<slug>/buytickets/<VENUE>/<DATE>
    if low and low[0] == "cinemas" and len(parts) >= 3:
        if "buytickets" in low:
            j = low.index("buytickets")
            venue = parts[j + 1] if len(parts) > j + 1 else ""
        else:
            venue = parts[-1] if not DATE_RE.match(parts[-1]) else parts[-2]
        if not venue:
            raise ValueError("Cinema link has no venue code")
        return ParsedLink("cinema", parts[1].lower(), "", parts[2], venue.upper(), "", date)

    # legacy /buytickets/<slug>/cinema-<city>-<VENUE>-MT/<DATE>
    legacy_cinema = re.search(r"cinema-([a-z]+)-([A-Z0-9]+)-MT", u.path, re.I)
    if legacy_cinema:
        raise ValueError("Old-style cinema link: open it in a browser and paste the new "
                         "/cinemas/<city>/… link instead")

    et = ET_RE.search(u.path)
    if not et:
        raise ValueError("Couldn't find a movie (ET…), cinema or seat-layout code in the link")
    event = et.group(0).upper()
    city, slug = "", ""
    if "movies" in low:
        i = low.index("movies")
        if i >= 1:                                   # /<city>/movies/<slug>/<ET>
            city = parts[i - 1]
            slug = parts[i + 1] if len(parts) > i + 1 and not ET_RE.fullmatch(parts[i + 1]) else ""
        else:                                        # /movies/<city>/<slug>/[buytickets/]<ET>
            city = parts[i + 1] if len(parts) > i + 1 else ""
            slug = parts[i + 2] if len(parts) > i + 2 and not ET_RE.fullmatch(parts[i + 2]) else ""
    elif low and low[0] == "buytickets" and len(parts) > 1:   # /buytickets/<slug>-<city>/movie-...
        seg = parts[1]
        city = seg.rsplit("-", 1)[-1] if "-" in seg else ""
        slug = seg.rsplit("-", 1)[0] if "-" in seg else seg
    if not city:
        raise ValueError("Couldn't find the city in the link; copy it from the BookMyShow website")
    return ParsedLink("movie", city.lower(), event, slug or "movie", "", "", date)


def seat_layout_url(city: str, event: str, venue: str, session: str, date_code: str) -> str:
    """Public link to one show's seat layout (the 'exact' link put in alerts)."""
    return f"{PUBLIC_BASE}/movies/{city}/seat-layout/{event}/{venue}/{session}/{date_code}"


def movie_showtimes_url(city: str, slug: str, event: str, date_code: str) -> str:
    """Public link to a movie's showtimes for a date (fallback link for movie watches)."""
    return f"{PUBLIC_BASE}/movies/{city}/{slug or 'movie'}/buytickets/{event}/{date_code}"


def cinema_showtimes_url(city: str, slug: str, venue: str, date_code: str) -> str:
    """Public link to a cinema's showtimes for a date (fallback link for cinema/seat watches)."""
    return f"{PUBLIC_BASE}/cinemas/{city}/{slug or 'theatre'}/buytickets/{venue}/{date_code}"


# --------------------------------------------------------------------------- models


@dataclass
class Show:
    """One screening (session) as read from a listing page."""
    session_id: str
    event_code: str
    movie: str
    venue_code: str
    venue_name: str
    date_code: str            # YYYYMMDD
    time_code: str            # HHMM (IST)
    time_label: str           # "07:30 PM"
    avail: str                # AVAILABILITY code "0".."3" or "" if unknown
    screen: str = ""
    fmt: str = ""
    language: str = ""

    @property
    def sold_out(self) -> bool:
        # availStatus "0" means every seat category is sold out.
        return self.avail == "0"

    def to_dict(self) -> dict:
        # Plain dict for JSON / SQLite storage.
        return asdict(self)


@dataclass
class Seat:
    """One seat from a decoded seat layout."""
    row: str
    number: str
    col: int        # grid column; gaps consume columns, so adjacency = col difference 1
    free: bool
    area: str = ""

    @property
    def label(self) -> str:
        # Human seat name, e.g. "H12".
        return f"{self.row}{self.number}"


@dataclass
class Listing:
    """Result of reading one listing page: movie title, dates on sale, the shows on the page, and
    which date BookMyShow actually served (it serves the first open date if ours isn't open)."""
    movie: str = ""
    dates: list = field(default_factory=list)
    shows: list = field(default_factory=list)
    served_date: str = ""


# --------------------------------------------------------------------------- parsing


def initial_state(html: str) -> dict:
    """BookMyShow pages embed their data as `window.__INITIAL_STATE__ = {...}` in the HTML.
    Find it and decode just that JSON object (raw_decode stops at the end of the object)."""
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html)
    if not m:
        raise BmsError("BookMyShow page has no data (blocked, challenged or layout changed)")
    try:
        state, _ = json.JSONDecoder().raw_decode(html[m.end():])
    except ValueError as e:
        raise BmsError("BookMyShow page data is unreadable") from e
    if not isinstance(state, dict):
        raise BmsError("BookMyShow page data is unreadable")
    return state


# Small "safe getters": the page JSON can change shape, so never assume a type.
def _d(x: Any) -> dict:
    """x if it's a dict, else {}."""
    return x if isinstance(x, dict) else {}


def _l(x: Any) -> list:
    """x if it's a list, else []."""
    return x if isinstance(x, list) else []


def _s(x: Any) -> str:
    """x as a stripped string ('' for None)."""
    return "" if x is None else str(x).strip()


def _walk(o: Any):
    """Yield every dict nested anywhere inside o (used to find widgets wherever they sit)."""
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def parse_movie_listing(html: str, event_code: str) -> Listing:
    """Read a movie's showtimes page: every theatre ("venue-card") and its show pills, each with
    session id, date/time, availability (0 sold out .. 3 available) and format (IMAX, 2D...).
    Screen names are NOT on this page; the monitor fetches them from cinema pages when needed."""
    state = initial_state(html)
    queries = _d(_d(state.get("showtimesFunctionalApi")).get("queries"))
    data = None
    for key, q in queries.items():
        if key.startswith("fetchPrimaryDynamic"):
            if _d(q).get("isError"):
                raise BmsError("BookMyShow couldn't load showtimes for this movie right now")
            data = _d(_d(_d(q).get("data")).get("data"))
            break
    if data is None:
        raise BmsError("BookMyShow showtimes data missing (layout changed?)")
    out = Listing()
    out.movie = _s(_d(_d(data.get("header")).get("title")).get("text"))
    out.served_date = _s(_d(data.get("additionalData")).get("dateCode"))
    for d in _walk(data.get("topStickyWidgets")):
        dc = _s(_d(_d(d.get("cta")).get("additionalData")).get("dateCode"))
        if DATE_RE.match(dc) and dc not in out.dates:
            out.dates.append(dc)
    for widget in _l(data.get("showtimeWidgets")):
        if _d(widget).get("type") != "groupList":
            continue
        for card in _walk(widget):
            if card.get("type") != "venue-card":
                continue
            extra = _d(card.get("additionalData"))
            vcode = _s(extra.get("venueCode")) or _s(card.get("id"))
            vname = _s(extra.get("venueName")) or vcode
            sections = _l(card.get("showtimesSections")) or [{"showtimes": card.get("showtimes")}]
            for sec in sections:
                sec_event = _s(_d(_d(sec).get("additionalData")).get("eventCode")) or event_code
                for st in _l(_d(sec).get("showtimes")):
                    st = _d(st)
                    sa = _d(st.get("additionalData"))
                    sid = _s(sa.get("sessionId")) or _s(_d(_d(st.get("cta")).get("analytics")).get("show_session_id"))
                    sdt = _s(sa.get("showDateTime"))
                    if not sid or not re.fullmatch(r"\d{12}", sdt):
                        continue
                    out.shows.append(Show(
                        session_id=sid, event_code=sec_event.upper(), movie=out.movie,
                        venue_code=vcode, venue_name=vname, date_code=sdt[:8], time_code=sdt[8:],
                        time_label=_s(sa.get("showTime")) or _s(st.get("title")),
                        avail=_s(sa.get("availStatus")),
                        fmt=_s(st.get("screenAttr")) or _s(sa.get("attributes")),
                    ))
    return out


def parse_cinema_listing(html: str, venue_code: str) -> Listing:
    """Read a cinema's showtimes page: every movie (and language/format version) with its shows,
    including the screen name ("SCREEN 4") and availability."""
    state = initial_state(html)
    queries = _d(_d(state.get("venueShowtimesFunctionalApi")).get("queries"))
    data = None
    for key, q in queries.items():
        if key.startswith("getShowtimesByVenue"):
            if _d(q).get("isError"):
                raise BmsError("BookMyShow couldn't load this cinema's showtimes right now")
            data = _d(_d(q).get("data"))
            break
    if data is None:
        raise BmsError("BookMyShow cinema showtimes data missing (layout changed?)")
    out = Listing()
    out.dates = [_s(x.get("DateCode")) for x in _l(data.get("ShowDatesArray"))
                 if isinstance(x, dict) and not x.get("isDisabled") and DATE_RE.match(_s(x.get("DateCode")))]
    details = _d(data.get("showDetailsTransformed"))
    vname = _s(_d(details.get("Venues")).get("VenueName")) or venue_code
    for event in _l(details.get("Event")):
        title = _s(_d(event).get("EventTitle"))
        for child in _l(_d(event).get("ChildEvents")):
            code = _s(_d(child).get("EventCode")).upper()
            for st in _l(child.get("ShowTimes")):
                st = _d(st)
                sdt = _s(st.get("ShowDateTime"))
                sid = _s(st.get("SessionId"))
                if not sid or not re.fullmatch(r"\d{12}", sdt):
                    continue
                out.shows.append(Show(
                    session_id=sid, event_code=code, movie=title or _s(child.get("EventName")),
                    venue_code=venue_code, venue_name=vname, date_code=sdt[:8], time_code=sdt[8:],
                    time_label=_s(st.get("ShowTime")), avail=_s(st.get("AvailStatus")),
                    screen=" ".join(_s(st.get("ScreenName")).upper().split()),
                    fmt=" ".join(x for x in (_s(child.get("EventDimension")), _s(st.get("Attributes"))) if x),
                    language=_s(child.get("EventLanguage")),
                ))
    return out


def decrypt_layout(str_data: str) -> str:
    """The seat-layout answer is base64 + AES-256-CBC encrypted (zero IV) with a key from
    BookMyShow's public web script, the same way the website decodes it in your browser."""
    if "||" in str_data:
        return str_data
    from Crypto.Cipher import AES
    try:
        raw = AES.new(SEAT_LAYOUT_KEY, AES.MODE_CBC, bytes(16)).decrypt(base64.b64decode(str_data))
    except (ValueError, TypeError) as e:
        raise BmsError("Seat layout couldn't be decoded (format changed?)") from e
    if raw and 0 < raw[-1] <= 16 and raw.endswith(bytes([raw[-1]]) * raw[-1]):
        raw = raw[:-raw[-1]]
    text = raw.decode("utf-8", "replace")
    if "||" not in text:
        raise BmsError("Seat layout couldn't be decoded (format changed?)")
    return text


def encrypt_layout(text: str) -> str:
    """Inverse of decrypt_layout, so the simulator can serve answers shaped like the real ones."""
    from Crypto.Cipher import AES
    raw = text.encode()
    pad = 16 - len(raw) % 16
    raw += bytes([pad]) * pad
    return base64.b64encode(AES.new(SEAT_LAYOUT_KEY, AES.MODE_CBC, bytes(16)).encrypt(raw)).decode()


def parse_seat_layout(text: str) -> list[Seat]:
    """Turn the decrypted layout into Seat objects. Format:
        "<area name>:<area id>:<code>...|...||<order>:<row letter>:<cell>:<cell>...|..."
    each cell is "<area id><status><grid digits>+<seat number>"; status 1/4 = free, 2 = sold,
    0 = empty gap (aisle). Gaps aren't seats but still use a column, so adjacency is preserved."""
    head, _, body = text.partition("||")
    areas = {}
    for part in head.split("|"):
        bits = part.split(":")
        if len(bits) >= 3 and bits[1]:
            areas[bits[1]] = bits[0].strip()
    seats: list[Seat] = []
    for line in body.split("|"):
        bits = line.split(":")
        if len(bits) < 3:
            continue
        row = bits[1].strip()
        if not row or row == "-":
            continue
        for col, cell in enumerate(bits[2:]):
            token, _, number = cell.partition("+")
            if len(token) < 2 or not token[1].isdigit() or token[1] == "0":
                continue
            number = number.lstrip("0")
            if not number:
                continue
            seats.append(Seat(row=row, number=number, col=col, free=token[1] in FREE_STATUSES,
                              area=areas.get(token[0], token[0])))
    return seats


# --------------------------------------------------------------------------- http


class BmsClient:
    """Fetches BookMyShow pages with a browser-compatible TLS fingerprint (curl_cffi)."""

    def __init__(self, base_url: str = PUBLIC_BASE, seat_service: str = SEAT_SERVICE,
                 min_interval: float = 1.5, timeout: float = 25):
        self.base_url = base_url.rstrip("/")
        self.seat_service = seat_service
        self.min_interval = min_interval
        self.timeout = timeout
        self._lock = threading.Lock()
        self._last = 0.0
        self._session = None

    def _sess(self):
        """Lazily create the HTTP session. curl_cffi 'impersonates' Chrome's TLS fingerprint;
        plain Python clients get HTTP 403 from BookMyShow's bot protection."""
        if self._session is None:
            from curl_cffi import requests as creq
            self._session = creq.Session(impersonate="chrome")
        return self._session

    def _throttle(self):
        """Keep at least `min_interval` seconds between requests (be polite, avoid blocks)."""
        with self._lock:
            wait = self._last + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()

    def _request(self, method: str, url: str, **kw):
        """Send one throttled request and convert blocks/challenges/HTTP errors into BmsError."""
        self._throttle()
        headers = {"Accept-Language": "en-IN,en;q=0.9", "Referer": PUBLIC_BASE + "/"}
        headers.update(kw.pop("headers", {}) or {})
        try:
            r = self._sess().request(method, url, headers=headers, timeout=self.timeout, **kw)
        except Exception as e:
            raise BmsError(f"network error: {e.__class__.__name__}: {str(e)[:160]}") from e
        low = (r.text or "")[:5000].lower()
        if r.status_code in (403, 429, 503) or "<title>just a moment" in low or "cf-chl-" in low:
            raise BmsError(f"BookMyShow refused the request (HTTP {r.status_code}); "
                           "it may be rate-limiting or challenging this network")
        if r.status_code == 404:
            raise BmsError("BookMyShow says this page doesn't exist (HTTP 404)")
        if r.status_code >= 400:
            raise BmsError(f"HTTP {r.status_code} from BookMyShow")
        return r

    def movie_listing(self, city: str, slug: str, event: str, date_code: str) -> Listing:
        """Fetch + parse a movie's showtimes page for one date."""
        url = f"{self.base_url}/movies/{city}/{slug or 'movie'}/buytickets/{event}/{date_code}"
        return parse_movie_listing(self._request("GET", url, headers={"Accept": "text/html"}).text, event)

    def cinema_listing(self, city: str, slug: str, venue: str, date_code: str) -> Listing:
        """Fetch + parse a cinema's showtimes page for one date."""
        # Some words in the slug ("cinema") are routes of their own; BookMyShow ignores the slug.
        safe = slug if slug and "cinema" not in slug.lower().split("-") else "theatre"
        url = f"{self.base_url}/cinemas/{city}/{safe}/buytickets/{venue}/{date_code}"
        return parse_cinema_listing(self._request("GET", url, headers={"Accept": "text/html"}).text, venue)

    def seat_layout(self, venue: str, session_id: str, referer: str = "") -> list[Seat]:
        """Ask doTrans.aspx for a show's seat map (read-only GETSEATLAYOUT, no booking started),
        then decrypt and parse it into seats."""
        form = {"strAppCode": "WEB", "lngTransactionIdentifier": "0", "strCommand": "GETSEATLAYOUT",
                "strVenueCode": venue, "strParam1": session_id, "strParam2": "WEB", "strParam3": "",
                "strParam4": "", "strParam5": "Y", "strParam6": "N", "strParam7": "N", "strParam8": "",
                "strParam9": "", "strParam10": "", "strFormat": "json"}
        r = self._request("POST", self.seat_service, data=form, headers={
            "Accept": "application/json, text/plain, */*", "Origin": PUBLIC_BASE,
            "Referer": referer or PUBLIC_BASE + "/"})
        try:
            env = _d(r.json()).get("BookMyShow") or {}
        except ValueError as e:
            raise BmsError("Seat layout response was not JSON") from e
        if str(env.get("blnSuccess")).lower() != "true" or not env.get("strData"):
            raise BmsError(f"Seat layout unavailable: {_s(env.get('strException')) or 'no data'}")
        seats = parse_seat_layout(decrypt_layout(env["strData"]))
        if not seats:
            raise BmsError("Seat layout had no seats (format changed?)")
        return seats
