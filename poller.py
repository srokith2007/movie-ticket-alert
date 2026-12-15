#!/usr/bin/env python3
"""BookMyShow movie-ticket alert watcher."""

import json
import os
import re
import sys
import time
import urllib.parse
from html.parser import HTMLParser
from pathlib import Path

import requests


ROOT = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", ROOT / "config.json"))
STATE_PATH = Path(os.environ.get("STATE_PATH", ROOT / "state.json"))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/json,"
        "application/xml;q=0.9,*/*;q=0.8"
    ),
    "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
}


def load_json(path, default):
    try:
        with path.open("r", encoding="utf-8") as file:
            return json.load(file)
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path.name}: {exc}") from exc


def save_json(path, data):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def load_targets(config):
    movies = config.get("movies")
    if not isinstance(movies, list) or not movies:
        raise ValueError("config.json needs a non-empty movies list.")

    targets = []
    for entry in movies:
        movie = str(entry.get("movie", "")).strip()
        date = str(entry.get("requested_date", "")).strip()
        theatres = entry.get("theatres", [])

        if not movie:
            raise ValueError("A movie name is missing.")
        if not re.fullmatch(r"20\d{6}", date):
            raise ValueError(f"Invalid date for {movie}: {date!r}")
        if not isinstance(theatres, list) or not theatres:
            raise ValueError(f"No theatres configured for {movie}.")

        for theatre in theatres:
            venue = str(theatre.get("venue_code", "")).strip()
            label = str(theatre.get("venue_label", venue)).strip()
            screen = str(theatre.get("screen", "")).strip()
            show_format = str(theatre.get("format", "")).strip()
            language = str(theatre.get("language", "")).strip()
            template = str(
                theatre.get("url_template", config.get("url_template", ""))
            ).strip()

            if not venue:
                raise ValueError(f"Missing venue_code for {movie}.")
            if "{date}" not in template:
                raise ValueError(
                    f"URL template for {label!r} must contain {{date}}."
                )

            url = template.format(
                date=date,
                venue_code=venue,
                movie=urllib.parse.quote(movie),
            )
            key = "|".join([
                movie.casefold(), date, venue.casefold(), screen.casefold(),
                show_format.casefold(), language.casefold(), url,
            ])
            targets.append({
                "movie": movie,
                "requested_date": date,
                "venue_code": venue,
                "venue_label": label,
                "screen": screen,
                "format": show_format,
                "language": language,
                "target_url": url,
                "target_key": key,
                "detector": config.get("detector", "bms_date"),
            })

    unique = {target["target_key"]: target for target in targets}
    return list(unique.values())


def fetch(target):
    scraper_key = os.environ.get("SCRAPERAPI_KEY", "").strip()
    if scraper_key:
        response = requests.get(
            "https://api.scraperapi.com/",
            params={
                "api_key": scraper_key,
                "country_code": "in",
                "url": target["target_url"],
            },
            headers=HEADERS,
            timeout=90,
        )
    else:
        proxy = os.environ.get("PROXY_URL", "").strip()
        proxies = {"http": proxy, "https": proxy} if proxy else None
        session = requests.Session()
        session.headers.update(HEADERS)
        try:
            session.get("https://in.bookmyshow.com/", timeout=30, proxies=proxies)
        except requests.RequestException:
            pass
        response = session.get(
            target["target_url"],
            timeout=45,
            proxies=proxies,
            headers={"Referer": "https://in.bookmyshow.com/explore/movies-chennai"},
        )

    response.raise_for_status()
    if not response.text.strip():
        raise RuntimeError("BookMyShow returned an empty response.")
    return response.text


def normalize(value):
    return re.sub(r"[^a-z0-9]", "", str(value).casefold())


def normalize_time(value):
    """Normalize common show/button time strings to HH:MM plus AM/PM."""
    text = str(value or "").strip().upper().replace(".", "")
    match = re.search(r"(\d{1,2})\s*:\s*(\d{2})\s*([AP]M)", text)
    if not match:
        return ""
    hour, minute, meridiem = match.groups()
    return f"{int(hour):02d}:{minute}{meridiem}"


