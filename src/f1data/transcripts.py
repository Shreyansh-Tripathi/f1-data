"""The transcript store: `transcripts/{year}.json` on main, written by the owner's Mac (`f1data transcribe`) and
merged into radio.json by every build. Keyed by clip URL (as published in radio.json)."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypedDict


class Entry(TypedDict):
    transcript: str | None  # null: no usable speech
    model: str  # whisper model that produced it, e.g. "medium.en"
    transcribedAt: str


def store_path(root: Path, year: int) -> Path:
    return root / f"{year}.json"


def load(path: Path) -> dict[str, Any]:
    """`{"updatedAt": utc | None, "clips": {url: Entry}}`; empty when the file doesn't exist yet."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {"updatedAt": None, "clips": {}}
    return {"updatedAt": data.get("updatedAt"), "clips": data.get("clips", {})}


def save(path: Path, store: dict[str, Any]) -> None:
    """Atomic write (temp file + rename), sorted keys, so an interrupt never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(store, sort_keys=True, indent=1, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    with os.fdopen(fd, "w") as f:
        f.write(body)
    os.replace(tmp, path)


def put(store: dict[str, Any], url: str, transcript: str | None, model: str, now: datetime | None = None) -> None:
    at = (now or datetime.now(UTC)).isoformat().replace("+00:00", "Z")
    store["clips"][url] = Entry(transcript=transcript, model=model, transcribedAt=at)
    store["updatedAt"] = at
