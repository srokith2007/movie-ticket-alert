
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
    "Accept": "text/html,application/xhtml+xml,application/json,*/*",
    "Accept-Language": "en-IN,en;q=0.9",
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


def save_json(path, value):
    temporary_path = path.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps(value, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(path)


def load_targets(config):
    movies = config.get("movies")

    if not isinstance(movies, list) or not movies:
        raise ValueError(
            "config.json must contain a non-empty movies list."
        )

    targets = []

    for entry in movies:
        movie = str(entry.get("movie", "")).strip()
        requested_date = str(
            entry.get("requested_date", "")
        ).strip()
        theatres = entry.get("theatres", [])

        if not movie:
            raise ValueError("A movie name is missing.")

        if not re.fullmatch(r"20\d{6}", requested_date):
            raise ValueError(
                f"Invalid date for {movie}: {requested_date}. "
                "Use YYYYMMDD."
            )

        if not isinstance(theatres, list) or not theatres:
            raise ValueError(
                f"No theatres configured for {movie}."
            )

        for theatre in theatres:
            venue_code = str(
                theatre.get("venue_code", "")
            ).strip()
            venue_label = str(
                theatre.get("venue_label", venue_code)
            ).strip()
            template = str(
                theatre.get(
                    "url_template",
                    config.get("url_template", ""),
                )
            ).strip()

            if not venue_code:
                raise ValueError(
                    f"Missing venue_code for {movie}."
                )

            if "{date}" not in template:
                raise ValueError(
                    f"The URL template for {venue_label} "
                    "must contain {date}."
                )

            try:
                url = template.format(
                    date=requested_date,
                    venue_code=venue_code,
                    movie=urllib.parse.quote(movie),
                )
            except (KeyError, ValueError) as exc:
                raise ValueError(
                    f"Invalid URL template: {template}"
                ) from exc

            key = "|".join(
                [
                    movie.casefold(),
                    requested_date,
                    venue_code.casefold(),
                    url,
                ]
            )

            targets.append(
                {
                    "movie": movie,
                    "requested_date": requested_date,
                    "venue_code": venue_code,
                    "venue_label": venue_label,
                    "requested_date": requested_date,
                    "target_url": url,
                    "target_key": key,
                    "detector": config.get(
                        "detector", "bms_date"
                    ),
                }
            )

    unique = {}
    for target in targets:
        unique[target["target_key"]] = target

    return list(unique.values())


def fetch(target):
    scraper_key = os.environ.get(
        "SCRAPERAPI_KEY", ""
    ).strip()

    if scraper_key:
        api_url = "https://api.scraperapi.com/"
        response = requests.get(
            api_url,
            params={
                "api_key": scraper_key,
                "country_code": "in",
                "url": target["target_url"],
            },
            headers=DEFAULT_HEADERS,
            timeout=90,
        )
    else:
        proxy = os.environ.get("PROXY_URL", "").strip()
        proxies = (
            {"http": proxy, "https": proxy}
            if proxy
            else None
        )

        response = requests.get(
            target["target_url"],
            headers=DEFAULT_HEADERS,
            timeout=45,
            proxies=proxies,
        )

    response.raise_for_status()

    if not response.text.strip():
        raise RuntimeError("BookMyShow returned an empty response.")

    return response.text


def normalize(value):
    return re.sub(
        r"[^a-z0-9]",
        "",
        str(value).casefold(),
    )


def is_available_bms_date(page_text, target):
    """Return True, False, or None when availability is unknown.

    True: an exact-date show with a matching enabled Book button
          was detected.
    False: recognizable movie/show data was found, but no
           matching bookable show was detected.
    None: the response does not contain enough trustworthy data.
    """
    movie = target["movie"]
    requested = target["requested_date"]
    wanted = normalize(movie)

    print(
        f"  Response: {len(page_text)} characters; "
        f"showDateCode occurrences: "
        f"{page_text.count('showDateCode')}"
    )

    # The previous response contained no showDateCode and no movie
    # titles. In that situation, a negative result is not trustworthy.
    if "showDateCode" not in page_text:
        print(
            "  UNKNOWN: response contains no showDateCode data. "
            "Not marking tickets unavailable."
        )
        return None

    # Split into likely movie cards, but do not assume that a card
    # exists if BookMyShow has changed its page structure.
    sections = re.split(
        r'(?=<div\b[^>]*class=["\'][^"\']*sc-1412vr2-0)',
        page_text,
        flags=re.IGNORECASE,
    )

    matching_sections = []

    for section in sections:
        plain = re.sub(r"<[^>]+>", " ", section)
        plain = (
            plain.replace("&amp;", "&")
            .replace("&#x27;", "'")
            .replace("&quot;", '"')
            .replace("&#39;", "'")
        )

        if wanted in normalize(plain):
            matching_sections.append(section)

    if not matching_sections:
        print(
            f"  UNKNOWN: no identifiable section for {movie!r}. "
            "The page format or response may have changed."
        )
        return None

    # Check each session's date inside the matching movie section.
    show_pattern = re.compile(
        r'"additionalData"\s*:\s*\{'
        r'[^{}]*?'
        r'"sessionId"\s*:\s*"([^"]+)"'
        r'[^{}]*?'
        r'"availStatus"\s*:\s*"([^"]+)"'
        r'[^{}]*?'
        r'"showDateCode"\s*:\s*"(20\d{6})"'
        r'[^{}]*?'
        r'"showDateTime"\s*:\s*"([^"]+)"'
        r'[^{}]*?'
        r'"showTimeCode"\s*:\s*"([^"]+)"'
        r'[^{}]*?'
        r'"showTime"\s*:\s*"([^"]+)"'
        r'[^{}]*?'
        r'"attributes"\s*:\s*"([^"]*)"',
        re.IGNORECASE,
    )

    found_date_session = False

    for section in matching_sections:
        for match in show_pattern.finditer(section):
            (
                session_id,
                avail_status,
                show_date,
                show_datetime,
                show_time_code,
                show_time,
                attributes,
            ) = match.groups()

            if show_date != requested:
                continue

            found_date_session = True

            # Only match a button whose accessible label names this
            # session's showtime.
            buttons = re.findall(
                r"<[^>]*\brole=[\"']button[\"'][^>]*>",
                section,
                re.IGNORECASE,
            )

            for button in buttons:
                label = re.search(
                    r'\baria-label=["\']Book\s+([^"\']+)["\']',
                    button,
                    re.IGNORECASE,
                )

                if not label:
                    continue

                if normalize(label.group(1)) != normalize(show_time):
                    continue

                disabled = re.search(
                    r'\baria-disabled=["\']true["\']',
                    button,
                    re.IGNORECASE,
                )

                if disabled:
                    continue

                print(
                    f"  Exact-date show detected: {show_time}; "
                    f"session={session_id}; "
                    f"availability status={avail_status}."
                )
                return True

    if found_date_session:
        print(
            "  Exact-date session data exists, but a matching "
            "enabled Book button was not found."
        )
        print(
            "  UNKNOWN: refusing to report unavailable because "
            "the button structure may have changed."
        )
        return None

    # Do not claim the target date is unavailable merely because
    # a regex failed to find a session in the expected format.
    print(
        "  UNKNOWN: the movie section exists, but no matching "
        "exact-date session was parsed. The detector may need "
        "to be adapted to the current response."
    )
    return None


def is_available(page_text, target):
    detector = target.get("detector", "bms_date")

    if detector == "bms_date":
        return is_available_bms_date(page_text, target)

    raise ValueError(
        f"Unsupported detector: {detector!r}"
    )


def send_telegram(message):
    token = os.environ.get(
        "TELEGRAM_BOT_TOKEN", ""
    ).strip()
    chat_id = os.environ.get(
        "TELEGRAM_CHAT_ID", ""
    ).strip()

    if not token or not chat_id:
        raise RuntimeError(
            "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID."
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

    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(
            f"Telegram did not confirm the message: {result}"
        )


def main():
    config = load_json(CONFIG_PATH, {})
    targets = load_targets(config)

    state = load_json(
        STATE_PATH,
        {"targets": {}},
    )

    if not isinstance(state, dict):
        state = {"targets": {}}

    target_states = state.setdefault("targets", {})

    if not isinstance(target_states, dict):
        target_states = {}
        state["targets"] = target_states

    print(
        f"Checking {len(targets)} movie/date/theatre "
        "combination(s)."
    )

    for target in targets:
        label = (
            f"{target['movie']} @ "
            f"{target['requested_date']} | "
            f"{target['venue_label']}"
        )

        print(f"\n[{label}]")
        print(f"  URL: {target['target_url']}")

        previous = target_states.get(
            target["target_key"], {}
        )

        try:
            page = fetch(target)
            available = is_available(page, target)
        except Exception as exc:
            print(
                f"  ERROR: {type(exc).__name__}: {exc}"
            )
            print("  Previous state preserved.")
            continue

        # None means the response cannot support a reliable decision.
        # Preserve state and wait for the next scheduled run.
        if available is None:
            print(
                "  Status UNKNOWN. State unchanged; "
                "will retry on the next run."
            )
            continue

        was_available = bool(
            previous.get("available", False)
        )

        print(
            f"  available={available} "
            f"(was {was_available})"
        )

        if available and not was_available:
            message = (
                "🎟️ Movie booking may be open!\n"
                f"Movie: {target['movie']}\n"
                f"Date: {target['requested_date']}\n"
                f"Theatre: {target['venue_label']}\n"
                f"BookMyShow: {target['target_url']}\n\n"
                "Open the link to confirm the showtime "
                "and complete booking."
            )

            try:
                send_telegram(message)
                print("  Telegram alert sent.")
            except Exception as exc:
                print(
                    f"  TELEGRAM ERROR: "
                    f"{type(exc).__name__}: {exc}"
                )
                print("  Previous state preserved.")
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
        print(
            f"FATAL: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        sys.exit(1)

