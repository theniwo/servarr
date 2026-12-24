#!/usr/bin/env python3
"""Rate-limited series subtitle requests through the local Bazarr API."""

from __future__ import annotations

import argparse
import ast
import collections
import json
import os
import re
import sqlite3
import stat
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BAZARR_URL = os.environ.get("BAZARR_URL", "http://bazarr:6767").rstrip("/")
CONFIG_PATH = Path(os.environ.get("BAZARR_CONFIG", "/bazarr-config/config/config.yaml"))
DATABASE_PATH = Path(os.environ.get("BAZARR_DATABASE", "/bazarr-config/db/bazarr.db"))
STATE_PATH = Path(os.environ.get("QUEUE_STATE", "/state/queue-state.json"))
MEDIA_ROOT = Path(os.environ.get("MEDIA_ROOT", "/media/VIDEO"))
MAX_EPISODES_PER_RUN = int(os.environ.get("QUEUE_MAX_EPISODES", "10"))
MAX_DOWNLOADS_PER_RUN = int(os.environ.get("QUEUE_MAX_DOWNLOADS", "10"))
INTERVAL_SECONDS = int(os.environ.get("QUEUE_INTERVAL_SECONDS", "86400"))
RETRY_DAYS = int(os.environ.get("QUEUE_RETRY_DAYS", "14"))
REQUEST_DELAY_SECONDS = float(os.environ.get("QUEUE_REQUEST_DELAY_SECONDS", "15"))
REQUEST_TIMEOUT_SECONDS = int(os.environ.get("QUEUE_REQUEST_TIMEOUT_SECONDS", "180"))
MIN_SCORE = int(os.environ.get("QUEUE_MIN_SCORE", "70"))
PROFILE_ALL_NAME = "All"
PROFILE_NO_FORCED_NAME = "DE + EN (no forced)"


