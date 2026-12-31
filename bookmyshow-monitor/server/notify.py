"""ntfy publishing and the companion-app deep link."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from urllib.parse import quote

APP_SCHEME = "bmsmon"


def app_link(seat_url: str, showtimes_url: str) -> str:
    """Deep link handled by the companion APK: it opens `seat` in the BookMyShow app,
    falling back to `show` (the showtimes page) when the exact seat link is unavailable."""
    parts = []
    if seat_url:
        parts.append("seat=" + quote(seat_url, safe=""))
    if showtimes_url:
        parts.append("show=" + quote(showtimes_url, safe=""))
    return f"{APP_SCHEME}://open?" + "&".join(parts)


def build_payload(topic: str, title: str, message: str, priority: int,
                  app_url: str, web_url: str, tags: list[str] | None = None) -> dict:
    """The JSON message ntfy expects. `click` = what tapping the notification body opens;
    `actions` = the buttons ("Open in BookMyShow" -> companion app link, "Website" -> browser).
    clear=False makes ntfy launch the link directly (simplest path through the lock screen)."""
    payload = {
        "topic": topic,
        "title": title,
        "message": message,
        "priority": int(priority),
        "tags": tags or ["movie_camera"],
    }
    actions = []
    if app_url:
        payload["click"] = app_url
        actions.append({"action": "view", "label": "Open in BookMyShow", "url": app_url, "clear": False})
    if web_url:
        actions.append({"action": "view", "label": "Website", "url": web_url, "clear": False})
    if actions:
        payload["actions"] = actions
    return payload


def publish(server: str, payload: dict, token: str = "", timeout: float = 15) -> dict:
    """POST a JSON message to ntfy. Returns ntfy's response; raises RuntimeError on failure."""
    if not payload.get("topic"):
        raise RuntimeError("ntfy topic is not set")
    req = urllib.request.Request(server.rstrip("/") + "/", data=json.dumps(payload).encode("utf-8"),
                                 method="POST", headers={"Content-Type": "application/json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"ntfy HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:200]}") from e
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"ntfy unreachable: {e}") from e
    try:
        return json.loads(body)
    except ValueError:
        return {"raw": body}
