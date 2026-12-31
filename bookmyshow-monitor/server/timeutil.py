from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), "IST")  # India has no daylight saving: a fixed offset is exact


def now_ist() -> datetime:
    """Current time in India (decides "today" for date filters)."""
    return datetime.now(IST)


def iso_now() -> str:
    """UTC timestamp string stored in the database; the browser shows it in IST."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fmt_date(code: str) -> str:
    """'20261231' -> 'Thu, 31 Dec 2026'."""
    try:
        return datetime.strptime(code, "%Y%m%d").strftime("%a, %d %b %Y")
    except ValueError:
        return code


def fmt_time(hhmm: str) -> str:
    """'1930' -> '07:30 PM IST'."""
    try:
        return datetime.strptime(hhmm, "%H%M").strftime("%I:%M %p IST")
    except ValueError:
        return hhmm