def log(message: str) -> None:
    print(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {message}", flush=True)


def truth(value: object) -> bool:
    return str(value).strip().lower() in {"true", "1", "yes", "on"}


def read_api_key() -> str:
    lines = CONFIG_PATH.read_text(encoding="utf-8").splitlines()
    auth_indent = None
    for line in lines:
        match = re.match(r"^(\s*)auth:\s*(?:#.*)?$", line)
        if match:
            auth_indent = len(match.group(1))
            continue
        if auth_indent is None:
            continue
        match = re.match(r"^(\s*)apikey:\s*(.*?)\s*(?:#.*)?$", line)
        if match and len(match.group(1)) > auth_indent:
            value = match.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if value:
                return value
        if line.strip() and not line.lstrip().startswith("#"):
            if len(line) - len(line.lstrip()) <= auth_indent:
                auth_indent = None
    raise RuntimeError("Bazarr API key was not found in the mounted config")


API_KEY = read_api_key()


def api_request(path: str, params=None, method: str = "GET", timeout: int | None = None):
    url = f"{BAZARR_URL}/api{path}"
    if params:
        url += "?" + urlencode(params, doseq=True)
    request = Request(
        url,
        headers={"X-API-KEY": API_KEY, "Accept": "application/json"},
        method=method,
    )
    try:
        with urlopen(request, timeout=timeout or REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read()
            if not body:
                return None
            return json.loads(body.decode("utf-8"))
    except HTTPError as error:
        detail = error.read(400).decode("utf-8", "replace").replace("\n", " ")
        raise RuntimeError(f"Bazarr {method} {path} returned HTTP {error.code}: {detail}") from error
    except URLError as error:
        raise RuntimeError(f"Bazarr {method} {path} failed: {error.reason}") from error


def db_connect() -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


def parse_audio_languages(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        result = ast.literal_eval(value)
    except (SyntaxError, ValueError):
        return []
    if not isinstance(result, (list, tuple)):
        return []
    return [str(language).strip().casefold() for language in result if str(language).strip()]


def is_office(title: str) -> bool:
    normalized = re.sub(r"\s+", " ", title).strip().casefold()
    return normalized in {"the office (us)", "the office us"}


def load_series_and_episodes(connection: sqlite3.Connection):
    series = {
        row["sonarrSeriesId"]: {"title": row["title"], "profile_id": row["profileId"]}
        for row in connection.execute(
            'SELECT "sonarrSeriesId", title, profileId FROM table_shows'
        )
    }
    episodes = list(
        connection.execute(
            'SELECT "sonarrEpisodeId", "sonarrSeriesId", title, season, episode, audio_language '
            'FROM table_episodes ORDER BY "sonarrSeriesId", season, episode'
        )
    )
    audio_by_series: dict[int, list[list[str]]] = collections.defaultdict(list)
    for episode in episodes:
        audio_by_series[episode["sonarrSeriesId"]].append(parse_audio_languages(episode["audio_language"]))

    exceptions = set()
    for series_id, info in series.items():
        if is_office(info["title"]):
            exceptions.add(series_id)
        else:
            languages = audio_by_series.get(series_id, [])
            if languages and all(items == ["english"] for items in languages):
                exceptions.add(series_id)
    return series, episodes, exceptions


def profile_ids(connection: sqlite3.Connection) -> tuple[int, int]:
    profiles = {
        row["name"]: row
        for row in connection.execute(
            'SELECT profileId, name, items FROM table_languages_profiles'
        )
    }
    all_row = profiles.get(PROFILE_ALL_NAME)
    regular_row = profiles.get(PROFILE_NO_FORCED_NAME)
    if all_row is None or regular_row is None:
        raise RuntimeError("Expected Bazarr DE/EN profiles are missing; run configure_bazarr.py first")

    def pairs(row):
        try:
            items = json.loads(row["items"] or "[]")
        except (TypeError, json.JSONDecodeError) as error:
            raise RuntimeError(f"Could not parse Bazarr language profile {row['name']}") from error
        return {(item.get("language"), truth(item.get("forced"))) for item in items if isinstance(item, dict)}

    expected_all = {("de", False), ("de", True), ("en", False), ("en", True)}
    expected_regular = {("de", False), ("en", False)}
    if pairs(all_row) != expected_all or pairs(regular_row) != expected_regular:
        raise RuntimeError("Bazarr DE/EN profile contents do not match the queue policy")
    return int(all_row["profileId"]), int(regular_row["profileId"])


def ensure_profile_assignments(connection: sqlite3.Connection, all_id: int, regular_id: int) -> None:
    series, _, exceptions = load_series_and_episodes(connection)
    changes = []
    for series_id, info in series.items():
        expected = regular_id if series_id in exceptions else all_id
        if info["profile_id"] != expected:
            changes.append((series_id, expected))
    if not changes:
        return
    for offset in range(0, len(changes), 40):
        params = []
        for series_id, profile_id in changes[offset:offset + 40]:
            params.extend((("seriesid", series_id), ("profileid", profile_id)))
        api_request("/series", params=params, method="POST", timeout=60)
    log(f"Assigned subtitle profiles for {len(changes)} series")


def load_state() -> dict:
    try:
        value = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            value.setdefault("attempted_at", {})
            value.setdefault("series_cursor", 0)
            value.setdefault("last_started_at", 0)
            return value
    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, OSError) as error:
        log(f"State file could not be read; starting with empty queue state: {error}")
    return {"attempted_at": {}, "series_cursor": 0, "last_started_at": 0}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".queue-state-", suffix=".tmp", dir=STATE_PATH.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, STATE_PATH)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def desired_pairs(series_id: int, exceptions: set[int]) -> list[tuple[str, bool]]:
    pairs = [("de", False), ("en", False)]
    if series_id not in exceptions:
        pairs.extend((("de", True), ("en", True)))
    return pairs


def compute_due_queue(connection: sqlite3.Connection, state: dict, now: float):
    series, episodes, exceptions = load_series_and_episodes(connection)
    tracks: dict[int, set[tuple[str, bool]]] = collections.defaultdict(set)
    for row in connection.execute(
        'SELECT "sonarrEpisodeId", language, forced, hi FROM table_episodes_subtitles'
    ):
        language = (row["language"] or "").casefold()
        if language in {"de", "en"} and not bool(row["hi"]):
            tracks[row["sonarrEpisodeId"]].add((language, bool(row["forced"])))

    retry_seconds = RETRY_DAYS * 86400
    attempts = state["attempted_at"]
    grouped: dict[int, list] = collections.defaultdict(list)
    for episode in episodes:
        series_id = episode["sonarrSeriesId"]
        due_pairs = []
        for language, forced in desired_pairs(series_id, exceptions):
            if (language, forced) in tracks[episode["sonarrEpisodeId"]]:
                continue
            attempt_key = f"{episode['sonarrEpisodeId']}:{language}:{int(forced)}"
            attempted_at = float(attempts.get(attempt_key, 0) or 0)
            if now - attempted_at >= retry_seconds:
                due_pairs.append((language, forced, attempt_key))
        if due_pairs:
            grouped[series_id].append({
                "episode_id": episode["sonarrEpisodeId"],
                "series_id": series_id,
                "series_title": series[series_id]["title"],
                "episode_title": episode["title"],
                "season": episode["season"],
                "episode": episode["episode"],
                "pairs": due_pairs,
            })

    for series_id in list(grouped):
        grouped[series_id].sort(
            key=lambda item: (item["season"], item["episode"], item["episode_id"])
        )

    series_order = sorted(grouped, key=lambda sid: (series[sid]["title"].casefold(), sid))
    total_due = sum(len(items) for items in grouped.values())
    if not series_order:
        return [], total_due, exceptions

    cursor = int(state.get("series_cursor", 0)) % len(series_order)
    series_order = series_order[cursor:] + series_order[:cursor]
    selected = []
    next_cursor = cursor
    while len(selected) < MAX_EPISODES_PER_RUN:
        made_progress = False
        for index, series_id in enumerate(series_order):
            if grouped[series_id]:
                selected.append(grouped[series_id].pop(0))
                next_cursor = (cursor + index + 1) % len(series_order)
                made_progress = True
                if len(selected) >= MAX_EPISODES_PER_RUN:
                    break
        if not made_progress:
            break
    state["series_cursor"] = next_cursor
    return selected, total_due, exceptions


def find_candidate(results: list[dict], language: str, forced: bool):
    matches = []
    for item in results:
        if (item.get("language") or "").casefold() != language:
            continue
        if truth(item.get("forced")) != forced:
            continue
        if truth(item.get("hearing_impaired")) or truth(item.get("hi")):
            continue
        try:
            score = int(item.get("score") or 0)
        except (TypeError, ValueError):
            score = 0
        if score < MIN_SCORE or not item.get("provider") or not item.get("subtitle"):
            continue
        matches.append((score, item))
    return max(matches, key=lambda pair: pair[0])[1] if matches else None


def current_track_paths(episode_id: int, language: str, forced: bool):
    with db_connect() as connection:
        rows = connection.execute(
            'SELECT path FROM table_episodes_subtitles '
            'WHERE "sonarrEpisodeId" = ? AND language = ? AND forced = ? AND hi = 0',
            (episode_id, language, int(forced)),
        ).fetchall()
    return [row["path"] for row in rows if row["path"]]


def repair_srt(path_text: str) -> bool:
    path = Path(path_text)
    try:
        resolved = path.resolve(strict=True)
        allowed_roots = (MEDIA_ROOT / "Shows", MEDIA_ROOT / "Anime")
        if not any(resolved.is_relative_to(root.resolve()) for root in allowed_roots):
            log(f"Skipped subtitle repair outside series paths: {path}")
            return False
        if resolved.suffix.casefold() != ".srt" or not resolved.is_file():
            return False
        original = resolved.read_bytes()
        original_stat = resolved.stat()
        had_bom = original.startswith(b"\xef\xbb\xbf")
        text = original.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError, RuntimeError) as error:
        log(f"Could not inspect downloaded SRT {path}: {error}")
        return False

    newline = "\r\n" if "\r\n" in text else "\n"
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    blocks = [block for block in re.split(r"\n[ \t]*\n", normalized.strip()) if block.strip()]
    parsed = []
    for block in blocks:
        lines = block.split("\n")
        if len(lines) < 3 or not lines[0].strip().isdigit() or " --> " not in lines[1]:
            log(f"Skipped SRT repair with unexpected structure: {path}")
            return False
        parsed.append((lines[1].strip(), lines[2:]))

    merged = []
    for timestamp, body in parsed:
        if merged and merged[-1][0] == timestamp:
            merged[-1][1].extend(body)
        else:
            merged.append((timestamp, list(body)))
    if len(merged) == len(parsed):
        return False

    rendered = [
        newline.join([str(index), timestamp, *body])
        for index, (timestamp, body) in enumerate(merged, 1)
    ]
    corrected = ((b"\xef\xbb\xbf" if had_bom else b"") +
                 ((newline * 2).join(rendered) + newline).encode("utf-8"))

    base_backup = Path(str(resolved) + ".bak")
    backup = base_backup
    index = 1
    while backup.exists():
        backup = Path(str(resolved) + f".{index}.bak")
        index += 1
    try:
        with backup.open("xb") as handle:
            handle.write(original)
        os.chmod(backup, stat.S_IMODE(original_stat.st_mode))
        fd, temp_name = tempfile.mkstemp(prefix=f".{resolved.name}.", suffix=".tmp", dir=resolved.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(corrected)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_name, stat.S_IMODE(original_stat.st_mode))
            os.replace(temp_name, resolved)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
    except OSError as error:
        log(f"Failed to save corrected SRT {resolved}: {error}")
        return False
    log(f"Corrected overlapping SRT cues; original kept at {backup}")
    return True


