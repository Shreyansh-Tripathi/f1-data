from __future__ import annotations

from typing import Literal

from f1data.models.base import Model, OutputFile

TitleStatus = Literal["champion", "contender", "out"]


class DriverStanding(Model):
    position: int | None
    driver_id: str
    team_ids: list[str]
    points: float
    wins: int
    active: bool
    title_status: TitleStatus | None  # latest round only
    clinched_at_round: int | None  # on the champion's latest-round entry


class TeamStanding(Model):
    position: int | None
    team_id: str
    points: float
    wins: int
    title_status: TitleStatus | None  # latest round only
    clinched_at_round: int | None  # on the champion's latest-round entry


class DriverStandingsRound(Model):
    round: int
    entries: list[DriverStanding]
    # Most points one driver can still score after this round; latest round only, null when it can't be bounded
    # (a sprint remains and none has run). 0 once the final round is done.
    max_remaining_points: float | None


class TeamStandingsRound(Model):
    round: int
    entries: list[TeamStanding]
    max_remaining_points: float | None  # as DriverStandingsRound, for one constructor (P1 + P2 per event)


class DriverStandings(OutputFile):
    year: int
    rounds: list[DriverStandingsRound]


class TeamStandings(OutputFile):
    year: int
    rounds: list[TeamStandingsRound]