def is_regular_screen(screen_name, dimension="", event_name=""):
    """Only classify explicitly numbered AUDI/AUDITORIUM names as regular."""
    screen = str(screen_name or "").strip()
    combined = f"{screen} {dimension} {event_name}".casefold()

    special_patterns = (
        r"\bimax\b",
        r"\binfinity\s*vision\b",
        r"\binfvsn\b",
        r"\b4\s*d\s*x\b",
        r"\bpxl\b",
        r"\bscreen\s*x\b",
        r"\bdolby\s*cinema\b",
        r"\bplayhouse\b",
        r"\bluxe\b",
        r"\bonyx\b",
        r"\bice\b",
    )
    if any(re.search(pattern, combined, re.IGNORECASE) for pattern in special_patterns):
        return False

    return bool(
        re.search(r"\b(?:audi|auditorium)\s*[-#]?\s*\d+\b", screen, re.IGNORECASE)
    )


def extract_initial_state(page):
    """Extract the JSON assigned to window.__INITIAL_STATE__."""
    scripts = re.findall(
        r"<script\b[^>]*>(.*?)</script>",
        page,
        flags=re.IGNORECASE | re.DOTALL,
    )
    for script in scripts:
        marker = re.search(r"window\.__INITIAL_STATE__\s*=", script)
        if not marker:
            continue
        payload = script[marker.end():].strip()
        payload = re.sub(r";\s*$", "", payload)
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            # Try to isolate the outer JSON object if the script has trailing JS.
            start = payload.find("{")
            if start < 0:
                continue
            depth = 0
            in_string = False
            escaped = False
            for index in range(start, len(payload)):
                char = payload[index]
                if in_string:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == '"':
                        in_string = False
                    continue
                if char == '"':
                    in_string = True
                elif char == "{":
                    depth += 1
                elif char == "}":
                    depth -= 1
                    if depth == 0:
                        try:
                            return json.loads(payload[start:index + 1])
                        except json.JSONDecodeError:
                            break
    return None


