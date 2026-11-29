"""radio.json and meta/transcripts.json: unit cases plus an offline build of Brazil (round 20)."""

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import httpx
from conftest import _respond

from f1data import transcripts
from f1data.build.ids import IdMap
from f1data.build.radio import build_radio, encode_url, session_start
from f1data.build.session import SessionMeta
from f1data.cli import main
from f1data.http import HttpClient

NOW = datetime(2026, 11, 12, tzinfo=UTC)  # after Brazil, before Las Vegas
META = SessionMeta(year=2026, round=20, session="race", provisional=False, final=True, generated_at=NOW)
URL = "https://livetiming.formula1.com/static/2026/x/TeamRadio/{}.mp3"


def idmap() -> IdMap:
    return IdMap({4: "norris", 1: "max_verstappen"}, {})


def clip(date: str, number: int, name: str) -> dict:
    return {"date": date, "driver_number": number, "recording_url": URL.format(name)}


def lap(number: int, n: int, start: str) -> dict:
    return {"driver_number": number, "lap_number": n, "date_start": start}


LIGHTS_OUT = int(datetime(2026, 11, 8, 17, tzinfo=UTC).timestamp() * 1000)
RC = [
    {"date": "2026-11-08T17:00:00+00:00", "message": "SESSION STARTED"},
    {"date": "2026-11-08T17:40:00+00:00", "message": "SESSION STARTED"},  # a restart after a red flag
]


def test_session_clock_starts_at_the_first_session_started():
    assert session_start(RC, "2026-11-08T16:55:00+00:00") == LIGHTS_OUT
    assert session_start([], "2026-11-08T17:00:00+00:00") == LIGHTS_OUT


def test_urls_are_percent_encoded_once():
    raw = "https://livetiming.formula1.com/static/2026/2026-11-08_São_Paulo_Grand_Prix/TeamRadio/NOR_1.mp3"
    encoded = encode_url(raw)
    assert "S%C3%A3o_Paulo" in encoded
    assert encode_url(encoded) == encoded


def test_clips_in_time_order_with_laps_on_the_session_clock():
    rows = [
        clip("2026-11-08T17:05:00+00:00", 4, "b"),
        clip("2026-11-08T16:58:00+00:00", 4, "a"),  # before lights out: no lap, negative time
        clip("2026-11-08T17:03:00+00:00", 1, "c"),
        clip("2026-11-08T17:04:00+00:00", 99, "unknown"),  # not in the session: dropped
        {**clip("2026-11-08T17:04:00+00:00", 4, "x"), "recording_url": None},
    ]
    laps = [
        lap(4, 1, "2026-11-08T17:00:00+00:00"),
        lap(4, 2, "2026-11-08T17:02:00+00:00"),
        lap(4, 3, "2026-11-08T17:05:00+00:00"),  # a clip exactly at a lap start is on that lap
        lap(1, 1, "2026-11-08T17:00:00+00:00"),
    ]
    built = build_radio(META, rows, idmap(), laps, RC, "2026-11-08T17:00:00+00:00", transcripts.load(Path("none")))
    assert built is not None
    out = [(c.driver_id, c.t, c.lap, c.recording_url.rsplit("/", 1)[1]) for c in built.clips]
    assert out == [
        ("norris", -120_000, None, "a.mp3"),
        ("max_verstappen", 180_000, 1, "c.mp3"),
        ("norris", 300_000, 3, "b.mp3"),
    ]
    assert built.start_utc == datetime(2026, 11, 8, 17, tzinfo=UTC)
    assert all(not c.transcribed and c.transcript is None for c in built.clips)


def test_transcripts_merge_from_the_store():
    store = transcripts.load(Path("none"))
    transcripts.put(store, URL.format("a"), "Box, box.", "medium.en")
    transcripts.put(store, URL.format("b"), None, "medium.en")  # no usable speech
    rows = [clip("2026-11-08T17:01:00+00:00", 4, n) for n in "abc"]
    built = build_radio(META, rows, idmap(), [], RC, "2026-11-08T17:00:00+00:00", store)
    assert built is not None
    assert [(c.transcript, c.transcribed) for c in built.clips] == [("Box, box.", True), (None, True), (None, False)]


