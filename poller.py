import json
import os
import re
import sys
import time
import urllib.parse
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state.json"
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def load_json(path, default):
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path.name}: {exc}") from exc


def save_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_targets(config):
    """Expand config into one independent check per movie/date/theatre."""
    movies = config.get("movies")
    if not isinstance(movies, list) or not movies:
        raise ValueError("config.json must contain a non-empty 'movies' list.")

    targets = []
    for movie_entry in movies:
        movie = str(movie_entry.get("movie", "")).strip()
        requested_date = str(movie_entry.get("requested_date", "")).strip()
        theatres = movie_entry.get("theatres", [])

        if not movie:
            raise ValueError("Each movie entry needs a non-empty 'movie'.")
        if not re.fullmatch(r"20\d{6}", requested_date):
            raise ValueError(
                f"Invalid requested_date for {movie!r}: {requested_date!r}. "
                "Use YYYYMMDD, e.g. 20261106."
            )
        if not isinstance(theatres, list) or not theatres:
            raise ValueError(f"Movie {movie!r} needs at least one theatre in 'theatres'.")

        for theatre in theatres:
            venue_code = str(theatre.get("venue_code", "")).strip()
            venue_label = str(theatre.get("venue_label", venue_code)).strip()
            url_template = str(theatre.get("url_template", config.get("url_template", ""))).strip()
            if not venue_code:
                raise ValueError(f"A theatre for {movie!r} is missing 'venue_code'.")
            if not url_template:
                raise ValueError(
                    f"Theatre {venue_label!r} needs a 'url_template' containing {{date}}."
                )
            if "{date}" not in url_template:
                raise ValueError(f"The URL template for {venue_label!r} must contain '{{date}}'.")

            try:
                target_url = url_template.format(
                    date=requested_date,
                    venue_code=venue_code,
                    movie=urllib.parse.quote(movie),
                )
            except KeyError as exc:
                raise ValueError(f"Unknown placeholder in URL template: {exc}") from exc

            target_key = "|".join([movie.casefold(), requested_date, venue_code.casefold(), target_url])
            targets.append({
                "movie": movie,
                "requested_date": requested_date,
                "venue_code": venue_code,
                "venue_label": venue_label,
                "target_url": target_url,
                "target_key": target_key,
                "detector": config.get("detector", "bms_date"),
            })

    # Avoid duplicate checks if the same movie/date/theatre was accidentally entered twice.
    unique = {}
    for target in targets:
        unique[target["target_key"]] = target
    return list(unique.values())


def fetch(target):
    scraper_key = os.environ.get("SCRAPERAPI_KEY", "").strip()
    if scraper_key:
        api_url = "https://api.scraperapi.com/?" + urllib.parse.urlencode({
            "api_key": scraper_key,
            "country_code": "in",
            "url": target["target_url"],
        })
        response = requests.get(api_url, headers=DEFAULT_HEADERS, timeout=90)
        response.raise_for_status()
        return response.text

    session = requests.Session()
    session.headers.update(DEFAULT_HEADERS)
    proxy = os.environ.get("PROXY_URL", "").strip()
    proxies = {"http": proxy, "https": proxy} if proxy else None
    response = session.get(target["target_url"], timeout=45, proxies=proxies)
    response.raise_for_status()
    return response.text


