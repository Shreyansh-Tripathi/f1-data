from __future__ import annotations

from f1data.models.base import Model, OutputFile, Utc


class SessionLag(Model):
    session_end: Utc  # last chequered flag, else OpenF1's scheduled end
    first_published_at: Utc  # when a build first wrote the session's summary.json


class PublishLag(OutputFile):
    # "{year}/{round}/{session}" -> lag entry; only sessions first published after tracking started
    sessions: dict[str, SessionLag]


class TranscriptProgress(OutputFile):
    """meta/transcripts.json: how far the owner's Mac has got with the season's radio transcripts."""

    year: int
    clips: int  # clips in the season's published radio.json files
    transcribed: int  # with a store entry (including no-speech)
    pending: int
    no_speech: int  # transcribed, but the guard found no usable speech
    store_updated_at: Utc | None  # the transcript store's last write (null before the first)
