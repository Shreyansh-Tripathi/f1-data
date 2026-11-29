from __future__ import annotations

from f1data.models.base import Model, SessionFile, Utc


class RadioClip(Model):
    utc: Utc
    t: int  # ms on the session clock (0 = first SESSION STARTED; lights out for races, as in replay.json)
    driver_id: str
    lap: int | None  # the driver's lap when the clip starts; null before their first lap
    recording_url: str  # F1's MP3, percent-encoded; never re-hosted
    transcript: str | None  # null while pending, or when no usable speech was found
    transcribed: bool  # false until the owner's Mac has transcribed it (see Data rules: Radio)


class Radio(SessionFile):
    schema_version: int = 1
    start_utc: Utc  # session clock 0
    clips: list[RadioClip]  # in time order