def normalize(value):
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def is_available_bms_date(page_text, target):
    """Detect a show only when BookMyShow's show object has the exact target date.

    BookMyShow can serve a nearby bookable date for a future-date request. The
    URL and date-picker are not reliable; the per-show ``showDateCode`` is.
    """
    requested = target["requested_date"]
    movie = target["movie"]
    wanted = normalize(movie)

    # This shape comes from BookMyShow's serialized showtime data. Keep the
    # date attached to the individual session instead of trusting the page URL.
    show_pattern = re.compile(
        r'"additionalData":\{"sessionId":"(\d+)","availStatus":"(\d+)",'
        r'[^}]*?"showDateCode":"(20\d{6})","showDateTime":"(\d{12})",'
        r'"showTimeCode":"\d+","showTime":"([^"]+)","attributes":"([^"]*)"',
        re.IGNORECASE,
    )

    # Each card starts with this BookMyShow class prefix in the current page.
    # If the markup changes, fail closed rather than guessing from unrelated shows.
    sections = re.split(r'(?=<div class="sc-1412vr2-0\b)', page_text)
    matching_sections = 0
    target_date_sessions = 0

    for section in sections:
        plain = re.sub(r"<[^>]+>", " ", section)
        plain = plain.replace("&amp;", "&").replace("&#x27;", "'").replace("&quot;", '"')
        if wanted not in normalize(plain):
            continue
        matching_sections += 1

        for match in show_pattern.finditer(section):
            session_id, avail_status, show_date, show_datetime, show_time, attributes = match.groups()
            if show_date != requested:
                continue

            target_date_sessions += 1
            # Match the session's own time to an enabled Book button in the same
            # movie card. A disabled Book button must not trigger an alert.
            buttons = re.findall(
                r'<[^>]*\brole=["\']button["\'][^>]*>', section, re.IGNORECASE
            )
            for button in buttons:
                label = re.search(r'\baria-label=["\']Book\s+([^"\']+)["\']', button, re.IGNORECASE)
                if not label or normalize(label.group(1)) != normalize(show_time):
                    continue
                if re.search(r'\baria-disabled=["\']true["\']', button, re.IGNORECASE):
                    continue
                print(
                    f"  Exact-date show found: {movie} on {requested} at {show_time} "
                    f"(session {session_id}, availability status {avail_status})."
                )
                return True

    print(f"  Matching movie sections: {matching_sections}.")
    if target_date_sessions:
        print(f"  Found {target_date_sessions} target-date session(s), but no enabled matching Book button.")
    else:
        print(f"  No show object for {movie!r} has showDateCode={requested}.")
    return False


def is_available(page_text, target):
    detector = target.get("detector", "bms_date")
    if detector == "bms_date":
        return is_available_bms_date(page_text, target)
    raise ValueError(f"Unsupported detector: {detector!r}. Use 'bms_date'.")


def send_telegram(message):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID secret.")

    response = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": message, "disable_web_page_preview": True},
        timeout=30,
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API did not confirm the message: {result}")


def main():
    config = load_json(CONFIG_PATH, {})
    targets = load_targets(config)
    state = load_json(STATE_PATH, {"targets": {}})
    if not isinstance(state, dict):
        state = {"targets": {}}
    target_states = state.setdefault("targets", {})
    if not isinstance(target_states, dict):
        target_states = {}
        state["targets"] = target_states

    print(f"Checking {len(targets)} movie/date/theatre combination(s).")
    for target in targets:
        label = f"{target['movie']} @ {target['requested_date']} | {target['venue_label']}"
        previous = target_states.get(target["target_key"], {})
        print(f"\n[{label}]")
        print(f"  URL: {target['target_url']}")

        try:
            page = fetch(target)
            print(f"  Page response length: {len(page)} characters")
            print(f"Contains showDateCode: {'showDateCode' in page_text}")
            print(f"Contains Godzilla: {'Godzilla' in page_text}")
            print(f"Contains Ramayana: {'Ramayana' in page_text}")
            print(f"showDateCode occurrences: {page_text.count('showDateCode')}")
            print(f"Sample date codes: {re.findall(r'showDateCode.{0,30}', page_text)[:5]}")
            available = is_available(page, target)
        except Exception as exc:
            # Do not overwrite a previous state when a request fails; this avoids
            # sending duplicate alerts or treating a temporary error as unavailable.
            print(f"  ERROR while checking this target: {type(exc).__name__}: {exc}")
            continue

        was_available = bool(previous.get("available", False))
        print(f"  available={available} (was {was_available})")

        if available and not was_available:
            message = (
                "🎟️ Movie booking may be open!\n"
                f"Movie: {target['movie']}\n"
                f"Date: {target['requested_date']}\n"
                f"Theatre: {target['venue_label']}\n"
                f"BookMyShow: {target['target_url']}\n\n"
                "Please open the link to confirm the showtime and complete booking."
            )
            try:
                send_telegram(message)
                print("  Telegram alert sent.")
            except Exception as exc:
                print(f"  ERROR sending Telegram alert: {type(exc).__name__}: {exc}")
                # Keep the previous state unchanged so the next run retries the alert.
                continue

        target_states[target["target_key"]] = {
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

