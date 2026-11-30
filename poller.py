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


def is_regular_screen(card_text):
    """
    Treat named standard auditoriums (for example AUDI 1 / AUDI 3) as
    regular screens. Exclude explicitly branded premium/special formats.
    """
    text = str(card_text).casefold()

    special_screen_patterns = (
        r"\\bimax\\b",
        r"\\binfinity\\s*vision\\b",
        r"\\b4\\s*d\\s*x\\b",
        r"\\bpxl\\b",
        r"\\bscreen\\s*x\\b",
        r"\\bdolby\\s*cinema\\b",
        r"\\bplayhouse\\b",
        r"\\bluxe\\b",
        r"\\bonyx\\b",
        r"\\bice\\b",
    )
    if any(re.search(pattern, text, re.IGNORECASE) for pattern in special_screen_patterns):
        return False

    # BookMyShow commonly identifies standard auditoriums as AUDI 1,
    # AUDI 2, AUDI 3, etc. Do not treat an unknown label as regular.
    return bool(re.search(r"\\b(?:audi|auditorium)\\s*[-#]?\\s*\\d+\\b", text, re.IGNORECASE))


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


def is_available_bms_date(page, target):
    """
    Detect availability only when all configured labels and an enabled
    Book button occur inside the same reasonably small div container.

    If the page structure does not provide enough evidence, return None.
    """
    movie = target["movie"].strip()
    requested = str(target["requested_date"])
    wanted_movie = normalize(movie)

    page_dates = re.findall(
        r"/buytickets/[^\"'<> ]*/(20\d{6})",
        page,
    )

    print(f"  Booking page dates: {sorted(set(page_dates))}")

    if requested not in page_dates:
        print("  UNKNOWN: requested date not confirmed in booking URLs.")
        return None

    sections = re.split(
        r'(?=<div class="sc-1412vr2-0\b)',
        page,
    )

    matching_sections = []
    for section in sections:
        plain = re.sub(r"<[^>]+>", " ", section)
        if wanted_movie in normalize(plain):
            matching_sections.append(section)

    if not matching_sections:
        print(f"  UNKNOWN: could not identify movie section for {movie}.")
        return None

    configured_screen = target.get("screen", "").strip()
    regular_screen_mode = configured_screen.casefold() == "regular"

    required_filters = {
        "screen": configured_screen,
        "format": target.get("format", "").strip(),
        "language": target.get("language", "").strip(),
    }
    # "Regular" is a category, not a literal BookMyShow label. Identify
    # standard AUDI/AUDITORIUM names and reject known premium screen types.
    if regular_screen_mode:
        required_filters.pop("screen")

    required_filters = {
        name: value
        for name, value in required_filters.items()
        if value
    }

    if not required_filters:
        print("  UNKNOWN: no screen/format/language filters configured.")
        return None

    saw_filter_text = False
    saw_matching_card = False

    for section in matching_sections:
        parser = ShowCardParser()
        try:
            parser.feed(section)
            parser.close()
        except Exception as exc:
            print(f"  UNKNOWN: could not parse show-card HTML: {exc}")
            continue

        candidate_nodes = sorted(
            parser.nodes,
            key=lambda item: len(" ".join(item["text"])),
        )

        for node in candidate_nodes:
            card_text = " ".join(node["text"])
            normalized_card = normalize(card_text)

            if regular_screen_mode and not is_regular_screen(card_text):
                continue

            missing = [
                name
                for name, value in required_filters.items()
                if normalize(value) not in normalized_card
            ]

            if missing:
                continue

            saw_filter_text = True

            # A very large container may be the whole movie section, not
            # one show card. Never trust filters found only in such a wrapper.
            if len(card_text) > 800:
                continue

            if not node["buttons"]:
                continue

            saw_matching_card = True

            if any(
                not button["aria_disabled"] and not button["disabled"]
                for button in node["buttons"]
            ):
                print(
                    "  VERIFIED MATCH: configured screen, format, language "
                    "and an enabled Book button occur in the same show-card "
                    "container."
                )
                return True

    if saw_matching_card:
        print(
            "  NOT AVAILABLE: a matching show-card container was found, "
            "but its Book button is disabled."
        )
        return False

    if saw_filter_text:
        print(
            "  UNKNOWN: filter labels were found, but not together with a "
            "Book button inside a sufficiently small show-card container."
        )
    else:
        if regular_screen_mode:
            print(
                "  UNKNOWN: no regular AUDI/AUDITORIUM show card with the "
                "configured format/language and Book button was confirmed."
            )
        else:
            print(
                "  UNKNOWN: configured screen/format/language labels were not "
                "all found together in a show-card container."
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
