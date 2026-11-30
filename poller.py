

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


class ShowCardParser(HTMLParser):
    """Collect div containers and the Book buttons contained in each one."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.nodes = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = {key.lower(): (value or "") for key, value in attrs}
        if tag.lower() in ("script", "style"):
            self.skip_depth += 1
            return

        if self.skip_depth:
            return

        if tag.lower() == "div":
            node = {"text": [], "buttons": [], "attrs": attrs}
            self.nodes.append(node)
            self.stack.append(node)

        if attrs.get("role", "").lower() == "button":
            aria_label = attrs.get("aria-label", "").strip()
            if aria_label.casefold().startswith("book"):
                button = {
                    "aria_label": aria_label,
                    "aria_disabled": attrs.get("aria-disabled", "").casefold() == "true",
                    "disabled": "disabled" in attrs,
                }
                # Attach the button to every containing div. A candidate
                # container must contain both this button and all filter text.
                for node in self.stack:
                    node["buttons"].append(button)

    def handle_endtag(self, tag):
        if tag.lower() in ("script", "style") and self.skip_depth:
            self.skip_depth -= 1
            return

        if self.skip_depth:
            return

        if tag.lower() == "div" and self.stack:
            self.stack.pop()

    def handle_data(self, data):
        if self.skip_depth or not data.strip():
            return
        for node in self.stack:
            node["text"].append(data)


def extract_initial_state(page):
    """Read BookMyShow's embedded initial-state JSON."""
    scripts = re.findall(
        r"<script\b[^>]*>(.*?)</script>",
        page,
        flags=re.IGNORECASE | re.DOTALL,
    )

    decoder = json.JSONDecoder()

    for script in scripts:
        marker = "window.__INITIAL_STATE__"
        marker_index = script.find(marker)
        if marker_index < 0:
            continue

        assignment = script.find("=", marker_index + len(marker))
        if assignment < 0:
            continue

        raw_json = script[assignment + 1:].strip()
        try:
            state, _ = decoder.raw_decode(raw_json)
            if isinstance(state, dict):
                return state
        except json.JSONDecodeError:
            continue

    return None


def find_movie_events(value, wanted_movie):
    """Recursively find event objects with the requested EventTitle."""
    matches = []

    if isinstance(value, dict):
        title = value.get("EventTitle")
        if title and normalize(title) == wanted_movie:
            matches.append(value)

        for child in value.values():
            matches.extend(find_movie_events(child, wanted_movie))

    elif isinstance(value, list):
        for child in value:
            matches.extend(find_movie_events(child, wanted_movie))

    return matches


def is_available_bms_date(page, target):
    """
    Detect a matching show from BookMyShow's embedded showtime JSON.

    True: a matching show has positive available seats and a non-empty
    BestBuy value, with a non-closed availability status.
    False: matching show(s) are explicitly marked sold out/unavailable.
    None: the page does not provide enough evidence.
    """
    requested = str(target["requested_date"])
    wanted_movie = normalize(target["movie"])

    page_dates = re.findall(
        r"/buytickets/[^\"'<> ]*/(20\d{6})",
        page,
    )
    print(f"  Booking page dates: {sorted(set(page_dates))}")

    if requested not in page_dates:
        print("  UNKNOWN: requested date not confirmed in booking URLs.")
        return None

    state = extract_initial_state(page)
    if state is None:
        print("  UNKNOWN: BookMyShow embedded showtime data was not found.")
        return None

    movie_events = find_movie_events(state, wanted_movie)
    if not movie_events:
        print(f"  UNKNOWN: could not find movie data for {target['movie']}.")
        return None

    wanted_language = normalize(target.get("language", ""))
    wanted_format = normalize(target.get("format", ""))
    wanted_screen = normalize(target.get("screen", ""))

    matching_shows = []
    saw_movie_variant = False

    for event in movie_events:
        child_events = event.get("ChildEvents", [])
        if not isinstance(child_events, list):
            continue

        for child in child_events:
            language = normalize(child.get("EventLanguage", ""))
            dimension = normalize(child.get("EventDimension", ""))
            event_name = normalize(child.get("EventName", ""))

            if wanted_language and wanted_language not in (language + event_name):
                continue
            if wanted_format and wanted_format != dimension:
                continue

            saw_movie_variant = True

            showtimes = child.get("ShowTimes", [])
            if not isinstance(showtimes, list):
                continue

            for show in showtimes:
                show_date = str(show.get("ShowDateCode", ""))
                if show_date != requested:
                    continue

                screen_name = str(show.get("ScreenName", "")).strip()
                normalized_screen = normalize(screen_name)

                # "Normal" means any regular auditorium, excluding
                # Infinity Vision. It is not a literal BMS screen name.
                if wanted_screen in ("normal", "normalscreen", "normalscreens"):
                    if "infinity" in normalized_screen:
                        continue
                elif wanted_screen:
                    if wanted_screen not in normalized_screen:
                        continue

                matching_shows.append(show)

    if not saw_movie_variant:
        print(
            "  UNKNOWN: movie was found, but the requested language/format "
            "variant was not confirmed."
        )
        return None

    if not matching_shows:
        print(
            "  UNKNOWN: no showtime matched the requested date, language, "
            "format and screen preference."
        )
        return None

    bookable = []
    explicitly_unavailable = []

    for show in matching_shows:
        try:
            seats = int(show.get("BestAvailableSeats", 0) or 0)
        except (TypeError, ValueError):
            seats = None

        best_buy = str(show.get("BestBuy", "") or "").strip()
        avail_status = str(show.get("AvailStatus", "")).strip()

        if seats is not None and seats > 0 and best_buy and avail_status != "3":
            bookable.append(show)
        elif seats == 0 and not best_buy and avail_status == "3":
            explicitly_unavailable.append(show)

    if bookable:
        show = bookable[0]
        print(
            "  VERIFIED MATCH: "
            f"{show.get('ScreenName', 'Screen unknown')} | "
            f"{show.get('ShowTime', 'Time unknown')} | "
            f"{show.get('BestAvailableSeats')} seats reported."
        )
        return True

    if len(explicitly_unavailable) == len(matching_shows):
        print(
            "  NOT AVAILABLE: matching showtime(s) were found, but "
            "BookMyShow reports zero available seats."
        )
        return False

    print(
        "  UNKNOWN: matching showtime(s) were found, but their booking "
        "status is inconclusive."
    )
    print("  No availability alert will be sent for an UNKNOWN result.")
    return None


