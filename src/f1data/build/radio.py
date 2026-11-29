"""radio.json: a session's team radio clips on the session clock, with transcripts from the store."""

from __future__ import annotations

import bisect
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from f1data.build.ids import IdMap
from f1data.build.replay import ms
from f1data.build.session import SessionMeta
from f1data.models.radio import Radio, RadioClip

Rows = list[dict[str, Any]]


def session_start(race_control: Rows, scheduled_start: str) -> int:
    """Session clock 0 (epoch ms): the first `SESSION STARTED`, which for a race is lights out (the replay clock);
    the scheduled start when race control has none."""
    started = [ms(r["date"]) for r in race_control if r.get("message") == "SESSION STARTED"]
    return min(started) if started else ms(scheduled_start)


def encode_url(url: str) -> str:
    """F1's URL with its path percent-encoded (OpenF1 sends raw "São"); already-encoded URLs are unchanged."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, quote(parts.path, safe="/%"), parts.query, parts.fragment))


def build_radio(
    meta: SessionMeta,
    team_radio: Rows,
    idmap: IdMap,
    laps: Rows,
    race_control: Rows,
    scheduled_start: str,
    store: dict[str, Any],
) -> Radio | None:
    """None when the session has no clips (no file, so the app's Radio tab stays hidden)."""
    origin = session_start(race_control, scheduled_start)
    starts: dict[int, tuple[list[int], list[int]]] = {}
    for r in sorted((r for r in laps if r.get("date_start")), key=lambda r: r["date_start"]):
        t, n = starts.setdefault(r["driver_number"], ([], []))
        t.append(ms(r["date_start"]))
        n.append(r["lap_number"])

    clips = []
    for r in sorted(team_radio, key=lambda r: r["date"]):
        driver_id = idmap.driver(r.get("driver_number"))
        if driver_id is None or not r.get("recording_url"):
            continue
        at = ms(r["date"])
        times, numbers = starts.get(r["driver_number"], ([], []))
        i = bisect.bisect_right(times, at) - 1
        url = encode_url(r["recording_url"])
        entry = store.get("clips", {}).get(url)
        clips.append(
            RadioClip(
                utc=r["date"],
                t=at - origin,
                driver_id=driver_id,
                lap=numbers[i] if i >= 0 else None,
                recording_url=url,
                transcript=entry["transcript"] if entry else None,
                transcribed=entry is not None,
            )
        )
    if not clips:
        return None
    return Radio(**meta.fields(), start_utc=datetime.fromtimestamp(origin / 1000, tz=UTC), clips=clips)