def wait_for_track(episode_id: int, language: str, forced: bool, max_wait: int = 180):
    deadline = time.monotonic() + max_wait
    while time.monotonic() < deadline:
        paths = current_track_paths(episode_id, language, forced)
        if paths:
            for path in paths:
                repair_srt(path)
            return True
        time.sleep(5)
    return False


def process_episode(item: dict, now: float, state: dict, downloads_remaining: int) -> tuple[int, int]:
    label = f"{item['series_title']} S{item['season']:02d}E{item['episode']:02d} {item['episode_title']}"
    try:
        response = api_request(
            "/providers/episodes",
            params={"episodeid": item["episode_id"]},
            method="GET",
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        results = response.get("data", []) if isinstance(response, dict) else []
    except Exception as error:
        log(f"Search failed for {label}: {error}")
        for _, _, attempt_key in item["pairs"]:
            state["attempted_at"][attempt_key] = now
        save_state(state)
        return 0, 0

    downloaded = successful = 0
    for language, forced, attempt_key in item["pairs"]:
        if downloaded >= downloads_remaining:
            break
        candidate = find_candidate(results, language, forced)
        if candidate is None:
            state["attempted_at"][attempt_key] = now
            log(f"No score-{MIN_SCORE}+ match for {label} {language} forced={forced}")
            continue

        params = [
            ("seriesid", item["series_id"]),
            ("episodeid", item["episode_id"]),
            ("hi", "False"),
            ("forced", "True" if forced else "False"),
            ("original_format", "False"),
            ("provider", candidate["provider"]),
            ("subtitle", candidate["subtitle"]),
        ]
        try:
            api_request("/providers/episodes", params=params, method="POST", timeout=30)
            downloaded += 1
            if wait_for_track(item["episode_id"], language, forced):
                successful += 1
                state["attempted_at"].pop(attempt_key, None)
                log(f"Downloaded {language} forced={forced} score={candidate.get('score')} for {label}")
            else:
                state["attempted_at"][attempt_key] = now
                log(f"Bazarr did not index the downloaded {language} subtitle for {label}")
        except Exception as error:
            state["attempted_at"][attempt_key] = now
            log(f"Download failed for {label} {language} forced={forced}: {error}")
        save_state(state)
        time.sleep(REQUEST_DELAY_SECONDS)
    return downloaded, successful


def run_cycle(state: dict, dry_run: bool = False) -> None:
    now = time.time()
    with db_connect() as connection:
        all_id, regular_id = profile_ids(connection)
        if not dry_run:
            ensure_profile_assignments(connection, all_id, regular_id)
        queue, pending, exceptions = compute_due_queue(connection, state, now)
    log(f"English-only/Office exceptions: {len(exceptions)} series")
    log(f"Due episodes: {pending}; selected this run: {len(queue)} (limit {MAX_EPISODES_PER_RUN}); accepted downloads capped at {MAX_DOWNLOADS_PER_RUN}")
    if dry_run:
        for item in queue:
            pairs = ",".join(f"{lang}{':forced' if forced else ''}" for lang, forced, _ in item["pairs"])
            log(f"DRY RUN {item['series_title']} S{item['season']:02d}E{item['episode']:02d}: {pairs}")
        return

    downloaded = successful = 0
    for item in queue:
        if downloaded >= MAX_DOWNLOADS_PER_RUN:
            break
        d, s = process_episode(item, now, state, MAX_DOWNLOADS_PER_RUN - downloaded)
        downloaded += d
        successful += s
        save_state(state)
        time.sleep(REQUEST_DELAY_SECONDS)
    log(f"Daily queue finished: episodes={len(queue)} subtitle downloads={downloaded} indexed={successful}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="run one queue batch and exit")
    parser.add_argument("--dry-run", action="store_true", help="show a batch without searching or downloading")
    args = parser.parse_args()
    if MAX_EPISODES_PER_RUN < 1 or MAX_DOWNLOADS_PER_RUN < 1:
        raise SystemExit("Queue episode and download limits must be at least 1")
    if args.dry_run:
        run_cycle(load_state(), dry_run=True)
        return

    while True:
        state = load_state()
        now = time.time()
        last_started = float(state.get("last_started_at", 0) or 0)
        wait = max(0, last_started + INTERVAL_SECONDS - now)
        if wait > 0 and not args.once:
            log(f"Next daily batch in {int(wait)} seconds")
            time.sleep(wait)
            continue
        state["last_started_at"] = time.time()
        save_state(state)
        try:
            run_cycle(state)
        except Exception as error:
            log(f"Queue batch failed: {error}")
        save_state(state)
        if args.once:
            return
        time.sleep(5)


if __name__ == "__main__":
    main()
