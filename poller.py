
#!/usr/bin/env python3
"""BookMyShow movie-ticket alert watcher."""

import json
import os
import re
import sys
import time
import urllib.parse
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
            key = "|".join([movie.casefold(), date, venue.casefold(), url])

            targets.append({
                "movie": movie,
                "requested_date": date,
                "venue_code": venue,
                "venue_label": label,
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
                "Referer":
                    "https://in.bookmyshow.com/explore/movies-chennai"
            },
        )

    response.raise_for_status()

    if not response.text.strip():
        raise RuntimeError("BookMyShow returned an empty response.")

    return response.text


def normalize(value):
    return re.sub(r"[^a-z0-9]", "", str(value).casefold())



def is_available_bms_date(page, target):
    """Detect a bookable show for the configured movie and date."""
    movie = target["movie"].strip()
    requested = str(target["requested_date"])
    wanted = normalize(movie)

    # Confirm the response includes a booking URL for the requested date.
    page_dates = re.findall(
        r"/buytickets/[^\"'<> ]*/(20\d{6})",
        page,
    )

    print(f"  Booking page dates: {sorted(set(page_dates))}")

    if requested not in page_dates:
        print("  UNKNOWN: requested date not confirmed in booking URLs.")
        return None

    # Use the same movie-section pattern as the working Jailer 2 script.
    sections = re.split(
        r'(?=<div class="sc-1412vr2-0\b)',
        page,
    )

    matching_sections = []

    for section in sections:
        plain = re.sub(r"<[^>]+>", " ", section)

        if wanted in normalize(plain):
            matching_sections.append(section)

    if not matching_sections:
        print(f"  UNKNOWN: could not identify movie section for {movie}.")
        return None

    for section in matching_sections:
        buttons = re.findall(
            r"<div\b[^>]*\brole=\"button\"[^>]*>",
            section,
            re.IGNORECASE,
        )

        for button in buttons:
            is_book_button = re.search(
                r'\baria-label="Book[^"]*"',
                button,
                re.IGNORECASE,
            )

            is_disabled = re.search(
                r'\baria-disabled="true"',
                button,
                re.IGNORECASE,
            )

            if is_book_button and not is_disabled:
                print(
                    f"  Bookable show detected: "
                    f"{movie} on {requested}."
                )
                return True

    print(f"  No enabled Book button found for {movie} on {requested}.")
    return False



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
            available = is_available(page, target)
        except Exception as exc:
            print(f"  ERROR: {type(exc).__name__}: {exc}")
            print("  Previous state preserved.")
            continue

        # Never save an inconclusive result as unavailable.
        if available is None:
            print("  UNKNOWN: keeping previous state; will retry next run.")
            continue

        was_available = bool(previous.get("available", False))
        print(f"  available={available} (was {was_available})")

        if available and not was_available:
            
            date = target["requested_date"]
            pretty_date = f"{date[6:8]}-{date[4:6]}-{date[:4]}"

            message = (
                "🎟️ <b>MOVIE TICKET ALERT</b>\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                f"🎬 <b>{target['movie']}</b>\n\n"
                "📍 <b>Theatre</b>\n"
                f"{target['venue_label']}\n\n"
                "📅 <b>Requested date</b>\n"
                f"{pretty_date}\n\n"
                "🟢 <b>Booking button detected!</b>\n"
                "Open BookMyShow to confirm availability "
                "and select your seats.\n\n"
                f'🔗 <a href="{target["target_url"]}">'
                "BOOK TICKETS NOW</a>\n\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "🤖 <i>Automated ticket availability alert</i>"
            )


            try:
                send_telegram(message)
                print("  Telegram alert sent.")
            except Exception as exc:
                print(f"  TELEGRAM ERROR: {type(exc).__name__}: {exc}")
                print("  Previous state preserved so the alert can retry.")
                continue

        states[target["target_key"]] = {
            "movie": target["movie"],
            "requested_date": target["requested_date"],
            "venue_code": target["venue_code"],
            "available": available,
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