class BookButtonParser(HTMLParser):
    """Collect Book-button labels and their enabled/disabled attributes."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.buttons = []

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).lower(): (v or "") for k, v in attrs}
        if attrs.get("role", "").casefold() != "button":
            return
        label = attrs.get("aria-label", "").strip()
        if not label.casefold().startswith("book"):
            return
        tabindex = attrs.get("tabindex", "").strip()
        aria_disabled = attrs.get("aria-disabled", "").strip().casefold()
        disabled_attr = "disabled" in attrs
        # Be conservative: tabindex=-1 or aria-disabled=true is disabled.
        enabled = (
            not disabled_attr
            and aria_disabled != "true"
            and tabindex != "-1"
        )
        button_time = normalize_time(label)
        self.buttons.append({
            "label": label,
            "time": button_time,
            "enabled": enabled,
            "aria_disabled": aria_disabled,
            "tabindex": tabindex,
        })


def get_book_buttons(page):
    parser = BookButtonParser()
    try:
        parser.feed(page)
        parser.close()
    except Exception as exc:
        print(f"  WARNING: could not fully parse Book buttons: {exc}")
    return parser.buttons


def screen_matches(configured_screen, screen_name, dimension, event_name):
    configured = str(configured_screen or "").strip()
    if not configured:
        return True
    if configured.casefold() == "regular":
        return is_regular_screen(screen_name, dimension, event_name)

    wanted = normalize(configured)
    # Premium labels are represented by EventDimension, not ScreenName.
    # Accept the configured label within either presentation metadata field.
    metadata = normalize(f"{dimension} {event_name}")
    if wanted in metadata:
        return True

    # Also permit a literal physical auditorium target such as "AUDI 3".
    return wanted == normalize(screen_name)


def format_matches(wanted_format, dimension, event_name):
    wanted = normalize(wanted_format)
    if not wanted:
        return True
    metadata = normalize(f"{dimension} {event_name}")
    # For example, EventDimension="MS INFVSN 2D" must match config format="2D".
    return wanted in metadata


def find_matching_show(page, target):
    """
    Return BOOKABLE, MATCH_FOUND_NOT_BOOKABLE, NO_MATCH, or UNKNOWN.
    A BOOKABLE result requires a matching show and exactly one identifiable,
    enabled Book button for its show time in the captured HTML.
    """
    requested = str(target["requested_date"])
    venue = target["venue_code"]
    state = extract_initial_state(page)

    if not isinstance(state, dict):
        print("  UNKNOWN: BookMyShow embedded showtime JSON was not found or parsed.")
        return "UNKNOWN", None

    api = state.get("venueShowtimesFunctionalApi", {})
    queries = api.get("queries", {}) if isinstance(api, dict) else {}
    if not isinstance(queries, dict):
        print("  UNKNOWN: embedded showtime queries have an unexpected structure.")
        return "UNKNOWN", None

    query_key = f"getShowtimesByVenue-{venue}-{requested}"
    query = queries.get(query_key)
    if not isinstance(query, dict):
        query = next((
            value for key, value in queries.items()
            if venue.casefold() in str(key).casefold()
            and requested in str(key)
            and isinstance(value, dict)
        ), None)

    if not isinstance(query, dict):
        print("  UNKNOWN: no embedded showtime query matched this venue/date.")
        return "UNKNOWN", None

    data = query.get("data", {})
    transformed = data.get("showDetailsTransformed", {}) if isinstance(data, dict) else {}
    events = transformed.get("Event", []) if isinstance(transformed, dict) else None
    if not isinstance(events, list):
        print("  UNKNOWN: embedded showtime event list has an unexpected format.")
        return "UNKNOWN", None

    wanted_movie = normalize(target["movie"])
    wanted_language = normalize(target.get("language", ""))
    configured_screen = target.get("screen", "")
    wanted_format = target.get("format", "")
    matching_movie_seen = False
    matching_filter_shows = []

    for event in events:
        if not isinstance(event, dict):
            continue
        event_title = str(event.get("EventTitle", ""))
        if wanted_movie not in normalize(event_title):
            continue
        matching_movie_seen = True

        children = event.get("ChildEvents", [])
        if not isinstance(children, list):
            continue

        for child in children:
            if not isinstance(child, dict):
                continue
            language = str(child.get("EventLanguage", ""))
            dimension = str(child.get("EventDimension", ""))
            event_name = str(child.get("EventName", ""))

            if wanted_language and normalize(language) != wanted_language:
                continue
            if not format_matches(wanted_format, dimension, event_name):
                continue

            showtimes = child.get("ShowTimes", [])
            if not isinstance(showtimes, list):
                continue

            for show in showtimes:
                if not isinstance(show, dict):
                    continue
                show_date = str(
                    show.get("ShowDateCode")
                    or str(show.get("ShowDateTime", ""))[:8]
                )
                if show_date != requested:
                    continue

                screen_name = str(show.get("ScreenName", "")).strip()
                if not screen_matches(configured_screen, screen_name, dimension, event_name):
                    continue

                matching_filter_shows.append({
                    "movie": event_title,
                    "screen": screen_name or "Not specified",
                    "dimension": dimension,
                    "format": target.get("format", ""),
                    "language": language,
                    "time": str(show.get("ShowTime", "")),
                    "session_id": str(show.get("SessionId", "")),
                    "event_name": event_name,
                })

    if not matching_movie_seen:
        print(f"  NO_MATCH: movie '{target['movie']}' is not listed for this venue/date.")
        return "NO_MATCH", None

    if not matching_filter_shows:
        print("  NO_MATCH: movie is listed, but no show matched screen, format and language.")
        return "NO_MATCH", None

    buttons = get_book_buttons(page)
    results = []
    for show in matching_filter_shows:
        wanted_time = normalize_time(show["time"])
        if not wanted_time:
            results.append((show, "UNKNOWN"))
            continue

        time_buttons = [button for button in buttons if button["time"] == wanted_time]
        if len(time_buttons) == 0:
            results.append((show, "UNKNOWN"))
        elif len(time_buttons) > 1:
            # Same displayed time on multiple cards is ambiguous without a
            # stronger card-to-session relationship.
            results.append((show, "UNKNOWN"))
        elif time_buttons[0]["enabled"]:
            results.append((show, "BOOKABLE"))
        else:
            results.append((show, "MATCH_FOUND_NOT_BOOKABLE"))

    bookable = [item for item in results if item[1] == "BOOKABLE"]
    not_bookable = [item for item in results if item[1] == "MATCH_FOUND_NOT_BOOKABLE"]

    if bookable:
        print(f"  BOOKABLE: {len(bookable)} matching show(s) have an enabled Book button.")
        return "BOOKABLE", bookable[0][0]
    if not_bookable:
        print(f"  MATCH_FOUND_NOT_BOOKABLE: {len(not_bookable)} matching show(s) have disabled Book buttons.")
        return "MATCH_FOUND_NOT_BOOKABLE", not_bookable[0][0]

    print("  UNKNOWN: matching show data exists, but its Book button could not be reliably matched.")
    return "UNKNOWN", matching_filter_shows[0]


def send_telegram(message):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID secret.")

    response = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={
            "chat_id": chat_id,
            "text": message,
            "disable_web_page_preview": True,
        },
        timeout=30,
    )
    response.raise_for_status()
    if not response.json().get("ok"):
        raise RuntimeError("Telegram did not confirm the message.")


def main():
    config = load_json(CONFIG_PATH, {})
    targets = load_targets(config)
    state = load_json(STATE_PATH, {"targets": {}})
    if not isinstance(state, dict):
        state = {"targets": {}}
    states = state.setdefault("targets", {})
    if not isinstance(states, dict):
        states = {}
        state["targets"] = states

    print(f"Checking {len(targets)} configured target(s).")

    for target in targets:
        label = (
            f"{target['movie']} @ {target['requested_date']} | "
            f"{target['venue_label']} | {target['screen']} "
            f"{target['format']} {target['language']}"
        )
        print(f"\n[{label}]")
        print(f"  URL: {target['target_url']}")
        previous = states.get(target["target_key"], {})

        try:
            page = fetch(target)
            Path("debug_booking_page.html").write_text(page, encoding="utf-8")
            print("  Saved debug_booking_page.html")
            status, show = find_matching_show(page, target)
        except Exception as exc:
            print(f"  ERROR: {type(exc).__name__}: {exc}")
            print("  Previous state preserved.")
            continue

        if status == "UNKNOWN":
            print("  UNKNOWN: keeping previous state; will retry next run.")
            continue

        was_bookable = bool(previous.get("bookable", False))
        bookable = status == "BOOKABLE"

        if show:
            date = target["requested_date"]
            pretty_date = f"{date[6:8]}-{date[4:6]}-{date[:4]}"
            print(
                f"  Movie: {show['movie']}\n"
                f"  Theatre: {target['venue_label']}\n"
                f"  Screen: {show['screen']}\n"
                f"  Event dimension: {show['dimension']}\n"
                f"  Format filter: {target.get('format', '')}\n"
                f"  Language: {show['language']}\n"
                f"  Time: {show['time'] or 'Not provided'}\n"
                f"  Date: {pretty_date}\n"
                f"  Result: {status}"
            )

        if bookable and not was_bookable:
            message = (
                "🎬 MATCHING SHOW HAS AN ENABLED BOOK BUTTON!\n\n"
                f"Movie: {show['movie']}\n"
                f"Theatre: {target['venue_label']}\n"
                f"Screen: {show['screen']}\n"
                f"Event dimension: {show['dimension']}\n"
                f"Format: {target.get('format', '')}\n"
                f"Language: {show['language']}\n"
                f"Show time: {show['time'] or 'Not provided'}\n"
                f"Date: {pretty_date}\n\n"
                f"Book here: {target['target_url']}\n\n"
                "The captured page showed an enabled Book button. "
                "Please verify the show and seats on BookMyShow."
            )
            try:
                send_telegram(message)
                print("  Telegram BOOKABLE alert sent.")
            except Exception as exc:
                print(f"  TELEGRAM ERROR: {type(exc).__name__}: {exc}")
                print("  Previous state preserved so the alert can retry.")
                continue

        states[target["target_key"]] = {
            "movie": target["movie"],
            "requested_date": target["requested_date"],
            "venue_code": target["venue_code"],
            "screen": target.get("screen", ""),
            "format": target.get("format", ""),
            "language": target.get("language", ""),
            "bookable": bookable,
            "last_status": status,
            "checked_at": int(time.time()),
        }

    save_json(STATE_PATH, state)
    print("\nFinished checking configured targets.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"FATAL: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