def test_no_file_without_clips():
    assert build_radio(META, [], idmap(), [], RC, "2026-11-08T17:00:00+00:00", transcripts.load(Path("none"))) is None


def test_store_round_trips_atomically(tmp_path):
    path = transcripts.store_path(tmp_path / "transcripts", 2026)
    store = transcripts.load(path)
    assert store == {"updatedAt": None, "clips": {}}
    transcripts.put(store, "https://x/b.mp3", "São Paulo", "medium.en", datetime(2026, 11, 29, 8, tzinfo=UTC))
    transcripts.put(store, "https://x/a.mp3", None, "medium.en", datetime(2026, 11, 29, 9, tzinfo=UTC))
    transcripts.save(path, store)
    assert transcripts.load(path) == store
    assert store["updatedAt"] == "2026-11-29T09:00:00Z"
    text = path.read_text()
    assert text.index("a.mp3") < text.index("b.mp3") and "São" in text
    assert [p.name for p in path.parent.iterdir()] == ["2026.json"]  # no temp file left


def build(tmp_path, store: dict | None = None) -> Path:
    root = tmp_path / "transcripts"
    if store is not None:
        transcripts.save(transcripts.store_path(root, 2026), store)
    out = tmp_path / "site" / "v1"
    client = HttpClient(tmp_path / "cache", transport=httpx.MockTransport(_respond), sleep=lambda s: None)
    main(
        ["build", "--year", "2026", "--round", "20", "--out", str(out), "--transcripts", str(root)],
        client=client,
        now=NOW,
    )
    return out


def test_brazil_radio_and_progress(tmp_path):
    first = json.loads((Path(__file__).parent / "fixtures/http/api_openf1_org_v1_team_radio_session_key_11412.json")
                       .read_text())[0]  # fmt: skip
    store = transcripts.load(Path("none"))
    transcripts.put(store, encode_url(first["recording_url"]), "Radio check.", "medium.en",
                    datetime(2026, 11, 29, 8, tzinfo=UTC))  # fmt: skip
    out = build(tmp_path, store)

    sessions = sorted(p.parent.name for p in (out / "2026" / "20").glob("*/radio.json"))
    assert sessions == ["fp1", "fp2", "fp3", "q", "race"]
    race = json.loads((out / "2026/20/race/radio.json").read_text())
    clips = race["clips"]
    assert len(clips) == 30
    assert [c["t"] for c in clips] == sorted(c["t"] for c in clips)
    assert all("S%C3%A3o_Paulo" in c["recordingUrl"] for c in clips)
    assert clips[0]["t"] < 0 and clips[0]["lap"] is None  # before lights out
    assert max(c["lap"] or 0 for c in clips) <= 71
    assert (clips[0]["transcript"], clips[0]["transcribed"]) == ("Radio check.", True)

    progress = json.loads((tmp_path / "site" / "meta" / "transcripts.json").read_text())
    total = sum(len(json.loads(p.read_text())["clips"]) for p in (out / "2026").glob("*/*/radio.json"))
    assert progress == {
        **progress,
        "year": 2026,
        "clips": total,
        "transcribed": 1,
        "pending": total - 1,
        "noSpeech": 0,
        "storeUpdatedAt": "2026-11-29T08:00:00Z",
    }


def test_no_audio_files_are_tracked():
    repo = Path(__file__).resolve().parents[1]
    tracked = subprocess.run(["git", "ls-files"], cwd=repo, capture_output=True, text=True, check=True).stdout
    audio = [f for f in tracked.splitlines() if f.lower().endswith((".mp3", ".wav", ".m4a", ".ogg", ".flac"))]
    assert audio == []
