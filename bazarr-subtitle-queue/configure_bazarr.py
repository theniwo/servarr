#!/usr/bin/env python3
"""Create subtitle profiles and slow Bazarr's built-in bulk searches."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

CONFIG_PATH = Path("/config/config/config.yaml")
DATABASE_PATH = Path("/config/db/bazarr.db")
BACKUP_DIR = Path("/config/backup")
PROFILE_NAME = "DE + EN (no forced)"
FULL_PAIRS = {("de", False), ("de", True), ("en", False), ("en", True)}
REGULAR_ITEMS = [
    {"id": 1, "language": "de", "audio_exclude": "False", "hi": "False",
     "forced": "False", "audio_only_include": "False"},
    {"id": 2, "language": "en", "audio_exclude": "False", "hi": "False",
     "forced": "False", "audio_only_include": "False"},
]


def flag(value):
    return str(value).strip().lower() in {"true", "1", "yes", "on"}


def profile_pairs(items_text):
    items = json.loads(items_text or "[]")
    return {(item.get("language"), flag(item.get("forced")))
            for item in items if isinstance(item, dict)}


def backup_database():
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination = BACKUP_DIR / f"bazarr.db.pre-subtitle-queue.{stamp}"
    counter = 1
    while destination.exists():
        destination = BACKUP_DIR / f"bazarr.db.pre-subtitle-queue.{stamp}.{counter}"
        counter += 1
    source = sqlite3.connect(DATABASE_PATH)
    target = sqlite3.connect(destination)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    return destination


def ensure_regular_profile():
    connection = sqlite3.connect(DATABASE_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT profileId, items FROM table_languages_profiles WHERE name = ?",
            (PROFILE_NAME,),
        ).fetchone()
        if row:
            if profile_pairs(row["items"]) != {("de", False), ("en", False)}:
                raise RuntimeError(f"Profile {PROFILE_NAME!r} exists with different language items")
            profile_id = int(row["profileId"])
        else:
            profile_id = int(connection.execute(
                "SELECT COALESCE(MAX(profileId), 0) + 1 FROM table_languages_profiles"
            ).fetchone()[0])
            connection.execute(
                "INSERT INTO table_languages_profiles "
                "(profileId, cutoff, originalFormat, items, name, mustContain, mustNotContain, tag, profileType) "
                "VALUES (?, NULL, 0, ?, ?, '[]', '[]', NULL, 'basic')",
                (profile_id, json.dumps(REGULAR_ITEMS, separators=(",", ":")), PROFILE_NAME),
            )
        full = connection.execute(
            "SELECT items FROM table_languages_profiles WHERE name = 'All'"
        ).fetchone()
        if not full or profile_pairs(full["items"]) != FULL_PAIRS:
            raise RuntimeError("Bazarr's 'All' profile does not contain normal and forced DE/EN")
        connection.commit()
        return profile_id
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def update_search_intervals():
    text = CONFIG_PATH.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    section_indent = None
    in_general = False
    targets = {
        "wanted_search_frequency",
        "wanted_search_frequency_movie",
        "upgrade_frequency",
    }
    found = set()
    changed = False
    output = []
    for line in lines:
        match = re.match(r"^(\s*)general:\s*(?:#.*)?(?:\r?\n)?$", line)
        if match:
            in_general = True
            section_indent = len(match.group(1))
            output.append(line)
            continue
        if in_general and line.strip() and not line.lstrip().startswith("#"):
            indent = len(line) - len(line.lstrip())
            if indent <= section_indent:
                in_general = False
        if in_general:
            match = re.match(r"^(\s*)([A-Za-z0-9_]+):(.*?)(\r?\n)?$", line)
            if match and match.group(2) in targets and len(match.group(1)) > section_indent:
                key = match.group(2)
                found.add(key)
                suffix = match.group(4) or ""
                replacement = f"{match.group(1)}{key}: 876000{suffix}"
                changed = changed or replacement != line
                output.append(replacement)
                continue
        output.append(line)
    if found != targets:
        raise RuntimeError(f"Could not find Bazarr scheduler settings: {sorted(targets - found)}")
    if changed:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = CONFIG_PATH.with_name(f"config.yaml.pre-subtitle-queue.{stamp}")
        counter = 1
        while backup.exists():
            backup = CONFIG_PATH.with_name(f"config.yaml.pre-subtitle-queue.{stamp}.{counter}")
            counter += 1
        shutil.copy2(CONFIG_PATH, backup)
        fd, temp_name = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=CONFIG_PATH.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.writelines(output)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_name, CONFIG_PATH.stat().st_mode & 0o777)
            os.replace(temp_name, CONFIG_PATH)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        print(f"Updated scheduler intervals; saved config backup at {backup}")
    else:
        print("Scheduler intervals were already slow")


def main():
    backup = backup_database()
    profile_id = ensure_regular_profile()
    update_search_intervals()
    print(f"Created or verified {PROFILE_NAME!r} profile id={profile_id}")
    print(f"Saved a consistent Bazarr database backup at {backup}")
    print("Bazarr restart is required to apply the scheduler intervals")


if __name__ == "__main__":
    main()
