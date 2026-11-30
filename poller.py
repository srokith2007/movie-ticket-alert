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
        raise ValueError(
            f"Invalid JSON in {path.name}: {exc}"
        ) from exc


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

            if "EVENT_CODE" in template:
                print(
                    f"WARNING: {label} URL still contains EVENT_CODE "
                    "placeholder; replace it with a real BookMyShow event code."
                )

            url = template.format(
                date=date,
                venue_code=venue,
                movie=urllib.parse.quote(movie),
            )

            key = "|".join([
                movie.casefold(),
                date,
                venue.casefold(),
                screen.casefold(),
                show_format.casefold(),
                language.casefold(),
                url,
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

    unique = {
        target["target_key"]: target
        for target in targets
    }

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
            session.get(
                "https://in.bookmyshow.com/",
                timeout=30,
                proxies=proxies,
            )
        except requests.RequestException:
            pass

        response = session.get(
            target["target_url"],
            timeout=45,
            proxies=proxies,
            headers={
                "Referer": (
                    "https://in.bookmyshow.com/explore/movies-chennai"
                )
            },
        )

    response.raise_for_status()

    if not response.text.strip():
        raise RuntimeError("BookMyShow returned an empty response.")

    return response.text


def normalize(value):
    return re.sub(r"[^a-z0-9]", "", str(value).casefold())



def is_regular_screen(screen_name):
    """Return True only for explicitly named standard auditoriums."""
    text = str(screen_name or "").strip()
    if re.search(
        r"\b(imax|infinity\s*vision|4\s*d\s*x|pxl|screen\s*x|"
        r"dolby\s*cinema|playhouse|luxe|onyx|ice)\b",
        text,
        re.IGNORECASE,
    ):
        return False
    return bool(
        re.search(
            r"\b(?:audi|auditorium)\s*[-#]?\s*\d+\b",
            text,
            re.IGNORECASE,
        )
    )


def extract_initial_state(page):
    """Read BookMyShow's window.__INITIAL_STATE__ JSON object."""
    scripts = re.findall(
        r"<script\b[^>]*>(.*?)</script>",
        page,
        flags=re.IGNORECASE | re.DOTALL,
    )
    for script in scripts:
        if "window.__INITIAL_STATE__" not in script:
            continue
        try:
            _, payload = script.split("=", 1)
            payload = payload.strip().rstrip(";").strip()
            return json.loads(payload)
        except (ValueError, json.JSONDecodeError):
            continue
    return None


def find_matching_show(page, target):
    """
    Find a show listed in BookMyShow's embedded showtime data.
    This confirms a matching show listing, NOT live seat availability.
    Returns (status, show): MATCH, NO_MATCH, or UNKNOWN.
    """
    requested = str(target["requested_date"])
    venue = target["venue_code"]
    state = extract_initial_state(page)

    if not isinstance(state, dict):
        print("  UNKNOWN: BookMyShow embedded showtime data was not found.")
        return "UNKNOWN", None

    queries = (
        state.get("venueShowtimesFunctionalApi", {})
        .get("queries", {})
    )
    query_key = f"getShowtimesByVenue-{venue}-{requested}"
    query = queries.get(query_key)

    if not isinstance(query, dict):
        # Fallback: find a query key containing the configured venue and date.
        query = next(
            (
                value for key, value in queries.items()
                if venue.casefold() in str(key).casefold()
                and requested in str(key)
                and isinstance(value, dict)
            ),
            None,
        )

    if not isinstance(query, dict):
        print("  UNKNOWN: no embedded showtime query matched this venue/date.")
        return "UNKNOWN", None

    data = query.get("data", {})
    transformed = data.get("showDetailsTransformed", {}) if isinstance(data, dict) else {}
    events = transformed.get("Event", []) if isinstance(transformed, dict) else []

    if not isinstance(events, list):
        print("  UNKNOWN: embedded showtime event list has an unexpected format.")
        return "UNKNOWN", None

    wanted_movie = normalize(target["movie"])
    wanted_format = normalize(target.get("format", ""))
    wanted_language = normalize(target.get("language", ""))
    configured_screen = target.get("screen", "").strip()
    regular_mode = configured_screen.casefold() == "regular"

    matching_movie_seen = False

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
            if wanted_language and normalize(language) != wanted_language:
                continue
            if wanted_format and normalize(dimension) != wanted_format:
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
                if regular_mode:
                    if not is_regular_screen(screen_name):
                        continue
                elif configured_screen and normalize(screen_name) != normalize(configured_screen):
                    continue

                return "MATCH", {
                    "movie": event_title,
                    "screen": screen_name or "Not specified",
                    "format": dimension or target.get("format", ""),
                    "language": language or target.get("language", ""),
                    "time": str(show.get("ShowTime", "")),
                    "session_id": str(show.get("SessionId", "")),
                }

    if not matching_movie_seen:
        print(f"  NO MATCH: movie '{target['movie']}' is not listed for this venue/date.")
    else:
        print(
            "  NO MATCH: movie is listed, but no show matched the configured "
            "screen, format, and language."
        )
    return "NO_MATCH", None

def send_telegram(message):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    if not token or not chat_id:
        raise RuntimeError(
            "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID secret."
        )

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
            f"{target['venue_label']}"
        )
        print(f"\n[{label}]")
        print(f"  URL: {target['target_url']}")

        previous = states.get(target["target_key"], {})

        try:
            page = fetch(target)
            Path("debug_booking_page.html").write_text(page, encoding="utf-8")
            print("Saved debug_booking_page.html")
            status, show = find_matching_show(page, target)
        except Exception as exc:
            print(f"  ERROR: {type(exc).__name__}: {exc}")
            print("  Previous state preserved.")
            continue

        if status == "UNKNOWN":
            print("  UNKNOWN: keeping previous state; will retry next run.")
            continue

        match_found = status == "MATCH"
        was_match_found = bool(previous.get("match_found", False))

        if match_found:
            date = target["requested_date"]
            pretty_date = f"{date[6:8]}-{date[4:6]}-{date[:4]}"
            print("  MATCH FOUND: show is listed in BookMyShow showtime data.")
            print(
                f"  Movie: {show['movie']}\n"
                f"  Theatre: {target['venue_label']}\n"
                f"  Screen: {show['screen']}\n"
                f"  Format: {show['format']}\n"
                f"  Language: {show['language']}\n"
                f"  Time: {show['time'] or 'Not provided'}\n"
                f"  Date: {pretty_date}\n"
                "  Booking status: NOT VERIFIED by this detector"
            )

            if not was_match_found:
                message = (
                    "🎬 MATCHING SHOW LISTED ON BOOKMYSHOW\n\n"
                    f"Movie: {show['movie']}\n"
                    f"Theatre: {target['venue_label']}\n"
                    f"Screen: {show['screen']}\n"
                    f"Format: {show['format']}\n"
                    f"Language: {show['language']}\n"
                    f"Show time: {show['time'] or 'Not provided'}\n"
                    f"Date: {pretty_date}\n\n"
                    f"Check booking here: {target['target_url']}\n\n"
                    "Note: This alert confirms that the matching show is "
                    "listed. It does NOT confirm that seats are currently "
                    "available or that booking is enabled."
                )
                try:
                    send_telegram(message)
                    print("  Telegram match alert sent.")
                except Exception as exc:
                    print(f"  TELEGRAM ERROR: {type(exc).__name__}: {exc}")
                    print("  Previous state preserved so the alert can retry.")
                    continue
        else:
            print("  NO MATCHING SHOW: configured filters did not match.")

        states[target["target_key"]] = {
            "movie": target["movie"],
            "requested_date": target["requested_date"],
            "venue_code": target["venue_code"],
            "screen": target.get("screen", ""),
            "format": target.get("format", ""),
            "language": target.get("language", ""),
            "match_found": match_found,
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