def is_available(page, target):
    detector = target.get("detector", "bms_date")

    if detector == "bms_date":
        return is_available_bms_date(page, target)

    raise ValueError(f"Unsupported detector: {detector!r}")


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
            Path("debug_booking_page.html").write_text(
                page,
                encoding="utf-8"
            )
            print("Saved debug_booking_page.html")
            available = is_available(page, target)

        except Exception as exc:
            print(f"  ERROR: {type(exc).__name__}: {exc}")
            print("  Previous state preserved.")
            continue

        if available is None:
            print("  UNKNOWN: keeping previous state; will retry next run.")
            continue

        was_available = bool(previous.get("available", False))

        print(f"  available={available} (was {was_available})")

        date = target["requested_date"]
        pretty_date = f"{date[6:8]}-{date[4:6]}-{date[:4]}"

        print(
            f"  Movie: {target['movie']}\n"
            f"  Theatre: {target['venue_label']}\n"
            f"  Screen: {target.get('screen', '')}\n"
            f"  Format: {target.get('format', '')}\n"
            f"  Language: {target.get('language', '')}\n"
            f"  Date: {pretty_date}\n"
            f"  Status: {'AVAILABLE' if available else 'NOT AVAILABLE'}"
        )

        if available and not was_available:
            venue = (
                target.get("venue_label")
                or target.get("venue_code")
                or ""
            )

            venue_line = f"Theatre: {venue}\n" if venue else ""

            message = (
                "🎬 MATCHING SHOW MAY BE BOOKABLE!\n\n"
                f"Movie: {target.get('movie', 'Movie')}\n"
                f"{venue_line}"
                f"Screen: {target.get('screen', 'Not specified')}\n"
                f"Format: {target.get('format', 'Not specified')}\n"
                f"Language: {target.get('language', 'Not specified')}\n"
                f"Date: {pretty_date}\n\n"
                f"Book here: {target['target_url']}\n\n"
                "Please verify the exact show before payment."
            )

            try:
                send_telegram(message)
                print("  Telegram alert sent.")

            except Exception as exc:
                print(
                    f"  TELEGRAM ERROR: {type(exc).__name__}: {exc}"
                )
                print(
                    "  Previous state preserved so the alert can retry."
                )
                continue

        states[target["target_key"]] = {
            "movie": target["movie"],
            "requested_date": target["requested_date"],
            "venue_code": target["venue_code"],
            "screen": target.get("screen", ""),
            "format": target.get("format", ""),
            "language": target.get("language", ""),
            "available": available,
            "checked_at": int(time.time()),
        }

    save_json(STATE_PATH, state)

    print("\nFinished checking configured targets.")


if __name__ == "__main__":
    try:
        main()

    except Exception as exc:
        print(
            f"FATAL: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        sys.exit(1)
